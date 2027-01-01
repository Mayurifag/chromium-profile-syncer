from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import config
from src.operations import operation_lock
from src.settings import _desktop_backup
from src.sync import extensions, sync_dir
from src.sync_engine import SyncEngine

A, B = "a" * 32, "b" * 32


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def browser_for(profile):
    browser = MagicMock()
    browser.name = "Test"
    browser.is_installed.return_value = True
    browser.is_running.return_value = False
    browser.discover_profiles.return_value = [profile]
    browser.local_state_path.return_value = None
    browser.ext_id_aliases = {}
    return browser


def test_corrupt_desktop_archive_preserves_good_backup(tmp_path, monkeypatch):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    write(current / "Bookmarks", "good backup")
    archive.write_bytes(b"not a gzip archive")
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    with pytest.raises(tarfile.ReadError):
        _desktop_backup.restore(current)
    assert (current / "Bookmarks").read_text() == "good backup"


@pytest.mark.parametrize("name", ["../escape", "/absolute", "current/../../escape"])
def test_unsafe_archive_does_not_touch_backup(tmp_path, monkeypatch, name):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    write(current / "Bookmarks", "good backup")
    with tarfile.open(archive, "w:gz") as stream:
        member = tarfile.TarInfo(name)
        member.size = 3
        stream.addfile(member, io.BytesIO(b"bad"))
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    with pytest.raises(ValueError):
        _desktop_backup.restore(current)
    assert (current / "Bookmarks").read_text() == "good backup"


def test_desktop_round_trip(tmp_path, monkeypatch):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    write(current / "Bookmarks", "saved")
    sync_dir.mark_changed(current)
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    _desktop_backup.create(current)
    write(current / "Bookmarks", "changed")
    _desktop_backup.restore(current)
    assert (current / "Bookmarks").read_text() == "saved"
    sync_dir.validate_snapshot(current)


@pytest.mark.parametrize("name", ["current/metadata.json", "other/Bookmarks"])
def test_desktop_restore_rejects_non_snapshot_archive(tmp_path, monkeypatch, name):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    write(current / "Bookmarks", "good backup")
    with tarfile.open(archive, "w:gz") as stream:
        member = tarfile.TarInfo(name)
        member.size = 2
        stream.addfile(member, io.BytesIO(b"{}"))
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    with pytest.raises(ValueError):
        _desktop_backup.restore(current)
    assert (current / "Bookmarks").read_text() == "good backup"


def test_desktop_restore_detects_cloud_change_during_extraction(tmp_path, monkeypatch):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    write(current / "Bookmarks", "saved")
    _desktop_backup.create(current)
    extract = tarfile.TarFile.extractall

    def update_during_extract(*args, **kwargs):
        extract(*args, **kwargs)
        write(current / "Bookmarks", "new cloud version")

    monkeypatch.setattr(tarfile.TarFile, "extractall", update_during_extract)
    with pytest.raises(sync_dir.SnapshotConflictError):
        _desktop_backup.restore(current)
    assert (current / "Bookmarks").read_text() == "new cloud version"


def test_failed_desktop_creation_preserves_previous_archive(tmp_path, monkeypatch):
    current, archive = tmp_path / "current", tmp_path / "backup.tar.gz"
    write(current / "Bookmarks", "saved")
    archive.write_bytes(b"previous archive")
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: archive)
    with (
        patch("src.settings._desktop_backup.seed_work_dir", side_effect=OSError("copy failed")),
        pytest.raises(OSError),
    ):
        _desktop_backup.create(current)
    assert archive.read_bytes() == b"previous archive"


def test_failed_publication_keeps_previous_snapshot(tmp_path):
    current, work = tmp_path / "current", tmp_path / "work"
    write(current / "Bookmarks", "good backup")
    write(work / "Bookmarks", "replacement")

    def partial_copy(source, destination):
        write(destination, "partial")
        raise OSError("disk full")

    with (
        patch("src.sync.sync_dir.shutil.copy2", side_effect=partial_copy),
        pytest.raises(OSError, match="disk full"),
    ):
        sync_dir.merge_to_sync_dir(work, current)
    assert (current / "Bookmarks").read_text() == "good backup"
    assert not list(tmp_path.glob(".current-publish-*"))


