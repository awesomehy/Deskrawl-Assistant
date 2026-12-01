"""Distribution hints never replace an archive's signed compatibility contract."""
from __future__ import annotations

from copy import deepcopy

from .adaptation_format import PackageError, version


def distribution(value, manifest, *, legacy=False):
    if legacy:
        value = {'game_versions': [manifest['game_version']], 'helper_min': manifest['helper_min'],
                 'helper_max': manifest['helper_max'], 'allow_future': True}
    if not isinstance(value, dict) or set(value) != {'game_versions', 'helper_min', 'helper_max', 'allow_future'}:
        raise PackageError('适配分发策略字段无效。')
    labels = value['game_versions']
    if (not isinstance(labels, list) or not 1 <= len(labels) <= 32 or
            any(not isinstance(label, str) or not label.strip() or len(label) > 80 or
                any(ord(c) < 32 for c in label) for label in labels) or len(set(labels)) != len(labels)):
        raise PackageError('适用游戏版本标签无效。')
    lower, upper = value['helper_min'], value['helper_max']
    version(lower)
    if upper is not None and version(upper) < version(lower):
        raise PackageError('适配分发策略助手版本范围无效。')
    if type(value['allow_future']) is not bool:
        raise PackageError('适配跨版本策略无效。')
    return deepcopy(value)


def effective_range(manifest, policy):
    """Server metadata may narrow, but can never widen signed helper support."""
    lower = max((manifest['helper_min'], policy['helper_min']), key=version)
    uppers = [v for v in (manifest['helper_max'], policy['helper_max']) if v is not None]
    upper = min(uppers, key=version) if uppers else None
    return lower, upper


def helper_supported(manifest, policy, helper):
    lower, upper = effective_range(manifest, policy)
    return version(helper) >= version(lower) and (upper is None or version(helper) <= version(upper))
