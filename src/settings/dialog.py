from __future__ import annotations

import logging
import shutil
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import src.config as config_module
from src import autostart
from src.browser_monitor import BrowserMonitor
from src.browsers import ALL_BROWSERS
from src.dracula import PROFILE_ROW_STYLE, SMALL_MUTED
from src.operations import remove_local_profile
from src.settings._activity_log import ActivityLogWidget
from src.settings._desktop_backup_buttons import DesktopBackupButtons
from src.settings._helpers import (
    _CLOSE_BROWSER_HINT,
    _make_indicator_pixmap,
    _make_status_indicator,
    _sync_folder_has_data,
)
from src.settings._profile_row import RowContext, add_profile_row
from src.settings.initial_upload import InitialUploadDialog
from src.shortcuts_editor import ShortcutsEditorDialog
from src.sync.sync_dir import SYNC_DIR_NAME
from src.version import version_display

_LOG = logging.getLogger(__name__)

_USAGE_NOTES_HTML = (
    "<b>Closing browsers</b><br>"
    "Sync triggers only after browser is <b>fully closed</b>.<br><br>"
    "On macOS, ✕ hides the window — use <b>⌘Q</b> to quit. "
    'Or install <a href="https://swiftquit.com">Swift Quit</a> for '
    "Windows-like behaviour (quits when last window closes).<br><br>"
    "<b>Restoring to new machine</b><br>"
    "1. Create fresh profile, close browser, run app.<br>"
    "2. Select profile → click <i>Apply Backup</i>.<br>"
    "3. Follow steps below, relaunch browser.<br><br>"
    "<b>Extensions</b><br>"
    "Remove or disable extensions in the browser. On close, removals are saved in "
    "<i>Extensions</i> for later restore instead of being force-installed again.<br><br>"
    "Restore opens the Web Store; browser confirmation may be needed. "
    "Manually installed extensions may need removal in each browser.<br><br>"
    "After first apply, close browser — second sync runs because some "
    "extensions (e.g. Better History) wipe their data on first install. "
    "Reapply restores their state.<br><br>"
    "<b>Search shortcuts</b><br>"
    "After restoration, browsers tend to override your search default entry with theirs. "
    "Set yours as default, remove bundled shortcut."
)