def test_partial_cloud_snapshot_is_not_restored(tmp_path):
    current = tmp_path / "current"
    write(current / "Bookmarks", "complete")
    sync_dir.mark_changed(current)
    write(current / "Bookmarks", "partial cloud download")
    with pytest.raises(sync_dir.SnapshotConflictError):
        sync_dir.seed_work_dir(current, tmp_path / "work")


def test_shortcuts_save_publishes_valid_snapshot(tmp_path, qapp):
    from src.shortcuts_editor import ShortcutsEditorDialog

    config.set_sync_folder(tmp_path)
    current = tmp_path / "current"
    path = current / "search_shortcuts.json"
    write(path, '[{"keyword":"test","short_name":"Test","url":"https://example.invalid"}]')
    write(current / "Bookmarks", "keep bookmarks")
    sync_dir.mark_changed(current)
    before = (current / "metadata.json").read_bytes()
    dialog = ShortcutsEditorDialog(shortcuts_json_path=path)
    dialog.table.item(0, 1).setText("Changed")
    with patch("src.shortcuts_editor.QMessageBox.information"):
        dialog._save_shortcuts()
    assert json.loads(path.read_text())[0]["short_name"] == "Changed"
    assert (current / "metadata.json").read_bytes() != before
    sync_dir.seed_work_dir(current, tmp_path / "work")
    assert (tmp_path / "work" / "Bookmarks").read_text() == "keep bookmarks"


def test_failed_shortcuts_publication_preserves_snapshot(tmp_path, qapp):
    from src.shortcuts_editor import ShortcutsEditorDialog

    config.set_sync_folder(tmp_path)
    current = tmp_path / "current"
    path = current / "search_shortcuts.json"
    write(path, '[{"keyword":"test","short_name":"Test","url":"https://example.invalid"}]')
    sync_dir.mark_changed(current)
    before = path.read_bytes(), (current / "metadata.json").read_bytes()
    dialog = ShortcutsEditorDialog(shortcuts_json_path=path)
    dialog.table.item(0, 1).setText("Changed")
    with (
        patch("src.sync.sync_dir.merge_to_sync_dir", side_effect=OSError("disk full")),
        patch("src.shortcuts_editor.QMessageBox.critical") as error,
        patch("src.shortcuts_editor.QMessageBox.information") as success,
    ):
        dialog._save_shortcuts()
    error.assert_called_once()
    success.assert_not_called()
    assert (path.read_bytes(), (current / "metadata.json").read_bytes()) == before
    sync_dir.validate_snapshot(current)


def test_shortcuts_delete_keeps_surviving_rows_metadata(tmp_path, qapp):
    from src.shortcuts_editor import ShortcutsEditorDialog

    config.set_sync_folder(tmp_path)
    path = tmp_path / "current" / "search_shortcuts.json"
    rows = [
        {"keyword": key, "short_name": key, "url": f"https://{key}.invalid", "sync_guid": key}
        for key in ("first", "second")
    ]
    write(path, json.dumps(rows))
    dialog = ShortcutsEditorDialog(shortcuts_json_path=path)
    dialog.table.setCurrentCell(0, 0)
    dialog.delete_btn.click()
    with patch("src.shortcuts_editor.QMessageBox.information"):
        dialog.save_btn.click()
    assert [row["sync_guid"] for row in json.loads(path.read_text())] == ["second"]


def test_shortcuts_editor_refuses_to_replace_newer_edits(tmp_path, qapp):
    from src.shortcuts_editor import ShortcutsEditorDialog

    config.set_sync_folder(tmp_path)
    path = tmp_path / "current" / "search_shortcuts.json"
    write(path, '[{"keyword":"test","short_name":"Old","url":"https://example.invalid"}]')
    dialog = ShortcutsEditorDialog(shortcuts_json_path=path)
    dialog.table.item(0, 1).setText("Local")
    write(path, '[{"keyword":"test","short_name":"New","url":"https://example.invalid"}]')
    sync_dir.mark_changed(path.parent)
    with (
        patch("src.shortcuts_editor.QMessageBox.critical") as error,
        patch("src.shortcuts_editor.QMessageBox.information"),
    ):
        dialog.save_btn.click()
    error.assert_called_once()
    assert json.loads(path.read_text())[0]["short_name"] == "New"
    sync_dir.validate_snapshot(path.parent)


