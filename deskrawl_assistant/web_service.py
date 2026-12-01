"""Thread-safe application service for the local browser interface."""
from __future__ import annotations
import json
from pathlib import Path
import re
import threading
import time
import traceback
import uuid
from .catalog import load_catalog
from .models import Rule, ValidationError
from .rules import LockPlanner, rules_from_dict, evaluate, DEFAULT_MIN_CONFIDENCE, primary_perfect_rules, selected_group_stats
from .runtime_adapter import RuntimeAdapter, RuntimeReadEvidence, headline_stats
from .affix_pools import editor_pools
from .stat_display import preview_value
from .runtime_client import RuntimeClient
from .native_memory import SnapshotChangedError, GameBusyError
from .loot_monitor import LootState
from .action_log import record
from .paths import RESOURCE_ROOT, rules_file, runtime_dir
from .activity_journal import ActivityJournal, ItemActivityTracker, operation_id
from .experience import ExperienceBook
from .recommendation_book import RecommendationBook
from .automation import DEFAULT_SETTINGS, validate_settings, pressure_candidates, free_slots, storage_targets
from .storage_preferences import SHARED_STORAGE_GROUPS, validate_shared_pages, write_settings_files
from copy import deepcopy
from .version import VERSION
from .managed_service import ManagedServiceMixin
from .item_protection import is_minion_equipment
from .chests import is_chest
from .inventory_categories import inventory_category
from . import features
from .projection_cache import ProjectionCache, inventory_projection_key, without_sample_time

BASE = RESOURCE_ROOT
SLOT_LABELS = {'Weapon':'武器','Helm':'头盔','Chest':'胸甲','Pants':'裤子','Boots':'靴子','Belt':'腰带',
               'Ring':'戒指','Necklace':'项链','Gloves':'手套','Shoulder':'护肩','Back':'披风','Minion':'仆从装备'}
CLASS_LABELS = {'Barbarian':'战士','Mage':'法师','Hunter':'猎人','Monk':'武僧'}


def rows(snapshot):
    return (row for row in all_rows(snapshot) if row.get('is_equipment') is True)


def all_rows(snapshot):
    for key in ('inventory','storage'):
        for row in snapshot.get('containers', {}).get(key, {}).get('slots', []):
            yield row


def item_kind(row):
    if row.get('is_equipment'): return 'equipment', '仆从装备' if is_minion_equipment(row) else '装备'
    if row.get('item_class')=='GemData' or row.get('internal_name','').startswith('Gem'): return 'gem','宝石'
    if is_chest(row): return 'chest','宝箱'
    if row.get('item_class')=='RuneData': return 'rune','符文'
    return 'material','材料 / 其他'


from .auction_service import AuctionServiceMixin
from .manual_auction import ManualAuctionServiceMixin
from .auction_tracking import AuctionTrackingMixin
from .tray_status import TrayStatusMixin
from .adaptation_service import AdaptationServiceMixin


