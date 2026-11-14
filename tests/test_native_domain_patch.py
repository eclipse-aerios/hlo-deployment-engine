"""Offline native domain UPDATE and spec-only LLO PATCH contract tests."""
import asyncio
import copy
import json
import unittest
from unittest.mock import Mock, patch

import requests
import yaml
from fastapi import FastAPI

from test_helm_deployment import IE, LLO, SERVICE, load_runtime
from test_helm_patch import response


COMPONENT = SERVICE + ":Component:native"
DOMAIN = "urn:ngsi-ld:Domain:local"
PORT = COMPONENT + ":NetworkPort:existing"
UPDATING = "urn:ngsi-ld:ServiceComponentStatus:Updating"
RUNNING = "urn:ngsi-ld:ServiceComponentStatus:Running"
FAILED = "urn:ngsi-ld:ServiceComponentStatus:Failed"


def fixture(technology="Docker"):
    return {
        SERVICE: dict(id=SERVICE, type="Service", hasOverlay=False),
        COMPONENT: dict(id=COMPONENT, type="ServiceComponent", service=SERVICE,
            serviceComponentStatus=UPDATING, containerType="Docker",
            containerImage="registry.example:5443/team/app:2", containerResource=None,
            infrastructureElement=IE, networkPorts=[PORT], isJob=False,
            isPrivate=True, repoUsername="existing-user", repoPassword="existing-password",
            exposePorts=True, namespace=None, timeout=None,
            envVars=[dict(key="KEEP", value="preserved"), dict(key="VALUES", value="ordinary string")],
            cliArgs=[dict(key="--label", value="first"), dict(key="--label", value="second"),
                     dict(key="--flag", value="")]),
        IE: dict(id=IE, type="InfrastructureElement", hostname="raspberry-pi",
                 containerTechnology=technology, domain=DOMAIN, lowLevelOrchestrator=LLO),
        DOMAIN: dict(id=DOMAIN, type="Domain", publicUrl="https://original-domain"),
        LLO: dict(id=LLO, type="LowLevelOrchestrator", domain=DOMAIN),
        PORT: dict(id=PORT, type="NetworkPort", portNumber=8080, portProtocol="TCP"),
    }


def allocation_data(entities, **changes):
    component, infrastructure = entities[COMPONENT], entities[IE]
    data = dict(id=COMPONENT, image=component["containerImage"],
                orchestration_type=("ServiceComponentDocker"
                                    if infrastructure["containerTechnology"] == "Docker"
                                    else "ServiceComponentK8s"),
                infrastructure_element=dict(id=IE, hostname=infrastructure["hostname"]),
                llo_id=LLO, ports=[dict(number=8080, protocol="TCP")],
                envVars=copy.deepcopy(component["envVars"]), cliArgs=copy.deepcopy(component["cliArgs"]),
                exposePorts=component["exposePorts"], isJob=component["isJob"],
                isPrivate=component["isPrivate"], repoUsername=component["repoUsername"],
                repoPassword=component["repoPassword"], namespace=None, timeout=None)
    data.update(changes)
    return data


