from __future__ import annotations

import shutil
import threading
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QLockFile

if TYPE_CHECKING:
    from src.browsers.base import BrowserBase

_THREAD_LOCK = threading.RLock()
_STATE = threading.local()


class OperationBusyError(OSError):
    pass


@contextmanager
def operation_lock():
    from src import config

    if not _THREAD_LOCK.acquire(blocking=False):
        raise OperationBusyError("Another operation is running. Wait for it to finish.")
    lock = None
    try:
        depth = getattr(_STATE, "depth", 0)
        if depth == 0:
            path = config.CONFIG_PATH.with_name("operations.lock")
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = QLockFile(str(path))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise OperationBusyError("Another process is updating profiles or the backup.")
        _STATE.depth = depth + 1
        try:
            yield
        finally:
            _STATE.depth = depth
    finally:
        if lock is not None and lock.isLocked():
            lock.unlock()
        _THREAD_LOCK.release()


def locked(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with operation_lock():
            return function(*args, **kwargs)

    return wrapped


@locked
def remove_local_profile(
    browser: BrowserBase, name: str, expected_path: Path | None = None
) -> Path:
    from src import config
    from src.sync.sync_dir import SYNC_DIR_NAME

    profile = next((p for p in browser.discover_profiles() if p.name == name), None)
    if profile is None or (expected_path is not None and profile != expected_path):
        raise ValueError(f"Profile not found: {name}")
    folder = config.get_sync_folder()
    if folder is not None:
        backup = (folder / SYNC_DIR_NAME).resolve()
        local = profile.resolve()
        if backup.is_relative_to(local) or local.is_relative_to(backup):
            raise ValueError("The profile and shared backup overlap. Move the backup first.")
    if browser.is_running():
        raise OSError(f"Close {browser.name} before removing a profile")
    shutil.rmtree(profile)
    config.remove_profile(browser.name, name, profile)
    return profile
