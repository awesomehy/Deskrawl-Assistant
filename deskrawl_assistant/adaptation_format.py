"""Signed, bounded, data-only adaptation archives. Shared with the website.

No archive member is ever extracted or executed. The signing key belongs on
the maintainer's build machine; the server and clients carry public keys only.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from functools import cached_property
import hashlib
import io
import json
import re
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ENGINE_ABI = 1
MAX_ARCHIVE = 12 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024
# Only interface descriptions and compatibility evidence may be downloaded.
# Names, affix pools, recipes, maps and market mappings ship with the client.
DATA_FILES = frozenset('''runtime-type-hints.json ui-runtime-hints.json
container-transfer-types.json carriage-types.json experience-types.json
recommendation-types.json loot-plan-types.json compatibility-baseline.json
game-actions-profile.json'''.split())
GAME_FILES = frozenset(('GameAssembly.dll', 'UnityPlayer.dll',
    'Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat',
    'Deskrawl_Data/resources.assets', 'Deskrawl_Data/sharedassets0.assets',
    'Deskrawl_Data/globalgamemanagers.assets'))
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9.-]{0,79}\Z')
HASH = re.compile(r'[0-9a-f]{64}\Z')


class PackageError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def strict_json(raw):
    def pairs(rows):
        value = {}
        for key, item in rows:
            if key in value:
                raise PackageError('适配包包含重复字段。')
            value[key] = item
        return value
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(PackageError('数值无效。')))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise PackageError('适配包 JSON 无效。') from exc


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)', value):
        raise PackageError('助手版本范围无效。')
    return tuple(map(int, value.split('.')))


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise PackageError('适配包编号无效。')
    return value


def validate_manifest(m):
    fields = {'schema', 'engine_abi', 'id', 'revision', 'game_version', 'game_build',
              'helper_min', 'helper_max', 'notes', 'game_files', 'files'}
    if not isinstance(m, dict) or set(m) != fields or type(m['schema']) is not int or m['schema'] != 1:
        raise PackageError('适配包格式不受支持。')
    if type(m['engine_abi']) is not int or m['engine_abi'] != ENGINE_ABI:
        raise PackageError('此包需要更新助手执行引擎。')
    identifier(m['id'])
    if type(m['revision']) is not int or not 1 <= m['revision'] <= 1000000:
        raise PackageError('适配包修订号无效。')
    if not isinstance(m['game_version'], str) or not re.fullmatch(r'[0-9A-Za-z.+-]{1,40}', m['game_version']):
        raise PackageError('游戏版本无效。')
    if not isinstance(m['game_build'], str) or not re.fullmatch(r'[0-9]{1,20}', m['game_build']):
        raise PackageError('游戏构建号无效。')
    minimum = version(m['helper_min'])
    if m['helper_max'] is not None and version(m['helper_max']) < minimum:
        raise PackageError('助手版本范围无效。')
    if not isinstance(m['notes'], str) or len(m['notes']) > 4000:
        raise PackageError('适配说明过长。')
    if not isinstance(m['game_files'], dict) or set(m['game_files']) != GAME_FILES:
        raise PackageError('游戏文件指纹不完整。')
    if any(not isinstance(h, str) or not HASH.fullmatch(h) for h in m['game_files'].values()):
        raise PackageError('游戏文件指纹无效。')
    if not isinstance(m['files'], dict) or set(m['files']) != DATA_FILES:
        raise PackageError('适配数据必须是完整的一套。')
    total = 0
    for entry in m['files'].values():
        if (not isinstance(entry, dict) or set(entry) != {'sha256', 'size'}
                or type(entry['size']) is not int or not 0 < entry['size'] <= MAX_FILE
                or not isinstance(entry['sha256'], str) or not HASH.fullmatch(entry['sha256'])):
            raise PackageError('适配文件清单无效。')
        total += entry['size']
    if total > MAX_TOTAL:
        raise PackageError('适配包内容过大。')
    return m


@dataclass(frozen=True)
class DataPackage:
    manifest: dict
    files: dict[str, bytes]
    sha256: str
    # Locally derived addresses are separate from the signed archive. Neither
    # these nor decoded data are persisted or treated as trusted signatures.
    resolved_data: dict | None = field(default=None, repr=False, compare=False)
    verified_game_files: dict | None = field(default=None, repr=False, compare=False)

    @cached_property
    def decoded_data(self):
        from .adaptation_codec import decode_files
        return decode_files(self.files)

    def data(self, name):
        from copy import deepcopy
        return deepcopy((self.resolved_data if self.resolved_data is not None else self.decoded_data)[name])

    def summary(self):
        return {key: self.manifest[key] for key in ('id', 'revision', 'game_version', 'game_build',
                'helper_min', 'helper_max', 'engine_abi', 'notes')}

    def compatible_helper(self, helper):
        return (version(helper) >= version(self.manifest['helper_min']) and
                (self.manifest['helper_max'] is None or version(helper) <= version(self.manifest['helper_max'])))


def verify_archive(raw, trusted_keys):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_ARCHIVE:
        raise PackageError('适配包大小超出限制。')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            expected = {'manifest.json', 'signature.json'} | {'data/' + name for name in DATA_FILES}
            rows = archive.infolist()
            if len(rows) != len(expected) or {r.filename for r in rows} != expected:
                raise PackageError('适配包包含未允许的文件或重复文件。')
            if sum(r.file_size for r in rows) > MAX_TOTAL + 128 * 1024:
                raise PackageError('适配包解压内容过大。')
            for row in rows:
                limit = 65536 if row.filename in ('manifest.json', 'signature.json') else MAX_FILE
                mode = (row.external_attr >> 16) & 0o170000
                if (not 0 < row.file_size <= limit or row.flag_bits & 1
                        or row.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or mode not in (0, 0o100000)):
                    raise PackageError('适配包文件类型或大小无效。')
            manifest = validate_manifest(strict_json(archive.read('manifest.json')))
            sig = strict_json(archive.read('signature.json'))
            if not isinstance(sig, dict) or set(sig) != {'key_id', 'signature'}:
                raise PackageError('适配包签名格式无效。')
            key = trusted_keys.get(sig['key_id']) if isinstance(sig['key_id'], str) else None
            if not key:
                raise PackageError('适配包签名密钥不受信任。')
            try:
                public = Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True))
                public.verify(base64.b64decode(sig['signature'], validate=True), canonical(manifest))
            except (ValueError, TypeError, InvalidSignature) as exc:
                raise PackageError('适配包签名校验失败。') from exc
            files = {}
            for name, entry in manifest['files'].items():
                data = archive.read('data/' + name)
                if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
                    raise PackageError('适配文件完整性校验失败。')
                if not isinstance(strict_json(data), (dict, list)):
                    raise PackageError('适配文件必须是 JSON 数据。')
                files[name] = data
            validate_bindings(manifest, files)
            package = DataPackage(manifest, files, hashlib.sha256(raw).hexdigest())
            package.decoded_data  # Check compact references and expansion limits before selection.
            return package
    except PackageError:
        raise
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise PackageError('适配包损坏或格式无效。') from exc


def validate_bindings(manifest, files):
    baseline = strict_json(files['compatibility-baseline.json'])
    action = strict_json(files['game-actions-profile.json'])
    runtime = strict_json(files['runtime-type-hints.json'])
    if not all(isinstance(value, dict) for value in (baseline, action, runtime)):
        raise PackageError('包内版本与接口配置必须是 JSON 对象。')
    fingerprints = manifest['game_files']
    for name in ('experience-types.json', 'recommendation-types.json', 'loot-plan-types.json'):
        profile = strict_json(files[name])
        if (not isinstance(profile, dict)
                or profile.get('gameAssemblySha256') != fingerprints['GameAssembly.dll']
                or profile.get('metadataSha256') != fingerprints['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']):
            raise PackageError('读取接口与游戏版本指纹不一致。')
        if name == 'loot-plan-types.json' and 'materials' in profile:
            raise PackageError('适配包仅允许接口结构，材料分类表必须随客户端更新。')
    if (baseline.get('game_version') != manifest['game_version']
            or str(baseline.get('game_build')) != manifest['game_build']
            or baseline.get('assembly_sha256') != fingerprints['GameAssembly.dll']
            or baseline.get('metadata_sha256') != fingerprints['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']
            or baseline.get('assets') != {name.rsplit('/', 1)[1]: fingerprints[name]
                                         for name in GAME_FILES if name.endswith('.assets')}
            or action.get('sha256') != {name: fingerprints[name] for name in GAME_FILES if not name.endswith('.assets')}
            or runtime.get('gameAssemblySha256') != fingerprints['GameAssembly.dll']
            or runtime.get('metadataSha256') != fingerprints['Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat']):
        raise PackageError('包内接口、资源与游戏版本指纹不一致。')


def create_archive(manifest, files, private_key, key_id):
    """Maintainer-side only. This function never writes private material."""
    manifest = dict(manifest, files={name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                                     for name, data in files.items()})
    validate_manifest(manifest)
    validate_bindings(manifest, files)
    signature = {'key_id': identifier(key_id),
                 'signature': base64.b64encode(private_key.sign(canonical(manifest))).decode('ascii')}
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', canonical(manifest))
        archive.writestr('signature.json', canonical(signature))
        for name, data in sorted(files.items()):
            archive.writestr('data/' + name, data)
    if len(output.getvalue()) > MAX_ARCHIVE:
        raise PackageError('适配包过大。')
    return output.getvalue()
