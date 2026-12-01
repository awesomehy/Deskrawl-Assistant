"""Verify and relocate a signed interface contract entirely in process memory.

File hashes are a fast path, not a minor-update lock. Changed files must pass
layout, enum, native implementation and unique-address verification instead.
No DLL is loaded and no game process is opened by these functions.
"""
from copy import deepcopy
from dataclasses import replace
import hashlib
import heapq
from pathlib import Path

from .adaptation_format import PackageError
from .game_compatibility import (CompatibilityError, EXPORTS, bindings, detect_game_build,
                                enum_contract, file_hash, logical_aliases, match_profiles, type_rows)
from .il2cpp_metadata import MetadataInspector, PE
from .native_signatures import Signatures, digest

POLICY = 'verified-interfaces-v1'
CONTRACT = 'interface-native-v1'
READER_FILES = ('runtime-type-hints.json', 'ui-runtime-hints.json', 'container-transfer-types.json',
                'carriage-types.json', 'experience-types.json', 'recommendation-types.json', 'loot-plan-types.json')


def sources(data):
    rows = {name: deepcopy(data[name]) for name in READER_FILES}
    rows['actions'] = list(deepcopy(data['game-actions-profile.json']['types']).values())
    return rows


class InterfaceSignatures(Signatures):
    """Follow direct calls and metadata method/delegate references as well."""
    def __init__(self, inspector, aliases=None):
        self.dependencies = set()
        super().__init__(inspector, aliases)

    def reference(self, address, size):
        ref = super().reference(address, size)
        if ref[0] in ('method', 'generic') and ref[1] in self.method_pointers:
            self.dependencies.add(self.method_pointers[ref[1]])
        return ref

    def body(self, pointer):
        from capstone.x86 import X86_OP_IMM
        result = super().body(pointer)
        for ins in self.instructions(pointer):
            if ins.mnemonic == 'call' or ins.mnemonic.startswith('j'):
                for op in ins.operands:
                    if op.type == X86_OP_IMM and op.imm in self.pointer_ids:
                        self.dependencies.add(op.imm)
        return result


def scoped_contract(signatures, data):
    """One digest instead of shipping thousands of method names and hashes.

    Roots include *every* method on the interface classes, ACTk value wrappers,
    and used runtime exports. Follow their native helpers and method references.
    Unrelated classes are deliberately not a compatibility requirement.
    """
    root_indices = set()
    for source in sources(data).values():
        for t in type_rows(source):
            full = '.'.join(filter(None, (t.get('namespace'), t['name'])))
            if full not in signatures.defs:
                raise CompatibilityError('适配接口类型缺失', t['name'])
            root_indices.add(signatures.defs[full])
    roots = set()
    for index in root_indices:
        for method in signatures.i.methods(index):
            key = signatures.method_ids.get((index, int(method['token'], 16) & 0xffffff))
            if key in signatures.method_pointers: roots.add(key)
    roots.update(key for key in signatures.method_pointers if key.startswith('ACTk.Runtime.dll|'))
    pointers = dict(signatures.method_pointers)
    for name in sorted(set(EXPORTS) | set(data['game-actions-profile.json']['exports'])):
        if name not in signatures.exports:
            raise CompatibilityError('运行时接口缺失', name)
        key = 'export:' + name
        roots.add(key); pointers[key] = signatures.exports[name]
    if not roots:
        raise CompatibilityError('适配接口方法为空')
    queue, queued, bodies = [], set(), {}

    def enqueue(key, pointer):
        if key not in queued:
            queued.add(key); heapq.heappush(queue, (key, pointer))

    for key in sorted(roots): enqueue(key, pointers[key])
    helper_count = 0
    while queue:
        if len(queued) > 100000:
            raise CompatibilityError('接口调用图超出限制')
        key, pointer = heapq.heappop(queue)
        bodies[key] = signatures.body(pointer)
        for dependency in sorted(signatures.dependencies):
            for target in sorted(signatures.pointer_ids.get(dependency, ())):
                if target in pointers: enqueue(target, dependency)
        signatures.dependencies.clear()
        while helper_count < len(signatures.helpers):
            pointer = list(signatures.helpers)[helper_count]
            enqueue('native-helper:' + str(helper_count), pointer)
            helper_count += 1
    return {'algorithm': CONTRACT, 'sha256': digest({'roots': sorted(roots), 'bodies': bodies}),
            'roots': len(roots), 'methods': len(bodies), 'helpers': helper_count}


