# Copyright (c) 2024 Contributors to the Eclipse Foundation
#
# See the NOTICE file(s) distributed with this work for additional
# information regarding copyright ownership.
#
# This program and the accompanying materials are made available under
# the terms of the Apache License, Version 2.0, which is available at
# https://www.apache.org/licenses/LICENSE-2.0
#
# SPDX-License-Identifier: Apache-2.0

"""
Component runtime control.
Subscribe to NATS and wait for events from HLO_ALLOCATOR msg.
"""
import ipaddress
import concurrent.futures

import nats
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, \
    RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError

from app.app_models import HLODeploymentEngineInput
from app.config import consumer_config, CONSUMER_TOPIC, STREAM_NAME, \
    STREAM_SUBJECTS, DEV
from app.services import continuum
from app.utils.log import get_app_logger
from app.utils import tools, errors
from app.api_clients.nats_client import parse_from_bytes
from app.api_clients.la_manager_client import HLOALClient, call_method
from app.localAllocationManager import models as LAModels
from app.api_clients import k8s_shim_client
from app.api_clients import llo_api_client
from app.app_models import aeros_continuum as aerOS_c
from app.utils.tools import generate_wireguard_server_url

if DEV:
    from app.config import DEV_HLO_AL_URL, DEV_HLO_AL_PORT

logger = get_app_logger()


async def _ensure_stream(js) -> None:
    '''
    Make sure the stream exists and covers CONSUMER_TOPIC (idempotent).
    '''
    subjects = list(STREAM_SUBJECTS)
    if CONSUMER_TOPIC and CONSUMER_TOPIC not in subjects:
        subjects.append(CONSUMER_TOPIC)

    try:
        info = await js.stream_info(STREAM_NAME)
    except NotFoundError:
        await js.add_stream(
            StreamConfig(
                name=STREAM_NAME,
                subjects=subjects,
                retention=RetentionPolicy.WORK_QUEUE,
                storage=StorageType.FILE,
            ))
        logger.info("NATS stream %s created with subjects %s", STREAM_NAME,
                    subjects)
        return

    existing = list(info.config.subjects or [])
    if CONSUMER_TOPIC and CONSUMER_TOPIC not in existing:
        info.config.subjects = existing + [CONSUMER_TOPIC]
        await js.update_stream(info.config)
        logger.info("NATS stream %s updated to include subject %s",
                    STREAM_NAME, CONSUMER_TOPIC)


async def run() -> None:
    """
    Start the NATS consumer runtime.

    This function owns the consumer lifecycle and restarts the consumer loop
    after unexpected failures, without using recursion.
    """
    while True:
        try:
            await _consume_forever()
        except KeyboardInterrupt:
            logger.info("NATS consumer interrupted by user")
            break
        except Exception:
            logger.exception(
                "NATS consumer loop crashed; restarting consumer")


async def _on_error(ex: Exception) -> None:
    logger.error("NATS client error: %s", ex)


async def _on_disconnected() -> None:
    logger.warning("NATS client disconnected")


async def _on_reconnected() -> None:
    logger.info("NATS client reconnected")


async def _consume_forever() -> None:
    """
    Pull from NATS forever and delegate each message to the message processor.
    """
    nc = await nats.connect(
        servers=consumer_config['bootstrap.servers'],
        name=consumer_config['client.id'],
        connect_timeout=consumer_config['connect.timeout'],
        max_reconnect_attempts=consumer_config['max.reconnect.attempts'],
        error_cb=_on_error,
        disconnected_cb=_on_disconnected,
        reconnected_cb=_on_reconnected,
    )
    try:
        js = nc.jetstream()
        await _ensure_stream(js)

        # NATS JetStream durable consumers are scoped to the stream, not
        # the subject, unlike Kafka's group.id (which is scoped per topic).
        # Derive the durable name from the subject itself so each service's
        # consumer on the shared HLO stream stays independent, with no
        # separate GROUP_ID knob needed.
        durable = f"{CONSUMER_TOPIC}-consumer"

        sub = await js.pull_subscribe(
            CONSUMER_TOPIC,
            durable=durable,
            stream=STREAM_NAME,
            config=ConsumerConfig(deliver_policy=DeliverPolicy.ALL,
                                  ack_policy=AckPolicy.EXPLICIT),
        )
        logger.info(
            "NATS consumer started and subscribed to subject %s",
            CONSUMER_TOPIC,
        )

        while True:
            try:
                msgs = await sub.fetch(1, timeout=1)
            except NatsTimeoutError:
                continue

            for msg in msgs:
                await _process_message(msg)
    finally:
        logger.info("Closing NATS consumer")
        await nc.drain()


