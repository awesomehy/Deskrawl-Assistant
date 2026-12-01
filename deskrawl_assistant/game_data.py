"""Process-local, volatile game resources. Downloaded bytes never go to disk."""
from __future__ import annotations

from pathlib import Path
import sys
import threading

from .paths import RESOURCE_ROOT
from .adaptation_format import DATA_FILES, PackageError

_guard = threading.RLock()
_package = None


def active_package():
    with _guard:
        return _package


def select_package(package):
    global _package
    with _guard:
        _package = package
        # These caches contain derived game data and have no user preferences.
        for name in ('experience_reader', 'loot_plan_reader', 'recommendation_reader'):
            module = sys.modules.get('deskrawl_assistant.' + name)
            if module:
                for value in vars(module).values():
                    clear = getattr(value, 'cache_clear', None)
                    if clear and getattr(value, '__module__', '') == module.__name__:
                        clear()


def read_game_json(path):
    """Resolve an internal interface name from the selected in-memory package.

    The path is a logical resource identifier, never a filesystem import path.
    Business catalogues use their own normal bundled-resource loaders.
    """
    path = Path(path)
    if path.parent != RESOURCE_ROOT / 'data' or path.name not in DATA_FILES:
        raise PackageError('不支持从本地文件导入适配数据，请从服务器获取适配包。')
    with _guard:
        if _package is not None:
            return _package.data(path.name)
        raise PackageError('尚未获取游戏适配数据，请在顶部“游戏适配”中从服务器获取匹配的适配包后连接。')
