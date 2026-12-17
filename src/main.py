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
from app import app
from app import config
from app.utils.log import get_app_logger
from app.utils.tools import check_health

logger = get_app_logger()
logger.info('** HLO Deployment engine started **')
logger.info('Development Mode: %s', config.DEV)
logger.info('CB_URL: %s', config.CB_URL)
logger.info('CB_PORT: %s', config.CB_PORT)
logger.info('LLO_URL: %s', config.LLO_REST_URL)
logger.info('LLO_PORT: %s', config.LLO_REST_PORT)
logger.info("NATS BROKER: %s", config.consumer_config['bootstrap.servers'])
logger.info("CONSUMER_TOPIC: %s", config.CONSUMER_TOPIC)
logger.info("TOKEN_URL: %s", config.TOKEN_URL)


def verify_service_health(url: str) -> None:
    '''
    Check API endpoints are healthy and log the results.
    
    :param url: Description
    :type url: str
    '''
    ok, error = check_health(url)

    if ok:
        logger.info("Health check OK: %s", url)
    else:
        logger.error("Health check FAILED: %s (%s)", url, error)

logger.info("Verifying LLO service health...")
verify_service_health(config.LLO_REST_URL + ":" + config.LLO_REST_PORT +
                      "/health")
logger.info("Verifying k8s-shim service health...")
verify_service_health(config.K8S_SHIM_URL + ":" + config.K8S_SHIM_PORT +
                      "/health")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8082)