async def _process_message(msg) -> None:
    """
    Per-message safety boundary.

    Expected app/domain failures should be handled inside _process_message_impl().
    This outer wrapper is only a last-resort guard so one unexpected bug does not
    crash the whole consumer loop.
    """
    try:
        await _process_message_impl(msg)
    except Exception:
        logger.exception(
            "Unexpected uncaught failure while processing NATS message")
        await msg.ack()


async def _process_message_impl(msg) -> None:
    event_data = msg.data
    logger.info("Message received: %s", event_data)

    if not event_data:
        logger.warning("Received empty message on NATS subject, skipping")
        await msg.ack()
        return

    input_protbuf_msg = parse_from_bytes(event_data)

    if not input_protbuf_msg.service_component_allocations:
        logger.warning(
            "Received message with no service_component_allocations, skipping: %s",
            input_protbuf_msg,
        )
        await msg.ack()
        return

    try:
        plan = _build_execution_plan(input_protbuf_msg)
        if DEV:
            logger.info("Execution plan built successfully: %s", plan)
    except errors.aeriosError as ex:
        logger.error("Execution plan build failed: %s", ex)
        _handle_plan_build_failure(input_protbuf_msg, ex)
        await msg.ack()
        return
    if DEV:
        logger.info("Service-level calls in plan: %d",
                    len(plan.get("service_level_calls", [])))
        logger.info("Component-level calls in plan: %d",
                    len(plan.get("component_level_calls", [])))
    result = _execute_execution_plan(plan)
    _finalize_execution_result(plan, result)

    await msg.ack()


def _handle_plan_build_failure(input_protbuf_msg, ex: Exception) -> None:
    """
    Handle failures that occur while building the execution plan.

    Recovery semantics depend on the orchestration action type:
      - DEPLOYING  -> mark affected components as FAILED
      - DESTROYING -> revert service/components to deployed/running state
    """
    try:
        allocations = input_protbuf_msg.service_component_allocations

        if not allocations:
            logger.error(
                "Plan build failed, but message had no service_component_allocations: %s",
                ex,
            )
            return

        first_service_component = allocations[
            0].new_allocated_service_component
        service_id = first_service_component.service.id

        updating = []
        for allocation in allocations:
            try:
                component_status = continuum.get_service_component_status(
                    allocation.new_allocated_service_component.id)
            except errors.aeriosError:
                logger.warning("Cannot read component status while identifying failed update targets")
                continue
            if component_status == aerOS_c.ServiceComponentStatusEnum.UPDATING:
                updating.append(allocation)
        if updating:
            for allocation in updating:
                _set_update_component_status(
                    service_id=service_id,
                    scomponent_id=allocation.new_allocated_service_component.id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.FAILED)
            return

        action_type, _has_overlay = continuum.get_service_action_type(
            service_id)

        logger.error(
            "Execution plan build failed for service %s during action %s: %s",
            service_id,
            action_type,
            ex,
        )

        if action_type == aerOS_c.ServiceActionTypeEnum.DEPLOYING:
            _handle_plan_build_failure_deploying(service_id, allocations)

        elif action_type == aerOS_c.ServiceActionTypeEnum.DESTROYING:
            _handle_plan_build_failure_destroying(service_id, allocations)

        else:
            logger.warning(
                "Plan build failure for service %s with unsupported/unclassified action type %s. "
                "Applying conservative component FAILED handling.",
                service_id,
                action_type,
            )
            _handle_plan_build_failure_deploying(service_id, allocations)

    except Exception:
        logger.exception("Unexpected error inside _handle_plan_build_failure")


