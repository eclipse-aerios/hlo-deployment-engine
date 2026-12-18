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
    Docstring
'''
import logging
from logging.handlers import RotatingFileHandler
import os
from app.config import LOG_PATH, PARENT_PATH


def check_log_path_exists():
    '''
        Docstring
    '''
    if not os.path.exists(PARENT_PATH + "/log"):
        os.makedirs(PARENT_PATH + "/log")


def get_app_logger():
    '''
        Docstring
    '''

    check_log_path_exists()

    app_logger = logging.getLogger('local_allocation_manager')

    if not app_logger.handlers:
        logger = logging.getLogger('local_allocation_manager')
        logger.setLevel(logging.DEBUG)

        formatter = logging.Formatter(
            '%(asctime)s,%(msecs)03d %(levelname)-8s [%(filename)s:%(lineno)d] %(message)s',
            datefmt='%Y-%m-%d:%H:%M:%S')

        #10 MB max per file, 5 files max
        file_handler = RotatingFileHandler(LOG_PATH,
                                           maxBytes=10 * 1024 * 1024,
                                           backupCount=5)
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)

        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(logging.INFO)
        stream_handler.setFormatter(formatter)

        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)

        return logger

    return app_logger
