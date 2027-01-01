from __future__ import annotations

import json
import os
import platform
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.sync.extension_install import install_external_extensions
from src.sync.extensions import _best_version_dir, _parse_version
from src.sync.leveldb import copy_atomic, sync_dir
from src.sync.shortcuts import (
    extract_search_shortcuts,
    make_url_hash,
    restore_search_shortcuts,
)
from src.sync.sync_dir import SYNC_DIR_NAME
from src.sync_engine import NEVER_SYNC, SyncEngine


@pytest.fixture(autouse=True)
def isolated_extension_observations(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.CONFIG_PATH", tmp_path / "config.json")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_engine(sync_folder: Path, browsers: list | None = None) -> SyncEngine:
    return SyncEngine(sync_folder=sync_folder, browsers=browsers or [])


def _make_browser(
    name: str = "TestBrowser",
    installed: bool = True,
    running: bool = False,
    profiles: list[Path] | None = None,
) -> MagicMock:
    mock = MagicMock()
    mock.name = name
    mock.is_installed.return_value = installed
    mock.is_running.return_value = running
    mock.discover_profiles.return_value = profiles or []
    mock.external_extensions_dir.return_value = None
    mock.windows_extensions_registry_key.return_value = None
    mock.windows_force_list_registry_key.return_value = None
    mock.linux_managed_policy_dir.return_value = None
    mock.macos_policy_domain.return_value = None
    mock.local_state_path.return_value = None
    mock.web_store_update_url = "https://clients2.google.com/service/update2/crx"
    mock.ext_id_aliases = {}
    return mock


def _make_aesgcm() -> AESGCM:
    """Return a dummy AESGCM cipher for tests that need url_hash computation."""
    return AESGCM(os.urandom(32))


def _write_file(path: Path, content: str, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# ---------------------------------------------------------------------------
# _parse_version
# ---------------------------------------------------------------------------


def test_parse_version_standard() -> None:
    assert _parse_version("1.2.3") == (1, 2, 3)


def test_parse_version_single() -> None:
    assert _parse_version("5") == (5,)


def test_parse_version_malformed() -> None:
    assert _parse_version("abc") == (0,)


def test_parse_version_empty() -> None:
    assert _parse_version("") == (0,)


def test_parse_version_mixed_malformed() -> None:
    assert _parse_version("1.abc.3") == (0,)


# ---------------------------------------------------------------------------
# _copy_leveldb_atomic
# ---------------------------------------------------------------------------


def test_copy_leveldb_atomic_success(tmp_path: Path) -> None:
    src = tmp_path / "src_db"
    src.mkdir()
    (src / "MANIFEST").write_text("data")
    (src / "000001.ldb").write_text("ldb")

    dst = tmp_path / "dst_db"
    copy_atomic(src, dst)

    assert dst.exists()
    assert (dst / "MANIFEST").read_text() == "data"
    assert (dst / "000001.ldb").read_text() == "ldb"
    assert not (tmp_path / "dst_db.tmp").exists()


def test_copy_leveldb_atomic_failure_dst_untouched(tmp_path: Path) -> None:
    src = tmp_path / "src_db"
    src.mkdir()
    (src / "file.txt").write_text("new")

    dst = tmp_path / "dst_db"
    dst.mkdir()
    (dst / "original.txt").write_text("original")
    with (
        patch("shutil.copytree", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        copy_atomic(src, dst)

    # dst must be untouched
    assert (dst / "original.txt").read_text() == "original"
    assert not (dst / "file.txt").exists()


def test_copy_leveldb_does_not_remove_unrelated_temp_directory(tmp_path: Path) -> None:
    src = tmp_path / "src_db"
    src.mkdir()
    (src / "a.txt").write_text("a")

    dst = tmp_path / "dst_db"
    # Simulate a leftover .tmp from a previous failed attempt
    tmp_dir = tmp_path / "dst_db.tmp"
    tmp_dir.mkdir()
    (tmp_dir / "stale.txt").write_text("stale")
    copy_atomic(src, dst)

    assert dst.exists()
    assert (dst / "a.txt").read_text() == "a"
    assert (tmp_dir / "stale.txt").read_text() == "stale"


# ---------------------------------------------------------------------------
# _sync_file
# ---------------------------------------------------------------------------


def test_sync_file_src_newer_copies_to_dst(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=2000.0)
    _write_file(dst, "sync", mtime=1000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst)

    assert dst.read_text() == "profile"


def test_sync_file_dst_newer_copies_to_src(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=1000.0)
    _write_file(dst, "sync", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst)

    assert src.read_text() == "sync"


def test_sync_file_equal_mtime_no_copy(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=1500.0)
    _write_file(dst, "sync", mtime=1500.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst)

    # Neither file should be overwritten
    assert src.read_text() == "profile"
    assert dst.read_text() == "sync"


def test_sync_file_missing_dst_creates_it(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "deep" / "nested" / "Bookmarks"
    _write_file(src, "hello", mtime=1000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst)

    assert dst.exists()
    assert dst.read_text() == "hello"


def test_sync_file_push_only_copies_profile_to_sync(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=2000.0)
    _write_file(dst, "sync", mtime=1000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst, direction="push")

    assert dst.read_text() == "profile"
    assert src.read_text() == "profile"


def test_sync_file_pull_only_copies_sync_to_profile(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=1000.0)
    _write_file(dst, "sync", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst, direction="pull")

    assert src.read_text() == "sync"
    assert dst.read_text() == "sync"


def test_sync_file_push_skips_when_sync_is_newer(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=1000.0)
    _write_file(dst, "sync", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst, direction="push")

    # sync is newer but direction is push — no copy should happen
    assert dst.read_text() == "sync"
    assert src.read_text() == "profile"


def test_sync_file_pull_skips_when_profile_is_newer(tmp_path: Path) -> None:
    src = tmp_path / "src" / "Bookmarks"
    dst = tmp_path / "dst" / "Bookmarks"
    _write_file(src, "profile", mtime=2000.0)
    _write_file(dst, "sync", mtime=1000.0)
    engine = _make_engine(tmp_path)
    engine._sync_file(src, dst, direction="pull")

    # profile is newer but direction is pull — no copy should happen
    assert src.read_text() == "profile"
    assert dst.read_text() == "sync"


def test_sync_all_uses_direction_from_config(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    _write_file(profile / "Bookmarks", "profile-data", mtime=2000.0)
    _write_file(profile / "Preferences", "{}", mtime=2000.0)

    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()

    browser = _make_browser(name="TestBrowser", installed=True, running=False, profiles=[profile])
    engine = _make_engine(sync_folder, browsers=[browser])

    directions = {"TestBrowser": {"Default": "push"}}
    with (
        patch("src.config.get_enabled_browsers", return_value={"TestBrowser": True}),
        patch("src.config.get_enabled_profiles", return_value={"TestBrowser": ["Default"]}),
        patch("src.config.get_profile_directions", return_value=directions),
    ):
        engine.sync_all()

    # Push: profile data → sync_dir
    assert (sync_folder / SYNC_DIR_NAME / "Bookmarks").read_text() == "profile-data"
    # Profile itself must not be overwritten (push skips reverse copy)
    assert (profile / "Bookmarks").read_text() == "profile-data"


# ---------------------------------------------------------------------------
# _sync_extensions (version-based)
# ---------------------------------------------------------------------------


def _make_ext_version_dir(
    base: Path,
    ext_id: str,
    version: str,
    manifest_version: str | None = None,
    *,
    webstore: bool = False,
) -> Path:
    """Create Extensions/<ext_id>/<version>/ with optional manifest.json.

    If webstore=True, creates _metadata/verified_contents.json to simulate
    a Web Store extension. Default is False (unpacked/developer extension).
    """
    ver_dir = base / "Extensions" / ext_id / version
    ver_dir.mkdir(parents=True, exist_ok=True)
    if manifest_version is not None:
        (ver_dir / "manifest.json").write_text(
            json.dumps({"version": manifest_version, "name": f"Test Extension {ext_id[:8]}"}),
            encoding="utf-8",
        )
    if webstore:
        # Create verified_contents.json to simulate Web Store extension
        metadata_dir = ver_dir / "_metadata"
        metadata_dir.mkdir(parents=True, exist_ok=True)
        (metadata_dir / "verified_contents.json").write_text(
            json.dumps([{"description": "test"}]), encoding="utf-8"
        )
    return ver_dir


def test_best_extension_version_uses_manifest_and_directory_fallback(tmp_path: Path) -> None:
    _make_ext_version_dir(tmp_path, "ext", "1.0.0_0")
    newest = _make_ext_version_dir(tmp_path, "ext", "2.0.0_0", "3.0.0")
    _make_ext_version_dir(tmp_path, "ext", "2.5.0_0")
    assert _best_version_dir(tmp_path / "Extensions" / "ext") == newest
    assert _best_version_dir(tmp_path / "missing") is None


# ---------------------------------------------------------------------------
# _sync_leveldb_dir (mtime-based)
# ---------------------------------------------------------------------------


def _make_leveldb_unit(base: Path, subpath: str, name: str, content: str, mtime: float) -> Path:
    unit = base / subpath / name
    unit.mkdir(parents=True, exist_ok=True)
    f = unit / "data.ldb"
    f.write_text(content)
    os.utime(f, (mtime, mtime))
    return unit


def test_sync_leveldb_dir_profile_newer_copies_to_sync(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync = tmp_path / "sync"
    _make_leveldb_unit(profile, "Local Extension Settings", "unit1", "profile-data", 2000.0)
    _make_leveldb_unit(sync, "Local Extension Settings", "unit1", "sync-data", 1000.0)
    sync_dir(profile, sync, "Local Extension Settings")

    assert (sync / "Local Extension Settings" / "unit1" / "data.ldb").read_text() == "profile-data"


def test_sync_leveldb_dir_sync_newer_copies_to_profile(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync = tmp_path / "sync"
    _make_leveldb_unit(profile, "Local Extension Settings", "unit1", "profile-data", 1000.0)
    _make_leveldb_unit(sync, "Local Extension Settings", "unit1", "sync-data", 2000.0)
    sync_dir(profile, sync, "Local Extension Settings")

    assert (profile / "Local Extension Settings" / "unit1" / "data.ldb").read_text() == "sync-data"


def test_sync_leveldb_dir_equal_mtime_no_copy(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync = tmp_path / "sync"
    _make_leveldb_unit(profile, "Sync Extension Settings", "unit1", "p", 1500.0)
    _make_leveldb_unit(sync, "Sync Extension Settings", "unit1", "s", 1500.0)
    sync_dir(profile, sync, "Sync Extension Settings")

    # No overwrite — each side retains original content
    assert (profile / "Sync Extension Settings" / "unit1" / "data.ldb").read_text() == "p"
    assert (sync / "Sync Extension Settings" / "unit1" / "data.ldb").read_text() == "s"


def test_diagnostic_log_cannot_overwrite_newer_storage(tmp_path: Path) -> None:
    profile, sync = tmp_path / "profile", tmp_path / "sync"
    local = _make_leveldb_unit(profile, "Local Storage", "leveldb", "old", 1000)
    remote = _make_leveldb_unit(sync, "Local Storage", "leveldb", "recent", 2000)
    _write_file(local / "LOG", "browser started", mtime=3000)
    _make_engine(tmp_path).sync_browser_profile(profile, sync)
    assert (remote / "data.ldb").read_text() == "recent"
    assert (local / "data.ldb").read_text() == "recent"


def test_extension_alias_translation_preserves_preference_age(tmp_path: Path) -> None:
    from src import config

    profile, current = tmp_path / "Default", tmp_path / "current"
    alias, canonical = "a" * 32, "b" * 32
    browser = _make_browser(profiles=[profile])
    browser.ext_id_aliases = {alias: canonical}
    config.set_enabled_profiles({browser.name: [profile.name]})
    for path, ext_id, value, mtime in (
        (current / "preferences.json", canonical, "old", 1000),
        (profile / "Preferences", alias, "recent", 2000),
    ):
        prefs = {"homepage": value, "extensions": {"pinned_extensions": [ext_id]}}
        _write_file(path, json.dumps(prefs), mtime=mtime)
    _make_engine(tmp_path, [browser]).sync_all()
    assert json.loads((profile / "Preferences").read_bytes())["homepage"] == "recent"
    saved = json.loads((current / "preferences.json").read_bytes())
    assert saved["homepage"] == "recent"
    assert saved["extensions"]["pinned_extensions"] == [canonical]


def test_sync_leveldb_dir_empty_dir(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync = tmp_path / "sync"
    # Empty LevelDB dir (no files) — mtime is 0.0, no copy expected
    unit = profile / "Local Extension Settings" / "empty_unit"
    unit.mkdir(parents=True, exist_ok=True)
    # Should not raise
    sync_dir(profile, sync, "Local Extension Settings")


# ---------------------------------------------------------------------------
# sync_browser_profile
# ---------------------------------------------------------------------------


def test_sync_browser_profile_syncs_plain_files(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()

    _write_file(profile / "Bookmarks", '{"roots":{}}', mtime=2000.0)
    _write_file(
        profile / "Preferences",
        json.dumps(
            {
                "enable_do_not_track": True,
                "settings": {},
                "browser": {"theme": {"is_grayscale2": True}},
                "devtools": {"preferences": {"resources-cookies-expanded": "true"}},
                "savefile": {"default_directory": "/Users/me/Downloads"},
                "selectfile": {"last_directory": "/Users/me/Desktop"},
                "partition": {"per_host_zoom_levels": {"x.example.com": {"zoom_level": 1}}},
                "profile": {
                    "content_settings": {
                        "exceptions": {
                            "notifications": {"https://example.com:443,*": {"setting": 2}},
                            "http_allowed": {"https://example.com:443,*": {"setting": {}}},
                        }
                    }
                },
            }
        ),
        mtime=2000.0,
    )
    _write_file(profile / "Custom Dictionary.txt", "word1\nword2", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile)

    assert (sync_profile / "Bookmarks").read_text() == '{"roots":{}}'
    saved = json.loads((sync_profile / "preferences.json").read_bytes())
    assert saved.get("enable_do_not_track") is True
    assert saved["browser"]["theme"] == {"is_grayscale2": True}
    assert saved["devtools"]["preferences"] == {"resources-cookies-expanded": "true"}
    assert "settings" not in saved  # not in PREFERENCES_KEYS — must not be copied
    assert "savefile" not in saved
    assert "selectfile" not in saved
    assert "partition" not in saved
    assert "profile" not in saved
    assert not (sync_profile / "Preferences").exists()  # raw file replaced by preferences.json
    assert (sync_profile / "Custom Dictionary.txt").read_text() == "word1\nword2"


def test_sync_browser_profile_updates_webstore_manifest(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    _make_ext_version_dir(
        profile, "wsext1234567890123456789012345", "1.0.0", "1.0.0", webstore=True
    )
    _make_ext_version_dir(
        profile, "localext12345678901234567890123", "1.0.0", "1.0.0", webstore=False
    )
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile)

    assert not (sync_profile / "Extensions").exists()
    import json

    manifest = json.loads((sync_profile / "webstore_extensions.json").read_text())
    assert "wsext1234567890123456789012345" in manifest
    assert "localext12345678901234567890123" not in manifest


def test_sync_browser_profile_does_not_shrink_webstore_manifest(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    existing_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    detected_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    _write_file(
        sync_profile / "webstore_extensions.json",
        json.dumps({existing_id: "Existing Extension"}),
        mtime=2000.0,
    )
    _make_ext_version_dir(profile, detected_id, "1.0.0", "1.0.0", webstore=True)

    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile, direction="push")

    manifest = json.loads((sync_profile / "webstore_extensions.json").read_text())
    assert existing_id in manifest
    assert detected_id in manifest


def test_sync_browser_profile_tracks_alias_data_without_extension_dir(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    alias = "blockjmkbacgjkknlgpkjjiijinjdanf"
    canonical = "cjpalhdlnbpafiamejdnhcphjbkeiagm"

    _write_file(profile / "Preferences", "{}", mtime=2000.0)
    _make_leveldb_unit(profile, "Sync Extension Settings", alias, "ublock-data", 2000.0)

    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(
        profile,
        sync_profile,
        direction="push",
        ext_id_aliases={alias: canonical},
    )

    manifest = json.loads((sync_profile / "webstore_extensions.json").read_text())
    assert canonical in manifest
    assert (sync_profile / "Sync Extension Settings" / alias / "data.ldb").read_text() == (
        "ublock-data"
    )


def test_sync_browser_profile_prunes_orphan_extension_data(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    valid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    orphan = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    _make_ext_version_dir(profile, valid, "1.0.0", "1.0.0", webstore=True)
    _make_leveldb_unit(profile, "Local Extension Settings", valid, "valid-data", 2000.0)
    _make_leveldb_unit(profile, "Local Extension Settings", orphan, "orphan-data", 2000.0)
    _make_leveldb_unit(profile, "Sync Extension Settings", orphan, "orphan-sync", 2000.0)
    _write_file(
        profile / "IndexedDB" / f"chrome-extension_{orphan}_0.indexeddb.leveldb" / "data.ldb",
        "orphan-idb",
        mtime=2000.0,
    )
    _write_file(
        profile / "Preferences",
        json.dumps({"extensions": {"pinned_extensions": [valid, orphan]}}),
        mtime=2000.0,
    )

    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile, direction="push")

    assert (sync_profile / "Local Extension Settings" / valid / "data.ldb").read_text() == (
        "valid-data"
    )
    assert not (sync_profile / "Local Extension Settings" / orphan).exists()
    assert not (sync_profile / "Sync Extension Settings" / orphan).exists()
    assert not (
        sync_profile / "IndexedDB" / f"chrome-extension_{orphan}_0.indexeddb.leveldb"
    ).exists()
    saved = json.loads((sync_profile / "preferences.json").read_text())
    assert saved["extensions"]["pinned_extensions"] == [valid, orphan]


def test_sync_browser_profile_respects_unpinning_every_extension(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    existing = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    _write_file(profile / "Preferences", json.dumps({"extensions": {"pinned_extensions": []}}))
    _write_file(
        sync_profile / "preferences.json",
        json.dumps({"extensions": {"pinned_extensions": [existing]}}),
        mtime=1000.0,
    )
    _write_file(sync_profile / "webstore_extensions.json", json.dumps({existing: "Existing"}))

    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile, direction="push")

    saved = json.loads((sync_profile / "preferences.json").read_text())
    assert saved["extensions"]["pinned_extensions"] == []


def test_sync_browser_profile_empty_profile_dir(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()
    # Should not raise on empty profile
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile)
    assert sync_profile.exists()


def test_sync_browser_profile_data_types_extensions_disabled(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    _make_ext_version_dir(profile, "testext", "1.0.0", "1.0.0")
    _write_file(profile / "Bookmarks", "bk", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile, {"extensions": False, "bookmarks": True})

    assert not (sync_profile / "Extensions").exists()
    assert (sync_profile / "Bookmarks").exists()


def test_sync_browser_profile_data_types_bookmarks_disabled(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()
    _write_file(profile / "Bookmarks", "bk", mtime=2000.0)
    _write_file(profile / "Preferences", "{}", mtime=2000.0)
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile, {"bookmarks": False})

    assert not (sync_profile / "Bookmarks").exists()
    assert (sync_profile / "preferences.json").exists()  # always synced


def test_sync_browser_profile_preferences_always_synced(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()
    _write_file(profile / "Preferences", "{}", mtime=2000.0)
    # Even with everything disabled, preferences.json must be written
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(
        profile,
        sync_profile,
        {
            "extensions": False,
            "bookmarks": False,
            "custom_dictionary": False,
            "local_storage": False,
        },
    )

    assert (sync_profile / "preferences.json").exists()


# ---------------------------------------------------------------------------
# sync_all
# ---------------------------------------------------------------------------


def test_sync_all_skips_running_browser(tmp_path: Path) -> None:
    browser = _make_browser(installed=True, running=True)
    engine = _make_engine(tmp_path, browsers=[browser])

    result = engine.sync_all()

    browser.discover_profiles.assert_not_called()
    assert browser.name in result["skipped_running"]


def test_sync_all_skips_uninstalled_browser(tmp_path: Path) -> None:
    browser = _make_browser(installed=False, running=False)
    engine = _make_engine(tmp_path, browsers=[browser])

    engine.sync_all()

    browser.discover_profiles.assert_not_called()


def test_sync_all_processes_installed_idle_browser(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    _write_file(profile / "Bookmarks", '{"roots":{}}', mtime=2000.0)
    _write_file(profile / "Preferences", "{}", mtime=2000.0)

    browser = _make_browser(name="TestBrowser", installed=True, running=False, profiles=[profile])
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()

    engine = _make_engine(sync_folder, browsers=[browser])

    with (
        patch("src.config.get_enabled_browsers", return_value={"TestBrowser": True}),
        patch("src.config.get_enabled_profiles", return_value={"TestBrowser": ["Default"]}),
        patch("src.config.get_profile_directions", return_value={}),
    ):
        engine.sync_all()

    assert (sync_folder / SYNC_DIR_NAME).is_dir()
    assert (sync_folder / SYNC_DIR_NAME / "Bookmarks").read_text() == '{"roots":{}}'


def test_sync_all_no_profiles_found(tmp_path: Path) -> None:
    browser = _make_browser(installed=True, running=False, profiles=[])
    engine = _make_engine(tmp_path, browsers=[browser])
    # Should not raise
    engine.sync_all()


def test_sync_all_skips_disabled_browser(tmp_path: Path) -> None:
    profile = tmp_path / "Default"
    profile.mkdir()
    browser = _make_browser(name="MyBrowser", installed=True, running=False, profiles=[profile])
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()
    engine = _make_engine(sync_folder, browsers=[browser])

    with patch("src.config.get_enabled_browsers", return_value={"MyBrowser": False}):
        engine.sync_all()

    browser.discover_profiles.assert_not_called()


def test_sync_all_filters_profiles(tmp_path: Path) -> None:
    default = tmp_path / "profiles" / "Default"
    profile1 = tmp_path / "profiles" / "Profile 1"
    default.mkdir(parents=True)
    profile1.mkdir(parents=True)
    _write_file(default / "Preferences", "{}", mtime=1000.0)
    _write_file(profile1 / "Preferences", "{}", mtime=1000.0)

    browser = _make_browser(name="TB", installed=True, running=False, profiles=[default, profile1])
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()
    engine = _make_engine(sync_folder, browsers=[browser])

    with patch("src.config.get_enabled_profiles", return_value={"TB": ["Default"]}):
        engine.sync_all()

    assert (sync_folder / SYNC_DIR_NAME / "preferences.json").is_file()


def test_sync_all_pull_only_profile_bypasses_stale_enabled_profiles(tmp_path: Path) -> None:
    profile1 = tmp_path / "profiles" / "Profile 1"
    profile1.mkdir(parents=True)
    _write_file(profile1 / "Preferences", "{}", mtime=1000.0)

    sync_folder = tmp_path / "sync"
    current_dir = sync_folder / SYNC_DIR_NAME
    current_dir.mkdir(parents=True)
    _write_file(current_dir / "Bookmarks", "remote-content", mtime=5000.0)
    _write_file(current_dir / "metadata.json", "{}", mtime=5000.0)

    browser = _make_browser(name="TB", installed=True, running=False, profiles=[profile1])
    engine = _make_engine(sync_folder, browsers=[browser])

    with (
        patch("src.config.get_enabled_browsers", return_value={"TB": True}),
        patch("src.config.get_enabled_profiles", return_value={"TB": ["Default"]}),
        patch("src.config.get_profile_directions", return_value={}),
        patch("src.config.get_profiles_needing_restore", return_value={}),
    ):
        engine.sync_all(
            only_browser="TB",
            only_profile="Profile 1",
            force_direction="pull",
        )

    assert (profile1 / "Bookmarks").read_text() == "remote-content"


# ---------------------------------------------------------------------------
# _install_external_extensions
# ---------------------------------------------------------------------------


def test_install_external_extensions_writes_stubs(tmp_path: Path) -> None:
    sync_profile = tmp_path / "sync_profile"
    sync_profile.mkdir(parents=True)
    ext_dir = tmp_path / "External Extensions"

    (sync_profile / "webstore_extensions.json").write_text(
        json.dumps(["a" * 32, "b" * 32]), encoding="utf-8"
    )

    browser = _make_browser()
    browser.external_extensions_dir.return_value = ext_dir
    with patch("src.sync.extension_install.platform.system", return_value="Linux"):
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])

    assert (ext_dir / f"{'a' * 32}.json").exists()
    assert (ext_dir / f"{'b' * 32}.json").exists()

    data = json.loads((ext_dir / f"{'a' * 32}.json").read_text())
    assert data == {"external_update_url": "https://clients2.google.com/service/update2/crx"}


def test_install_external_extensions_idempotent(tmp_path: Path) -> None:
    sync_profile = tmp_path / "sync_profile"
    sync_profile.mkdir(parents=True)
    ext_dir = tmp_path / "External Extensions"

    (sync_profile / "webstore_extensions.json").write_text(json.dumps(["a" * 32]), encoding="utf-8")

    browser = _make_browser()
    browser.external_extensions_dir.return_value = ext_dir
    with patch("src.sync.extension_install.platform.system", return_value="Linux"):
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])
        # Write custom content to simulate an existing stub
        (ext_dir / f"{'a' * 32}.json").write_text('{"custom": true}', encoding="utf-8")
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])

    # Must not overwrite existing stub
    assert json.loads((ext_dir / f"{'a' * 32}.json").read_text()) == {"custom": True}


def test_install_external_extensions_no_extensions_dir(tmp_path: Path) -> None:
    sync_profile = tmp_path / "sync_profile"
    sync_profile.mkdir()
    ext_dir = tmp_path / "External Extensions"

    browser = _make_browser()
    browser.external_extensions_dir.return_value = ext_dir
    # Should not raise when no manifest exists; ext_dir must not be created
    with patch("src.sync.extension_install.platform.system", return_value="Linux"):
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])
    assert not ext_dir.exists()


def test_install_external_extensions_macos_writes_stubs(tmp_path: Path) -> None:
    sync_profile = tmp_path / "sync_profile"
    sync_profile.mkdir(parents=True)

    (sync_profile / "webstore_extensions.json").write_text(
        json.dumps(["a" * 32, "b" * 32]), encoding="utf-8"
    )

    browser = _make_browser()
    ext_dir = tmp_path / "External Extensions"
    browser.external_extensions_dir.return_value = ext_dir

    with patch("src.sync.extension_install.platform.system", return_value="Darwin"):
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])

    assert (ext_dir / f"{'a' * 32}.json").exists()
    assert (ext_dir / f"{'b' * 32}.json").exists()


def test_install_external_extensions_macos_releases_old_policy(tmp_path: Path) -> None:
    sync_profile = tmp_path / "sync_profile"
    sync_profile.mkdir(parents=True)
    ext_dir = tmp_path / "External Extensions"
    _write_file(ext_dir / "stale.json", "{}")

    (sync_profile / "webstore_extensions.json").write_text(
        json.dumps(["a" * 32, "b" * 32]), encoding="utf-8"
    )

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(
            returncode=0,
            stdout="com.chromium-profile-syncer.helium.extension-forcelist",
        )

    browser = _make_browser(name="Helium")
    browser.external_extensions_dir.return_value = ext_dir
    browser.macos_policy_domain.return_value = "net.imput.helium"

    with (
        patch("src.sync.extension_install.platform.system", return_value="Darwin"),
        patch("src.sync.extension_install.subprocess.run", side_effect=fake_run),
        patch("src.config.CONFIG_DIR", tmp_path / "config"),
    ):
        install_external_extensions(sync_profile, browser, ungoogled_only_ext_ids=[])

    assert [
        "profiles",
        "remove",
        "-identifier",
        "com.chromium-profile-syncer.helium.extension-forcelist",
    ] in calls
    assert not any(command[0] == "open" for command in calls)
    assert (ext_dir / "stale.json").exists()
    assert (ext_dir / f"{'a' * 32}.json").exists()


def test_sync_all_registers_external_extensions(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    ext_dir = tmp_path / "Ext"
    # Create a Web Store extension (will be registered but not synced)
    _make_ext_version_dir(profile, "a" * 32, "1.0.0", "1.0.0", webstore=True)
    _write_file(profile / "Preferences", "{}", mtime=1000.0)

    browser = _make_browser(name="TB", installed=True, running=False, profiles=[profile])
    browser.external_extensions_dir.return_value = ext_dir

    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()
    engine = _make_engine(sync_folder, browsers=[browser])

    with (
        patch("src.config.get_enabled_browsers", return_value={"TB": True}),
        patch("src.config.get_enabled_profiles", return_value={"TB": ["Default"]}),
        patch("src.config.get_profile_directions", return_value={}),
        patch("src.sync.extension_install.platform.system", return_value="Linux"),
    ):
        engine.sync_all()

    assert (ext_dir / f"{'a' * 32}.json").exists()


# ---------------------------------------------------------------------------
# Never-sync files excluded
# ---------------------------------------------------------------------------


def test_never_sync_files_excluded(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()

    for name in NEVER_SYNC:
        content = '{"sensitive": true}' if name == "Secure Preferences" else "sensitive"
        _write_file(profile / name, content, mtime=9999.0)
    _write_file(profile / "Bookmarks", "safe", mtime=9999.0)
    engine = _make_engine(tmp_path)
    engine.sync_browser_profile(profile, sync_profile)

    # None of the sensitive files should appear in sync
    for name in NEVER_SYNC:
        assert not (sync_profile / name).exists(), f"{name} should not be synced"

    # Bookmarks must be synced
    assert (sync_profile / "Bookmarks").exists()


# ---------------------------------------------------------------------------
# Full round-trip integration test
# ---------------------------------------------------------------------------


def test_full_round_trip(tmp_path: Path) -> None:
    """Write profile files → sync to current/ → modify current/ → restore → verify updated."""
    profile = tmp_path / "profile"
    profile.mkdir()
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()

    bk_profile = profile / "Bookmarks"
    _write_file(bk_profile, "v1", mtime=1000.0)

    browser = _make_browser(name="Chrome", installed=True, running=False, profiles=[profile])
    engine = _make_engine(sync_folder, browsers=[browser])

    with (
        patch("src.config.get_enabled_browsers", return_value={"Chrome": True}),
        patch("src.config.get_enabled_profiles", return_value={"Chrome": [profile.name]}),
        patch("src.config.get_profile_directions", return_value={}),
    ):
        engine.sync_all()

    # Verify current/ contains Bookmarks v1
    current_dir = sync_folder / SYNC_DIR_NAME
    assert current_dir.is_dir()
    assert (current_dir / "Bookmarks").read_text() == "v1"

    # Step 2: simulate remote change — directly write v2 into current/
    _write_file(current_dir / "Bookmarks", "v2", mtime=3000.0)

    # Step 3: restore from sync folder (simulates watcher-triggered pull)
    engine.restore_profile_from_backup(profile, current_dir)

    # Verify profile was updated with v2
    assert bk_profile.read_text() == "v2"


def test_sync_all_pulls_remote_newer_into_profile(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    _write_file(profile / "Bookmarks", "old-local", mtime=1000.0)
    _write_file(profile / "Preferences", "{}", mtime=1000.0)

    sync_folder = tmp_path / "sync"
    current_dir = sync_folder / SYNC_DIR_NAME
    current_dir.mkdir(parents=True)
    _write_file(current_dir / "Bookmarks", "remote-new", mtime=5000.0)
    _write_file(current_dir / "metadata.json", "{}", mtime=5000.0)

    browser = _make_browser(name="TB", installed=True, running=False, profiles=[profile])
    engine = _make_engine(sync_folder, browsers=[browser])

    with (
        patch("src.config.get_enabled_browsers", return_value={"TB": True}),
        patch("src.config.get_enabled_profiles", return_value={"TB": [profile.name]}),
        patch("src.config.get_profile_directions", return_value={}),
    ):
        engine.sync_all()

    assert (profile / "Bookmarks").read_text() == "remote-new"
    assert (current_dir / "Bookmarks").read_text() == "remote-new"


def test_sync_all_with_empty_config_skips_browser(tmp_path: Path) -> None:
    """When config has no entry for a browser, sync_all skips it entirely."""
    default = tmp_path / "profiles" / "Default"
    profile1 = tmp_path / "profiles" / "Profile 1"
    profile2 = tmp_path / "profiles" / "Profile 2"

    for p in [default, profile1, profile2]:
        p.mkdir(parents=True)
        _write_file(p / "Preferences", "{}", mtime=1000.0)

    browser = _make_browser(
        name="Chrome", installed=True, running=False, profiles=[default, profile1, profile2]
    )
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir()
    engine = _make_engine(sync_folder, browsers=[browser])

    # Config is empty (no enabled_profiles entry for Chrome)
    with (
        patch("src.config.get_enabled_browsers", return_value={}),
        patch("src.config.get_enabled_profiles", return_value={}),
        patch("src.config.get_profile_directions", return_value={}),
    ):
        engine.sync_all()

    # No profiles should be synced when browser has no config entry
    assert not (sync_folder / SYNC_DIR_NAME).exists()


def test_restore_only_deletes_items_present_in_backup(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()
    sync_profile.mkdir()

    # Backup has: Bookmarks + extension metadata/settings
    _write_file(sync_profile / "Bookmarks", "from-backup", mtime=2000.0)
    _write_file(sync_profile / "webstore_extensions.json", json.dumps({"abc": "ABC"}), mtime=2000.0)
    les = sync_profile / "Local Extension Settings" / "abc"
    les.mkdir(parents=True)
    (les / "data").write_text("ext-data")
    (sync_profile / "Extensions" / "abc" / "1.0").mkdir(parents=True)

    # Profile has Bookmarks (old), LES (old), Extensions (keep!), Other (keep!)
    _write_file(profile / "Bookmarks", "old", mtime=1000.0)
    old_les = profile / "Local Extension Settings" / "abc"
    old_les.mkdir(parents=True)
    (old_les / "data").write_text("old-ext-data")
    (profile / "Extensions" / "ext123" / "1.0").mkdir(parents=True)
    _write_file(profile / "Other File.txt", "keep-me", mtime=1000.0)
    _write_file(profile / "Preferences", "{}", mtime=1000.0)

    engine = _make_engine(tmp_path)
    engine.restore_profile_from_backup(profile, sync_profile)

    # Items from backup: replaced
    assert (profile / "Bookmarks").read_text() == "from-backup"
    assert (profile / "Local Extension Settings" / "abc" / "data").read_text() == "ext-data"
    # Items NOT in backup: untouched
    assert (profile / "Extensions" / "ext123" / "1.0").exists()
    assert (profile / "Other File.txt").read_text() == "keep-me"
    assert not (profile / "webstore_extensions.json").exists()


def test_restore_preserves_local_extension_settings_in_preferences(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sync_profile = tmp_path / "sync_profile"
    profile.mkdir()
    sync_profile.mkdir()

    ext_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    _make_ext_version_dir(profile, ext_id, "1.0.0", "1.0.0", webstore=True)
    extension_settings = {
        ext_id: {
            "active_permissions": {"api": ["storage"]},
            "manifest": {"name": "Fake Extension", "version": "1.0.0"},
            "path": f"Extensions/{ext_id}/1.0.0",
            "state": 1,
        }
    }
    _write_file(
        profile / "Preferences",
        json.dumps({"extensions": {"settings": extension_settings}}),
        mtime=1000.0,
    )
    _write_file(
        sync_profile / "preferences.json",
        json.dumps({"extensions": {"pinned_extensions": [ext_id]}}),
        mtime=2000.0,
    )

    engine = _make_engine(tmp_path)
    engine.restore_profile_from_backup(profile, sync_profile, {"extensions": True})

    restored = json.loads((profile / "Preferences").read_bytes())
    assert restored["extensions"]["settings"] == extension_settings
    assert restored["extensions"]["pinned_extensions"] == [ext_id]


# ---------------------------------------------------------------------------
# _extract_search_shortcuts / _restore_search_shortcuts
# ---------------------------------------------------------------------------


def _make_web_data(
    path: Path,
    rows: list[dict],
    metadata: dict[str, str] | None = None,
) -> None:
    """Create a minimal Web Data SQLite file with a keywords table.

    *metadata* optionally creates a keywords_metadata key-value table and
    pre-populates it with the supplied entries.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE keywords (
            id INTEGER PRIMARY KEY,
            short_name VARCHAR NOT NULL,
            keyword VARCHAR NOT NULL,
            favicon_url VARCHAR NOT NULL DEFAULT '',
            url VARCHAR NOT NULL,
            safe_for_autoreplace INTEGER DEFAULT 0,
            originating_url VARCHAR DEFAULT '',
            date_created INTEGER DEFAULT 0,
            usage_count INTEGER DEFAULT 0,
            input_encodings VARCHAR DEFAULT 'UTF-8',
            suggest_url VARCHAR DEFAULT '',
            prepopulate_id INTEGER DEFAULT 0,
            created_by_policy INTEGER DEFAULT 0,
            last_modified INTEGER DEFAULT 0,
            sync_guid VARCHAR DEFAULT '',
            alternate_urls VARCHAR DEFAULT '[]',
            image_url VARCHAR DEFAULT '',
            search_url_post_params VARCHAR DEFAULT '',
            suggest_url_post_params VARCHAR DEFAULT '',
            image_url_post_params VARCHAR DEFAULT '',
            new_tab_url VARCHAR DEFAULT '',
            last_visited INTEGER DEFAULT 0,
            created_from_play_api INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            starter_pack_id INTEGER DEFAULT 0,
            enforced_by_policy INTEGER DEFAULT 0,
            featured_by_policy INTEGER DEFAULT 0,
            url_hash BLOB
        )
        """
    )
    for row in rows:
        conn.execute(
            """
            INSERT INTO keywords
                (short_name, keyword, url, prepopulate_id, is_active,
                 sync_guid, safe_for_autoreplace, input_encodings, alternate_urls,
                 date_created, last_modified)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["short_name"],
                row["keyword"],
                row["url"],
                row.get("prepopulate_id", 0),
                row.get("is_active", 1),
                row.get("sync_guid", ""),
                row.get("safe_for_autoreplace", 0),
                row.get("input_encodings", "UTF-8"),
                row.get("alternate_urls", "[]"),
                row.get("date_created", 0),
                row.get("last_modified", 0),
            ),
        )
    if metadata is not None:
        conn.execute(
            "CREATE TABLE keywords_metadata (key VARCHAR NOT NULL UNIQUE, value LONGVARCHAR)"
        )
        for k, v in metadata.items():
            conn.execute("INSERT INTO keywords_metadata (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def test_invalid_shortcut_snapshot_does_not_clear_keywords(tmp_path: Path) -> None:
    profile, sync = tmp_path / "Default", tmp_path / "sync"
    original = {"keyword": "keep", "short_name": "Keep", "url": "https://example.invalid"}
    _make_web_data(profile / "Web Data", [original])
    _write_file(sync / "search_shortcuts.json", "{}")
    with (
        patch("src.sync.shortcuts.platform.system", return_value="Linux"),
        pytest.raises(ValueError),
    ):
        _make_engine(tmp_path).restore_profile_from_backup(profile, sync)
    conn = sqlite3.connect(profile / "Web Data")
    try:
        assert conn.execute("SELECT keyword FROM keywords").fetchall() == [("keep",)]
    finally:
        conn.close()


def test_shortcuts_in_profile_with_hash_in_path(tmp_path: Path) -> None:
    profile = tmp_path / "name#1" / "Default"
    row = {"keyword": "keep", "short_name": "Keep", "url": "https://example.invalid"}
    _make_web_data(profile / "Web Data", [row])
    extract_search_shortcuts(profile, tmp_path)
    assert json.loads((tmp_path / "search_shortcuts.json").read_text())[0]["keyword"] == "keep"
    assert not (tmp_path / "name").exists()


def test_extract_search_shortcuts_stores_sync_guid(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "yt",
                "short_name": "YouTube",
                "url": "https://yt.com/?q={searchTerms}",
                "sync_guid": "stable-guid-yt",
            }
        ],
    )
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    assert len(data) == 1
    assert data[0]["sync_guid"] == "stable-guid-yt"


def test_extract_search_shortcuts_excludes_prepopulated(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "custom",
                "short_name": "Custom",
                "url": "https://c.com/?q={searchTerms}",
                "prepopulate_id": 0,
            },
            {
                "keyword": "google",
                "short_name": "Google",
                "url": "https://g.com/?q={searchTerms}",
                "prepopulate_id": 1,
            },
        ],
    )
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    assert len(data) == 1
    assert data[0]["keyword"] == "custom"


def test_restore_search_shortcuts_uses_sync_guid(tmp_path: Path) -> None:
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "yt",
                    "short_name": "YouTube",
                    "url": "https://yt.com/?q={searchTerms}",
                    "sync_guid": "my-stable-guid",
                }
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    row = conn.execute("SELECT sync_guid FROM keywords WHERE keyword='yt'").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == "my-stable-guid"


def test_restore_search_shortcuts_empty_guid_when_missing(tmp_path: Path) -> None:
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "yt",
                    "short_name": "YouTube",
                    "url": "https://yt.com/?q={searchTerms}",
                }
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    row = conn.execute("SELECT sync_guid FROM keywords WHERE keyword='yt'").fetchone()
    conn.close()
    assert row is not None
    # Empty sync_guid keeps the engine local-only (not subject to sync deletion).
    assert row[0] == ""


def test_extract_search_shortcuts_marks_default(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "gru",
                "short_name": "Google RU",
                "url": "https://g.ru/?q={searchTerms}",
                "sync_guid": "default-guid-123",
            },
            {
                "keyword": "yt",
                "short_name": "YouTube",
                "url": "https://yt.com/?q={searchTerms}",
                "sync_guid": "other-guid-456",
            },
        ],
    )
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "Preferences").write_text(
        json.dumps({"default_search_provider": {"guid": "default-guid-123"}}),
        encoding="utf-8",
    )
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    by_keyword = {s["keyword"]: s for s in data}
    assert by_keyword["gru"]["is_default"] is True
    assert by_keyword["yt"]["is_default"] is False


def test_extract_search_shortcuts_adopts_prefs_guid_when_db_guid_empty(tmp_path: Path) -> None:
    """Default engine with empty sync_guid in DB should adopt the guid from Preferences."""
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "gru",
                "short_name": "Google RU",
                "url": "https://g.ru/?q={searchTerms}",
                "sync_guid": "",
            },
            {
                "keyword": "yt",
                "short_name": "YouTube",
                "url": "https://yt.com/?q={searchTerms}",
                "sync_guid": "",
            },
        ],
    )
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "Preferences").write_text(
        json.dumps(
            {
                "default_search_provider": {"guid": "known-guid-from-prefs"},
                "default_search_provider_data": {
                    "mirrored_template_url_data": {"url": "https://g.ru/?q={searchTerms}"},
                },
            }
        ),
        encoding="utf-8",
    )
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    by_keyword = {s["keyword"]: s for s in data}
    # Guid from Preferences is adopted when the DB row has no guid.
    assert by_keyword["gru"]["sync_guid"] == "known-guid-from-prefs"
    assert by_keyword["gru"]["is_default"] is True
    # Non-default engine stays without a guid.
    assert by_keyword["yt"]["sync_guid"] == ""
    assert by_keyword["yt"]["is_default"] is False


def test_extract_search_shortcuts_marks_default_when_prefs_guid_empty(tmp_path: Path) -> None:
    """If Preferences has no guid, the default engine is identified by URL match only."""
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "gru",
                "short_name": "Google RU",
                "url": "https://g.ru/?q={searchTerms}",
                "sync_guid": "",
            },
            {
                "keyword": "yt",
                "short_name": "YouTube",
                "url": "https://yt.com/?q={searchTerms}",
                "sync_guid": "",
            },
        ],
    )
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "Preferences").write_text(
        json.dumps(
            {
                "default_search_provider": {"guid": ""},
                "default_search_provider_data": {
                    "mirrored_template_url_data": {"url": "https://g.ru/?q={searchTerms}"},
                },
            }
        ),
        encoding="utf-8",
    )
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    by_keyword = {s["keyword"]: s for s in data}
    assert by_keyword["gru"]["is_default"] is True
    assert by_keyword["gru"]["sync_guid"] == ""  # no guid to adopt
    assert by_keyword["yt"]["is_default"] is False


def test_extract_search_shortcuts_no_webdata_preserves_existing_json(tmp_path: Path) -> None:
    """Missing Web Data does not wipe the existing search_shortcuts.json."""
    existing = [
        {
            "keyword": "gru",
            "short_name": "Google Russia",
            "url": "https://gru.com",
            "is_default": True,
            "sync_guid": "gru-guid",
            "prepopulate_id": 0,
            "is_active": 1,
            "date_created": 0,
            "last_modified": 0,
            "safe_for_autoreplace": 0,
            "input_encodings": "UTF-8",
            "alternate_urls": "[]",
            "favicon_url": "",
            "suggest_url": "",
        }
    ]
    (tmp_path / "search_shortcuts.json").write_text(json.dumps(existing), encoding="utf-8")

    profile = tmp_path / "profile_no_webdata"  # no Web Data file here
    extract_search_shortcuts(profile, tmp_path)

    data = json.loads((tmp_path / "search_shortcuts.json").read_text())
    assert len(data) == 1
    assert data[0]["keyword"] == "gru", "existing JSON must be untouched when Web Data is missing"


def test_sync_browser_profile_both_pulls_when_remote_ts_newer(tmp_path: Path) -> None:
    """In 'both', remote JSON with higher last_modified wins over local DB."""
    sf = tmp_path / "sync"
    (sf / SYNC_DIR_NAME).mkdir(parents=True)
    sync_profile = sf / SYNC_DIR_NAME
    existing = [
        {
            "keyword": "gru",
            "short_name": "GRU",
            "url": "https://gru.com",
            "is_default": True,
            "sync_guid": "gru-guid",
            "prepopulate_id": 0,
            "is_active": 1,
            "date_created": 0,
            "last_modified": 500,
            "safe_for_autoreplace": 0,
            "input_encodings": "UTF-8",
            "alternate_urls": "[]",
            "favicon_url": "",
            "suggest_url": "",
        }
    ]
    shortcuts_json = sf / SYNC_DIR_NAME / "search_shortcuts.json"
    shortcuts_json.write_text(json.dumps(existing), encoding="utf-8")

    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "bing",
                "short_name": "Bing",
                "url": "https://bing.com/?q={searchTerms}",
                "last_modified": 100,
            }
        ],
    )
    (profile / "Preferences").write_text("{}", encoding="utf-8")

    engine = _make_engine(sf)
    engine.sync_browser_profile(profile, sync_profile, direction="both")

    data = json.loads(shortcuts_json.read_text())
    keywords = {s["keyword"] for s in data}
    assert "gru" in keywords, "remote shortcut must survive when its ts is newer"
    assert "bing" not in keywords, "stale local DB must not overwrite newer remote JSON"


def test_sync_browser_profile_both_pushes_when_local_ts_newer(tmp_path: Path) -> None:
    """In 'both', local DB with higher last_modified overwrites remote JSON."""
    sf = tmp_path / "sync"
    (sf / SYNC_DIR_NAME).mkdir(parents=True)
    sync_profile = sf / SYNC_DIR_NAME
    shortcuts_json = sf / SYNC_DIR_NAME / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "old",
                    "short_name": "Old",
                    "url": "https://old.com",
                    "is_default": False,
                    "sync_guid": "",
                    "prepopulate_id": 0,
                    "is_active": 1,
                    "date_created": 0,
                    "last_modified": 100,
                    "safe_for_autoreplace": 0,
                    "input_encodings": "UTF-8",
                    "alternate_urls": "[]",
                    "favicon_url": "",
                    "suggest_url": "",
                }
            ]
        ),
        encoding="utf-8",
    )

    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "new",
                "short_name": "New",
                "url": "https://new.com/?q={searchTerms}",
                "last_modified": 500,
            }
        ],
    )
    (profile / "Preferences").write_text("{}", encoding="utf-8")

    engine = _make_engine(sf)
    engine.sync_browser_profile(profile, sync_profile, direction="both")

    data = json.loads(shortcuts_json.read_text())
    keywords = {s["keyword"] for s in data}
    assert "new" in keywords, "local-ts-newer 'both' must push to JSON"
    assert "old" not in keywords, "local-ts-newer 'both' must replace stale JSON"


def test_sync_browser_profile_both_skips_when_content_equal(tmp_path: Path) -> None:
    """Identical JSON and DB content → no write."""
    sf = tmp_path / "sync"
    (sf / SYNC_DIR_NAME).mkdir(parents=True)
    sync_profile = sf / SYNC_DIR_NAME

    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [
            {
                "keyword": "a",
                "short_name": "A",
                "url": "https://a.com/?q={searchTerms}",
                "last_modified": 100,
            }
        ],
    )
    (profile / "Preferences").write_text("{}", encoding="utf-8")

    shortcuts_json = sf / SYNC_DIR_NAME / "search_shortcuts.json"
    from src.sync.shortcuts import snapshot_shortcuts

    shortcuts_json.write_text(json.dumps(snapshot_shortcuts(profile)), encoding="utf-8")
    mtime_before = shortcuts_json.stat().st_mtime_ns

    engine = _make_engine(sf)
    engine.sync_browser_profile(profile, sync_profile, direction="both")

    assert shortcuts_json.stat().st_mtime_ns == mtime_before, "equal content must not rewrite JSON"


def test_sync_browser_profile_push_direction_does_extract_shortcuts(tmp_path: Path) -> None:
    """In 'push' direction the local browser's shortcuts overwrite the JSON."""
    sf = tmp_path / "sync"
    (sf / SYNC_DIR_NAME).mkdir(parents=True)
    sync_profile = sf / SYNC_DIR_NAME
    shortcuts_json = sf / SYNC_DIR_NAME / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "old",
                    "short_name": "Old",
                    "url": "https://old.com",
                    "is_default": False,
                    "sync_guid": "",
                    "prepopulate_id": 0,
                    "is_active": 1,
                    "date_created": 0,
                    "last_modified": 0,
                    "safe_for_autoreplace": 0,
                    "input_encodings": "UTF-8",
                    "alternate_urls": "[]",
                    "favicon_url": "",
                    "suggest_url": "",
                }
            ]
        ),
        encoding="utf-8",
    )

    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [{"keyword": "new", "short_name": "New", "url": "https://new.com/?q={searchTerms}"}],
    )
    (profile / "Preferences").write_text("{}", encoding="utf-8")

    engine = _make_engine(sf)
    engine.sync_browser_profile(profile, sync_profile, direction="push")

    data = json.loads(shortcuts_json.read_text())
    keywords = {s["keyword"] for s in data}
    assert "new" in keywords
    assert "old" not in keywords, "push must overwrite JSON with local shortcuts"


def test_restore_search_shortcuts_preserves_stored_guid_and_updates_preferences(
    tmp_path: Path,
) -> None:
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "gru",
                    "short_name": "Google RU",
                    "url": "https://g.ru/?q={searchTerms}",
                    "sync_guid": "old-guid",
                    "is_default": True,
                },
                {
                    "keyword": "yt",
                    "short_name": "YouTube",
                    "url": "https://yt.com/?q={searchTerms}",
                    "sync_guid": "yt-guid",
                    "is_default": False,
                },
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    prefs_path = profile / "Preferences"
    prefs_path.write_text(
        json.dumps({"default_search_provider": {"guid": "old-prefs-guid"}}),
        encoding="utf-8",
    )
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    rows = {r[0]: r[1] for r in conn.execute("SELECT keyword, sync_guid FROM keywords")}
    conn.close()
    # Stored guid from JSON is preserved, not overridden with current Preferences guid.
    assert rows["gru"] == "old-guid"
    assert rows["yt"] == "yt-guid"
    # Preferences is updated to point at the default engine's stored guid.
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert prefs["default_search_provider"]["guid"] == "old-guid"


def test_restore_search_shortcuts_writes_mirrored_template_url_data(tmp_path: Path) -> None:
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "gru",
                    "short_name": "Google RU",
                    "url": "https://g.ru/?q={searchTerms}",
                    "sync_guid": "test-guid-gru",
                    "is_default": True,
                    "input_encodings": "UTF-8",
                    "alternate_urls": "[]",
                },
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    prefs_path = profile / "Preferences"
    prefs_path.write_text(
        json.dumps({"default_search_provider": {"guid": "old-guid"}}),
        encoding="utf-8",
    )
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert prefs["default_search_provider"]["guid"] == "test-guid-gru"
    assert prefs["default_search_provider"]["reset_occurred"] is False
    mirror = prefs["default_search_provider_data"]["mirrored_template_url_data"]
    assert mirror["synced_guid"] == "test-guid-gru"
    assert mirror["keyword"] == "gru"
    assert mirror["url"] == "https://g.ru/?q={searchTerms}"
    assert mirror["input_encodings"] == ["UTF-8"]
    assert mirror["alternate_urls"] == []
    assert isinstance(mirror["id"], str)
    assert isinstance(mirror["last_modified"], str)


def test_make_url_hash_returns_valid_64_byte_blob() -> None:
    """_make_url_hash must return exactly 64 bytes starting with b'v10', decryptable."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = os.urandom(32)
    aesgcm = AESGCM(key)
    blob = make_url_hash(42, "https://example.com/?q={searchTerms}", aesgcm)
    assert len(blob) == 64
    assert blob[:3] == b"v10"
    # Decrypt and verify plaintext: b'\x01' + 32-byte SHA-256 hash
    nonce = blob[3:15]
    plaintext = aesgcm.decrypt(nonce, blob[15:], None)
    assert len(plaintext) == 33
    assert plaintext[0:1] == b"\x01"


def test_restore_search_shortcuts_writes_url_hash_when_key_available(tmp_path: Path) -> None:
    """url_hash must be a valid 64-byte v10 blob when the OSCrypt key is available."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aesgcm = AESGCM(os.urandom(32))
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [{"keyword": "yt", "short_name": "YouTube", "url": "https://yt.com/?q={searchTerms}"}]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=aesgcm):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    blob = conn.execute("SELECT url_hash FROM keywords WHERE keyword='yt'").fetchone()[0]
    conn.close()
    assert isinstance(blob, bytes)
    assert len(blob) == 64
    assert blob[:3] == b"v10"


def test_restore_search_shortcuts_url_hash_encodes_correct_id_and_url(tmp_path: Path) -> None:
    """url_hash plaintext must encode the actual DB row id and the engine url."""
    import hashlib
    import struct

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aesgcm = AESGCM(os.urandom(32))
    url = "https://yt.com/?q={searchTerms}"
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps([{"keyword": "yt", "short_name": "YouTube", "url": url}]),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=aesgcm):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    row_id, blob = conn.execute("SELECT id, url_hash FROM keywords WHERE keyword='yt'").fetchone()
    conn.close()

    # Decrypt and verify the plaintext encodes the actual row id and url
    nonce = blob[3:15]
    plaintext = aesgcm.decrypt(nonce, blob[15:], None)
    url_b = url.encode("utf-8")
    pad = (4 - len(url_b) % 4) % 4
    payload = struct.pack("<q", row_id) + struct.pack("<I", len(url_b)) + url_b + bytes(pad)
    pickle_bytes = struct.pack("<I", len(payload)) + payload
    expected_plaintext = b"\x01" + hashlib.sha256(pickle_bytes).digest()
    assert plaintext == expected_plaintext


def test_restore_search_shortcuts_null_url_hash_without_key(tmp_path: Path) -> None:
    """On non-Windows: url_hash stays NULL when no key available.
    On Windows: restore is skipped entirely to avoid inserting rows Chromium will drop."""
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [{"keyword": "yt", "short_name": "YouTube", "url": "https://yt.com/?q={searchTerms}"}]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=None):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    row = conn.execute("SELECT url_hash FROM keywords WHERE keyword='yt'").fetchone()
    conn.close()
    if platform.system() == "Windows":
        # On Windows, restore is skipped when the key is unavailable.
        assert row is None
    else:
        assert row is not None
        assert row[0] is None


