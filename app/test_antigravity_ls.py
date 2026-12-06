import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import antigravity_ls as ls
from antigravity import connection_diagnostics
from antigravity_quota import normalize_quota


class LanguageServerTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(tempfile.mkdtemp(prefix='bailong-agy-ls-'))
        self.daemon = self.profile / '.gemini' / 'antigravity' / 'daemon'
        self.daemon.mkdir(parents=True)
        self.addCleanup(ls._hubs.pop, self.profile, None)

    def write(self, path, value, mtime=None):
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def test_generator_metadata_prefers_recent_response_samples(self):
        sid = '23e53a97-3d24-4df6-9da6-9b58949062fd'
        def sample(duration, **usage):
            return {'chatModel': dict(streamingDuration=duration, usage=usage)}
        entries = [sample('1s', responseOutputTokens=t) for t in (590, 60, 80, 100, 120, 140)]
        entries += [sample('1s', outputTokens=500, thinkingOutputTokens=5),
                    sample('1s', responseOutputTokens=601),
                    sample('0.75s', responseOutputTokens=300)]
        entries[-1]['chatModel'].update(timeToFirstToken='0.321s', modelDisplayName='Gemini',
                                       chatStartMetadata={'contextWindowMetadata': {
                                           'estimatedTokensUsed': '1200', 'maxContextTokens': '32000',
                                           'tokenBreakdown': {'groups': [{'name': 'System', 'type': 'SYSTEM',
                                                                        'numTokens': '200', 'children': [
                                                                            {'name': 'Instructions', 'numTokens': 180}]}]},
                                       }})
        with patch.object(ls, '_call', return_value={'generatorMetadata': entries}) as rpc:
            self.assertIsNone(ls.get_cascade_trajectory_generator_metadata(self.profile, '../bad'))
            data = ls.get_cascade_trajectory_generator_metadata(self.profile, 'antigravity:'+sid.upper())
        rpc.assert_called_once_with(self.profile, 'GetCascadeTrajectoryGeneratorMetadata', {
            'cascadeId': sid, 'generatorMetadataOffset': 0, 'includeMessages': False})
        self.assertEqual((data['tok_per_sec'], data['ttft_ms'], data['model_label']), (100, 321, 'Gemini'))
        self.assertEqual((data['context_used'], data['context_limit']), (1200, 32000))
        self.assertEqual(data['token_breakdown'], {'total_tokens': 1200, 'groups': [
            {'name': 'System', 'type': 'SYSTEM', 'tokens': 200, 'children': [{'name': 'Instructions', 'tokens': 180}]}
        ]})

    def test_generator_metadata_short_fallback_and_missing_response(self):
        entries = [{'chatModel': {'streamingDuration': duration, 'usage': usage}} for duration, usage in (
            ('0.5s', {'outputTokens': 200}),
            ('0.5s', {'outputTokens': 35, 'thinkingOutputTokens': '0'}),
            (500, {'responseOutputTokens': 50, 'thinkingOutputTokens': 100}),
            ('0.5s', {'outputTokens': 400, 'thinkingOutputTokens': 400}),
            ('0.5s', {'responseOutputTokens': 55, 'outputTokens': 450}),
            ('0.449s', {'responseOutputTokens': 225}),
            ('nan', {'responseOutputTokens': 500}),
        )]
        sid = '23e53a97-3d24-4df6-9da6-9b58949062fd'
        with patch.object(ls, '_call', side_effect=[{'generatorMetadata': entries}, None]):
            self.assertEqual(ls.get_cascade_trajectory_generator_metadata(self.profile, sid)['tok_per_sec'], 100)
            self.assertIsNone(ls.get_cascade_trajectory_generator_metadata(self.profile, sid))

    def test_user_plan_has_profile_scoped_ttl_and_retries_unavailable_status(self):
        status = {'userStatus': {'planStatus': {'planInfo': {'planName': ' Pro '}},
                                 'name': 'Example', 'email': 'pet@example.invalid'}}
        with patch.object(ls, '_call', side_effect=[status, None, status]) as rpc, \
                patch.object(ls.time, 'monotonic', side_effect=[10, 129, 130, 131, 134]):
            plan = ls.fetch_user_plan(self.profile)
            self.assertEqual(plan, {'plan_name': 'Pro', 'email': 'pet@example.invalid', 'user_name': 'Example'})
            self.assertEqual(ls.fetch_user_plan(self.profile), plan)
            self.assertIsNone(ls.fetch_user_plan(self.profile))
            self.assertIsNone(ls.fetch_user_plan(self.profile))
            self.assertEqual(ls.fetch_user_plan(self.profile), plan)
        self.assertEqual(rpc.call_count, 3)
        rpc.assert_called_with(self.profile, 'GetUserStatus', ls.METADATA)

    def test_discovery_validates_and_rechecks_cached_pid(self):
        for index, fields in enumerate((
            dict(pid=1, httpPort=1001, csrfToken='old'),
            dict(pid=2, httpsPort=1002, csrfToken='new'),
            dict(pid=3, httpPort=1003, csrfToken='dead'),
            dict(pid=1, httpPort=True, httpsPort=65536, csrfToken='invalid'),
            dict(pid=1, httpPort=1004),
        )):
            self.write(self.daemon / f'hub_{index}.json', fields, 1000 + index)
        live = {1, 2}
        with patch.object(ls.psutil, 'pid_exists', side_effect=live.__contains__):
            self.assertEqual(ls.discover_live_hub(self.profile)['httpsPort'], 1002)
            with patch.object(ls, '_read_object', wraps=ls._read_object) as read:
                self.assertEqual(ls.discover_live_hub(self.profile)['csrfToken'], 'new')
                read.assert_not_called()
            live.remove(2)
            self.assertEqual(ls.discover_live_hub(self.profile)['httpPort'], 1001)
            live.clear()
            self.assertIsNone(ls.discover_live_hub(self.profile))

    def test_rpc_falls_back_to_loopback_https_without_redirecting(self):
        hub = dict(pid=1, csrfToken='local', httpPort=1001, httpsPort=1002)
        with patch.object(ls, 'discover_live_hub', return_value=hub), \
                patch.object(ls.http.client, 'HTTPConnection') as http, \
                patch.object(ls.http.client, 'HTTPSConnection') as https:
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status, response.length = 200, 0
            response.read1.side_effect = [b'{"userStatus": {}}', b'']
            self.assertEqual(ls.get_user_status(self.profile), {'userStatus': {}})
            self.assertEqual(http.call_args.args, ('127.0.0.1', 1001))
            self.assertEqual(https.call_args.args, ('127.0.0.1', 1002))
            self.assertLessEqual(https.call_args.kwargs['timeout'], 2.2)
            self.assertEqual(https.call_args.kwargs['context'].verify_mode, ssl.CERT_NONE)
            args, kwargs = https.return_value.request.call_args
            self.assertEqual(args, ('POST', '/exa.language_server_pb.LanguageServerService/GetUserStatus'))
            self.assertEqual(kwargs['headers']['x-codeium-csrf-token'], 'local')
            self.assertEqual(json.loads(kwargs['body']), ls.METADATA)

    def test_rpc_rejects_invalid_truncated_and_oversized_responses(self):
        hub = dict(pid=1, csrfToken='local', httpPort=1001, httpsPort=None)
        with patch.object(ls, 'discover_live_hub', return_value=hub), \
                patch.object(ls.http.client, 'HTTPConnection', return_value=MagicMock()) as http, \
                patch.object(ls, 'RPC_LIMIT', 12):
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            for length, chunks in ((0, [b'{broken', b'']), (2, [b'{}', b'']), (0, [b' ' * 13])):
                with self.subTest(length=length, chunks=chunks):
                    response.length, response.read1.side_effect = length, chunks
                    self.assertIsNone(ls.get_user_status(self.profile))

    def test_quota_summary_and_model_families(self):
        reset = '2026-12-01T12:00:00Z'
        groups = [dict(displayName='Claude', buckets=[
            dict(window='5h', remainingFraction=0, resetTime=reset),
            dict(window='weekly', remainingFraction=.75),
            dict(window='daily', remainingFraction=.25),
        ])]
        for result in (dict(response=dict(groups=groups)), dict(groups=groups)):
            with patch.object(ls, '_call', return_value=result) as rpc:
                windows = normalize_quota(ls.retrieve_user_quota_summary(self.profile))['pools']['Claude']
                self.assertEqual([w['remaining'] for w in windows], [0, 75])
                self.assertEqual(windows[0]['resetsAt'], ls.reset_time(reset))
                rpc.assert_called_once_with(self.profile, 'RetrieveUserQuotaSummary', ls.METADATA)

        configs = [
            dict(label='Gemini Flash', modelOrAlias={'model': 'FLASH'}, quotaInfo={'remainingFraction': .8}),
            dict(label='Gemini Pro', modelOrAlias={'alias': 'PRO'}, quotaInfo={'resetTime': reset}),
            dict(label='Gemini Argon', modelOrAlias={'model': 'ARGON'}, quotaInfo={'remainingFraction': .25}),
            dict(label='Claude', modelOrAlias={'model': 'CLAUDE'}, quotaInfo={'remainingFraction': '0.5'}),
            dict(label='Claude', disabled=True, modelOrAlias={'model': 'DISABLED'}, quotaInfo={'resetTime': reset}),
            dict(label='Claude', modelOrAlias={'model': 'CLAUDE'}, quotaInfo={'resetTime': reset}),
        ]
        with patch.object(ls, '_call', side_effect=[{'response': {'groups': []}}, {'clientModelConfigs': configs}]) as rpc:
            self.assertIsNone(ls.retrieve_user_quota_summary(self.profile))
            pools = normalize_quota(ls.get_cascade_model_config_data(self.profile))['pools']
            self.assertEqual({label: windows[0]['remaining'] for label, windows in pools.items()},
                             {'Google Gemini': 0, 'Gemini 4 Argon': 25, 'Anthropic Claude': 50})
            self.assertEqual(pools['Google Gemini'][0]['name'], '当前窗口')
            self.assertEqual(pools['Google Gemini'][0]['resetsAt'], ls.reset_time(reset))
            self.assertEqual(rpc.call_args.args, (self.profile, 'GetCascadeModelConfigData', {}))

    def test_diagnostics_without_sidecar(self):
        def quota_item(**kwargs):
            return next(i for i in connection_diagnostics(self.profile, now=1000, **kwargs)['items'] if i['key'] == 'quota')

        self.assertEqual(quota_item()['state'], 'unavailable')
        capsule_export = self.profile / '.gemini' / 'config' / 'agy-capsule' / 'quota-export.json'
        capsule_export.parent.mkdir(parents=True, exist_ok=True)
        self.write(capsule_export, {'providers': []})
        self.assertEqual(quota_item()['state'], 'degraded')
        self.assertIn('外部额度导出', quota_item()['summary'])
        capsule_export.unlink()
        self.write(self.daemon / 'hub_live.json', dict(pid=4, csrfToken='local', httpPort=1001))
        with patch.object(ls.psutil, 'pid_exists', return_value=True):
            self.assertEqual(quota_item()['state'], 'degraded')
            self.assertIn('语言服务', quota_item()['summary'])
            self.assertEqual(quota_item(quota={'observed': 990, 'pools': {'Claude': [{}]}})['state'], 'available')

    def test_waiting_steps_and_project_resolution(self):
        project = 'aaaaaaaa-1111-1111-1111-111111111111'
        registry = self.profile / '.gemini' / 'config' / 'projects'
        registry.mkdir(parents=True)
        self.write(registry / (project + '.json'), {'name': 'Named project'})

        def sid(number):
            return f'AAAAAAAA-2222-2222-2222-{number:012d}'

        def summary(step, **fields):
            return dict({'status': 'CASCADE_RUN_STATUS_BUSY',
                         'waitingSteps': [{'step': step, 'stepIndex': '3'}]}, **fields)

        stamp = '2026-12-01T12:00:00Z'
        trajectories = {
            sid(1): summary({'case': 'askQuestion'}, trajectoryMetadata={'projectId': project}, lastModifiedTime=stamp),
            sid(2): summary({'runCommand': {}}, workspaces=[{'workspaceFolderAbsoluteUri': 'file:///E:/A%20folder/'}]),
            sid(3): summary({'case': 'openBrowserUrl'}, status='CASCADE_RUN_STATUS_IDLE', hasActiveChildren=True,
                            trajectoryMetadata={'workspaceUris': ['E:\\another']}),
            sid(4): summary({'permission': {}}, annotations={'title': 'Review'}),
            sid(5): summary({'requestedInteraction': {}}, summary='Confirm'),
            sid(6): summary({}, killed=True),
            sid(7): summary({}, latestExecutorTerminationReason='EXECUTOR_TERMINATION_REASON_USER_CANCELED'),
            sid(8): summary({}, waitingSteps=[]),
            sid(9): summary({}, status='CASCADE_RUN_STATUS_IDLE'),
            'invalid': summary({}),
        }
        with patch.object(ls, '_call', return_value={'trajectorySummaries': trajectories}) as rpc:
            waiting = ls.fetch_live_waiting_projects(self.profile)
            rpc.assert_called_once_with(self.profile, 'GetAllCascadeTrajectories', {'excludeSubtrajectories': True})
        self.assertEqual(len(waiting), 5)
        for n, expected in enumerate((
            ('input', '提问等待回答', 'Named project'),
            ('approval', '终端命令待确认', 'A folder'),
            ('approval', '打开网页待确认', 'another'),
            ('approval', '等待确认', 'Review'),
            ('approval', '等待确认', 'Confirm'),
        ), 1):
            key = 'antigravity:' + sid(n).lower()
            item = waiting[key]
            self.assertEqual((item['waiting_reason'], item['display'], item['title']), expected)
            self.assertEqual((item['session'], item['state'], item['step_index']), (key, 'waiting', 3))
        self.assertEqual(next(iter(waiting.values()))['updated_at_ms'], int(ls.reset_time(stamp) * 1000))
        with patch.object(ls, 'get_all_cascade_trajectories', side_effect=[None, {'trajectorySummaries': {}}]):
            self.assertIsNone(ls.fetch_live_waiting_projects(self.profile))
            self.assertEqual(ls.fetch_live_waiting_projects(self.profile), {})
