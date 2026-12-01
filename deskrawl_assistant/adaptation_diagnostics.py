"""Display-only projection of existing read results; never probes the game.

These results describe the latest cached checks, not permission to perform an
operation. Writers still validate current identities, methods and receipts.
"""
from __future__ import annotations


ACTION_GROUPS = (
    ('equip', '自动换装'), ('sell', '出售'), ('salvage', '分解'),
    ('chests', '开宝箱'), ('merchant', '神秘商人'),
    ('gem_synthesis', '宝石合成'), ('rune_synthesis', '符文合成'),
    ('equipment_synthesis', '装备合成'), ('auction_upload', '拍卖行上传'),
)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _text(value, fallback):
    return value[:500] if isinstance(value, str) and value else fallback


def diagnostics(service):
    """Project caches only. In particular, do not call client.connected:

    Its production property queries the process, which is inappropriate for a
    UI polling path. A retained reader and compatibility phase are display hints
    only; the normal read worker is responsible for refreshing them.
    """
    client = getattr(service, 'client', None)
    compatibility = _mapping(getattr(client, 'compatibility', None))
    phase = compatibility.get('phase', 'idle')
    reader = getattr(client, '_reader', None)
    if phase in ('blocked', 'changed'):
        status, reason = 'blocked', _text(compatibility.get('message'), '游戏接口需要重新核验。')
    elif phase == 'error':
        status, reason = 'unavailable', _text(compatibility.get('message'), '当前连接尚未完成，请重新连接。')
    elif reader is None:
        status, reason = 'pending', '连接游戏后检测实际读取与操作接口。'
    elif phase in ('verified', 'adapted'):
        status, reason = 'passed', _text(compatibility.get('message'), '连接时接口检测已通过。')
    else:
        status, reason = 'pending', _text(compatibility.get('message'), '等待连接检测结果。')
    runtime = {'phase': phase, 'status': status, 'reason': reason}

    snapshot = _mapping(getattr(service, 'snapshot', None))
    session = getattr(reader, 'session_id', None)
    # Do not display an earlier connection's inventory as a current check.
    if not session or snapshot.get('bridge_session') != session:
        snapshot = {}
    capabilities = _mapping(getattr(service, 'managed_capabilities', None))
    control = _mapping(getattr(service, 'managed_control', None))
    features = []

    def add(key, label, result=None, *, passed='最近一次接口检测通过；执行前仍会重新核验。'):
        row = {'key': key, 'label': label}
        result = _mapping(result)
        if status != 'passed':
            row.update(status=status, reason=reason)
        elif not result or type(result.get('available')) is not bool:
            row.update(status='pending', reason='尚未取得本次连接的检测结果。')
        elif result['available']:
            row.update(status='passed', reason=passed)
        else:
            row.update(status='unavailable', reason=_text(result.get('reason'), '当前状态尚不满足使用条件。'))
        features.append(row)

    add('inventory', '背包／仓库读取',
        {'available': snapshot['complete'], 'reason': '物品读取尚未完整，等待下一次读取。'}
        if type(snapshot.get('complete')) is bool else None,
        passed='最近一次物品读取已通过；不代表写入已执行。')
    add('transfer', '背包／仓库搬运', snapshot.get('transfer'))
    # The control result and capabilities are refreshed by the same read worker.
    # Do not substitute old action caches before this connection's first read.
    current = bool(snapshot)
    add('carriage', '马车读取', (control.get('carriage') or getattr(service, 'carriage', None)) if current else None,
        passed='最近一次马车读取已通过；收取前仍会复核物品。')
    travel = capabilities.get('travel') if current else None
    if current and control.get('available') is False:
        travel = control
    add('travel', '场景／复刷', travel)
    for key, label in ACTION_GROUPS:
        add(key, label, capabilities.get(key) if current else None)
    return {'runtime': runtime, 'features': features}