def test_restore_search_shortcuts_default_engine_empty_guid_generates_uuid(
    tmp_path: Path,
) -> None:
    """If is_default=True but sync_guid is empty, a UUID is generated so Preferences can be set."""
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "gru",
                    "short_name": "Google RU",
                    "url": "https://g.ru/?q={searchTerms}",
                    "sync_guid": "",
                    "is_default": True,
                }
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    prefs_path = profile / "Preferences"
    prefs_path.write_text(json.dumps({"default_search_provider": {"guid": ""}}), encoding="utf-8")
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    row = conn.execute("SELECT sync_guid FROM keywords WHERE keyword='gru'").fetchone()
    conn.close()
    assert row is not None
    generated_guid = row[0]
    assert generated_guid  # non-empty UUID was generated

    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert prefs["default_search_provider"]["guid"] == generated_guid


def test_restore_search_shortcuts_updates_keywords_metadata(tmp_path: Path) -> None:
    """After restore, keywords_metadata must point to the new default engine ID
    and the encrypted backup must be deleted so it cannot override our Preferences guid."""
    profile = tmp_path / "profile"
    _make_web_data(
        profile / "Web Data",
        [],
        metadata={
            "Default Search Provider ID": "999",  # stale — points to deleted old engine
            "Default Search Provider Backup": "someblob",  # must be deleted
        },
    )
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "gru",
                    "short_name": "GRU",
                    "url": "https://gru.com/?q={searchTerms}",
                    "sync_guid": "gru-guid",
                    "is_default": True,
                    "prepopulate_id": 0,
                    "is_active": 1,
                    "date_created": 0,
                    "last_modified": 0,
                    "safe_for_autoreplace": 0,
                    "input_encodings": "UTF-8",
                    "alternate_urls": "[]",
                    "favicon_url": "",
                    "suggest_url": "",
                }
            ]
        ),
        encoding="utf-8",
    )
    prefs_path = profile / "Preferences"
    prefs_path.write_text(json.dumps({"default_search_provider": {"guid": ""}}), encoding="utf-8")
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    conn = sqlite3.connect(str(profile / "Web Data"))
    inserted_id = conn.execute("SELECT id FROM keywords WHERE keyword='gru'").fetchone()[0]
    meta = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM keywords_metadata").fetchall()}
    conn.close()

    assert meta.get("Default Search Provider ID") == str(inserted_id)
    assert "Default Search Provider Backup" not in meta