def _handle_plan_build_failure_deploying(service_id, allocations) -> None:
    """
    Deployment planning failed before execution.
    Mark affected components as FAILED.
    """
    for allocation_component in allocations:
        scomponent_id = allocation_component.new_allocated_service_component.id

        try:
            continuum.set_service_component_status(
                service_id=service_id,
                scomponent_id=scomponent_id,
                scomponent_status=aerOS_c.ServiceComponentStatusEnum.FAILED,
            )
            logger.error(
                "Marked component %s as FAILED after deployment plan-build failure",
                scomponent_id,
            )
        except errors.aeriosError as status_ex:
            logger.error(
                "Failed to mark component %s as FAILED: %s",
                scomponent_id,
                status_ex,
            )
        except Exception:
            logger.exception(
                "Unexpected error while marking component %s as FAILED",
                scomponent_id,
            )

    # service-level rollback/finalization.
    continuum.set_service_status(service_id=service_id,
                                 action_type=aerOS_c.ServiceActionTypeEnum.
                                 HANDLED)  # check if we would need FAILED


def _handle_plan_build_failure_destroying(service_id, allocations) -> None:
    """
    Destroy planning failed before execution.
    Revert service/components back to deployed/running state.
    """
    for allocation_component in allocations:
        scomponent_id = allocation_component.new_allocated_service_component.id

        try:
            continuum.set_service_component_status(
                service_id=service_id,
                scomponent_id=scomponent_id,
                scomponent_status=aerOS_c.ServiceComponentStatusEnum.RUNNING,
            )
            logger.warning(
                "Reverted component %s to RUNNING after destroy plan-build failure",
                scomponent_id,
            )
        except errors.aeriosError as status_ex:
            logger.error(
                "Failed to revert component %s to RUNNING: %s",
                scomponent_id,
                status_ex,
            )
        except Exception:
            logger.exception(
                "Unexpected error while reverting component %s to RUNNING",
                scomponent_id,
            )

    # service-level revert to DEPLOYED
    continuum.set_service_status(
        service_id=service_id,
        action_type=aerOS_c.ServiceActionTypeEnum.DEPLOYED)


