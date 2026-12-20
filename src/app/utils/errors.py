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

# -*- coding: utf-8 -*-
"""
Custom exception hierarchy for the Edge Cloud Platform.
Each subclass represents a specific HTTP-style error condition.
"""


class aeriosError(Exception):
    """Base exception for aerIOS errors."""


class InvalidArgumentError(aeriosError):
    """400 Bad Request"""


class UnauthenticatedError(aeriosError):
    """401 Unauthorized"""


class PermissionDeniedError(aeriosError):
    """403 Forbidden"""


class ResourceNotFoundError(aeriosError):
    """404 Not Found"""


class ConflictError(aeriosError):
    """409 Conflict"""


class ServiceUnavailableError(aeriosError):
    """503 Service Unavailable"""


class DeletePersistenceError(ServiceUnavailableError):
    """Removal state needs reconciliation before the service can be finalized."""

    detail = "LLO confirmed deletion but Orion-LD finalization failed"
