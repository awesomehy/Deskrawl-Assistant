"""HTTPS package catalogue and volatile download/selection with disk ID only."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .adaptation_format import (MAX_ARCHIVE, PackageError, identifier, strict_json,
                                verify_archive, version, GAME_FILES)
from .game_data import select_package
from .paths import RESOURCE_ROOT
from .version import VERSION

SERVICE_URL = 'https://deskrawl.hhyan.me/v1/adaptations'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise PackageError('适配服务返回了跳转，未继续下载。')


def fetch(url, limit):
    target, base = urlsplit(url), urlsplit(SERVICE_URL)
    if (target.scheme != 'https' or target.netloc != base.netloc or target.username or target.password
            or not target.path.startswith(base.path + '/') or target.fragment):
        raise PackageError('适配服务地址不受信任。')
    if sys.platform == 'win32':
        from truststore import SSLContext
        context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    else:
        context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = build_opener(NoRedirect(), HTTPSHandler(context=context))
    started = time.monotonic()
    request = Request(url, headers={'User-Agent': 'Deskrawl-Assistant/' + VERSION, 'Accept': 'application/octet-stream'})
    with opener.open(request, timeout=8) as response:
        if response.status != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
            raise PackageError('适配服务响应无效。')
        chunks, total = [], 0
        while True:
            if time.monotonic() - started > 25:
                raise PackageError('适配包下载超时，原适配未改变。')
            chunk = response.read(min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise PackageError('适配服务响应过大。')
        return b''.join(chunks)


def game_fingerprint(root):
    root = Path(root)
    paths = [root / name for name in sorted(GAME_FILES)]
    stamps = [(p.stat().st_size, p.stat().st_mtime_ns) for p in paths]
    hashes = {}
    for name in sorted(GAME_FILES):
        digest = hashlib.sha256()
        with (root / name).open('rb') as source:
            for chunk in iter(lambda: source.read(4 * 1024 * 1024), b''):
                digest.update(chunk)
        hashes[name] = digest.hexdigest()
    if stamps != [(p.stat().st_size, p.stat().st_mtime_ns) for p in paths]:
        raise PackageError('核验期间游戏文件发生变化，请完成更新后重试。')
    # Fingerprints provide the fast path; changed files need interface checks.
    return hashes


def find_game_root():
    """Read install manifests only; do not start, stop or query game memory."""
    if sys.platform != 'win32':
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam') as key:
            steam = Path(winreg.QueryValueEx(key, 'SteamPath')[0])
        text = (steam / 'steamapps/libraryfolders.vdf').read_text(encoding='utf-8')
        if len(text) > 1024 * 1024:
            return None
        libraries = {steam, *(Path(p.replace('\\\\', '\\')) for p in re.findall(r'"path"\s+"([^"\n]+)"', text))}
        matches = []
        for library in libraries:
            manifest = library / 'steamapps/appmanifest_4623570.acf'
            if not manifest.is_file():
                continue
            raw = manifest.read_text(encoding='utf-8')
            match = re.search(r'"installdir"\s+"([^"\n]+)"', raw[:65536])
            if match and Path(match[1]).name == match[1] and match[1] not in ('.', '..'):
                root = library / 'steamapps/common' / match[1]
                if (root / 'Deskrawl.exe').is_file() and (root / 'GameAssembly.dll').is_file():
                    matches.append(root)
        return matches[0] if len(matches) == 1 else None
    except (OSError, ValueError):
        return None


class AdaptationClient:
    def __init__(self, preference, *, trusted_keys=None, transport=fetch):
        self.preference = Path(preference)
        self.keys = trusted_keys if trusted_keys is not None else strict_json(
            (RESOURCE_ROOT / 'data/adaptation-trust.json').read_bytes())['keys']
        self.transport = transport
        self.builtin_version = self.bundled_version()
        self.guard = threading.RLock()
        self.active = self.previous = None
        self.failed_ids = set()
        self.catalogue = []
        self.hashes = None
        self.game_root = None
        self.checked = None
        self.message = ('使用内置适配；' if self.builtin_version else '等待从服务器获取适配；') + '下载的数据只在本次运行内保留。'
        self.preferred = None
        try:
            value = json.loads(self.preference.read_text(encoding='utf-8'))
            self.preferred = identifier(value['id']) if value.get('id') else None
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def state(self):
        with self.guard:
            items = []
            for item in self.catalogue:
                supported = (version(VERSION) >= version(item['helper_min']) and
                             (item['helper_max'] is None or version(VERSION) <= version(item['helper_max'])))
                match = self.hashes is not None and item['game_files'] == self.hashes
                items.append({key: deepcopy(value) for key, value in item.items() if key != 'game_files'} |
                             {'compatible': self.hashes is not None and supported, 'helper_supported': supported,
                              'exact_match': match, 'requires_verification': not match,
                              'reason': '' if match and supported else '助手版本不支持' if not supported else
                              '请先连接一次游戏或重新检查，以核验游戏文件' if self.hashes is None else '文件有变化，切换时核验接口'})
            active = self.active
            eligible = [row for row in items if row['compatible'] and row['id'] not in self.failed_ids]
            choices = [row for row in eligible if row['exact_match']] or eligible
            newer = []
            if active:
                current = active.manifest
                verified = active.verified_game_files or current['game_files']
                newer = [row for row in choices if row['id'] != current['id'] and
                         ((row['exact_match'] and verified != self.hashes) or
                          (int(row['game_build']), row['revision']) >
                          (int(current['game_build']), current['revision']))]
            update = max(newer, key=lambda row: (row['recommended'], int(row['game_build']), row['revision']), default=None)
            usable = bool(active or self.builtin_version)
            notice = {'status': 'ready' if usable else 'unavailable',
                      'label': f"{active.manifest['game_version']} · r{active.manifest['revision']}" if active else
                               '内置适配' if usable else '未加载',
                      'message': '当前适配已加载。' if usable else '尚未加载可用的游戏适配包，请获取适配后连接游戏。'}
            if active and (active.manifest['id'] in self.failed_ids or
                           self.hashes is not None and verified != self.hashes):
                notice = {'status': 'unavailable', 'label': '需重新核验',
                          'message': '当前适配与游戏文件状态不一致，请重新获取并核验适配后连接。'}
            elif update:
                notice = {'status': 'update', 'label': '有新适配包',
                          'message': f"发现新适配包：{update['game_version']} · 修订 {update['revision']}。当前适配继续使用，空闲时可下载并切换。"}
            elif active and self.checked is not None and not any(row['id'] == active.manifest['id'] for row in items):
                notice = {'status': 'warning', 'label': '已停止提供下载',
                          'message': '当前适配包已停止提供下载，本次已加载的适配仍可使用；下次启动前请检查可用适配包。'}
            return {'active': self.active.summary() if self.active else {'id': None, 'game_version': self.builtin_version},
                    'preferred_id': self.preferred, 'previous': self.previous.summary() if self.previous else None,
                    'items': items, 'checked_at': self.checked, 'message': self.message,
                    'game_identified': self.hashes is not None, 'volatile': True,
                    'builtin_available': self.builtin_version is not None,
                    'update': deepcopy(update), 'notice': notice}

    @staticmethod
    def bundled_version():
        if getattr(sys, 'frozen', False):
            return None
        try:
            return json.loads((RESOURCE_ROOT / 'data/compatibility-baseline.json').read_text(encoding='utf-8'))['game_version']
        except FileNotFoundError:
            # Public client builds deliberately contain no real interface data.
            return None

    def startup_package(self, root=None):
        """Prefer exact files; otherwise verify supported packages' interfaces."""
        state = self.check(root)
        matches = [row for row in state['items'] if row['compatible'] and row['id'] not in self.failed_ids]
        exact = [row for row in matches if row['exact_match']]
        choices = exact or matches
        preferred = next((row for row in choices if row['id'] == self.preferred), None)
        choice = preferred or max(choices, key=lambda row: (row['recommended'], row['revision'], row['id']), default=None)
        if choice is None:
            if self.builtin_version is None:
                raise PackageError('服务器暂无与当前游戏和助手版本匹配的适配包，请在顶部“游戏适配”中重新检查。')
            return None
        package = self.download(choice['id'])
        return self.verify_game(package)

    def check(self, root=None):
        # Network failure never erases the active or previous verified package.
        value = strict_json(self.transport(SERVICE_URL + '/catalogue', 2 * 1024 * 1024))
        if not isinstance(value, dict) or set(value) != {'schema', 'items'} or value['schema'] != 1:
            raise PackageError('适配列表格式无效。')
        if not isinstance(value['items'], list) or len(value['items']) > 100:
            raise PackageError('适配列表过大。')
        seen = set()
        for item in value['items']:
            from .adaptation_format import validate_manifest
            if not isinstance(item, dict) or set(item) != {'manifest', 'sha256', 'size', 'recommended'}:
                raise PackageError('适配列表字段无效。')
            m = validate_manifest(item['manifest'])
            if m['id'] in seen or type(item['recommended']) is not bool or type(item['size']) is not int or not 0 < item['size'] <= MAX_ARCHIVE:
                raise PackageError('适配列表存在无效或重复记录。')
            if not isinstance(item['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', item['sha256']):
                raise PackageError('适配列表指纹无效。')
            seen.add(m['id'])
        root = root or self.game_root or find_game_root()
        hashes = game_fingerprint(root) if root else None
        with self.guard:
            self.catalogue = [dict(row['manifest'], sha256=row['sha256'], size=row['size'], recommended=row['recommended'])
                              for row in value['items']]
            self.hashes, self.game_root = hashes, root
            self.checked = time.time()
            self.message = '适配列表已更新；小更新可在接口核验通过后继续使用。'
        return self.state()

    def download(self, identity):
        identity = identifier(identity)
        # Re-query visibility immediately before a download; never download a
        # disabled or replaced package solely from an earlier catalogue.
        self.check()
        with self.guard:
            row = next((v for v in self.catalogue if v['id'] == identity), None)
        if row is None:
            raise PackageError('该适配包未开放下载或已删除。')
        raw = self.transport(SERVICE_URL + '/packages/' + identity, MAX_ARCHIVE)
        if len(raw) != row['size'] or hashlib.sha256(raw).hexdigest() != row['sha256']:
            raise PackageError('下载内容与适配列表不一致，请重新检查。')
        package = verify_archive(raw, self.keys)
        if package.manifest != {key: value for key, value in row.items() if key not in ('sha256', 'size', 'recommended')}:
            raise PackageError('下载的适配包与选择不一致。')
        if not package.compatible_helper(VERSION):
            raise PackageError('此适配包不支持当前助手版本。')
        return package

    def verify_game(self, package, root=None):
        root = root or self.game_root
        if not root:
            raise PackageError('未确认游戏安装位置，请先连接一次游戏后重试。')
        hashes = game_fingerprint(root)
        from .adaptation_compatibility import prepare_package
        from .native_memory import MemoryReadError
        try:
            verified = prepare_package(package, root, hashes)
        except (ValueError, KeyError, IndexError, MemoryReadError) as exc:
            raise PackageError('适配接口核验未通过，原适配未改变：' + str(exc)) from exc
        # Cover a file replaced after the initial hashes, including UnityPlayer.
        if hashes != package.manifest['game_files'] and game_fingerprint(root) != hashes:
            raise PackageError('核验期间游戏文件发生变化，原适配未改变。')
        self.hashes, self.game_root = hashes, root
        return verified

    def commit(self, package, *, remember=True):
        if remember:
            # The only persisted package information is a non-sensitive ID.
            self.preference.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.preference.with_suffix('.tmp')
            temporary.write_text(json.dumps({'id': package.manifest['id'] if package else None}), encoding='utf-8')
            os.replace(temporary, self.preference)
        with self.guard:
            self.previous, self.active = self.active, package
            select_package(package)
            if remember:
                self.preferred = package.manifest['id'] if package else None
            self.message = (('小更新接口核验通过；' if package.verified_game_files and
                             package.verified_game_files != package.manifest['game_files'] else '已切换适配；') +
                            '下载数据仅保留于本次运行内存。') if package else '已恢复内置适配。'

    def clear(self):
        with self.guard:
            self.active = self.previous = None
            self.catalogue.clear()
            self.failed_ids.clear()
            self.hashes = None
            select_package(None)