def _build_execution_plan(input_protbuf_msg: HLODeploymentEngineInput) -> dict:
    """
    Build an execution plan from the incoming protobuf message.

    This step computes what should be done, but does not yet perform the remote
    (de)allocation calls.
    """
    service_level_calls = []
    component_level_calls = []
    wg_server_object = []

    first_allocation_component = input_protbuf_msg.service_component_allocations[
        0]
    first_service_component = first_allocation_component.new_allocated_service_component

    if DEV:
        logger.info(
            "##################### service new_allocated_service_component: ########### %s",
            first_service_component,
        )

    orchestrated_service_id = first_service_component.service.id
    orchestration_action_type, has_overlay = continuum.get_service_action_type(
        orchestrated_service_id)
    component_statuses = {
        item.new_allocated_service_component.id: continuum.get_service_component_status(
            service_component_id=item.new_allocated_service_component.id)
        for item in input_protbuf_msg.service_component_allocations
    }
    updating_components = [identifier for identifier, status in component_statuses.items()
                           if status == aerOS_c.ServiceComponentStatusEnum.UPDATING]

    if updating_components and has_overlay:
        raise errors.InvalidArgumentError("Helm updates do not support HLO overlay networking")

    if (has_overlay and orchestration_action_type == aerOS_c.ServiceActionTypeEnum.DEPLOYING
            and any(item.new_allocated_service_component.containerType == "HelmChart"
                    for item in input_protbuf_msg.service_component_allocations)):
        raise errors.InvalidArgumentError("Helm workloads do not support HLO overlay networking")

    host_domain_pk = None
    host_domain_url = None
    allowed_ips = None
    wg_dns_server_overlay_ip = None
    peer_overlay_ip = None
    overall_service_error = False
    seen_updates = set()

    if has_overlay:
        logger.info(
            "Service %s has overlay, action type: %s",
            orchestrated_service_id,
            orchestration_action_type,
        )

        if orchestration_action_type == aerOS_c.ServiceActionTypeEnum.DEPLOYING:
            overlay_subnet = k8s_shim_client.allocate_subnet(
                service_id=orchestrated_service_id)
            logger.info(
                "Overlay subnet allocated for service %s: %s",
                orchestrated_service_id,
                overlay_subnet,
            )

            if not overlay_subnet:
                overall_service_error = True
                logger.error(
                    "Error while allocating subnet for service: %s",
                    orchestrated_service_id,
                )
            else:
                allowed_ips = overlay_subnet
                host_domain_url, host_domain_pk = continuum.get_host_domain()

                overlay_subnet_ip = ipaddress.ip_address(
                    overlay_subnet.split("/")[0])
                wg_dns_server_overlay_ip = overlay_subnet_ip + 1
                peer_overlay_ip = wg_dns_server_overlay_ip

        elif orchestration_action_type == aerOS_c.ServiceActionTypeEnum.DESTROYING:
            handler_domain_url = continuum.get_service_handler_domain_url(
                orchestrated_service_id)

            if DEV:
                logger.info("Using development HLO_AL")
                overlay_handler_client = HLOALClient(
                    f"{DEV_HLO_AL_URL}:{DEV_HLO_AL_PORT}")
            else:
                overlay_handler_client = HLOALClient(handler_domain_url)

            service_level_calls.append({
                "client": overlay_handler_client,
                "method_name": "request_destroy_service_overlay",
                "kwargs": {
                    "service_id": orchestrated_service_id
                },
            })

    for allocation_component in input_protbuf_msg.service_component_allocations:
        scomponent_id = allocation_component.new_allocated_service_component.id
        service_component_status = component_statuses[scomponent_id]
        if updating_components and service_component_status != aerOS_c.ServiceComponentStatusEnum.UPDATING:
            continue
        # A subset PATCH includes unrelated RUNNING components with no actionable
        # allocation metadata. Classify those before any IE or domain lookup.
        if service_component_status not in (
                aerOS_c.ServiceComponentStatusEnum.STARTING,
                aerOS_c.ServiceComponentStatusEnum.REMOVING,
                aerOS_c.ServiceComponentStatusEnum.OVERLOAD,
                aerOS_c.ServiceComponentStatusEnum.UPDATING):
            continue
        selected_ie_id = (allocation_component.new_allocated_service_component.
                          infrastructure_element.id)

        if service_component_status == aerOS_c.ServiceComponentStatusEnum.UPDATING:
            if not selected_ie_id:
                raise errors.InvalidArgumentError("Updates require the existing assigned IE")
            if scomponent_id in seen_updates:
                raise errors.InvalidArgumentError("Multiple updates target the same component identity")
            seen_updates.add(scomponent_id)
            update_context = continuum.get_update_context(orchestrated_service_id, scomponent_id)
            if selected_ie_id != update_context["infrastructure_element"]["id"]:
                raise errors.InvalidArgumentError("PATCH cannot change the assigned infrastructure element")

        if DEV:
            logger.info(
                "COMPONENT RECEIVED %s: %s",
                scomponent_id,
                allocation_component,
            )

        domain_info = continuum.get_domain_url(selected_ie_id)
        if isinstance(domain_info, tuple):
            selected_domain_url, selected_domain_pk = domain_info
        else:
            selected_domain_url = domain_info
            selected_domain_pk = None

        if (service_component_status == aerOS_c.ServiceComponentStatusEnum.UPDATING
                and not selected_domain_url):
            raise errors.InvalidArgumentError("Assigned Helm IE has no destination domain")

        if DEV:
            logger.info("Using development HLO_AL")
            local_allocation_client = HLOALClient(
                f"{DEV_HLO_AL_URL}:{DEV_HLO_AL_PORT}")
        else:
            local_allocation_client = HLOALClient(selected_domain_url)

        logger.info(
            "Service component status received for %s: %s",
            scomponent_id,
            service_component_status,
        )

        if service_component_status == aerOS_c.ServiceComponentStatusEnum.UPDATING:
            # All updates are validated while building the complete plan. The
            # client repeats the check against current state before domain PUT.
            local_allocation_client._update_parameters(
                allocation_component.new_allocated_service_component,
                orchestrated_service_id, context=update_context)
            component_level_calls.append({
                "client": local_allocation_client,
                "method_name": "request_update_scompenent",
                "service_component_id": scomponent_id,
                "kwargs": {
                    "service_id": orchestrated_service_id,
                    "scomponent_allocation": allocation_component.new_allocated_service_component,
                },
            })

        elif service_component_status == aerOS_c.ServiceComponentStatusEnum.REMOVING:
            logger.info("Deallocating %s: %s", scomponent_id,
                        allocation_component)
            component_level_calls.append({
                "client": local_allocation_client,
                "method_name": "request_deallocate_scompenent",
                "service_component_id": scomponent_id,
                "kwargs": {
                    "service_id": "",
                    "service_component_id": scomponent_id,
                },
            })

        elif service_component_status == aerOS_c.ServiceComponentStatusEnum.STARTING:
            if overall_service_error:
                logger.error("Setting %s to failed", scomponent_id)
                continuum.set_service_component_status(
                    service_id=orchestrated_service_id,
                    scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.
                    FAILED,
                )
            else:
                logger.info(
                    "Service component to be allocated %s: %s",
                    scomponent_id,
                    allocation_component,
                )

                if has_overlay:
                    scomponent_private_key, scomponent_public_key = (
                        tools.generate_wireguard_keys())
                    peer_overlay_ip += 1
                    scomponent_name = scomponent_id.split(":")[-1]

                    conf = {
                        "Address":
                        str(peer_overlay_ip),
                        "DNS":
                        str(wg_dns_server_overlay_ip),
                        "PublicKey":
                        host_domain_pk,
                        "Endpoint":
                        generate_wireguard_server_url(
                            host_domain_url=host_domain_url),
                        "AllowedIPs":
                        allowed_ips,
                        "PrivateKey":
                        scomponent_private_key,
                    }

                    remote_wg_client_conf = LAModels.WgClientConf(**conf)
                    wg_server_object.append({
                        "name":
                        scomponent_name,
                        "peer_public_key":
                        scomponent_public_key,
                        "peer_overlay_ip":
                        str(peer_overlay_ip),
                    })
                else:
                    remote_wg_client_conf = {}

                component_level_calls.append({
                    "client": local_allocation_client,
                    "method_name": "request_allocate_scompenent",
                    "service_component_id": scomponent_id,
                    "kwargs": {
                        "service_id": "",
                        "scomponent_allocation":
                        allocation_component.new_allocated_service_component,
                        "overlay_conf": remote_wg_client_conf,
                    },
                })
                if DEV:
                    logger.info("Component-level allocate call added for %s",
                                scomponent_id)
                    logger.info("Component-level allocate call details: %s",
                                component_level_calls[-1])

        elif service_component_status == aerOS_c.ServiceComponentStatusEnum.OVERLOAD:
            logger.info(
                "Overload, reallocating service component %s: %s",
                scomponent_id,
                allocation_component,
            )

            overloaded_ie_id = (
                allocation_component.old_allocated_infrastructure_element.id)
            overloaded_domain_info = continuum.get_domain_url(overloaded_ie_id)
            if isinstance(overloaded_domain_info, tuple):
                overloaded_selected_domain_url = overloaded_domain_info[0]
            else:
                overloaded_selected_domain_url = overloaded_domain_info

            overloaded_local_allocation_client = HLOALClient(
                overloaded_selected_domain_url)

            component_level_calls.append((
                overloaded_local_allocation_client,
                "request_deallocate_scompenent",
                {
                    "service_id": "",
                    "service_component_id": scomponent_id,
                },
            ))

            remote_wg_client_conf = llo_api_client.LLORESTClient(
            ).get_network_overlay_deployment_parameters(
                scomponent_id=scomponent_id,
                llo_type=continuum.get_ie_llo_type(overloaded_ie_id, is_ie_local=False))

            if DEV:
                logger.info(
                    "Networking object for re-allocation: %s",
                    remote_wg_client_conf,
                )

            component_level_calls.append((
                local_allocation_client,
                "request_allocate_scompenent",
                {
                    "service_id":
                    "",
                    "scomponent_allocation":
                    (allocation_component.new_allocated_service_component),
                    "overlay_conf":
                    remote_wg_client_conf,
                },
            ))

        else:
            logger.info(
                "Could not classify service component status received: %s",
                service_component_status,
            )

    response_object = {
        "service_id": orchestrated_service_id,
        "action_type": orchestration_action_type,
        "has_overlay": has_overlay,
        "wg_server_object": wg_server_object,
        "wg_dns_server_overlay_ip": wg_dns_server_overlay_ip,
        "service_level_calls": service_level_calls,
        "component_level_calls": component_level_calls,
        "updating_components": updating_components,
    }

    if DEV:
        logger.info("Execution plan built: %s", response_object)

    return response_object