def test_restore_search_shortcuts_choice_screen_timestamp_is_string(tmp_path: Path) -> None:
    shortcuts_json = tmp_path / "search_shortcuts.json"
    shortcuts_json.write_text(
        json.dumps(
            [
                {
                    "keyword": "g",
                    "short_name": "G",
                    "url": "https://g.com/?q={searchTerms}",
                    "sync_guid": "g-guid",
                    "is_default": True,
                }
            ]
        ),
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    _make_web_data(profile / "Web Data", [])
    prefs_path = profile / "Preferences"
    prefs_path.write_text(
        json.dumps(
            {
                "default_search_provider": {
                    "guid": "",
                    "choice_screen_random_shuffle_seed": "12345",
                }
            }
        ),
        encoding="utf-8",
    )
    (profile.parent / "Last Version").write_text("146.0.0.0", encoding="utf-8")
    with patch("src.sync.shortcuts.load_oscrypt_key", return_value=_make_aesgcm()):
        restore_search_shortcuts(profile, tmp_path)

    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    dsp = prefs["default_search_provider"]
    assert isinstance(dsp["choice_screen_completion_timestamp"], str)
    assert dsp["choice_screen_completion_timestamp"].isdigit()
    assert dsp["choice_screen_completion_program"] == 3
    assert dsp["choice_screen_completion_version"] == "146.0.0.0"
