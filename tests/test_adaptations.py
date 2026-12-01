"""Offline archives, volatile downloads, rollback and integration; no live game."""
import base64
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from deskrawl_assistant.adaptation_format import (DATA_FILES, GAME_FILES, PackageError,
    canonical, create_archive, verify_archive)
from deskrawl_assistant.adaptation_client import AdaptationClient, game_fingerprint
from deskrawl_assistant.game_data import active_package, read_game_json, select_package
from deskrawl_assistant.paths import RESOURCE_ROOT


def fixture(*, identity='test-v1', root=None, **changes):
    key = Ed25519PrivateKey.generate()
    keys = {'test': base64.b64encode(key.public_key().public_bytes_raw()).decode()}
    files = {name: b'{}' for name in DATA_FILES}
    hashes = {name: hashlib.sha256(name.encode()).hexdigest() for name in GAME_FILES}
    if root:
        for name in GAME_FILES:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
    game_version, build = '1.2.3', '1234'
    files.update({
        'compatibility-baseline.json': canonical(dict(game_version=game_version, game_build=build,
            assembly_sha256=hashes['GameAssembly.dll'], metadata_sha256=hashes['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat'],
            assets={n.rsplit('/', 1)[1]: h for n, h in hashes.items() if n.endswith('.assets')})),
        'game-actions-profile.json': canonical({'sha256': {n: h for n, h in hashes.items() if not n.endswith('.assets')}}),
        'runtime-type-hints.json': canonical({'gameAssemblySha256': hashes['GameAssembly.dll'],
            'metadataSha256': hashes['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']})})
    for name in ('experience-types.json', 'recommendation-types.json', 'loot-plan-types.json'):
        files[name] = canonical({'gameAssemblySha256': hashes['GameAssembly.dll'],
            'metadataSha256': hashes['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']})
    m = dict(schema=1, engine_abi=1, id=identity, revision=1, game_version=game_version,
        game_build=build, helper_min='1.6.11', helper_max=None, notes='测试', game_files=hashes, **changes)
    raw = create_archive(m, files, key, 'test')
    return raw, verify_archive(raw, keys), keys, key


def rewrite(raw, name, value, *, extra=None):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(output, 'w') as target:
        for entry in source.infolist():
            target.writestr(entry, value if entry.filename == name else source.read(entry))
        if extra:
            target.writestr(*extra)
    return output.getvalue()