class NativeDomainPatchTests(unittest.TestCase):
    def setUp(self):
        self.context = load_runtime()
        self.rt = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.entities = fixture()
        self.rt.cb.return_value.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(
            self.entities.get(entity_id))
        self.rt.cb.return_value.query_entity_attrs.side_effect = lambda entity_id, **kwargs: copy.deepcopy(
            self.entities.get(entity_id))

    def allocation(self, **changes):
        return self.rt.models.ServiceComponentAllocation(**allocation_data(self.entities, **changes))

    def call(self, allocation=None, network=None):
        return asyncio.run(self.rt.routers.update_service_component(
            SERVICE, allocation if allocation is not None else self.allocation(), network))

    def rejected(self, allocation=None, *, code=400, network=None):
        before = copy.deepcopy(self.entities)
        with patch.object(self.rt.llo.requests, "patch") as send, \
             patch.object(self.rt.continuum, "set_service_component_status") as status:
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                self.call(allocation, network)
        self.assertEqual(caught.exception.status_code, code, caught.exception.detail)
        send.assert_not_called()
        status.assert_not_called()
        self.assertEqual(self.entities, before)

    def test_docker_and_kubernetes_send_only_safe_complete_native_spec(self):
        for technology, selector in (("Docker", "docker"), ("Kubernetes", "k8s")):
            with self.subTest(technology=technology):
                self.entities = fixture(technology)
                before = copy.deepcopy(self.entities)
                with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
                     patch.object(self.rt.crd.CRDGenerator, "generate_crd_object",
                                  side_effect=AssertionError("Native UPDATE must not use CREATE")), \
                     patch.object(self.rt.continuum, "set_service_component_status") as status, \
                     patch.object(self.rt.continuum, "set_service_component_ie") as assigned:
                    self.assertEqual(self.call(), {"status": "Native update submitted"})
                self.assertTrue(send.call_args.args[0].endswith(
                    "/aeros-service-test-app-component-native?type=" + selector))
                self.assertEqual(send.call_args.kwargs["headers"]["Content-Type"], "application/yaml")
                spec = yaml.safe_load(send.call_args.kwargs["data"])
                self.assertEqual(spec, {"image": before[COMPONENT]["containerImage"],
                                       "envVars": before[COMPONENT]["envVars"],
                                       "cliArgs": before[COMPONENT]["cliArgs"]})
                self.assertNotIn("privileged", spec)  # hostname contains pi
                for key in ("spec", "kind", "metadata", "selectedIE", "ports", "exposePorts", "isJob",
                            "imageRegistry", "networkOverlay", "namespace", "timeout"):
                    self.assertNotIn(key, spec)
                send.return_value.json.assert_not_called()
                status.assert_called_once_with(SERVICE, COMPONENT, RUNNING)
                assigned.assert_not_called()
                self.assertEqual(self.entities, before)

    def test_native_image_env_and_ordered_cli_effective_updates_for_each_backend(self):
        for technology in ("Docker", "Kubernetes"):
            for field, value in (("containerImage", "registry.example:5443/team/app@sha256:" + "a" * 64),
                                 ("envVars", [dict(key="KEEP", value="preserved"),
                                              dict(key="VALUES", value="not Helm JSON"), dict(key="ADDED", value="yes")]),
                                 ("cliArgs", [dict(key="--label", value="one"), dict(key="--label", value="two")])):
                with self.subTest(technology=technology, field=field):
                    self.entities = fixture(technology)
                    self.entities[COMPONENT][field] = value
                    with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
                         patch.object(self.rt.continuum, "set_service_component_status"):
                        self.call()
                    payload = yaml.safe_load(send.call_args.kwargs["data"])
                    self.assertEqual(payload["image" if field == "containerImage" else field], value)

    def test_retained_protocol_case_is_normalized_only_in_update_snapshot(self):
        for technology in ("Docker", "Kubernetes"):
            for protocol in ("TCP", "tcp", "TcP", "UDP", "udp", "uDp", "SCTP", "sctp", "ScTp"):
                with self.subTest(technology=technology, protocol=protocol):
                    self.entities = fixture(technology)
                    self.entities[PORT]["portProtocol"] = protocol
                    before = copy.deepcopy(self.entities)
                    allocation = self.allocation(ports=[dict(number=8080, protocol=protocol.upper())])
                    with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
                         patch.object(self.rt.continuum, "set_service_component_status"):
                        self.call(allocation)
                    self.assertEqual(self.entities, before)
                    self.assertNotIn("ports", yaml.safe_load(send.call_args.kwargs["data"]))

    def test_invalid_retained_port_configuration_still_rejects_before_dispatch(self):
        invalid = [("portProtocol", value) for value in ("icmp", "", " tcp ", None, False, 1, [])]
        invalid += [("portNumber", value) for value in (0, -1, 65536, True, "8080", None)]
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                self.entities = fixture()
                allocation = self.allocation()
                self.entities[PORT][field] = value
                self.rejected(allocation)

    def test_legacy_missing_none_and_empty_type_use_actual_ie(self):
        for technology in ("Docker", "Kubernetes"):
            for kind in ("missing", None, ""):
                with self.subTest(technology=technology, kind=kind):
                    self.entities = fixture(technology)
                    if kind == "missing":
                        del self.entities[COMPONENT]["containerType"]
                    else:
                        self.entities[COMPONENT]["containerType"] = kind
                    with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
                         patch.object(self.rt.continuum, "set_service_component_status"):
                        self.call()
                    self.assertTrue(send.call_args.args[0].endswith(
                        "type=docker" if technology == "Docker" else "type=k8s"))

    def test_unknown_class_and_native_helm_conversion_are_rejected(self):
        for kind in ("Kubernetes", "Unknown", 0, False, "HelmChart"):
            with self.subTest(kind=kind):
                self.entities = fixture()
                self.entities[COMPONENT]["containerType"] = kind
                self.rejected()
        self.entities = fixture()
        self.rejected(self.allocation(orchestration_type="ServiceComponentHelm"))
        self.rejected(self.allocation(orchestration_type="ServiceComponentK8s"))

    def test_missing_wrong_assignment_or_backend_is_rejected(self):
        for missing in (None, "", "urn:ngsi-ld:null", IE + "-missing"):
            with self.subTest(assignment=missing):
                self.entities = fixture()
                self.entities[COMPONENT]["infrastructureElement"] = missing
                self.rejected()
        for field, value in (("id", IE + "-different"), ("type", "Other"),
                             ("containerTechnology", "containerd"), ("hostname", "")):
            with self.subTest(field=field):
                self.entities = fixture()
                self.entities[IE][field] = value
                self.rejected()

    def test_submitted_assignment_hostname_and_llo_cannot_change(self):
        for changes in (dict(infrastructure_element=dict(id=IE + "-other", hostname="raspberry-pi")),
                        dict(infrastructure_element=dict(id=IE, hostname="other")),
                        dict(llo_id=LLO + "-other")):
            with self.subTest(changes=changes):
                self.rejected(self.allocation(**changes))

    def test_missing_domain_llo_or_invalid_routing_are_rejected(self):
        for entity, field, value in ((IE, "domain", ""), (IE, "lowLevelOrchestrator", ""),
                                     (DOMAIN, "id", "other"), (DOMAIN, "publicUrl", "file:///host"),
                                     (LLO, "domain", "another-domain"), (LLO, "type", "Other")):
            with self.subTest(entity=entity, field=field):
                self.entities = fixture()
                self.entities[entity][field] = value
                self.rejected()
        for missing in (DOMAIN, LLO, IE, SERVICE):
            with self.subTest(missing=missing):
                self.entities = fixture()
                allocation = self.allocation()
                del self.entities[missing]
                self.rejected(allocation)

    def test_identity_membership_type_and_status_are_independent_checks(self):
        for field, value, code in (("id", "other", 404), ("service", "other", 404),
                                   ("type", "Other", 404), ("serviceComponentStatus", RUNNING, 409)):
            with self.subTest(field=field):
                self.entities = fixture()
                self.entities[COMPONENT][field] = value
                self.rejected(code=code)

    def test_image_reference_and_resource_ambiguity_are_rejected(self):
        for image in ("", "/", ":", "nginx:", "repo|chart:1", "https://registry.example/app"):
            with self.subTest(image=image):
                self.entities = fixture()
                self.entities[COMPONENT]["containerImage"] = image
                self.rejected()
        self.entities = fixture()
        self.entities[COMPONENT]["containerResource"] = "conflicting"
        self.rejected()
        self.entities = fixture()
        self.rejected(self.allocation(image="nginx:other"))

    def test_runtime_flag_credentials_ports_namespace_and_job_changes_reject(self):
        for changes in (dict(exposePorts=False), dict(isPrivate=False), dict(isJob=True),
                        dict(repoUsername="other"), dict(repoPassword="other"),
                        dict(ports=[]), dict(ports=[dict(number=9090, protocol="TCP")]),
                        dict(namespace="other"), dict(timeout="120")):
            with self.subTest(changes=changes):
                self.rejected(self.allocation(**changes))
        self.entities[COMPONENT]["isJob"] = True
        self.rejected()

    def test_public_snapshot_can_omit_unused_broker_credentials(self):
        self.entities[COMPONENT]["isPrivate"] = False
        with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
             patch.object(self.rt.continuum, "set_service_component_status"):
            self.call(self.allocation(repoUsername="", repoPassword=""))
        self.assertNotIn("imageRegistry", yaml.safe_load(send.call_args.kwargs["data"]))
        self.rejected(self.allocation(repoPassword="changed-but-public"))

    def test_malformed_native_values_and_snapshot_clears_reject(self):
        for field in ("envVars", "cliArgs"):
            for value in (False, "bad", [{"key": "VALUE", "value": True}], [{"value": "no key"}]):
                with self.subTest(field=field, value=value):
                    self.entities = fixture()
                    self.entities[COMPONENT][field] = value
                    self.rejected(self.allocation(**{field: []}))
            self.entities = fixture()
            self.rejected(self.allocation(**{field: []}))
            self.rejected(self.allocation(**{field: None}))

    def test_empty_and_omitted_collections_are_preserved_by_omission(self):
        for empty in (None, []):
            with self.subTest(empty=empty):
                self.entities = fixture()
                self.entities[COMPONENT]["envVars"] = empty
                self.entities[COMPONENT]["cliArgs"] = empty
                allocation = self.allocation(envVars=[], cliArgs=[])
                with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
                     patch.object(self.rt.continuum, "set_service_component_status"):
                    self.call(allocation)
                self.assertEqual(yaml.safe_load(send.call_args.kwargs["data"]),
                                 {"image": self.entities[COMPONENT]["containerImage"]})
        self.entities = fixture()
        data = allocation_data(self.entities)
        del data["envVars"], data["cliArgs"]
        with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
             patch.object(self.rt.continuum, "set_service_component_status"):
            self.call(self.rt.models.ServiceComponentAllocation(**data))
        spec = yaml.safe_load(send.call_args.kwargs["data"])
        self.assertEqual(spec["envVars"], self.entities[COMPONENT]["envVars"])
        self.assertEqual(spec["cliArgs"], self.entities[COMPONENT]["cliArgs"])

    def test_overlay_service_and_explicit_overlay_both_reject_before_dispatch(self):
        self.entities[SERVICE]["hasOverlay"] = True
        self.rejected()
        self.entities[SERVICE]["hasOverlay"] = False
        network = self.rt.models.WgClientConf(Address="10.1.0.2", DNS="10.1.0.1", PublicKey="public",
            PrivateKey="private", Endpoint="host:51820", AllowedIPs="10.1.0.0/24")
        self.rejected(network=network)

    def test_native_http_put_rejects_unknown_runtime_fields_without_mutation(self):
        async def request(body):
            app = FastAPI()
            app.include_router(self.rt.routers.router)
            payload = json.dumps(body).encode()
            sent = []
            received = False

            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)

            path = "/hlo_al/services/" + SERVICE
            await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                       "method": "PUT", "scheme": "http", "path": path, "raw_path": path.encode(),
                       "query_string": b"", "root_path": "",
                       "headers": [(b"content-type", b"application/json")],
                       "server": ("testserver", 80), "client": ("offline", 0)}, receive, send)
            code = next(item["status"] for item in sent if item["type"] == "http.response.start")
            raw = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
            return code, json.loads(raw)

        for field, value in (("privileged", True), ("resources", {"cpu": 1}),
                             ("networkOverlay", {"dns": "changed"})):
            with self.subTest(field=field), patch.object(self.rt.llo.requests, "patch") as send, \
                 patch.object(self.rt.continuum, "set_service_component_status") as status:
                body = {"service_component": allocation_data(self.entities)}
                body["service_component"][field] = value
                code, reply = asyncio.run(request(body))
                self.assertEqual(code, 400, reply)
                self.assertEqual(reply, {"detail": "Unsupported native update fields"})
                send.assert_not_called()
                status.assert_not_called()
        with patch.object(self.rt.llo.requests, "patch") as send:
            code, reply = asyncio.run(request({"service_component": allocation_data(self.entities),
                                              "privileged": True}))
            self.assertEqual(code, 400, reply)
            send.assert_not_called()
        with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
             patch.object(self.rt.continuum, "set_service_component_status"):
            code, reply = asyncio.run(request({"service_component": allocation_data(self.entities)}))
            self.assertEqual(code, 200, reply)
            self.assertEqual(reply, {"status": "Native update submitted"})
            self.assertTrue(send.call_args.args[0].endswith("?type=docker"))

    def test_llo_selectors_204_and_no_json_parsing(self):
        for selector in ("helm", "docker", "k8s"):
            with self.subTest(selector=selector), \
                 patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send:
                self.assertEqual(self.rt.llo.LLORESTClient().update_deployment(
                    "existing-cr", "image: nginx:1\n", llo_type=selector), 204)
                self.assertTrue(send.call_args.args[0].endswith("/existing-cr?type=" + selector))
                send.return_value.json.assert_not_called()
        for selector in ("kubernetes", "unknown", "", None):
            with self.subTest(selector=selector), patch.object(self.rt.llo.requests, "patch") as send:
                with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                    self.rt.llo.LLORESTClient().update_deployment("existing-cr", "image: nginx:1\n", selector)
                send.assert_not_called()

    def test_native_llo_non_204_http_errors_and_timeout_propagate(self):
        for code, expected in ((200, 503), (201, 503), (400, 400), (404, 404),
                               (409, 409), (500, 502), (503, 503)):
            with self.subTest(code=code), \
                 patch.object(self.rt.llo.requests, "patch", return_value=response(code)), \
                 patch.object(self.rt.continuum, "set_service_component_status") as status:
                with self.assertRaises(self.rt.routers.HTTPException) as caught:
                    self.call()
                self.assertEqual(caught.exception.status_code, expected)
                status.assert_called_once_with(SERVICE, COMPONENT, FAILED)
        with patch.object(self.rt.llo.requests, "patch", side_effect=requests.Timeout("offline")), \
             patch.object(self.rt.continuum, "set_service_component_status") as status:
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                self.call()
            self.assertEqual(caught.exception.status_code, 503)
            status.assert_called_once_with(SERVICE, COMPONENT, FAILED)


if __name__ == "__main__":
    unittest.main()
