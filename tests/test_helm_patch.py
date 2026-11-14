"""Offline Helm update contracts, routing, result isolation and regressions."""
import asyncio
import json
import unittest
from unittest.mock import Mock, patch

import requests
import yaml

from test_helm_deployment import (
    COMPONENT, IE, LLO, SERVICE, VALUES, allocation_data, load_runtime,
    protobuf_component,
)


UPDATING = "urn:ngsi-ld:ServiceComponentStatus:Updating"
RUNNING = "urn:ngsi-ld:ServiceComponentStatus:Running"
FAILED = "urn:ngsi-ld:ServiceComponentStatus:Failed"
UNTOUCHED = SERVICE + ":Component:untouched"


def response(status):
    result = requests.Response()
    result.status_code = status
    result._content = b"" if status == 204 else b'{"error":"upstream failure"}'
    result.json = Mock(side_effect=AssertionError("PATCH must not parse a response body"))
    return result


class HelmPatchTests(unittest.TestCase):
    def setUp(self):
        self.context = load_runtime()
        self.rt = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.persisted = dict(id=COMPONENT, type="ServiceComponent", service=SERVICE, containerType="HelmChart",
                              serviceComponentStatus=UPDATING, infrastructureElement=IE)
        self.rt.cb.return_value.query_entity.return_value = self.persisted
        self.rt.cb.return_value.query_entity_attrs.return_value = {"containerTechnology": "Kubernetes"}
        # UPDATE now verifies the existing assignment independently at every
        # boundary. Retain the component return_value so rejection tests can
        # still alter it, while supplying the real related entity identities.
        domain = "urn:ngsi-ld:Domain:local"
        entities = {
            SERVICE: dict(id=SERVICE, type="Service", hasOverlay=False),
            IE: dict(id=IE, type="InfrastructureElement", hostname="worker",
                     containerTechnology="Kubernetes", domain=domain, lowLevelOrchestrator=LLO),
            domain: dict(id=domain, type="Domain", publicUrl="https://original-domain"),
            LLO: dict(id=LLO, type="LowLevelOrchestrator", domain=domain),
        }
        self.rt.cb.return_value.query_entity.side_effect = lambda entity_id, **kwargs: (
            self.rt.cb.return_value.query_entity.return_value
            if entity_id == COMPONENT else entities.get(entity_id))

    def allocation(self, **changes):
        return self.rt.models.ServiceComponentAllocation(**allocation_data(**changes))

    def message(self, include_untouched=True, **changes):
        message = self.rt.envelopes.HLODeploymentEngineInput()
        message.service_component_allocations.add().new_allocated_service_component.CopyFrom(
            protobuf_component(self.rt, **changes))
        if include_untouched:
            untouched = message.service_component_allocations.add().new_allocated_service_component
            untouched.id, untouched.service.id = UNTOUCHED, SERVICE
        return message

    def plan(self, message=None):
        with patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYED", False)), \
             patch.object(self.rt.loop.continuum, "get_service_component_status", side_effect=lambda service_component_id: UPDATING if service_component_id == COMPONENT else RUNNING), \
             patch.object(self.rt.loop.continuum, "get_domain_url", return_value=("https://original-domain", "key")) as route:
            plan = self.rt.loop._build_execution_plan(message or self.message())
        return plan, route

    def test_domain_update_uses_nested_put_and_keeps_assigned_ie_and_values(self):
        component = protobuf_component(self.rt)
        client = self.rt.client.HLOALClient("https://original-domain")
        with patch.object(self.rt.client.requests, "put", return_value=response(204)) as put:
            result = client.request_update_scompenent(component)
        self.assertEqual(result.status_code, 204)
        args = put.call_args.kwargs
        self.assertEqual(args["url"], "https://original-domain/hlo_al/services/" + SERVICE)
        self.assertEqual(set(args["json"]), {"service_component"})
        nested = args["json"]["service_component"]
        self.assertEqual(nested["infrastructure_element"], {"id": IE, "hostname": "worker"})
        self.assertEqual(nested["orchestration_type"], "ServiceComponentHelm")
        self.assertEqual(nested["image"], allocation_data()["image"])
        self.assertEqual(json.loads(nested["envVars"][1]["value"]), VALUES)
        self.assertEqual((nested["namespace"], nested["timeout"]), ("workloads", "180"))
        self.assertEqual((nested["repoUsername"], nested["repoPassword"]), ("chart-user", "chart-password"))
        self.assertFalse(args["verify"])
        result.json.assert_not_called()

    def test_domain_update_rejects_native_workloads_and_missing_assignment(self):
        component = protobuf_component(self.rt, containerType="Docker")
        client = self.rt.client.HLOALClient("https://original-domain")
        with patch.object(self.rt.client.requests, "put") as put:
            with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                client.request_update_scompenent(component)
            component.containerType = "HelmChart"
            component.ClearField("infrastructure_element")
            with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                client.request_update_scompenent(component)
        put.assert_not_called()

    def test_domain_put_http_errors_propagate(self):
        with patch.object(self.rt.client.requests, "put", return_value=response(503)):
            with self.assertRaises(self.rt.loop.errors.ServiceUnavailableError):
                self.rt.client.HLOALClient("https://original-domain").request_update_scompenent(protobuf_component(self.rt))

    def test_llo_patch_uses_existing_name_type_yaml_and_204_without_json(self):
        with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send:
            result = self.rt.llo.LLORESTClient().update_deployment("existing-cr", "chart: web\n")
        self.assertEqual(result, 204)
        self.assertTrue(send.call_args.args[0].endswith("/existing-cr?type=helm"))
        self.assertEqual(send.call_args.kwargs["headers"]["Content-Type"], "application/yaml")
        self.assertEqual(send.call_args.kwargs["data"], "chart: web\n")
        send.return_value.json.assert_not_called()

    def test_llo_http_errors_and_non_204_success_are_not_accepted(self):
        for code, expected in ((400, self.rt.loop.errors.InvalidArgumentError),
                               (404, self.rt.loop.errors.ResourceNotFoundError),
                               (409, self.rt.loop.errors.ConflictError),
                               (500, self.rt.loop.errors.aeriosError),
                               (200, self.rt.loop.errors.ServiceUnavailableError),
                               (201, self.rt.loop.errors.ServiceUnavailableError)):
            with self.subTest(code=code), patch.object(self.rt.llo.requests, "patch", return_value=response(code)):
                with self.assertRaises(expected):
                    self.rt.llo.LLORESTClient().update_deployment("existing-cr", "chart: web\n")

    def test_local_put_reuses_create_identity_and_sends_spec_only(self):
        allocation = self.allocation()
        created = self.rt.crd.CRDGenerator().generate_crd_object(allocation, SERVICE)
        with patch.object(self.rt.llo.requests, "patch", return_value=response(204)) as send, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_status") as status, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_ie") as assigned:
            result = asyncio.run(self.rt.routers.update_service_component(SERVICE, allocation))
        self.assertEqual(result, {"status": "Helm update submitted"})
        self.assertTrue(send.call_args.args[0].endswith("/" + created["metadata"]["name"] + "?type=helm"))
        spec = yaml.safe_load(send.call_args.kwargs["data"])
        self.assertEqual(spec, created["spec"])
        for key in ("apiVersion", "kind", "metadata", "spec"):
            self.assertNotIn(key, spec)
        status.assert_called_once_with(SERVICE, COMPONENT, RUNNING)
        assigned.assert_not_called()

    def test_local_put_failure_marks_only_target_failed_and_keeps_ie(self):
        with patch.object(self.rt.llo.requests, "patch", return_value=response(409)), \
             patch.object(self.rt.routers.manager_utils, "set_service_component_status") as status, \
             patch.object(self.rt.routers.manager_utils, "set_service_component_ie") as assigned:
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                asyncio.run(self.rt.routers.update_service_component(SERVICE, self.allocation()))
        self.assertEqual(caught.exception.status_code, 409)
        status.assert_called_once_with(SERVICE, COMPONENT, FAILED)
        assigned.assert_not_called()

    def test_local_put_keeps_llo_error_when_failed_status_write_also_fails(self):
        with patch.object(self.rt.llo.requests, "patch", return_value=response(409)), \
             patch.object(self.rt.routers.manager_utils, "set_service_component_status",
                          side_effect=self.rt.loop.errors.ServiceUnavailableError("broker unavailable")):
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                asyncio.run(self.rt.routers.update_service_component(SERVICE, self.allocation()))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("Conflict", caught.exception.detail)

    def test_local_put_validates_existing_service_component_type_and_assignment(self):
        for changes, code in (({"id": "other"}, 404), ({"service": "other"}, 404),
                              ({"containerType": "Docker"}, 400),
                              ({"serviceComponentStatus": RUNNING}, 409),
                              ({"infrastructureElement": IE + "-other"}, 400)):
            with self.subTest(changes=changes), \
                 patch.object(self.rt.llo.requests, "patch") as send:
                self.rt.cb.return_value.query_entity.return_value = dict(self.persisted, **changes)
                with self.assertRaises(self.rt.routers.HTTPException) as caught:
                    asyncio.run(self.rt.routers.update_service_component(SERVICE, self.allocation()))
                self.assertEqual(caught.exception.status_code, code)
                send.assert_not_called()

    def test_local_put_rejects_native_conversion_job_and_overlay(self):
        network = self.rt.models.WgClientConf(Address="10.1.0.2", DNS="10.1.0.1", PublicKey="public",
            PrivateKey="private", Endpoint="host:51820", AllowedIPs="10.1.0.0/24")
        for obj, overlay in ((self.allocation(orchestration_type="ServiceComponentK8s"), None),
                             (self.allocation(isJob=True), None), (self.allocation(), network)):
            with self.subTest(kind=obj.orchestration_type, overlay=overlay), \
                 patch.object(self.rt.llo.requests, "patch") as send:
                with self.assertRaises(self.rt.routers.HTTPException) as caught:
                    asyncio.run(self.rt.routers.update_service_component(SERVICE, obj, overlay))
                self.assertEqual(caught.exception.status_code, 400)
                send.assert_not_called()

    def test_local_put_rejects_non_kubernetes_assigned_target(self):
        self.rt.cb.return_value.query_entity_attrs.return_value = {"containerTechnology": "Docker"}
        with patch.object(self.rt.llo.requests, "patch") as send:
            with self.assertRaises(self.rt.routers.HTTPException) as caught:
                asyncio.run(self.rt.routers.update_service_component(SERVICE, self.allocation()))
        self.assertEqual(caught.exception.status_code, 400)
        send.assert_not_called()

    def test_updating_component_counts_as_existing_for_get_and_create_guard(self):
        self.assertTrue(self.rt.continuum.check_service_component_exists(SERVICE, COMPONENT))

    def test_subset_update_routes_only_current_assignment_and_skips_untouched_ie(self):
        plan, route = self.plan()
        route.assert_called_once_with(IE)
        self.assertEqual(plan["updating_components"], [COMPONENT])
        self.assertEqual(plan["service_level_calls"], [])
        self.assertEqual(len(plan["component_level_calls"]), 1)
        operation = plan["component_level_calls"][0]
        self.assertEqual(operation["method_name"], "request_update_scompenent")
        self.assertEqual(operation["client"].api_url, "https://original-domain")
        self.assertEqual(operation["kwargs"]["scomponent_allocation"].infrastructure_element.id, IE)
        self.assertNotIn("overlay_conf", operation["kwargs"])

    def test_update_plan_rejects_missing_assignment_before_routing(self):
        msg = self.message()
        msg.service_component_allocations[0].new_allocated_service_component.ClearField("infrastructure_element")
        with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
            self.plan(msg)

    def test_subset_update_does_not_act_on_other_lifecycle_statuses(self):
        for state in ("Starting", "Removing", "Overload", "Failed", "Running"):
            with self.subTest(state=state), \
                 patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYED", False)), \
                 patch.object(self.rt.loop.continuum, "get_service_component_status", side_effect=lambda service_component_id: UPDATING if service_component_id == COMPONENT else "urn:ngsi-ld:ServiceComponentStatus:" + state), \
                 patch.object(self.rt.loop.continuum, "get_domain_url", return_value=("https://original-domain", "key")) as route:
                plan = self.rt.loop._build_execution_plan(self.message())
            route.assert_called_once_with(IE)
            self.assertEqual([entry["service_component_id"] for entry in plan["component_level_calls"]], [COMPONENT])

    def test_update_plan_rejects_native_type_and_missing_domain(self):
        with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
            self.plan(self.message(containerType="Docker"))
        with patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYED", False)), \
             patch.object(self.rt.loop.continuum, "get_service_component_status", return_value=UPDATING), \
             patch.object(self.rt.loop.continuum, "get_domain_url", return_value=None):
            with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                self.rt.loop._build_execution_plan(self.message(False))

    def test_plan_build_failure_marks_only_updating_target_without_service_reset(self):
        with patch.object(self.rt.loop.continuum, "get_service_component_status", side_effect=lambda identifier: UPDATING if identifier == COMPONENT else RUNNING), \
             patch.object(self.rt.loop.continuum, "set_service_component_status") as status, \
             patch.object(self.rt.loop.continuum, "set_service_status") as service_status:
            self.rt.loop._handle_plan_build_failure(self.message(), self.rt.loop.errors.InvalidArgumentError("missing route"))
        status.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT, scomponent_status=FAILED)
        service_status.assert_not_called()

    def test_update_execution_and_finalization_preserve_unrelated_component(self):
        for success in (True, False):
            with self.subTest(success=success):
                plan, _ = self.plan()
                client = plan["component_level_calls"][0]["client"]
                with patch.object(client, "request_update_scompenent", side_effect=None if success else self.rt.loop.errors.ConflictError("failed update")), \
                     patch.object(self.rt.loop.continuum, "set_service_component_status") as status, \
                     patch.object(self.rt.loop.continuum, "set_service_status") as service_status, \
                     patch.object(self.rt.loop.continuum, "set_service_component_ie") as assigned:
                    result = self.rt.loop._execute_execution_plan(plan)
                    self.rt.loop._finalize_execution_result(plan, result)
                status.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT,
                                               scomponent_status=RUNNING if success else FAILED)
                service_status.assert_not_called()
                assigned.assert_not_called()

    def test_plan_failure_still_marks_target_if_unrelated_status_read_fails(self):
        def lookup(identifier):
            if identifier == COMPONENT:
                return UPDATING
            raise self.rt.loop.errors.ResourceNotFoundError("unrelated metadata unavailable")
        with patch.object(self.rt.loop.continuum, "get_service_component_status", side_effect=lookup), \
             patch.object(self.rt.loop.continuum, "set_service_component_status") as status, \
             patch.object(self.rt.loop.continuum, "set_service_status") as service_status:
            self.rt.loop._handle_plan_build_failure(self.message(), self.rt.loop.errors.InvalidArgumentError("missing route"))
        status.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT, scomponent_status=FAILED)
        service_status.assert_not_called()

    def test_plan_failure_continues_after_one_target_status_write_fails(self):
        second = SERVICE + ":Component:second-chart"
        message = self.message()
        message.service_component_allocations.add().new_allocated_service_component.CopyFrom(
            protobuf_component(self.rt, id=second))
        with patch.object(self.rt.loop.continuum, "get_service_component_status", side_effect=lambda identifier: RUNNING if identifier == UNTOUCHED else UPDATING), \
             patch.object(self.rt.loop.continuum, "set_service_component_status",
                          side_effect=[self.rt.loop.errors.ServiceUnavailableError("first write failed"), None]) as status, \
             patch.object(self.rt.loop.continuum, "set_service_status") as service_status:
            self.rt.loop._handle_plan_build_failure(message, self.rt.loop.errors.InvalidArgumentError("missing route"))
        self.assertEqual([call.kwargs["scomponent_id"] for call in status.call_args_list], [COMPONENT, second])
        self.assertTrue(all(call.kwargs["scomponent_status"] == FAILED for call in status.call_args_list))
        service_status.assert_not_called()

    def test_finalization_continues_after_one_target_status_write_fails(self):
        second = SERVICE + ":Component:second-chart"
        plan = {"service_id": SERVICE, "action_type": "DEPLOYED",
                "updating_components": [COMPONENT, second]}
        for service_failure in (False, True):
            result = {"service_level_failure": service_failure,
                      "component_level_results": [] if service_failure else [
                          {"service_component_id": COMPONENT, "success": True},
                          {"service_component_id": second, "success": False}]}
            with self.subTest(service_failure=service_failure), \
                 patch.object(self.rt.loop.continuum, "set_service_component_status",
                              side_effect=[self.rt.loop.errors.ServiceUnavailableError("first write failed"), None]) as status, \
                 patch.object(self.rt.loop.continuum, "set_service_status") as service_status:
                self.rt.loop._finalize_execution_result(plan, result)
            self.assertEqual({call.kwargs["scomponent_id"] for call in status.call_args_list}, {COMPONENT, second})
            self.assertEqual(status.call_count, 2)
            service_status.assert_not_called()

    def test_initial_deploy_and_remove_dispatch_are_preserved(self):
        for state, method in (("Starting", "request_allocate_scompenent"), ("Removing", "request_deallocate_scompenent")):
            with self.subTest(state=state), \
                 patch.object(self.rt.loop.continuum, "get_service_action_type", return_value=("DEPLOYING" if state == "Starting" else "DESTROYING", False)), \
                 patch.object(self.rt.loop.continuum, "get_service_component_status", return_value="urn:ngsi-ld:ServiceComponentStatus:" + state), \
                 patch.object(self.rt.loop.continuum, "get_domain_url", return_value=("https://original-domain", "key")):
                plan = self.rt.loop._build_execution_plan(self.message(False))
            self.assertEqual(plan["component_level_calls"][0]["method_name"], method)
            self.assertEqual(plan["updating_components"], [])


if __name__ == "__main__":
    unittest.main()
