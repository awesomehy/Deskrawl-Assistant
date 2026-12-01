"""Safe UI orchestration. Never switches during automation or pending writes."""
from __future__ import annotations

import threading

from .adaptation_client import AdaptationClient
from .adaptation_format import DATA_FILES
from .game_data import read_game_json, select_package
from .models import ValidationError
from .paths import RESOURCE_ROOT


class AdaptationServiceMixin:
    ADAPTATION_CHECK_SECONDS = 300

    def _init_adaptations(self):
        self.adaptations = AdaptationClient(self.config.with_name('game-adaptation.json'))
        self.adaptation_task = None
        self.adaptation_phase = 'idle'
        self.adaptation_error = ''
        self.adaptation_watch_thread = None

    def adaptation_state(self):
        with self.guard:
            value = {**self.adaptations.state(), 'phase': self.adaptation_phase, 'error': self.adaptation_error}
            notice = value['notice']
            compatibility = getattr(self.client, 'compatibility', {})
            if self.adaptation_phase == 'switching':
                notice = {'status': 'loading', 'label': '加载中…', 'message': '正在下载并核验游戏适配包…'}
            elif compatibility.get('phase') in ('blocked', 'changed'):
                notice = {'status': 'unavailable', 'label': '适配不可用',
                          'message': compatibility.get('message') or '游戏接口核验未通过，请检查游戏适配包。'}
            elif self.adaptation_error:
                notice = {'status': 'unavailable' if notice['status'] == 'unavailable' else 'warning',
                          'label': '未加载' if notice['status'] == 'unavailable' else '检查未完成',
                          'message': self.adaptation_error}
            value['notice'] = notice
            return value

    def adaptation_notice(self):
        # Existing local UI polling reads only a small summary; no network or
        # game-file access happens on this path.
        return self.adaptation_state()['notice']

    def _start_adaptation_watch(self):
        self.adaptation_watch_thread = threading.Thread(target=self._adaptation_watch, daemon=True,
                                                       name='game-adaptation-check')
        self.adaptation_watch_thread.start()

    def _adaptation_watch(self):
        while not self.closed.wait(self.ADAPTATION_CHECK_SECONDS):
            with self.guard:
                if self.closed.is_set():
                    return
                if self.adaptation_phase != 'idle':
                    continue
                try:
                    # Check visibility and new versions only. Never download,
                    # switch, disconnect, or acquire an automation busy slot.
                    self.adaptation_start('check')
                except ValidationError:
                    pass

    def _adaptation_idle(self):
        if (self.closed.is_set() or self.updating or self.busy or self.managed.running
                or self.monitoring or self.automation_running or self.game_transition
                or self.managed_start_pending is not None):
            raise ValidationError('请先停止托管、监控和自动整理，并等待当前操作完成，再切换适配。')
        if any(getattr(self, name, None) is not None for name in
               ('managed_synthesis_wait', 'managed_auction_wait', 'managed_transition', 'managed_stop_request')):
            raise ValidationError('还有操作结果待核验，请先完成原操作，不能切换适配。')
        actions = getattr(self.client, '_actions', None)
        for component in (getattr(actions, '_synthesis', None), getattr(actions, '_auction', None)):
            if component is not None and any(getattr(component, name, None) for name in
                                             ('_pending', '_cleanup_pending', '_uncertain')):
                raise ValidationError('还有原生操作待核验，不能切换适配。')

    def adaptation_start(self, action, identity=None, *, startup=False):
        if action not in ('check', 'switch', 'previous', 'builtin') and not (action == 'startup' and startup):
            raise ValidationError('适配操作无效。')
        if action == 'switch' and not isinstance(identity, str):
            raise ValidationError('请选择适配包。')
        with self.guard:
            if self.closed.is_set() or self.adaptation_phase != 'idle':
                raise ValidationError('适配操作尚未完成。')
            if action != 'check':
                self._adaptation_idle()
                self.busy = True
                self.operation_kind = 'adaptation'
            self.adaptation_phase = 'checking' if action == 'check' else 'switching'
            self.adaptation_error = ''
            task = threading.Thread(target=self._adaptation_work, args=(action, identity, startup), daemon=True,
                                    name='game-adaptation')
            self.adaptation_task = task
            task.start()
        return self.adaptation_state()

    def _adaptation_work(self, action, identity, startup):
        try:
            reader = getattr(self.client, '_reader', None)
            root = reader.memory.path.parent if reader is not None else getattr(self.client, 'adaptation_game_root', None)
            if action == 'check':
                self.adaptations.check(root)
            else:
                if root:
                    self.adaptations.game_root = root
                if action == 'switch':
                    package = self.adaptations.download(identity)
                elif action == 'startup':
                    package = self.adaptations.startup_package(root)
                    if package is None:
                        return
                else:
                    package = self.adaptations.previous if action == 'previous' else None
                    if action == 'previous' and package is None:
                        raise ValidationError('本次运行没有可回退的下载适配包，可恢复内置适配。')
                if package and action != 'startup':
                    package = self.adaptations.verify_game(package)
                with self.guard:
                    if self.closed.is_set():
                        return
                    self._apply_adaptation(package, remember=not startup)
        except Exception as exc:
            with self.guard:
                fallback = ('原适配保持可用。' if self.adaptations.active or self.adaptations.builtin_version else
                            '尚未加载适配，请重新获取后连接游戏。')
                self.adaptation_error = str(exc) if isinstance(exc, (ValueError, ValidationError)) else '无法获取适配数据，请检查网络后重试；' + fallback
        finally:
            with self.guard:
                if action != 'check':
                    self.busy = False
                    self.operation_kind = None
                self.adaptation_phase = 'idle'
                self.managed_start_ready.notify_all()

    def _load_adaptation_resources(self):
        # Parse the whole interface set before committing. Business tables and
        # player rules remain the exact objects loaded from this client build.
        return {name: read_game_json(RESOURCE_ROOT / 'data' / name) for name in DATA_FILES}

    def _apply_adaptation(self, package, *, remember=True):
        """Caller holds guard and owns the busy slot. No game calls are made."""
        if package is None and self.adaptations.builtin_version is None:
            raise ValidationError('此客户端不包含本地适配数据，请从服务器获取匹配的适配包。')
        coordinator = getattr(self, 'auction_coordinator', None)
        trading = getattr(coordinator, 'trading', None)
        operation = getattr(trading, '_operation', None)
        if operation is not None and not operation.acquire(blocking=False):
            raise ValidationError('Steam 操作尚未完成，请稍后切换。')
        old = self.adaptations.active
        try:
            # Close only this service's idle connection. Pending receipts are
            # rejected before reaching this method; no reconnect or write here.
            self.client.close()
            with self.recommendation_guard:
                select_package(package)
                try:
                    self._load_adaptation_resources()
                    self.adaptations.commit(package, remember=remember)
                except Exception:
                    select_package(old)
                    raise
                # A prior connection failure belongs to the old interface set.
                # A successful switch still requires a fresh connection check.
                self.client.compatibility = {'phase': 'idle', 'message': '适配已切换，请重新连接游戏核验。'}
                self.managed_control = {}
                self.managed_capabilities = {}
                self.managed_growth = {'available': False, 'reason': '切换适配后请重新连接游戏。'}
                self.snapshot = None
                self.character = {'available': False, 'reason': '切换适配后请重新连接游戏。', 'equipment': []}
                self.loot_state = None
                self.carriage = {'available': False, 'count': 0, 'items': []}
                self._inventory_projection_cache.clear()
                self._character_projection_cache.clear()
                self.revision += 1
                self.message = '适配已切换，请重新连接游戏；通过只读核验后才可操作。'
        finally:
            if operation is not None:
                operation.release()

    def _adaptation_connect_failed(self):
        if self.adaptations.active is None:
            return
        self.adaptations.failed_ids.add(self.adaptations.active.manifest['id'])
        package = self.adaptations.previous
        if package and package.manifest['id'] in self.adaptations.failed_ids:
            package = None
        if package is None and self.adaptations.builtin_version is None:
            self.client.close()
            self.adaptations.commit(None, remember=False)
            self.adaptation_error = '连接核验未通过，已停用当前适配；请从服务器获取匹配的适配包。'
            return
        try:
            self._apply_adaptation(package)
            self.adaptation_error = '连接核验未通过，已回退上一套适配；请重新连接核验。'
        except Exception:
            self.adaptation_error = '连接核验未通过；未执行游戏操作，请在顶部“游戏适配”中检查或回退适配。'
