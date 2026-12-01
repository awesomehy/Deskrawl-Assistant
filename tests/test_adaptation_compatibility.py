"""Synthetic contracts only: compact data and safe minor-update compatibility."""
from copy import deepcopy
from dataclasses import replace
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deskrawl_assistant.adaptation_codec import decode_files, encode_files
from deskrawl_assistant.adaptation_compatibility import (CONTRACT, POLICY, prepare_package,
                                                       scoped_contract, relocate_actions)
from deskrawl_assistant.adaptation_format import DATA_FILES, DataPackage, PackageError, canonical
from deskrawl_assistant.adaptation_client import AdaptationClient, game_fingerprint
from deskrawl_assistant.game_compatibility import EXPORTS, CompatibilityError, match_profiles


def field(offset=20):
    return dict(name='flag', rawRegistrationOffset=offset, legacyOffset=offset-4,
                resolvedType='System.Boolean', typeKind=2, isStatic=False,
                isLiteral=False, isInitOnly=False, token='0x4000001')


def synthetic_data():
    t = dict(name='Example', namespace='', fields=[field()], methods=[{'name': 'unused'}])
    data = {name: [deepcopy(t)] for name in DATA_FILES}
    for name in ('runtime-type-hints.json', 'experience-types.json', 'recommendation-types.json', 'loot-plan-types.json'):
        data[name] = dict(types=[deepcopy(t)], gameAssemblySha256='a'*64, metadataSha256='b'*64)
    data['game-actions-profile.json'] = dict(types={'Example': deepcopy(t)}, methods={}, exports={})
    data['compatibility-baseline.json'] = dict(compatibility_policy=POLICY,
        native_contract=dict(algorithm=CONTRACT, sha256='c'*64), enums={})
    return data


class CodecTests(unittest.TestCase):
    def test_deduplication_preserves_fields_and_separates_mutable_instances(self):
        original = synthetic_data()
        encoded = encode_files(original)
        import json
        self.assertEqual(len(json.loads(encoded['compatibility-baseline.json'])['shared_types']), 1)
        decoded = decode_files(encoded)
        self.assertEqual(decoded['runtime-type-hints.json']['types'][0]['fields'], [field()])
        self.assertNotIn('methods', decoded['runtime-type-hints.json']['types'][0])
        decoded['runtime-type-hints.json']['types'][0]['fields'][0]['name'] = 'changed'
        self.assertEqual(decoded['game-actions-profile.json']['types']['Example']['fields'][0]['name'], 'flag')
        self.assertIn('methods', original['runtime-type-hints.json']['types'][0])

    def test_bad_references_encoding_and_expansion_limit_rejected(self):
        import json
        valid = encode_files(synthetic_data())
        for value in (-1, True, 9999, '0'):
            changed = dict(valid, **{'ui-runtime-hints.json': canonical([{'type_ref': value}])})
            with self.assertRaises(PackageError): decode_files(changed)
        data = json.loads(valid['compatibility-baseline.json'])
        data['encoding'] = 'unknown'
        with self.assertRaises(PackageError): decode_files(dict(valid, **{'compatibility-baseline.json': canonical(data)}))
        with patch('deskrawl_assistant.adaptation_codec.MAX_TOTAL', 1):
            with self.assertRaises(PackageError): decode_files(valid)

    def test_old_plain_package_and_memory_view_remain_supported(self):
        data = synthetic_data()
        files = {name: canonical(value) for name, value in data.items()}
        self.assertEqual(decode_files(files), data)
        p = DataPackage({}, encode_files(data), 'd'*64)
        snapshot = p.data('runtime-type-hints.json')
        snapshot['types'].clear()
        self.assertEqual(len(p.data('runtime-type-hints.json')['types']), 1)
        derived = replace(p, resolved_data=data)
        self.assertIn('methods', derived.data('runtime-type-hints.json')['types'][0])


class ContractTests(unittest.TestCase):
    def signatures(self, *, root='same', dependency='same', unrelated='same', helper='same'):
        methods = {'root': 10, 'dependency': 20, 'unrelated': 30}
        states = {10: root, 20: dependency, 30: unrelated, 40: helper, **{100+n: 'export' for n in range(len(EXPORTS))}}
        s = SimpleNamespace(defs={'Example': 0},
            i=SimpleNamespace(methods=lambda _: [dict(token='0x6000001')]),
            method_ids={(0, 1): 'root'}, method_pointers=methods,
            exports={name: 100+n for n, name in enumerate(EXPORTS)},
            pointer_ids={10: ['root'], 20: ['dependency'], 30: ['unrelated']},
            dependencies=set(), helpers={})
        def body(ptr):
            if ptr == 10:
                s.dependencies.add(20)
                s.helpers.setdefault(40, len(s.helpers))
            return states[ptr]
        s.body = body
        return s

    def test_unrelated_logic_may_change_but_roots_dependencies_and_helpers_must_match(self):
        data = synthetic_data()
        expected = scoped_contract(self.signatures(), data)
        self.assertEqual(expected, scoped_contract(self.signatures(unrelated='new'), data))
        for change in ({'root': 'new'}, {'dependency': 'new'}, {'helper': 'new'}):
            self.assertNotEqual(expected, scoped_contract(self.signatures(**change), data))
        self.assertEqual(expected['methods'], len(EXPORTS)+3)
        self.assertEqual(expected['helpers'], 1)

    def test_missing_used_export_is_rejected(self):
        s = self.signatures(); s.exports.pop(EXPORTS[0])
        with self.assertRaises(CompatibilityError): scoped_contract(s, synthetic_data())

    def test_field_keys_survive_token_rename_but_layout_changes_stop(self):
        data = synthetic_data()
        old = {'runtime-type-hints.json': data['runtime-type-hints.json']}
        fresh = field(); fresh.pop('legacyOffset'); fresh['name'] = 'renamed'
        inspector = SimpleNamespace(defs=[dict(name='Example', namespace='')],
            fields=lambda _: [fresh], methods=lambda _: [], meta=b'meta', pe=SimpleNamespace(data=b'dll'))
        result, _ = match_profiles(inspector, old)
        self.assertEqual(result['runtime-type-hints.json']['types'][0]['fields'][0]['legacyOffset'], 16)
        fresh['rawRegistrationOffset'] = 24
        with self.assertRaises(CompatibilityError): match_profiles(inspector, old)


class MinorUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        from deskrawl_assistant.adaptation_format import GAME_FILES
        for name in GAME_FILES:
            path = self.root/name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(name.encode())
        self.hashes = game_fingerprint(self.root)
        data = synthetic_data()
        self.package = DataPackage({'game_files': dict(self.hashes)}, encode_files(data), 'd'*64)
        inspector = SimpleNamespace(meta=(self.root/'Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat').read_bytes(),
            pe=SimpleNamespace(data=(self.root/'GameAssembly.dll').read_bytes()))
        self.patches = [patch('deskrawl_assistant.adaptation_compatibility.MetadataInspector', return_value=inspector),
            patch('deskrawl_assistant.adaptation_compatibility.match_profiles', side_effect=lambda i, d: (deepcopy(d), {})),
            patch('deskrawl_assistant.adaptation_compatibility.enum_contract', return_value={}),
            patch('deskrawl_assistant.adaptation_compatibility.scoped_contract', return_value=dict(algorithm=CONTRACT, sha256='c'*64)),
            patch('deskrawl_assistant.adaptation_compatibility.InterfaceSignatures', return_value=SimpleNamespace(native_layout=lambda: {'minion_manager_rva': 100})),
            patch('deskrawl_assistant.adaptation_compatibility.relocate_actions', side_effect=lambda s, old, new, game: dict(new, sha256={'GameAssembly.dll': 'old'})),
            patch('deskrawl_assistant.adaptation_compatibility.bindings', return_value={})]
        for p in self.patches: p.start(); self.addCleanup(p.stop)

    def changed(self):
        files = dict(self.package.manifest['game_files']); files['Deskrawl_Data/resources.assets'] = '0'*64
        return replace(self.package, manifest={'game_files': files})

    def test_exact_files_skip_expensive_native_analysis(self):
        verified = prepare_package(self.package, self.root, self.hashes)
        self.assertIsNone(verified.resolved_data)
        self.assertEqual(verified.verified_game_files, self.hashes)
        self.patches[0].target.MetadataInspector.assert_not_called()

    def test_resource_only_update_can_use_verified_relocated_view_without_rewriting_signature(self):
        old = self.changed()
        verified = prepare_package(old, self.root, self.hashes)
        self.assertIs(verified.files, old.files)
        self.assertIsNotNone(verified.resolved_data)
        self.assertEqual(verified.verified_game_files, self.hashes)
        self.assertEqual(verified.data('game-actions-profile.json')['sha256']['GameAssembly.dll'], self.hashes['GameAssembly.dll'])
        self.assertEqual(old.data('game-actions-profile.json').get('sha256'), None)

    def test_changed_contract_or_unsupported_policy_is_rejected(self):
        with patch('deskrawl_assistant.adaptation_compatibility.scoped_contract', return_value={}):
            with self.assertRaises(CompatibilityError): prepare_package(self.changed(), self.root, self.hashes)
        data = deepcopy(self.package.decoded_data)
        data['compatibility-baseline.json'].pop('compatibility_policy')
        old = replace(self.changed(), files=encode_files(data))
        with self.assertRaises(PackageError): prepare_package(old, self.root, self.hashes)

    def test_mid_verification_changes_never_activate_a_view(self):
        def mutate(*args):
            (self.root/'UnityPlayer.dll').write_bytes(b'new')
            return dict(algorithm=CONTRACT, sha256='c'*64)
        with patch('deskrawl_assistant.adaptation_compatibility.scoped_contract', side_effect=mutate):
            with self.assertRaises(CompatibilityError): prepare_package(self.changed(), self.root, self.hashes)

    def test_relocation_requires_original_semantic_identity(self):
        actions = dict(types={'Example': {'name': 'Example'}}, methods={'action': {
            'signature_id': 'missing', 'declaring_type': 'Example'}})
        with self.assertRaises(CompatibilityError):
            relocate_actions(SimpleNamespace(method_pointers={}), actions, actions, self.root)


if __name__ == '__main__': unittest.main()