def test_flags_dialog_reports_publication_failure(tmp_path, qapp):
    from src.settings.flags_manager import FlagsManagerDialog

    config.set_sync_folder(tmp_path)
    current = tmp_path / "current"
    write(
        current / "browser_flags.json",
        '{"Test":{"enabled_labs_experiments":["drop@1"],"mtime":1}}',
    )
    sync_dir.mark_changed(current)
    before = (current / "metadata.json").read_bytes()
    with patch("src.settings.flags_manager.ALL_BROWSERS", []):
        dialog = FlagsManagerDialog(None, sync_folder=tmp_path)
        dialog._remove_checks["drop@1"].setChecked(True)
        with (
            patch("src.sync.sync_dir.merge_to_sync_dir", side_effect=OSError("disk full")),
            patch("src.settings.flags_manager.QMessageBox.critical") as error,
        ):
            dialog._save()
    error.assert_called_once()
    assert dialog.result() != dialog.DialogCode.Accepted
    assert (current / "metadata.json").read_bytes() == before
    assert "flags_ignore" not in config.load()
    sync_dir.validate_snapshot(current)


def test_flags_dialog_rechecks_running_browser_before_removal(tmp_path, qapp):
    from src.settings.flags_manager import FlagsManagerDialog

    config.set_sync_folder(tmp_path)
    state = tmp_path / "Local State"
    write(state, '{"browser":{"enabled_labs_experiments":["drop@1"]}}')
    shared = tmp_path / "current" / "browser_flags.json"
    write(shared, '{"Test":{"enabled_labs_experiments":["drop@1"],"mtime":1}}')
    browser = browser_for(tmp_path / "Default")
    browser.local_state_path.return_value = state
    with patch("src.settings.flags_manager.ALL_BROWSERS", [browser]):
        dialog = FlagsManagerDialog(None, sync_folder=tmp_path)
        dialog._remove_checks["drop@1"].setChecked(True)
        browser.is_running.return_value = True
        with patch("src.settings.flags_manager.QMessageBox.critical") as error:
            dialog._save()
        error.assert_called_once()
    assert "drop@1" in state.read_text()
    assert "drop@1" in shared.read_text()


def test_restoring_one_extension_does_not_overwrite_another(tmp_path):
    profile, work = tmp_path / "profile", tmp_path / "work"
    write(work / "webstore_extensions.json", json.dumps({A: "One", B: "Two"}))
    write(
        profile / "Secure Preferences",
        json.dumps(
            {
                "extensions": {
                    "settings": {
                        A: {"state": 1},
                        B: {"state": 1},
                    }
                }
            }
        ),
    )
    for eid in (A, B):
        write(work / "Local Extension Settings" / eid / "data.ldb", "old saved settings")
        write(profile / "Local Extension Settings" / eid / "data.ldb", "new local settings")
    engine = SyncEngine(tmp_path, browsers=[])
    completed = engine._sync_single_profile(
        browser_for(profile),
        profile,
        work,
        "both",
        False,
        frozenset({A}),
        {},
        True,
    )
    assert completed == {A}
    assert (profile / "Local Extension Settings" / A / "data.ldb").read_text() == (
        "old saved settings"
    )
    assert (profile / "Local Extension Settings" / B / "data.ldb").read_text() == (
        "new local settings"
    )
    assert B in extensions.extension_install_ids(work)


def test_newly_installed_extension_gets_saved_settings(tmp_path):
    profile, work = tmp_path / "profile", tmp_path / "work"
    write(work / "webstore_extensions.json", json.dumps({A: "One"}))
    write(
        profile / "Secure Preferences",
        json.dumps(
            {
                "extensions": {
                    "settings": {
                        A: {"state": 1},
                    }
                }
            }
        ),
    )
    config.set_extension_observation(profile, [])
    write(work / "Local Extension Settings" / A / "data.ldb", "saved settings")
    write(profile / "Local Extension Settings" / A / "data.ldb", "browser defaults")
    engine = SyncEngine(tmp_path, browsers=[])
    assert engine._sync_single_profile(
        browser_for(profile),
        profile,
        work,
        "both",
        False,
        frozenset(),
        {},
        True,
    ) == {A}
    assert (profile / "Local Extension Settings" / A / "data.ldb").read_text() == "saved settings"


