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
    Docstring
'''
import os
# from app.localAllocationManager.models import ServiceComponentParameters, Port

# Set DEV to False when building production container images
DEV = False
if DEV:
    # CB_URL = 'https://ncsrd-mvp-domain.aeros-project.eu'
    # CB_PORT = '443'
    # URL_VERSION = ''
    # Orion-LD configuration
    CB_URL = 'http://10.220.2.101'  # <=== node IP for node port
    CB_PORT = '31026'  # <== exposed node port
    URL_VERSION = 'ngsi-ld/v1/'
    DEV_HLO_AL_URL = 'http://localhost'
    # HLO_AL_URL = 'ncsrd-mvp-domain.aeros-project.eu'
    DEV_HLO_AL_PORT = '8082'
    # HLO_AL_PORT = '443'
    LLO_REST_URL = 'http://10.220.2.101'
    LLO_REST_PORT = '31111'
    CONSUMER_TOPIC = 'allocator2deployment_dev'
    K8S_SHIM_URL = 'http://localhost'
    K8S_SHIM_PORT = '5000'
else:
    CB_URL = os.environ.get('CB_URL')
    CB_PORT = os.environ.get('CB_PORT')
    URL_VERSION = 'ngsi-ld/v1/'
    LLO_REST_URL = os.environ.get('LLO_REST_URL')
    LLO_REST_PORT = os.environ.get('LLO_REST_PORT')
    CONSUMER_TOPIC = os.environ.get('CONSUMER_TOPIC')
    K8S_SHIM_URL = os.environ.get('K8S_SHIM_URL')
    K8S_SHIM_PORT = os.environ.get('K8S_SHIM_PORT')

TOKEN_URL = f"{K8S_SHIM_URL}:{K8S_SHIM_PORT}/token"
WG_SERVER_URL = f"{K8S_SHIM_URL}:{K8S_SHIM_PORT}"

PARENT_PATH = os.path.dirname(__file__)
LOG_PATH = PARENT_PATH + '/log/local_allocation_manager.log'

# NATS JetStream configuration.
# BOOTSTRAP_SERVERS keeps its name but now holds the NATS URL(s).
# CONSUMER_TOPIC is used verbatim as the JetStream subject.
STREAM_NAME = os.environ.get('STREAM_NAME', 'HLO')
STREAM_SUBJECTS = os.environ.get(
    'STREAM_SUBJECTS', 'fe2data,data2allocator,allocator2deployment').split(
        ',')

consumer_config = {
    'bootstrap.servers':
    os.environ.get('BOOTSTRAP_SERVERS',
                   'nats://nats.nats.svc.cluster.local:4222'),
    'client.id':
    'python-consumer',
    'connect.timeout':
    5,  # Seconds to wait for the initial connection
    'max.reconnect.attempts':
    5,  # Reconnects before the client gives up and _consume_forever retries
}
