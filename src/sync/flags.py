from __future__ import annotations

import json
import logging
from pathlib import Path

from src.operations import locked
from src.sync import write_text_if_changed
from src.sync.sync_dir import edit_snapshot

_LOG = logging.getLogger(__name__)

FLAGS_FILE = "browser_flags.json"
FLAGS_KEY = "enabled_labs_experiments"


def _read_flags_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid flags data in {path}")
    return data


def _flags(entry: dict) -> list[str]:
    flags = entry.get(FLAGS_KEY, []) if isinstance(entry, dict) else None
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError(f"Invalid {FLAGS_KEY}")
    return flags


def _save_local_state(local_state_path: Path, data: dict) -> None:
    write_text_if_changed(local_state_path, json.dumps(data, separators=(",", ":")))


def get_local_flags(local_state_path: Path) -> list[str]:
    return _flags(_read_flags_file(local_state_path).get("browser", {}))


def load_sync_flags(sync_root: Path) -> dict[str, dict]:
    data = _read_flags_file(sync_root / FLAGS_FILE)
    for entry in data.values():
        _flags(entry)
    return data


def save_sync_flags(sync_root: Path, data: dict[str, dict]) -> None:
    sync_root.mkdir(parents=True, exist_ok=True)
    write_text_if_changed(sync_root / FLAGS_FILE, json.dumps(data, indent=2, sort_keys=True))


def prune_sync_flags(sync_root: Path, keep_browsers: set[str]) -> list[str]:
    data = load_sync_flags(sync_root)
    removed = [name for name in data if name not in keep_browsers]
    if not removed:
        return []
    for name in removed:
        del data[name]
    save_sync_flags(sync_root, data)
    return removed


def clear_local_flags(local_state_path: Path) -> bool:
    state = _read_flags_file(local_state_path)
    existing = _flags(state.get("browser", {}))
    if not existing:
        return False
    state.setdefault("browser", {})[FLAGS_KEY] = []
    _save_local_state(local_state_path, state)
    return True


def prune_local_flags(browser_states: list[tuple[str, Path]], keep_browsers: set[str]) -> list[str]:
    pruned: list[str] = []
    for name, local_state in browser_states:
        if name in keep_browsers:
            continue
        if not local_state.exists():
            continue
        if clear_local_flags(local_state):
            pruned.append(name)
    return pruned


@locked
def remove_flags(
    sync_root: Path,
    flags_to_remove: set[str],
    browser_states: list[tuple[str, Path]],
) -> None:
    if not flags_to_remove:
        return
    with edit_snapshot(sync_root) as work:
        data = load_sync_flags(work)
        changed = False
        for entry in data.values():
            existing = entry.get(FLAGS_KEY, [])
            filtered = [f for f in existing if f not in flags_to_remove]
            if filtered != existing:
                entry[FLAGS_KEY] = filtered
                changed = True
        if changed:
            save_sync_flags(work, data)

    for _name, local_state in browser_states:
        if not local_state.exists():
            continue
        state = _read_flags_file(local_state)
        existing = _flags(state.get("browser", {}))
        filtered = [f for f in existing if f not in flags_to_remove]
        if filtered != existing:
            state.setdefault("browser", {})[FLAGS_KEY] = filtered
            _save_local_state(local_state, state)


def sync_flags(
    browser_name: str,
    local_state_path: Path,
    sync_root: Path,
    ignore: list[str],
    *,
    direction: str = "both",
) -> tuple[int, int]:
    if not local_state_path.exists():
        _LOG.debug("%s: Local State missing — skipping flags sync", browser_name)
        return 0, 1

    local_mtime = local_state_path.stat().st_mtime
    sync_data = load_sync_flags(sync_root)
    entry = sync_data.get(browser_name, {})
    sync_mtime = float(entry.get("mtime", 0))
    sync_flags_list = list(entry.get(FLAGS_KEY, []))

    state = _read_flags_file(local_state_path)
    local_flags_list = _flags(state.get("browser", {}))
    ignore_set = set(ignore)

    if direction == "push" or (direction == "both" and local_mtime >= sync_mtime):
        merged = list(local_flags_list)
        for f in sync_flags_list:
            if f in ignore_set and f not in merged:
                merged.append(f)
        if merged == sync_flags_list and sync_mtime > 0:
            return 0, 1
        sync_data[browser_name] = {FLAGS_KEY: merged, "mtime": local_mtime}
        save_sync_flags(sync_root, sync_data)
        _LOG.info("%s: pushed %d flag(s) to sync", browser_name, len(merged))
        return 1, 0

    if not entry:
        return 0, 1
    new_local = [f for f in sync_flags_list if f not in ignore_set]
    if new_local == local_flags_list:
        return 0, 1
    state.setdefault("browser", {})[FLAGS_KEY] = new_local
    _save_local_state(local_state_path, state)
    _LOG.info("%s: pulled %d flag(s) from sync", browser_name, len(new_local))
    return 1, 0
