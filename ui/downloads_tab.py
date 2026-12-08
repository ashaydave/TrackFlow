"""
Downloads Tab — TrackFlow Phase 2
Provides three sub-tabs:
  1. Queue     — YouTube URL / manual download queue with per-row progress
  2. Subscriptions — Watch YouTube playlists and Apple Music / Shazam playlists
  3. SoulSeek  — Filesystem watcher for the SoulSeek download folder
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QFileDialog, QTabWidget,
    QSplitter, QGroupBox, QInputDialog, QSizePolicy, QProgressBar, QMessageBox,
    QApplication, QComboBox, QSpinBox, QCheckBox,
)
from PyQt6.QtGui import QColor

sys.path.insert(0, str(Path(__file__).parent.parent))
from paths import get_data_dir
from downloader.yt_handler import (
    DownloadWorker, find_ffmpeg, is_bot_check,
)
from downloader.watcher import FolderWatcher
from downloader.playlist_sync import (
    YouTubePlaylistSource,
    AppleMusicSource,
    AppleMusicURLSource,
    SpotifyPlaylistSource,
    PlaylistSyncWorker,
    load_sync_state,
    mark_track_downloaded,
    detect_apple_music_xml,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONFIG_FILE = get_data_dir() / "downloads_config.json"

_STATUS_PENDING     = "Pending"
_STATUS_DOWNLOADING = "Downloading…"
_STATUS_DONE        = "✓ Done"
_STATUS_IMPORTING   = "⬆ Importing…"
_STATUS_CANCELLED   = "✕ Cancelled"

_COLOR_DONE    = QColor(0, 200, 80)
_COLOR_ERROR   = QColor(255, 60, 60)
_COLOR_PENDING = QColor(80, 95, 130)
_COLOR_ACTIVE  = QColor(0, 160, 255)


# ---------------------------------------------------------------------------
# DownloadsTab
# ---------------------------------------------------------------------------

class DownloadsTab(QWidget):
    """
    Top-level Downloads tab widget.

    Signals
    -------
    import_requested(file_path)  — tell MainWindow to add this file to the library
    notify(title, body)          — request a desktop notification
    """

    import_requested = pyqtSignal(str)
    notify           = pyqtSignal(str, str)

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(self, parent=None):
        super().__init__(parent)

        # Detect ffmpeg once at startup — enables MP3 320 kbps output
        self._ffmpeg_path: str | None = find_ffmpeg()

        # Queue state: list of dicts
        # {url, title, source_label, status, file_path, worker_key}
        self._queue: list[dict] = []
        # queue index -> running worker. Downloads run concurrently up to
        # _max_parallel; measured ~2.3x faster than serial at 4 workers.
        self._workers: dict[int, DownloadWorker] = {}
        self._max_parallel: int = 3
        # Set when YouTube demands bot verification. Applied per-IP, so
        # continuing would fail every remaining track and dig the hole
        # deeper — the queue holds until the user acts.
        self._bot_checked: bool = False

        # SoulSeek watcher state
        self._watcher = FolderWatcher()
        self._watcher.file_detected.connect(self._on_file_detected)
        self._watcher_items: list[dict] = []  # {file_path, size_mb, imported}

        # Subscription sync worker
        self._sync_worker: PlaylistSyncWorker | None = None

        # Not-found items from subscription sync
        self._not_found: list[dict] = []

        self._config: dict = {}
        self._load_config()

        self._build_ui()

        # Restore watcher if a watch dir was saved
        watch_dir = self._config.get("watch_dir", "")
        if watch_dir and Path(watch_dir).exists():
            self._start_watcher()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._sub_tabs = QTabWidget()
        self._sub_tabs.addTab(self._build_queue_tab(),     "⬇  Queue")
        self._sub_tabs.addTab(self._build_subs_tab(),      "📋  Subscriptions")
        self._sub_tabs.addTab(self._build_soulseek_tab(),  "🎵  SoulSeek Watcher")

        outer.addWidget(self._sub_tabs)

    # ── Queue tab ──────────────────────────────────────────────────────

    def _build_queue_tab(self) -> QWidget:
        page = QWidget()
        lay  = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        # Top controls row
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(6)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("Paste a YouTube URL or playlist URL…")
        self._url_edit.returnPressed.connect(self._on_add_url)
        ctrl_row.addWidget(self._url_edit, stretch=1)

        btn_add = QPushButton("+ Add")
        btn_add.setFixedWidth(72)
        btn_add.clicked.connect(self._on_add_url)
        ctrl_row.addWidget(btn_add)

        self.btn_download_all = QPushButton("▶  Download All")
        self.btn_download_all.setFixedWidth(130)
        self.btn_download_all.setObjectName("btn_primary")
        self.btn_download_all.clicked.connect(self._on_download_all)
        ctrl_row.addWidget(self.btn_download_all)

        self.btn_stop = QPushButton("⏹  Stop")
        self.btn_stop.setFixedWidth(80)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setToolTip("Stop the current download")
        self.btn_stop.clicked.connect(self._on_stop_download)
        self.btn_stop.setStyleSheet(
            "QPushButton { background: #3a1a1a; color: #ff8866; border: 1px solid #662222;"
            " border-radius: 4px; padding: 6px 10px; }"
            "QPushButton:hover { background: #5a2222; border-color: #cc4444; }"
            "QPushButton:disabled { color: #445566; border-color: #1a2233; background: #0f0f1a; }"
        )
        ctrl_row.addWidget(self.btn_stop)

        lay.addLayout(ctrl_row)

        # Output folder row
        folder_row = QHBoxLayout()
        folder_row.setSpacing(6)
        folder_row.addWidget(QLabel("Save to:"))
        self._output_dir_edit = QLineEdit()
        self._output_dir_edit.setPlaceholderText("Choose output folder…")
        self._output_dir_edit.setText(self._config.get("yt_output_dir", ""))
        self._output_dir_edit.textChanged.connect(
            lambda t: self._config.__setitem__("yt_output_dir", t) or self._save_config()
        )
        folder_row.addWidget(self._output_dir_edit, stretch=1)
        btn_browse = QPushButton("Browse")
        btn_browse.setFixedWidth(72)
        btn_browse.clicked.connect(self._browse_output_dir)
        folder_row.addWidget(btn_browse)
        lay.addLayout(folder_row)

        # Format indicator
        if self._ffmpeg_path:
            fmt_text = "🎵  Format: MP3 320 kbps  (ffmpeg detected)"
            fmt_color = "#00cc66"
        else:
            fmt_text = "🎵  Format: m4a (best quality)  — install ffmpeg for MP3 320 kbps"
            fmt_color = "#ffaa00"
        fmt_lbl = QLabel(fmt_text)
        fmt_lbl.setStyleSheet(f"color: {fmt_color}; font-size: 11px; padding: 2px 0;")
        lay.addWidget(fmt_lbl)

        # Cookies row — unlocks age-restricted videos
        cookie_row = QHBoxLayout()
        cookie_row.setSpacing(6)
        cookie_lbl = QLabel("🍪 Cookies (age-restricted videos):")
        cookie_lbl.setStyleSheet("font-size: 11px; color: #8899bb;")
        cookie_row.addWidget(cookie_lbl)

        self._cookie_combo = QComboBox()
        self._cookie_combo.addItems(
            ["None", "Firefox", "Edge", "Chrome", "Brave", "cookies.txt file…"])
        self._cookie_combo.setFixedWidth(150)
        self._cookie_combo.setToolTip(
            "Use your browser's logged-in YouTube session to download\n"
            "age-restricted videos.\n\n"
            "Firefox and Edge are the most reliable. Recent Chrome versions\n"
            "encrypt cookies and may fail — if so, use Firefox or export a\n"
            "cookies.txt file with a browser extension.")
        cookie_row.addWidget(self._cookie_combo)

        self._cookie_path_lbl = QLabel("")
        self._cookie_path_lbl.setStyleSheet("font-size: 11px; color: #556677;")
        cookie_row.addWidget(self._cookie_path_lbl, stretch=1)

        par_lbl = QLabel("Parallel downloads:")
        par_lbl.setStyleSheet("font-size: 11px; color: #8899bb;")
        cookie_row.addWidget(par_lbl)
        self._par_spin = QSpinBox()
        self._par_spin.setRange(1, 8)
        self._par_spin.setFixedWidth(56)
        self._par_spin.setToolTip(
            "How many tracks download at once.\n\n"
            "Most of the time per track is metadata lookup and MP3 encoding,\n"
            "not the transfer itself, so running several at once helps:\n"
            "measured ~1.8x at 2 workers and ~2.3x at 4 on a 5-track batch.\n"
            "Past 4 the gain flattens while YouTube rate-limiting risk\n"
            "rises, so 3-4 is the sweet spot.")
        self._max_parallel = max(1, min(8, int(self._config.get("max_parallel", 3))))
        self._par_spin.setValue(self._max_parallel)
        self._par_spin.valueChanged.connect(self._on_parallel_changed)
        cookie_row.addWidget(self._par_spin)
        lay.addLayout(cookie_row)

        # Restore saved cookie setting (connect the signal AFTER restoring
        # so the restore itself doesn't re-trigger the file dialog)
        saved_file    = self._config.get("cookies_file", "")
        saved_browser = self._config.get("cookies_browser", "")
        if saved_file:
            self._cookie_combo.setCurrentText("cookies.txt file…")
            self._cookie_path_lbl.setText(saved_file)
        elif saved_browser:
            self._cookie_combo.setCurrentText(saved_browser.capitalize())
        self._cookie_combo.currentTextChanged.connect(self._on_cookie_choice_changed)

        self._bot_banner = QLabel("")
        self._bot_banner.setWordWrap(True)
        self._bot_banner.setVisible(False)
        self._bot_banner.setStyleSheet(
            "QLabel { background: #3a2a10; color: #ffcc66;"
            " border: 1px solid #886622; border-radius: 4px;"
            " padding: 7px 10px; font-size: 12px; }")
        lay.addWidget(self._bot_banner)

        # Queue table
        self._queue_table = QTableWidget(0, 4)
        self._queue_table.setHorizontalHeaderLabels(["Title", "Source", "Status", "Action"])
        hdr = self._queue_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self._queue_table.setColumnWidth(3, 90)
        self._queue_table.verticalHeader().setDefaultSectionSize(28)
        self._queue_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._queue_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self._queue_table, stretch=1)

        # Bottom action row
        bottom_row = QHBoxLayout()
        btn_import_sel = QPushButton("⬆  Import Selected")
        btn_import_sel.setToolTip("Import selected done items into library (or all done if none selected)")
        btn_import_sel.clicked.connect(self._on_import_selected)
        bottom_row.addWidget(btn_import_sel)
        btn_remove_sel = QPushButton("✕  Remove Selected")
        btn_remove_sel.setToolTip("Remove selected rows from queue")
        btn_remove_sel.clicked.connect(self._on_remove_selected)
        bottom_row.addWidget(btn_remove_sel)
        btn_clear = QPushButton("Clear Done")
        btn_clear.setToolTip("Remove all completed rows from queue")
        btn_clear.clicked.connect(self._on_clear_done)
        bottom_row.addWidget(btn_clear)
        btn_retry_err = QPushButton("↻  Retry / Resume")
        btn_retry_err.setToolTip(
            "Re-queue every failed or cancelled row and start downloading.\n"
            "Use this to resume after Stop, as well as to retry errors.\n"
            "Tip: for age-restricted errors, set Cookies above first.")
        btn_retry_err.clicked.connect(self._on_retry_errors)
        bottom_row.addWidget(btn_retry_err)
        bottom_row.addStretch()
        lay.addLayout(bottom_row)

        return page

    # ── Subscriptions tab ──────────────────────────────────────────────

    def _build_subs_tab(self) -> QWidget:
        page   = QWidget()
        lay    = QVBoxLayout(page)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # Vertical splitter: subscriptions (top) / not-found (bottom).
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setHandleWidth(6)
        splitter.setStyleSheet(
            "QSplitter::handle { background: #1a2a3a; }")

        # ── Top half: add-row + unified subscriptions table ────────────
        top_widget = QWidget()
        top_lay    = QVBoxLayout(top_widget)
        top_lay.setContentsMargins(0, 0, 0, 4)
        top_lay.setSpacing(8)

        # Add row: [source ▼] [URL field] [+ Add]
        add_group = QGroupBox("Add a Playlist")
        add_lay   = QHBoxLayout(add_group)
        add_lay.setContentsMargins(8, 6, 8, 6)
        add_lay.setSpacing(6)

        self._src_combo = QComboBox()
        self._src_combo.addItems(
            ["YouTube", "Spotify", "Apple Music", "iTunes XML / Shazam"])
        self._src_combo.setFixedWidth(160)
        self._src_combo.currentTextChanged.connect(self._on_src_combo_changed)
        add_lay.addWidget(self._src_combo)

        self._add_url_edit = QLineEdit()
        self._add_url_edit.setPlaceholderText(
            "Paste a youtube.com playlist URL and press Enter…")
        self._add_url_edit.returnPressed.connect(self._on_add_subscription)
        add_lay.addWidget(self._add_url_edit, stretch=1)

        btn_add_sub = QPushButton("+ Add")
        btn_add_sub.setFixedWidth(72)
        btn_add_sub.clicked.connect(self._on_add_subscription)
        add_lay.addWidget(btn_add_sub)
        top_lay.addWidget(add_group)

        # Hidden XML path field — used by _source_for_sub for iTunes XML playlists
        self._xml_edit = QLineEdit()
        self._xml_edit.setText(self._config.get("apple_music_xml", ""))
        self._xml_edit.textChanged.connect(
            lambda t: self._config.__setitem__("apple_music_xml", t) or self._save_config()
        )
        self._xml_edit.setVisible(False)

        # Unified subscriptions table
        subs_group = QGroupBox("Subscribed Playlists")
        subs_lay   = QVBoxLayout(subs_group)
        subs_lay.setContentsMargins(8, 6, 8, 6)
        subs_lay.setSpacing(6)

        self._subs_table = QTableWidget(0, 6)
        self._subs_table.setHorizontalHeaderLabels(
            ["Playlist", "Source", "Folder", "", "", ""])
        hdr = self._subs_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for _c in range(1, 6):
            hdr.setSectionResizeMode(_c, QHeaderView.ResizeMode.ResizeToContents)
        self._subs_table.verticalHeader().setVisible(False)
        self._subs_table.verticalHeader().setDefaultSectionSize(30)
        self._subs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._subs_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        subs_lay.addWidget(self._subs_table, stretch=1)

        folder_hint = QLabel(
            "ℹ  Folder = where this playlist's tracks download. "
            "\"Default\" uses the Queue tab's Save-to folder — click to change.  "
            "Reset clears just that playlist's sync history.")
        folder_hint.setStyleSheet("color: #556677; font-size: 11px;")
        folder_hint.setWordWrap(True)
        subs_lay.addWidget(folder_hint)
        top_lay.addWidget(subs_group, stretch=1)

        # ── Sync controls ──────────────────────────────────────────────
        sync_row = QHBoxLayout()
        self.btn_sync = QPushButton("🔄  Sync All")
        self.btn_sync.setObjectName("btn_primary")
        self.btn_sync.clicked.connect(self._on_sync_now)
        sync_row.addWidget(self.btn_sync)

        btn_clear_cache = QPushButton("🗑  Clear Cache")
        btn_clear_cache.setToolTip(
            "Reset sync history — every track in your playlists will be\n"
            "treated as new and re-queued on the next sync.\n\n"
            "Use this if a playlist sync said '0 new tracks' but you\n"
            "expected tracks to appear (e.g. after testing).")
        btn_clear_cache.clicked.connect(self._on_clear_sync_cache)
        sync_row.addWidget(btn_clear_cache)

        self._auto_sync_chk = QCheckBox("Sync on startup")
        self._auto_sync_chk.setToolTip(
            "Check every subscribed playlist automatically, 2 seconds after\n"
            "the app launches.\n\n"
            "Off by default: a sync can queue hundreds of downloads, and a\n"
            "large burst of requests risks YouTube rate-limiting. Leave it\n"
            "off and sync when you actually want new tracks.")
        self._auto_sync_chk.setChecked(bool(self._config.get("auto_sync", False)))
        self._auto_sync_chk.stateChanged.connect(self._on_auto_sync_toggled)
        sync_row.addWidget(self._auto_sync_chk)

        self._sync_status_lbl = QLabel("")
        self._sync_status_lbl.setObjectName("meta_text")
        sync_row.addWidget(self._sync_status_lbl)
        sync_row.addStretch()
        top_lay.addLayout(sync_row)

        cache_hint = QLabel(
            "ℹ  Already-synced tracks are remembered so they won't re-queue "
            "on every launch. Click \"🗑 Clear Cache\" to reset.")
        cache_hint.setStyleSheet("color: #556677; font-size: 11px;")
        cache_hint.setWordWrap(True)
        top_lay.addWidget(cache_hint)

        splitter.addWidget(top_widget)

        # ── Bottom half: Not found on YouTube ──────────────────────────
        nf_widget = QWidget()
        nf_outer  = QVBoxLayout(nf_widget)
        nf_outer.setContentsMargins(4, 0, 4, 4)
        nf_outer.setSpacing(4)

        nf_group = QGroupBox("⚠  Not Found on YouTube")
        nf_lay   = QVBoxLayout(nf_group)
        nf_lay.setContentsMargins(8, 4, 8, 4)
        nf_lay.setSpacing(4)

        self._nf_table = QTableWidget(0, 3)
        self._nf_table.setHorizontalHeaderLabels(["Title", "Artist", "Source"])
        self._nf_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch)
        self._nf_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents)
        self._nf_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents)
        self._nf_table.verticalHeader().setVisible(False)
        self._nf_table.verticalHeader().setDefaultSectionSize(24)
        self._nf_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._nf_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        nf_lay.addWidget(self._nf_table, stretch=1)

        nf_btn_row = QHBoxLayout()
        btn_retry = QPushButton("Retry Selected")
        btn_retry.clicked.connect(self._on_retry_not_found)
        nf_btn_row.addWidget(btn_retry)
        btn_remove_nf = QPushButton("Remove Selected")
        btn_remove_nf.clicked.connect(self._on_remove_not_found)
        nf_btn_row.addWidget(btn_remove_nf)
        nf_btn_row.addStretch()
        nf_lay.addLayout(nf_btn_row)
        nf_outer.addWidget(nf_group, stretch=1)

        splitter.addWidget(nf_widget)

        # Give the bottom (Not Found) section more initial space
        splitter.setSizes([340, 260])

        lay.addWidget(splitter, stretch=1)

        # Populate subscription tables from saved config
        self._refresh_subscription_tables()

        return page

    # ── SoulSeek tab ───────────────────────────────────────────────────

    def _build_soulseek_tab(self) -> QWidget:
        page = QWidget()
        lay  = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        # Watch folder row
        watch_row = QHBoxLayout()
        watch_row.addWidget(QLabel("Watch folder:"))
        self._watch_dir_edit = QLineEdit()
        self._watch_dir_edit.setPlaceholderText(
            "Path to SoulSeek completed downloads folder…")
        self._watch_dir_edit.setText(self._config.get("watch_dir", ""))
        watch_row.addWidget(self._watch_dir_edit, stretch=1)
        btn_watch_browse = QPushButton("Browse")
        btn_watch_browse.setFixedWidth(72)
        btn_watch_browse.clicked.connect(self._browse_watch_dir)
        watch_row.addWidget(btn_watch_browse)
        self.btn_watch_toggle = QPushButton("▶  Start Watching")
        self.btn_watch_toggle.setFixedWidth(130)
        self.btn_watch_toggle.clicked.connect(self._toggle_watcher)
        watch_row.addWidget(self.btn_watch_toggle)
        lay.addLayout(watch_row)

        # Status label
        self._watch_status_lbl = QLabel("Not watching.")
        self._watch_status_lbl.setObjectName("meta_text")
        lay.addWidget(self._watch_status_lbl)

        # Detected files table
        self._ss_table = QTableWidget(0, 4)
        self._ss_table.setHorizontalHeaderLabels(["Filename", "Size", "Status", "Action"])
        hdr = self._ss_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self._ss_table.verticalHeader().setDefaultSectionSize(28)
        self._ss_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self._ss_table, stretch=1)

        # Bottom row
        bottom_row = QHBoxLayout()
        btn_import_all = QPushButton("⬆  Import All New")
        btn_import_all.clicked.connect(self._on_import_all_new)
        bottom_row.addWidget(btn_import_all)
        bottom_row.addStretch()
        lay.addLayout(bottom_row)

        return page

    # ------------------------------------------------------------------
    # Queue tab — actions
    # ------------------------------------------------------------------

    def _on_cookie_choice_changed(self, text: str) -> None:
        """Persist the cookie source used for age-restricted downloads."""
        self._cookie_warned = False   # allow a fresh warning for the new source
        if text == "None":
            self._config["cookies_browser"] = ""
            self._config["cookies_file"] = ""
            self._cookie_path_lbl.setText("")
        elif text.startswith("cookies.txt"):
            f, _ = QFileDialog.getOpenFileName(
                self, "Select cookies.txt", str(Path.home()),
                "Text Files (*.txt);;All Files (*)")
            if f:
                self._config["cookies_file"] = f
                self._config["cookies_browser"] = ""
                self._cookie_path_lbl.setText(f)
            else:
                # Dialog cancelled — revert to None without re-triggering
                self._cookie_combo.blockSignals(True)
                self._cookie_combo.setCurrentText("None")
                self._cookie_combo.blockSignals(False)
                self._config["cookies_browser"] = ""
                self._config["cookies_file"] = ""
                self._cookie_path_lbl.setText("")
        else:
            self._config["cookies_browser"] = text.lower()
            self._config["cookies_file"] = ""
            # Verify now rather than letting every download fail later
            ok, err = self._probe_browser_cookies(text.lower())
            if ok:
                self._cookie_path_lbl.setText(
                    f"✓ Reading YouTube cookies from {text}")
                self._cookie_path_lbl.setStyleSheet(
                    "font-size: 11px; color: #00cc66;")
            else:
                self._cookie_path_lbl.setText(
                    f"⚠ Can't read {text} cookies — {err}")
                self._cookie_path_lbl.setStyleSheet(
                    "font-size: 11px; color: #ffaa00;")
        self._save_config()

    @staticmethod
    def _probe_browser_cookies(browser: str) -> tuple[bool, str]:
        """Try reading cookies now; return (ok, short reason if not).

        Chrome-family browsers lock their cookie DB while running and, on
        recent versions, encrypt it in ways yt-dlp can't always undo — so
        surface that at selection time.
        """
        try:
            from yt_dlp.cookies import extract_cookies_from_browser
            extract_cookies_from_browser(browser)
            return True, ""
        except Exception as exc:
            msg = str(exc)
            low = msg.lower()
            if "could not copy" in low or "locked" in low:
                return False, f"close {browser.capitalize()} completely, then re-select it"
            if "dpapi" in low or "decrypt" in low:
                return False, "this browser encrypts cookies; try Firefox or a cookies.txt file"
            return False, msg.split("\n")[0][:90]

    def _on_parallel_changed(self, value: int) -> None:
        """Change how many downloads run at once, effective immediately."""
        self._max_parallel = value
        self._config["max_parallel"] = value
        self._save_config()
        # Raising the limit should put the new slots to work right away;
        # lowering it lets the extra workers finish and simply not refill.
        self._fill_download_slots()

    def _on_cookies_failed(self, message: str) -> None:
        """The chosen cookie source is unreadable — say so once, in place.

        The download itself already retried without cookies, so this is a
        warning rather than an error: only age-restricted videos are
        affected.
        """
        if getattr(self, "_cookie_warned", False):
            return
        self._cookie_warned = True
        src = (self._config.get("cookies_browser") or "").capitalize() or "cookies.txt"
        hint = (f"close {src} completely and retry"
                if src in ("Chrome", "Edge", "Brave", "Firefox")
                else "check the file path")
        self._cookie_path_lbl.setText(
            f"⚠ Couldn't read {src} cookies — downloading without them "
            f"({hint}). Age-restricted videos will still fail.")
        self._cookie_path_lbl.setStyleSheet("font-size: 11px; color: #ffaa00;")

    def _on_add_url(self) -> None:
        url = self._url_edit.text().strip()
        if not url:
            return
        self._url_edit.clear()

        # If it's a YouTube playlist URL, expand it into individual track rows
        # (same as the Subscriptions tab). Otherwise add as a single URL.
        if self._is_youtube_playlist_url(url):
            self._expand_and_queue_youtube_playlist(url)
        else:
            self._add_to_queue(url, source_label="Manual")

    @staticmethod
    def _is_youtube_playlist_url(url: str) -> bool:
        """Return True if the URL looks like a YouTube playlist."""
        u = url.lower()
        if "youtube.com/playlist" in u:
            return True
        # /watch URLs with a list= parameter are also playlists
        if ("youtube.com/watch" in u or "youtu.be/" in u) and "list=" in u:
            return True
        return False

    def _expand_and_queue_youtube_playlist(self, url: str) -> None:
        """Use yt-dlp extract_flat to fetch playlist entries, then queue each.

        Falls back to queueing the playlist URL as-is if extraction fails.
        """
        from downloader.playlist_sync import YouTubePlaylistSource

        # Briefly show a status message so the user knows we're working
        self._sync_status_lbl_safe_set("Resolving playlist…")
        QApplication.processEvents()

        try:
            tracks = YouTubePlaylistSource(url, label="Manual").get_tracks()
        except Exception:
            tracks = []

        self._sync_status_lbl_safe_set("")

        if not tracks:
            self._add_to_queue(url, source_label="Manual")
            QMessageBox.warning(
                self, "Playlist Empty",
                "Could not fetch tracks from that playlist (it may be "
                "private or empty). Added the playlist URL as-is — "
                "yt-dlp will attempt to download it directly.")
            return

        for t in tracks:
            track_url = t.get("url") or ""
            title = t.get("title") or track_url
            if not track_url:
                continue
            self._add_to_queue(track_url, title=title, source_label="Manual")

    def _sync_status_lbl_safe_set(self, text: str) -> None:
        """Set sync status label if it exists (it's on the Subscriptions tab)."""
        lbl = getattr(self, "_sync_status_lbl", None)
        if lbl is not None:
            lbl.setText(text)

    def _add_to_queue(self, url: str, title: str = "",
                      source_label: str = "Manual",
                      output_dir: str = "",
                      source_id: str = "", track_id: str = "",
                      search_title: str = "", search_artist: str = "") -> None:
        """Add a URL to the queue list and insert a row in the table.

        ``output_dir`` overrides the global Save-to folder for this item
        (used by per-playlist subscription folders).
        """
        item = {
            "url":          url,
            "title":        title or url,
            "source_label": source_label,
            "status":       _STATUS_PENDING,
            "file_path":    None,
            "output_dir":   output_dir,
            # Provenance, so a finished download can be confirmed in
            # sync_state (see _on_dl_done).
            "source_id":    source_id,
            "track_id":     track_id,
            # Lets the download fall back to another upload of the same
            # song if this URL turns out to be unplayable.
            "search_title":  search_title,
            "search_artist": search_artist,
        }
        self._queue.append(item)
        row = self._queue_table.rowCount()
        self._queue_table.insertRow(row)

        q_idx = len(self._queue) - 1
        title_item = QTableWidgetItem(item["title"])
        title_item.setToolTip(url)
        title_item.setData(Qt.ItemDataRole.UserRole, q_idx)
        self._queue_table.setItem(row, 0, title_item)
        self._queue_table.setItem(row, 1, QTableWidgetItem(source_label))
        status_item = QTableWidgetItem(_STATUS_PENDING)
        status_item.setForeground(_COLOR_PENDING)
        self._queue_table.setItem(row, 2, status_item)
        # ✕ remove button for pending rows
        btn_rm = self._make_queue_item_remove_btn(q_idx)
        self._queue_table.setCellWidget(row, 3, btn_rm)

    def _on_download_all(self) -> None:
        self._clear_bot_check()
        self._fill_download_slots()

    def _fill_download_slots(self) -> None:
        """Start pending downloads until _max_parallel are in flight."""
        if self._bot_checked:
            return  # held until the user resolves the bot check
        global_dir = self._output_dir_edit.text().strip()

        for i, item in enumerate(self._queue):
            if len(self._workers) >= self._max_parallel:
                return
            if item["status"] != _STATUS_PENDING or i in self._workers:
                continue
            # Each item may carry its own output folder (per-playlist
            # subscription folders); otherwise use the global Save-to.
            out = item.get("output_dir") or global_dir
            if not out:
                return  # no folder configured — silently wait
            output_path = Path(out)
            output_path.mkdir(parents=True, exist_ok=True)
            self._start_download_item(i, output_path)

    def _start_download_item(self, queue_idx: int, output_dir: Path) -> None:
        item = self._queue[queue_idx]
        item["status"] = _STATUS_DOWNLOADING

        # Update table row
        row = self._row_for_queue_idx(queue_idx)
        if row >= 0:
            status_item = QTableWidgetItem("⬇  0%")
            status_item.setForeground(_COLOR_ACTIVE)
            self._queue_table.setItem(row, 2, status_item)
            # Replace ✕ with a cancel hint while downloading
            self._queue_table.removeCellWidget(row, 3)
            self._queue_table.setItem(row, 3, QTableWidgetItem(""))

        self.btn_stop.setEnabled(True)

        worker = DownloadWorker(
            item["url"], output_dir,
            prefer_mp3=True,
            ffmpeg_path=self._ffmpeg_path,
            cookies_file=self._config.get("cookies_file") or None,
            cookies_browser=self._config.get("cookies_browser") or None,
            search_title=item.get("search_title", ""),
            search_artist=item.get("search_artist", ""),
        )
        # Bind each signal to this item's queue index. Several downloads run
        # at once, and two queue rows can share a URL (same track in two
        # playlists), so the index — not the URL — identifies the row.
        i = queue_idx
        worker.progress.connect(lambda _u, f, i=i: self._on_dl_progress(i, f))
        worker.title_found.connect(lambda _u, t, i=i: self._on_dl_title_found(i, t))
        worker.done.connect(lambda _u, p, i=i: self._on_dl_done(i, p))
        worker.error.connect(lambda _u, m, i=i: self._on_dl_error(i, m))
        worker.cookies_failed.connect(self._on_cookies_failed)
        worker.substituted.connect(lambda _o, n, i=i: self._on_dl_substituted(i, n))
        self._workers[queue_idx] = worker
        worker.start()

    def _finish_worker(self, queue_idx: int) -> None:
        """Retire a finished worker and top the pool back up."""
        self._workers.pop(queue_idx, None)
        self.btn_stop.setEnabled(bool(self._workers))
        self._fill_download_slots()

    def _on_dl_substituted(self, q_idx: int, new_url: str) -> None:
        """The queued video was unplayable; another upload is being used."""
        if 0 <= q_idx < len(self._queue):
            self._queue[q_idx]["url"] = new_url
        row = self._row_for_queue_idx(q_idx)
        item = self._queue_table.item(row, 0) if row >= 0 else None
        if item is not None:
            item.setToolTip(
                f"Original video was unavailable (often a YouTube Music "
                f"track that needs a sign-in).\nDownloading this instead:\n"
                f"{new_url}")

    def _on_dl_progress(self, q_idx: int, fraction: float) -> None:
        row = self._row_for_queue_idx(q_idx)
        if row >= 0:
            pct = int(fraction * 100)
            status_item = QTableWidgetItem(f"⬇  {pct}%")
            status_item.setForeground(_COLOR_ACTIVE)
            self._queue_table.setItem(row, 2, status_item)

    def _on_dl_title_found(self, q_idx: int, title: str) -> None:
        if 0 <= q_idx < len(self._queue):
            self._queue[q_idx]["title"] = title
        row = self._row_for_queue_idx(q_idx)
        if row >= 0:
            self._queue_table.item(row, 0).setText(title)

    def _on_dl_done(self, q_idx: int, file_path: str) -> None:
        title = ""
        if 0 <= q_idx < len(self._queue):
            item = self._queue[q_idx]
            item["status"] = _STATUS_DONE
            item["file_path"] = file_path
            title = item.get("title", "")
            # Only now is the track genuinely synced. Recording it here
            # (rather than when it was queued) is what lets an interrupted
            # playlist resume instead of needing a full cache reset.
            if item.get("source_id") and item.get("track_id"):
                mark_track_downloaded(
                    item["source_id"], item["track_id"], file_path)

        row = self._row_for_queue_idx(q_idx)
        if row >= 0:
            status_item = QTableWidgetItem(_STATUS_DONE)
            status_item.setForeground(_COLOR_DONE)
            self._queue_table.setItem(row, 2, status_item)

            btn = QPushButton("⬆ Import")
            btn.setFixedSize(88, 22)
            btn.setStyleSheet(
                "QPushButton { background: #003d1a; color: #00cc66; border: 1px solid #006622;"
                " border-radius: 3px; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background: #005522; border-color: #00aa44; }"
            )
            fp = file_path
            btn.clicked.connect(lambda _c=False, p=fp: self.import_requested.emit(p))
            self._queue_table.setCellWidget(row, 3, btn)

        self.notify.emit("Download complete", title or Path(file_path).stem)
        self._finish_worker(q_idx)

    def _on_dl_error(self, q_idx: int, message: str) -> None:
        row = self._row_for_queue_idx(q_idx)
        # Make age-restriction errors actionable
        if is_bot_check(message):
            display = "⚠ Blocked"
            tooltip = (
                "YouTube asked this connection to confirm it isn't a bot.\n\n"
                "It applies to your whole connection, not this track, so\n"
                "the queue is paused — retrying now would fail everything\n"
                "and keep the block alive longer.\n\n"
                "Fix: set Cookies above to a cookies.txt file, wait a\n"
                "while, then click Retry Errors."
            )
            self._enter_bot_check()
        elif "Sign in to confirm your age" in message or "age" in message.lower():
            display = "⚠ Age-restricted"
            tooltip = (
                "This video requires age verification.\n\n"
                "Fix: set 🍪 Cookies at the top of this tab to your browser\n"
                "(Firefox is most reliable) or a cookies.txt file, then\n"
                "click ↻ Retry Errors."
            )
        else:
            display = "⚠ Error"
            tooltip = message

        if 0 <= q_idx < len(self._queue):
            self._queue[q_idx]["status"] = display
        if row >= 0:
            status_item = QTableWidgetItem(display)
            status_item.setForeground(_COLOR_ERROR)
            status_item.setToolTip(tooltip)
            self._queue_table.setItem(row, 2, status_item)

        self._finish_worker(q_idx)

    def _enter_bot_check(self) -> None:
        """Pause the queue after YouTube's bot check and explain why."""
        if self._bot_checked:
            return
        self._bot_checked = True
        pending = sum(1 for it in self._queue
                      if it["status"] == _STATUS_PENDING)
        self._bot_banner.setText(
            "⚠  YouTube asked this connection to confirm it isn't a bot, "
            f"so downloads are paused ({pending} still queued). This applies "
            "to your whole connection, so every download would fail and "
            "hammering it keeps the block alive longer.  Set Cookies above "
            "to a cookies.txt file, give it some time, then click Retry "
            "Errors to resume."
        )
        self._bot_banner.setVisible(True)
        self.notify.emit(
            "Downloads paused",
            "YouTube requested bot verification — set cookies and retry.")

    def _clear_bot_check(self) -> None:
        """Let downloads resume (user asked to retry)."""
        self._bot_checked = False
        self._bot_banner.setVisible(False)

    def _on_import_selected(self) -> None:
        selected_rows = {idx.row() for idx in self._queue_table.selectedIndexes()}
        # If nothing selected, import every done row as a convenience
        import_all = not selected_rows
        for row in range(self._queue_table.rowCount()):
            status_item = self._queue_table.item(row, 2)
            if status_item and status_item.text() == _STATUS_DONE:
                if import_all or row in selected_rows:
                    q_idx = self._queue_idx_for_row(row)
                    if q_idx >= 0 and self._queue[q_idx].get("file_path"):
                        self.import_requested.emit(self._queue[q_idx]["file_path"])

    def _on_clear_done(self) -> None:
        rows_to_remove = [
            r for r in range(self._queue_table.rowCount() - 1, -1, -1)
            if self._queue_table.item(r, 2)
               and self._queue_table.item(r, 2).text() == _STATUS_DONE
        ]
        for r in rows_to_remove:
            self._queue_table.removeRow(r)
        self._queue = [
            item for item in self._queue
            if item["status"] != _STATUS_DONE
        ]

    @staticmethod
    def _is_retryable(status: str) -> bool:
        """Rows a retry should pick up: failures and cancellations.

        Stop marks rows cancelled, and those need to be resumable too —
        otherwise stopping a queue strands every remaining track.
        """
        return status.startswith("⚠") or status == _STATUS_CANCELLED

    def _on_retry_errors(self) -> None:
        """Re-queue every failed or cancelled row and start downloading."""
        self._clear_bot_check()
        retried = 0
        for row in range(self._queue_table.rowCount()):
            q_idx = self._queue_idx_for_row(row)
            if q_idx < 0 or q_idx >= len(self._queue):
                continue
            if self._is_retryable(self._queue[q_idx]["status"]):
                self._queue[q_idx]["status"] = _STATUS_PENDING
                si = QTableWidgetItem(_STATUS_PENDING)
                si.setForeground(_COLOR_PENDING)
                self._queue_table.setItem(row, 2, si)
                retried += 1
        if retried:
            self._fill_download_slots()

    def _on_stop_download(self) -> None:
        """Stop current download and cancel ALL pending items in the queue."""
        # 1) Terminate every in-flight worker and mark its row Cancelled
        for q_idx, worker in list(self._workers.items()):
            if worker.isRunning():
                worker.terminate()
                worker.wait(3000)
            if 0 <= q_idx < len(self._queue):
                self._queue[q_idx]["status"] = _STATUS_CANCELLED
            row = self._row_for_queue_idx(q_idx)
            if row >= 0:
                si = QTableWidgetItem(_STATUS_CANCELLED)
                si.setForeground(_COLOR_ERROR)
                self._queue_table.setItem(row, 2, si)
                self._queue_table.setCellWidget(
                    row, 3, self._make_queue_item_remove_btn(q_idx))
        self._workers.clear()

        # 3) Cancel ALL pending items so the queue won't auto-resume
        for row in range(self._queue_table.rowCount()):
            status_item = self._queue_table.item(row, 2)
            if status_item and status_item.text() == _STATUS_PENDING:
                si = QTableWidgetItem(_STATUS_CANCELLED)
                si.setForeground(_COLOR_ERROR)
                self._queue_table.setItem(row, 2, si)
                q_idx = self._queue_idx_for_row(row)
                if q_idx >= 0 and q_idx < len(self._queue):
                    self._queue[q_idx]["status"] = _STATUS_CANCELLED
                    self._queue_table.setCellWidget(
                        row, 3, self._make_queue_item_remove_btn(q_idx))

        self.btn_stop.setEnabled(False)
        # Don't refill slots — the user explicitly stopped everything

    def _on_remove_selected(self) -> None:
        """Remove selected rows from the queue (non-active only)."""
        selected_rows = sorted(
            {idx.row() for idx in self._queue_table.selectedIndexes()},
            reverse=True,
        )
        if not selected_rows:
            return
        for row in selected_rows:
            q_idx = self._queue_idx_for_row(row)
            if q_idx >= 0:
                item = self._queue[q_idx]
                if item["status"] == _STATUS_DOWNLOADING:
                    continue  # skip active download — use Stop first
                item["status"] = "__removed__"
            self._queue_table.removeRow(row)

    def _make_queue_item_remove_btn(self, q_idx: int) -> QPushButton:
        """Tiny transparent ✕ button for pending/cancelled queue rows."""
        btn = QPushButton("✕")
        btn.setFixedSize(30, 22)
        btn.setToolTip("Remove from queue")
        btn.setStyleSheet(
            "QPushButton { color: #556677; border: none; background: transparent; font-size: 13px; }"
            "QPushButton:hover { color: #ff6666; }"
        )
        btn.clicked.connect(lambda _checked=False, idx=q_idx: self._remove_queue_item_by_idx(idx))
        return btn

    def _remove_queue_item_by_idx(self, q_idx: int) -> None:
        """Remove a queue item by its stored index (only if not currently downloading)."""
        if q_idx >= len(self._queue):
            return
        item = self._queue[q_idx]
        if item["status"] == _STATUS_DOWNLOADING:
            return  # can't remove active — use Stop first
        item["status"] = "__removed__"
        row = self._row_for_queue_idx(q_idx)
        if row >= 0:
            self._queue_table.removeRow(row)

    # ------------------------------------------------------------------
    # Subscriptions tab — actions
    # ------------------------------------------------------------------

    def _on_src_combo_changed(self, text: str) -> None:
        """Update the URL field placeholder to match the selected source."""
        placeholders = {
            "YouTube":     "Paste a youtube.com playlist URL and press Enter…",
            "Spotify":     "Paste an open.spotify.com/playlist/… URL and press Enter…",
            "Apple Music": "Paste a music.apple.com playlist URL and press Enter…",
        }
        if text in placeholders:
            self._add_url_edit.setEnabled(True)
            self._add_url_edit.setPlaceholderText(placeholders[text])
        else:  # iTunes XML / Shazam — no URL involved
            self._add_url_edit.setEnabled(False)
            self._add_url_edit.setPlaceholderText(
                "No URL needed — click + Add to pick a playlist from your iTunes library")

    def _on_add_subscription(self) -> None:
        """Add a subscription from the source dropdown + URL field."""
        if self._src_combo.currentText().startswith("iTunes"):
            self._on_add_am_playlist()
            return

        url = self._add_url_edit.text().strip()
        if not url:
            return

        # Detect the source from the URL domain — pasting a Spotify link
        # with "YouTube" selected still does the right thing.
        if "open.spotify.com/playlist" in url:
            sub_type = "spotify"
            default_label = url.rstrip("/").split("/")[-1].split("?")[0]
        elif "music.apple.com" in url:
            parts = url.rstrip("/").split("/")
            sub_type = "apple_music_url"
            default_label = parts[-2] if len(parts) >= 2 else "Apple Music"
        elif "youtube.com" in url or "youtu.be" in url:
            sub_type = "youtube"
            default_label = "YouTube Playlist"
        else:
            QMessageBox.warning(
                self, "Unrecognized URL",
                "Paste a playlist URL from YouTube, Spotify, or Apple Music:\n"
                "  •  youtube.com/playlist?list=…\n"
                "  •  open.spotify.com/playlist/…\n"
                "  •  music.apple.com/…/playlist/…")
            return

        subs = self._config.setdefault("subscriptions", [])
        if any(s.get("url") == url for s in subs):
            QMessageBox.information(
                self, "Already Added", "This playlist is already subscribed.")
            return

        label, ok = QInputDialog.getText(
            self, "Playlist Label",
            "Name for this playlist (shown in the queue Source column):",
            text=default_label)
        if not ok:
            return
        label = label.strip() or url

        subs.append({"type": sub_type, "url": url, "label": label})
        self._save_config()
        self._add_url_edit.clear()
        self._refresh_subscription_tables()

    def _on_add_am_playlist(self) -> None:
        """Add an Apple Music playlist by name via local iTunes XML (secondary/advanced)."""
        if not self._xml_edit.text().strip():
            # Try auto-detect first
            path = detect_apple_music_xml()
            if path:
                self._xml_edit.setText(path)
            else:
                # Auto-detect failed — let user browse directly
                f, _ = QFileDialog.getOpenFileName(
                    self, "Open iTunes Music Library XML",
                    str(Path.home()),
                    "XML Files (*.xml);;All Files (*)")
                if not f:
                    QMessageBox.information(
                        self, "No iTunes XML",
                        "Could not find your iTunes Music Library.xml.\n\n"
                        "Tip: For public Apple Music playlists, paste the\n"
                        "music.apple.com URL into the Playlist URL field instead.")
                    return
                self._xml_edit.setText(f)
        name, ok = QInputDialog.getText(
            self, "Apple Music Playlist",
            "Playlist name (exactly as in Apple Music, e.g. 'Shazam Library'):")
        if not ok or not name.strip():
            return
        subs = self._config.setdefault("subscriptions", [])
        subs.append({"type": "apple_music", "playlist": name.strip()})
        self._save_config()
        self._refresh_subscription_tables()

    def _on_auto_sync_toggled(self, _state: int) -> None:
        self._config["auto_sync"] = self._auto_sync_chk.isChecked()
        self._save_config()

    def _on_clear_sync_cache(self) -> None:
        """Reset sync state for EVERY playlist — all tracks re-queue."""
        from downloader.playlist_sync import save_sync_state

        state = load_sync_state()
        total = sum(len(v) for v in state.values())
        if not total:
            self._sync_status_lbl.setText("Cache is already empty.")
            self._sync_status_lbl.setStyleSheet("")
            return

        if QMessageBox.question(
            self, "Clear All Sync History",
            f"Forget {total} already-synced track(s) across "
            f"{len(state)} playlist(s)?\n\n"
            f"Every one of them re-queues on the next sync, which can mean "
            f"a very large batch of downloads.\n\n"
            f"To reset a single playlist instead, use the Reset button on "
            f"its row.\n\nNo downloaded files are deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return

        save_sync_state({})
        self._sync_status_lbl.setText(
            f"✓ Cache cleared — {total} track(s) will re-queue on next sync.")
        self._sync_status_lbl.setStyleSheet("color: #00cc66; font-size: 12px;")

    def _on_sync_now(self) -> None:
        """Sync every subscription."""
        self._sync_sources(self._build_sources())

    def _on_sync_single(self, idx: int) -> None:
        """Sync only the subscription at config index ``idx``."""
        subs = self._config.get("subscriptions", [])
        if idx >= len(subs):
            return
        src = self._source_for_sub(subs[idx])
        if src is None:
            self._sync_status_lbl.setText(
                "⚠ iTunes XML path not set — re-add this playlist via "
                "+ Add → iTunes XML / Shazam.")
            return
        self._sync_sources([src])

    def _sync_sources(self, sources: list) -> None:
        if self._sync_worker and self._sync_worker.isRunning():
            return
        if not sources:
            self._sync_status_lbl.setText("No subscriptions configured.")
            return
        # Map source_id → per-playlist download folder so queued tracks
        # land in the right place.
        self._folder_by_source_id = self._folder_map()
        self._sync_status_lbl.setText("Syncing…")
        self._sync_status_lbl.setStyleSheet("")
        self.btn_sync.setEnabled(False)
        worker = PlaylistSyncWorker(sources, load_sync_state())
        worker.new_track.connect(self._on_sync_new_track)
        worker.track_not_found.connect(self._on_sync_not_found)
        worker.source_error.connect(self._on_sync_source_error)
        worker.all_done.connect(self._on_sync_all_done)
        self._sync_worker = worker
        worker.start()

    def _on_sync_new_track(self, track: dict) -> None:
        url = track.get("url", "")
        if not url:
            return
        raw_title = track.get("title", url)
        artist    = track.get("artist", "")
        title     = f"{artist} — {raw_title}" if artist else raw_title
        label  = track.get("source_label", "Subscription")
        # Per-playlist download folder. Fall back to a fresh lookup so this
        # also works when re-queuing a Not-Found track long after the sync
        # that produced it (e.g. after an app restart).
        sid    = track.get("source_id", "")
        folder = getattr(self, "_folder_by_source_id", {}).get(sid)
        if folder is None:
            folder = self._folder_map().get(sid, "")
        self._add_to_queue(url, title=title, source_label=label,
                           output_dir=folder,
                           source_id=sid,
                           track_id=str(track.get("id") or track.get("title", "")),
                           search_title=raw_title, search_artist=artist)

    def _on_sync_not_found(self, track: dict) -> None:
        self._not_found.append(track)
        row = self._nf_table.rowCount()
        self._nf_table.insertRow(row)
        self._nf_table.setItem(row, 0, QTableWidgetItem(track.get("title", "")))
        self._nf_table.setItem(row, 1, QTableWidgetItem(track.get("artist", "")))
        self._nf_table.setItem(row, 2, QTableWidgetItem(track.get("source_label", "")))

    def _on_sync_all_done(self) -> None:
        self.btn_sync.setEnabled(True)
        found = len([item for item in self._queue
                     if item["source_label"] != "Manual"])
        if found > 0:
            self._sync_status_lbl.setText(
                f"✓ Sync complete — {found} new track(s) queued.")
            self._sync_status_lbl.setStyleSheet("color: #00cc66; font-size: 12px;")
            self.notify.emit("Playlist sync complete",
                             f"{found} new track(s) added to queue")
            self._fill_download_slots()
        else:
            # Only update label if no error message already set
            current = self._sync_status_lbl.text()
            if not current.startswith("⚠"):
                self._sync_status_lbl.setText("Sync complete — 0 new tracks.")
                self._sync_status_lbl.setStyleSheet("")

    def _on_sync_source_error(self, source_id: str, message: str) -> None:
        """Show a prominent warning when a source fails to fetch its track list."""
        # Find a friendly label for this source from config
        label = source_id
        for sub in self._config.get("subscriptions", []):
            sid = (sub.get("url") or sub.get("playlist") or "")
            if sid and (sid in source_id or source_id.endswith(sid)):
                label = sub.get("label") or sub.get("playlist") or label
                break
        self._sync_status_lbl.setText(f"⚠ '{label}': {message}")
        self._sync_status_lbl.setStyleSheet("color: #ffaa00; font-size: 11px;")
        self._sync_status_lbl.setWordWrap(True)

    def _on_retry_not_found(self) -> None:
        rows = sorted({idx.row() for idx in self._nf_table.selectedIndexes()},
                      reverse=True)
        for row in rows:
            if row < len(self._not_found):
                track = self._not_found.pop(row)
                self._nf_table.removeRow(row)
                # Re-queue for a fresh sync search
                self._on_sync_new_track(track)

    def _on_remove_not_found(self) -> None:
        rows = sorted({idx.row() for idx in self._nf_table.selectedIndexes()},
                      reverse=True)
        for row in rows:
            if row < len(self._not_found):
                self._not_found.pop(row)
                self._nf_table.removeRow(row)

    _SOURCE_NAMES = {
        "youtube":         "YouTube",
        "spotify":         "Spotify",
        "apple_music_url": "Apple Music",
        "apple_music":     "iTunes XML",
    }

    def _refresh_subscription_tables(self) -> None:
        """Repopulate the unified subscriptions table from config."""
        t = self._subs_table
        t.setRowCount(0)
        for idx, sub in enumerate(self._config.get("subscriptions", [])):
            row = t.rowCount()
            t.insertRow(row)

            display = (sub.get("label") or sub.get("playlist")
                       or sub.get("url", ""))
            name_item = QTableWidgetItem(display)
            name_item.setToolTip(sub.get("url") or sub.get("playlist", ""))
            t.setItem(row, 0, name_item)

            t.setItem(row, 1, QTableWidgetItem(
                self._SOURCE_NAMES.get(sub.get("type", ""), "?")))
            t.setCellWidget(row, 2, self._make_folder_btn(idx, sub))
            t.setCellWidget(row, 3, self._make_row_sync_btn(idx))
            t.setCellWidget(row, 4, self._make_row_clear_btn(idx))
            t.setCellWidget(row, 5, self._make_row_remove_btn(idx))

    def _make_folder_btn(self, idx: int, sub: dict) -> QPushButton:
        folder = sub.get("folder", "")
        btn = QPushButton(f"📁 {Path(folder).name}" if folder else "📁 Default")
        btn.setFixedHeight(24)
        btn.setToolTip(
            folder or "Uses the Queue tab's Save-to folder.\n"
                      "Click to choose a folder for this playlist.")
        btn.setStyleSheet(
            "QPushButton { color: #88aacc; border: 1px solid #1a2a3a; background: transparent;"
            " border-radius: 3px; padding: 0 8px; font-size: 11px; }"
            "QPushButton:hover { border-color: #3366aa; color: #aaccee; }")
        btn.clicked.connect(lambda _c=False, i=idx: self._on_set_sub_folder(i))
        return btn

    def _on_set_sub_folder(self, idx: int) -> None:
        """Pick a per-playlist download folder."""
        subs = self._config.get("subscriptions", [])
        if idx >= len(subs):
            return
        start = (subs[idx].get("folder")
                 or self._output_dir_edit.text().strip()
                 or str(Path.home()))
        path = QFileDialog.getExistingDirectory(
            self, "Folder for this playlist's downloads", start)
        if not path:
            return
        # Picking the global default folder clears the override
        if path == self._output_dir_edit.text().strip():
            subs[idx].pop("folder", None)
        else:
            subs[idx]["folder"] = path
        self._save_config()
        self._refresh_subscription_tables()

    def _make_row_sync_btn(self, idx: int) -> QPushButton:
        btn = QPushButton("🔄 Sync")
        btn.setFixedHeight(24)
        btn.setToolTip("Sync only this playlist now")
        btn.setStyleSheet(
            "QPushButton { color: #00aaff; border: 1px solid #003d5c; background: transparent;"
            " border-radius: 3px; padding: 0 8px; font-size: 11px; }"
            "QPushButton:hover { background: #002a44; border-color: #0077bb; }")
        btn.clicked.connect(lambda _c=False, i=idx: self._on_sync_single(i))
        return btn

    def _make_row_clear_btn(self, idx: int) -> QPushButton:
        # Plain text, not a 🗑 emoji — the trash glyph has no font coverage
        # on some Windows setups and renders as an invisible/blank box.
        btn = QPushButton("Reset")
        btn.setFixedHeight(24)
        btn.setToolTip(
            "Clear this playlist's sync history.\n"
            "Its tracks are treated as new and re-queue on the next sync.\n"
            "Other playlists are untouched. No files are deleted.")
        btn.setStyleSheet(
            "QPushButton { color: #bb9944; border: 1px solid #4a3a20; background: transparent;"
            " border-radius: 3px; padding: 0 10px; font-size: 11px; }"
            "QPushButton:hover { color: #ffbb44; border-color: #886622; }")
        btn.clicked.connect(lambda _c=False, i=idx: self._on_clear_sub_cache(i))
        return btn

    def _on_clear_sub_cache(self, idx: int) -> None:
        """Reset sync history for a single playlist, leaving others intact."""
        from downloader.playlist_sync import save_sync_state

        subs = self._config.get("subscriptions", [])
        if idx >= len(subs):
            return
        sub   = subs[idx]
        label = sub.get("label") or sub.get("playlist") or sub.get("url", "")

        src = self._source_for_sub(sub)
        if src is None:
            QMessageBox.information(
                self, "Nothing to Clear",
                f"'{label}' has no sync history yet.")
            return

        state = load_sync_state()
        n = len(state.get(src.source_id, []))
        if not n:
            QMessageBox.information(
                self, "Nothing to Clear",
                f"'{label}' has no sync history yet — its tracks will "
                f"queue on the next sync anyway.")
            return

        if QMessageBox.question(
            self, "Clear Playlist Cache",
            f"Forget {n} already-synced track(s) from '{label}'?\n\n"
            f"They will re-queue on the next sync of this playlist.\n"
            f"No downloaded files are deleted, and other playlists are "
            f"not affected.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return

        state.pop(src.source_id, None)
        save_sync_state(state)
        self._sync_status_lbl.setText(
            f"✓ Cleared {n} track(s) from '{label}' — click its Sync to re-queue.")
        self._sync_status_lbl.setStyleSheet("color: #00cc66; font-size: 12px;")

    def _make_row_remove_btn(self, idx: int) -> QPushButton:
        # Bordered text, matching Reset. The previous borderless dark-red
        # glyph was effectively invisible against the dark table.
        btn = QPushButton("Remove")
        btn.setFixedHeight(24)
        btn.setToolTip("Unsubscribe from this playlist.\n"
                       "Downloaded files are kept.")
        btn.setStyleSheet(
            "QPushButton { color: #cc7777; border: 1px solid #5a2a2a; background: transparent;"
            " border-radius: 3px; padding: 0 10px; font-size: 11px; }"
            "QPushButton:hover { color: #ff9999; border-color: #aa4444; }")
        btn.clicked.connect(lambda _c=False, i=idx: self._remove_subscription_at(i))
        return btn

    def _remove_subscription_at(self, idx: int) -> None:
        subs = self._config.get("subscriptions", [])
        if idx >= len(subs):
            return
        sub = subs[idx]
        label = sub.get("label") or sub.get("playlist") or sub.get("url", "")
        if QMessageBox.question(
            self, "Remove Subscription",
            f"Stop syncing '{label}'?\n\n"
            f"Already-downloaded files are kept. Its sync history and folder "
            f"setting are forgotten, so re-adding it later starts fresh.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return
        subs.pop(idx)
        self._save_config()
        self._refresh_subscription_tables()

    def _source_for_sub(self, sub: dict):
        """Build a sync source object for one subscription (or None)."""
        stype = sub.get("type")
        src = None
        if stype == "youtube":
            src = YouTubePlaylistSource(sub["url"], sub.get("label", sub["url"]))
        elif stype == "apple_music":
            xml = self._xml_edit.text().strip()
            if xml:
                src = AppleMusicSource(xml, sub["playlist"])
        elif stype == "apple_music_url":
            src = AppleMusicURLSource(sub["url"], sub.get("label", sub["url"]))
        elif stype == "spotify":
            src = SpotifyPlaylistSource(sub["url"], sub.get("label", sub["url"]))
        if src is not None:
            # Carried into the queue via _folder_by_source_id at sync time
            src.folder = sub.get("folder", "")
        return src

    def _folder_map(self) -> dict:
        """Map each subscription's sync source_id → its download folder.

        Derived from config (not from a live source list) so every code
        path that queues a track resolves the same folder.
        """
        out: dict[str, str] = {}
        for sub in self._config.get("subscriptions", []):
            src = self._source_for_sub(sub)
            if src is not None:
                out[src.source_id] = sub.get("folder", "")
        return out

    def _build_sources(self) -> list:
        """Build source objects for every configured subscription."""
        return [
            src for src in (
                self._source_for_sub(sub)
                for sub in self._config.get("subscriptions", [])
            ) if src is not None
        ]

    # ------------------------------------------------------------------
    # SoulSeek tab — actions
    # ------------------------------------------------------------------

    def _toggle_watcher(self) -> None:
        if self._watcher.is_watching:
            self._watcher.stop()
            self.btn_watch_toggle.setText("▶  Start Watching")
            self._watch_status_lbl.setText("Stopped.")
        else:
            self._start_watcher()

    def _start_watcher(self) -> None:
        watch_dir = self._watch_dir_edit.text().strip()
        if not watch_dir:
            self._watch_status_lbl.setText("Set a folder to watch first.")
            return
        self._config["watch_dir"] = watch_dir
        self._save_config()
        if self._watcher.start(watch_dir):
            self.btn_watch_toggle.setText("⏹  Stop Watching")
            self._watch_status_lbl.setText(
                f"● Watching: {watch_dir}")
        else:
            self._watch_status_lbl.setText(
                f"⚠  Folder not found: {watch_dir}")

    def _on_file_detected(self, file_path: str) -> None:
        p = Path(file_path)
        try:
            size_mb = p.stat().st_size / (1024 * 1024)
        except OSError:
            size_mb = 0.0

        self._watcher_items.append(
            {"file_path": file_path, "size_mb": size_mb, "imported": False}
        )

        row = self._ss_table.rowCount()
        self._ss_table.insertRow(row)
        self._ss_table.setItem(row, 0, QTableWidgetItem(p.name))
        self._ss_table.setItem(row, 1, QTableWidgetItem(f"{size_mb:.1f} MB"))
        status_item = QTableWidgetItem("New")
        status_item.setForeground(_COLOR_ACTIVE)
        self._ss_table.setItem(row, 2, status_item)

        btn = QPushButton("⬆ Import")
        btn.setFixedHeight(22)
        fp = file_path
        item_idx = len(self._watcher_items) - 1
        btn.clicked.connect(lambda: self._import_watcher_item(item_idx, row))
        self._ss_table.setCellWidget(row, 3, btn)

        # Update status label
        n_new = sum(1 for it in self._watcher_items if not it["imported"])
        self._watch_status_lbl.setText(
            f"● Watching — {n_new} new file(s) detected"
        )

    def _import_watcher_item(self, item_idx: int, row: int) -> None:
        if item_idx >= len(self._watcher_items):
            return
        item = self._watcher_items[item_idx]
        if item["imported"]:
            return
        item["imported"] = True
        status_item = QTableWidgetItem("✓ Imported")
        status_item.setForeground(_COLOR_DONE)
        self._ss_table.setItem(row, 2, status_item)
        self._ss_table.removeCellWidget(row, 3)
        self._ss_table.setItem(row, 3, QTableWidgetItem(""))
        self.import_requested.emit(item["file_path"])

    def _on_import_all_new(self) -> None:
        for idx, item in enumerate(self._watcher_items):
            if not item["imported"]:
                # Find the corresponding table row
                for row in range(self._ss_table.rowCount()):
                    name_item = self._ss_table.item(row, 0)
                    if name_item and name_item.text() == Path(item["file_path"]).name:
                        self._import_watcher_item(idx, row)
                        break

    # ------------------------------------------------------------------
    # Folder browse helpers
    # ------------------------------------------------------------------

    def _browse_output_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "Choose Output Folder",
            self._output_dir_edit.text() or str(Path.home()))
        if d:
            self._output_dir_edit.setText(d)

    def _browse_watch_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "Choose SoulSeek Folder",
            self._watch_dir_edit.text() or str(Path.home()))
        if d:
            self._watch_dir_edit.setText(d)

    def _browse_xml(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "Open iTunes Music Library XML",
            self._xml_edit.text() or str(Path.home()),
            "XML Files (*.xml)")
        if f:
            self._xml_edit.setText(f)

    def _detect_xml(self) -> None:
        path = detect_apple_music_xml()
        if path:
            self._xml_edit.setText(path)
        else:
            QMessageBox.information(
                self,
                "iTunes XML Not Found",
                "Could not auto-detect your iTunes Music Library.xml.\n\n"
                "Common locations:\n"
                "  • ~/Music/iTunes/iTunes Music Library.xml\n"
                "  • ~/Music/Music/Music Library.xml\n\n"
                "If you use Apple Music for Windows, open Apple Music,\n"
                "go to Edit → Preferences → Files, and enable\n"
                "\"Keep Music Media folder organised\".\n\n"
                "Then use the Browse button to locate the file manually.\n\n"
                "Tip: For public Apple Music playlists, use\n"
                "\"+ Add Apple Music URL\" instead.",
            )

    # ------------------------------------------------------------------
    # Config persistence
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        try:
            if CONFIG_FILE.exists():
                with open(CONFIG_FILE) as f:
                    self._config = json.load(f)
        except Exception:
            self._config = {}

    def _save_config(self) -> None:
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(CONFIG_FILE, "w") as f:
                json.dump(self._config, f, indent=2)
        except Exception as exc:
            print(f"[downloads_tab] Could not save config: {exc}")

    # ------------------------------------------------------------------
    # Startup sync (called by MainWindow after 2s delay)
    # ------------------------------------------------------------------

    def run_startup_sync(self) -> None:
        """Sync every subscription shortly after launch, if enabled.

        Opt-in: a sync can queue hundreds of downloads, so doing it on
        every launch is rarely what the user wants and risks tripping
        YouTube's rate limiting.

        Delegates to _sync_sources so the per-playlist download folders are
        applied here too — duplicating the worker setup here previously
        skipped the folder map and sent every track to the default folder.
        """
        if not self._config.get("auto_sync", False):
            return
        self._sync_sources(self._build_sources())

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _row_for_queue_idx(self, idx: int) -> int:
        """Find table row by queue index stored in item UserRole."""
        for row in range(self._queue_table.rowCount()):
            title_item = self._queue_table.item(row, 0)
            if title_item and title_item.data(Qt.ItemDataRole.UserRole) == idx:
                return row
        return -1

    def _queue_idx_for_row(self, row: int) -> int:
        title_item = self._queue_table.item(row, 0)
        if title_item:
            val = title_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(val, int):
                return val
        return -1
