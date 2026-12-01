"""Official executable identity uses synthetic files and fake HTTPS responses."""
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from deskrawl_assistant import adaptation_identity as identity
from deskrawl_assistant.adaptation_client import (AdaptationClient, OfficialClientRequired,
                                                SERVICE_URL, fetch)
from deskrawl_assistant.adaptation_format import PackageError, canonical
from tests.test_adaptations import fixture


class ExecutableIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.exe = self.root / 'renamed-assistant.exe'
        self.payload = b'MZ synthetic distributed onefile' * 100
        self.exe.write_bytes(self.payload)
        self.extracted = self.root / '_MEI12345'; self.extracted.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(identity, '_cached_key', None).start()
        patch.object(identity, '_cached_sha', None).start()

    def frozen(self, executable=None):
        patch.object(sys, 'frozen', True, create=True).start()
        patch.object(sys, '_MEIPASS', str(self.extracted), create=True).start()
        patch.object(sys, 'executable', str(executable or self.exe)).start()

    def test_source_execution_does_not_hash_python_or_trust_environment(self):
        with patch.object(sys, 'frozen', False, create=True), \
             patch.dict(os.environ, {'DESKRAWL_EXECUTABLE_SHA256': 'a' * 64,
                                     'NUITKA_ONEFILE_PARENT': str(self.exe)}), \
             patch.object(Path, 'open', side_effect=AssertionError('Source must not hash a file')):
            self.assertIsNone(identity.executable_sha256())

    def test_pyinstaller_uses_outer_executable_not_argv_or_extraction(self):
        self.frozen()
        python = self.extracted / 'python.exe'; python.write_bytes(b'wrong extracted runtime')
        with patch.object(sys, 'argv', [str(python)]), \
             patch.dict(os.environ, {'DESKRAWL_EXECUTABLE_SHA256': 'a' * 64}), \
             patch.object(Path, 'read_bytes', side_effect=AssertionError('Must stream')):
            self.assertEqual(identity.executable_sha256(), hashlib.sha256(self.payload).hexdigest())

    def test_extracted_executable_is_never_claimed_as_official_outer_file(self):
        python = self.extracted / 'python.exe'; python.write_bytes(b'wrong')
        self.frozen(python)
        with self.assertRaisesRegex(PackageError, '外层分发文件'):
            identity.executable_sha256()

    def test_unknown_frozen_runtime_does_not_guess_from_arguments(self):
        self.frozen()
        with patch.object(sys, '_MEIPASS', None):
            with self.assertRaisesRegex(PackageError, '分发文件'):
                identity.executable_sha256()

    def test_hash_cache_reused_and_invalidated_when_file_changes(self):
        self.frozen()
        original = Path.open
        with patch.object(Path, 'open', autospec=True, side_effect=original) as opened:
            first = identity.executable_sha256(); second = identity.executable_sha256()
            self.assertEqual(first, second); self.assertEqual(opened.call_count, 1)
            self.exe.write_bytes(self.payload + b'updated')
            # write_bytes itself uses Path.open; compare only the next hashing call.
            before = opened.call_count
            third = identity.executable_sha256()
            self.assertNotEqual(first, third); self.assertEqual(opened.call_count, before + 1)

    def test_executable_path_change_does_not_reuse_old_digest(self):
        self.frozen(); first = identity.executable_sha256()
        alternate = self.root / 'another.exe'; alternate.write_bytes(b'different distribution')
        with patch.object(sys, 'executable', str(alternate)):
            self.assertNotEqual(identity.executable_sha256(), first)

    def test_oversized_executable_rejected_before_open(self):
        self.frozen()
        with patch.object(identity, 'MAX_EXECUTABLE', 10), patch.object(Path, 'open') as opened:
            with self.assertRaisesRegex(PackageError, '大小异常'):
                identity.executable_sha256()
            opened.assert_not_called()

    def test_change_during_read_does_not_cache_a_digest(self):
        self.frozen()
        actual_fstat = os.fstat
        calls = []
        def mutate(fd):
            calls.append(fd)
            if len(calls) == 2:
                self.exe.write_bytes(self.payload + b'changed during hash')
            return actual_fstat(fd)
        with patch.object(identity.os, 'fstat', side_effect=mutate):
            with self.assertRaisesRegex(PackageError, '发生变化'):
                identity.executable_sha256()
        self.assertIsNone(identity._cached_sha)


