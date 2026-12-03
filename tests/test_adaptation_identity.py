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

if __name__ == '__main__': unittest.main()
