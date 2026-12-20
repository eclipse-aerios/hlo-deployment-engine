"""Offline JetStream delivery through the Deployment Engine's real planner."""
import asyncio
import os
import unittest
from unittest.mock import Mock, call, patch

from fastapi import FastAPI
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import ConnectionClosedError, NoServersError, TimeoutError as NatsTimeout
from nats.js import JetStreamContext
from nats.js.api import AckPolicy, DeliverPolicy, RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError

from test_helm_deployment import COMPONENT, SERVICE, load_runtime, protobuf_component

SUBJECT = "allocator2deployment"
SERVER = "nats://offline.invalid:4222"


class ConsumerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CONSUMER_TOPIC=SUBJECT,
                                     BOOTSTRAP_SERVERS=SERVER, STREAM_NAME="HLO",
                                     STREAM_SUBJECTS="fe2data,data2allocator"))
        self.rt = self.enterContext(load_runtime())
        self.loop = self.rt.loop
        self.nc = Mock(spec=Client)
        self.js = Mock(spec=JetStreamContext)
        self.nc.jetstream.return_value = self.js
        self.js.stream_info.side_effect = NotFoundError()
        self.connect = self.enterContext(patch.object(self.loop.nats, "connect", return_value=self.nc))
        self.fetch = self.js.pull_subscribe.return_value.fetch
        envelope = self.rt.envelopes.HLODeploymentEngineInput()
        envelope.service_component_allocations.add().new_allocated_service_component.CopyFrom(
            protobuf_component(self.rt))
        self.wire = envelope.SerializeToString()
        self.status = self.loop.aerOS_c.ServiceComponentStatusEnum

    def delivery(self, reply="ack.1"):
        return Msg(self.nc, subject=SUBJECT, reply=reply, data=self.wire)

    async def test_one_consumer_thread_per_application(self):
        app = FastAPI()
        app.include_router(self.rt.routers.router)
        with patch.object(self.rt.routers.threading, "Thread") as thread:
            async with app.router.lifespan_context(app):
                thread.assert_called_once()
                thread.return_value.start.assert_called_once_with()

    async def test_subscription_timeout_create_finalization_and_redelivery(self):
        self.fetch.side_effect = [NatsTimeout(), [self.delivery()], [self.delivery("ack.2")],
                                  asyncio.CancelledError()]
        state = self.loop.continuum
        with (patch.object(state, "get_service_action_type",
                           side_effect=[("DEPLOYING", False), ("DEPLOYED", False)]),
              patch.object(state, "get_service_component_status",
                           side_effect=[self.status.STARTING, self.status.RUNNING]),
              patch.object(state, "get_domain_url", return_value=("https://domain", "key")),
              patch.object(state, "set_service_component_status") as component,
              patch.object(state, "set_service_status") as service,
              patch.object(self.loop, "call_method") as dispatch):
            events = Mock()
            events.attach_mock(component, "component")
            events.attach_mock(service, "service")
            events.attach_mock(self.nc.publish, "ack")
            with self.assertRaises(asyncio.CancelledError):
                await self.loop._consume_forever()
        self.connect.assert_awaited_once_with(
            servers=SERVER, name="python-consumer", connect_timeout=5,
            max_reconnect_attempts=5, error_cb=self.loop._on_error,
            disconnected_cb=self.loop._on_disconnected, reconnected_cb=self.loop._on_reconnected)
        self.js.stream_info.assert_awaited_once_with("HLO")
        stream = self.js.add_stream.await_args.args[0]
        self.assertEqual((stream.name, stream.subjects, stream.storage, stream.retention),
                         ("HLO", ["fe2data", "data2allocator", SUBJECT], StorageType.FILE,
                          RetentionPolicy.WORK_QUEUE))
        sub = self.js.pull_subscribe.await_args
        self.assertEqual(sub.args, (SUBJECT,))
        self.assertEqual((sub.kwargs["durable"], sub.kwargs["stream"]),
                         ("allocator2deployment-consumer", "HLO"))
        config = sub.kwargs["config"]
        self.assertEqual((config.deliver_policy, config.ack_policy),
                         (DeliverPolicy.ALL, AckPolicy.EXPLICIT))
        self.assertEqual(self.fetch.await_args_list, [call(1, timeout=1)] * 4)
        dispatch.assert_called_once()
        _, method, params = dispatch.call_args.args
        self.assertEqual(method, "request_allocate_scompenent")
        self.assertEqual(params["scomponent_allocation"], protobuf_component(self.rt))
        self.assertEqual(events.mock_calls, [
            call.component(service_id=SERVICE, scomponent_id=COMPONENT, scomponent_status=self.status.RUNNING),
            call.service(service_id=SERVICE, action_type="DEPLOYED"),
            call.ack("ack.1"), call.ack("ack.2")])
        self.nc.drain.assert_awaited_once_with()

    async def test_existing_stream_preserves_other_subjects(self):
        info = self.js.stream_info
        info.side_effect = None
        info.return_value.config = StreamConfig(name="HLO", subjects=["other"])
        await self.loop._ensure_stream(self.js)
        await self.loop._ensure_stream(self.js)
        self.js.update_stream.assert_awaited_once_with(info.return_value.config)
        self.assertEqual(info.return_value.config.subjects, ["other", SUBJECT])
        self.js.add_stream.assert_not_awaited()

    async def test_reconnect_after_initial_and_fetch_failures_drains_each_connection(self):
        self.connect.side_effect = [NoServersError(), self.nc, self.nc]
        self.fetch.side_effect = [ConnectionClosedError(), asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await self.loop.run()
        self.assertEqual(self.connect.await_count, 3)
        self.assertEqual(self.js.pull_subscribe.await_count, 2)
        self.assertEqual(self.nc.drain.await_count, 2)

    async def test_empty_malformed_and_no_allocations_ack_without_dispatch(self):
        with patch.object(self.loop, "_build_execution_plan") as build:
            for data in (b"", b"\xff", b"\x10\x01"):
                msg = self.delivery()
                msg.data = data
                await self.loop._process_message(msg)
            build.assert_not_called()
        self.assertEqual(self.nc.publish.await_args_list, [call("ack.1")] * 3)

    async def test_plan_error_runs_recovery_and_unexpected_failure_is_also_acked(self):
        error = self.loop.errors.InvalidArgumentError("invalid allocation")
        with (patch.object(self.loop, "_build_execution_plan", side_effect=[error, RuntimeError()]),
              patch.object(self.loop, "_handle_plan_build_failure") as recover,
              patch.object(self.loop, "_execute_execution_plan") as execute):
            await self.loop._process_message(self.delivery())
            recover.assert_called_once_with(self.loop.parse_from_bytes(self.wire), error)
            await self.loop._process_message(self.delivery("ack.2"))
            recover.assert_called_once()
            execute.assert_not_called()
        self.assertEqual(self.nc.publish.await_args_list, [call("ack.1"), call("ack.2")])

    async def test_persistent_ack_failure_escapes_after_guard_without_reexecuting(self):
        self.nc.publish.side_effect = ConnectionClosedError()
        with (patch.object(self.loop, "_build_execution_plan", return_value={}),
              patch.object(self.loop, "_execute_execution_plan") as execute,
              patch.object(self.loop, "_finalize_execution_result") as finalize,
              self.assertRaises(ConnectionClosedError)):
            await self.loop._process_message(self.delivery())
        execute.assert_called_once_with({})
        finalize.assert_called_once_with({}, execute.return_value)
        self.assertEqual(self.nc.publish.await_count, 2)

    async def test_failed_create_and_delete_outcomes(self):
        state = self.loop.continuum
        for action, initial, failed, final, service_action in (
                ("DEPLOYING", self.status.STARTING, True, self.status.FAILED, "FINISHED"),
                ("DESTROYING", self.status.REMOVING, True, self.status.RUNNING, "DEPLOYED"),
                ("DESTROYING", self.status.REMOVING, False, self.status.FINISHED, "FINISHED")):
            with (self.subTest(action=action, failed=failed),
                  patch.object(state, "get_service_action_type", return_value=(action, False)),
                  patch.object(state, "get_service_component_status", return_value=initial),
                  patch.object(state, "get_domain_url", return_value=("https://domain", "key")),
                  patch.object(state, "set_service_component_status") as component,
                  patch.object(state, "set_service_status") as service,
                  patch.object(self.loop, "call_method") as dispatch):
                if failed:
                    dispatch.side_effect = self.loop.errors.ServiceUnavailableError()
                self.nc.publish.reset_mock()
                await self.loop._process_message(self.delivery())
                dispatch.assert_called_once()
                if action == "DESTROYING":
                    self.assertEqual(dispatch.call_args.args[1], "request_deallocate_scompenent")
                    self.assertEqual(dispatch.call_args.args[2]["service_component_id"], COMPONENT)
                component.assert_called_once_with(service_id=SERVICE, scomponent_id=COMPONENT,
                                                  scomponent_status=final, **({"check_delete_write": True} if action == "DESTROYING" else {}))
                service.assert_called_once_with(service_id=SERVICE, action_type=service_action, **({"check_delete_write": True} if action == "DESTROYING" else {}))
                self.nc.publish.assert_awaited_once_with("ack.1")

    async def test_unresolved_delete_is_acknowledged_without_service_finalization(self):
        # The existing ACK policy avoids replaying a possibly completed removal.
        # Orion-LD reconciliation is separate from LLO execution.
        state = self.loop.continuum
        for failure_at in ("domain", "component", "service"):
            with (self.subTest(failure_at=failure_at),
                  patch.object(state, "get_service_action_type", return_value=("DESTROYING", False)),
                  patch.object(state, "get_service_component_status", return_value=self.status.REMOVING),
                  patch.object(state, "get_domain_url", return_value=("https://domain", "key")),
                  patch.object(state, "set_service_component_status") as component,
                  patch.object(state, "set_service_status") as service,
                  patch.object(self.loop, "call_method") as dispatch):
                writer = {"domain": dispatch, "component": component, "service": service}[failure_at]
                writer.side_effect = self.loop.errors.DeletePersistenceError("Orion-LD rejected the write")
                self.nc.publish.reset_mock()

                msg = self.delivery()
                await self.loop._process_message(msg)

                dispatch.assert_called_once()
                self.assertTrue(msg.is_acked)
                self.nc.publish.assert_awaited_once_with("ack.1")
                if failure_at == "domain":
                    component.assert_not_called()
                else:
                    component.assert_called_once_with(
                        service_id=SERVICE, scomponent_id=COMPONENT,
                        scomponent_status=self.status.FINISHED, check_delete_write=True)
                if failure_at == "service":
                    service.assert_called_once_with(
                        service_id=SERVICE, action_type="FINISHED", check_delete_write=True)
                else:
                    service.assert_not_called()