class IdentityFetchTests(unittest.TestCase):
    @staticmethod
    def response(raw=b'{}'):
        response = io.BytesIO(raw); response.status = 200; response.headers = {}
        return response

    def test_identity_header_sent_without_path_or_secret(self):
        opener = Mock(); opener.open.return_value = self.response()
        with patch('deskrawl_assistant.adaptation_client.build_opener', return_value=opener), \
             patch.object(identity, 'executable_sha256', return_value='1' * 64):
            self.assertEqual(fetch(SERVICE_URL + '/catalogue-v2', 100), b'{}')
        request = opener.open.call_args.args[0]
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(headers['x-deskrawl-executable-sha256'], '1' * 64)
        self.assertEqual(set(headers), {'user-agent', 'accept', 'x-deskrawl-executable-sha256'})

    def test_source_and_invalid_identity_never_make_anonymous_requests(self):
        for digest in (None, '', 'invalid', 'A' * 64, 'a' * 63):
            for route in ('/catalogue', '/catalogue-v2', '/packages/test-v1'):
                with self.subTest(digest=digest, route=route), \
                     patch('deskrawl_assistant.adaptation_client.build_opener') as opener, \
                     patch.object(identity, 'executable_sha256', return_value=digest):
                    with self.assertRaises(OfficialClientRequired) as rejected:
                        fetch(SERVICE_URL + route, 100)
                    self.assertIn('客户端资源不匹配', str(rejected.exception))
                    self.assertNotRegex(str(rejected.exception), r'(?i)sha256|digest|摘要')
                    opener.assert_not_called()

    def test_unidentifiable_executable_shows_official_download_guidance(self):
        with patch('deskrawl_assistant.adaptation_client.build_opener') as opener, \
             patch.object(identity, 'executable_sha256', side_effect=PackageError('无法确认客户端分发文件')):
            with self.assertRaisesRegex(OfficialClientRequired, '客户端资源不匹配.*官方仓库'):
                fetch(SERVICE_URL + '/catalogue-v2', 100)
            opener.assert_not_called()

    def test_official_rejection_is_clear_and_does_not_downgrade_or_clear_package(self):
        error = HTTPError(SERVICE_URL + '/catalogue-v2', 403, 'Forbidden', {},
                          io.BytesIO(canonical({'code': 'official_client_required'})))
        opener = Mock(); opener.open.side_effect = error
        with tempfile.TemporaryDirectory() as temporary:
            _, package, keys, _ = fixture()
            client = AdaptationClient(Path(temporary) / 'selection.json', trusted_keys=keys)
            client.active = package
            with patch('deskrawl_assistant.adaptation_client.build_opener', return_value=opener), \
                 patch.object(identity, 'executable_sha256', return_value='a' * 64):
                with self.assertRaises(OfficialClientRequired) as rejected:
                    client.check()
                self.assertEqual(str(rejected.exception), '客户端资源不匹配，请前往 GitHub 官方仓库下载原版助手。')
                self.assertNotRegex(str(rejected.exception), r'(?i)sha256|digest|403|摘要')
            self.assertEqual(opener.open.call_count, 1)
            self.assertIs(client.active, package)
            self.assertFalse(client.verifications)

    def test_other_403_is_not_misreported_as_official_rejection(self):
        error = HTTPError(SERVICE_URL + '/catalogue-v2', 403, 'Forbidden', {},
                          io.BytesIO(canonical({'code': 'different_reason'})))
        opener = Mock(); opener.open.side_effect = error
        with patch('deskrawl_assistant.adaptation_client.build_opener', return_value=opener), \
             patch.object(identity, 'executable_sha256', return_value='a' * 64):
            with self.assertRaises(HTTPError): fetch(SERVICE_URL + '/catalogue-v2', 100)

    def test_startup_identity_rejection_does_not_cycle_through_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            client = AdaptationClient(Path(temporary) / 'selection.json', trusted_keys={})
            rows = [dict(id=name, eligible=True, verification_status='pending', exact_match=True,
                         recommended=True, revision=revision, game_build='1')
                    for name, revision in [('first', 1), ('second', 2)]]
            with patch.object(client, 'check', return_value={'items': rows}), \
                 patch.object(client, 'download', side_effect=OfficialClientRequired('请使用 GitHub 官方版本')) as download:
                with self.assertRaises(OfficialClientRequired): client.startup_package()
            self.assertEqual(download.call_count, 1)
            self.assertFalse(client.verifications)


if __name__ == '__main__': unittest.main()
