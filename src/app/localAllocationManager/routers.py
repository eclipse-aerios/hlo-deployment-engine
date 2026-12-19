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

'''
  Local Allocation Manager. 
  LCM of locally deployed service components. 
  Create YAML CR and submit to LLO REST API.
  Exposes aerOS REST API for local service component allocation.
  aerOS OpenAPI: https://aeros-public.pages.aeros-project.eu/openapis/#/hlo_al
'''
import asyncio
from contextlib import asynccontextmanager
import threading
import yaml
from fastapi import HTTPException, APIRouter, Request
from fastapi.responses import JSONResponse
from app.api_clients import k8s_shim_client
from app.localAllocationManager.models import ServiceComponentAllocation, \
    ServiceComponentParameters, ServiceComponentNotAllocated
from app.services import continuum as manager_utils
from app.services import native_update
from app.utils.tools import k8s_name
from app.api_clients.llo_api_client import LLORESTClient
from app.utils.log import get_app_logger
from app.utils import errors
from app.loop import run
from app.config import DEV
from app.localAllocationManager import crdGenarator
import app.localAllocationManager.models as LAModels
import app.app_models.aeros_continuum as aeros_c

logger = get_app_logger()

m2m_hlo_token = k8s_shim_client.get_m2m_hlo_token()


@asynccontextmanager
async def nats_loop(app):
    '''
    New thread for the NATS consumer
    '''
    thread = threading.Thread(target=lambda: asyncio.run(run()), args=())
    thread.daemon = True  # Optional: makes the thread terminate when the main process does
    thread.start()
    yield


router = APIRouter(lifespan=nats_loop)


def _update_http_error(exc):
    code = {
        errors.InvalidArgumentError: 400, errors.UnauthenticatedError: 401,
        errors.PermissionDeniedError: 403, errors.ResourceNotFoundError: 404,
        errors.ConflictError: 409, errors.ServiceUnavailableError: 503,
    }.get(type(exc), 502)
    return HTTPException(status_code=code, detail=str(exc))


@router.post("/hlo_al/services/{service_id}",
             responses={
                 200: {
                     "description": "service component allocated"
                 },
                 400: {
                     "description": "invalid Service component object"
                 },
                 409: {
                     "description": "service component already exist"
                 }
             })
async def allocate_service_component(
        service_id: str,
        service_component: ServiceComponentAllocation = None,
        scomponent_network_conf: LAModels.WgClientConf = None):
    '''
    Allocate new service component in the domain
    :param service_id: ID of the service to which new component belongs.
    :param service_component: of type ServiceComponentAllocation,service component parameters
    :return: Response message and status code.
    '''
    if DEV:
        logger.info("service component: %s", service_component)
        logger.info("networking info: %s", scomponent_network_conf)
    # Check service component does not already exist and runs
    # FIXME: Take care, check again!!
    # upd: again back (was removed, think again Race conditions)
    service_exists = manager_utils.check_service_component_exists(
        service_id=service_id, service_component_id=service_component.id)
    if service_exists:
        raise HTTPException(status_code=409,
                            detail="Service component already exists")

    if service_component.orchestration_type == "ServiceComponentHelm":
        if manager_utils.get_ie_llo_type(service_component.infrastructure_element.id) != "K8s":
            raise HTTPException(status_code=400, detail="Helm workloads require a Kubernetes target")

    # Request for CR yaml file
    crd_genarator = crdGenarator.CRDGenerator()
    try:
        yaml_json = crd_genarator.generate_crd_object(
            obj=service_component,
            obj_net=scomponent_network_conf,
            service_id=service_id)
    except ValueError as exc:
        if service_component.orchestration_type != "ServiceComponentHelm":
            raise
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    yaml_obj = yaml.dump(yaml_json)
    logger.info("YAML_Object: %s", yaml_obj)
    # Send for LLO REST API
    llo_client = LLORESTClient()
    try:
        status_code, deployment_response = llo_client.request_deployment(
            yaml_str=yaml_obj)
    except TypeError as er:
        logger.error("Error happned: %s", er)
        status_code = 400
        deployment_response = "Something bad happened"
    # Some logging
    logger.info('LLO REST API Response for service: %s, the component:',
                service_id)
    logger.info("Status code from update is: %s", status_code)
    logger.info("Response is: %s", deployment_response)
    # Update service component status in the aerOS contiunuum
    if status_code == 201:
        manager_utils.set_service_component_status(
            service_id=service_id,
            scomponent_id=service_component.id,
            scomponent_status=aeros_c.ServiceComponentStatusEnum.RUNNING)
        manager_utils.set_service_component_ie(
            service_id=service_id,
            scomponent_id=service_component.id,
            allocated_ie_id=service_component.infrastructure_element.id)
        # return {"status": "service component allocated"}
        return JSONResponse(
            status_code=201,
            content={
                "status":
                f"service component allocated for service component: : {service_id} "
            })
    else:
        manager_utils.set_service_component_status(
            service_id=service_id,
            scomponent_id=service_component.id,
            scomponent_status=aeros_c.ServiceComponentStatusEnum.FAILED)
        return JSONResponse(
            status_code=400,
            content={
                "status":
                f"Failed to allocate service component: {service_id} "
            })