def _type_at_reference(signatures, rva):
    value = signatures.pe.unpack('<Q', signatures.pe.base + rva)[0]
    kind, index = value >> 29, (value & 0x1fffffff) >> 1
    if not value & 1 or kind not in (1, 2) or not 0 <= index < signatures.i.registration[6]:
        raise CompatibilityError('静态类型定位标记无效')
    return signatures.i.type_at(index)['resolvedType']


def compact_data(data, inspector):
    """Maintainer-only generation from reviewed profiles and their exact binary."""
    from .adaptation_codec import encode_files
    data = deepcopy(data)
    aliases = logical_aliases(sources(data))
    signatures = InterfaceSignatures(inspector, aliases)
    actions = data['game-actions-profile.json']
    for spec in actions['methods'].values():
        index = signatures.defs[spec['declaring_type']]
        key = signatures.method_ids[index, int(spec['token'], 16) & 0xffffff]
        if signatures.method_pointers[key] - signatures.pe.base != spec['rva']:
            raise CompatibilityError('待签名动作定位与游戏文件不一致')
        spec['signature_id'] = key
    actions['type_locations'] = {
        'statics': {key: _type_at_reference(signatures, rva) for key, rva in actions['statics'].items()},
        'panel_log': _type_at_reference(signatures, actions['panel_log']['class_rva'])}
    baseline = data['compatibility-baseline.json']
    baseline['compatibility_policy'] = POLICY
    baseline['native_contract'] = scoped_contract(signatures, data)
    baseline.pop('native_methods', None)
    return encode_files(data)


def relocate_actions(signatures, original, adapted, game):
    """Use only verified semantic identities, never a nearest-name/RVA guess."""
    result = deepcopy(original)
    actual_types = {old['name']: new['name'] for old, new in zip(
        original['types'].values(), adapted['types'].values())}
    result['types'] = deepcopy(adapted['types'])
    for spec in result['methods'].values():
        key = spec['signature_id']
        pointer = signatures.method_pointers.get(key)
        if pointer is None:
            raise CompatibilityError('动作方法未能唯一定位')
        declaration = actual_types.get(spec['declaring_type'], spec['declaring_type'])
        index = signatures.defs[declaration]
        matches = [m for m in signatures.i.methods(index)
                   if signatures.method_ids.get((index, int(m['token'], 16) & 0xffffff)) == key]
        if len(matches) != 1:
            raise CompatibilityError('动作方法签名存在歧义')
        size = len(bytes.fromhex(spec['prefix']))
        at = signatures.pe.raw(pointer, size)
        spec.update(deepcopy(matches[0]), declaring_type=declaration,
                    rva=pointer-signatures.pe.base, prefix=signatures.pe.data[at:at+size].hex())
    for name, spec in result['exports'].items():
        pointer = signatures.exports[name]; size = len(bytes.fromhex(spec['prefix']))
        at = signatures.pe.raw(pointer, size)
        spec.update(rva=pointer-signatures.pe.base, prefix=signatures.pe.data[at:at+size].hex())
    for key in result['singletons']:
        row = result['types'].get(key, {})
        result['singletons'][key] = signatures.singleton_rva(row.get('name', key))
    locations = result['type_locations']
    for key, name in locations['statics'].items():
        result['statics'][key] = signatures.type_info_rva(actual_types.get(name, name))
    name = locations['panel_log']
    result['panel_log']['class_rva'] = signatures.type_info_rva(actual_types.get(name, name))
    for key in result['uninitialized_type_tokens']:
        rva = result['statics'].get(key, result['singletons'].get(key))
        _type_at_reference(signatures, rva)
        result['uninitialized_type_tokens'][key] = signatures.pe.unpack('<Q', signatures.pe.base+rva)[0]
    unity = PE(game / 'UnityPlayer.dll')
    imports = [a-unity.base for a, name in unity.imports().items() if name.lower().endswith('!peekmessagew')]
    if len(imports) != 1:
        raise CompatibilityError('游戏消息接口未能唯一定位')
    result['iat']['peek_message_w_rva'] = imports[0]
    return result


