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
from fastapi import FastAPI
from app.localAllocationManager.routers import router

# FastAPI object customization
FASTAPI_TITLE = "hlo-deployment-engine"
FASTAPI_DESCRIPTION = "HLO component addressing LLO for service components deployment"
FASTAPI_VERSION = "0.109.0"
FASTAPI_OPEN_API_URL = "/docs"
FASTAPI_DOCS_URL = "/"

app = FastAPI(title=FASTAPI_TITLE,
              description=FASTAPI_DESCRIPTION,
              version=FASTAPI_VERSION,
              docs_url=FASTAPI_DOCS_URL,
              openapi_url=FASTAPI_OPEN_API_URL)
app.include_router(router=router, tags=["hlo-local-allocation-engine"])
