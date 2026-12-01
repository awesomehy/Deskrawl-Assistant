"""The adaptation reader never imports local JSON, including custom paths."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from deskrawl_assistant.adaptation_format import DATA_FILES, PackageError
from deskrawl_assistant.game_data import active_package, read_game_json, select_package
from deskrawl_assistant.paths import RESOURCE_ROOT
from tests.test_adaptations import fixture


class GameDataSourcesTests(unittest.TestCase):
    def setUp(self):
        select_package(None)
        self.addCleanup(select_package, None)
        self.raw, self.package, self.keys, _ = fixture()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local = Path(self.tmp.name)

    @staticmethod
    def forbid_file_reads():
        stack = ExitStack()
        for method in ('open', 'read_text', 'read_bytes'):
            stack.enter_context(patch.object(Path, method, side_effect=AssertionError('No local adaptation file reads')))
        return stack

    def test_source_and_packaged_clients_require_memory_package_for_every_interface(self):
        with self.forbid_file_reads():
            for frozen in (False, True):
                with patch.object(sys, 'frozen', frozen, create=True):
                    for name in DATA_FILES:
                        with self.subTest(frozen=frozen, name=name):
                            with self.assertRaisesRegex(PackageError, '尚未获取'):
                                read_game_json(RESOURCE_ROOT / 'data' / name)

    def test_selected_package_supplies_all_interface_data_without_filesystem_access(self):
        select_package(self.package)
        with self.forbid_file_reads():
            for name in DATA_FILES:
                with self.subTest(name=name):
                    self.assertEqual(read_game_json(RESOURCE_ROOT / 'data' / name),
                                     json.loads(self.package.files[name]))

    def test_existing_custom_files_are_rejected_with_and_without_selected_package(self):
        paths = [self.local / name for name in DATA_FILES]
        paths.append(self.local / 'custom.json')
        for path in paths:
            path.write_text('{"local":"must not be imported"}', encoding='utf-8')
        for package in (None, self.package):
            select_package(package)
            with self.forbid_file_reads():
                for path in paths:
                    with self.subTest(selected=package is not None, name=path.name):
                        with self.assertRaisesRegex(PackageError, '不支持从本地文件'):
                            read_game_json(path)
            self.assertIs(active_package(), package)

    def test_other_names_relative_traversal_and_url_inputs_are_not_import_sources(self):
        select_package(self.package)
        paths = [RESOURCE_ROOT / 'data/custom-adaptation.json',
                 RESOURCE_ROOT / 'data/runtime-type-hints.json.backup',
                 RESOURCE_ROOT / 'data/../data/runtime-type-hints.json',
                 Path('data/runtime-type-hints.json'),
                 Path('https://untrusted.invalid/runtime-type-hints.json')]
        with self.forbid_file_reads():
            for path in paths:
                with self.subTest(path=str(path)):
                    with self.assertRaisesRegex(PackageError, '不支持从本地文件'):
                        read_game_json(path)

    def test_bundled_business_resources_are_not_accepted_as_adaptation_files(self):
        # Business tables remain on disk, but use their existing explicit
        # loaders instead of treating arbitrary JSON as an interface profile.
        for package in (None, self.package):
            select_package(package)
            with self.forbid_file_reads():
                for name in ('game-catalog.json', 'item-ui.json', 'adaptation-trust.json'):
                    with self.subTest(selected=package is not None, name=name):
                        with self.assertRaisesRegex(PackageError, '不支持从本地文件'):
                            read_game_json(RESOURCE_ROOT / 'data' / name)

    def test_clearing_package_never_restores_a_filesystem_fallback(self):
        path = RESOURCE_ROOT / 'data/carriage-types.json'
        select_package(self.package)
        with self.forbid_file_reads():
            self.assertEqual(read_game_json(path), {})
            select_package(None)
            with self.assertRaisesRegex(PackageError, '尚未获取'):
                read_game_json(path)
        self.assertIsNone(active_package())


if __name__ == '__main__':
    unittest.main()
