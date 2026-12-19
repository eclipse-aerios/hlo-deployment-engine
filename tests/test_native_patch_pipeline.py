"""Offline native PATCH integration using unchanged sibling HLO implementations.

Each stage uses a separate interpreter because the independent repositories share
protobuf message names. Actual FE validation/persistence, DA serialization,
allocator pass-through, DE planning, domain PUT and the LLO HTTP client run with
only external broker, producer and HTTP transport mocked.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


WORKSPACE = Path(__file__).resolve().parents[2]
SERVICE = "urn:ngsi-ld:Service:abc123"
DOCKER = SERVICE + ":Component:native"
KUBERNETES = SERVICE + ":Component:kubernetes-worker"
HELM = SERVICE + ":Component:web-chart"
NEW_IMAGE = "registry.example:5443/team/worker@sha256:" + "a" * 64


FRONTEND = r'''
import asyncio, copy
import yaml
import test_native_patch as native
import test_helm_patch as helm
scenario = json.load(sys.stdin)
entities = native.native_fixture()
# Complete routing metadata before the first snapshot. DA enrichment must not
# appear to mutate an unrelated resource during the PATCH workflow.
base = helm.broker_fixture()[helm.ASSIGNED]
org = 'urn:ngsi-ld:Organization:fixture'
entities[org] = dict(id=org, type='Organization', name='Fixture')
for identity, label in [(helm.ASSIGNED, 'helm'), (native.DOCKER_IE, 'docker'),
                        (native.KUBERNETES_IE, 'kubernetes')]:
    current = entities[identity]
    domain = 'urn:ngsi-ld:Domain:' + label
    llo = 'urn:ngsi-ld:LowLevelOrchestrator:' + label
    infrastructure = dict(base)
    infrastructure.update(current, domain=domain, lowLevelOrchestrator=llo)
    entities[identity] = infrastructure
    entities[domain] = dict(id=domain, type='Domain', owner=[org], isEntrypoint=True,
                           domainStatus='Ready', publicUrl='https://' + label + '.invalid')
    entities[llo] = dict(id=llo, type='LowLevelOrchestrator', domain=domain,
                        orchestrationType='urn:ngsi-ld:OrchestrationType:' + current['containerTechnology'])
backend = scenario.get('backend', 'docker')
name, target = ('native', native.DOCKER) if backend == 'docker' else ('kubernetes-worker', native.KUBERNETES)
if 'retained_protocol' in scenario:
    entities[native.PORT]['portProtocol'] = scenario['retained_protocol']
if scenario.get('legacy'):
    entities[target].pop('containerType')
if scenario.get('empty_collections'):
    entities[target]['envVars'] = None
    entities[target]['cliArgs'] = []
if scenario.get('false_flags'):
    entities[target]['isPrivate'] = False
    entities[target]['exposePorts'] = False
if scenario.get('overlay'):
    entities[helm.SERVICE]['hasOverlay'] = True
edit = scenario.get('edit', 'image')
if edit == 'image':
    node = native.native_update('registry.example:5443/team/worker@sha256:' + 'a' * 64)
elif edit == 'env':
    node = native.native_update(envVars=[{'MODE': 'updated'}, {'ADDED': 'yes'}, {'VALUES': 'plain native value'}])
elif edit == 'cli':
    node = native.native_update(cliArgs=[{'--label': 'first'}, {'--label': 'second'}, {'--flag': ''}])
elif edit == 'noop':
    node = native.native_update(entities[target]['containerImage'])
else:
    raise AssertionError('Unknown fixture edit')
nodes = {name: node}
if scenario.get('mixed'):
    nodes = {'Web_Chart': helm.node_update(timeout=120),
             'native': native.native_update('busybox:1.36'),
             'kubernetes-worker': native.native_update(envVars=[{'MODE': 'updated'}])}
if scenario.get('mixed_noop'):
    nodes = {'Web_Chart': helm.node_update(timeout=120),
             'native': native.native_update(entities[native.DOCKER]['containerImage']),
             'kubernetes-worker': native.native_update(cliArgs=[{'--label': 'first'}, {'--label': 'second'}])}
if scenario.get('all_noop'):
    nodes = {'native': native.native_update(entities[native.DOCKER]['containerImage']),
             'kubernetes-worker': native.native_update(entities[native.KUBERNETES]['containerImage'])}
broker = helm.MemoryBroker(entities)
before = copy.deepcopy(broker.entities)
with helm.load_patch_runtime(broker) as rt:
    if scenario.get('component_endpoint'):
        response = asyncio.run(rt.router.update_service_component(
            helm.SERVICE, name, yaml.safe_dump(node, sort_keys=False), None))
    else:
        # Preserve submitted node order so the late-invalid target is actually
        # last; the older Helm helper sorts YAML mapping keys by default.
        response = native.invoke_service(rt, nodes)
    assert response == native.INITIATED
    targets = [identity for identity, entity in broker.entities.items()
               if entity.get('type') == 'ServiceComponent' and entity['serviceComponentStatus'] == helm.UPDATING]
    assert len(rt.producer.messages) == int(bool(targets))
    wire = rt.producer.messages[0]['payload'].hex() if targets else None
    assert [identity for identity, attrs in broker.patches] == targets
print(json.dumps(dict(broker=broker.entities, before=before, fe_wire=wire,
                     targets=targets, scenario=scenario, fe_response=response)))
'''


AGGREGATOR = r'''
import copy
from unittest.mock import Mock, patch
import test_helm_deployment as da
payload = json.load(sys.stdin)
broker = payload['broker']
client = Mock()
queried = []
def query(entity_id, **kwargs):
    queried.append(entity_id)
    return copy.deepcopy(broker.get(entity_id))
client.query_entity.side_effect = query
client.query_entities.side_effect = lambda *args, **kwargs: [copy.deepcopy(e) for e in broker.values()
    if e.get('type') == 'ServiceComponent' and e.get('service') == 'urn:ngsi-ld:Service:abc123']
service_id = da.NATS.parse_from_bytes(bytes.fromhex(payload['fe_wire'])).service.id
with patch.object(da.NGSI, 'CBClient', return_value=client), \
     patch.object(da.NGSI, 'get_helm_candidate', side_effect=AssertionError('UPDATE must not discover candidates')):
    requirements = da.NGSI.create_hlo_allocator_py(service_id)
assert requirements is not None
assert [item.service_component_definition.id for item in requirements] == payload['targets']
for item in requirements:
    definition = item.service_component_definition
    assert item.infrastructure_element_candidates == []
    assert definition.infrastructureElement.id == broker[definition.id]['infrastructureElement']
requirements_ids = [entity['infrastructureElementRequirements'] for entity in broker.values()
                    if entity.get('type') == 'ServiceComponent']
assert not set(queried).intersection(requirements_ids), queried
payload['wire'] = da.NATS.create_hloallocator_output(requirements).SerializeToString().hex()
print(json.dumps(payload))
'''


ALLOCATOR = r'''
import asyncio, os
from unittest.mock import Mock, patch
sys.path.insert(0, "src")
os.environ["PRODUCER_TOPIC"] = "allocator2deployment"
sys.modules["app.utils.log"] = Mock()
from app.utils import nats_client, output2deployment
payload = json.load(sys.stdin)
message = nats_client.parse_from_bytes(bytes.fromhex(payload['wire']))
expected = [item.service_component_definition.SerializeToString() for item in message.service_component_requirements]
with patch.object(output2deployment, 'CBClient') as client, patch.object(nats_client.nats, 'connect') as connect:
    client.return_value.query_entity.side_effect = lambda entity_id, **kwargs: payload['broker'][entity_id]
    js = Mock(spec=nats_client.nats.js.JetStreamContext)
    connect.return_value.jetstream = Mock(return_value=js)
    js.stream_info.side_effect = nats_client.NotFoundError()
    asyncio.run(nats_client.produce_message(message.service_component_requirements))
    js.publish.assert_awaited_once()
    subject, wire = js.publish.await_args.args
    assert subject == 'allocator2deployment'
output = nats_client.allocator.HLODeploymentEngineOutput.FromString(wire)
actual = [item.new_allocated_service_component.SerializeToString() for item in output.service_component_allocations]
assert actual == expected, 'Allocator must preserve every assigned native UPDATE byte'
payload['wire'] = wire.hex()
print(json.dumps(payload))
'''


DEPLOYMENT = r'''
import asyncio, copy
from unittest.mock import Mock, patch
from nats.aio.client import Client
from nats.aio.msg import Msg
import requests, yaml
import test_helm_deployment as de
payload = json.load(sys.stdin)
broker = payload['broker']
domain_calls, llo_calls, writes = [], [], []
def broker_patch(entity_id, upd_object):
    writes.append(dict(id=entity_id, attrs=copy.deepcopy(upd_object)))
    for key, value in upd_object.items():
        broker[entity_id][key] = copy.deepcopy(value.get('value', value.get('object')))
    return 204
def http_response(code, body=None, url=''):
    response = requests.Response()
    response.status_code, response.url = code, url
    response._content = b'' if code == 204 else json.dumps(body or {}).encode()
    if code == 204:
        response.json = Mock(side_effect=AssertionError('LLO 204 must never parse JSON'))
    return response
with de.load_runtime() as rt:
    rt.cb.return_value.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker.get(entity_id))
    rt.cb.return_value.query_entity_attrs.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker.get(entity_id))
    rt.cb.return_value.patch_entity.side_effect = broker_patch
    def llo_patch(url, **kwargs):
        llo_calls.append(dict(url=url, body=yaml.safe_load(kwargs['data']), headers=kwargs['headers']))
        if payload['scenario'].get('llo_timeout'):
            raise requests.Timeout('Offline LLO timeout')
        return http_response(payload['scenario'].get('llo_status', 204), {'error': 'LLO rejected update'}, url)
    def domain_put(url, **kwargs):
        domain_calls.append(dict(url=url, body=copy.deepcopy(kwargs['json'])))
        assert set(kwargs['json']) == {'service_component'}
        allocation = rt.models.ServiceComponentAllocation(**kwargs['json']['service_component'])
        try:
            result = asyncio.run(rt.routers.update_service_component(allocation.id.rsplit(':Component:', 1)[0], allocation))
        except rt.routers.HTTPException as exc:
            return http_response(exc.status_code, {'detail': exc.detail}, url)
        return http_response(200, result, url)
    wire = bytes.fromhex(payload['wire'])
    tamper = payload['scenario'].get('invalid_plan')
    invalid_plan = (tamper or payload['scenario'].get('overlay')
                    or payload['scenario'].get('invalid_retained_protocol'))
    if invalid_plan:
        message = rt.loop.parse_from_bytes(wire)
    if tamper:
        last = message.service_component_allocations[-1].new_allocated_service_component
        if tamper == 'workload':
            last.containerType = 'HelmChart'
        elif tamper == 'runtime':
            last.exposePorts = False
        elif tamper == 'image':
            last.image = '/'
        elif tamper == 'membership':
            last.service.id = 'urn:ngsi-ld:Service:other'
        else:
            last.infrastructure_element.id = 'urn:ngsi-ld:InfrastructureElement:wrong-assignment'
    with patch.object(rt.llo.requests, 'patch', side_effect=llo_patch), \
         patch.object(rt.client.requests, 'put', side_effect=domain_put), \
         patch.object(rt.client.requests, 'post', side_effect=AssertionError('UPDATE must not create')), \
         patch.object(rt.client.requests, 'delete', side_effect=AssertionError('UPDATE must not delete')):
        if invalid_plan:
            try:
                rt.loop._build_execution_plan(message)
            except Exception as exc:
                payload['plan_error'] = str(exc)
            else:
                raise AssertionError('Invalid full plan must fail before mutation dispatch')
            assert not domain_calls and not llo_calls
            result = None
        else:
            transport = Mock(spec=Client)
            delivery = Msg(transport, subject='allocator2deployment', reply='ack.update', data=wire)
            with patch.object(rt.loop, '_finalize_execution_result', wraps=rt.loop._finalize_execution_result) as finalize:
                asyncio.run(rt.loop._process_message_impl(delivery))
            transport.publish.assert_awaited_once_with('ack.update')
            finalize.assert_called_once()
            plan, result = finalize.call_args.args
            assert len(plan['component_level_calls']) == len(payload['targets'])
            assert all(call['method_name'] == 'request_update_scompenent' for call in plan['component_level_calls'])
payload.update(domain_calls=domain_calls, llo_calls=llo_calls, writes=writes, result=result)
print(json.dumps(payload))
'''


@unittest.skipUnless(all((WORKSPACE / name / 'tests').is_dir() for name in (
    'hlo-fe', 'hlo-data-aggregator', 'hlo-allocator', 'hlo-deployment-engine')),
    'Cross-repository native PATCH tests need the sibling HLO checkouts')
class NativePatchPipelineTests(unittest.TestCase):
    def stage(self, repository, source, payload):
        script = 'import json, sys\nsys.path.insert(0, "tests")\n' + textwrap.dedent(source)
        run = subprocess.run([sys.executable, '-c', script], cwd=WORKSPACE / repository,
                             input=json.dumps(payload), text=True, capture_output=True,
                             env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'), timeout=30)
        self.assertEqual(run.returncode, 0, repository + ':\n' + run.stderr)
        return json.loads(run.stdout)

    def update(self, **scenario):
        payload = self.stage('hlo-fe', FRONTEND, scenario)
        if not payload['targets']:
            return payload
        payload = self.stage('hlo-data-aggregator', AGGREGATOR, payload)
        payload = self.stage('hlo-allocator', ALLOCATOR, payload)
        return self.stage('hlo-deployment-engine', DEPLOYMENT, payload)

    def check_untouched(self, payload):
        broker, before, targets = payload['broker'], payload['before'], payload['targets']
        for identity, original in before.items():
            if identity not in targets:
                self.assertEqual(broker[identity], original, identity)
        for identity in targets:
            for field in ('id', 'service', 'infrastructureElement', 'containerType', 'isJob',
                          'exposePorts', 'isPrivate', 'repoUsername', 'repoPassword', 'networkPorts'):
                self.assertEqual(broker[identity].get(field), before[identity].get(field), (identity, field))

    def check_native(self, payload, backend, success=True):
        self.check_untouched(payload)
        identity = DOCKER if backend == 'docker' else KUBERNETES
        self.assertEqual(payload['targets'], [identity])
        self.assertEqual(len(payload['domain_calls']), 1)
        self.assertEqual(len(payload['llo_calls']), 1)
        domain = payload['domain_calls'][0]
        self.assertEqual(domain['url'], 'https://' + ('docker' if backend == 'docker' else 'kubernetes')
                         + '.invalid/hlo_al/services/' + SERVICE)
        allocation = domain['body']['service_component']
        expected_type = 'ServiceComponentDocker' if backend == 'docker' else 'ServiceComponentK8s'
        self.assertEqual(allocation['orchestration_type'], expected_type)
        self.assertEqual(allocation['infrastructure_element']['id'], payload['before'][identity]['infrastructureElement'])
        retained_protocol = payload['scenario'].get('retained_protocol', 'TCP')
        self.assertEqual(allocation['ports'], [{'number': 1883, 'protocol': retained_protocol.upper()}])
        # Existing wire only carries registry credentials for private images.
        # Residual broker credentials on public images remain untouched and are
        # never forwarded in the update-only LLO payload.
        private = payload['before'][identity]['isPrivate']
        self.assertEqual(allocation['repoUsername'] or '', 'native-user' if private else '')
        self.assertEqual(allocation['repoPassword'] or '', 'native-password' if private else '')
        call = payload['llo_calls'][0]
        expected_name = 'native' if backend == 'docker' else 'kubernetes-worker'
        self.assertTrue(call['url'].endswith('/aeros-service-abc123-component-' + expected_name + '?type=' + backend))
        self.assertEqual(call['headers']['Content-Type'], 'application/yaml')
        spec = call['body']
        self.assertTrue({'image'}.issubset(spec))
        self.assertTrue(set(spec).issubset({'image', 'envVars', 'cliArgs', 'selectedIE'}), spec)
        for forbidden in ('apiVersion', 'kind', 'metadata', 'spec', 'ports', 'isJob', 'exposePorts',
                          'privileged', 'networkOverlay', 'namespace', 'imageRegistry'):
            self.assertNotIn(forbidden, spec)
        entity = payload['broker'][identity]
        self.assertEqual(spec['image'], entity['containerImage'])
        if entity.get('envVars'):
            self.assertEqual(spec['envVars'], entity['envVars'])
        if entity.get('cliArgs'):
            self.assertEqual(spec['cliArgs'], entity['cliArgs'])
        self.assertEqual(entity['serviceComponentStatus'],
                         'urn:ngsi-ld:ServiceComponentStatus:' + ('Running' if success else 'Failed'))
        self.assertEqual(payload['result']['component_level_results'][0]['success'], success)

    def test_native_image_replacement_for_docker_and_kubernetes(self):
        for backend in ('docker', 'k8s'):
            with self.subTest(backend=backend):
                payload = self.update(backend=backend, edit='image')
                self.check_native(payload, backend)
                identity = DOCKER if backend == 'docker' else KUBERNETES
                self.assertEqual(payload['broker'][identity]['containerImage'], NEW_IMAGE)

    def test_retained_protocol_case_is_preserved_through_native_image_update(self):
        for backend in ('docker', 'k8s'):
            for protocol in ('TCP', 'tcp', 'TcP', 'UDP', 'udp', 'uDp', 'SCTP', 'sctp', 'ScTp'):
                with self.subTest(backend=backend, protocol=protocol):
                    payload = self.update(backend=backend, edit='image', retained_protocol=protocol)
                    self.check_native(payload, backend)
                    ports = [identity for identity, entity in payload['before'].items()
                             if entity.get('type') == 'NetworkPort']
                    self.assertTrue(ports)
                    for identity in ports:
                        self.assertEqual(payload['broker'][identity], payload['before'][identity])
                        self.assertEqual(payload['broker'][identity]['portProtocol'], protocol)
                    self.assertNotIn('ports', payload['llo_calls'][0]['body'])

    def test_invalid_retained_protocol_prevents_domain_and_llo_dispatch(self):
        for backend in ('docker', 'k8s'):
            for protocol in ('icmp', '', ' tcp '):
                with self.subTest(backend=backend, protocol=protocol):
                    payload = self.update(backend=backend, retained_protocol=protocol,
                                          invalid_retained_protocol=True)
                    self.assertEqual(payload['plan_error'], 'Invalid persisted native port configuration')
                    self.assertEqual(payload['domain_calls'], [])
                    self.assertEqual(payload['llo_calls'], [])
                    self.assertEqual(payload['writes'], [])
                    self.check_untouched(payload)

    def test_native_environment_updates_preserve_unrelated_values(self):
        for backend in ('docker', 'k8s'):
            with self.subTest(backend=backend):
                payload = self.update(backend=backend, edit='env')
                self.check_native(payload, backend)
                values = payload['llo_calls'][0]['body']['envVars']
                self.assertEqual(values, [dict(key='KEEP', value='retained'), dict(key='MODE', value='updated'),
                                          dict(key='VALUES', value='plain native value'), dict(key='ADDED', value='yes')])

    def test_native_cli_replacement_keeps_order_and_duplicates(self):
        for backend in ('docker', 'k8s'):
            with self.subTest(backend=backend):
                payload = self.update(backend=backend, edit='cli', component_endpoint=True)
                self.check_native(payload, backend)
                self.assertEqual(payload['llo_calls'][0]['body']['cliArgs'], [
                    dict(key='--label', value='first'), dict(key='--label', value='second'), dict(key='--flag', value='')])

    def test_legacy_missing_type_uses_both_actual_backends(self):
        for backend in ('docker', 'k8s'):
            with self.subTest(backend=backend):
                self.check_native(self.update(backend=backend, legacy=True), backend)

    def test_native_false_flags_and_credentials_are_preserved_without_forwarding(self):
        payload = self.update(false_flags=True)
        self.check_native(payload, 'docker')
        allocation = payload['domain_calls'][0]['body']['service_component']
        self.assertFalse(allocation['isPrivate'])
        self.assertFalse(allocation['exposePorts'])

    def test_empty_effective_collections_are_omitted_from_native_payload(self):
        for backend in ('docker', 'k8s'):
            with self.subTest(backend=backend):
                payload = self.update(backend=backend, empty_collections=True)
                self.check_native(payload, backend)
                self.assertNotIn('envVars', payload['llo_calls'][0]['body'])
                self.assertNotIn('cliArgs', payload['llo_calls'][0]['body'])

    def test_mixed_service_dispatches_three_correct_backends_and_only_targets(self):
        payload = self.update(mixed=True)
        self.check_untouched(payload)
        self.assertEqual(payload['targets'], [HELM, DOCKER, KUBERNETES])
        self.assertEqual(len(payload['domain_calls']), 3)
        self.assertEqual(len(payload['llo_calls']), 3)
        self.assertEqual({call['url'].rsplit('type=', 1)[-1] for call in payload['llo_calls']}, {'helm', 'docker', 'k8s'})
        helm = next(call for call in payload['llo_calls'] if call['url'].endswith('type=helm'))
        self.assertEqual(helm['body']['timeout'], '120')
        self.assertEqual(helm['body']['chart'], 'nginx')
        self.assertIsInstance(helm['body']['envVars'], str)
        for target in payload['targets']:
            self.assertEqual(payload['broker'][target]['serviceComponentStatus'], 'urn:ngsi-ld:ServiceComponentStatus:Running')

    def test_native_noops_do_not_publish_or_enter_downstream(self):
        for scenario in (dict(edit='noop'), dict(all_noop=True)):
            with self.subTest(scenario=scenario):
                payload = self.update(**scenario)
                self.assertEqual(payload['targets'], [])
                self.assertIsNone(payload['fe_wire'])
                self.assertEqual(payload['broker'], payload['before'])
                self.assertNotIn('domain_calls', payload)

    def test_mixed_noop_native_is_excluded_without_suppressing_other_updates(self):
        payload = self.update(mixed_noop=True)
        self.check_untouched(payload)
        self.assertEqual(payload['targets'], [HELM, KUBERNETES])
        self.assertEqual(len(payload['domain_calls']), 2)
        self.assertEqual(len(payload['llo_calls']), 2)

    def test_late_invalid_assignment_prevents_all_domain_and_llo_dispatch(self):
        for tamper in ('assignment', 'workload', 'runtime', 'image', 'membership'):
            with self.subTest(tamper=tamper):
                payload = self.update(mixed=True, invalid_plan=tamper)
                self.assertTrue(payload['plan_error'])
                self.assertEqual(payload['domain_calls'], [])
                self.assertEqual(payload['llo_calls'], [])
                self.assertEqual(payload['writes'], [])

    def test_existing_overlay_is_rejected_before_dispatch_without_reconfiguration(self):
        payload = self.update(overlay=True)
        self.assertTrue(payload['plan_error'])
        self.assertEqual(payload['domain_calls'], [])
        self.assertEqual(payload['llo_calls'], [])
        self.assertEqual(payload['writes'], [])
        self.assertTrue(payload['broker'][SERVICE]['hasOverlay'])

    def test_native_llo_http_errors_and_timeout_propagate_without_touching_other_components(self):
        for backend in ('docker', 'k8s'):
            for outcome in (dict(llo_status=400), dict(llo_status=500), dict(llo_timeout=True)):
                with self.subTest(backend=backend, outcome=outcome):
                    self.check_native(self.update(backend=backend, **outcome), backend, success=False)


if __name__ == '__main__':
    unittest.main()
