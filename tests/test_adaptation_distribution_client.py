"""Synthetic signed packages only; no game process, real adapters or networking."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from deskrawl_assistant.adaptation_client import AdaptationClient, game_fingerprint
from deskrawl_assistant.adaptation_format import PackageError, canonical, create_archive, verify_archive
from deskrawl_assistant.game_data import select_package
from tests.test_adaptations import fixture


class DistributionClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.game = self.root / 'game'
        self.raw, self.package, self.keys, self.key = fixture(root=self.game)
        self.rows = [self.row(self.package, self.raw)]
        self.archives = {self.package.manifest['id']: self.raw}
        self.calls = []
        self.client = AdaptationClient(self.root / 'user/selection.json', trusted_keys=self.keys, transport=self.transport)
        self.client.game_root = self.game
        self.addCleanup(select_package, None)

    def row(self, package, raw):
        return {'manifest': deepcopy(package.manifest), 'sha256': package.sha256, 'size': len(raw),
                'recommended': True, 'distribution_revision': 1,
                'distribution': {'game_versions': ['1.2.3', '1.2.3a'], 'helper_min': '1.6.11',
                                 'helper_max': None, 'allow_future': True}}

    def transport(self, url, limit):
        self.calls.append(url)
        if url.endswith('/catalogue-v2'):
            return canonical({'schema': 2, 'items': self.rows})
        return self.archives[url.rsplit('/', 1)[-1]]

    def add_package(self, identity, revision):
        manifest = dict(self.package.manifest, id=identity, revision=revision)
        raw = create_archive(manifest, self.package.files, self.key, 'test')
        package = verify_archive(raw, self.keys)
        self.rows.append(self.row(package, raw)); self.archives[identity] = raw
        return package

    def test_distribution_labels_do_not_rewrite_signed_archive_or_assert_usability(self):
        (self.game / 'GameAssembly.dll').write_bytes(b'future version')
        row = self.client.check()['items'][0]
        self.assertTrue(row['eligible']); self.assertEqual(row['verification_status'], 'pending')
        self.assertEqual(row['game_version'], '1.2.3')
        self.assertEqual(row['distribution']['game_versions'], ['1.2.3', '1.2.3a'])
        package = self.client.download('test-v1')
        original = deepcopy(package.manifest)
        with patch('deskrawl_assistant.adaptation_compatibility.prepare_package',
                   side_effect=lambda p, root, hashes: replace(p, verified_game_files=hashes)):
            checked = self.client.verify_game(package)
        self.assertEqual(checked.manifest, original)
        self.assertEqual(self.client.state()['items'][0]['verification_status'], 'verified')
        self.assertIsNone(self.client.active); self.assertFalse(self.client.preference.exists())

    def test_exact_only_policy_rejects_changed_files_before_download(self):
        self.rows[0]['distribution']['allow_future'] = False
        (self.game / 'GameAssembly.dll').write_bytes(b'future version')
        state = self.client.check()
        self.assertFalse(state['items'][0]['eligible'])
        with self.assertRaisesRegex(PackageError, '精确'):
            self.client.download('test-v1')
        self.assertFalse(any('/packages/' in url for url in self.calls))

    def test_helper_range_is_signed_intersection_and_incompatible_rows_stay_visible(self):
        self.rows[0]['manifest']['helper_min'] = '9.0.0'
        self.rows[0]['distribution']['helper_min'] = '1.0.0'
        row = self.client.check()['items'][0]
        self.assertEqual(row['effective_helper_min'], '9.0.0')
        self.assertFalse(row['helper_supported']); self.assertFalse(row['eligible'])
        with self.assertRaisesRegex(PackageError, '助手版本'):
            self.client.download('test-v1')

    def test_server_policy_is_rechecked_immediately_before_download(self):
        self.client.check()
        self.rows[0]['distribution']['helper_min'] = '9.0.0'
        with self.assertRaisesRegex(PackageError, '助手版本'):
            self.client.download('test-v1')
        self.assertFalse(any('/packages/' in url for url in self.calls))

    def test_policy_revoked_between_selection_and_download_does_not_poison_later_retry(self):
        calls = []
        def changing_policy(url, limit):
            if url.endswith('/catalogue-v2'):
                calls.append(url)
                if len(calls) == 2:
                    self.rows[0]['distribution']['helper_min'] = '9.0.0'
            return self.transport(url, limit)
        self.client.transport = changing_policy
        with self.assertRaisesRegex(PackageError, '助手版本'):
            self.client.startup_package()
        self.assertFalse(self.client.verifications)
        self.rows[0]['distribution']['helper_min'] = '1.6.11'
        self.assertEqual(self.client.startup_package().manifest['id'], 'test-v1')

    def test_helper_upper_bound_and_empty_intersection_cannot_be_widened(self):
        self.rows[0]['manifest']['helper_max'] = '1.9.9'
        self.rows[0]['distribution'].update(helper_min='9.0.0', helper_max=None)
        row = self.client.check()['items'][0]
        self.assertEqual((row['effective_helper_min'], row['effective_helper_max']), ('9.0.0', '1.9.9'))
        self.assertFalse(row['helper_supported'])

    def test_retracted_archive_cannot_be_reverified_for_rollback(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        self.client.commit(checked)
        self.rows.clear(); self.client.check()
        with self.assertRaisesRegex(PackageError, '停止提供'):
            self.client.verify_game(checked)
        self.assertIs(self.client.active, checked)

    def test_transport_failure_does_not_retry_every_candidate_or_blacklist_packages(self):
        self.add_package('test-v2', 2)
        with patch.object(self.client, 'download', side_effect=OSError('offline')) as download:
            with self.assertRaises(OSError): self.client.startup_package()
        self.assertEqual(download.call_count, 1)
        self.assertTrue(all(row['verification_status'] == 'pending' for row in self.client.state()['items']))

    def test_changed_game_policy_after_download_is_enforced_before_verify(self):
        package = self.client.download('test-v1')
        self.rows[0]['distribution']['allow_future'] = False
        (self.game / 'GameAssembly.dll').write_bytes(b'changed')
        self.client.check()
        with patch('deskrawl_assistant.adaptation_compatibility.prepare_package') as prepare:
            with self.assertRaisesRegex(PackageError, '精确'):
                self.client.verify_game(package)
        prepare.assert_not_called()
        self.assertFalse(self.client.is_failed(package))

    def test_distribution_cannot_authorize_a_different_signed_manifest(self):
        self.rows[0]['manifest']['notes'] = 'tampered catalogue metadata'
        with self.assertRaisesRegex(PackageError, '选择不一致'):
            self.client.download('test-v1')

    def test_malformed_v2_never_falls_back_to_legacy(self):
        for mutation in ('missing', 'revision', 'policy'):
            row = deepcopy(self.rows[0])
            if mutation == 'missing': row.pop('distribution')
            elif mutation == 'revision': row['distribution_revision'] = True
            else: row['distribution']['allow_future'] = 'yes'
            self.client.transport = lambda url, limit, row=row: canonical({'schema': 2, 'items': [row]})
            with self.assertRaises(PackageError): self.client.check()
        with patch.object(self.client, 'transport', return_value=b'not json') as transport:
            with self.assertRaises(PackageError): self.client.check()
            self.assertEqual(transport.call_count, 1)

    def test_only_http_404_or_explicit_schema_one_support_legacy(self):
        legacy = {key: value for key, value in self.rows[0].items() if key not in ('distribution', 'distribution_revision')}
        def old_server(url, limit):
            self.calls.append(url)
            if url.endswith('/catalogue-v2'): raise HTTPError(url, 404, 'old', {}, None)
            return canonical({'schema': 1, 'items': [legacy]})
        self.client.transport = old_server
        self.assertTrue(self.client.check()['items'][0]['eligible'])
        self.assertTrue(self.calls[-1].endswith('/catalogue'))
        self.client.transport = lambda url, limit: canonical({'schema': 1, 'items': [legacy]})
        self.assertTrue(self.client.check()['items'][0]['eligible'])
        with patch.object(self.client, 'transport', side_effect=HTTPError('test', 403, 'denied', {}, None)) as call:
            with self.assertRaises(HTTPError): self.client.check()
            self.assertEqual(call.call_count, 1)

    def test_candidate_failure_continues_and_does_not_rehash_before_each_candidate(self):
        self.add_package('test-v2', 2); attempts = []
        from deskrawl_assistant.adaptation_compatibility import prepare_package
        def prepare(package, root, hashes):
            attempts.append(package.manifest['id'])
            if package.manifest['id'] == 'test-v2': raise PackageError('synthetic mismatch')
            return prepare_package(package, root, hashes)
        with patch('deskrawl_assistant.adaptation_compatibility.prepare_package', side_effect=prepare), \
             patch('deskrawl_assistant.adaptation_client.game_fingerprint', wraps=game_fingerprint) as fingerprint:
            self.assertEqual(self.client.startup_package().manifest['id'], 'test-v1')
            self.assertEqual(fingerprint.call_count, 2)  # Initial discovery + final verification.
        self.assertEqual(attempts, ['test-v2', 'test-v1'])
        self.assertEqual(self.client.state()['items'][1]['verification_status'], 'failed')

    def test_preferred_candidate_precedes_recommended_at_same_match_quality(self):
        self.add_package('test-v2', 2)
        self.client.preferred = 'test-v1'
        self.assertEqual(self.client.startup_package().manifest['id'], 'test-v1')

    def test_failure_is_scoped_to_archive_and_fingerprint_and_explicit_retry_is_allowed(self):
        self.client.check(); self.client.mark_failed(self.package, 'failed once')
        self.assertTrue(self.client.is_failed(self.package))
        with self.assertRaises(PackageError): self.client.startup_package()
        checked = self.client.verify_game(self.client.download('test-v1'))
        self.assertFalse(self.client.is_failed(checked))
        self.client.mark_failed(checked)
        other = self.add_package('test-v2', 2)
        self.assertFalse(self.client.is_failed(other))
        (self.game / 'GameAssembly.dll').write_bytes(b'new fingerprint')
        self.client.check()
        self.assertFalse(self.client.is_failed(checked))

    def test_repeated_directory_check_uses_stats_but_changed_files_rehash(self):
        with patch('deskrawl_assistant.adaptation_client.game_fingerprint', wraps=game_fingerprint) as fingerprint:
            self.client.check(); self.client.check(); self.client.check()
            self.assertEqual(fingerprint.call_count, 1)
            (self.game / 'UnityPlayer.dll').write_bytes(b'changed')
            self.client.check()
            self.assertEqual(fingerprint.call_count, 2)

    def test_exact_fast_path_still_detects_replacement_during_validation(self):
        package = self.client.download('test-v1')
        def changing(package, root, hashes):
            (self.game / 'UnityPlayer.dll').write_bytes(b'changed during validation')
            return replace(package, verified_game_files=hashes)
        with patch('deskrawl_assistant.adaptation_compatibility.prepare_package', side_effect=changing):
            with self.assertRaisesRegex(PackageError, '游戏文件发生变化'):
                self.client.verify_game(package)
        self.assertIsNone(self.client.active); self.assertFalse(self.client.preference.exists())

    def test_commit_detects_replacement_after_successful_validation(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        (self.game / 'UnityPlayer.dll').write_bytes(b'replaced after validation')
        with self.assertRaisesRegex(PackageError, '提交前'):
            self.client.commit(checked)
        self.assertIsNone(self.client.active); self.assertFalse(self.client.preference.exists())

    def test_external_or_copied_package_cannot_borrow_a_download_receipt(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        for package in (self.package, replace(checked)):
            with self.subTest(copied=package is not self.package):
                for operation in (self.client.verify_game, self.client.prepare_commit, self.client.commit):
                    with self.assertRaisesRegex(PackageError, '来源'):
                        operation(package)
        other = AdaptationClient(self.root / 'other.json', trusted_keys=self.keys, transport=self.transport)
        other.game_root = self.game
        with self.assertRaisesRegex(PackageError, '来源'):
            other.verify_game(checked)
        self.assertIsNone(self.client.active)
        self.assertFalse(self.client.preference.exists())

    def test_download_requires_verification_of_the_exact_runtime_view(self):
        downloaded = self.client.download('test-v1')
        for operation in (self.client.prepare_commit, self.client.commit):
            with self.assertRaisesRegex(PackageError, '尚未通过'):
                operation(downloaded)
        verified = self.client.verify_game(downloaded)
        with self.assertRaisesRegex(PackageError, '尚未通过'):
            self.client.commit(downloaded)
        self.client.commit(verified)
        self.assertIs(self.client.active, verified)

    def test_mutated_signed_or_derived_data_cannot_use_original_provenance(self):
        for target in ('manifest', 'files', 'decoded', 'verified'):
            with self.subTest(target=target):
                checked = self.client.verify_game(self.client.download('test-v1'))
                if target == 'manifest': checked.manifest['notes'] = 'changed'
                elif target == 'files': checked.files['carriage-types.json'] = b'{"changed":true}'
                elif target == 'decoded': checked.decoded_data['carriage-types.json'] = {'changed': True}
                else: checked.verified_game_files['GameAssembly.dll'] = '0' * 64
                for operation in (self.client.verify_game, self.client.prepare_commit, self.client.commit):
                    with self.assertRaisesRegex(PackageError, '数据已变化'):
                        operation(checked)
        self.assertIsNone(self.client.active)

    def test_clear_during_download_or_verification_cannot_restore_provenance(self):
        original = self.client.transport
        def clearing_download(url, limit):
            result = original(url, limit)
            if '/packages/' in url: self.client.clear()
            return result
        self.client.transport = clearing_download
        with self.assertRaisesRegex(PackageError, '状态已变化'):
            self.client.download('test-v1')
        self.assertFalse(self.client._sources)
        self.client.transport = original
        downloaded = self.client.download('test-v1')
        from deskrawl_assistant.adaptation_compatibility import prepare_package
        def clearing_verify(package, root, hashes):
            result = prepare_package(package, root, hashes)
            self.client.clear()
            return result
        with patch('deskrawl_assistant.adaptation_compatibility.prepare_package', side_effect=clearing_verify):
            with self.assertRaisesRegex(PackageError, '状态已变化'):
                self.client.verify_game(downloaded)
        self.assertFalse(self.client._sources)
        self.assertFalse(self.client._receipts)
        self.assertIsNone(self.client.active)

    def test_prepared_commit_does_not_hash_inside_final_commit(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        token = self.client.prepare_commit(checked)
        self.assertIsNotNone(token)
        with patch('deskrawl_assistant.adaptation_client.game_fingerprint',
                   side_effect=AssertionError('Full hashing must stay outside the service lock')):
            self.client.commit(checked, prepared=token)
        self.assertIs(self.client.active, checked)
        with self.assertRaisesRegex(PackageError, '失效'):
            self.client.commit(checked, prepared=token)

    def test_prepared_commit_rejects_other_package_instance_or_file_change(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        token = self.client.prepare_commit(checked)
        with self.assertRaisesRegex(PackageError, '失效'):
            self.client.commit(replace(checked), prepared=token)
        self.assertIsNone(self.client.active)
        token = self.client.prepare_commit(checked)
        (self.game / 'UnityPlayer.dll').write_bytes(b'replaced before final commit')
        with self.assertRaisesRegex(PackageError, '游戏文件发生变化'):
            self.client.commit(checked, prepared=token)
        self.assertIsNone(self.client.active); self.assertFalse(self.client.preference.exists())

    def test_clear_invalidates_prepared_commit_and_does_not_resurrect_adapter(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        token = self.client.prepare_commit(checked)
        self.client.clear()
        with self.assertRaisesRegex(PackageError, '失效'):
            self.client.commit(checked, prepared=token)
        self.assertIsNone(self.client.active); self.assertFalse(self.client.preference.exists())

    def test_preflight_hash_does_not_hold_client_state_lock_and_close_wins(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        entered, release = threading.Event(), threading.Event()
        failures = []
        def blocking_hash(root):
            entered.set()
            if not release.wait(5): raise AssertionError('Test did not release hash')
            return game_fingerprint(root)
        def prepare():
            try: self.client.prepare_commit(checked)
            except Exception as exc: failures.append(exc)
        with patch('deskrawl_assistant.adaptation_client.game_fingerprint', side_effect=blocking_hash):
            worker = threading.Thread(target=prepare)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.client.guard.acquire(timeout=1))
                self.client.guard.release()
                self.client.clear()
            finally:
                release.set(); worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failures), 1); self.assertIsInstance(failures[0], PackageError)
        self.assertIsNone(self.client._prepared_commit)
        self.assertIsNone(self.client.active)

    def test_new_preflight_replaces_old_ticket_without_retaining_multiple_packages(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        first = self.client.prepare_commit(checked)
        second = self.client.prepare_commit(checked)
        self.assertIsNot(first, second)
        with self.assertRaisesRegex(PackageError, '失效'):
            self.client.commit(checked, prepared=first)
        # Invalid attempts consume the pending ticket as well: a new check is required.
        with self.assertRaisesRegex(PackageError, '失效'):
            self.client.commit(checked, prepared=second)
        self.assertIsNone(self.client.active)

    def test_close_drops_verification_and_policy_data_without_local_cache(self):
        checked = self.client.verify_game(self.client.download('test-v1'))
        self.client.commit(checked)
        self.client.clear()
        self.assertFalse(self.client.verifications); self.assertFalse(self.client._sources)
        self.assertFalse(self.client._receipts)
        self.assertEqual([p.name for p in self.client.preference.parent.iterdir()], ['selection.json'])


if __name__ == '__main__': unittest.main()
