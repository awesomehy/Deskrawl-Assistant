"""Synthetic read-cache projection tests: no process or network is opened."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from deskrawl_assistant.adaptation_diagnostics import diagnostics


class CachedClient:
    def __init__(self):
        self._reader = SimpleNamespace(session_id='synthetic-session')
        self.compatibility = {'phase': 'verified', 'message': '连接检测通过'}

    @property
    def connected(self):
        raise AssertionError('UI must not query the process')

    def managed_capabilities(self):
        raise AssertionError('UI must not probe the game')


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.service = SimpleNamespace(
            client=CachedClient(),
            snapshot={'bridge_session': 'synthetic-session', 'complete': True,
                      'transfer': {'available': True}},
            managed_control={'available': True},
            managed_capabilities={'travel': {'available': True},
                                  'rune_synthesis': {'available': True, 'native_verified': True}},
            carriage={'available': False, 'reason': '当前场景没有马车'},
        )

    def by_key(self):
        return {row['key']: row for row in diagnostics(self.service)['features']}

    def test_uses_cached_results_without_probing_and_does_not_claim_live_writes(self):
        before = deepcopy(self.service.snapshot)
        value = diagnostics(self.service)
        self.assertEqual(value['runtime']['status'], 'passed')
        rows = self.by_key()
        self.assertEqual(rows['inventory']['status'], 'passed')
        self.assertEqual(rows['transfer']['status'], 'passed')
        self.assertEqual(rows['rune_synthesis']['status'], 'passed')
        self.assertEqual(rows['auction_upload']['status'], 'pending')
        self.assertNotIn('实机', str(value))
        self.assertIn('执行前', rows['rune_synthesis']['reason'])
        self.assertEqual(self.service.snapshot, before)

    def test_unavailable_scene_or_feature_does_not_mean_adapter_is_broken(self):
        self.service.managed_control = {'available': False, 'reason': '正在切换场景'}
        self.service.managed_capabilities['gem_synthesis'] = {'available': False, 'reason': '尚未开放'}
        rows = self.by_key()
        self.assertEqual(rows['carriage']['status'], 'unavailable')
        self.assertEqual(rows['travel']['status'], 'unavailable')
        self.assertEqual(rows['travel']['reason'], '正在切换场景')
        self.assertEqual(rows['gem_synthesis']['status'], 'unavailable')
        self.assertEqual(rows['inventory']['status'], 'passed')

    def test_disconnected_or_changed_session_cannot_show_cached_success(self):
        self.service.client._reader = None
        self.assertTrue(all(row['status'] == 'pending' for row in self.by_key().values()))
        self.service.client._reader = SimpleNamespace(session_id='new-session')
        self.assertTrue(all(row['status'] == 'pending' for row in self.by_key().values()))

    def test_only_explicit_compatibility_failures_are_blocked(self):
        for phase in ('blocked', 'changed'):
            self.service.client.compatibility = {'phase': phase, 'message': '接口布局需要核验'}
            value = diagnostics(self.service)
            self.assertEqual(value['runtime']['status'], 'blocked')
            self.assertTrue(all(row['status'] == 'blocked' for row in value['features']))
        self.service.client.compatibility = {'phase': 'error', 'message': '暂时无法读取'}
        self.assertEqual(diagnostics(self.service)['runtime']['status'], 'unavailable')
        self.service.client._reader = None
        self.assertEqual(diagnostics(self.service)['runtime']['reason'], '暂时无法读取')

    def test_uninitialized_or_malformed_caches_are_pending(self):
        self.service.snapshot = None
        self.service.managed_capabilities = []
        self.service.managed_control = None
        self.assertTrue(all(row['status'] == 'pending' for row in self.by_key().values()))
        self.service.client.compatibility = {'phase': 'checking'}
        self.assertEqual(diagnostics(self.service)['runtime']['status'], 'pending')


if __name__ == '__main__':
    unittest.main()
