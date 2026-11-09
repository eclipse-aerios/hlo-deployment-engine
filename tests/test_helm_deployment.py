"""Offline Helm deployment tests; external clients and app startup are isolated."""
import asyncio
from contextlib import contextmanager
import importlib
import json
import logging
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SERVICE = "urn:ngsi-ld:Service:test_app"
COMPONENT = SERVICE + ":Component:helm_chart"
IE = "urn:ngsi-ld:InfrastructureElement:worker"
LLO = "urn:ngsi-ld:LowLevelOrchestrator:local"
VALUES = {"replicaCount": 2, "enabled": True, "service": {"ports": [80, 443]}}


@contextmanager
def load_runtime():
    """Import the real deployment modules without Kafka startup, logging or token IO."""
    modules = {}
    for name, path in {
        "app": "src/app", "app.api_clients": "src/app/api_clients",
        "app.services": "src/app/services", "app.utils": "src/app/utils",
        "app.app_models": "src/app/app_models",
        "app.localAllocationManager": "src/app/localAllocationManager",
    }.items():
        module = types.ModuleType(name)
        module.__path__ = [str(ROOT / path)]
        modules[name] = module
    log = types.ModuleType("app.utils.log")
    log.get_app_logger = lambda: logging.getLogger("offline-helm")
    modules[log.__name__] = log
    cb = types.ModuleType("app.api_clients.cb_client")
    cb.CBClient = Mock()
    modules[cb.__name__] = cb
    shim = types.ModuleType("app.api_clients.k8s_shim_client")
    shim.get_m2m_hlo_token = Mock(return_value="offline-token")
    shim.allocate_subnet = Mock()
    shim.delete_wireguard_overlay_allocation = Mock()
    modules[shim.__name__] = shim
    kafka = types.ModuleType("app.api_clients.kafka_client")
    kafka.parse_from_bytes = Mock()
    modules[kafka.__name__] = kafka
    with patch.dict(sys.modules, modules):
        def load(name):
            return importlib.import_module(name)
        hlo = load("app.app_models.protobuf.generated.hlo_pb2")
        envelopes = load("app.app_models.protobuf.generated.deployment_engine_pb2")
        modules["app.app_models"].HLODeploymentEngineInput = envelopes.HLODeploymentEngineInput
        yield types.SimpleNamespace(
            models=load("app.localAllocationManager.models"), hlo=hlo, envelopes=envelopes,
            crd=load("app.localAllocationManager.crdGenarator"),
            client=load("app.api_clients.la_manager_client"),
            llo=load("app.api_clients.llo_api_client"),
            continuum=load("app.services.continuum"),
            loop=load("app.loop"), routers=load("app.localAllocationManager.routers"),
            cb=cb.CBClient, shim=shim)


def allocation_data(**changes):
    data = dict(id=COMPONENT, image="oci://registry.example:5000/charts|web:1.2.3",
                orchestration_type="ServiceComponentHelm",
                infrastructure_element={"id": IE, "hostname": "worker"},
                llo_id=LLO, exposePorts=False, isJob=False,
                envVars=[{"key": "IGNORED", "value": "unrelated"},
                         {"key": "VALUES", "value": json.dumps(VALUES)}],
                namespace="workloads", timeout="180", isPrivate=True,
                repoUsername="chart-user", repoPassword="chart-password")
    data.update(changes)
    return data


def protobuf_component(runtime, **changes):
    data = dict(id=COMPONENT, image=allocation_data()["image"], containerType="HelmChart",
                namespace="workloads", timeout="180", service={"id": SERVICE},
                infrastructure_element={"id": IE, "hostname": "worker",
                                        "container_technology": "Kubernetes",
                                        "domain": {"id": "urn:ngsi-ld:Domain:local"},
                                        "low_level_orchestrator": {"id": LLO}},
                envVars=allocation_data()["envVars"], is_private=True,
                credentials={"username": "chart-user", "password": "chart-password"})
    data.update(changes)
    return runtime.hlo.ServiceComponent(**data)


class HelmDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.context = load_runtime()
        self.runtime = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.rt = self.runtime

    def cr(self, **changes):
        obj = self.rt.models.ServiceComponentAllocation(**allocation_data(**changes))
        return self.rt.crd.CRDGenerator().generate_crd_object(obj, SERVICE)

    def test_helm_cr_matches_safe_contract_and_current_identity(self):
        cr = self.cr()
        self.assertEqual(cr["apiVersion"], "llo.aeros-project.eu/v1alpha1")
        self.assertEqual(cr["kind"], "ServiceComponentHelm")
        self.assertEqual(cr["metadata"]["name"], "aeros-service-test-app-component-helm-chart")
        self.assertEqual(cr["metadata"]["labels"], {
            "app.kubernetes.io/managed-by": "aeros-project.eu",
            "app.kubernetes.io/name": "Service_test_app_Component_helm_chart",
            "app.kubernetes.io/instance": "Service_test_app_Component_helm_chart",
            "app.kubernetes.io/part-of": "Service_test_app",
            "app.kubernetes.io/created-by": "LowLevelOrchestrator_local"})
        self.assertEqual(cr["spec"], {
            "selectedIE": {"id": IE}, "repoUrl": "oci://registry.example:5000/charts",
            "chart": "web", "version": "1.2.3", "namespace": "workloads", "timeout": "180",
            "username": "chart-user", "password": "chart-password", "envVars": json.dumps(VALUES)})

    def test_absent_values_and_optional_fields_use_safe_defaults(self):
        for env in ([], None, [{"key": "IGNORED", "value": "not-json"}],
                    [{"key": "VALUES", "value": None}]):
            with self.subTest(env=env):
                spec = self.cr(image="https://example/charts|web", envVars=env,
                               namespace=None, timeout=None, isPrivate=False)["spec"]
                self.assertEqual(spec, {"selectedIE": {"id": IE}, "repoUrl": "https://example/charts",
                                        "chart": "web", "envVars": "{}"})

    def test_invalid_helm_contract_is_rejected(self):
        for changes in ({"image": "web:1"}, {"image": "repo|"}, {"image": "repo|web:"},
                        {"envVars": [{"key": "VALUES", "value": "[]"}]},
                        {"envVars": [{"key": "VALUES", "value": "invalid"}]},
                        {"envVars": [{"key": "VALUES", "value": "{}"}] * 2},
                        {"isJob": True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.cr(**changes)

    def test_native_jobs_ports_credentials_and_overlay_are_preserved(self):
        network = self.rt.models.WgClientConf(Address="10.1.0.2", DNS="10.1.0.1", PublicKey="public",
                                             PrivateKey="private", Endpoint="host:51820", AllowedIPs="10.1.0.0/24")
        for kind in ("ServiceComponentK8s", "ServiceComponentDocker"):
            obj = self.rt.models.ServiceComponentAllocation(**allocation_data(
                orchestration_type=kind, image="nginx:1", isJob=True, exposePorts=True,
                ports=[{"number": 80, "protocol": "UDP"}],
                cliArgs=[{"key": "-t"}, {"key": "-g", "value": "daemon off;"}],
                envVars=[{"key": "PORT", "value": "80"}]))
            generator = self.rt.crd.CRDGenerator()
            spec = generator.generate_crd_object(obj, SERVICE, network)["spec"]
            self.assertEqual(spec["selectedIE"], {"id": IE, "hostname": "worker"})
            self.assertEqual(spec["image"], "nginx:1")
            self.assertEqual(spec["imageRegistry"], {"username": "chart-user", "password": "chart-password"})
            self.assertTrue(spec["isJob"] and spec["exposePorts"])
            self.assertEqual(spec["ports"], [{"number": 80, "protocol": "UDP"}])
            self.assertEqual(spec["cliArgs"], [{"key": "-t"}, {"key": "-g", "value": "daemon off;"}])
            self.assertEqual(spec["envVars"], [{"key": "PORT", "value": "80"}])
            self.assertEqual(spec["networkOverlay"], dict(internalIp="10.1.0.2", dns="10.1.0.1",
                publicKey="public", privateKey="private", endpoint="host:51820", allowedIps="10.1.0.0/24"))
            helm = self.rt.models.ServiceComponentAllocation(**allocation_data())
            with self.assertRaises(ValueError):
                generator.generate_crd_object(helm, SERVICE, network)
            helm_cr = generator.generate_crd_object(helm, SERVICE)
            self.assertNotIn("networkOverlay", helm_cr["spec"])
            self.assertNotIn("image", helm_cr["spec"])

    def test_domain_request_keeps_nested_ie_metadata_and_helm_fields(self):
        component = protobuf_component(self.rt)
        client = self.rt.client.HLOALClient("https://selected-domain")
        with patch.object(self.rt.client.requests, "post") as post:
            client.request_allocate_scompenent(component, service_id=SERVICE)
        args = post.call_args.kwargs
        self.assertEqual(args["url"], "https://selected-domain/hlo_al/services/" + SERVICE)
        self.assertEqual(set(args["json"]), {"service_component"})
        payload = args["json"]["service_component"]
        self.assertEqual(payload["orchestration_type"], "ServiceComponentHelm")
        self.assertEqual(payload["infrastructure_element"], {"id": IE, "hostname": "worker"})
        for key in ("image", "envVars", "namespace", "timeout", "repoUsername", "repoPassword"):
            self.assertEqual(payload[key], allocation_data()[key])
        self.assertEqual(self.rt.models.ServiceComponentAllocation(**payload).id, COMPONENT)

    def test_image_workload_discriminator_does_not_override_ie_dispatch(self):
        for technology, expected in (("Kubernetes", "ServiceComponentK8s"), ("Docker", "ServiceComponentDocker")):
            for workload in ("", "Docker"):
                component = protobuf_component(self.rt, containerType=workload, image="nginx:1")
                component.infrastructure_element.container_technology = technology
                with patch.object(self.rt.client.requests, "post") as post:
                    self.rt.client.HLOALClient("https://selected-domain").request_allocate_scompenent(component, service_id=SERVICE)
                self.assertEqual(post.call_args.kwargs["json"]["service_component"]["orchestration_type"], expected)

    def test_unsupported_helm_target_job_and_overlay_fail_before_submission(self):
        for invalid in ("target", "job", "overlay"):
            component = protobuf_component(self.rt)
            network = None
            if invalid == "target":
                component.infrastructure_element.container_technology = "Docker"
            elif invalid == "job":
                component.isJob = True
            else:
                network = {"unsupported": True}
            with patch.object(self.rt.client.requests, "post") as post:
                with self.assertRaises(self.rt.client.InvalidArgumentError):
                    self.rt.client.HLOALClient("https://selected-domain").request_allocate_scompenent(component, network, SERVICE)
                post.assert_not_called()

    def test_llo_post_uses_complete_yaml_and_existing_created_contract(self):
        with patch.object(self.rt.llo.requests, "post") as post:
            post.return_value.status_code = 201
            post.return_value.json.return_value = {"message": "created"}
            result = self.rt.llo.LLORESTClient().request_deployment("kind: ServiceComponentHelm\n")
        self.assertEqual(result, (201, {"message": "created"}))
        self.assertTrue(post.call_args.args[0].endswith("/v1/service-components"))
        self.assertEqual(post.call_args.kwargs["headers"]["Content-Type"], "application/yaml")
        self.assertEqual(post.call_args.kwargs["data"], "kind: ServiceComponentHelm\n")

    def test_local_allocation_submits_helm_yaml_and_preserves_created_status(self):
        obj = self.rt.models.ServiceComponentAllocation(**allocation_data())
        with patch.object(self.rt.routers.manager_utils, "check_service_component_exists", return_value=False), \
             patch.object(self.rt.routers.manager_utils, "get_ie_llo_type", return_value="K8s"), \
             patch.object(self.rt.routers.manager_utils, "set_service_component_status") as status, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_ie") as assigned, \
             patch.object(self.rt.routers, "LLORESTClient") as client:
            client.return_value.request_deployment.return_value = (201, {"message": "created"})
            response = asyncio.run(self.rt.routers.allocate_service_component(SERVICE, obj))
            submitted = self.rt.routers.yaml.safe_load(client.return_value.request_deployment.call_args.kwargs["yaml_str"])
            self.assertEqual(submitted, self.cr())
            self.assertEqual(response.status_code, 201)
            status.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT,
                                           scomponent_status=self.rt.routers.aeros_c.ServiceComponentStatusEnum.RUNNING)
            assigned.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT, allocated_ie_id=IE)

    def test_local_allocation_rejects_unsupported_helm_without_llo_request(self):
        with patch.object(self.rt.routers.manager_utils, "check_service_component_exists", return_value=False), \
             patch.object(self.rt.routers.manager_utils, "get_ie_llo_type", return_value="docker"), \
             patch.object(self.rt.routers, "LLORESTClient") as client:
            obj = self.rt.models.ServiceComponentAllocation(**allocation_data())
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                asyncio.run(self.rt.routers.allocate_service_component(SERVICE, obj))
            self.assertEqual(caught.exception.status_code, 400)
            client.assert_not_called()
        with patch.object(self.rt.routers.manager_utils, "check_service_component_exists", return_value=False), \
             patch.object(self.rt.routers.manager_utils, "get_ie_llo_type", return_value="K8s"), \
             patch.object(self.rt.routers, "LLORESTClient") as client:
            for changes in ({"isJob": True}, {"envVars": [{"key": "VALUES", "value": "[]"}]}):
                obj = self.rt.models.ServiceComponentAllocation(**allocation_data(**changes))
                with self.assertRaises(self.rt.routers.HTTPException) as caught:
                    asyncio.run(self.rt.routers.allocate_service_component(SERVICE, obj))
                self.assertEqual(caught.exception.status_code, 400)
            client.assert_not_called()

    def test_helm_get_uses_cr_identity_type_and_reconstructs_parameters(self):
        cr = self.cr()
        self.rt.cb.return_value.query_entity.return_value = {"hostname": "worker", "lowLevelOrchestrator": LLO}
        with patch.object(self.rt.llo.requests, "get") as get:
            get.return_value.json.return_value = cr
            result = self.rt.llo.LLORESTClient().get_deployment_parameters(COMPONENT, "helm")
        self.assertTrue(get.call_args.args[0].endswith("/" + cr["metadata"]["name"] + "?type=helm"))
        self.assertEqual(result.image, allocation_data()["image"])
        self.assertEqual(json.loads(result.envVars[0].value), VALUES)
        self.assertEqual(result.infrastructure_element.id, IE)
        self.assertEqual(result.infrastructure_element.hostname, "worker")
        self.assertEqual((result.namespace, result.timeout), ("workloads", "180"))
        self.assertEqual((result.repoUsername, result.repoPassword), ("chart-user", "chart-password"))

    def test_helm_delete_uses_same_identity_and_explicit_type(self):
        cr = self.cr()
        with patch.object(self.rt.llo.requests, "delete") as delete:
            delete.return_value.status_code = 204
            self.assertEqual(self.rt.llo.LLORESTClient().request_delete_deployment(COMPONENT, "helm"), 204)
        self.assertTrue(delete.call_args.args[0].endswith("/" + cr["metadata"]["name"] + "?type=helm"))

    def test_native_get_selects_ie_kind_even_when_llo_default_is_helm(self):
        for llo_type in ("K8s", "docker"):
            with patch.object(self.rt.llo.requests, "get") as get:
                get.return_value.json.return_value = {}
                self.assertIsNone(self.rt.llo.LLORESTClient().get_deployment_parameters(COMPONENT, llo_type))
                self.assertTrue(get.call_args.args[0].endswith("?type=" + llo_type))
            with patch.object(self.rt.routers.manager_utils, "check_service_component_exists", return_value=True), \
                 patch.object(self.rt.routers.manager_utils, "get_service_component_container_type", return_value="Docker"), \
                 patch.object(self.rt.routers.manager_utils, "get_scompnent_hosting_ie", return_value=IE), \
                 patch.object(self.rt.routers.manager_utils, "get_ie_llo_type", return_value=llo_type), \
                 patch.object(self.rt.routers, "LLORESTClient") as client:
                client.return_value.get_deployment_parameters.return_value = "native parameters"
                self.assertEqual(asyncio.run(self.rt.routers.get_scomponent_parameters(SERVICE, COMPONENT)), "native parameters")
                client.return_value.get_deployment_parameters.assert_called_once_with(scomponent_id=COMPONENT, llo_type=llo_type)

    def test_native_overlay_get_selects_explicit_kind_and_keeps_legacy_response(self):
        network = dict(Address="10.1.0.2", DNS="10.1.0.1", PublicKey="public", PrivateKey="private",
                       Endpoint="host:51820", AllowedIPs="10.1.0.0/24")
        for llo_type in ("K8s", "docker", None):
            with patch.object(self.rt.llo.requests, "get") as get:
                get.return_value.json.return_value = {"spec": {"networkOverlay": network}}
                kwargs = {} if llo_type is None else {"llo_type": llo_type}
                result = self.rt.llo.LLORESTClient().get_network_overlay_deployment_parameters(COMPONENT, **kwargs)
                self.assertEqual(result.model_dump(), network)
                self.assertTrue(get.call_args.args[0].endswith("?type=" + (llo_type or "k8s")))

    def test_native_overlay_reallocation_selects_original_host_kind(self):
        msg = self.rt.envelopes.HLODeploymentEngineInput()
        allocation = msg.service_component_allocations.add()
        allocation.new_allocated_service_component.CopyFrom(protobuf_component(self.rt, containerType="Docker"))
        original_ie = IE + "-original"
        allocation.old_allocated_infrastructure_element.id = original_ie
        with patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYING", False)), \
             patch.object(self.rt.loop.continuum, "get_service_component_status", return_value=self.rt.loop.aerOS_c.ServiceComponentStatusEnum.OVERLOAD), \
             patch.object(self.rt.loop.continuum, "get_domain_url", return_value=("https://domain", "key")), \
             patch.object(self.rt.loop.continuum, "get_ie_llo_type", return_value="docker") as kind, \
             patch.object(self.rt.loop.llo_api_client, "LLORESTClient") as client:
            plan = self.rt.loop._build_execution_plan(msg)
            kind.assert_called_once_with(original_ie, is_ie_local=False)
            client.return_value.get_network_overlay_deployment_parameters.assert_called_once_with(
                scomponent_id=COMPONENT, llo_type="docker")
            self.assertEqual(len(plan["component_level_calls"]), 2)

    def test_lifecycle_routes_use_persisted_helm_type_without_ie_inference(self):
        with patch.object(self.rt.routers.manager_utils, "check_service_component_exists", return_value=True), \
             patch.object(self.rt.routers.manager_utils, "get_service_component_container_type", return_value="HelmChart"), \
             patch.object(self.rt.routers.manager_utils, "get_scompnent_hosting_ie") as hosting, \
             patch.object(self.rt.routers, "LLORESTClient") as llo, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_status") as status, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_ie") as assigned:
            llo.return_value.get_deployment_parameters.return_value = "helm parameters"
            self.assertEqual(asyncio.run(self.rt.routers.get_scomponent_parameters(SERVICE, COMPONENT)), "helm parameters")
            llo.return_value.get_deployment_parameters.assert_called_once_with(scomponent_id=COMPONENT, llo_type="helm")
            llo.return_value.request_delete_deployment.return_value = 400
            with self.assertRaises(self.rt.routers.HTTPException):
                asyncio.run(self.rt.routers.deallocate_scomponents(SERVICE, COMPONENT))
            status.assert_not_called()
            assigned.assert_not_called()
            llo.return_value.request_delete_deployment.return_value = 204
            asyncio.run(self.rt.routers.deallocate_scomponents(SERVICE, COMPONENT))
            llo.return_value.request_delete_deployment.assert_called_with(scomponent_id=COMPONENT, llo_type="helm")
            status.assert_called_once()
            assigned.assert_called_once()
            hosting.assert_not_called()

    def test_helm_overlay_rejected_before_subnet_allocation(self):
        msg = self.rt.envelopes.HLODeploymentEngineInput()
        msg.service_component_allocations.add().new_allocated_service_component.CopyFrom(protobuf_component(self.rt))
        with patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYING", True)):
            with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                self.rt.loop._build_execution_plan(msg)
        self.rt.shim.allocate_subnet.assert_not_called()

    def test_mixed_service_keeps_selected_domains_and_parallel_plan_entries(self):
        msg = self.rt.envelopes.HLODeploymentEngineInput()
        helm = protobuf_component(self.rt)
        native = protobuf_component(self.rt, id=SERVICE + ":Component:image", containerType="Docker", image="nginx:1")
        native.infrastructure_element.id = IE + "-native"
        for component in (helm, native):
            msg.service_component_allocations.add().new_allocated_service_component.CopyFrom(component)
        with patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYING", False)), \
             patch.object(self.rt.loop.continuum, "get_service_component_status", return_value="urn:ngsi-ld:ServiceComponentStatus:Starting"), \
             patch.object(self.rt.loop.continuum, "get_domain_url", side_effect=[("https://helm-domain", "key"), ("https://native-domain", "key")]):
            plan = self.rt.loop._build_execution_plan(msg)
        self.assertEqual([entry["client"].api_url for entry in plan["component_level_calls"]],
                         ["https://helm-domain", "https://native-domain"])
        self.assertEqual([entry["kwargs"]["scomponent_allocation"].id for entry in plan["component_level_calls"]], [helm.id, native.id])


if __name__ == "__main__":
    unittest.main()
