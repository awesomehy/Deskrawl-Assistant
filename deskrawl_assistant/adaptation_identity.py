"""Identify the distributed PyInstaller executable, never an extracted runtime.

This is a server allowlist identifier, not proof against a modified client.
PyInstaller documents sys.executable as the launched bootloader executable:
https://pyinstaller.org/en/stable/runtime-information.html
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import sys
import threading

from .adaptation_format import PackageError

MAX_EXECUTABLE = 512 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
_lock = threading.Lock()
_cached_key = _cached_sha = None


def distributed_executable():
    # Current release uses PyInstaller onefile. Source execution must not
    # advertise the Python interpreter, argv[0], or an environment-supplied ID.
    if not getattr(sys, 'frozen', False):
        return None
    if not getattr(sys, '_MEIPASS', None):
        raise PackageError('无法确认客户端分发文件，请使用 GitHub 官方发布的助手版本。')
    try:
        path = Path(sys.executable).resolve(strict=True)
        extracted = Path(sys._MEIPASS).resolve()
    except (OSError, ValueError, TypeError) as exc:
        raise PackageError('无法读取客户端分发文件，请使用 GitHub 官方发布的助手版本。') from exc
    if path.suffix.lower() != '.exe' or path.is_relative_to(extracted):
        raise PackageError('客户端入口不是外层分发文件，请使用 GitHub 官方发布的助手版本。')
    return path


def _stamp(value):
    return value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_dev, value.st_ino


def _file_identity(value):
    # Windows Python may expose creation time through stat() but change time
    # through fstat(). Check ctime stability within each API, not across them.
    return value.st_size, value.st_mtime_ns, value.st_dev, value.st_ino


def executable_sha256():
    """Stream at most one bounded executable; cache only its current RAM digest."""
    global _cached_key, _cached_sha
    path = distributed_executable()
    if path is None:
        return None
    try:
        with _lock:
            before = path.stat()
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_EXECUTABLE:
                raise PackageError('客户端分发文件大小异常，请使用 GitHub 官方发布的助手版本。')
            stamp = _stamp(before)
            key = str(path), stamp
            if _cached_key == key:
                return _cached_sha
            digest, total = hashlib.sha256(), 0
            with path.open('rb') as stream:
                opened = os.fstat(stream.fileno())
                if _file_identity(opened) != _file_identity(before):
                    raise PackageError('读取期间客户端文件发生变化，请重新启动助手。')
                for chunk in iter(lambda: stream.read(CHUNK_SIZE), b''):
                    total += len(chunk)
                    if total > MAX_EXECUTABLE or total > before.st_size:
                        raise PackageError('读取期间客户端文件发生变化，请重新启动助手。')
                    digest.update(chunk)
                if _stamp(os.fstat(stream.fileno())) != _stamp(opened):
                    raise PackageError('读取期间客户端文件发生变化，请重新启动助手。')
            if total != before.st_size or _stamp(path.stat()) != stamp:
                raise PackageError('读取期间客户端文件发生变化，请重新启动助手。')
            _cached_key, _cached_sha = key, digest.hexdigest()
            return _cached_sha
    except OSError as exc:
        raise PackageError('无法核验客户端分发文件，请检查文件权限或使用 GitHub 官方发布的助手版本。') from exc
