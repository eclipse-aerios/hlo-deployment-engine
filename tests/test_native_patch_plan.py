"""Native UPDATE plans validate every target before domain mutation."""
import copy
import unittest
from unittest.mock import patch

from test_helm_deployment import load_runtime, SERVICE, COMPONENT, IE, LLO
from test_helm_patch import UPDATING, RUNNING, response

DOMAIN = 'urn:ngsi-ld:Domain:native'
SECOND = SERVICE + ':Component:second'
UNTOUCHED = SERVICE + ':Component:untouched'
URL = 'https://native-domain.invalid'


def entities(technology='Docker'):
    return {
        SERVICE: dict(id=SERVICE, type='Service', actionType='DEPLOYED', hasOverlay=False),
        COMPONENT: dict(id=COMPONENT, type='ServiceComponent', service=SERVICE,
                        serviceComponentStatus=UPDATING, infrastructureElement=IE,
                        containerType='Docker', containerImage='registry.invalid:5443/team/app:2',
                        containerResource=None, networkPorts=[],
                        envVars=[dict(key='VALUES', value='native string'), dict(key='KEEP', value='yes')],
                        cliArgs=[dict(key='--set', value='one'), dict(key='--set', value='two')],
                        isPrivate=True, repoUsername='fixture-user', repoPassword='fixture-password',
                        exposePorts=False, isJob=False),
        IE: dict(id=IE, type='InfrastructureElement', hostname='rpi-existing',
                 containerTechnology=technology, domain=DOMAIN, lowLevelOrchestrator=LLO),
        DOMAIN: dict(id=DOMAIN, type='Domain', publicUrl=URL),
        LLO: dict(id=LLO, type='LowLevelOrchestrator', domain=DOMAIN),
        UNTOUCHED: dict(id=UNTOUCHED, type='ServiceComponent', service=SERVICE,
                        serviceComponentStatus=RUNNING, infrastructureElement='stale-unused'),
    }


def component(rt, broker, identity=COMPONENT):
    stored = broker[identity]
    actual = broker[stored['infrastructureElement']]
    return rt.hlo.ServiceComponent(
        id=identity, service=dict(id=SERVICE), image=stored['containerImage'],
        containerType=stored.get('containerType') or 'Docker',
        infrastructure_element=dict(id=actual['id'], hostname=actual['hostname'],
                                    container_technology=actual['containerTechnology'],
                                    domain=dict(id=DOMAIN), low_level_orchestrator=dict(id=LLO)),
        envVars=stored['envVars'], cliArgs=stored['cliArgs'], exposePorts=stored['exposePorts'],
        isJob=stored['isJob'], is_private=stored['isPrivate'],
        credentials=dict(username=stored['repoUsername'], password=stored['repoPassword']))