def test_paused_profile_is_not_automatically_uploaded(tmp_path):
    paused, active = tmp_path / "Paused", tmp_path / "Active"
    paused.mkdir()
    active.mkdir()
    browser = browser_for(paused)
    browser.discover_profiles.return_value = [paused, active]
    config.set_enabled_profiles({"Test": ["Paused", "Active"]})
    config.set_profile_sync_enabled("Test", "Paused", False)
    engine = SyncEngine(tmp_path / "sync", browsers=[browser])
    with (
        patch.object(engine, "_sync_single_profile", return_value=set()) as sync,
        patch("src.sync_engine.install_external_extensions"),
        patch("src.sync_engine._extensions.record_observation"),
    ):
        engine.sync_all()
        assert [call.args[1] for call in sync.call_args_list] == [active]


def test_push_does_not_restore_new_extension_over_local_settings(tmp_path):
    profile, current = tmp_path / "Default", tmp_path / "current"
    write(current / "webstore_extensions.json", json.dumps({A: "One"}))
    write(profile / "Preferences", json.dumps({"extensions": {"settings": {A: {"state": 1}}}}))
    relative = Path("Local Extension Settings") / A / "data.ldb"
    write(current / relative, "old saved settings")
    write(profile / relative, "new local settings")
    config.set_enabled_profiles({"Test": ["Default"]})
    config.set_extension_observation(profile, [])
    with patch("src.sync_engine.install_external_extensions"):
        SyncEngine(tmp_path, [browser_for(profile)]).sync_all(force_direction="push")
    assert (profile / relative).read_text() == "new local settings"


def test_restore_skips_nested_empty_local_storage(tmp_path):
    profile, current = tmp_path / "Default", tmp_path / "current"
    relative = Path("Local Storage") / "leveldb"
    write(profile / relative / "data.ldb", "working storage")
    write(current / relative / "000001.log", "")
    write(current / "Bookmarks", "saved")
    SyncEngine(tmp_path, []).restore_profile_from_backup(profile, current)
    assert (profile / relative / "data.ldb").read_text() == "working storage"
    assert (profile / "Bookmarks").read_text() == "saved"


def test_restore_rechecks_browser_after_staging(tmp_path):
    profile, current = tmp_path / "Default", tmp_path / "current"
    write(profile / "Bookmarks", "local")
    write(current / "Bookmarks", "saved")
    browser = browser_for(profile)

    def launch_during_staging(description):
        if description == "Bookmarks":
            browser.is_running.return_value = True

    with pytest.raises(OSError, match="started"):
        SyncEngine(tmp_path, [browser]).sync_all(
            only_profile="Default", force_direction="pull", on_progress=launch_during_staging
        )
    assert (profile / "Bookmarks").read_text() == "local"


def test_exclusions_cannot_delete_directories_outside_backup(tmp_path):
    profile, current = tmp_path / "Default", tmp_path / "current"
    unrelated = tmp_path / "unrelated" / "data"
    write(unrelated, "keep")
    write(profile / "Preferences", "{}")
    write(current / "Bookmarks", "saved")
    config.set_enabled_profiles({"Test": ["Default"]})
    config.set_excluded_ext_settings_ids([str(unrelated.parent)])
    with patch("src.sync_engine.install_external_extensions"):
        SyncEngine(tmp_path, [browser_for(profile)]).sync_all()
    assert unrelated.read_text() == "keep"


def test_unmanaged_browser_flags_are_not_modified(tmp_path):
    profile = tmp_path / "Default"
    profile.mkdir()
    managed, unmanaged = browser_for(profile), browser_for(profile)
    unmanaged.name = "Unmanaged"
    state = tmp_path / "Unmanaged Local State"
    write(state, '{"browser":{"enabled_labs_experiments":["keep-me"]}}')
    unmanaged.local_state_path.return_value = state
    config.set_enabled_profiles({"Test": ["Default"]})
    engine = SyncEngine(tmp_path / "sync", browsers=[managed, unmanaged])
    with patch("src.sync_engine.install_external_extensions"):
        engine.sync_all()
    assert json.loads(state.read_text())["browser"]["enabled_labs_experiments"] == ["keep-me"]


