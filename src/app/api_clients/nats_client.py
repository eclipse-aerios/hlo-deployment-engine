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
