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
import weakref
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .adaptation_format import (MAX_ARCHIVE, PackageError, identifier, strict_json,
                                verify_archive, version, GAME_FILES)
from .adaptation_policy import distribution, effective_range, helper_supported
from .game_data import select_package
from .paths import RESOURCE_ROOT
from .version import VERSION

SERVICE_URL = 'https://deskrawl.hhyan.me/v1/adaptations'


class OfficialClientRequired(PackageError):
    """An identity rejection applies to the client, not an individual package."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise PackageError('适配服务返回了跳转，未继续下载。')


def fetch(url, limit):
    target, base = urlsplit(url), urlsplit(SERVICE_URL)
    if (target.scheme != 'https' or target.netloc != base.netloc or target.username or target.password
            or not target.path.startswith(base.path + '/') or target.fragment):
        raise PackageError('适配服务地址不受信任。')
    from .adaptation_identity import executable_sha256
    try:
        digest = executable_sha256()
    except PackageError:
        raise OfficialClientRequired('客户端资源不匹配，请前往 GitHub 官方仓库下载原版助手。') from None
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        # Source execution and unidentifiable bundles never make anonymous
        # requests, even while the server is migrating older official clients.
        raise OfficialClientRequired('客户端资源不匹配，请前往 GitHub 官方仓库下载原版助手。')
    if sys.platform == 'win32':
        from truststore import SSLContext
        context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    else:
        context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = build_opener(NoRedirect(), HTTPSHandler(context=context))
    headers = {'User-Agent': 'Deskrawl-Assistant/' + VERSION, 'Accept': 'application/octet-stream',
               'X-Deskrawl-Executable-SHA256': digest}
    request = Request(url, headers=headers)
    started = time.monotonic()
    try:
        response = opener.open(request, timeout=8)
    except HTTPError as exc:
        if exc.code == 403:
            try:
                error = strict_json(exc.read(8193))
            except (OSError, ValueError):
                error = None
            if isinstance(error, dict) and error.get('code') == 'official_client_required':
                exc.close()
                raise OfficialClientRequired('客户端资源不匹配，请前往 GitHub 官方仓库下载原版助手。') from None
        raise
    with response:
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


def game_stamp(root):
    """Cheap change detection only; never substitutes for the final hash check."""
    paths = [Path(root) / name for name in sorted(GAME_FILES)]
    return tuple((str(p.resolve()), s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino)
                 for p in paths for s in (p.stat(),))


def catalogue_rows(value):
    if (not isinstance(value, dict) or set(value) != {'schema', 'items'} or
            type(value['schema']) is not int or value['schema'] not in (1, 2)):
        raise PackageError('适配列表格式无效。')
    if not isinstance(value['items'], list) or len(value['items']) > 100:
        raise PackageError('适配列表过大。')
    from .adaptation_format import validate_manifest
    rows, seen = [], set()
    for item in value['items']:
        fields = {'manifest', 'sha256', 'size', 'recommended'}
        if value['schema'] == 2:
            fields |= {'distribution', 'distribution_revision'}
        if not isinstance(item, dict) or set(item) != fields:
            raise PackageError('适配列表字段无效。')
        manifest = validate_manifest(item['manifest'])
        if (manifest['id'] in seen or type(item['recommended']) is not bool or
                type(item['size']) is not int or not 0 < item['size'] <= MAX_ARCHIVE):
            raise PackageError('适配列表存在无效或重复记录。')
        if not isinstance(item['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', item['sha256']):
            raise PackageError('适配列表指纹无效。')
        revision = item.get('distribution_revision', 0)
        if type(revision) is not int or not 0 <= revision <= 2**53 - 1:
            raise PackageError('适配分发策略修订无效。')
        policy = distribution(item.get('distribution'), manifest, legacy=value['schema'] == 1)
        seen.add(manifest['id'])
        rows.append(dict(manifest, _manifest=deepcopy(manifest), sha256=item['sha256'], size=item['size'],
                         recommended=item['recommended'], distribution=policy, distribution_revision=revision))
    return rows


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
        self.guard = threading.RLock()
        self.active = self.previous = None
        self.verifications = {}
        self._receipts = {}
        self._sources = {}
        self._source_epoch = 0
        self._fingerprint_stamp = None
        self._commit_generation = 0
        self._prepared_commit = None
        self.catalogue = []
        self.hashes = None
        self.game_root = None
        self.checked = None
        self.message = '等待从服务器获取适配；下载的数据只在本次运行内保留。'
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
                policy = item['distribution']
                supported = helper_supported(item, policy, VERSION)
                match = self.hashes is not None and item['game_files'] == self.hashes
                eligible = self.hashes is not None and supported and (match or policy['allow_future'])
                proof = self.get_verification(item)
                lower, upper = effective_range(item, policy)
                reason = ('助手版本不支持' if not supported else
                          '请先连接一次游戏或重新检查，以核验游戏文件' if self.hashes is None else
                          '此包仅允许精确匹配的游戏文件' if not eligible else proof['message'])
                items.append({key: deepcopy(value) for key, value in item.items() if key not in ('game_files', '_manifest')} |
                             {'compatible': eligible, 'eligible': eligible, 'helper_supported': supported,
                              'effective_helper_min': lower, 'effective_helper_max': upper,
                              'exact_match': match, 'requires_verification': proof['status'] != 'verified',
                              'verification_status': proof['status'], 'verification_message': proof['message'],
                              'reason': reason})
            active = self.active
            eligible = [row for row in items if row['eligible'] and row['verification_status'] != 'failed']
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
            usable = active is not None
            notice = {'status': 'ready' if usable else 'unavailable',
                      'label': f"{active.manifest['game_version']} · r{active.manifest['revision']}" if active else
                               '未加载',
                      'message': '当前适配已加载。' if usable else '尚未加载可用的游戏适配包，请获取适配后连接游戏。'}
            if active and (self.is_failed(active) or
                           self.hashes is not None and verified != self.hashes):
                notice = {'status': 'unavailable', 'label': '需重新核验',
                          'message': '当前适配与游戏文件状态不一致，请重新获取并核验适配后连接。'}
            elif update:
                notice = {'status': 'update', 'label': '有新适配包',
                          'message': f"发现新适配包：{update['game_version']} · 修订 {update['revision']}。当前适配继续使用，空闲时可下载并切换。"}
            elif active and self.checked is not None and not any(row['id'] == active.manifest['id'] for row in items):
                notice = {'status': 'warning', 'label': '已停止提供下载',
                          'message': '当前适配包已停止提供下载，本次已加载的适配仍可使用；下次启动前请检查可用适配包。'}
            return {'active': self.active.summary() if self.active else {'id': None, 'game_version': None},
                    'preferred_id': self.preferred, 'previous': self.previous.summary() if self.previous else None,
                    'items': items, 'checked_at': self.checked, 'message': self.message,
                    'game_identified': self.hashes is not None, 'volatile': True,
                    'builtin_available': False,
                    'update': deepcopy(update), 'notice': notice}

    def _key(self, package, hashes=None):
        digest = package.sha256 if hasattr(package, 'manifest') else package['sha256']
        source = self.hashes if hashes is None else hashes
        return digest, tuple(sorted((source or {}).items()))

    def get_verification(self, package):
        with self.guard:
            return deepcopy(self.verifications.get(self._key(package),
                {'status': 'pending', 'message': '待客户端检测，游戏版本标签不代表接口已可用。'}))

    def is_failed(self, package):
        return self.get_verification(package)['status'] == 'failed'

    def mark_failed(self, package, reason='接口核验未通过'):
        with self.guard:
            self.verifications[self._key(package)] = {'status': 'failed', 'message': str(reason)[:500]}
            self._trim_verifications()

    def _trim_verifications(self):
        while len(self.verifications) > 200:
            self.verifications.pop(next(iter(self.verifications)))

    def _fingerprint(self, root, *, force=False):
        stamp = game_stamp(root)
        with self.guard:
            if not force and self.hashes is not None and stamp == self._fingerprint_stamp:
                return dict(self.hashes)
        hashes = game_fingerprint(root)
        if game_stamp(root) != stamp:
            raise PackageError('核验期间游戏文件发生变化，请完成更新后重试。')
        with self.guard:
            self.hashes, self.game_root, self._fingerprint_stamp = hashes, root, stamp
        return dict(hashes)

    def startup_package(self, root=None):
        """Prefer exact files; otherwise verify supported packages' interfaces."""
        state = self.check(root)
        matches = [row for row in state['items'] if row['eligible'] and row['verification_status'] != 'failed']
        choices = sorted(matches, key=lambda row: (row['exact_match'], row['id'] == self.preferred,
                         row['recommended'], row['revision'], int(row['game_build']), row['id']), reverse=True)
        if not choices:
            raise PackageError('服务器暂无与当前游戏和助手版本匹配的适配包，请在顶部“游戏适配”中重新检查。')
        errors = []
        for choice in choices:
            try:
                package = self.download(choice['id'])
                return self.verify_game(package)
            except OfficialClientRequired:
                raise
            except PackageError as exc:
                # verify_game records actual interface failures. Distribution
                # policy changes and download failures must not poison a later
                # retry of the same archive after an administrator fixes them.
                errors.append(str(exc))
        raise PackageError('候选适配包均未通过检测，原适配未改变：' + errors[-1][:300])

    def check(self, root=None):
        # Network failure never erases the active or previous verified package.
        try:
            value = strict_json(self.transport(SERVICE_URL + '/catalogue-v2', 2 * 1024 * 1024))
        except HTTPError as exc:
            if exc.code != 404:
                raise
            value = strict_json(self.transport(SERVICE_URL + '/catalogue', 2 * 1024 * 1024))
        # A server explicitly returning schema 1 is also an old protocol.
        # Invalid v2 data never causes a second request with weaker policy.
        rows = catalogue_rows(value)
        root = root or self.game_root or find_game_root()
        hashes = self._fingerprint(root) if root else None
        with self.guard:
            self.catalogue = rows
            self.hashes, self.game_root = hashes, root
            self.checked = time.time()
            self.message = '适配列表已更新；候选包需要客户端检测，通过后才可连接使用。'
        return self.state()

    def download(self, identity):
        identity = identifier(identity)
        with self.guard:
            epoch = self._source_epoch
        # Re-query visibility immediately before a download; never download a
        # disabled or replaced package solely from an earlier catalogue.
        self.check()
        with self.guard:
            row = next((v for v in self.catalogue if v['id'] == identity), None)
        if row is None:
            raise PackageError('该适配包未开放下载或已删除。')
        self._check_policy(row)
        raw = self.transport(SERVICE_URL + '/packages/' + identity, MAX_ARCHIVE)
        if len(raw) != row['size'] or hashlib.sha256(raw).hexdigest() != row['sha256']:
            raise PackageError('下载内容与适配列表不一致，请重新检查。')
        package = verify_archive(raw, self.keys)
        if package.manifest != row['_manifest']:
            raise PackageError('下载的适配包与选择不一致。')
        if not package.compatible_helper(VERSION):
            raise PackageError('此适配包不支持当前助手版本。')
        with self.guard:
            if epoch != self._source_epoch:
                raise PackageError('适配状态已变化，请重新下载。')
            self._register_source(package)
        return package

    @staticmethod
    def _package_seal(package):
        # Dataclass freezing does not freeze its nested mappings. Bind both the
        # signed bytes and the derived view, including any decoded RAM cache.
        from .adaptation_format import canonical
        try:
            digest = hashlib.sha256(canonical({'manifest': package.manifest,
                'sha256': package.sha256, 'resolved': package.resolved_data,
                'verified': package.verified_game_files, 'decoded': package.decoded_data}))
            for name, content in sorted(package.files.items()):
                digest.update(name.encode('utf-8') + b'\0')
                digest.update(len(content).to_bytes(8, 'big'))
                digest.update(content)
            return digest.digest()
        except (AttributeError, TypeError, ValueError, KeyError) as exc:
            raise PackageError('适配数据已变化，请重新从服务器获取。') from exc

    def _register_source(self, package):
        key, owner = id(package), weakref.ref(self)
        def released(reference):
            client = owner()
            if client is not None:
                with client.guard:
                    source = client._sources.get(key)
                    if source is not None and source[0] is reference:
                        client._sources.pop(key, None)
                        client._receipts.pop(key, None)
        self._sources[key] = (weakref.ref(package, released), self._package_seal(package))

    def _require_source(self, package):
        source = self._sources.get(id(package))
        if source is None or source[0]() is not package:
            raise PackageError('适配来源未确认，请在本次运行中从服务器重新获取。')
        if self._package_seal(package) != source[1]:
            raise PackageError('适配数据已变化，请重新从服务器获取。')
        return source

    def assert_verified(self, package):
        """RAM-only provenance check before a service temporarily selects data."""
        with self.guard:
            self._require_source(package)
            receipt = self._receipts.get(id(package))
            if receipt is None or self.is_failed(package):
                raise PackageError('适配尚未通过本次接口核验，请检测后再切换。')
            return receipt

    def _check_policy(self, row, hashes=None):
        if not helper_supported(row, row['distribution'], VERSION):
            raise PackageError('此适配包不支持当前助手版本。')
        source = self.hashes if hashes is None else hashes
        if source is not None and not row['distribution']['allow_future'] and source != row['game_files']:
            raise PackageError('此适配包仅允许精确匹配的游戏文件。')

    def verify_game(self, package, root=None):
        with self.guard:
            source = self._require_source(package)
            epoch = self._source_epoch
        root = root or self.game_root
        if not root:
            raise PackageError('未确认游戏安装位置，请先连接一次游戏后重试。')
        hashes = self._fingerprint(root)
        from .adaptation_compatibility import prepare_package
        from .native_memory import MemoryReadError
        row = next((r for r in self.catalogue if r['id'] == package.manifest['id'] and r['sha256'] == package.sha256), None)
        if row is None:
            raise PackageError('该适配包已停止提供或内容已变化，请重新获取。')
        self._check_policy(row, hashes)
        try:
            verified = prepare_package(package, root, hashes)
            # Always hash after verification, including the exact-match fast
            # path. File timestamps are only an optimization for discovery.
            final_stamp = game_stamp(root)
            if game_fingerprint(root) != hashes or game_stamp(root) != final_stamp:
                raise PackageError('核验期间游戏文件发生变化，原适配未改变。')
        except (ValueError, KeyError, IndexError, MemoryReadError) as exc:
            self.mark_failed(package, str(exc))
            raise PackageError('适配接口核验未通过，原适配未改变：' + str(exc)) from exc
        with self.guard:
            if epoch != self._source_epoch or self._require_source(package) is not source:
                raise PackageError('适配状态已变化，请重新下载并核验。')
            self._register_source(verified)
            self.hashes, self.game_root = hashes, root
            self._fingerprint_stamp = final_stamp
            self.verifications[self._key(package)] = {'status': 'verified', 'message': '客户端接口检测通过；连接后继续核验当前游戏状态。'}
            self._trim_verifications()
            self._receipts[id(verified)] = (root, dict(hashes), self._fingerprint_stamp)
        return verified

    def prepare_commit(self, package):
        """Hash outside the service lock, then issue one short-lived RAM ticket.

        The ticket retains only a weak reference to this exact verified view.
        A later verification, commit, clear, or preparation invalidates it.
        """
        if package is None:
            return None
        with self.guard:
            receipt = self.assert_verified(package)
            generation = self._commit_generation
            self._prepared_commit = None
        root, hashes, stamp = receipt
        if game_stamp(root) != stamp or game_fingerprint(root) != hashes or game_stamp(root) != stamp:
            self.mark_failed(package, '提交前游戏文件发生变化，请重新检测。')
            raise PackageError('提交前游戏文件发生变化，原适配未改变。')
        with self.guard:
            if generation != self._commit_generation or self.assert_verified(package) is not receipt:
                raise PackageError('适配状态已变化，请重新检测后切换。')
            token = object()
            self._prepared_commit = (token, weakref.ref(package), generation, receipt)
            return token

    def commit(self, package, *, remember=True, prepared=None):
        with self.guard:
            if prepared is not None:
                ticket, self._prepared_commit = self._prepared_commit, None
                if (ticket is None or ticket[0] is not prepared or ticket[1]() is not package or
                        ticket[2] != self._commit_generation or package is None or
                        self._receipts.get(id(package)) is not ticket[3]):
                    raise PackageError('适配提交核验已失效，请重新检测后切换。')
                self.assert_verified(package)
                root, hashes, stamp = ticket[3]
                if self.hashes != hashes or game_stamp(root) != stamp:
                    self.mark_failed(package, '提交前游戏文件发生变化，请重新检测。')
                    raise PackageError('提交前游戏文件发生变化，原适配未改变。')
            elif package is not None:
                root, hashes, stamp = self.assert_verified(package)
                if (self.hashes != hashes or game_stamp(root) != stamp or
                        game_fingerprint(root) != hashes or game_stamp(root) != stamp):
                    self.mark_failed(package, '提交前游戏文件发生变化，请重新检测。')
                    raise PackageError('提交前游戏文件发生变化，原适配未改变。')
            if remember:
                # The only persisted package information is a non-sensitive ID.
                self.preference.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.preference.with_suffix('.tmp')
                temporary.write_text(json.dumps({'id': package.manifest['id'] if package else None}), encoding='utf-8')
                os.replace(temporary, self.preference)
            self.previous, self.active = self.active, package
            select_package(package)
            self._commit_generation += 1
            self._prepared_commit = None
            if remember:
                self.preferred = package.manifest['id'] if package else None
            self.message = (('小更新接口核验通过；' if package.verified_game_files and
                             package.verified_game_files != package.manifest['game_files'] else '已切换适配；') +
                            '下载数据仅保留于本次运行内存。') if package else '当前适配已停用，请从服务器获取适配后重新连接。'

    def clear(self):
        with self.guard:
            self.active = self.previous = None
            self.catalogue.clear()
            self.verifications.clear()
            self._receipts.clear()
            self._sources.clear()
            self._source_epoch += 1
            self._fingerprint_stamp = None
            self._commit_generation += 1
            self._prepared_commit = None
            self.hashes = None
            select_package(None)