class SettingsDialog(QDialog):
    settings_saved = Signal()
    sync_requested = Signal(object)
    apply_backup_requested = Signal(str, str, object)

    def __init__(
        self,
        parent=None,
        *,
        browsers_list: list | None = None,
        browser_monitor: BrowserMonitor | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Chromium Profile Syncer — Settings")
        self.setMinimumWidth(1100)
        self.setSizeGripEnabled(False)

        self._browsers = (
            browsers_list
            if browsers_list is not None
            else [b for b in ALL_BROWSERS if b.is_installed()]
        )
        self._browser_monitor = browser_monitor

        self._profile_states: dict[str, dict[str, bool]] = {}
        self._profile_progress: dict[tuple[str, str], tuple[QProgressBar, QLabel]] = {}
        self._autostart_check: QCheckBox | None = None
        self._folder_edit: QLineEdit | None = None
        self._clean_btn: QPushButton | None = None
        self._extensions_btn: QPushButton | None = None
        self._profiles_group: QGroupBox | None = None
        self._profiles_scroll_layout: QVBoxLayout | None = None
        self._activity_log_check: QCheckBox | None = None
        self._activity_log: ActivityLogWidget
        self._browser_status_indicators: dict[str, QLabel] = {}
        self._apply_backup_buttons: dict[tuple[str, str], QPushButton] = {}
        self._sync_toggle_buttons: dict[tuple[str, str], QPushButton] = {}
        self._remove_profile_buttons: dict[tuple[str, str], QPushButton] = {}
        self._selects_row: QWidget | None = None
        self._desktop_buttons: DesktopBackupButtons | None = None
        self._syncing: bool = False

        self._row_ctx = RowContext(
            parent=self,
            profile_states=self._profile_states,
            profile_progress=self._profile_progress,
            apply_backup_buttons=self._apply_backup_buttons,
            sync_toggle_buttons=self._sync_toggle_buttons,
            remove_profile_buttons=self._remove_profile_buttons,
            is_syncing=lambda: self._syncing,
            displayed_folder=self._displayed_folder,
            emit_apply_backup=self.apply_backup_requested.emit,
            remove_profile=self._do_remove_profile,
        )

        self._build_ui()
        self._load_current_settings()
        self._connect_browser_monitor()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setSpacing(8)
        root.setContentsMargins(8, 8, 8, 8)

        notes_box = QGroupBox()
        notes_box.setFixedWidth(360)
        notes_vbox = QVBoxLayout(notes_box)
        notes_vbox.setContentsMargins(4, 6, 4, 6)
        notes_label = QLabel(_USAGE_NOTES_HTML)
        notes_label.setWordWrap(True)
        notes_label.setTextFormat(Qt.TextFormat.RichText)
        notes_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        notes_label.setOpenExternalLinks(True)
        notes_vbox.addWidget(notes_label)
        notes_vbox.addStretch()
        root.addWidget(notes_box)

        right_widget = QWidget()
        right = QVBoxLayout(right_widget)
        right.setSpacing(4)
        right.setContentsMargins(0, 0, 0, 0)

        folder_group = QGroupBox("Sync folder")
        folder_layout = QHBoxLayout(folder_group)
        self._folder_edit = QLineEdit()
        self._folder_edit.setPlaceholderText("Select a folder…")
        self._folder_edit.setReadOnly(True)
        self._folder_edit.textChanged.connect(self._on_folder_changed)
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_folder)
        self._clean_btn = QPushButton("Clean")
        self._clean_btn.clicked.connect(self._clean_sync_folder)
        self._clean_btn.setVisible(False)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self._refresh_profiles)
        folder_layout.addWidget(self._folder_edit)
        folder_layout.addWidget(browse_btn)
        folder_layout.addWidget(refresh_btn)
        folder_layout.addWidget(self._clean_btn)
        right.addWidget(folder_group)

        self._profiles_group = QGroupBox("Profiles")
        self._profiles_group.setVisible(False)
        self._profiles_scroll_layout = QVBoxLayout(self._profiles_group)
        self._profiles_scroll_layout.setSpacing(1)
        right.addWidget(self._profiles_group)

        selects_row = QWidget()
        selects_outer = QVBoxLayout(selects_row)
        selects_outer.setContentsMargins(0, 0, 0, 0)
        selects_outer.setSpacing(4)

        toggles_row = QHBoxLayout()
        toggles_row.setContentsMargins(0, 0, 0, 0)
        toggles_row.setSpacing(8)

        self._activity_log_check = QCheckBox("Activity log")
        self._activity_log_check.setChecked(True)
        self._activity_log_check.toggled.connect(self._on_activity_log_changed)
        toggles_row.addWidget(self._activity_log_check)

        self._autostart_check = QCheckBox("Launch on login")
        self._autostart_check.setChecked(True)
        self._autostart_check.toggled.connect(self._on_autostart_changed)
        toggles_row.addWidget(self._autostart_check)

        toggles_row.addStretch()

        version_label = QLabel(version_display())
        version_label.setStyleSheet(SMALL_MUTED)
        toggles_row.addWidget(version_label)

        selects_outer.addLayout(toggles_row)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(6)

        edit_shortcuts_btn = QPushButton("Shortcuts")
        edit_shortcuts_btn.clicked.connect(self._open_shortcuts_editor)
        actions_row.addWidget(edit_shortcuts_btn)

        view_ext_btn = QPushButton("Extensions")
        view_ext_btn.clicked.connect(self._open_extension_links)
        actions_row.addWidget(view_ext_btn)
        self._extensions_btn = view_ext_btn

        flags_btn = QPushButton("Flags")
        flags_btn.clicked.connect(self._open_flags_manager)
        actions_row.addWidget(flags_btn)

        actions_row.addSpacing(8)

        self._desktop_buttons = DesktopBackupButtons(
            parent=self,
            displayed_folder=self._displayed_folder,
            on_restored=self._refresh_profiles,
        )
        for btn in self._desktop_buttons.widgets():
            actions_row.addWidget(btn)

        actions_row.addStretch()
        selects_outer.addLayout(actions_row)

        selects_row.setVisible(False)
        right.addWidget(selects_row)
        self._selects_row = selects_row

        self._activity_log = ActivityLogWidget()
        self._activity_log.resized.connect(self.adjustSize)
        right.addWidget(self._activity_log)

        root.addWidget(right_widget, 1)

    def _connect_browser_monitor(self) -> None:
        if self._browser_monitor is not None:
            self._browser_monitor.state_changed.connect(self._on_browser_state_changed)

    def _on_browser_state_changed(self, browser_name: str, is_running: bool) -> None:
        indicator = self._browser_status_indicators.get(browser_name)
        if indicator is not None:
            indicator.setPixmap(_make_indicator_pixmap(is_running))
            indicator.setToolTip(_CLOSE_BROWSER_HINT if is_running else "Browser is not running")
        self._refresh_apply_backup_enabled()

    def _refresh_apply_backup_enabled(self) -> None:
        for (browser_name, _profile_name), btn in self._apply_backup_buttons.items():
            is_running = (
                self._browser_monitor.is_running(browser_name) if self._browser_monitor else False
            )
            btn.setEnabled(not is_running and not self._syncing)
            if is_running:
                btn.setToolTip(_CLOSE_BROWSER_HINT)
            elif self._syncing:
                btn.setToolTip("Sync in progress")
            else:
                btn.setToolTip("")

    def on_sync_started(self) -> None:
        self._syncing = True
        self.setEnabled(False)
        self._refresh_apply_backup_enabled()

    def on_sync_completed(self, success: bool) -> None:
        self._syncing = False
        self.setEnabled(True)
        for browser, profile in self._profile_progress:
            self.hide_profile_progress(browser, profile)
        self._refresh_apply_backup_enabled()

    def _on_folder_changed(self, text: str) -> None:
        if not text or not (folder := Path(text)).is_dir():
            self._hide_profiles()
            if self._clean_btn:
                self._clean_btn.setVisible(False)
            return
        if not _sync_folder_has_data(folder):
            self._refresh_profiles()
            if initial := self._pick_initial_upload_profile():
                self._do_initial_upload(folder, initial)
            return
        try:
            config_module.set_sync_folder(folder)
        except (OSError, ValueError) as exc:
            self._refresh_profiles()
            QMessageBox.warning(self, "Cannot change sync folder", str(exc))
            return
        self.settings_saved.emit()
        self._refresh_for_folder(folder)

    def _displayed_folder(self) -> Path | None:
        text = self._folder_edit.text()
        return Path(text) if text else None

    def _show_folder(self, folder: Path | None) -> None:
        with QSignalBlocker(self._folder_edit):
            self._folder_edit.setText(str(folder) if folder else "")

    def _refresh_for_folder(self, folder: Path) -> None:
        has_data = _sync_folder_has_data(folder)
        self._refresh_extension_count(folder if has_data else None)
        if self._clean_btn:
            self._clean_btn.setVisible(has_data)
        if not has_data:
            initial = self._pick_initial_upload_profile()
            if initial is None:
                self._hide_profiles()
            else:
                self._do_initial_upload(folder, initial)
        else:
            self._rebuild_profiles(folder)

    def _hide_profiles(self) -> None:
        self._refresh_extension_count(None)
        if self._profiles_group:
            self._profiles_group.setVisible(False)
        if self._selects_row:
            self._selects_row.setVisible(False)
        self._activity_log.setVisible(False)
        self.adjustSize()

    def _on_activity_log_changed(self, checked: bool) -> None:
        if checked:
            self._activity_log.enable()
        else:
            self._activity_log.disable()

    def _on_autostart_changed(self, checked: bool) -> None:
        config_module.set_autostart(checked)
        autostart.apply(checked and any(config_module.get_enabled_profiles().values()))
        _LOG.info("Autostart %s", "enabled" if checked else "disabled")

    def _pick_initial_upload_profile(self) -> tuple[str, str] | None:
        options: list[tuple[str, str, str]] = []
        for browser in self._browsers:
            for profile_path in browser.discover_profiles():
                friendly = browser.get_profile_name(profile_path)
                options.append((f"{browser.name} — {friendly}", browser.name, profile_path.name))

        if not options:
            return None

        dlg = QDialog(self)
        dlg.setWindowTitle("Initial Upload")
        dlg_layout = QVBoxLayout(dlg)
        lbl = QLabel("Sync folder is empty.\nSelect the profile to upload:")
        lbl.setWordWrap(True)
        dlg_layout.addWidget(lbl)

        combo = QComboBox()
        for display, _, _ in options:
            combo.addItem(display)
        dlg_layout.addWidget(combo)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        dlg_layout.addWidget(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        _, browser_name, profile_name = options[combo.currentIndex()]
        return (browser_name, profile_name)

    def _find_profile_path(self, browser_name: str, profile_name: str) -> Path | None:
        for browser in self._browsers:
            if browser.name == browser_name:
                for p in browser.discover_profiles():
                    if p.name == profile_name:
                        return p
        return None

    def _do_initial_upload(self, folder: Path, initial: tuple[str, str]) -> None:
        browser_name, profile_name = initial
        profile_path = self._find_profile_path(browser_name, profile_name)
        if profile_path is None:
            self._refresh_profiles()
            return

        browser_obj = next((b for b in ALL_BROWSERS if b.name == browser_name), None)
        if browser_obj is not None and browser_obj.is_running():
            QMessageBox.warning(self, "Browser running", _CLOSE_BROWSER_HINT)
            return
        dlg = InitialUploadDialog(
            self,
            profile_path=profile_path,
            folder=folder,
            previous_folder=self._displayed_folder(),
            browser_name=browser_name,
            profile_name=profile_name,
            ext_id_aliases=browser_obj.ext_id_aliases if browser_obj else None,
        )
        dlg.upload_done.connect(self._on_upload_done)
        dlg.start()

    def _on_upload_done(
        self, browser_name: str, profile_name: str, count: int, elapsed: float
    ) -> None:
        _LOG.info("Initial upload done: %d items in %.1fs", count, elapsed)
        self._refresh_profiles()
        self.settings_saved.emit()

    def _add_profile_row(
        self,
        layout: QVBoxLayout,
        browser_name: str,
        profile_name: str,
        folder: Path | None,
        is_running: bool,
        is_enabled: bool,
        prefix_widgets: list,
        profile_path: Path | None = None,
    ) -> None:
        add_profile_row(
            self._row_ctx,
            layout,
            browser_name,
            profile_name,
            folder,
            is_running,
            is_enabled,
            prefix_widgets,
            profile_path,
        )

    def _rebuild_profiles(self, folder: Path | None) -> None:
        layout = self._profiles_scroll_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._profile_states.clear()
        self._profile_progress.clear()
        self._browser_status_indicators.clear()
        self._apply_backup_buttons.clear()
        self._sync_toggle_buttons.clear()
        self._remove_profile_buttons.clear()

        saved_profiles = config_module.get_enabled_profiles()
        found_any = False

        for browser in self._browsers:
            profiles = browser.discover_profiles()
            if not profiles:
                continue
            found_any = True

            self._profile_states[browser.name] = {}
            browser_saved = set(saved_profiles.get(browser.name, []))
            is_running = (
                self._browser_monitor.is_running(browser.name)
                if self._browser_monitor
                else browser.is_running()
            )

            if len(profiles) == 1:
                profile_name = profiles[0].name
                is_enabled = profile_name in browser_saved
                self._profile_states[browser.name][profile_name] = is_enabled

                indicator = _make_status_indicator(is_running)
                self._browser_status_indicators[browser.name] = indicator
                self._add_profile_row(
                    layout,
                    browser.name,
                    profile_name,
                    folder,
                    is_running,
                    is_enabled,
                    prefix_widgets=[indicator, QLabel(f"<b>{browser.name}</b>")],
                    profile_path=profiles[0],
                )
            else:
                header_row = QWidget()
                header_row.setObjectName("profile_row")
                header_row.setStyleSheet(PROFILE_ROW_STYLE)
                header_layout = QHBoxLayout(header_row)
                header_layout.setContentsMargins(0, 0, 0, 0)
                header_layout.setSpacing(4)

                indicator = _make_status_indicator(is_running)
                self._browser_status_indicators[browser.name] = indicator
                header_layout.addWidget(indicator)
                header_layout.addWidget(QLabel(f"<b>{browser.name}</b>"))
                header_layout.addStretch()
                layout.addWidget(header_row)

                for profile_path in profiles:
                    profile_name = profile_path.name
                    friendly = browser.get_profile_name(profile_path)
                    display = (
                        f"{friendly}  ({profile_name})"
                        if friendly != profile_name
                        else profile_name
                    )
                    is_enabled = profile_name in browser_saved
                    self._profile_states[browser.name][profile_name] = is_enabled

                    spacer = QLabel()
                    spacer.setFixedWidth(12)
                    self._add_profile_row(
                        layout,
                        browser.name,
                        profile_name,
                        folder,
                        is_running,
                        is_enabled,
                        prefix_widgets=[spacer, QLabel(f"• {display}")],
                        profile_path=profile_path,
                    )

        if not found_any:
            layout.addWidget(QLabel("No supported browsers detected."))

        layout.addStretch()

        if self._profiles_group:
            self._profiles_group.setVisible(True)
        if self._selects_row:
            self._selects_row.setVisible(True)
        if self._activity_log_check and self._activity_log_check.isChecked():
            self._activity_log.enable()

        if self._desktop_buttons is not None:
            self._desktop_buttons.refresh()
        self.adjustSize()

    def _refresh_extension_count(self, folder: Path | None) -> None:
        if self._extensions_btn is None:
            return
        count = 0
        if folder is not None:
            from src.settings.extensions_manager import extension_backup_count

            count = extension_backup_count(folder)
        self._extensions_btn.setText(f"Extensions ({count})" if count else "Extensions")

    def _refresh_profiles(self) -> None:
        folder = config_module.get_sync_folder()
        self._show_folder(folder)
        if folder and folder.is_dir():
            has_data = _sync_folder_has_data(folder)
            self._clean_btn.setVisible(has_data)
            self._refresh_extension_count(folder if has_data else None)
            self._rebuild_profiles(folder)
        else:
            self._clean_btn.hide()
            self._hide_profiles()

    def _do_remove_profile(self, browser_name: str, profile_name: str, profile_path: Path) -> None:
        is_running = (
            self._browser_monitor.is_running(browser_name) if self._browser_monitor else False
        )
        if is_running:
            QMessageBox.warning(self, "Browser Running", _CLOSE_BROWSER_HINT)
            return

        folder = self._displayed_folder()
        reply = QMessageBox.question(
            self,
            "Remove Profile",
            f"Permanently delete {browser_name} profile '{profile_name}' from disk?\n\n"
            f"{profile_path}\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        browser = next(b for b in self._browsers if b.name == browser_name)
        try:
            with config_module.folder_operation(folder):
                remove_local_profile(browser, profile_name, profile_path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot remove profile", str(exc))
            return
        _LOG.info("Deleted profile directory: %s", profile_path)
        self._refresh_profiles()
        self.settings_saved.emit()

    def update_profile_progress(
        self, browser: str, profile: str, direction: str, count: int, elapsed: float
    ) -> None:
        key = (browser, profile)
        if key not in self._profile_progress:
            return
        progress_bar, info_label = self._profile_progress[key]
        progress_bar.setRange(0, 0)
        progress_bar.setVisible(True)
        rate = count / elapsed if elapsed > 0.1 else 0
        info_text = f"{direction}: {count} items • {elapsed:.0f}s"
        if rate > 0:
            info_text += f" • ~{rate:.1f} items/s"
        info_label.setText(info_text)
        info_label.setVisible(True)

    def hide_profile_progress(self, browser: str, profile: str) -> None:
        key = (browser, profile)
        if key not in self._profile_progress:
            return
        progress_bar, info_label = self._profile_progress[key]
        progress_bar.setVisible(False)
        info_label.setVisible(False)

    def _browse_folder(self) -> None:
        current = self._folder_edit.text() if self._folder_edit else ""
        chosen = QFileDialog.getExistingDirectory(self, "Select sync folder", current)
        if chosen and chosen == current:
            self._on_folder_changed(chosen)
        elif chosen and self._folder_edit:
            self._folder_edit.setText(chosen)

    def _clean_sync_folder(self, *, skip_confirmation: bool = False) -> None:
        folder = self._displayed_folder()
        if folder is None or not folder.is_dir():
            return

        if not skip_confirmation:
            reply = QMessageBox.question(
                self,
                "Clean Sync Folder",
                f"This will delete all synced data in:\n{folder}\n\n"
                "Are you sure you want to start from scratch?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        target = folder / SYNC_DIR_NAME
        try:
            with config_module.folder_operation(folder):
                if target.exists():
                    shutil.rmtree(target)
                config_module.update(
                    enabled_profiles={},
                    enabled_browsers={},
                    profiles_needing_restore={},
                    pending_extension_restores={},
                    extension_observations={},
                )
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot clean sync folder", str(exc))
            return

        _LOG.info("Sync folder cleaned: %s", folder)
        self.settings_saved.emit()
        self._refresh_for_folder(folder)

    def _get_sync_dir_or_warn(self) -> Path | None:
        sync_folder = self._displayed_folder()
        if sync_folder != config_module.get_sync_folder():
            QMessageBox.warning(self, "Sync folder changed", "Refresh Settings and try again.")
            return None
        if not sync_folder or not sync_folder.exists():
            QMessageBox.warning(self, "No Sync Folder", "Please configure a sync folder first.")
            return None
        current_dir = sync_folder / SYNC_DIR_NAME
        if not current_dir.is_dir():
            QMessageBox.information(
                self,
                "No Backup",
                "No backup found.\n\nRun a sync first to create the backup.",
            )
            return None
        return current_dir

    def _open_shortcuts_editor(self) -> None:
        current_dir = self._get_sync_dir_or_warn()
        if current_dir is None:
            return

        shortcuts_json_path = current_dir / "search_shortcuts.json"
        if not shortcuts_json_path.exists():
            QMessageBox.information(
                self,
                "No Shortcuts Yet",
                "Search shortcuts haven't been extracted yet.\n\n"
                "They will be created on the next sync.",
            )
            return
        editor = ShortcutsEditorDialog(self, shortcuts_json_path=shortcuts_json_path)
        editor.exec()

    def _open_extension_links(self) -> None:
        from src.settings.extensions_manager import ExtensionsManagerDialog

        if self._syncing:
            QMessageBox.information(self, "Sync in progress", "Wait for sync to finish first.")
            return

        current_dir = self._get_sync_dir_or_warn()
        if current_dir is None:
            return

        try:
            dlg = ExtensionsManagerDialog(self, sync_folder=current_dir.parent)
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to open extensions manager:\n{exc}")
            return
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._refresh_extension_count(current_dir.parent)
            if not dlg.restoring:
                self.sync_requested.emit(current_dir.parent)

    def _open_flags_manager(self) -> None:
        from src.settings.flags_manager import FlagsManagerDialog

        current_dir = self._get_sync_dir_or_warn()
        if current_dir is None:
            return

        try:
            dlg = FlagsManagerDialog(self, sync_folder=current_dir.parent)
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to open flags manager:\n{exc}")
            return
        dlg.exec()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._activity_log.cleanup()
        if self._browser_monitor is not None:
            try:
                self._browser_monitor.state_changed.disconnect(self._on_browser_state_changed)
            except RuntimeError:
                pass
        super().closeEvent(event)

    def _load_current_settings(self) -> None:
        sync_folder = config_module.get_sync_folder()
        if sync_folder and self._folder_edit:
            self._show_folder(sync_folder)
            if sync_folder.is_dir():
                self._refresh_for_folder(sync_folder)
            else:
                self._hide_profiles()
        else:
            self._hide_profiles()

        if self._autostart_check is not None:
            self._autostart_check.setChecked(config_module.get_autostart())
