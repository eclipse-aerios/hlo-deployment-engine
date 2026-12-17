# Contributing to Eclipse aeriOS

Thanks for your interest in this project.

## Project description

Eclipse aeriOS is an open-source, distributed Meta-Operating System (Meta-OS) for the Cloud-Edge-IoT continuum. It provides a unified abstraction, management and orchestration layer over heterogeneous and geographically distributed computing infrastructures, enabling the deployment and lifecycle management of workloads across cloud, edge and IoT environments.

Rather than replacing existing infrastructure and runtime technologies, Eclipse aeriOS builds upon them to enable interoperability, resource federation and decentralized orchestration across multiple administrative domains.

Its architecture follows the principle of **"appear centralized, act distributed"**: users interact with a unified view of the continuum, while resource management, orchestration and operational decisions are distributed across autonomous domains.

### Key capabilities

- **Federated resource management:** Unifies heterogeneous computing resources through the concepts of Infrastructure Elements (IEs) and domains, enabling collaboration across geographically distributed and independently managed infrastructures.
- **Decentralized workload orchestration:** Implements a multi-layer orchestration architecture that separates workload placement decisions from local execution and lifecycle management.
- **Runtime interoperability:** Supports containerized workloads across Kubernetes and Docker environments, with an extensible architecture designed to accommodate additional runtime technologies.
- **Continuous resource observability:** Collects and abstracts resource capabilities, availability and operational metrics to enable informed orchestration and resource management decisions.
- **Distributed intelligence and self-management:** Brings decision-making closer to the edge through autonomous capabilities such as self-awareness, self-orchestration, self-healing, self-security and self-optimization.
- **Security and trust management:** Integrates identity and access management, secure communications, trust assessment and reputation-based mechanisms for distributed environments.
- **Unified management:** Provides APIs and a web-based management portal for discovering infrastructure resources, commissioning workloads, monitoring deployed services and benchmarking computing capabilities.
- **Standards-based interoperability:** Leverages open standards, data models and communication protocols, including NGSI-LD, REST APIs and OpenAPI.

Eclipse aeriOS follows a modular and extensible microservice-based architecture. Its components leverage established open-source technologies, including Kubernetes, K8s Operators, Docker, Orion-LD and NGSI-LD, Prometheus, NATS, Keycloak and WireGuard, among others.

The project welcomes contributions across its software components, orchestration mechanisms, runtime integrations, data models, deployment tools, security mechanisms, testing, documentation and use cases.

For further information about the project, its scope and development activities, visit the official Eclipse aeriOS project page:

* https://projects.eclipse.org/projects/iot.aerios

## Terms of Use

This repository is subject to the Terms of Use of the Eclipse Foundation

* https://www.eclipse.org/legal/termsofuse.php

## Developer resources

Information regarding source code management, builds, coding standards, and
more.

* https://projects.eclipse.org/projects/iot.aerios/developer

The project maintains the following source code repositories

* https://github.com/eclipse-aerios/.github
* https://github.com/eclipse-aerios/aerios-k8s-shim
* https://github.com/eclipse-aerios/aerios-website
* https://github.com/eclipse-aerios/api-gateway
* https://github.com/eclipse-aerios/benchmarking-tool
* https://github.com/eclipse-aerios/embedded-analytics-tool
* https://github.com/eclipse-aerios/entrypoint-balancer
* https://github.com/eclipse-aerios/federator
* https://github.com/eclipse-aerios/hlo-allocator
* https://github.com/eclipse-aerios/hlo-data-aggregator
* https://github.com/eclipse-aerios/hlo-deployment-engine
* https://github.com/eclipse-aerios/hlo-explainability-service
* https://github.com/eclipse-aerios/hlo-fe
* https://github.com/eclipse-aerios/idm
* https://github.com/eclipse-aerios/iota-messages-api
* https://github.com/eclipse-aerios/iota-tangle
* https://github.com/eclipse-aerios/iota-tangle-peerer
* https://github.com/eclipse-aerios/llo-api
* https://github.com/eclipse-aerios/llo-docker-controller
* https://github.com/eclipse-aerios/llo-docker-operator
* https://github.com/eclipse-aerios/llo-k8s
* https://github.com/eclipse-aerios/management-portal-backend
* https://github.com/eclipse-aerios/management-portal-frontend
* https://github.com/eclipse-aerios/resources
* https://github.com/eclipse-aerios/self-api
* https://github.com/eclipse-aerios/self-awareness
* https://github.com/eclipse-aerios/self-healing
* https://github.com/eclipse-aerios/self-optimization
* https://github.com/eclipse-aerios/self-orchestrator
* https://github.com/eclipse-aerios/self-scaling
* https://github.com/eclipse-aerios/self-security
* https://github.com/eclipse-aerios/service-overlay-network
* https://github.com/eclipse-aerios/trust-manager

## Eclipse Development Process

This Eclipse Foundation open project is governed by the Eclipse Foundation
Development Process and operates under the terms of the Eclipse IP Policy.

* https://eclipse.org/projects/dev_process
* https://www.eclipse.org/org/documents/Eclipse_IP_Policy.pdf

## Eclipse Contributor Agreement

In order to be able to contribute to Eclipse Foundation projects you must
electronically sign the Eclipse Contributor Agreement (ECA).

* https://www.eclipse.org/legal/ECA.php

The ECA provides the Eclipse Foundation with a permanent record that you agree
that each of your contributions will comply with the commitments documented in
the Developer Certificate of Origin (DCO). Having an ECA on file associated with
the email address matching the "Author" field of your contribution's Git commits
fulfils the DCO's requirement that you sign-off on your contributions.

For more information, please see the Eclipse Committer Handbook:
https://www.eclipse.org/projects/handbook/#resources-commit

## Contact

Contact the project developers via the project's "dev" list.

* https://accounts.eclipse.org/mailing-list/aerios-dev