def _execute_execution_plan(plan):
    """
    Execute the already-built plan and return structured execution results.

    Semantics:
      - local service-level prerequisite (WG setup) runs first
      - remote service-level calls run sequentially
      - component-level calls run in parallel
    """
    if DEV:
        logger.info("Executing plan for service %s, action %s is: %s",
                    plan["service_id"], plan["action_type"], plan)
    result = {
        "service_level_failure": False,
        "service_level_results": [],
        "component_level_results": [],
    }

    service_id = plan["service_id"]

    # A. Local service-level prerequisite: WG server setup
    if plan.get("wg_server_object"):
        logger.info("Setting up local wireguard server for service %s",
                    service_id)

        wg_server_object = list(plan["wg_server_object"])
        wg_server_object.append({
            "name":
            "WG server",
            "peer_public_key":
            "we_do_not_care_about_this",
            "peer_overlay_ip":
            str(plan["wg_dns_server_overlay_ip"]),
            "is_master":
            True,
        })

        try:
            k8s_shim_client.setup_wireguard_server(
                service_id=service_id,
                wg_clients=wg_server_object,
            )
            result["service_level_results"].append({
                "success": True,
                "operation": "setup_wireguard_server",
                "error": None,
            })
        except errors.aeriosError as ex:
            logger.error(
                "Wireguard server setup failed for service %s: %s",
                service_id,
                ex,
            )
            result["service_level_results"].append({
                "success": False,
                "operation": "setup_wireguard_server",
                "error": str(ex),
            })
            result["service_level_failure"] = True
            return result
        except Exception as ex:
            logger.exception(
                "Unexpected WG server setup failure for service %s",
                service_id,
            )
            result["service_level_results"].append({
                "success": False,
                "operation": "setup_wireguard_server",
                "error": str(ex),
            })
            result["service_level_failure"] = True
            return result

    # B. Remote service-level calls (sequential)
    for call in plan.get("service_level_calls", []):
        client = call["client"]
        method_name = call["method_name"]
        kwargs = call["kwargs"]

        logger.info(
            "Executing service-level remote call %s for service %s",
            method_name,
            service_id,
        )

        try:
            call_method(client, method_name, kwargs)

            result["service_level_results"].append({
                "success": True,
                "operation": method_name,
                "error": None,
            })

        except errors.aeriosError as ex:
            logger.error(
                "Service-level remote call failed for service %s via %s.%s: %s",
                service_id,
                type(client).__name__,
                method_name,
                ex,
            )
            result["service_level_results"].append({
                "success": False,
                "operation": method_name,
                "error": str(ex),
            })
            result["service_level_failure"] = True
            return result

        except Exception as ex:
            logger.exception(
                "Unexpected service-level remote call failure for service %s via %s.%s",
                service_id,
                type(client).__name__,
                method_name,
            )
            result["service_level_results"].append({
                "success": False,
                "operation": method_name,
                "error": str(ex),
            })
            result["service_level_failure"] = True
            return result

    # C. Component-level calls (parallel)
    component_calls = plan.get("component_level_calls", [])

    if component_calls:
        logger.info(
            "Executing %d component-level remote call(s) for service %s",
            len(component_calls),
            service_id,
        )

        with concurrent.futures.ThreadPoolExecutor() as executor:
            future_to_call = {
                executor.submit(
                    call_method,
                    call["client"],
                    call["method_name"],
                    call["kwargs"],
                ):
                call
                for call in component_calls
            }

            for future in concurrent.futures.as_completed(future_to_call):
                call = future_to_call[future]
                method_name = call["method_name"]
                scomponent_id = call["service_component_id"]

                try:
                    call_result = future.result()

                    logger.info(
                        "Component-level remote call succeeded for component %s via %s: %s",
                        scomponent_id,
                        method_name,
                        call_result,
                    )

                    result["component_level_results"].append({
                        "service_component_id":
                        scomponent_id,
                        "success":
                        True,
                        "operation":
                        method_name,
                        "error":
                        None,
                    })

                except errors.aeriosError as ex:
                    logger.error(
                        "Component-level remote call failed for component %s via %s: %s",
                        scomponent_id,
                        method_name,
                        ex,
                    )
                    result["component_level_results"].append({
                        "service_component_id":
                        scomponent_id,
                        "success":
                        False,
                        "operation":
                        method_name,
                        "error":
                        str(ex),
                    })

                except Exception as ex:
                    logger.exception(
                        "Unexpected component-level remote call failure for component %s via %s",
                        scomponent_id,
                        method_name,
                    )
                    result["component_level_results"].append({
                        "service_component_id":
                        scomponent_id,
                        "success":
                        False,
                        "operation":
                        method_name,
                        "error":
                        str(ex),
                    })

    return result


