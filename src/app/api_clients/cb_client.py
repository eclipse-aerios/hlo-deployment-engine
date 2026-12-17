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
 NGSI-LD REST API Client
'''
import json
import requests
import app.config as config
from app.utils.decorators import catch_requests_exceptions
from app.api_clients import k8s_shim_client


class CBClient:
    '''
        Client to query CB
          query entities/{entity_id}
             or
          query entities/
        ... ngsi-ld url params welcome
          patch entity
    '''

    def __init__(self):
        self.api_url = config.CB_URL
        self.api_port = config.CB_PORT
        self.url_version = config.URL_VERSION
        self.m2m_cb_token = k8s_shim_client.get_m2m_cb_token()
        self.headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'aerOS': 'true',
            'Authorization': f'Bearer {self.m2m_cb_token}'
        }

    @catch_requests_exceptions
    def query_entity(self, entity_id, ngsild_params) -> dict:
        '''
            Query entity with ngsi-ld params
            :input
            @param entity_id: the id of the queried entity
            @param ngsi-ld: the query params
            :output
            ngsi-ld object
        '''
        entity_url = f'{self.api_url}:{self.api_port}/{self.url_version}entities/{entity_id}?{ngsild_params}'
        response = requests.get(entity_url, headers=self.headers, timeout=15)
        # response.raise_for_status()
        return response.json()

    @catch_requests_exceptions
    def query_entities(self, ngsild_params):
        '''
            Query entities with ngsi-ld params
            :input
            @param ngsi-ld: the query params
            :output
            ngsi-ld object
        '''
        entity_url = f"{self.api_url}:{self.api_port}/{self.url_version}entities?{ngsild_params}"
        response = requests.get(entity_url, headers=self.headers, timeout=15)
        # response.raise_for_status()
        return response.json()

    @catch_requests_exceptions
    def patch_entity(self, entity_id, upd_object: dict) -> dict:
        '''
            Upadte entity in aerOS contiunuum
            :input
            @param entity_id: the id of the queried entity
            @param upd_object: the  json object to update the entity with
            :output
            
        '''
        entity_url = f'{self.api_url}:{self.api_port}/{self.url_version}entities/{entity_id}'
        response = requests.patch(entity_url,
                                  headers=self.headers,
                                  data=json.dumps(upd_object),
                                  timeout=15)
        # response.raise_for_status()
        return response.status_code

    @catch_requests_exceptions
    def patch_entity_attr(self, entity_id, attr, upd_object: dict) -> dict:
        '''
            Do NOT use this one, prefer patch above
            Upadte entity in aerOS contiunuum
            :input
            @param entity_id: the id of the queried entity
            @attr: the attribute to be updated
            @param upd_object: the  json object to update the entity with
            :output
            
        '''
        entity_url = f'{self.api_url}:{self.api_port}/{self.url_version}entities/{entity_id}/attrs/{attr}'
        response = requests.patch(entity_url,
                                  headers=self.headers,
                                  data=json.dumps(upd_object),
                                  timeout=15)
        # response.raise_for_status()
        return response.status_code

    @catch_requests_exceptions
    def query_entity_attrs(self,
                           entity_id,
                           attrs_list: list[str],
                           ngsi_ld_params: str = None):
        '''
            Query entity in aerOS contiunuum
            :input
            @param entity_id: the id of the queried entity
            @attrs_list: the attributes of interest
            @ngsi-_ld_params: string with any moew options, e.g. local=true
            :output
              a json-ld dictionairy
            
        '''
        attrs_string = ','.join(attrs_list)
        entity_url = f'{self.api_url}:{self.api_port}/{self.url_version}entities/{entity_id}?attrs={attrs_string}&{ngsi_ld_params}'
        response = requests.get(entity_url, headers=self.headers, timeout=15)
        # response.raise_for_status()
        return response.json()