def prepare_package(package, game, hashes):
    """Return a verified runtime view; the signed files stay byte-for-byte intact."""
    game = Path(game)
    if hashes == package.manifest['game_files']:
        return replace(package, resolved_data=None, verified_game_files=dict(hashes))
    data = deepcopy(package.decoded_data)
    baseline = data['compatibility-baseline.json']
    if baseline.get('compatibility_policy') != POLICY:
        raise PackageError('此适配包不支持小更新接口核验，请获取新版适配包。')
    if baseline.get('native_contract', {}).get('algorithm') != CONTRACT:
        raise PackageError('适配包缺少受支持的接口特征，请更新适配包。')
    paths = [game / name for name in hashes]
    paths.extend((game / 'Deskrawl_Data').glob('*.assets'))
    stamps = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in paths}
    meta = game / 'Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat'
    inspector = MetadataInspector(meta, game / 'GameAssembly.dll')
    # File replacement between the fingerprint and parsing cannot authorize a
    # different binary. Final file stamps also cover resources and UnityPlayer.
    if (hashlib.sha256(inspector.meta).hexdigest() != hashes['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']
            or hashlib.sha256(inspector.pe.data).hexdigest() != hashes['GameAssembly.dll']):
        raise CompatibilityError('核验期间游戏文件正在更新，请稍后重试')
    adapted, _ = match_profiles(inspector, sources(data))
    if enum_contract(inspector, baseline['enums']) != baseline['enums']:
        raise CompatibilityError('词条、物品或部位枚举改变')
    actions = deepcopy(data['game-actions-profile.json'])
    actions['types'] = dict(zip(actions['types'], adapted.pop('actions')))
    current = {**data, **adapted, 'game-actions-profile.json': actions}
    signatures = InterfaceSignatures(inspector, logical_aliases(sources(current)))
    if scoped_contract(signatures, current) != baseline['native_contract']:
        raise CompatibilityError('实际使用的接口或操作逻辑改变，请获取新版适配包')
    actions = relocate_actions(signatures, data['game-actions-profile.json'], actions, game)
    actions['sha256'] = {name: hashes[name] for name in actions['sha256']}
    current['game-actions-profile.json'] = actions
    layout = signatures.native_layout()
    current['recommendation-types.json']['minion_manager_rva'] = layout['minion_manager_rva']
    baseline.update(assembly_sha256=hashes['GameAssembly.dll'],
                    metadata_sha256=hashes['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat'],
                    native_layout=layout, game_build=detect_game_build(game),
                    assets={p.name: file_hash(p) for p in (game/'Deskrawl_Data').glob('*.assets')})
    current['compatibility-baseline.json'] = baseline
    bindings(current['runtime-type-hints.json'])
    if any((p.stat().st_size, p.stat().st_mtime_ns) != stamp for p, stamp in stamps.items()):
        raise CompatibilityError('核验期间游戏文件正在更新，请稍后重试')
    if set((game/'Deskrawl_Data').glob('*.assets')) != {p for p in stamps if p.suffix == '.assets'}:
        raise CompatibilityError('核验期间游戏资源有增减，请稍后重试')
    return replace(package, resolved_data=current, verified_game_files=dict(hashes))