@router.put("/hlo_al/services/{service_id}")
async def update_service_component(
        service_id: str, service_component: ServiceComponentAllocation,
        scomponent_network_conf: LAModels.WgClientConf = None,
        request: Request = None):
    """Update an existing assigned workload; acknowledgement is not readiness."""
    try:
        context = manager_utils.get_update_context(service_id, service_component.id)
        existing, backend = context["component"], context["backend"]
        if backend != "helm" and request is not None:
            # The shared CREATE model ignores unknown fields. For native UPDATE
            # inspect supplied JSON before that can hide unsupported operations.
            raw = await request.json()
            if (not isinstance(raw, dict)
                    or set(raw) - {"service_component", "scomponent_network_conf"}
                    or not isinstance(raw.get("service_component"), dict)
                    or set(raw["service_component"]) - set(ServiceComponentAllocation.model_fields)):
                raise errors.InvalidArgumentError("Unsupported native update fields")
        expected_type = {"helm": "ServiceComponentHelm", "docker": "ServiceComponentDocker",
                         "k8s": "ServiceComponentK8s"}[backend]
        if service_component.orchestration_type != expected_type:
            raise errors.InvalidArgumentError("PATCH cannot change workload or execution backend")
        infrastructure = context["infrastructure_element"]
        if (service_component.infrastructure_element.id != infrastructure["id"]
                or service_component.infrastructure_element.hostname != infrastructure["hostname"]
                or service_component.llo_id != context["llo"]["id"]):
            raise errors.InvalidArgumentError("PATCH cannot change the assigned infrastructure element or LLO")
        if context["service"].get("hasOverlay"):
            raise errors.InvalidArgumentError("Updates do not support HLO overlay networking")
        if backend == "helm":
            # Keep the existing local technology check and Helm generator contract.
            if manager_utils.get_ie_llo_type(infrastructure["id"]) != "K8s":
                raise errors.InvalidArgumentError("Helm workloads require a Kubernetes target")
            cr = crdGenarator.CRDGenerator().generate_crd_object(
                obj=service_component, service_id=service_id, obj_net=scomponent_network_conf)
            name, spec = cr["metadata"]["name"], cr["spec"]
        else:
            if scomponent_network_conf is not None:
                raise errors.InvalidArgumentError("Native PATCH cannot modify overlay configuration")
            spec = native_update.native_update_spec(service_component, existing, ports=context["ports"])
            name = f'aeros-{k8s_name(service_component.id.replace("urn:ngsi-ld:", ""))}'
    except errors.aeriosError as exc:
        raise _update_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        client = LLORESTClient()
        if backend == "helm":
            client.update_deployment(service_component_name=name,
                                     yaml_str=yaml.safe_dump(spec, sort_keys=False))
        else:
            client.update_deployment(service_component_name=name,
                                     yaml_str=yaml.safe_dump(spec, sort_keys=False),
                                     llo_type=backend)
    except errors.aeriosError as exc:
        try:
            manager_utils.set_service_component_status(
                service_id, service_component.id, aeros_c.ServiceComponentStatusEnum.FAILED)
        except Exception:
            logger.exception("Failed to record failed update for component %s", service_component.id)
        raise _update_http_error(exc) from exc

    manager_utils.set_service_component_status(
        service_id, service_component.id, aeros_c.ServiceComponentStatusEnum.RUNNING)
    return {"status": "Helm update submitted" if backend == "helm" else "Native update submitted"}


@router.get(
    "/hlo_al/services/{service_id}/service_components/{service_component_id}",
    responses={
        200: {
            "model": ServiceComponentParameters,
            "description": "service component allocation parameters updated"
        },
        404: {
            "description": "service component parameters",
            "model": ServiceComponentNotAllocated,
        }
    })