def test_operations_are_exclusive_across_processes():
    script = (
        "import sys; from pathlib import Path; from src import config; "
        "from src.operations import operation_lock, OperationBusyError; "
        "config.CONFIG_PATH=Path(sys.argv[1]);\n"
        "try:\n with operation_lock(): pass\n"
        "except OperationBusyError: sys.exit(42)\n"
    )
    with operation_lock():
        result = subprocess.run([sys.executable, "-c", script, str(config.CONFIG_PATH)])
        assert result.returncode == 42
    with operation_lock():
        with operation_lock():
            config.set_autostart(False)
    assert not config.get_autostart()


@pytest.mark.parametrize("action", ["remove", "clean"])
def test_settings_cannot_delete_data_during_sync(tmp_path, qapp, action):
    from PySide6.QtCore import QLockFile
    from PySide6.QtWidgets import QMessageBox

    from src.settings import SettingsDialog

    profile = tmp_path / "Default"
    browser = browser_for(profile)
    browser.name = "Thorium"
    write(profile / "Preferences", "{}")
    write(tmp_path / "current" / "Bookmarks", "saved")
    config.set_sync_folder(tmp_path)
    config.set_enabled_profiles({"Thorium": ["Default"]})
    dialog = SettingsDialog(browsers_list=[browser])
    lock = QLockFile(str(config.CONFIG_PATH.with_name("operations.lock")))
    assert lock.tryLock(0)
    try:
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch.object(QMessageBox, "warning") as warning,
        ):
            if action == "remove":
                dialog._remove_profile_buttons["Thorium", "Default"].click()
            else:
                dialog._clean_btn.click()
        assert (profile / "Preferences").exists()
        assert (tmp_path / "current" / "Bookmarks").read_text() == "saved"
        assert config.get_enabled_profiles() == {"Thorium": ["Default"]}
        warning.assert_called_once()
    finally:
        lock.unlock()
        dialog.close()


def test_cancel_initial_upload_keeps_previous_folder(tmp_path, qapp):
    from src.settings import SettingsDialog

    original, empty = tmp_path / "original", tmp_path / "empty"
    write(original / "current" / "Bookmarks", "saved")
    empty.mkdir()
    config.set_sync_folder(original)
    config.set_enabled_profiles({"Test": ["Default"]})
    dialog = SettingsDialog(browsers_list=[browser_for(tmp_path / "Default")])
    with patch.object(dialog, "_pick_initial_upload_profile", return_value=None):
        dialog._folder_edit.setText(str(empty))
    assert config.get_sync_folder() == original
    assert Path(dialog._folder_edit.text()) == original
    dialog.close()


def test_remove_profile_refuses_to_delete_nested_backup(tmp_path, monkeypatch):
    from src import cli

    profile = tmp_path / "Default"
    folder = profile / "backup"
    write(folder / "current" / "Bookmarks", "saved")
    config.set_sync_folder(folder)
    monkeypatch.setattr(cli, "get_browser", lambda name: browser_for(profile))
    assert cli.run(["remove-profile", "--browser", "Test", "--profile", "Default", "--yes"]) == 1
    assert (folder / "current" / "Bookmarks").read_text() == "saved"


def test_failed_initial_upload_setup_reports_failure(tmp_path):
    from src.settings.initial_upload import _InitialUploadWorker

    worker = _InitialUploadWorker(tmp_path / "Default", tmp_path / "sync", "Test", None, None)
    with patch("tempfile.mkdtemp", side_effect=OSError("disk full")):
        worker.run()
    assert worker.failure == "disk full"


def test_initial_upload_enables_only_the_uploaded_profile(tmp_path):
    from src.settings.initial_upload import _InitialUploadWorker

    profile, folder = tmp_path / "Default", tmp_path / "new"
    write(profile / "Preferences", "{}")
    write(profile / "Bookmarks", "saved")
    config.set_enabled_profiles({"Other": ["Profile 1"]})
    config.queue_initial_restore("Test", profile.name)
    worker = _InitialUploadWorker(profile, folder, "Test", None, None)
    with patch("src.settings.initial_upload.get_browser", return_value=browser_for(profile)):
        worker.run()
    assert worker.failure is None
    assert config.get_sync_folder() == folder
    assert config.get_enabled_profiles() == {"Test": ["Default"]}
    assert not config.get_profiles_needing_restore()
    assert config.get_extension_observation(profile) == []
    assert (folder / "current" / "Bookmarks").read_text() == "saved"
    sync_dir.validate_snapshot(folder / "current")


