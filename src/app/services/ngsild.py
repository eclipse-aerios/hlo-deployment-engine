# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

'''
    Module with all functions to create pydantic objects for aerOS continuum entities
'''
# from typing import List
from app.api_clients.cb_client import CBClient
import app.app_models.aeros_continuum as aeros_C


def get_aeros_orginization(entity_id) -> aeros_C.Organization:
    """Get Organization from AEROS"""
    cb_client = CBClient()
    aeros_org_json = cb_client.query_entity(entity_id=entity_id,
                                            ngsild_params='format=simplified')
    org_py = aeros_C.Organization(**aeros_org_json)
    return org_py


def get_aeros_domain(entity_id) -> aeros_C.Domain:
    """Get Domain from AEROS"""
    cb_client = CBClient()
    aeros_domain_json = cb_client.query_entity(
        entity_id=entity_id, ngsild_params='format=simplified')
    domain_py = aeros_C.Domain(**aeros_domain_json)
    org_py = get_aeros_orginization(
        domain_py.owner[0])  # FIXME, will there be many Owners ?
    domain_py.owner = org_py
    return domain_py


def get_aeros_llo(entity_id) -> aeros_C.LowLevelOrchestrator:
    """Get LowLevelOrchestrator from AEROS"""
    cb_client = CBClient()
    aeros_llo_json = cb_client.query_entity(entity_id=entity_id,
                                            ngsild_params='format=simplified')
    aeros_llo_py = aeros_C.LowLevelOrchestrator(**aeros_llo_json)
    domain_py = get_aeros_domain(aeros_llo_py.domain)
    aeros_llo_py.domain = domain_py
    return aeros_llo_py