async def get_scomponent_parameters(service_id: str,
                                    service_component_id: str):
    '''
    Get the service component allocation parameters in the domain

    :param service_id: The ID of the service (path parameter).
    :param service_component_id: The ID of the service (path parameter).
    :return: Information about the service component.
    '''
    service_exists = manager_utils.check_service_component_exists(
        service_id=service_id, service_component_id=service_component_id)
    if not service_exists:
        raise HTTPException(status_code=404,
                            detail="Service Component not Allocated")
    llo_client = LLORESTClient()
    workload_type = manager_utils.get_service_component_container_type(service_component_id)
    if workload_type == "HelmChart":
        llo_type = "helm"
    else:
        hosting_ie = manager_utils.get_scompnent_hosting_ie(service_component_id)
        llo_type = manager_utils.get_ie_llo_type(hosting_ie)
    deployment_parametrs = llo_client.get_deployment_parameters(
        scomponent_id=service_component_id,
        llo_type=llo_type)
    if not deployment_parametrs:
        raise HTTPException(status_code=404,
                            detail="Service Component not Allocated [LLO]")
    return deployment_parametrs


@router.put(
    "/hlo_al/services/{service_id}/service_components/{service_component_id}",
    responses={
        200: {
            "description": "service component allocation parameters updated"
        },
        400: {
            "description": "invalid Service component parameters object"
        },
        404: {
            "description": "service component already exist",
            "model": ServiceComponentNotAllocated,
        }
    })
async def update_scomponent_parameters(service_id: str,
                                       service_component_id: str,
                                       parameters: ServiceComponentParameters):
    '''
    Update allocation parameters of an existing service component in the domain
    '''
    service_exists = manager_utils.check_service_component_exists(
        service_id=service_id, service_component_id=service_component_id)
    if not service_exists:
        raise HTTPException(status_code=404,
                            detail="Service Component not Allocated")

    # FIXME:Ask Rafa what it means update

    return {"status": "service component update"}


@router.delete(
    "/hlo_al/services/{service_id}/service_components/{service_component_id}",
    responses={
        200: {
            "description": "Service component deallocated"
        },
        404: {
            "model": ServiceComponentAllocation,
            "description": "Service Component not allocated"
        }
    })
async def deallocate_scomponents(service_id: str, service_component_id: str):
    '''
    Deallocate an existing service component in the domain
    '''
    # upd: again back (was removed, think again Race conditions)
    service_exists = manager_utils.check_service_component_exists(
        service_id=service_id, service_component_id=service_component_id)
    if not service_exists:
        raise HTTPException(status_code=404,
                            detail="Service Component not allocated")
    workload_type = manager_utils.get_service_component_container_type(service_component_id)
    if workload_type == "HelmChart":
        llo_type = "helm"
    else:
        hosting_ie = manager_utils.get_scompnent_hosting_ie(
            scomponent_id=service_component_id)
        llo_type = manager_utils.get_ie_llo_type(hosting_ie)

    llo_client = LLORESTClient()
    status_code = llo_client.request_delete_deployment(
        scomponent_id=service_component_id, llo_type=llo_type)

    if llo_type == "helm" and status_code not in (200, 204):
        raise HTTPException(status_code=502, detail="LLO failed to delete the Helm resource")

    # logger.info('LLO REST API Response for service: %s, the component:',
    #             service_id)
    # logger.info(service_component_id)
    logger.info("Response status from delete is %s", status_code)

    # TODO:
    # Check response from LLO, no response or status code is returned
    # if status_code == 200:

    # FIXME: We need to tell if it comes from deallocate, as at that case we whould not update service status
    # because it is a race condition with new HLO-LA who will update the last
    manager_utils.set_service_component_status(
        service_id=service_id,
        scomponent_id=service_component_id,
        scomponent_status=aeros_c.ServiceComponentStatusEnum.FINISHED)
    manager_utils.set_service_component_ie(service_id=service_id,
                                           scomponent_id=service_component_id,
                                           allocated_ie_id="urn:ngsi-ld:null")
    return {"status": "Service component deallocated"}


@router.delete("/hlo_al/services/{service_id}/overlay",
               responses={
                   200: {
                       "description": "Service overlay delete"
                   },
                   404: {
                       "description": "Service ovelray not destroyed"
                   }
               })
async def destroy_service_overlay(service_id: str):
    '''
    Destroy an existing service overlay domain
    This domain had recieved intial allocation request and thus provides overlay
    '''
    logger.info("Deleting overlay subnet allocated for %s", service_id)
    service_exists = manager_utils.check_service_exists(service_id=service_id)
    if not service_exists:
        raise HTTPException(status_code=404, detail="Service not found")
    k8s_shim_client.delete_wireguard_overlay_allocation(service_id=service_id)
