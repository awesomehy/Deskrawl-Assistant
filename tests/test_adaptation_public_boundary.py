"""Public source must contain consumers, never adaptation authoring material."""
from pathlib import Path
import unittest

from deskrawl_assistant import adaptation_codec, adaptation_compatibility, adaptation_format
from deskrawl_assistant.game_data import read_game_json, select_package
from deskrawl_assistant.paths import RESOURCE_ROOT


class PublicAdaptationBoundaryTests(unittest.TestCase):
    def test_client_has_no_archive_signer_or_encoder(self):
        for module, name in ((adaptation_format, 'create_archive'),
                             (adaptation_codec, 'encode_files'),
                             (adaptation_compatibility, 'compact_data')):
            self.assertFalse(hasattr(module, name), name)

    def test_interface_data_is_absent_from_source_resources(self):
        root = Path(__file__).resolve().parents[1]
        for name in adaptation_format.DATA_FILES | {'transfer-extra-types.json'}:
            self.assertFalse((root / 'data' / name).exists(), name)

    def test_authoring_tools_are_absent(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('build_adaptation_package.py', 'build_compatibility_baseline.py',
                     'inspect_runtime_types.py', 'verify_auto_compatibility.py',
                     'verify_progression_profile.py'):
            self.assertFalse((root / 'tools' / name).exists(), name)

    def test_unsigned_or_invalid_downloads_still_fail_closed(self):
        for raw in (b'', b'not an archive', b'{}'):
            with self.assertRaises(adaptation_format.PackageError):
                adaptation_format.verify_archive(raw, {})

    def test_missing_server_package_never_falls_back_to_local_data(self):
        select_package(None)
        self.addCleanup(select_package, None)
        with self.assertRaisesRegex(adaptation_format.PackageError, '服务器'):
            read_game_json(RESOURCE_ROOT / 'data' / next(iter(adaptation_format.DATA_FILES)))


if __name__ == '__main__':
    unittest.main()
