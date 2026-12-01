"""Offline maintainer commands. Never distribute the private signing key."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from deskrawl_assistant.adaptation_format import DATA_FILES, canonical, create_archive, verify_archive, identifier, strict_json

KEY_PREFIX = b'DESKRAWL-ADAPTATION-DPAPI-1\0'


def protect_key(raw):
    if os.name == 'nt':
        from deskrawl_assistant.steam_session import _dpapi
        return KEY_PREFIX + _dpapi(raw)
    return raw  # POSIX keygen creates a private file with mode 0600.


def load_key(path):
    raw = path.read_bytes()
    if raw.startswith(KEY_PREFIX):
        from deskrawl_assistant.steam_session import _dpapi
        raw = _dpapi(raw[len(KEY_PREFIX):], decrypt=True)
    return serialization.load_pem_private_key(raw, password=None)


def load_data_files(directory, game=None):
    files = {name: (directory / name).read_bytes() for name in DATA_FILES}
    # The shipped loot profile also carries a material-classification table.
    # That business data remains client-owned, outside the signed interface set.
    loot = strict_json(files['loot-plan-types.json'])
    loot.pop('materials', None)
    files['loot-plan-types.json'] = canonical(loot)
    if game is not None:
        from deskrawl_assistant.adaptation_client import game_fingerprint
        from deskrawl_assistant.adaptation_compatibility import compact_data
        from deskrawl_assistant.il2cpp_metadata import MetadataInspector
        data = {name: strict_json(raw) for name, raw in files.items()}
        baseline, actions = data['compatibility-baseline.json'], data['game-actions-profile.json']
        expected = {**actions['sha256'], **{'Deskrawl_Data/' + n: h for n, h in baseline['assets'].items()}}
        if game_fingerprint(game) != expected:
            raise ValueError('生成精简接口特征前，必须提供与已适配数据一致的游戏文件。')
        inspector = MetadataInspector(game / 'Deskrawl_Data/il2cpp_data/Metadata/global-metadata.dat', game / 'GameAssembly.dll')
        files = compact_data(data, inspector)
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    generate = commands.add_parser('keygen')
    generate.add_argument('--private-key', type=Path, required=True)
    generate.add_argument('--public-keys', type=Path, required=True)
    generate.add_argument('--key-id', required=True)
    build = commands.add_parser('build')
    build.add_argument('--private-key', type=Path, required=True)
    build.add_argument('--key-id', required=True)
    build.add_argument('--id', required=True)
    build.add_argument('--revision', type=int, required=True)
    build.add_argument('--helper-min', default='1.6.11')
    build.add_argument('--helper-max')
    build.add_argument('--notes', default='')
    build.add_argument('--data', type=Path, default=Path(__file__).resolve().parents[1] / 'data')
    build.add_argument('--game', type=Path, required=True, help='已核验的游戏安装目录；仅静态读取，不启动游戏。')
    build.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    identifier(args.key_id)
    if args.command == 'keygen':
        if args.public_keys.exists():
            parser.error('Public key file already exists; review key rotation explicitly.')
        key = Ed25519PrivateKey.generate()
        args.private_key.parent.mkdir(parents=True, exist_ok=True)
        raw = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        with os.fdopen(os.open(args.private_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as output:
            output.write(protect_key(raw))
        public = base64.b64encode(key.public_key().public_bytes_raw()).decode('ascii')
        args.public_keys.parent.mkdir(parents=True, exist_ok=True)
        args.public_keys.write_text(json.dumps({'keys': {args.key_id: public}}, indent=2) + '\n', encoding='utf-8')
        print('Signing key created; public trust file ready. Private key contents were not printed.')
        return
    key = load_key(args.private_key)
    if not isinstance(key, Ed25519PrivateKey):
        parser.error('Ed25519 private key required.')
    files = load_data_files(args.data, args.game)
    baseline = json.loads(files['compatibility-baseline.json'])
    actions = json.loads(files['game-actions-profile.json'])
    manifest = {'schema': 1, 'engine_abi': 1, 'id': identifier(args.id), 'revision': args.revision,
                'game_version': baseline['game_version'], 'game_build': str(baseline['game_build']),
                'helper_min': args.helper_min, 'helper_max': args.helper_max, 'notes': args.notes,
                'game_files': {**actions['sha256'], **{'Deskrawl_Data/' + name: value
                                                    for name, value in baseline['assets'].items()}}}
    raw = create_archive(manifest, files, key, args.key_id)
    package = verify_archive(raw, {args.key_id: base64.b64encode(key.public_key().public_bytes_raw()).decode('ascii')})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('xb') as output:
        output.write(raw)
    print(json.dumps({'id': package.manifest['id'], 'size': len(raw), 'sha256': package.sha256}))


if __name__ == '__main__':
    main()