def _set_update_component_status(service_id, scomponent_id, scomponent_status):
    """Keep one failed broker write from suppressing other update results."""
    try:
        continuum.set_service_component_status(
            service_id=service_id, scomponent_id=scomponent_id,
            scomponent_status=scomponent_status)
    except Exception:
        logger.exception("Failed to record update result for component %s", scomponent_id)


def _finalize_execution_result(plan, result) -> None:
    """
    Finalize service/component status after execution.
    """
    service_id = plan["service_id"]
    action_type = plan["action_type"]

    updating = set(plan.get("updating_components", []))
    if updating:
        # PATCH has no service-level placement/finalization action. Its results
        # affect only the requested components; local PUT already preserved IEs.
        for item in result.get("component_level_results", []):
            if item["service_component_id"] in updating:
                _set_update_component_status(
                    service_id=service_id,
                    scomponent_id=item["service_component_id"],
                    scomponent_status=(aerOS_c.ServiceComponentStatusEnum.RUNNING
                                      if item["success"]
                                      else aerOS_c.ServiceComponentStatusEnum.FAILED))
        if result.get("service_level_failure"):
            for scomponent_id in updating:
                _set_update_component_status(
                    service_id=service_id, scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.FAILED)
        return

    # 1. Fatal service-level failure
    if result.get("service_level_failure"):
        logger.error(
            "Service-level execution failure for service %s during action %s",
            service_id,
            action_type,
        )

        if action_type == aerOS_c.ServiceActionTypeEnum.DEPLOYING:
            _mark_all_planned_components_failed(plan)
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.FINISHED,
            )

        elif action_type == aerOS_c.ServiceActionTypeEnum.DESTROYING:
            _revert_all_planned_components_to_running(plan)
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.DEPLOYED,
            )

        else:
            logger.warning(
                "Unhandled action type %s for service-level failure on service %s. "
                "Applying conservative FAILED handling.",
                action_type,
                service_id,
            )
            _mark_all_planned_components_failed(plan)

        return

    # 2. Partial / full component-level results
    succeeded_components = []
    failed_components = []

    for item in result.get("component_level_results", []):
        if item["success"]:
            succeeded_components.append(item["service_component_id"])
        else:
            failed_components.append(item["service_component_id"])

    if action_type == aerOS_c.ServiceActionTypeEnum.DEPLOYING:
        for scomponent_id in succeeded_components:
            try:
                continuum.set_service_component_status(
                    service_id=service_id,
                    scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.
                    RUNNING,
                )
            except Exception:
                logger.exception(
                    "Failed to mark component %s as RUNNING after deploy success",
                    scomponent_id,
                )

        for scomponent_id in failed_components:
            try:
                continuum.set_service_component_status(
                    service_id=service_id,
                    scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.
                    FAILED,
                )
            except Exception:
                logger.exception(
                    "Failed to mark component %s as FAILED after deploy failure",
                    scomponent_id,
                )

        if failed_components:
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.FINISHED,
            )
        else:
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.DEPLOYED,
            )

    elif action_type == aerOS_c.ServiceActionTypeEnum.DESTROYING:
        for scomponent_id in succeeded_components:
            try:
                continuum.set_service_component_status(
                    service_id=service_id,
                    scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.
                    FINISHED,
                )
            except Exception:
                logger.exception(
                    "Failed to mark component %s as REMOVED after destroy success",
                    scomponent_id,
                )

        for scomponent_id in failed_components:
            try:
                continuum.set_service_component_status(
                    service_id=service_id,
                    scomponent_id=scomponent_id,
                    scomponent_status=aerOS_c.ServiceComponentStatusEnum.
                    RUNNING,
                )
            except Exception:
                logger.exception(
                    "Failed to revert component %s to RUNNING after destroy failure",
                    scomponent_id,
                )

        if failed_components:
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.DEPLOYED,
            )
        else:
            continuum.set_service_status(
                service_id=service_id,
                action_type=aerOS_c.ServiceActionTypeEnum.FINISHED,
            )

    else:
        logger.warning(
            "Unhandled action type %s while finalizing execution result for service %s",
            action_type,
            service_id,
        )


def _mark_all_planned_components_failed(plan) -> None:
    service_id = plan["service_id"]

    for call in plan.get("component_level_calls", []):
        scomponent_id = call["service_component_id"]
        try:
            continuum.set_service_component_status(
                service_id=service_id,
                scomponent_id=scomponent_id,
                scomponent_status=aerOS_c.ServiceComponentStatusEnum.FAILED,
            )
        except Exception:
            logger.exception(
                "Failed to mark component %s as FAILED for service %s",
                scomponent_id,
                service_id,
            )


def _revert_all_planned_components_to_running(plan) -> None:
    service_id = plan["service_id"]

    for call in plan.get("component_level_calls", []):
        scomponent_id = call["service_component_id"]
        try:
            continuum.set_service_component_status(
                service_id=service_id,
                scomponent_id=scomponent_id,
                scomponent_status=aerOS_c.ServiceComponentStatusEnum.RUNNING,
            )
        except Exception:
            logger.exception(
                "Failed to revert component %s to RUNNING for service %s",
                scomponent_id,
                service_id,
            )
