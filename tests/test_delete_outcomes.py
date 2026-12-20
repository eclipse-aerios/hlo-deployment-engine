"""DELETE confirmation and persistence through the local and central handlers."""
import asyncio
import unittest
from unittest.mock import patch

import requests

from test_helm_deployment import COMPONENT, SERVICE, IE, load_runtime


class DeleteOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.rt = self.enterContext(load_runtime())
        self.state = self.rt.continuum
        self.enterContext(patch.object(self.state, "check_service_component_exists", return_value=True))
        self.workload = self.enterContext(patch.object(self.state, "get_service_component_container_type"))
        self.enterContext(patch.object(self.state, "get_scompnent_hosting_ie", return_value=IE))
        self.backend = self.enterContext(patch.object(self.state, "get_ie_llo_type"))
        self.http = self.enterContext(patch.object(self.rt.llo.requests, "delete"))
        self.writer = self.rt.cb.return_value.patch_entity
        self.writer.return_value = 204
        self.status = self.rt.loop.aerOS_c.ServiceComponentStatusEnum

    def delete(self):
        return asyncio.run(self.rt.routers.deallocate_scomponents(SERVICE, COMPONENT))

    def test_only_confirmed_responses_finalize_each_backend(self):
        for kind in ("docker", "K8s", "helm"):
            self.workload.return_value = "HelmChart" if kind == "helm" else "Docker"
            self.backend.return_value = kind
            for code in (200, 204, 202, 400, 404, 500):
                with self.subTest(kind=kind, code=code):
                    self.writer.reset_mock()
                    self.http.return_value.status_code = code
                    if code in (200, 204):
                        self.assertEqual(self.delete(), {"status": "Service component deallocated"})
                        self.assertEqual([c.kwargs for c in self.writer.call_args_list], [
                            dict(entity_id=COMPONENT, upd_object={"serviceComponentStatus":
                                {"type": "Relationship", "object": self.status.FINISHED}}),
                            dict(entity_id=COMPONENT, upd_object={"infrastructureElement":
                                {"type": "Relationship", "object": "urn:ngsi-ld:null"}})])
                    else:
                        with self.assertRaises(self.rt.routers.HTTPException) as failure:
                            self.delete()
                        self.assertEqual(failure.exception.status_code, 502)
                        self.writer.assert_not_called()
                    self.assertTrue(self.http.call_args.args[0].endswith(
                        "/aeros-service-test-app-component-helm-chart?type=" + kind))

    def test_connection_error_and_timeout_leave_local_state_untouched(self):
        for error in (requests.ConnectionError(), requests.Timeout()):
            with self.subTest(error=type(error)):
                self.http.side_effect = error
                with self.assertRaises(self.rt.loop.errors.ServiceUnavailableError):
                    self.delete()
                self.writer.assert_not_called()

    def test_post_removal_write_failure_is_distinguishable_across_domain(self):
        errors = self.rt.loop.errors
        for responses in ([500], [204, 500], [207]):
            with self.subTest(responses=responses):
                self.http.return_value.status_code = 204
                self.writer.reset_mock()
                self.writer.side_effect = responses
                with self.assertRaises(self.rt.routers.HTTPException) as failure:
                    self.delete()
                self.assertEqual(self.writer.call_count, len(responses))
                self.assertEqual(failure.exception.status_code, 503)
                self.http.return_value.status_code = 503
                self.http.return_value.json.return_value = {"detail": failure.exception.detail}
                with self.assertRaises(errors.DeletePersistenceError):
                    self.rt.client.HLOALClient("https://domain.invalid").request_deallocate_scompenent(
                        COMPONENT, SERVICE)

    def test_mixed_delete_outcomes_and_unresolved_domain_writes(self):
        for unresolved in (False, True):
            with self.subTest(unresolved=unresolved):
                plan = dict(service_id=SERVICE, action_type="DESTROYING")
                result = {"component_level_results": [
                    {"service_component_id": "removed", "success": True},
                    {"service_component_id": "other", "success": False,
                     "delete_persistence_failed": unresolved}]}
                self.writer.reset_mock()
                if unresolved:
                    with self.assertRaises(self.rt.loop.errors.DeletePersistenceError):
                        self.rt.loop._finalize_execution_result(plan, result)
                    self.assertEqual([c.kwargs["entity_id"] for c in self.writer.call_args_list], ["removed"])
                else:
                    self.rt.loop._finalize_execution_result(plan, result)
                    changes = [c.kwargs["upd_object"] for c in self.writer.call_args_list]
                    self.assertEqual(changes[0]["serviceComponentStatus"]["object"], self.status.FINISHED)
                    self.assertEqual(changes[1]["serviceComponentStatus"]["object"], self.status.RUNNING)
                    self.assertEqual(changes[2]["actionType"]["value"], "DEPLOYED")

    def test_central_writer_failure_prevents_successful_finalization(self):
        plan = dict(service_id=SERVICE, action_type="DESTROYING")
        result = {"component_level_results": [{"service_component_id": COMPONENT, "success": True}]}
        for codes in ([500], [204, 500]):
            with self.subTest(codes=codes):
                self.writer.reset_mock()
                self.writer.side_effect = codes
                with self.assertRaises(self.rt.loop.errors.DeletePersistenceError):
                    self.rt.loop._finalize_execution_result(plan, result)
                self.assertEqual(self.writer.call_count, len(codes))