def test_initial_upload_cannot_replace_newer_folder_selection(tmp_path):
    from src.settings.initial_upload import _InitialUploadWorker

    profile, folder = tmp_path / "Default", tmp_path / "new"
    write(profile / "Bookmarks", "local")
    worker = _InitialUploadWorker(profile, folder, "Test", None, None)
    config.set_sync_folder(tmp_path / "other")
    with patch("src.settings.initial_upload.get_browser", return_value=browser_for(profile)):
        worker.run()
    assert "folder changed" in worker.failure
    assert config.get_sync_folder() == tmp_path / "other"
    assert not (folder / "current").exists()


def test_tray_uses_folder_changed_by_cli(tmp_path, qapp):
    from src import cli
    from src.tray import TrayApp

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    config.set_sync_folder(old)
    with patch("src.tray.ALL_BROWSERS", []):
        tray = TrayApp(SyncEngine(old, []), config)
    assert cli.run(["config", "set-sync-folder", str(new)]) == 0
    with patch("src.tray.SyncWorker") as worker:
        tray._trigger_sync()
        assert worker.call_args.args[0].sync_folder == new


@pytest.mark.parametrize("when", ["before", "confirmation", "dispatch", "worker", "unset"])
def test_apply_backup_stops_on_folder_change_and_can_retry(tmp_path, qapp, when):
    from PySide6.QtWidgets import QMessageBox

    from src import cli
    from src.settings import SettingsDialog
    from src.tray import TrayApp

    old, new, profile = tmp_path / "old", tmp_path / "new", tmp_path / "Default"
    write(old / "current" / "Bookmarks", "old backup")
    write(new / "current" / "Bookmarks", "new backup")
    write(profile / "Bookmarks", "local")
    config.set_sync_folder(old)
    if when != "before":
        config.set_enabled_profiles({"Test": ["Default"]})
    browser = browser_for(profile)

    def switch(*args):
        assert cli.run(["config", "set-sync-folder", str(new)]) == 0
        return QMessageBox.StandardButton.Yes

    with (
        patch("src.tray.ALL_BROWSERS", []),
        patch("src.browsers.ALL_BROWSERS", [browser]),
        patch("src.sync_engine.install_external_extensions"),
        patch("src.tray.notify") as notify,
        patch("src.tray.QTimer.singleShot"),
        patch("src.tray.SyncWorker.start", autospec=True) as start,
        patch.object(QMessageBox, "warning") as warning,
        patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as ask,
    ):
        tray = TrayApp(SyncEngine(old, [browser]), config)
        dialog = SettingsDialog(browsers_list=[browser])
        if when == "dispatch":
            dialog.apply_backup_requested.connect(switch)
        dialog.apply_backup_requested.connect(tray._trigger_apply_backup)
        if when == "before":
            switch()
        if when == "confirmation":
            ask.side_effect = switch
        dialog._apply_backup_buttons["Test", "Default"].click()
        if when in ("worker", "unset"):
            start.assert_called_once()
            if when == "unset":
                config.set_sync_folder(None)
            else:
                switch()
            tray._worker.run()
            assert tray._last_error
        else:
            start.assert_not_called()
            assert warning.called or notify.called
        assert (profile / "Bookmarks").read_text() == "local"
        assert not config.get_profiles_needing_restore()
        if when == "before":
            assert not config.get_enabled_profiles()
        if when == "dispatch":
            dialog.apply_backup_requested.disconnect(switch)
        if when == "unset":
            switch()
        ask.side_effect = None
        dialog._refresh_profiles()
        assert Path(dialog._folder_edit.text()) == new
        start.reset_mock()
        dialog._apply_backup_buttons["Test", "Default"].click()
        start.assert_called_once()
        tray._worker.run()
        assert (profile / "Bookmarks").read_text() == "new backup"
        assert (old / "current" / "Bookmarks").read_text() == "old backup"
        assert config.get_enabled_profiles() == {"Test": ["Default"]}
        assert not config.get_profiles_needing_restore()
        dialog.close()


