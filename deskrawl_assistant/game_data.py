"""Process-local, volatile game resources. Downloaded bytes never go to disk."""
from __future__ import annotations

import json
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
    path = Path(path)
    with _guard:
        # Exact resource-directory matching preserves test/custom input paths.
        if path.parent == RESOURCE_ROOT / 'data' and path.name in DATA_FILES:
            if _package is not None:
                return _package.data(path.name)
            if getattr(sys, 'frozen', False) or not path.is_file():
                raise PackageError('尚未获取游戏适配数据，请在顶部“游戏适配”中从服务器获取匹配的适配包后连接。')
    return json.loads(path.read_text(encoding='utf-8-sig'))