class AssistantService(AdaptationServiceMixin, TrayStatusMixin, AuctionTrackingMixin, ManualAuctionServiceMixin, AuctionServiceMixin, ManagedServiceMixin):
    def __init__(self, client=None, config=None, *, game_lifecycle=None, steam_client_profile=None):
        self.catalog = load_catalog(BASE / 'data/game-catalog.json')
        tables = json.loads((BASE / 'data/game-catalog.json').read_text(encoding='utf-8'))['tables']
        self.item_names = {key:entry for table in ('Equipments','Items') for key,entry in tables[table]['entries'].items()}
        self.ui = json.loads((BASE / 'data/equipment-ui.json').read_text(encoding='utf-8'))
        self.item_ui = json.loads((BASE / 'data/item-ui.json').read_text(encoding='utf-8'))
        self.loot_item_ui = json.loads((BASE / 'data/loot-item-ui.json').read_text(encoding='utf-8'))
        self.pools = json.loads((BASE / 'data/affix-groups-static.json').read_text(encoding='utf-8'))
        self.affix_class_filters = json.loads((BASE / 'data/affix-class-filters.json').read_text(encoding='utf-8'))
        self.adapter = RuntimeAdapter(self.catalog, BASE / 'data/affix-groups-static.json')
        self.client = client or RuntimeClient()
        self.market = None
        self.market_catalog = None
        self.market_catalog_failed = False
        self.market_currency = None
        self.config = Path(config) if config else rules_file()
        self.market_data_dir = self.config.parent if config else runtime_dir()
        self.market_config = self.config.with_name('steam-market.json')
        from .assistant_settings import AssistantSettings
        self.assistant_preferences = AssistantSettings(self.config.with_name('assistant-settings.json'))
        self.native_steam_acceleration = None  # Activated only by the desktop host.
        from .paths import data_root
        self.settings_data_dir = self.config.parent if config else data_root()
        self.market_currency_id = 0
        from .market_currency import valid_currency_id
        try:
            saved = json.loads(self.market_config.read_text(encoding='utf-8-sig'))
            if isinstance(saved, dict) and valid_currency_id(saved.get('currency_id')):
                self.market_currency_id = saved['currency_id']
        except (OSError, ValueError, TypeError):
            pass
        self.journal = ActivityJournal((self.config.parent if config else runtime_dir()) / 'activity.sqlite3')
        self.experience = None
        self.recommendations = None
        if features.REPORTING_ENABLED:
            self.experience = ExperienceBook((self.config.parent if config else runtime_dir()) / 'experience.sqlite3')
            self.recommendations = RecommendationBook((self.config.parent if config else runtime_dir()) / 'recommendations.sqlite3')
        self.recommendation_live = features.reporting_disabled()
        self.recommendation_updated_at = None
        self.recommendation_catalog = None
        self.recommendation_guard = threading.RLock()
        self.activity = ItemActivityTracker(self.journal, self._describe_item)
        self.client.item_events = self._record_item_commit
        self.operation_kind = None
        from .game_lifecycle import GameLifecycle
        self.game_lifecycle = game_lifecycle or GameLifecycle()
        from .steam_client_profile import SteamClientProfile
        self.steam_client_profile = steam_client_profile or SteamClientProfile()
        self.game_transition = False
        self.automation_config = self.config.with_name('automation.json')
        self.automation_settings = deepcopy(DEFAULT_SETTINGS)
        self.automation_running = False
        self.automation_status = '自动整理已暂停。'
        self.automation_config_load_failed = False
        self.pressure_active = False
        self.carriage = {'available':False,'count':0,'items':[]}
        try:
            if self.automation_config.exists():
                self.automation_settings = validate_settings(json.loads(self.automation_config.read_text(encoding='utf-8')),self.item_ui['collectibles'])
        except Exception as exc:
            self.automation_config_load_failed = True
            self.automation_status = '自动整理配置未载入，原文件已保留：'+str(exc)
        self.guard = threading.RLock()
        self.cancelled = threading.Event()
        self.closed = threading.Event()
        self.monitor_wake = threading.Event()
        self.rules = []
        self.config_error = ''
        try:
            if self.config.exists():
                self.rules = rules_from_dict(json.loads(self.config.read_text(encoding='utf-8-sig')), self.catalog)
        except Exception as exc:
            self.config_error = '规则文件未能载入，已保留原文件：'+str(exc)
        self.snapshot = None
        self.character = {'available':False,'reason':'连接游戏后读取当前角色。','equipment':[]}
        self.revision = 0
        self._inventory_projection_cache = ProjectionCache()
        self._character_projection_cache = ProjectionCache()
        self.busy = False
        self.updating = False
        self.monitoring = False
        self.loot_state = None
        self.message = self.config_error or '连接游戏后，背包和仓库会自动读取。'
        self.error = ''
        self.progress = None
        self.history = []
        self.worker = None
        self._init_managed()
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()
        self.recommendation_thread = None
        if features.REPORTING_ENABLED:
            self.recommendation_live = {'available': False, 'reason': '连接游戏后可自动推荐刷图。'}
            self.recommendation_thread = threading.Thread(target=self._recommendation_loop, daemon=True)
            self.recommendation_thread.start()
        from .community_stats import CommunityStats
        self.community = CommunityStats((self.config.parent if config else runtime_dir()) / 'community-stats.sqlite3',
            VERSION, provider=lambda: self.client.connected and not self.closed.is_set(),
            statistics_provider=lambda: self.client.statistics_snapshot())
        self._init_adaptations()
        if config is None:
            self.adaptation_start('startup', startup=True)
            self._start_adaptation_watch()

    def community_status(self):
        return self.community.status()

    def assistant_settings_info(self, desktop=None):
        with self.guard:
            return {**self.assistant_preferences.snapshot(),
                    'data_directory': str(self.settings_data_dir.resolve()),
                    'config_directory': str(self.config.parent.resolve()),
                    'load_error': self.assistant_preferences.load_error,
                    'native_steam_acceleration': (self.native_steam_acceleration.snapshot()
                        if self.native_steam_acceleration is not None else {
                            'status': 'unavailable', 'message': '本机 Steam 加速仅在助手独立窗口中启用。'}),
                    'desktop_supported': desktop is not None,
                    'hotkey': desktop.hotkey_state() if desktop is not None else {
                        'active': False, 'error': '老板键仅在助手独立窗口中可用。'},
                    'tray_error': desktop.tray_error if desktop is not None else '',
                    'close_behavior': 'hide_to_tray'}


    def save_assistant_settings(self, value, desktop=None):
        with self.guard:
            if self.closed.is_set(): raise ValidationError('助手已退出。')
            previous = self.assistant_preferences.acceleration_enabled()
            self.assistant_preferences.save(value,
                apply_hotkey=desktop.apply_hotkey if desktop is not None else None)
            if previous != self.assistant_preferences.acceleration_enabled() and self.market is not None:
                self.market.refresh_failed()
            if self.native_steam_acceleration is not None:
                self.native_steam_acceleration.configure(self.assistant_preferences.acceleration_enabled())
            return self.assistant_settings_info(desktop)

    def enable_native_steam_acceleration(self):
        from .steam_native_acceleration import NativeSteamAcceleration
        with self.guard:
            if self.closed.is_set() or self.native_steam_acceleration is not None: return
            self.native_steam_acceleration = NativeSteamAcceleration()
            self.native_steam_acceleration.configure(self.assistant_preferences.acceleration_enabled())


    def open_assistant_data_directory(self):
        import os
        if os.name != 'nt': raise ValidationError('请在 Windows 助手中打开数据目录。')
        directory = self.settings_data_dir.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        os.startfile(str(directory))
        return {'opened': True}


    def reset_assistant_configuration(self, section, desktop=None):
        if section not in ('equipment_rules', 'automation', 'browser_cache'):
            raise ValidationError('不支持重置此配置。')
        if section == 'browser_cache':
            if desktop is None: raise ValidationError('请在助手独立窗口中清理浏览器缓存。')
            return {'section': section, **desktop.clear_browser_cache()}
        with self.guard:
            if self.closed.is_set() or self.updating:
                raise ValidationError('助手正在退出或更新，暂不能重置配置。')
            if (self.busy or self.monitoring or self.automation_running or self.managed.running
                    or self.operation_kind == 'managed'):
                raise ValidationError('请先暂停监控、自动整理和托管，并等待当前任务结束，再重置配置。')
            if section == 'equipment_rules':
                files = {self.config: {'version': 2, 'rules': []}}
            else:
                from .managed_mode import DEFAULT_SETTINGS as MANAGED_DEFAULTS
                files = {self.automation_config: deepcopy(DEFAULT_SETTINGS),
                         self.managed_config: deepcopy(MANAGED_DEFAULTS)}
            # Back up only the selected, fixed files before changing anything.
            backup = self.config.parent / 'reset-backups' / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
            originals = {path: path.read_bytes() for path in files if path.exists()}
            if originals:
                backup.mkdir(parents=True)
                for path, content in originals.items(): (backup / path.name).write_bytes(content)
            write_settings_files(files)
            if section == 'equipment_rules':
                self.rules = []
                self.config_error = ''
            else:
                self.automation_settings = deepcopy(files[self.automation_config])
                self.managed.settings = deepcopy(files[self.managed_config])
                self.automation_config_load_failed = False
                self.managed_config_load_failed = False
                self.managed_config_error = ''
                self.managed_can_resume = False
                self.pressure_active = False
                self.automation_status = '自动整理已暂停。'
            self.revision += 1
            return {'section': section, 'reset': True,
                    'backup_directory': str(backup.resolve()) if originals else None}


    def market_settings(self):
        from .market_currency import currency_options
        with self.guard:
            return {'currency_id':self.market_currency_id, 'currencies':currency_options()}

    def set_market_currency(self, currency_id):
        from .market_currency import valid_currency_id
        if not valid_currency_id(currency_id):
            raise ValidationError('不支持的市场显示币种。')
        with self.guard:
            if self.closed.is_set(): raise ValidationError('助手已退出。')
            # Save independently of rule/managed drafts. Publish the selection
            # only after the atomic write succeeds, so a failed save cannot
            # relabel quotes in a different currency than the UI indicates.
            self.market_config.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.market_config.with_name(self.market_config.name + '.tmp')
            temporary.write_text(json.dumps({'schema_version':1, 'currency_id':currency_id}), encoding='utf-8')
            temporary.replace(self.market_config)
            self.market_currency_id = currency_id
            return self.market_settings()

    def _market_catalog(self):
        with self.guard:
            if self.market_catalog is None and not self.market_catalog_failed:
                from .steam_market import MarketCatalog
                try:
                    self.market_catalog = MarketCatalog.load(BASE / 'data/steam-market-catalog.json')
                except (OSError, ValueError, TypeError):
                    # A missing display dictionary must never fail inventory
                    # reads or managed mode; unknown items stay unverified.
                    self.market_catalog_failed = True
            return self.market_catalog

    def market_quotes(self, selection_ids):
        if (not isinstance(selection_ids, list) or len(selection_ids) > 128
                or any(not isinstance(value, str) or not 0 < len(value) <= 500 for value in selection_ids)):
            raise ValidationError('市场查询物品无效。')
        wanted = set(selection_ids)
        with self.guard:
            if self.closed.is_set(): raise ValidationError('助手已退出。')
            if not self.client.connected or not self.snapshot:
                return {'items': [], 'currency_id':self.market_currency_id}
            selected = [(row.get('transfer_key') or row.get('instance_id'), deepcopy(row))
                for row in all_rows(self.snapshot)
                if (row.get('transfer_key') or row.get('instance_id')) in wanted]
            if self.market is None:
                from .steam_market import SteamMarketPrices
                catalog = self._market_catalog()
                if catalog is None:
                    return {'items': [], 'currency_id':self.market_currency_id}
                self.market = SteamMarketPrices(catalog,
                    cache_path=self.market_data_dir / 'steam-market-prices.json',
                    transport=self._market_transport())
            market = self.market
            currency_id = self.market_currency_id
            if currency_id and self.market_currency is None:
                from .market_currency import MarketCurrency
                self.market_currency = MarketCurrency(cache_path=self.market_data_dir / 'steam-market-rates.json')
            currency = self.market_currency
        return {'currency_id':currency_id, 'items': [{'selection_id':key, 'quote':
            currency.for_quote(market.for_item(row), currency_id) if currency_id else market.for_item(row)}
            for key,row in selected]}

    def _market_transport(self):
        from .steam_acceleration import SteamMarketTransport
        return SteamMarketTransport(self.assistant_preferences.acceleration_enabled,
            self.market_data_dir / 'steam-community-backoff.json')


    def _item_metadata(self, key):
        # The full drop catalog also includes commodities and mount reins
        # whose localization key differs from their inventory asset name.
        fallback = self.loot_item_ui['items'].get(key, {})
        primary = self.item_ui['items'].get(key, {})
        return {**fallback, **primary, 'icon':primary.get('icon') or fallback.get('icon')}

    def _describe_item(self, key):
        entry = self.item_names.get(key, {})
        meta = self._item_metadata(key)
        name = entry.get('Chinese (Simplified)') or meta.get('name') or entry.get('English') or key
        kind = 'equipment' if key in self.ui['equipment'] else meta.get('kind','material')
        return name, kind

    def log_page(self, **filters):
        return self.journal.page(**filters)

    def loot_preview_page(self):
        """Read the current preview; research files belong to the opt-in monitor."""
        from datetime import datetime, timezone

        def empty(phase, reason, warnings=None):
            return {'available':False, 'phase':phase, 'reason':reason, 'run':None,
                'totals':{'items':0, 'equipment':0, 'gold':0, 'potion_charges':0},
                'waves':[], 'warnings':warnings or []}

        with self.guard:
            if self.closed.is_set() or self.updating:
                value = empty('waiting', '助手正在退出或更新，请稍候。')
            elif not self.client.connected:
                value = empty('waiting', '连接游戏后，每次进入在线关卡自动显示掉落计划。')
            else:
                value = None
        if value is None:
            try:
                value = deepcopy(self.client.loot_preview_snapshot())
                if not value.get('available'):
                    phase = value.get('phase')
                    value = empty(phase if phase in {'waiting','unsupported','unavailable'} else 'unavailable',
                        value.get('reason') or '等待当前在线关卡的完整掉落计划。', value.get('warnings'))
            except Exception:
                value = empty('unavailable', '掉落计划读取暂时中断，稍后自动重试。')
        with self.guard:
            if not self.client.connected or self.closed.is_set() or self.updating:
                value = empty('waiting', '连接游戏后，每次进入在线关卡自动显示掉落计划。')
            rules = list(getattr(self,'rules',[]))
        if value.get('available') and hasattr(self,'adapter'):
            from .loot_preview import decorate_equipment
            for wave in value['waves']:
                for item in wave['items']: decorate_equipment(item,rules,self.adapter,self.catalog)
        value['updated_at'] = datetime.now(timezone.utc).isoformat()
        return value

    def experience_live(self):
        if not features.REPORTING_ENABLED: return features.reporting_disabled()
        if not self.client.connected:
            return {'available': False, 'error': '连接游戏后可读取角色经验；也可手动录入采样。'}
        try:
            return self.client.experience_snapshot()
        except Exception as exc:
            return {'available': False, 'error': '经验读取暂不可用：' + str(exc)}

    def experience_page(self, **filters):
        if not features.REPORTING_ENABLED:
            return dict(features.reporting_disabled(), rows=[], recent=[], active=None)
        payload = self.experience.page(**filters)
        payload['live'] = self.experience_live()
        return payload

    def experience_action(self, action, data):
        features.require_reporting()
        with self.guard:
            if self.closed.is_set():
                raise ValueError('助手已退出。')
            if self.updating:
                raise ValueError('正在更新程序，请稍候。')
            if action == 'sample':
                result = self.experience.add(data)
            elif action == 'delete':
                self.experience.delete(data.get('id'))
                result = {'ok': True}
            elif action == 'start':
                live = self.experience_live()
                data = dict(data)
                if not data.get('profile') and live.get('available'):
                    data['profile'] = live.get('profile') or live.get('character') or ''
                result = self.experience.start(data, live)
            elif action == 'finish':
                result = self.experience.finish(data, self.experience_live() if data.get('xp') is None else None)
            elif action == 'cancel':
                self.experience.cancel()
                return {'ok': True}
            else:
                raise ValueError('经验操作不存在。')
            return result

    def _recommendation_data(self):
        features.require_reporting()
        if self.recommendation_catalog is None:
            from .recommendation import load_recommendation_catalog
            self.recommendation_catalog = load_recommendation_catalog()
        return self.recommendation_catalog

    def _recommendation_difficulties(self):
        catalog = self._recommendation_data()
        return list(catalog.get('difficulties', {'Normal': {}}))

    def _observe_recommendation(self):
        if not features.REPORTING_ENABLED: return features.reporting_disabled()
        from datetime import datetime, timezone
        with self.recommendation_guard:
            if not self.client.connected or not hasattr(self.client, 'recommendation_snapshot'):
                value = {'available': False, 'reason': '连接游戏后可自动推荐刷图。'}
                self.recommendations.invalidate()
            else:
                try:
                    value = self.client.recommendation_snapshot()
                    if value.get('available'):
                        from .recommendation import profile_effective_combat
                        profile = value.get('profile') or {}
                        profile['combat'] = profile_effective_combat(profile, self._recommendation_data())
                        profile['combat']['xp_gain_multiplier'] = profile.get('xp_gain_multiplier')
                        value['profile'] = profile
                        run = value.get('run') or {}
                        stage = next((m for m in self._recommendation_data()['maps'] if m['map_id']==run.get('map_id')), None)
                        if stage:
                            run['family'] = stage['family']
                            from .recommendation import estimate_run
                            summary = {'normal_health':run.get('planned_normal_health',0), 'boss_health':run.get('planned_boss_health',0),
                                'normal_waves':run.get('normal_waves',max(0,stage['waves']-int(stage['boss']))),
                                'boss_waves':run.get('boss_waves',int(stage['boss'])), 'waves':run.get('wave_count',stage['waves'])}
                            estimated = estimate_run(profile, summary, self._recommendation_data())
                            if estimated.get('available'):
                                for field in ('normal_fixed_seconds','boss_fixed_seconds','fixed_seconds'):
                                    run[field] = estimated[field]
                            value['run'] = run
                    experience = self.experience_live()
                    self.recommendations.observe(value, experience)
                except Exception as exc:
                    value = {'available': False, 'reason': '角色读取暂不可用：' + str(exc)}
                    self.recommendations.invalidate('读取暂时中断，等待下一轮完整刷图。')
            self.recommendation_live = value
            self.recommendation_updated_at = datetime.now(timezone.utc).isoformat()
            return value

    def _recommendation_loop(self):
        if not features.REPORTING_ENABLED: return
        while not self.closed.wait(0.75):
            if self.client.connected and hasattr(self.client, 'recommendation_snapshot'):
                self._observe_recommendation()
            else:
                with self.recommendation_guard:
                    self.recommendation_live = {'available': False, 'reason': '连接游戏后可自动推荐刷图。'}
                    self.recommendations.invalidate()

    def recommendation_page(self):
        if not features.REPORTING_ENABLED:
            return dict(features.reporting_disabled(), rows=[], best=None)
        from .recommendation import recommend_maps
        from datetime import datetime, timezone
        with self.recommendation_guard:
            value = deepcopy(self.recommendation_live)
            settings = self.recommendations.settings(self._recommendation_difficulties())
            profile = value.get('profile') or {}
            calibration = self.recommendations.calibration(profile)
            payload = recommend_maps(profile, self._recommendation_data(), calibration, settings) if value.get('available') else {
                'available': False, 'rows': [], 'best': None, 'reason': value.get('reason') or '角色数据尚不可读取。'}
            run = value.get('run') or {}
            current = {k:run.get(k) for k in ('map_id','stage','planned_xp','phase','difficulty','xp_source')}
            if run.get('map_id'):
                current['stage'] = next((m['stage'] for m in self._recommendation_data()['maps'] if m['map_id']==run['map_id']), run.get('stage') or run['map_id'])
                current['phase'] = {'normal':'普通波','boss':'Boss 波','idle':'准备中'}.get(run.get('phase'), run.get('phase'))
            payload.update(settings=settings, minutes=settings['minutes'], difficulty=settings['difficulty'],
                character={'level':profile.get('level'), 'name':profile.get('label') or profile.get('character'), 'class':profile.get('class')},
                current=current if run.get('map_id') else None,
                calibration={k:v for k,v in calibration.items() if k!='runs'},
                updated_at=self.recommendation_updated_at or datetime.now(timezone.utc).isoformat(),
                error=payload.get('reason') if not payload.get('available') else None,
                difficulty_options=[{'value':'current','label':'跟随当前图'}] + [
                    {'value':d.get('value', d.get('id')),'label':d['label']}
                    for d in self._recommendation_data().get('difficulty_options', [])])
            payload['warnings'] = list(dict.fromkeys(payload.get('warnings', []) + value.get('warnings', [])))
            return payload

    def recommendation_settings(self, data):
        features.require_reporting()
        with self.recommendation_guard:
            if self.closed.is_set():
                raise ValueError('助手已退出。')
            value = data.get('settings', data)
            return {'settings':self.recommendations.save_settings(value, self._recommendation_difficulties())}

    def recommendation_reset(self):
        features.require_reporting()
        with self.recommendation_guard:
            self.recommendations.reset((self.recommendation_live.get('profile') or {}))
            return {'ok':True}

    def _record_item_commit(self, event, result):
        if result.get('journal_recorded'): return
        movements = result.get('movements', [])
        if not movements: return
        op = result.setdefault('operation_id', operation_id())
        entries = []
        for index, movement in enumerate(movements):
            name, kind = self._describe_item(movement['name'])
            label = '从马车收取' if event == 'carriage_collected' else '转移物品'
            if movement.get('merged'): label += '（合并堆叠）'
            entries.append(dict(category='transfer',event=event,message=label+'：'+name,
                item_key=movement['name'],item_name=name,item_kind=kind,quantity=movement['count'],
                source=movement['source'],destination=movement['destination'],event_key=op+':'+str(index),
                context={'operation_id':op,'automatic':self.operation_kind=='monitor',
                         'merged':movement.get('merged',False),'identity':movement.get('identity','')}))
        self.journal.append_many(entries)
        self.activity.apply_movements(movements)
        result['journal_recorded'] = True

    def _record_transfer_failure(self, row, target, error, *, carriage=False, automatic=False):
        key = row.get('internal_name') or row.get('name_key') or '未知物品'
        name, kind = self._describe_item(key)
        self.journal.append('error','item_transfer_failed','物品转移未完成核验：'+name+' · '+str(error),
            item_key=key,item_name=name,item_kind=kind,quantity=row.get('count',1),
            source={'container':'carriage' if carriage else row.get('container'),'slot_index':row.get('slot_index'),
                    'count_before':row.get('count',1)},destination={'container':target},
            context={'automatic':automatic,'error':str(error),'quantity_requested':True})

    def catalog_payload(self):
        from .synthesis import rune_quality
        pools, class_pools = editor_pools(self.pools['slotPools'], self.affix_class_filters)
        localized = json.loads((BASE / 'data/game-catalog.json').read_text(encoding='utf-8'))['tables']['Equipments']['entries']
        equipment = []
        for key, item in self.ui['equipment'].items():
            entry = self.catalog.equipment[key]
            desc = localized.get(key+'.Desc', {})
            effect_description = self.loot_item_ui['items'].get(key, {}).get('description')
            equipment.append({'key':key, 'name':entry.label,'en':entry.en,'legendary':key.startswith('Legendary'),
                'description':re.sub(r'<[^>]+>', '', effect_description or desc.get('Chinese (Simplified)') or desc.get('English') or ''),
                **{k:item[k] for k in ('slot','slot_value','class_mask','icon')},
                'slot_label':SLOT_LABELS.get(item['slot'], item['slot'])})
        collectibles = []
        for key, item in self.item_ui['collectibles'].items():
            entry = dict(item)
            if entry.get('kind') == 'rune':
                details = self.loot_item_ui['items'].get(key, {})
                entry.update(icon=details.get('icon'), rarity=details.get('rarity'),
                    quality=rune_quality(dict(details, internal_name=key)))
            collectibles.append(entry)
        return {'equipment':equipment,'stats':[{'key':k,'name':e.label,'en':e.en} for k,e in self.catalog.stats.items()],
            'classes':[{'key':k,'name':v,'value':self.ui['enums']['HeroClass'][k]} for k,v in CLASS_LABELS.items()],
            'slots':[{'key':k,'name':v} for k,v in SLOT_LABELS.items()],
            'pools':pools, 'class_pools':class_pools,
            'headline_stats':{p['slot']:sorted(headline_stats(p['slot'])) for p in self.pools['slotPools']},
            'collectibles':collectibles, 'auction_items':self._auction_catalog_payload()}

    def _persist(self, rules):
        if self.config_error:
            raise ValidationError(self.config_error)
        self.config.parent.mkdir(parents=True, exist_ok=True)
        versions = {r.schema_version for r in rules}
        payload = {'version':next(iter(versions)) if len(versions)==1 else 2, 'rules':[r.to_dict() for r in rules]}
        # A mixed legacy/count file is represented as the supported bare list.
        if len(versions)>1: payload = payload['rules']
        temp = self.config.with_suffix('.json.tmp')
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
        temp.replace(self.config)
        self.rules = rules
        self.revision += 1

    def export_rules(self):
        rules = self._rules()
        self.journal.append('settings','rules_exported',f'导出 {len(rules)} 个词条组合。')
        versions = {r.schema_version for r in rules}
        if len(versions)>1: return [r.to_dict() for r in rules]
        return {'version':next(iter(versions)) if versions else 2,'rules':[r.to_dict() for r in rules]}

    def save_rule(self, raw):
        with self.guard:
            raw = dict(raw)
            raw['id'] = raw.get('id') or uuid.uuid4().hex
            rule = Rule.from_dict(raw, self.catalog)
            if len(rule.name)>80: raise ValidationError('组合名称最多 80 个字符。')
            if len(rule.equipment_keys)!=1 or not rule.is_count_rule:
                raise ValidationError('每条配置需对应一件装备，并设置随机词条或主副词条数量条件。')
            if any(g.operator!='>=' for g in rule.groups.values()):
                raise ValidationError('界面使用“至少 n 类（≥n）”。')
            item = self.ui['equipment'][rule.equipment_keys[0]]
            pool = next(p for p in self.pools['slotPools'] if p['slot']==item['slot'])
            if 'random' in rule.groups:
                if item['slot'] != 'Minion':
                    raise ValidationError('只有仆从装备使用单组随机词条筛选。')
                if rule.groups['random'].count > 3:
                    raise ValidationError('传说仆从装备只有 3 条随机词条，命中数量最多为 3。')
            for name, group in rule.groups.items():
                if set(group.selected_stats) & headline_stats(item['slot']):
                    raise ValidationError('基础护甲、武器伤害和武器速度不属于随机主副词条，不能参与筛选。')
                candidates = set(pool['primary']) | set(pool['secondary']) if name == 'random' else set(pool[name])
                if set(group.selected_stats)-candidates:
                    raise ValidationError('所选词条不属于这件装备的'+('随机词条' if name=='random' else '主词条' if name=='primary' else '副词条')+'池。')
            updated = [rule if r.id==rule.id else r for r in self.rules]
            if not any(r.id==rule.id for r in self.rules): updated.append(rule)
            self._persist(updated)
            self.journal.append('settings','rule_saved','保存词条组合：'+rule.name,
                item_key=rule.equipment_keys[0],item_name=self._describe_item(rule.equipment_keys[0])[0],
                context={'rule':rule.to_dict()})
            return rule.to_dict()

    def delete_rule(self, rule_id):
        return self.delete_rules([rule_id])

    def delete_rules(self, rule_ids, equipment_key=None):
        with self.guard:
            if (not isinstance(rule_ids,list) or not rule_ids or
                    any(not isinstance(i,str) or not i for i in rule_ids) or len(set(rule_ids))!=len(rule_ids)):
                raise ValidationError('请选择要删除的组合，每个组合只能选择一次。')
            deleted = [r for r in self.rules if r.id in rule_ids]
            if len(deleted)!=len(rule_ids): raise ValidationError('部分组合已经不存在，请刷新后重试。')
            if equipment_key is not None and any(equipment_key not in r.equipment_keys for r in deleted):
                raise ValidationError('所选组合不属于当前装备。')
            # An imported legacy rule may be shared by several pieces of gear.
            # A scoped deletion removes only this equipment's association.
            updated=[]
            for rule in self.rules:
                if rule.id not in rule_ids: updated.append(rule)
                elif equipment_key is not None and len(rule.equipment_keys)>1:
                    updated.append(Rule.from_dict({**rule.to_dict(),
                        'equipment_keys':[k for k in rule.equipment_keys if k!=equipment_key]},self.catalog))
            self._persist(updated)
            key=equipment_key or deleted[0].equipment_keys[0]
            self.journal.append('settings','rule_deleted' if len(deleted)==1 else 'rules_deleted',
                '删除词条组合：'+deleted[0].name if len(deleted)==1 else f'删除 {len(deleted)} 个词条组合。',
                item_key=key,item_name=self._describe_item(key)[0],
                context={'rule':deleted[0].to_dict()} if len(deleted)==1 else {'rules':[r.to_dict() for r in deleted]})
            return len(deleted)

    def import_rules(self, payload, enabled=False):
        with self.guard:
            if not isinstance(enabled,bool): raise ValidationError('导入后启用选项必须为开启或关闭。')
            imported = rules_from_dict(payload, self.catalog)
            added = [Rule.from_dict({**r.to_dict(),'id':uuid.uuid4().hex,'enabled':enabled}, self.catalog) for r in imported]
            self._persist(self.rules+added)
            self.journal.append('settings','rules_imported',f'导入 {len(added)} 个词条组合，'+('已启用。' if enabled else '已停用。'),
                context={'enabled':enabled,'rules':[r.to_dict() for r in added]})
            return len(added)

    @staticmethod
    def _combination_signature(rule):
        data=rule.to_dict()
        for key in ('id','equipment_keys'): data.pop(key)
        for group in data.get('groups',{}).values(): group['selected_stats'].sort()
        if 'conditions' in data:
            data['conditions'].sort(key=lambda c:json.dumps(c,sort_keys=True))
        return json.dumps(data,sort_keys=True,ensure_ascii=False)

    def copy_rules(self, source_key, target_key, rule_ids=None, replace_existing=False, expected_target_ids=None):
        with self.guard:
            if not isinstance(replace_existing,bool): raise ValidationError('复制方式无效。')
            if not isinstance(source_key,str) or not isinstance(target_key,str): raise ValidationError('请选择来源和目标装备。')
            source=self.ui['equipment'].get(source_key);target=self.ui['equipment'].get(target_key)
            if not source or not target: raise ValidationError('来源或目标装备不存在。')
            if source_key==target_key: raise ValidationError('请选择另一件同类装备。')
            if source['slot']!=target['slot']: raise ValidationError('只能复制到相同部位的装备。')
            candidates=[r for r in self.rules if source_key in r.equipment_keys]
            if rule_ids is not None:
                if (not isinstance(rule_ids,list) or not rule_ids or any(not isinstance(i,str) for i in rule_ids)
                        or len(set(rule_ids))!=len(rule_ids)):
                    raise ValidationError('请选择有效的来源组合。')
                candidates=[r for r in candidates if r.id in rule_ids]
                if len(candidates)!=len(rule_ids): raise ValidationError('来源组合已变化，请刷新后重试。')
            if not candidates: raise ValidationError('来源装备还没有保存的组合。')
            target_rules=[r for r in self.rules if target_key in r.equipment_keys]
            if replace_existing and expected_target_ids is not None:
                if (not isinstance(expected_target_ids,list) or any(not isinstance(i,str) for i in expected_target_ids)
                        or set(expected_target_ids)!={r.id for r in target_rules}
                        or len(set(expected_target_ids))!=len(expected_target_ids)):
                    raise ValidationError('目标装备的组合已变化，请重新打开复制窗口。')
            kept=[]
            for rule in self.rules:
                if not replace_existing or target_key not in rule.equipment_keys: kept.append(rule)
                elif len(rule.equipment_keys)>1:
                    kept.append(Rule.from_dict({**rule.to_dict(),
                        'equipment_keys':[k for k in rule.equipment_keys if k!=target_key]},self.catalog))
            signatures={self._combination_signature(r) for r in target_rules} if not replace_existing else set()
            added=[];skipped=0
            for rule in candidates:
                copied=Rule.from_dict({**rule.to_dict(),'id':uuid.uuid4().hex,'equipment_keys':[target_key]},self.catalog)
                signature=self._combination_signature(copied)
                if signature in signatures: skipped+=1;continue
                signatures.add(signature);added.append(copied)
            if added or replace_existing: self._persist(kept+added)
            self.journal.append('settings','rules_copied',f'复制 {len(added)} 个组合到 '+self._describe_item(target_key)[0]+'。',
                item_key=target_key,item_name=self._describe_item(target_key)[0],
                context={'source_key':source_key,'target_key':target_key,'replace_existing':replace_existing,
                    'replaced':len(target_rules) if replace_existing else 0,'skipped':skipped,'rules':[r.to_dict() for r in added]})
            return {'copied':len(added),'skipped':skipped,'replaced':len(target_rules) if replace_existing else 0,
                'target_key':target_key}

    def _rules(self):
        with self.guard: return list(self.rules)

    def _publish(self, snapshot, *, refresh_character=True):
        carriage = None
        if snapshot and hasattr(self.client,'carriage_snapshot'):
            try: carriage = self.client.carriage_snapshot()
            except Exception as exc: carriage = {'available':False,'complete':False,'count':0,'items':[],'reason':str(exc)}
        if snapshot: self.activity.observe(snapshot,carriage)
        character = {'available':False,'reason':'连接游戏后读取当前角色。','equipment':[]}
        if snapshot and not refresh_character:
            with self.guard: character = deepcopy(self.character)
        elif snapshot and hasattr(self.client, 'character_snapshot'):
            try:
                character = self.client.character_snapshot()
                if character.get('available') and character.get('session') != snapshot.get('bridge_session'):
                    character = {'available':False,'reason':'角色连接已变化，等待下一次读取。','equipment':[]}
            except Exception as exc:
                character = {'available':False,'reason':'角色读取暂不可用：'+str(exc),'equipment':[]}
        if snapshot and character.get('available') and character.get('session') != snapshot.get('bridge_session'):
            character = {'available':False,'reason':'角色连接已变化，等待下一次读取。','equipment':[]}
        trade_context = {}
        if snapshot and character.get('available') and hasattr(self.client, 'steam_identity_snapshot'):
            try:
                identity = self.client.steam_identity_snapshot()
                if (identity.get('available') is True and identity.get('steamid_verified') is True
                        and identity.get('session') == snapshot.get('bridge_session')
                        and identity.get('character_id') == character.get('character_id')):
                    trade_context = {**identity, 'read_at': time.monotonic()}
                    previous = getattr(self, 'pending_trade_context', {})
                    if (previous.get('steamid') == identity.get('steamid')
                            and previous.get('session') == identity.get('session')
                            and time.monotonic() - previous.get('native_read_at', 0) < 5):
                        trade_context.update(native=previous.get('native', {}),
                                             native_read_at=previous.get('native_read_at', 0))
                    elif hasattr(self.client, 'auction_state'):
                        trade_context.update(native=self.client.auction_state(), native_read_at=time.monotonic())
            except Exception:
                # Preserve only this account's previously verified native
                # observations; their own age still marks them unverified.
                previous = getattr(self, 'pending_trade_context', {})
                if (trade_context and previous.get('steamid') == trade_context.get('steamid')
                        and previous.get('session') == trade_context.get('session')):
                    trade_context.update(native=previous.get('native', {}),
                                         native_read_at=previous.get('native_read_at', 0))
        previous = getattr(self, 'pending_trade_context', {})
        if (not trade_context and snapshot and character.get('available') is True
                and previous.get('session') == snapshot.get('bridge_session')
                and previous.get('character_id') == character.get('character_id')):
            trade_context = {**previous, 'identity_fresh': False}
        with self.guard:
            self.snapshot = snapshot
            self.character = character
            self.pending_trade_context = trade_context
            if carriage is not None: self.carriage = carriage
            self.revision += 1
        if trade_context:
            from .auction_tracking import observe_candidates
            observe_candidates(self, all_rows(snapshot), snapshot.get('complete') is True,
                               session=trade_context['session'], character_id=trade_context['character_id'])

    def _equipment_facts(self, row):
        effects = self.loot_item_ui['items'].get(row.get('name_key') or row.get('internal_name'), {})
        rarity = row.get('rarity', row.get('base_rarity'))
        tags = [label for key,label in (('is_ancient','远古'),('is_black_mist','黑雾')) if row.get(key) is True]
        if rarity == 4: tags.append('神圣')
        category = 2 if row.get('equip_slot') == 1 else 1 if row.get('equip_slot') in (7,8) else 0
        gems = []
        for key in row.get('socketed_gems') or []:
            if not key: continue
            meta = self.item_ui['items'].get(key,{})
            groups = meta.get('effect_groups',[])
            gems.append({'key':key,'name':self._describe_item(key)[0],'icon':meta.get('icon'),
                'rarity':self.loot_item_ui['items'].get(key,{}).get('rarity'),
                'effects':groups[category] if len(groups)==3 else None})
        return {'rarity':rarity,'rarity_label':{0:'普通',1:'优秀',2:'稀有',3:'传说',4:'神圣',5:'符文套装'}.get(rarity,'未知'),
            'effect_groups':deepcopy(effects.get('effect_groups', [])),
            'is_ancient':row.get('is_ancient'),'is_black_mist':row.get('is_black_mist'),
            'is_divine':rarity==4,'tags':tags,'sockets':row.get('socket_count'),
            'gems':gems,'gems_known':'socketed_gems' in row,'occupied_sockets':len(gems)}

    def _character_payload(self, character):
        from .character import attribute_text, attack_speed, SLOT_LABELS, PREVIEW_NOTE
        if not character.get('available'): return deepcopy(character)
        stats = character['stats']
        payload = {k:deepcopy(character.get(k)) for k in ('available','name','level','max_level','class_mask','primary',
            'health','health_max','attack','warnings','captured_at','character_id','comparison_distance')}
        payload['preview_note'] = PREVIEW_NOTE
        payload['attack_speed'] = round(attack_speed(stats),3)
        payload['attributes'] = [{'stat':n,'key':'Stats.'+self.adapter.stat_names[n],
            'name':self.catalog.stats['Stats.'+self.adapter.stat_names[n]].label,
            'value':stats[n],'display_value':attribute_text(n, stats[n])} for n in range(67)
            if 'Stats.'+self.adapter.stat_names[n] in self.catalog.stats]
        payload['equipment'] = []
        evidence = RuntimeReadEvidence(enum_values_verified=True,native_affixes_verified=True,
            provenance_verified=True,identity_verified=True,modifiers_complete=True,
            slot_verified=True,snapshot_consistent=True)
        for row in character['equipment']:
            key=row.get('name_key');meta=self.ui['equipment'].get(key,{})
            adapted=self.adapter.adapt_item(row,snapshot_token=character['captured_at'],session_id=character['session'],evidence=evidence)
            groups={'base':[],'primary':[],'secondary':[],'random':[],'unknown':[]}
            for mod in adapted.display_modifiers:
                groups[mod.group].append({'key':mod.stat_key,'name':self.catalog.stats[mod.stat_key].label if mod.stat_key in self.catalog.stats else mod.stat_key,
                    **preview_value(mod,row),'matched':False,'matched_rules':[]})
            payload['equipment'].append({'selection_id':'equipped:'+row['item_uid'],'is_equipment':True,
                'name_key':key,'name':self._describe_item(row['internal_name'])[0],
                'icon':meta.get('icon'),'slot':meta.get('slot'),'slot_label':SLOT_LABELS[row['equipped_slot']],
                'equipped_slot':row['equipped_slot'],'class_mask':row.get('class_mask',meta.get('class_mask',0)),
                'container':'equipped','level':row.get('item_level'),'upgrade':row.get('upgrade_level'),
                'groups':groups,**self._equipment_facts(row),'reasons':[],'movable':False})
        return payload

    def state(self, *, rules_override=None):
        with self.guard:
            if self.snapshot and not self.client.connected and not self.busy:
                self.snapshot = None
                self.character = {'available':False,'reason':'游戏已退出，请重新连接。','equipment':[]}
                self.monitoring = False
                self.automation_running = False
                self.stop_managed(reason='游戏已退出，托管已停止。')
                self.carriage = {'available':False,'count':0,'items':[]}
                self.loot_state = None
                self.message = '游戏已退出，请重新启动游戏并连接。'
            snap = self.snapshot
            character = deepcopy(self.character)
            rules = list(self.rules if rules_override is None else rules_override)
            result = {'connected':self.client.connected,'pid':self.client.pid,'busy':self.busy or self.updating,
                'monitoring':self.monitoring,'message':self.message,'error':self.error,'progress':self.progress,
                'revision':self.revision,'rules':[r.to_dict() for r in rules], 'config_error':self.config_error,
                'history':list(self.history), 'items':[], 'counts':{}, 'complete':bool(snap and snap.get('complete')),
                'captured_at':snap.get('captured_at') if snap else None,
                'transfer':snap.get('transfer',{'available':False}) if snap else {'available':False}}
            result['automation'] = {'settings':deepcopy(self.automation_settings),'running':self.automation_running,
                'status':self.automation_status,'carriage':self._carriage_payload()}
            result['app_version'] = VERSION
            result['compatibility'] = dict(getattr(self.client,'compatibility',{'phase':'idle','message':'连接时自动检测游戏兼容性'}))
            result['adaptation'] = self.adaptation_notice()
            result['managed'] = {'running':self.managed.running,'phase':self.managed.phase,'status':self.managed.status}
            result['manual_auction_availability'] = self.manual_auction_availability()
        # Projection work must not hold the service lock. Native operations
        # still read and validate fresh identities, slots and receipts.
        result['character'] = self._character_projection_cache.get(
            without_sample_time(character), lambda: self._character_payload(character))
        if 'captured_at' in character:
            result['character']['captured_at'] = character['captured_at']
        result['game'] = (self.game_lifecycle.state(known_running_pid=result['pid'] if result['connected'] else None)
                          if hasattr(self,'game_lifecycle') else {})
        result['steam_client'] = (self.steam_client_profile.state() if hasattr(self,'steam_client_profile')
                                  else {'status':'unknown','nickname':'','avatar_url':''})
        if not snap:
            self._inventory_projection_cache.clear()
            return result
        market_catalog = self._market_catalog()
        cache_key = inventory_projection_key(snap, character, rules,
            (id(self.catalog), id(self.adapter), id(self.ui), id(self.item_ui),
             id(self.loot_item_ui), id(market_catalog)))
        result.update(self._inventory_projection_cache.get(cache_key,
            lambda: self._inventory_projection(snap, character, rules, market_catalog)))
        return result

    def _inventory_projection(self, snap, character, rules, market_catalog):
        result = {'items': [], 'counts': {}, 'complete': bool(snap.get('complete')),
                  'transfer': snap.get('transfer', {'available': False})}
        adapted = self.adapter.adapt_snapshot(snap)
        observations = {(i.container,i.index):i for i in adapted.items}
        planner = LockPlanner(self.catalog)
        for row in all_rows(snap):
            key = row.get('name_key')
            kind, kind_label = item_kind(row)
            entry = self.catalog.equipment.get(key)
            meta = self.ui['equipment'].get(key, {}) if kind=='equipment' else self._item_metadata(row.get('internal_name'))
            facts = self._equipment_facts(row) if kind=='equipment' else inventory_category(row,kind,meta)
            kind_label = facts.get('kind_label',kind_label)
            adapted_item = observations.get((row.get('container'),row.get('slot_index')))
            observation = adapted_item.observation if adapted_item else None
            groups = {'base':[],'primary':[],'secondary':[],'random':[],'unknown':[]}
            match = False
            reasons = []
            matched_combinations = []
            primary_perfect = []
            if observation:
                item_rules = [r for r in rules if r.enabled and key in r.equipment_keys]
                evaluations = [evaluate(r,observation,self.catalog) for r in item_rules]
                for modifier in adapted_item.display_modifiers:
                    stat, group = modifier.stat_key, modifier.group
                    hit_rules = []
                    if (group in ('primary','secondary','random') and observation.name_confidence >= DEFAULT_MIN_CONFIDENCE
                            and observation.groups_complete.get(group) and modifier.confidence >= DEFAULT_MIN_CONFIDENCE
                            and modifier.group_confidence >= DEFAULT_MIN_CONFIDENCE):
                        hit_rules = [r.name for r in item_rules if stat in selected_group_stats(r, group)]
                    groups[group].append({'key':stat,'name':self.catalog.stats[stat].label if stat in self.catalog.stats else stat,
                        **preview_value(modifier, row), 'matched':bool(hit_rules), 'matched_rules':list(dict.fromkeys(hit_rules))})
                match = any(e.status=='match' for e in evaluations)
                matched_combinations = [r.name for r,e in zip(item_rules,evaluations) if e.status=='match']
                primary_perfect = [r.name for r in primary_perfect_rules(observation,item_rules,self.catalog)]
                decision = planner.plan(observation,rules)
                if evaluations:
                    reasons = [r.name+' · '+reason for r,e in zip(item_rules,evaluations) for reason in e.reasons]
                else: reasons = ['尚未启用这件装备的筛选规则']
                review = decision.action=='review'
            else: review = row.get('is_equipment') is True
            selection_id = row.get('transfer_key') or row.get('instance_id')
            movable = bool(result['complete'] and result['transfer'].get('available') and row.get('transfer_key') and not row.get('issues'))
            if row.get('container')=='storage' and row.get('slot_index') not in result['transfer'].get('storage_indices',[]):
                movable = False
            result['items'].append({'item_uid':row.get('item_uid'),'instance_id':row.get('instance_id'), 'name_key':key,
                'selection_id':selection_id,'movable':movable,'is_equipment':row.get('is_equipment') is True,
                'market_eligible':bool(market_catalog and market_catalog.resolve(row)[0]),
                'kind':kind,'kind_label':kind_label,'count':row.get('count',1),
                'max_stack':row.get('max_stack'),
                'internal_name':row.get('internal_name'),'effect_groups':meta.get('effect_groups',[]),'effect_note':meta.get('effect_note',''),
                'name':entry.label if entry else self._describe_item(row.get('internal_name','未识别物品'))[0],
                'container':row.get('container'),'slot_index':row.get('slot_index'),
                'locked':row.get('locked'),'level':row.get('item_level'),'upgrade':row.get('upgrade_level'),
                **facts,
                'icon':meta.get('icon'),'slot':meta.get('slot'),'slot_label':SLOT_LABELS.get(meta.get('slot'), '未知部位') if kind=='equipment' else kind_label,
                'is_minion_equipment': is_minion_equipment(row),
                'class_mask':meta.get('class_mask',0),'groups':groups,'matches':match,'matched_combinations':matched_combinations,
                'review':review,'reasons':reasons,'primary_perfect':bool(primary_perfect),
                'primary_perfect_combinations':primary_perfect})
            if kind=='equipment':
                from .character import preview
                result['items'][-1]['power'] = preview(row,character,self.item_ui)
        for container in ('inventory','storage'):
            values = [i for i in result['items'] if i['container']==container]
            result['counts'][container] = {'equipment':sum(i['is_equipment'] for i in values),
                'minion_equipment':sum(i['is_minion_equipment'] for i in values),
                'locked':sum(i['is_equipment'] and i['locked'] is True for i in values),
                'matches':sum(i['matches'] and i['locked'] is False for i in values),
                'occupied':snap['containers'].get(container,{}).get('occupied_count',0),
                'capacity':snap['containers'].get(container,{}).get('slot_count',0)}
        result['issues'] = snap.get('issues', [])
        # The caller uses the current snapshot's envelope, not cached metadata.
        del result['complete'], result['transfer']
        return result

    def start(self, kind, payload=None):
        payload = payload or {}
        with self.guard:
            if self.closed.is_set(): raise ValidationError('助手已退出，请重新启动。')
            if self.updating: raise ValidationError('正在更新程序，请稍候。')
            if self.game_actions_blocked():
                raise ValidationError('游戏正在启动或退出，请稍候。')
            if self.busy or self.managed_start_pending is not None:
                raise ValidationError('当前操作尚未完成，请稍候或停止操作。')
            if self.managed.running: raise ValidationError('请先暂停托管，再执行手动背包操作。')
            if kind not in ('connect','disconnect','read','lock_selected','lock_rules','unlock_all','move_items','auction_refresh'):
                raise ValidationError('不支持的操作。')
            if kind!='connect' and not self.client.connected: raise ValidationError('请先连接游戏。')
            if kind=='auction_refresh':
                availability = self.manual_auction_availability()
                if not availability['available']:
                    raise ValidationError(availability['reason'])
            if kind in ('disconnect','unlock_all'):
                self.monitoring = False
                self.automation_running = False
                self.loot_state = None
            if kind=='lock_rules' and not any(r.enabled for r in self.rules):
                raise ValidationError('请先保存并启用至少一条筛选规则。')
            scope = payload.get('scope','all')
            if scope not in ('all','inventory','storage'): raise ValidationError('操作范围无效。')
            if kind=='lock_selected':
                selection = payload.get('items', [])
                if not isinstance(selection,list) or not 1<=len(selection)<=2048:
                    raise ValidationError('请先勾选要锁定的装备。')
                if any(not isinstance(i,dict) or not all(isinstance(i.get(k),str) and i[k] for k in ('item_uid','instance_id','name_key')) for i in selection):
                    raise ValidationError('所选装备身份不完整，请刷新清单。')
            if kind=='move_items':
                target = payload.get('target')
                selection = payload.get('items')
                if target not in ('inventory','storage'):
                    raise ValidationError('物品移动方向无效。')
                if not isinstance(selection,list) or not 1<=len(selection)<=460 or any(not isinstance(k,str) or not k for k in selection) or len(set(selection))!=len(selection):
                    raise ValidationError('请勾选要移动的物品；每次最多 460 组。')
                if not self.snapshot or not self.snapshot.get('complete') or not self.snapshot.get('transfer',{}).get('available'):
                    raise ValidationError('移动条件尚未核验，请刷新物品清单。')
                source = 'storage' if target=='inventory' else 'inventory'
                current = {r.get('transfer_key'):r for r in all_rows(self.snapshot) if r.get('container')==source}
                if any(k not in current for k in selection):
                    raise ValidationError('所选物品已变化或不属于来源容器，请刷新后重新选择。')
                # Resolve browser tokens only against the trusted server snapshot.
                payload = {'target':target,'expected':[dict(current[k]) for k in selection]}
            self.busy = True
            self.operation_kind = kind
            self.error = ''
            self.progress = None
            self.cancelled.clear()
            self.message = {'connect':'正在连接游戏…','disconnect':'正在断开连接…','read':'正在刷新装备…',
                'lock_selected':'正在锁定所选装备…','lock_rules':'正在按规则锁定装备…','unlock_all':'正在解锁装备，监控已暂停…','move_items':'正在核验物品和目标空格…',
                'auction_refresh':'正在刷新拍卖行当前列表…'}[kind]
            self.worker = threading.Thread(target=self._work, args=(kind,payload), daemon=True)
            self.worker.start()

    def _work(self, kind, payload):
        with self.guard: self.operation_kind = kind
        try:
            if kind not in ('observe','monitor','managed'): record('web_operation_started', kind=kind)
            if kind not in ('observe','monitor','managed'):
                self.journal.append('system','operation_started',{
                    'connect':'连接游戏','disconnect':'断开游戏','read':'刷新物品清单',
                    'lock_selected':'锁定所选装备','lock_rules':'按规则锁定装备','unlock_all':'全部解锁装备',
                    'move_items':'移动所选物品','auction_refresh':'刷新拍卖行当前列表'}[kind]+'：开始',context={'operation':kind,'scope':payload.get('scope','all')})
            if kind=='connect':
                self.client.connect()
                self.activity.reset()
                self._publish(self.client.snapshot())
                self._managed_refresh_control()
                message = '已连接游戏，背包和仓库已读取。'
            elif kind=='disconnect':
                self.client.close()
                self._publish(None)
                message = '已断开游戏连接。'
            elif kind in ('read','observe'):
                self._publish(self.client.snapshot())
                self._managed_refresh_control()
                message = '装备清单已刷新。'
            elif kind=='monitor':
                message = self._monitor_once()
                self._managed_refresh_control()
            elif kind=='managed':
                message = self._managed_once()
            elif kind=='auction_refresh':
                message = self._refresh_native_trades()
            elif kind=='move_items':
                self._publish(self.client.snapshot())
                with self.guard: self.progress = {'done':0,'total':len(payload['expected'])}
                result = self.client.move_items(payload['expected'],payload['target'],lambda:not self.cancelled.is_set(),allow_partial=True)
                if result['moved']: self._record_item_commit('items_transferred',result)
                self._publish(self.client.snapshot())
                with self.guard: self.progress = {'done':result['moved'],'total':len(payload['expected'])}
                label = '移入仓库' if payload['target']=='storage' else '取回背包'
                stacked = f"，其中 {result['stacked_count']} 颗宝石已合并堆叠" if result.get('stacked_count') else ''
                remaining = len(payload['expected'])-result['moved']
                if result['moved']:
                    message = f"已{label} {result['moved']} 组物品{stacked}；数量、词条及锁定状态保留，已回读并请求游戏保存。"
                    if remaining: message += f"目标空间不足，其余 {remaining} 组保留在原处。"
                else:
                    message = f"目标空间不足，未移动物品；所选 {remaining} 组保留在原处。"
            else:
                snapshot = self.client.snapshot()
                if not snapshot.get('complete'): raise ValidationError('装备正在变化或读取不完整，请稍后重试。')
                self._publish(snapshot)
                scope = payload.get('scope','all')
                candidates = [r for r in rows(snapshot) if scope=='all' or r.get('container')==scope]
                if kind=='lock_selected':
                    identities = {(i['item_uid'],i['instance_id'],i['name_key']) for i in payload['items']}
                    # Resolve selected instances afresh, including moves between containers.
                    candidates = [r for r in rows(snapshot) if (r.get('item_uid'),r.get('instance_id'),r.get('name_key')) in identities]
                    if len(candidates)!=len(identities): raise ValidationError('部分所选装备已经移出背包或仓库，请刷新后重新选择。')
                    candidates = [r for r in candidates if r.get('locked') is False]
                elif kind=='unlock_all': candidates = [r for r in candidates if r.get('locked') is True]
                else: candidates = self._rule_candidates(snapshot, candidates)
                count = self._apply(candidates, kind=='unlock_all', kind=='lock_rules')
                self._publish(self.client.snapshot())
                label = '解锁' if kind=='unlock_all' else '锁定'
                message = f'已后台{label} {count} 件装备'+('；已停止后续操作。' if self.cancelled.is_set() else '；已回读锁状态并请求游戏保存。')
            if kind in ('connect', 'read', 'observe', 'monitor', 'managed'):
                self._refresh_trade_tracking_if_needed()
            with self.guard:
                if kind!='observe': self.message = message
                if kind not in ('read','monitor','observe') or ('锁定' in message) or ('自动整理：' in message):
                    self.history.insert(0, {'time':time.strftime('%H:%M:%S'),'text':message})
                    self.history = self.history[:12]
            if kind not in ('observe','monitor','managed'):
                self.journal.append('system','operation_finished',message,context={'operation':kind,'cancelled':self.cancelled.is_set()})
            if kind not in ('observe','monitor','managed'): record('web_operation_finished', kind=kind)
        except Exception as exc:
            failure_traceback = traceback.format_exc()
            if kind == 'connect':
                from .game_compatibility import CompatibilityError
                # A not-yet-loaded character or a changing inventory does not
                # invalidate an otherwise verified interface package.
                if isinstance(exc, CompatibilityError):
                    self._adaptation_connect_failed()
                    with self.guard:
                        if not self.closed.is_set() and self.adaptation_phase == 'idle':
                            self.adaptation_start('check')
            if kind=='managed' and isinstance(exc,GameBusyError):
                self._managed_defer(None,str(exc),'game_busy')
                return
            if kind in ('monitor','observe','managed') and isinstance(exc, SnapshotChangedError):
                # Keep both switches and the pending loot identities. Nothing
                # from an inconsistent read is published or used for a write.
                with self.guard:
                    self.error = ''
                    if kind=='monitor': self.message = '监控运行中：物品正在变化，等待下一轮完整读取。'
                    if kind=='managed': self.managed.status = '物品正在变化，等待下一轮完整读取。'
                    if kind=='managed': self.managed.pending = None
                    if self.automation_running:
                        self.automation_status = '自动整理运行中：物品正在变化，等待下一轮检查。'
                record('web_operation_retry', kind=kind, error=str(exc))
                return
            if (kind == 'managed' and self.managed.pending is None
                    and not getattr(exc, 'uncertain', False) and self._managed_reconnect_once()):
                # A disconnect can arrive between the menu preflight and the
                # next inventory read. Keep the live process connection; never
                # route a possibly committed item action into login retries.
                return
            with self.guard:
                self.error = str(exc)
                self.message = '操作已停止：'+str(exc)
                self.monitoring = False
                self.automation_running = False
                self.automation_status = '自动整理已停止：'+str(exc)
                self.loot_state = None
                if kind=='managed': self.managed.stop('托管已停止：'+str(exc))
            # Show real state after partial batches instead of keeping stale locks.
            if self.client.connected:
                try: self._publish(self.client.snapshot())
                except Exception:
                    self.client.close()
                    self._publish(None)
            record('web_operation_failed', kind=kind, error=str(exc),
                   error_type=type(exc).__name__, traceback=failure_traceback)
            if kind=='move_items':
                for row in payload['expected']: self._record_transfer_failure(row,payload['target'],exc)
            self.journal.append('error','operation_failed','操作失败：'+str(exc),context={'operation':kind})
        finally:
            with self.guard:
                if kind=='managed': self._managed_finish_stop()
                self.busy = False
                self.operation_kind = None
                self.managed_start_ready.notify_all()
                if (kind=='managed' and self.managed.running and self.managed_fast_followup
                        and not self.cancelled.is_set() and not self.closed.is_set()):
                    self.monitor_wake.set()

    def _rule_candidates(self, snapshot, candidates):
        allowed = {r.get('instance_id') for r in candidates}
        source = {r.get('instance_id'):r for r in rows(snapshot)}
        planner = LockPlanner(self.catalog)
        return [source[i.instance_id] for i in self.adapter.adapt_snapshot(snapshot).items
                if i.instance_id in allowed and planner.plan(i.observation,self._rules()).should_lock]

    def _apply(self, candidates, unlock=False, by_rules=False, monitor_only=False):
        count = 0
        for index, row in enumerate(candidates):
            if self.cancelled.is_set() or (monitor_only and not self.monitoring): break
            with self.guard:
                self.progress = {'done':index,'total':len(candidates),'changed':count}
            matched_combinations = []
            def validate(actual):
                if self.cancelled.is_set() or (monitor_only and not self.monitoring): return False
                if not by_rules: return True
                observation = self.adapter.adapt_item(actual, snapshot_token='fresh-'+uuid.uuid4().hex,session_id=str(self.client.pid)).observation
                matched_combinations[:] = [r.name for r in self._rules() if r.enabled
                    and evaluate(r,observation,self.catalog).status=='match']
                return LockPlanner(self.catalog).plan(observation,self._rules()).should_lock
            action = self.client.unlock_equipment if unlock else self.client.lock_equipment
            name, item_type = self._describe_item(row.get('internal_name') or row['name_key'])
            try: result = action(row, validate)
            except Exception as exc:
                self.journal.append('error','unlock_failed' if unlock else 'lock_failed',
                    ('解锁失败：' if unlock else '锁定失败：')+name+' · '+str(exc),item_key=row['name_key'],
                    item_name=name,item_kind=item_type,quantity=row.get('count',1),
                    source={'container':row.get('container'),'slot_index':row.get('slot_index')},
                    context={'error':str(exc),'automatic':monitor_only})
                raise
            position={'container':result.get('container',row.get('container')),
                      'slot_index':result.get('slot_index',row.get('slot_index'))}
            self.journal.append('lock','equipment_unlocked' if unlock else 'equipment_locked',
                ('解锁' if unlock else '锁定')+('（状态已满足）' if result['status'].startswith('already_') else '')+'：'+name,
                item_key=row['name_key'],item_name=name,item_kind=item_type,quantity=row.get('count',1),destination=position,
                context={'automatic':monitor_only,'by_rules':by_rules,'status':result['status'],
                         'identity':row.get('item_uid'),'locked_before':row.get('locked'),'locked_after':not unlock,
                         'matched_combinations':matched_combinations})
            count += result['status']==('unlocked' if unlock else 'locked')
            with self.guard: self.progress = {'done':index+1,'total':len(candidates),'changed':count}
        return count

    def set_monitoring(self, enabled):
        if not isinstance(enabled,bool): raise ValidationError('监控开关必须为布尔值。')
        with self.guard:
            if enabled:
                if self.game_actions_blocked(): raise ValidationError('游戏正在启动或退出，请稍候。')
                if self.managed.running: raise ValidationError('托管正在运行，请先暂停托管。')
                if not self.client.connected: raise ValidationError('请先连接游戏。')
                if self.busy or self.managed_start_pending is not None:
                    raise ValidationError('请等待当前操作完成后开启监控。')
                if not any(r.enabled for r in self.rules): raise ValidationError('请先保存并启用至少一条规则。')
                if not self.snapshot or not self.snapshot.get('complete'): raise ValidationError('请先刷新完整的装备清单。')
                if self.monitoring: return
                self.loot_state = None
                self.cancelled.clear()
                self.message = '监控已开启：将记录现有装备，仅自动锁定之后新增且符合规则的装备。'
            else:
                if not self.automation_running: self.cancelled.set()
                self.loot_state = None
                self.message = '监控已关闭。'
            self.monitoring = enabled
            self.journal.append('settings','monitor_changed','开启自动锁定监控' if enabled else '关闭自动锁定监控')

    def game_actions_blocked(self):
        if getattr(self,'game_transition',False): return True
        if not hasattr(self,'game_lifecycle'): return False
        client = getattr(self,'client',None)
        live_pid = getattr(client,'pid',None) if client is not None and client.connected else None
        return self.game_lifecycle.state(known_running_pid=live_pid)['status']=='closing'

    def game_action(self, action, payload):
        if action not in ('start','close'): raise ValidationError('游戏操作无效。')
        if action=='start' and payload: raise ValidationError('启动游戏不接受额外参数。')
        if action=='close' and (set(payload)!={'confirmed','target'} or payload['confirmed'] is not True):
            raise ValidationError('请先确认关闭游戏。')
        with self.guard:
            if self.closed.is_set() or self.updating: raise ValidationError('助手正在退出或更新。')
            if self.game_transition: raise ValidationError('游戏操作正在进行，请稍候。')
            client = getattr(self, 'client', None)
            if action == 'start' and client is not None and client.connected:
                raise ValidationError('游戏已运行，无需重复启动。')
            if action=='close':
                current = self.game_lifecycle.state(fresh=True)
                if not current['can_close'] or payload['target'] != current['target']:
                    raise ValidationError('游戏进程已变化，请重新确认关闭。')
            self.game_transition = True
        try:
            if action=='start': return self.game_lifecycle.start()
            # Stop writers and let any submitted action finish before normal quit.
            self.stop()
            worker = self.worker
            if worker and worker is not threading.current_thread(): worker.join(10)
            with self.guard:
                if self.busy: raise ValidationError('游戏操作尚未结束，已暂停托管，请稍候再关闭游戏。')
                result = self.game_lifecycle.close(payload['target'])
                self.message = '已请求游戏正常退出，托管和监控已停止。'
                self.journal.append('system','game_close_requested',self.message)
                return result
        finally:
            with self.guard: self.game_transition = False

    def stop(self):
        self.cancelled.set()
        self.stop_managed()
        with self.guard:
            self.monitoring = False
            self.automation_running = False
            self.automation_status = '自动整理已暂停。'
            self.loot_state = None
            self.message = '正在停止后续操作；已经完成的操作会保留。' if self.busy else '已停止操作和监控。'
            self.journal.append('system','operations_stopped',self.message)

    def _carriage_payload(self):
        value=deepcopy(self.carriage)
        for row in value.get('items',[]):
            key=row.get('internal_name');entry=self.item_names.get(key,{})
            row['name']=entry.get('Chinese (Simplified)') or entry.get('English') or key
            row['icon']=self.item_ui['items'].get(key,{}).get('icon') or self.ui['equipment'].get(key,{}).get('icon')
            row['kind']=self._describe_item(key)[1]
        return value

    def save_automation(self,raw):
        settings=validate_settings(raw,self.item_ui['collectibles'])
        with self.guard:
            if self.closed.is_set(): raise ValidationError('助手已退出。')
            if self.managed.running or self.operation_kind=='managed':
                raise ValidationError('请先暂停托管，再修改自动整理设置。')
            if self.managed_config_load_failed:
                raise ValidationError('托管配置未能载入，请先修复或保存托管设置，再修改共用存放页；原文件已保留。')
            managed_settings=deepcopy(self.managed_settings_pending or self.managed.settings)
            for kind,group in SHARED_STORAGE_GROUPS:
                managed_settings['cleanup'][kind+'_pages']=list(settings[group]['pages'])
            validate_shared_pages(settings,managed_settings['cleanup'])
            self._validate_managed_storage_pages(managed_settings['cleanup'],
                groups=(('rune', '符文'), ('gem', '宝石')))
            write_settings_files({self.automation_config:settings,self.managed_config:managed_settings})
            self.automation_settings=settings
            self.automation_config_load_failed=False
            if (self.managed_settings_pending is not None or self.managed_can_resume
                    or self.managed_synthesis_wait or self.managed_auction_wait):
                self.managed_settings_pending=managed_settings
            else:
                self.managed.settings=managed_settings
            self.managed_config_error=''
            self.pressure_active=False
            self.revision+=1
            self.journal.append('settings','automation_saved','保存自动整理设置',context={'settings':settings})
            return deepcopy(settings)

    def set_automation_running(self,enabled):
        if not isinstance(enabled,bool): raise ValidationError('自动整理开关无效。')
        with self.guard:
            if enabled:
                if self.game_actions_blocked(): raise ValidationError('游戏正在启动或退出，请稍候。')
                if self.managed.running: raise ValidationError('托管正在运行，请先暂停托管。')
                if not self.client.connected: raise ValidationError('请先连接游戏。')
                if self.busy or self.managed_start_pending is not None:
                    raise ValidationError('请等待当前操作完成。')
                if not self.snapshot or not self.snapshot.get('complete'): raise ValidationError('请先刷新完整的物品清单。')
                if not any(v['enabled'] for v in self.automation_settings.values()): raise ValidationError('请先启用并保存至少一项自动整理功能。')
                self.cancelled.clear()
            self.automation_running=enabled
            self.pressure_active=False
            self.automation_status='自动整理运行中，每 2 秒检查一次。' if enabled else '自动整理已暂停。'
            self.journal.append('settings','automation_changed','启动自动整理' if enabled else '暂停自动整理')

    def _monitor_once(self):
        from .carriage_transfer import CarriageUnavailable
        with self.guard: lock_active=self.monitoring;auto_active=self.automation_running
        lock_message=self._lock_monitor_once() if lock_active else ''
        try: auto_message=self._automation_once() if auto_active else ''
        except CarriageUnavailable as exc:
            auto_message=str(exc)
            with self.guard: self.automation_status=auto_message
            self._publish(self.client.snapshot())
        return ' '.join(v for v in (lock_message,auto_message) if v) or '监控已关闭。'

    def _automation_once(self):
        from .native_memory import MemoryReadError
        from .carriage_transfer import CarriageUnavailable
        with self.guard: settings=deepcopy(self.automation_settings)
        def active():
            with self.guard:
                return self.automation_running and not self.cancelled.is_set() and settings==self.automation_settings
        snapshot=self.client.snapshot()
        self._publish(snapshot)
        if not snapshot.get('complete'):
            with self.guard: self.automation_status='物品正在变化，等待下一次完整读取。'
            return self.automation_status
        changes=[];waiting=[];budget=8
        def move_rows(selected,pages):
            nonlocal snapshot,budget
            if not active(): return False
            if not snapshot.get('transfer',{}).get('available'):
                waiting.append('搬运条件尚未核验，等待刷新。');return False
            try: targets=storage_targets(snapshot,pages)
            except ValidationError as exc:
                waiting.append(str(exc));return False
            if not targets:
                waiting.append('所选仓库页尚未开放，物品保留在背包；请检查存放页。');return False
            try:
                # Same policy/page, bounded by the original eight-item budget.
                # Native planning validates ALL identities before atomically
                # moving the fitting prefix. Each source stack stays whole.
                options = {'allow_partial': True} if len(selected) > 1 else {}
                result=self.client.move_items(selected,'storage',active,target_indices=targets,**options)
                moved=result.get('moved')
                if type(moved) is not int or not 0 <= moved <= len(selected):
                    raise MemoryReadError('搬运结果数量未核验，已停止后续整理。')
                if not moved:
                    waiting.append('目标堆叠容量及可用空格不足，物品保留在背包。');return False
                self._record_item_commit('items_transferred',result)
            except MemoryReadError as exc:
                if any(v in str(exc) for v in ('空格不足','发生变化','正在变化','已取消')):
                    waiting.append(str(exc));return False
                self._record_transfer_failure(selected[0],'storage',exc,automatic=True)
                raise
            budget-=moved
            for row in selected[:moved]:
                name=self.item_names.get(row['internal_name'],{}).get('Chinese (Simplified)') or row['internal_name']
                merged=any(m.get('merged') and m.get('source',{}).get('slot_index')==row['slot_index']
                           for m in result.get('movements',[]))
                suffix='（合并堆叠）' if merged or len(selected)==1 and result.get('stacked_count') else ''
                changes.append('移入仓库 '+name+suffix)
            snapshot=self.client.snapshot()
            self._publish(snapshot)
            if not snapshot.get('complete'): raise CarriageUnavailable('搬运后物品正在变化，等待下一次读取。')
            return True
        for group,kind in (('gems','gem'),('runes','rune')):
            if not settings[group]['enabled']: continue
            blocked=set()
            while budget and active():
                selected=[r for r in snapshot['containers']['inventory']['slots'] if item_kind(r)[0]==kind and not r.get('issues') and r.get('transfer_key') and r['transfer_key'] not in blocked]
                if not selected: break
                if not move_rows(selected[:budget],settings[group]['pages']):
                    blocked.add(selected[0]['transfer_key'])
                    budget-=1
        if settings['pressure']['enabled'] and budget and active():
            candidates,self.pressure_active=pressure_candidates(snapshot,settings['pressure'],self.pressure_active)
            if self.pressure_active and not candidates: waiting.append('背包空间紧张，当前没有符合入库范围的装备。')
            while candidates and budget and active():
                # Pressure goals are recalculated after EACH equipment item;
                # batching this branch could overshoot the user's free-slot goal.
                if not move_rows([candidates[0]],settings['pressure']['pages']): break
                candidates,self.pressure_active=pressure_candidates(snapshot,settings['pressure'],self.pressure_active)
        if settings['carriage']['enabled'] and budget and active():
            carriage=self.client.carriage_snapshot()
            self.activity.observe(snapshot,carriage)
            with self.guard: self.carriage=carriage
            if not carriage.get('available'): waiting.append(carriage.get('reason','马车尚未出现。'))
            else:
                selected=set(settings['carriage']['types'])
                for row in carriage.get('items',[]):
                    if not budget or not active(): break
                    if self._describe_item(row['internal_name'])[1] not in selected or not row.get('collectable'): continue
                    if free_slots(snapshot)<=0:
                        waiting.append('背包已满，马车物品保留，等待腾出空格。');break
                    try:
                        result=self.client.collect_carriage(row['selection_id'],active)
                        self._record_item_commit('carriage_collected',result)
                    except CarriageUnavailable as exc: waiting.append(str(exc));break
                    except MemoryReadError as exc:
                        if '发生变化' in str(exc): waiting.append('马车正在收集物品，等待下一次检查。');break
                        self._record_transfer_failure(row,'inventory',exc,carriage=True,automatic=True)
                        raise
                    changes.append('从马车收取 '+(self.item_names.get(result['name'],{}).get('Chinese (Simplified)') or result['name']))
                    budget-=1;snapshot=self.client.snapshot()
                    self._publish(snapshot)
                    if not snapshot.get('complete'): break
        message='自动整理：'+'；'.join(changes) if changes else '自动整理运行中，等待符合设置的物品。'
        with self.guard:
            if self.automation_running: self.automation_status='；'.join(waiting) if waiting else message
        if changes: record('automation_transfers',changes=changes)
        return message if changes else self.automation_status

    def _lock_monitor_once(self):
        snapshot = self.client.snapshot()
        self._publish(snapshot)
        with self.guard:
            previous = self.loot_state
            active = self.monitoring
        if not active: return '监控已关闭。'
        state = LootState.observe(snapshot, previous)
        if not snapshot.get('complete'):
            self._publish(snapshot)
            return '本次装备正在变化，等待下次完整读取。'
        baseline = previous is None or (state and state.session!=previous.session)
        candidates = [] if baseline or state is None else self._rule_candidates(snapshot,
            [r for r in rows(snapshot) if r.get('instance_id') in state.pending])
        count = self._apply(candidates, by_rules=True, monitor_only=True) if candidates else 0
        if count:
            snapshot = self.client.snapshot()
            state = LootState.observe(snapshot,state)
        with self.guard:
            if self.monitoring: self.loot_state = state
        self._publish(snapshot)
        if count: return f'监控中：已后台锁定 {count} 件新增装备。'
        return '监控中：现有装备已记录，等待符合规则的新装备。'

    def _monitor_loop(self):
        while not self.closed.is_set():
            with self.guard:
                poll_interval = self._managed_poll_interval()
            self.monitor_wake.wait(poll_interval)
            self.monitor_wake.clear()
            if self.closed.is_set(): break
            with self.guard:
                if self.closed.is_set(): break
                if (self.busy or self.managed_start_pending is not None or self.updating
                        or getattr(self,'game_transition',False) or not self.client.connected): continue
                if (hasattr(self,'game_lifecycle')
                        and self.game_lifecycle.state(known_running_pid=self.client.pid)['status']=='closing'): continue
                self.busy = True
                self.operation_kind = 'managed' if self.managed.running else 'monitor' if self.monitoring or self.automation_running else 'observe'
                self.worker = threading.Thread(target=self._work,args=(self.operation_kind,{}),daemon=True)
                self.worker.start()

    def close(self):
        # start() checks closed and registers its worker under this same guard.
        # Publish shutdown before releasing it, so no HTTP operation can pass
        # that check and create a worker after shutdown captured self.worker.
        with self.guard:
            self.stop()
            self.closed.set()
            self.monitor_wake.set()
        # The observer owns worker creation. Join it before reading self.worker,
        # so shutdown cannot miss a worker starting at the last monitor wake.
        monitor = getattr(self, 'monitor_thread', None)
        if monitor is not None and monitor is not threading.current_thread(): monitor.join()
        worker = self.worker
        if worker and worker is not threading.current_thread(): worker.join()
        watcher = getattr(self, 'adaptation_watch_thread', None)
        if watcher is not None and watcher is not threading.current_thread(): watcher.join()
        task = getattr(self, 'adaptation_task', None)
        if task is not None and task is not threading.current_thread(): task.join()
        if self.recommendation_thread and self.recommendation_thread is not threading.current_thread():
            self.recommendation_thread.join()
        if getattr(self, 'community', None) is not None: self.community.close()
        if getattr(self, 'market', None) is not None: self.market.close()
        if getattr(self, 'market_currency', None) is not None: self.market_currency.close()
        if getattr(self, 'auction_coordinator', None) is not None: self.auction_coordinator.close()
        if getattr(self, 'native_steam_acceleration', None) is not None: self.native_steam_acceleration.close()
        self.client.close()
        if getattr(self, 'adaptations', None) is not None:
            self.adaptations.clear()