def test_folder_change_cancels_only_unfinished_restores(tmp_path, qapp):
    from src.settings import SettingsDialog

    old, new, profile = tmp_path / "old", tmp_path / "new", tmp_path / "Default"
    write(old / "current" / "Bookmarks", "old")
    write(new / "current" / "Bookmarks", "new")
    config.set_sync_folder(old)
    config.set_enabled_profiles({"Other": ["Existing"]})
    config.request_extension_restore("Other", "Existing", {A})
    config.set_extension_observation(profile, [A])
    dialog = SettingsDialog(browsers_list=[browser_for(profile)])
    dialog._apply_backup_buttons["Test", "Default"].click()
    config.set_sync_folder(old)
    assert config.get_profiles_needing_restore() == {"Test": ["Default"]}
    assert config.get_pending_extension_restores() == {"Other": {"Existing": [A]}}
    dialog._folder_edit.setText(str(new))
    assert config.get_sync_folder() == new
    assert not config.get_profiles_needing_restore()
    assert not config.get_pending_extension_restores()
    assert config.get_extension_observation(profile) is None
    assert config.get_enabled_profiles() == {"Other": ["Existing"]}
    dialog.close()


def test_stale_settings_cannot_enable_sync_or_delete_previous_backup(tmp_path, qapp):
    from PySide6.QtWidgets import QMessageBox

    from src.settings import SettingsDialog

    profile = tmp_path / "Default"
    old = profile / "backup"
    write(old / "current" / "Bookmarks", "saved")
    browser = browser_for(profile)
    browser.name = "Thorium"
    config.set_sync_folder(old)
    config.set_enabled_profiles({"Thorium": ["Default"]})
    config.set_profile_sync_enabled("Thorium", "Default", False)
    dialog = SettingsDialog(browsers_list=[browser])
    config.set_sync_folder(tmp_path / "new")
    with (
        patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
        patch.object(QMessageBox, "warning"),
    ):
        dialog._sync_toggle_buttons["Thorium", "Default"].click()
        dialog._remove_profile_buttons["Thorium", "Default"].click()
    assert (old / "current" / "Bookmarks").read_text() == "saved"
    assert not config.is_profile_sync_enabled("Thorium", "Default")
    dialog.close()


@pytest.mark.parametrize("editor", ["shortcuts", "flags"])
def test_editor_cannot_save_after_folder_change(tmp_path, qapp, editor):
    from PySide6.QtWidgets import QMessageBox

    from src.settings.flags_manager import FlagsManagerDialog
    from src.shortcuts_editor import ShortcutsEditorDialog

    old = tmp_path / "old"
    config.set_sync_folder(old)
    if editor == "shortcuts":
        path = old / "current" / "search_shortcuts.json"
        write(path, '[{"keyword":"test","short_name":"Old","url":"https://example.invalid"}]')
        dialog = ShortcutsEditorDialog(shortcuts_json_path=path)
        dialog.table.item(0, 1).setText("New")
        save = dialog.save_btn.click
    else:
        path = old / "current" / "browser_flags.json"
        write(path, '{"Test":{"enabled_labs_experiments":["drop@1"],"mtime":1}}')
        with patch("src.settings.flags_manager.ALL_BROWSERS", []):
            dialog = FlagsManagerDialog(None, sync_folder=old)
        dialog._remove_checks["drop@1"].setChecked(True)
        save = dialog._save
    before = path.read_bytes()
    config.set_sync_folder(tmp_path / "new")
    with (
        patch("src.settings.flags_manager.ALL_BROWSERS", []),
        patch.object(QMessageBox, "critical") as error,
        patch.object(QMessageBox, "information"),
    ):
        save()
        error.assert_called_once()
        assert path.read_bytes() == before
        config.set_sync_folder(old)
        save()
        assert path.read_bytes() != before
        sync_dir.validate_snapshot(path.parent)


def test_stale_extension_restore_cannot_queue_for_new_folder(tmp_path, qapp):
    from src.settings import extensions_manager

    old = tmp_path / "old"
    current = old / "current"
    config.set_sync_folder(old)
    config.set_enabled_profiles({"Test": ["Default"]})
    extensions.set_archived(current, {A}, True)
    dialog = extensions_manager.ExtensionsManagerDialog(None, old)
    dialog._toggle(0)
    config.set_sync_folder(tmp_path / "new")
    with (
        patch.object(extensions_manager, "_open_urls") as opened,
        patch.object(extensions_manager.QMessageBox, "critical") as error,
    ):
        dialog._save()
        error.assert_called_once()
        opened.assert_not_called()
        assert A in extensions.archived_ids(current)
        assert not config.get_pending_extension_restores()
        config.set_sync_folder(old)
        dialog._save()
        opened.assert_called_once()
        assert config.get_pending_extension_restores() == {"Test": {"Default": [A]}}