def downloaded_fixture(client, root, *, identity='test-v1', **changes):
    """A synthetic server using the production download and verification path."""
    root = Path(root)
    for name in GAME_FILES:
        path = root / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
    raw, package, keys, key = fixture(identity=identity, **changes)
    if not hasattr(client, '_fixture_archives'):
        client._fixture_archives, client._fixture_rows = {}, {}
        client._fixture_key = key
        client.keys = keys
    else:
        raw = create_archive(package.manifest, package.files, client._fixture_key, 'test')
        package = verify_archive(raw, client.keys)
    client._fixture_archives[identity] = raw
    client._fixture_rows[identity] = {'manifest': package.manifest, 'sha256': package.sha256,
        'size': len(raw), 'recommended': True}
    def transport(url, limit):
        if url.endswith(('/catalogue', '/catalogue-v2')):
            return canonical({'schema': 1, 'items': list(client._fixture_rows.values())})
        return client._fixture_archives[url.rsplit('/', 1)[-1]]
    client.transport = transport
    client.game_root = root
    return client.verify_game(client.download(identity))


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw, cls.package, cls.keys, cls.key = fixture()

    def test_full_bundled_resources_roundtrip(self):
        self.assertEqual(set(self.package.files), DATA_FILES)
        self.assertEqual(len(DATA_FILES), 9)
        self.assertNotIn('materials', json.loads(self.package.files['loot-plan-types.json']))
        self.assertTrue(self.package.compatible_helper('1.6.11'))
        self.assertFalse(self.package.compatible_helper('1.6.10'))

    def test_changed_payload_signature_and_untrusted_key_rejected(self):
        for raw, keys in ((rewrite(self.raw, 'data/carriage-types.json', b'{"tampered":true}'), self.keys),
                          (rewrite(self.raw, 'signature.json', b'{"key_id":"other","signature":""}'), self.keys),
                          (self.raw, {})):
            with self.assertRaises(PackageError): verify_archive(raw, keys)
        manifest = deepcopy(self.package.manifest)
        manifest['revision'] += 1
        with self.assertRaises(PackageError): verify_archive(rewrite(self.raw, 'manifest.json', canonical(manifest)), self.keys)

    def test_no_extra_members_or_duplicate_paths_or_symlinks(self):
        for extra in (('../pwn.py', b'pass'), ('data/carriage-types.json', b'{}'), ('data/game-catalog.json', b'{}'), ('execute.py', b'pass')):
            with self.assertRaises(PackageError): verify_archive(rewrite(self.raw, '', b'', extra=extra), self.keys)
        link = zipfile.ZipInfo('data/carriage-types.json')
        link.external_attr = 0o120777 << 16
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(self.raw)) as source, zipfile.ZipFile(output, 'w') as target:
            for entry in source.infolist():
                target.writestr(link if entry.filename == link.filename else entry, source.read(entry))
        with self.assertRaises(PackageError): verify_archive(output.getvalue(), self.keys)

    def test_mixed_game_binding_and_unsupported_engine_rejected(self):
        m = deepcopy(self.package.manifest)
        m['game_files']['UnityPlayer.dll'] = '0' * 64
        with self.assertRaises(PackageError): create_archive(m, self.package.files, self.key, 'test')
        for name, value in (('engine_abi', 2), ('schema', True), ('helper_max', '1.0.0')):
            m = deepcopy(self.package.manifest); m[name] = value
            with self.assertRaises(PackageError): create_archive(m, self.package.files, self.key, 'test')
        files = dict(self.package.files, **{'runtime-type-hints.json': b'[]'})
        with self.assertRaises(PackageError): create_archive(self.package.manifest, files, self.key, 'test')

    def test_strict_json_and_oversize_not_accepted(self):
        from deskrawl_assistant.adaptation_format import strict_json, MAX_ARCHIVE
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}'):
            with self.assertRaises(PackageError): strict_json(raw)
        with self.assertRaises(PackageError): verify_archive(b'0' * (MAX_ARCHIVE + 1), self.keys)

    def test_business_tables_and_material_classification_cannot_be_packaged(self):
        for name in ('game-catalog.json', 'affix-groups-static.json', 'synthesis-catalog.json',
                     'recommendation-catalog.json', 'steam-market-catalog.json'):
            with self.assertRaises(PackageError):
                create_archive(self.package.manifest, dict(self.package.files, **{name: b'{}'}), self.key, 'test')
        loot = json.loads(self.package.files['loot-plan-types.json'])
        loot['materials'] = {'unknown': {'kind': 'material'}}
        with self.assertRaises(PackageError):
            create_archive(self.package.manifest, dict(self.package.files, **{'loot-plan-types.json': canonical(loot)}), self.key, 'test')

    def test_reader_profiles_cannot_mix_game_fingerprints(self):
        for name in ('experience-types.json', 'recommendation-types.json', 'loot-plan-types.json'):
            profile = json.loads(self.package.files[name]); profile['gameAssemblySha256'] = '0' * 64
            with self.assertRaises(PackageError):
                create_archive(self.package.manifest, dict(self.package.files, **{name: canonical(profile)}), self.key, 'test')


class VolatileClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.raw, self.package, self.keys, _ = fixture(root=self.root / 'game')
        self.calls = []
        self.rows = [{'manifest': self.package.manifest, 'sha256': self.package.sha256, 'size': len(self.raw), 'recommended': True}]
        def transport(url, limit):
            self.calls.append(url)
            return canonical({'schema': 1, 'items': self.rows}) if url.endswith(('/catalogue', '/catalogue-v2')) else self.raw
        self.manager = AdaptationClient(self.root / 'user/selection.json', trusted_keys=self.keys, transport=transport)
        self.manager.game_root = self.root / 'game'
        self.addCleanup(select_package, None)

    def loaded(self):
        self.package = self.manager.verify_game(self.manager.download('test-v1'))
        return self.package

    def test_download_no_disk_cache_and_next_start_fetches_again(self):
        selected = self.manager.verify_game(self.manager.download('test-v1'))
        self.assertTrue(self.manager.state()['items'][0]['compatible'])
        self.manager.commit(selected)
        self.assertEqual(json.loads(self.manager.preference.read_text()), {'id': 'test-v1'})
        self.assertEqual([p.name for p in self.manager.preference.parent.iterdir()], ['selection.json'])
        self.manager.clear()
        self.assertIsNone(active_package())
        manager = AdaptationClient(self.manager.preference, trusted_keys=self.keys, transport=self.manager.transport)
        manager.game_root = self.root / 'game'
        self.assertIsNone(manager.active)
        manager.download(manager.preferred)
        self.assertEqual(len(self.calls), 4)

    def test_changed_game_and_disabled_or_tampered_download_keep_active(self):
        self.manager.commit(self.loaded())
        previous_pref = self.manager.preference.read_bytes()
        (self.root / 'game/GameAssembly.dll').write_bytes(b'updated')
        with self.assertRaises(PackageError): self.manager.verify_game(self.package)
        self.rows.clear()
        with self.assertRaises(PackageError): self.manager.download('test-v1')
        self.assertIs(self.manager.active, self.package)
        self.assertEqual(self.manager.preference.read_bytes(), previous_pref)

    def test_network_error_and_failed_preference_write_do_not_commit(self):
        self.loaded()
        self.manager.transport = Mock(side_effect=OSError('offline'))
        with self.assertRaises(OSError): self.manager.download('test-v1')
        with patch('deskrawl_assistant.adaptation_client.os.replace', side_effect=OSError('denied')):
            with self.assertRaises(OSError): self.manager.commit(self.package)
        self.assertIsNone(self.manager.active)
        self.assertIsNone(active_package())
        # Even the interrupted atomic preference file contains only the ID.
        self.assertEqual(json.loads(self.manager.preference.with_suffix('.tmp').read_text()), {'id': 'test-v1'})

    def test_read_uses_memory_and_rejects_custom_disk_sources(self):
        self.manager.commit(self.loaded(), remember=False)
        self.assertEqual(read_game_json(RESOURCE_ROOT / 'data/carriage-types.json'), {})
        path = self.root / 'custom.json'; path.write_text('{"custom":true}')
        with self.assertRaises(PackageError):
            read_game_json(path)
        self.manager.commit(None, remember=False)
        with self.assertRaisesRegex(PackageError, '尚未获取'):
            read_game_json(RESOURCE_ROOT / 'data/carriage-types.json')
        self.assertIs(self.manager.previous, self.package)
        state = self.manager.state()
        self.assertEqual(state['notice']['status'], 'unavailable')
        self.assertIsNone(state['active']['game_version'])
        self.assertFalse(state['builtin_available'])
        self.assertIn('已停用', state['message'])

    def test_business_data_and_material_labels_stay_bundled(self):
        from deskrawl_assistant.loot_plan_reader import _labels
        before = _labels()['collectibles']
        self.manager.commit(self.loaded(), remember=False)
        self.assertEqual(_labels()['collectibles'], before)
        for name in ('game-catalog.json', 'item-ui.json', 'equipment-ui.json', 'affix-groups-static.json',
                     'synthesis-catalog.json', 'steam-market-catalog.json', 'recommendation-catalog.json'):
            with self.assertRaises(PackageError):
                read_game_json(RESOURCE_ROOT / 'data' / name)

    def test_loot_business_labels_do_not_require_a_local_interface_file(self):
        from deskrawl_assistant.loot_plan_reader import _labels
        original = Path.read_text
        def without_local_interface(path, *args, **kwargs):
            if path.name in DATA_FILES:
                raise AssertionError('Real interface data must not be read from disk')
            return original(path, *args, **kwargs)
        _labels.cache_clear()
        self.addCleanup(_labels.cache_clear)
        with patch.object(Path, 'read_text', without_local_interface):
            self.assertTrue(_labels()['collectibles'])

    def test_game_fingerprint_does_not_use_display_version(self):
        self.assertEqual(game_fingerprint(self.root / 'game'), self.package.manifest['game_files'])

    def test_changed_files_can_be_selected_but_must_pass_interface_verification(self):
        (self.root / 'game/GameAssembly.dll').write_bytes(b'updated')
        state = self.manager.check()
        self.assertTrue(state['items'][0]['compatible'])
        self.assertFalse(state['items'][0]['exact_match'])
        self.assertTrue(state['items'][0]['requires_verification'])
        with self.assertRaises(PackageError):
            self.manager.startup_package()  # Legacy package has no verified interface contract.
        self.assertIsNone(self.manager.active)
        self.assertFalse(self.manager.preference.parent.exists())

    def test_exact_match_precedes_a_preferred_or_recommended_mismatch(self):
        row = deepcopy(self.rows[0]); row['manifest']['id'] = 'other'
        row['manifest']['revision'] += 1
        row['manifest']['game_files']['GameAssembly.dll'] = '0'*64
        self.rows.insert(0, row)
        self.manager.preferred = 'other'
        self.assertEqual(self.manager.startup_package().manifest['id'], 'test-v1')

    def test_first_start_selects_matching_server_package_without_writing_content(self):
        package = self.manager.startup_package()
        self.manager.commit(package, remember=False)
        self.assertIs(active_package(), package)
        self.assertFalse(self.manager.preference.parent.exists())
        self.manager.clear()
        self.assertIsNone(active_package())
        calls = len(self.calls)
        self.manager.startup_package()
        self.assertGreater(len(self.calls), calls)

    def test_changed_preference_selects_current_matching_recommendation(self):
        self.manager.preferred = 'obsolete-game'
        self.assertEqual(self.manager.startup_package().manifest['id'], 'test-v1')

    def test_no_match_or_unsupported_client_never_uses_unsigned_fallback(self):
        for rows in ([], [dict(self.rows[0], manifest=dict(self.package.manifest, helper_min='9.0.0'))]):
            self.rows[:] = rows
            with self.assertRaises(PackageError): self.manager.startup_package()
            self.assertIsNone(active_package())
        self.assertFalse(self.manager.preference.parent.exists())

    def test_source_and_frozen_clients_block_process_open_without_server_package(self):
        import sys
        from deskrawl_assistant.runtime_client import RuntimeClient
        resources = self.root / 'resources'
        (resources / 'data').mkdir(parents=True)
        (resources / 'data/runtime-type-hints.json').write_text('{"local":"not allowed"}')
        for frozen in (False, True):
            with self.subTest(frozen=frozen), patch.object(sys, 'frozen', frozen, create=True), \
                 patch('deskrawl_assistant.game_data.RESOURCE_ROOT', resources), \
                 patch('deskrawl_assistant.paths.RESOURCE_ROOT', resources), \
                 patch('deskrawl_assistant.native_memory.game_pids') as processes, \
                 patch('deskrawl_assistant.native_memory.ProcessMemory') as memory:
                with self.assertRaisesRegex(PackageError, '尚未获取'):
                    RuntimeClient().connect()
                processes.assert_not_called()
                memory.assert_not_called()

    def test_initial_state_never_reads_local_interface_data_or_claims_available(self):
        original = Path.read_text
        def without_local_interface(path, *args, **kwargs):
            if path.name in DATA_FILES:
                raise AssertionError('Local maintenance interfaces must not be loaded')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', without_local_interface):
            client = AdaptationClient(self.root / 'fresh/selection.json', trusted_keys=self.keys,
                                      transport=self.manager.transport)
        state = client.state()
        self.assertFalse(state['builtin_available'])
        self.assertEqual(state['active'], {'id': None, 'game_version': None})
        self.assertEqual(state['notice']['status'], 'unavailable')
        self.assertNotIn('内置', state['message'])

    def test_packaging_excludes_all_real_interface_resources(self):
        import ast
        tree = ast.parse((RESOURCE_ROOT / 'packaging/deskrawl.spec').read_text(encoding='utf-8'))
        assets = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == 'assets' for target in node.targets))
        self.assertFalse(DATA_FILES.intersection(ast.literal_eval(assets)))
        self.assertIn('adaptation-trust.json', ast.literal_eval(assets))

    def test_source_and_frozen_clients_reject_planted_local_interface_files(self):
        import sys
        resources = self.root / 'planted-resources'
        (resources / 'data').mkdir(parents=True)
        for name in DATA_FILES:
            (resources / 'data' / name).write_text('{"local":"not allowed"}')
        for frozen in (False, True):
            with self.subTest(frozen=frozen), patch.object(sys, 'frozen', frozen, create=True), \
                 patch('deskrawl_assistant.game_data.RESOURCE_ROOT', resources):
                self.manager.clear()
                for name in DATA_FILES:
                    with self.assertRaisesRegex(PackageError, '尚未获取'):
                        read_game_json(resources / 'data' / name)
                self.manager.commit(self.loaded(), remember=False)
                for name in DATA_FILES:
                    self.assertEqual(read_game_json(resources / 'data' / name), json.loads(self.package.files[name]))

    def test_new_revision_notifies_without_switching_or_downloading(self):
        self.manager.check()
        self.manager.commit(self.loaded(), remember=False)
        self.calls.clear()
        self.assertEqual(self.manager.state()['notice']['status'], 'ready')
        row = deepcopy(self.rows[0])
        row['manifest'].update(id='test-v2', revision=2)
        self.rows.append(row)
        self.manager.check()
        state = self.manager.state()
        self.assertEqual(state['notice']['status'], 'update')
        self.assertEqual(state['update']['id'], 'test-v2')
        self.assertIs(self.manager.active, self.package)
        self.assertTrue(all(url.endswith(('/catalogue', '/catalogue-v2')) for url in self.calls))

    def test_old_or_unsupported_packages_do_not_prompt_as_new(self):
        self.manager.check()
        self.manager.commit(self.loaded(), remember=False)
        old = deepcopy(self.rows[0])
        old['manifest'].update(id='test-old', game_build='0')
        unsupported = deepcopy(self.rows[0])
        unsupported['manifest'].update(id='test-new-engine', revision=3, helper_min='9.0.0')
        self.rows.extend([old, unsupported])
        self.manager.check()
        self.assertIsNone(self.manager.state()['update'])
        self.assertEqual(self.manager.state()['notice']['status'], 'ready')

    def test_unlisted_active_package_remains_usable_with_warning(self):
        self.manager.commit(self.loaded(), remember=False)
        self.rows.clear()
        self.manager.check()
        self.assertEqual(self.manager.state()['notice']['status'], 'warning')
        self.assertIs(active_package(), self.package)

    def test_changed_game_files_warn_before_next_connection(self):
        self.manager.commit(self.loaded(), remember=False)
        (self.root / 'game/GameAssembly.dll').write_bytes(b'new game')
        self.manager.check()
        self.assertEqual(self.manager.state()['notice']['status'], 'unavailable')
        self.assertIs(self.manager.active, self.package)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        from tests.test_web_service import FakeClient
        from deskrawl_assistant.web_service import AssistantService
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.client = FakeClient([])
        self.service = AssistantService(self.client, Path(self.tmp.name) / 'rules.json', steam_client_profile=Mock())
        self.addCleanup(self.service.close)
        self.game_root = Path(self.tmp.name) / 'game'
        self.package = downloaded_fixture(self.service.adaptations, self.game_root)

    def test_untrusted_or_unverified_selection_does_not_close_or_publish_data(self):
        self.service.adaptations.commit(self.package, remember=False)
        _, external, _, _ = fixture(identity='not-downloaded')
        unverified = self.service.adaptations.download(self.package.manifest['id'])
        for package in (external, unverified):
            with self.subTest(identity=package.manifest['id']), \
                 patch.object(self.client, 'close') as close, \
                 patch('deskrawl_assistant.adaptation_service.select_package') as select:
                with self.service.guard, self.assertRaises(PackageError):
                    self.service._apply_adaptation(package)
                close.assert_not_called()
                select.assert_not_called()
                self.assertIs(active_package(), self.package)
                self.assertIs(self.service.adaptations.active, self.package)

    def test_running_and_pending_operations_block_switch(self):
        for field, value in (('busy', True), ('monitoring', True), ('managed_synthesis_wait', {}), ('managed_auction_wait', {})):
            old = getattr(self.service, field); setattr(self.service, field, value)
            try:
                with self.assertRaises(ValueError): self.service.adaptation_start('switch', self.package.manifest['id'])
            finally: setattr(self.service, field, old)
        self.assertTrue(self.client.connected)

    def test_apply_switches_whole_resources_and_rollback_restores_memory(self):
        original = {name: getattr(self.service, name) for name in
                    ('catalog', 'adapter', 'ui', 'item_ui', 'pools', 'managed_catalog', 'market_catalog', 'rules')}
        with self.service.guard:
            self.service._apply_adaptation(self.package)
        self.assertFalse(self.client.connected)
        self.assertIs(active_package(), self.package)
        for name, value in original.items():
            self.assertIs(getattr(self.service, name), value)
        old_catalog = self.service.catalog
        with patch.object(self.service, '_load_adaptation_resources', side_effect=ValueError('bad resources')):
            with self.service.guard, self.assertRaises(ValueError): self.service._apply_adaptation(None)
        self.assertIs(self.service.catalog, old_catalog)
        self.assertIs(self.service.adaptations.active, self.package)
        self.assertIs(active_package(), self.package)
        self.service._adaptation_connect_failed()
        self.assertIsNone(self.service.adaptations.active)
        self.assertIn('已停用', self.service.adaptation_error)

    def test_external_pack_mismatch_stops_before_metadata_or_native_reads(self):
        from deskrawl_assistant.game_compatibility import resolve, CompatibilityError
        select_package(self.package)
        with patch('deskrawl_assistant.adaptation_client.game_fingerprint', return_value={}), patch('deskrawl_assistant.game_compatibility.MetadataInspector') as inspector:
            with self.assertRaises(CompatibilityError): resolve(Path('fake'), Path('fake/GameAssembly.dll'))
            inspector.assert_not_called()

    def test_server_only_failure_unloads_invalid_package_without_game_writes(self):
        self.service.adaptations.commit(self.package, remember=False)
        self.service._adaptation_connect_failed()
        self.assertIsNone(active_package())
        self.assertIsNone(self.service.adaptations.active)
        self.assertFalse(self.client.connected)
        self.assertIn('已停用', self.service.adaptation_error)

    def test_removed_builtin_action_cannot_select_local_data(self):
        with self.assertRaisesRegex(ValueError, '无效'):
            self.service.adaptation_start('builtin')
        with self.service.guard, self.assertRaisesRegex(ValueError, '从服务器获取'):
            self.service._apply_adaptation(None)

    def test_internal_startup_cannot_be_requested_as_public_action(self):
        with self.assertRaisesRegex(ValueError, '无效'):
            self.service.adaptation_start('startup')

    def test_startup_fetches_verified_package_without_remembering_payload(self):
        with patch.object(self.service.adaptations, 'startup_package', return_value=self.package), \
             patch.object(self.service.adaptations, 'verify_game'), \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service.adaptation_start('startup', startup=True)
            self.service.adaptation_task.join(5)
            self.assertFalse(self.service.adaptation_task.is_alive())
            apply.assert_called_once_with(self.package, remember=False, prepared=ANY)
            self.assertIsNotNone(apply.call_args.kwargs['prepared'])
            self.assertFalse(self.service.busy)

    def test_manual_switch_commits_the_verified_runtime_view(self):
        view = self.service.adaptations.verify_game(self.package)
        with patch.object(self.service.adaptations, 'download', return_value=self.package), \
             patch.object(self.service.adaptations, 'verify_game', return_value=view), \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service.adaptation_start('switch', self.package.manifest['id'])
            self.service.adaptation_task.join(5)
            apply.assert_called_once_with(view, remember=True, prepared=ANY)
            self.assertIsNotNone(apply.call_args.kwargs['prepared'])

    def test_close_releases_current_previous_and_derived_package_references(self):
        self.service.adaptations.commit(self.package, remember=False)
        self.service.close()
        self.assertIsNone(active_package())
        self.assertIsNone(self.service.adaptations.active)
        self.assertIsNone(self.service.adaptations.previous)

    def test_header_notice_distinguishes_missing_loading_and_failed_checks(self):
        self.assertEqual(self.service.adaptation_notice()['status'], 'unavailable')
        self.service.adaptation_phase = 'switching'
        self.assertEqual(self.service.adaptation_notice()['status'], 'loading')
        self.service.adaptation_phase = 'idle'
        self.service.adaptations.commit(self.package, remember=False)
        self.service.adaptation_error = '检查失败，当前适配保持可用。'
        self.assertEqual(self.service.adaptation_notice()['status'], 'warning')
        self.assertIs(self.service.adaptations.active, self.package)
        self.client.compatibility = {'phase': 'blocked', 'message': '字段布局不兼容'}
        self.assertEqual(self.service.adaptation_notice(),
                         {'status': 'unavailable', 'label': '适配不可用', 'message': '字段布局不兼容'})
        self.service.adaptation_phase = 'switching'
        self.assertEqual(self.service.adaptation_notice()['status'], 'loading')

    def test_successful_switch_clears_old_connection_failure_but_failed_switch_preserves_it(self):
        blocked = {'phase': 'blocked', 'message': '旧适配不兼容'}
        self.client.compatibility = blocked
        with patch.object(self.service, '_load_adaptation_resources', side_effect=ValueError('bad resources')):
            with self.service.guard, self.assertRaises(ValueError):
                self.service._apply_adaptation(self.package)
        self.assertEqual(self.client.compatibility, blocked)
        with self.service.guard:
            self.service._apply_adaptation(self.package)
        self.assertEqual(self.client.compatibility['phase'], 'idle')
        self.assertEqual(self.service.adaptation_notice()['status'], 'ready')
        self.assertFalse(self.client.connected)

    def test_background_check_never_switches_or_interrupts_automation(self):
        self.service.managed.running = True
        self.service.monitoring = True
        with patch.object(self.service.closed, 'wait', side_effect=[False, True]) as wait, \
             patch.object(self.service, 'adaptation_start') as start:
            self.service._adaptation_watch()
        start.assert_called_once_with('check')
        self.assertEqual(wait.call_args_list[0].args, (300,))
        self.assertTrue(self.service.managed.running)
        self.assertTrue(self.client.connected)
        self.service.managed.running = False
        self.service.monitoring = False

    def test_background_check_does_not_overlap_inflight_package_task(self):
        self.service.adaptation_phase = 'switching'
        with patch.object(self.service.closed, 'wait', side_effect=[False, True]), \
             patch.object(self.service, 'adaptation_start') as start:
            self.service._adaptation_watch()
        start.assert_not_called()

    def test_shutdown_wakes_background_checker_without_waiting_five_minutes(self):
        self.service._start_adaptation_watch()
        self.service.close()
        self.assertFalse(self.service.adaptation_watch_thread.is_alive())


if __name__ == '__main__': unittest.main()