class NativeUpdatePlanTests(unittest.TestCase):
    def setUp(self):
        self.context = load_runtime()
        self.rt = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.broker = entities()
        self.rt.cb.return_value.query_entity.side_effect = self.query
        self.rt.cb.return_value.query_entity_attrs.side_effect = self.query

    def query(self, entity_id, **kwargs):
        return copy.deepcopy(self.broker.get(entity_id))

    def message(self, *components, untouched=False):
        message = self.rt.envelopes.HLODeploymentEngineInput()
        for entry in components or (component(self.rt, self.broker),):
            message.service_component_allocations.add().new_allocated_service_component.CopyFrom(entry)
        if untouched:
            entry = message.service_component_allocations.add().new_allocated_service_component
            entry.id, entry.service.id = UNTOUCHED, SERVICE
        return message

    def assert_invalid(self, message):
        before = copy.deepcopy(self.broker)
        with patch.object(self.rt.client.requests, 'put') as put, \
             patch.object(self.rt.llo.requests, 'patch') as llo, \
             patch.object(self.rt.shim, 'allocate_subnet') as overlay:
            with self.assertRaises(self.rt.loop.errors.aeriosError):
                self.rt.loop._build_execution_plan(message)
        put.assert_not_called()
        llo.assert_not_called()
        overlay.assert_not_called()
        self.assertEqual(self.broker, before)

    def test_each_native_backend_builds_target_only_plan_without_any_dispatch(self):
        for technology in ('Docker', 'Kubernetes'):
            with self.subTest(technology=technology):
                self.broker = entities(technology)
                with patch.object(self.rt.client.requests, 'put') as put, \
                     patch.object(self.rt.llo.requests, 'patch') as llo:
                    plan = self.rt.loop._build_execution_plan(self.message(untouched=True))
                self.assertEqual(plan['updating_components'], [COMPONENT])
                self.assertEqual(plan['service_level_calls'], [])
                self.assertEqual([x['service_component_id'] for x in plan['component_level_calls']], [COMPONENT])
                self.assertEqual(plan['component_level_calls'][0]['method_name'], 'request_update_scompenent')
                put.assert_not_called()
                llo.assert_not_called()
                queried = [c.kwargs.get('entity_id') for c in self.rt.cb.return_value.query_entity.call_args_list]
                self.assertNotIn('stale-unused', queried)

    def test_late_invalid_target_rejects_complete_plan_without_mutation(self):
        good = component(self.rt, self.broker)
        self.broker[SECOND] = copy.deepcopy(self.broker[COMPONENT])
        self.broker[SECOND]['id'] = SECOND
        original = component(self.rt, self.broker, SECOND)
        for field in ('image', 'class', 'assignment', 'technology', 'hostname', 'domain', 'llo',
                      'runtime_flag', 'credentials', 'environment', 'arguments', 'membership'):
            late = type(original)()
            late.CopyFrom(original)
            if field == 'image': late.image = 'nginx:'
            elif field == 'class': late.containerType = 'HelmChart'
            elif field == 'assignment': late.infrastructure_element.id = IE + '-other'
            elif field == 'technology': late.infrastructure_element.container_technology = 'containerd'
            elif field == 'hostname': late.infrastructure_element.hostname = 'other-host'
            elif field == 'domain': late.infrastructure_element.domain.id = DOMAIN + '-other'
            elif field == 'llo': late.infrastructure_element.low_level_orchestrator.id = LLO + '-other'
            elif field == 'runtime_flag': late.exposePorts = True
            elif field == 'credentials': late.credentials.password = 'different'
            elif field == 'environment': late.envVars[0].value = 'different'
            elif field == 'arguments': late.cliArgs[0].value = 'different'
            elif field == 'membership': late.service.id = 'urn:ngsi-ld:Service:other'
            with self.subTest(field=field):
                self.assert_invalid(self.message(good, late))

    def test_missing_assignment_and_duplicate_target_are_rejected(self):
        good = component(self.rt, self.broker)
        missing = type(good)()
        missing.CopyFrom(good)
        missing.ClearField('infrastructure_element')
        self.assert_invalid(self.message(missing))
        self.assert_invalid(self.message(good, good))

    def test_actual_invalid_context_is_rejected_independently_of_wire(self):
        for identity, field, value in (
            (IE, 'id', IE + '-wrong'), (IE, 'type', 'Domain'),
            (IE, 'containerTechnology', 'containerd'), (IE, 'hostname', ''),
            (IE, 'domain', 'missing'), (IE, 'lowLevelOrchestrator', 'missing'),
            (DOMAIN, 'id', DOMAIN + '-wrong'), (DOMAIN, 'publicUrl', ''),
            (LLO, 'id', LLO + '-wrong'), (LLO, 'domain', DOMAIN + '-wrong'),
            (COMPONENT, 'containerType', 'Kubernetes'), (COMPONENT, 'containerImage', ''),
            (COMPONENT, 'containerResource', 'https://charts.invalid|web:1'),
            (COMPONENT, 'service', 'other-service'), (COMPONENT, 'isJob', True),
            (COMPONENT, 'envVars', [{'key': 'BAD', 'value': True}])):
            self.broker = entities()
            valid_wire = component(self.rt, self.broker)
            self.broker[identity][field] = value
            with self.subTest(identity=identity, field=field):
                self.assert_invalid(self.message(valid_wire))

    def test_current_non_updating_status_does_not_dispatch(self):
        wire = component(self.rt, self.broker)
        self.broker[COMPONENT]['serviceComponentStatus'] = RUNNING
        plan = self.rt.loop._build_execution_plan(self.message(wire))
        self.assertEqual(plan['component_level_calls'], [])
        self.assertEqual(plan['updating_components'], [])

    def test_existing_overlay_rejects_before_any_allocation_or_dispatch(self):
        wire = component(self.rt, self.broker)
        self.broker[SERVICE]['hasOverlay'] = True
        self.assert_invalid(self.message(wire))
        with patch.object(self.rt.client.requests, 'put') as put:
            with self.assertRaises(self.rt.loop.errors.InvalidArgumentError):
                self.rt.client.HLOALClient(URL).request_update_scompenent(wire)
        put.assert_not_called()

    def test_domain_client_independently_revalidates_before_put(self):
        client = self.rt.client.HLOALClient(URL)
        wire = component(self.rt, self.broker)
        for field in ('status', 'assignment', 'image', 'service', 'route'):
            self.broker = entities()
            candidate = type(wire)()
            candidate.CopyFrom(wire)
            if field == 'status': self.broker[COMPONENT]['serviceComponentStatus'] = RUNNING
            elif field == 'assignment': candidate.infrastructure_element.id = 'other'
            elif field == 'image': candidate.image = 'different:latest'
            elif field == 'service': candidate.service.id = 'other'
            elif field == 'route': self.broker[DOMAIN]['publicUrl'] = 'https://other.invalid'
            with self.subTest(field=field), patch.object(self.rt.client.requests, 'put') as put:
                with self.assertRaises(self.rt.loop.errors.aeriosError):
                    client.request_update_scompenent(candidate, SERVICE)
                put.assert_not_called()

    def test_domain_put_preserves_effective_snapshot_and_uses_existing_domain(self):
        for technology, kind in (('Docker', 'ServiceComponentDocker'),
                                  ('Kubernetes', 'ServiceComponentK8s')):
            with self.subTest(technology=technology):
                self.broker = entities(technology)
                wire = component(self.rt, self.broker)
                before = copy.deepcopy(self.broker)
                with patch.object(self.rt.client.requests, 'put', return_value=response(200)) as put:
                    result = self.rt.client.HLOALClient(URL).request_update_scompenent(wire)
                self.assertEqual(result.status_code, 200)
                params = put.call_args.kwargs
                self.assertEqual(params['url'], URL + '/hlo_al/services/' + SERVICE)
                body = params['json']['service_component']
                self.assertEqual(body['orchestration_type'], kind)
                self.assertEqual(body['image'], wire.image)
                self.assertEqual(body['envVars'], self.broker[COMPONENT]['envVars'])
                self.assertEqual(body['cliArgs'], self.broker[COMPONENT]['cliArgs'])
                self.assertEqual(body['infrastructure_element'], {'id': IE, 'hostname': 'rpi-existing'})
                self.assertEqual(body['repoPassword'], self.broker[COMPONENT]['repoPassword'])
                self.assertFalse(body['exposePorts'])
                self.assertEqual(self.broker, before)
                result.json.assert_not_called()

    def test_legacy_missing_type_is_valid_without_backfill(self):
        del self.broker[COMPONENT]['containerType']
        wire = component(self.rt, self.broker)
        plan = self.rt.loop._build_execution_plan(self.message(wire))
        self.assertEqual(plan['updating_components'], [COMPONENT])
        self.assertNotIn('containerType', self.broker[COMPONENT])

    def test_invalid_domain_base_urls_are_rejected_before_dispatch(self):
        for url in ('https://native-domain.invalid:bad', 'https://native-domain.invalid:70000',
                    'https://native-domain.invalid:0', 'https://host with space.invalid',
                    URL + '#fragment', URL + '?redirect=other', 'https://user:password@host.invalid',
                    'https://host.invalid\\other', URL + '\x00'):
            self.broker = entities()
            wire = component(self.rt, self.broker)
            self.broker[DOMAIN]['publicUrl'] = url
            with self.subTest(url=url):
                self.assert_invalid(self.message(wire))
        self.broker = entities()
        self.broker[DOMAIN]['publicUrl'] = URL + ':5443/prefix/'
        plan = self.rt.loop._build_execution_plan(self.message())
        self.assertEqual(plan['component_level_calls'][0]['client'].api_url, URL + ':5443/prefix/')

    def test_late_malformed_helm_spec_rejects_mixed_plan_before_dispatch(self):
        good = component(self.rt, self.broker)
        helm_ie = IE + '-kubernetes'
        self.broker[helm_ie] = dict(self.broker[IE], id=helm_ie,
                                    hostname='kubernetes-existing', containerTechnology='Kubernetes')
        self.broker[SECOND] = dict(self.broker[COMPONENT], id=SECOND, infrastructureElement=helm_ie,
                                   containerType='HelmChart', containerImage='https://charts.invalid|web:1',
                                   containerResource='https://charts.invalid|web:1',
                                   envVars=[{'key': 'VALUES', 'value': '{}'}], cliArgs=[])
        valid = component(self.rt, self.broker, SECOND)
        for kind, value in (('image', 'nginx:latest'), ('image', 'https://charts.invalid|web:'),
                            ('values', 'not JSON'), ('values', '[]'), ('duplicate_values', '{}')):
            late = type(valid)()
            late.CopyFrom(valid)
            if kind == 'image':
                late.image = value
            elif kind == 'values':
                late.envVars[0].value = value
            else:
                late.envVars.add(key='VALUES', value=value)
            with self.subTest(kind=kind, value=value):
                self.assert_invalid(self.message(good, late))
        plan = self.rt.loop._build_execution_plan(self.message(good, valid))
        self.assertEqual([entry['service_component_id'] for entry in plan['component_level_calls']],
                         [COMPONENT, SECOND])


if __name__ == '__main__':
    unittest.main()
