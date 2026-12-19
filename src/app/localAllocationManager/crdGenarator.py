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
 Module to create CR for LLO API and thus for LLO
 Example:
    apiVersion: llo.aeros-project.eu/v1alpha1
    kind: ServiceComponentK8s
    metadata:
    labels:
        app.kubernetes.io/created-by: urn_ngsi-ld_LowLevelOrchestrator_NCSRD_01
        app.kubernetes.io/instance: urn_ngsi-ld_Service_05_Component_01
        app.kubernetes.io/managed-by: aeros-project.eu
        app.kubernetes.io/name: urn_ngsi-ld_Service_05_Component_01
        app.kubernetes.io/part-of: urn_ngsi-ld_Service_05
    name: urn-ngsi-ld-service-05-component-01
    spec:
    cliArgs:
    - key: -g
        value: daemon off;
    - key: -t
    envVars:
    - key: BACKEND_PORT
        value: '80'
    - key: BACKEND_HOST
        value: LOCALHOST
    image: nginx:latest
    ports:
    - number: 80
        protocol: TCP
    - number: 443
        protocol: TCP
    selectedIE: urn:ngsi-ld:IE:ncsrd-w1
"""
import json
from app.localAllocationManager.models import ServiceComponentAllocation, WgClientConf
from app.utils.tools import short_label, k8s_name
    # service_slug, instance_slug, _slug, _short_label


class CRDGenerator:
    """
    Class to generate CRD for LLO API
    """

    def __init__(self):
        self.data = {
            "apiVersion": "llo.aeros-project.eu/v1alpha1",
            "kind": "ServiceComponentK8s",
            "metadata": {
                "labels": {
                    "app.kubernetes.io/managed-by": "aeros-project.eu",
                },
            },
            "spec": {}
        }

    def generate_crd_object(self,
                            obj: ServiceComponentAllocation,
                            service_id: str,
                            obj_net: WgClientConf = None):
        """
        Return CRD for LLO API
        """
        # Considered for next version
        # svc_slug = service_slug(service_id)  # -> "aeros-sdk-app-d363"
        # inst_slug = instance_slug(
        #     obj.id)  # -> "aeros-sdk-app-d363-nginx-component

        self.data["spec"] = {}
        self.data["kind"] = obj.orchestration_type

        self.data["metadata"]["labels"][
            "app.kubernetes.io/name"] = short_label(obj.id)
        self.data["metadata"]["labels"][
            "app.kubernetes.io/instance"] = short_label(obj.id)
        self.data["metadata"]["labels"][
            "app.kubernetes.io/part-of"] = short_label(service_id)
        self.data["metadata"]["labels"][
            "app.kubernetes.io/created-by"] = short_label(obj.llo_id)

        # store the full URNs in annotations (no 63-char limit)
        # Considered for future implementations
        # self.data["metadata"].setdefault("annotations", {})
        # self.data["metadata"]["annotations"]["aeros.io/instance-urn"] = obj.id
        # self.data["metadata"]["annotations"][
        #     "aeros.io/service-urn"] = service_id

        # A lowercase RFC 1123 subdomain must consist of lower case alphanumeric characters, '-' or '.',
        # and must start and end with an alphanumeric character
        self.data["metadata"][
            "name"] = f'aeros-{k8s_name(obj.id.replace("urn:ngsi-ld:", ""))}' #f'aeros-{obj.id.replace("urn:ngsi-ld:", "").replace(":", "-").replace("_", "-").lower()}'
        # Specs
        self.data["spec"]["selectedIE"] = {}
        self.data["spec"]["selectedIE"][
            "id"] = obj.infrastructure_element.id  #replace("InfrastructureElement", "IE")
        self.data["spec"]["selectedIE"][
            "hostname"] = obj.infrastructure_element.hostname
        if obj.orchestration_type == "ServiceComponentHelm":
            if obj_net is not None or obj.isJob:
                raise ValueError("Helm workloads do not support HLO jobs or overlay networking")
            registry, separator, chart = obj.image.partition('|')
            chart_name, has_version, chart_tag = chart.partition(':')
            if not separator or not registry or not chart_name or (has_version and not chart_tag):
                raise ValueError("Helm chart reference must be repository|chart[:version]")
            # The Helm CR contract uses the IE as a domain reference, without node placement.
            self.data["spec"]["selectedIE"] = {"id": obj.infrastructure_element.id}
            self.data["spec"]["repoUrl"] = registry
            self.data["spec"]["chart"] = chart_name
            if has_version:
                self.data["spec"]["version"] = chart_tag
            if obj.namespace:
                self.data["spec"]["namespace"] = obj.namespace
            if obj.timeout:
                self.data["spec"]["timeout"] = obj.timeout
            if obj.isPrivate:
                self.data["spec"]["username"] = obj.repoUsername
                self.data["spec"]["password"] = obj.repoPassword
            values = [item.value for item in (obj.envVars or []) if item.key == "VALUES"]
            if len(values) > 1:
                raise ValueError("Helm workloads require at most one VALUES entry")
            value = values[0] if values and values[0] else '{}'
            if not isinstance(json.loads(value), dict):
                raise ValueError("Helm VALUES must contain a JSON object")
            self.data["spec"]["envVars"] = value
            return self.data
        self.data["spec"]["image"] = obj.image
        if obj.isPrivate:
            self.data["spec"]["imageRegistry"] = {
                "username": obj.repoUsername,
                "password": obj.repoPassword
            }
        self.data["spec"]["exposePorts"] = obj.exposePorts
        self.data["spec"]["isJob"] = obj.isJob
        self.data["spec"]["ports"] = []
        for port in obj.ports:
            port = {"number": port.number, "protocol": port.protocol}
            self.data["spec"]["ports"].append(port)
        self.data["spec"]["cliArgs"] = []
        for item in obj.cliArgs:
            if item.value:
                arg = {"key": item.key, "value": item.value}
            else:
                arg = {
                    "key": item.key,
                }
            # FIXME: Add them when they are real
            self.data["spec"]["cliArgs"].append(arg)
        self.data["spec"]["envVars"] = []
        for item in obj.envVars:
            if item.value:
                arg = {"key": item.key, "value": item.value}
            else:
                arg = {
                    "key": item.key,
                }
            self.data["spec"]["envVars"].append(arg)

        # FIXME: Should come as a TOSCA => NGSI-LD value
        if "pi" in self.data["spec"]["selectedIE"]["hostname"]:
            self.data["spec"]["privileged"] = True

        # Overlay (wg client) configuration
        network_conf = {}
        if obj_net is not None:
            network_conf["internalIp"] = obj_net.Address
            network_conf["dns"] = obj_net.DNS
            network_conf["privateKey"] = obj_net.PrivateKey
            network_conf["publicKey"] = obj_net.PublicKey
            network_conf["endpoint"] = obj_net.Endpoint
            network_conf["allowedIps"] = obj_net.AllowedIPs
            self.data["spec"]["networkOverlay"] = network_conf

        return self.data
