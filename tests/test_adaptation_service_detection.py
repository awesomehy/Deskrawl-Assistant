"""Read-only detection and revalidated rollback using synthetic adapters."""
from dataclasses import replace
import unittest
from unittest.mock import ANY, patch

from tests import test_adaptations
from deskrawl_assistant.adaptation_format import PackageError
from deskrawl_assistant.game_data import active_package


class DetectionServiceTests(unittest.TestCase):
    # Reuse initialization only, not the original test methods.
    setUp = test_adaptations.ServiceTests.setUp

    def test_detect_verifies_without_commit_close_or_apply(self):
        self.service.adaptations.commit(self.package, remember=False)
        candidate = test_adaptations.downloaded_fixture(self.service.adaptations, self.game_root,
                                                        identity='synthetic-candidate')
        with patch.object(self.service.adaptations, 'download', return_value=candidate) as download, \
             patch.object(self.service.adaptations, 'verify_game', return_value=candidate) as verify, \
             patch.object(self.service.adaptations, 'commit') as commit, \
             patch.object(self.client, 'close') as close, \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service.adaptation_start('detect', candidate.manifest['id'])
            self.service.adaptation_task.join(5)
            self.assertFalse(self.service.adaptation_task.is_alive())
            download.assert_called_once_with(candidate.manifest['id'])
            verify.assert_called_once_with(candidate)
            commit.assert_not_called()
            close.assert_not_called()
            apply.assert_not_called()
        self.assertIs(active_package(), self.package)
        self.assertIs(self.service.adaptations.active, self.package)
        self.assertFalse(self.service.busy)
        self.assertEqual(self.service.adaptation_phase, 'idle')

    def test_detect_failure_keeps_selected_adapter_and_connection(self):
        self.service.adaptations.commit(self.package, remember=False)
        with patch.object(self.service.adaptations, 'download', return_value=self.package), \
             patch.object(self.service.adaptations, 'verify_game', side_effect=PackageError('接口检测未通过')), \
             patch.object(self.service.adaptations, 'commit') as commit, \
             patch.object(self.client, 'close') as close, \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service.adaptation_start('detect', self.package.manifest['id'])
            self.service.adaptation_task.join(5)
            self.assertFalse(self.service.adaptation_task.is_alive())
            commit.assert_not_called()
            close.assert_not_called()
            apply.assert_not_called()
        self.assertIs(active_package(), self.package)
        self.assertIn('检测未通过', self.service.adaptation_error)
        self.assertTrue(self.client.connected)
        self.assertFalse(self.service.busy)

    def test_fallback_revalidates_previous_package_before_applying(self):
        previous = test_adaptations.downloaded_fixture(self.service.adaptations, self.game_root,
                                                       identity='synthetic-previous')
        verified = self.service.adaptations.verify_game(previous)
        self.service.adaptations.commit(previous, remember=False)
        self.service.adaptations.commit(self.package, remember=False)
        order = []
        with patch.object(self.service.adaptations, 'mark_failed') as mark_failed, \
             patch.object(self.service.adaptations, 'is_failed', return_value=False), \
             patch.object(self.service.adaptations, 'check', side_effect=lambda: order.append('check')), \
             patch.object(self.service.adaptations, 'verify_game', side_effect=lambda p: order.append('verify') or verified) as verify, \
             patch.object(self.service, '_apply_adaptation', side_effect=lambda *a, **k: order.append('apply')) as apply:
            self.service._adaptation_connect_failed()
            mark_failed.assert_called_once()
            verify.assert_called_once_with(previous)
            apply.assert_called_once_with(verified, remember=False, prepared=ANY)
            self.assertIsNotNone(apply.call_args.kwargs['prepared'])
            self.assertEqual(order, ['check', 'verify', 'apply'])

    def test_failed_previous_verification_never_applies_it(self):
        previous = test_adaptations.downloaded_fixture(self.service.adaptations, self.game_root,
                                                       identity='synthetic-previous')
        self.service.adaptations.commit(previous, remember=False)
        self.service.adaptations.commit(self.package, remember=False)
        with patch.object(self.service.adaptations, 'mark_failed'), \
             patch.object(self.service.adaptations, 'is_failed', return_value=False), \
             patch.object(self.service.adaptations, 'check'), \
             patch.object(self.service.adaptations, 'verify_game', side_effect=PackageError('旧包也不兼容')) as verify, \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service._adaptation_connect_failed()
            verify.assert_called_once_with(previous)
            apply.assert_not_called()
        self.assertIsNot(active_package(), previous)

    def test_transient_connection_failure_does_not_reject_loaded_package(self):
        from deskrawl_assistant.native_memory import MemoryReadError
        self.service.adaptations.commit(self.package, remember=False)
        with patch.object(self.client, 'connect', side_effect=MemoryReadError('游戏尚未载入装备数据')), \
             patch.object(self.service, '_adaptation_connect_failed') as reject:
            self.service._work('connect', {})
        reject.assert_not_called()
        self.assertIs(self.service.adaptations.active, self.package)

    def test_manual_rollback_refreshes_policy_before_validation(self):
        previous = test_adaptations.downloaded_fixture(self.service.adaptations, self.game_root,
                                                       identity='synthetic-previous')
        self.service.adaptations.previous = previous
        order = []
        with patch.object(self.service.adaptations, 'check', side_effect=lambda root: order.append('check')), \
             patch.object(self.service.adaptations, 'verify_game', side_effect=lambda p: order.append('verify') or p), \
             patch.object(self.service, '_apply_adaptation', side_effect=lambda *a, **k: order.append('apply')):
            self.service.adaptation_start('previous')
            self.service.adaptation_task.join(5)
        self.assertEqual(order, ['check', 'verify', 'apply'])

    def test_official_rejection_guides_download_and_later_check_clears_it(self):
        from deskrawl_assistant.adaptation_client import OfficialClientRequired
        self.service.adaptations.commit(self.package, remember=False)
        message = '客户端资源不匹配，请前往 GitHub 官方仓库下载原版助手。'
        with patch.object(self.service.adaptations, 'check', side_effect=OfficialClientRequired(message)):
            self.service.adaptation_start('check')
            self.service.adaptation_task.join(5)
        state = self.service.adaptation_state()
        self.assertTrue(state['official_download_required'])
        self.assertEqual(state['notice']['label'], '资源不匹配')
        self.assertEqual(state['error'], message)
        self.assertIs(self.service.adaptations.active, self.package)
        with patch.object(self.service.adaptations, 'check'):
            self.service.adaptation_start('check')
            self.service.adaptation_task.join(5)
        self.assertFalse(self.service.adaptation_state()['official_download_required'])


if __name__ == '__main__':
    unittest.main()