def test_desktop_restore_rechecks_folder_after_confirmation(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from src.settings import SettingsDialog

    old, new = tmp_path / "old", tmp_path / "new"
    monkeypatch.setattr(_desktop_backup, "desktop_backup_path", lambda: tmp_path / "backup.tar.gz")
    config.set_sync_folder(old)
    write(old / "current" / "Bookmarks", "archive")
    _desktop_backup.create(old / "current")
    write(old / "current" / "Bookmarks", "old")
    write(new / "current" / "Bookmarks", "new")
    dialog = SettingsDialog(browsers_list=[])
    buttons = dialog._desktop_buttons
    with (
        patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
        patch.object(buttons, "_start") as start,
    ):
        buttons.restore_btn.click()
        action = start.call_args.args[0]
        config.set_sync_folder(new)
        with pytest.raises(OSError, match="folder changed"):
            action()
        assert (old / "current" / "Bookmarks").read_text() == "old"
        assert (new / "current" / "Bookmarks").read_text() == "new"
        config.set_sync_folder(old)
        action()
        assert (old / "current" / "Bookmarks").read_text() == "archive"
    dialog.close()


@pytest.mark.parametrize("broken", ["Local State", "browser_flags.json"])
def test_invalid_flags_do_not_erase_saved_flags(tmp_path, broken):
    from src.sync.flags import sync_flags

    local, shared = tmp_path / "Local State", tmp_path / "browser_flags.json"
    write(local, '{"browser":{"enabled_labs_experiments":["new"]}}')
    write(shared, '{"Other":{"enabled_labs_experiments":["keep"],"mtime":1}}')
    write(tmp_path / broken, "{")
    before = shared.read_bytes()
    with pytest.raises(ValueError):
        sync_flags("Test", local, tmp_path, [], direction="push")
    assert shared.read_bytes() == before


def test_history_snapshot_includes_committed_wal_data(tmp_path):
    from src.sync.history import snapshot_typed_urls

    connection = sqlite3.connect(tmp_path / "History")
    try:
        connection.execute("CREATE TABLE urls (url, title, typed_count, last_visit_time)")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO urls VALUES ('https://example.invalid', '', 1, 1)")
        connection.commit()
        assert snapshot_typed_urls(tmp_path) == [
            {"url": "https://example.invalid", "title": "", "typed_count": 1, "last_visit_time": 1}
        ]
    finally:
        connection.close()


def test_pending_restore_does_not_archive_an_extension_before_installation(tmp_path):
    profile, work = tmp_path / "Default", tmp_path / "work"
    write(work / "webstore_extensions.json", json.dumps({A: "One"}))
    write(profile / "Secure Preferences", '{"extensions":{"settings":{}}}')
    config.set_extension_observation(profile, [A])
    extensions.update_webstore_manifest(profile, work, ignore_removals={A})
    assert A in extensions.extension_install_ids(work)


def test_repeated_typed_url_restoration_is_idempotent(tmp_path):
    from src.sync.history import restore_typed_urls

    profile = tmp_path / "Default"
    profile.mkdir()
    with sqlite3.connect(profile / "History") as connection:
        connection.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, "
            "visit_count INTEGER, typed_count INTEGER, "
            "last_visit_time INTEGER, hidden INTEGER)"
        )
        connection.execute("INSERT INTO urls VALUES (1, 'https://example.invalid', '', 1, 1, 1, 0)")
    write(
        tmp_path / "typed_urls.json",
        json.dumps(
            [
                {"url": "https://example.invalid", "typed_count": 1, "last_visit_time": 1},
            ]
        ),
    )
    for _ in range(3):
        restore_typed_urls(profile, tmp_path)
    with sqlite3.connect(profile / "History") as connection:
        assert connection.execute("SELECT typed_count FROM urls").fetchone() == (1,)
