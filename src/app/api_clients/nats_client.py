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
    Protobuf and message-broker related functions
'''
from app.utils.log import get_app_logger
from app.app_models.protobuf.generated import deployment_engine_pb2 as deployment_engine

logger = get_app_logger()

###################################################
############ BINARY PROTOBUF  #####################


def parse_from_bytes(data):
    '''
        Parse a received NATS protobuf message from binary to string
    '''
    data_input = deployment_engine.HLODeploymentEngineInput()
    data_input.ParseFromString(data)
    return data_input
