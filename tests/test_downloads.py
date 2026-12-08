"""
Tests for the Downloads tab components.
All tests are offline (no network calls) — real YouTube/Apple Music access
is exercised manually during the smoke-test checklist.
"""

import json
import plistlib
import sys
import time
from pathlib import Path

import pytest

# Make sure project root is on the path
sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------------------
# Import checks
# ---------------------------------------------------------------------------

def test_downloader_imports_cleanly():
    """All downloader submodules must import without raising."""
    from downloader.yt_handler import DownloadWorker, resolve_output_path, find_ffmpeg
    from downloader.watcher import FolderWatcher
    from downloader.playlist_sync import (
        YouTubePlaylistSource,
        AppleMusicSource,
        AppleMusicURLSource,
        PlaylistSyncWorker,
        search_youtube,
        detect_apple_music_xml,
        load_sync_state,
        save_sync_state,
    )
    assert DownloadWorker is not None
    assert FolderWatcher is not None
    assert YouTubePlaylistSource is not None
    assert AppleMusicSource is not None
    assert AppleMusicURLSource is not None
    # find_ffmpeg returns a path string or None — either is valid
    result = find_ffmpeg()
    assert result is None or isinstance(result, str)


# ---------------------------------------------------------------------------
# yt_handler — resolve_output_path (pure function, no network)
# ---------------------------------------------------------------------------

def test_resolve_output_path_happy():
    from downloader.yt_handler import resolve_output_path
    info = {"requested_downloads": [{"filepath": "/tmp/track.m4a"}]}
    assert resolve_output_path(info) == "/tmp/track.m4a"


def test_resolve_output_path_empty_requested():
    from downloader.yt_handler import resolve_output_path
    assert resolve_output_path({"requested_downloads": []}) is None


def test_resolve_output_path_missing_key():
    from downloader.yt_handler import resolve_output_path
    assert resolve_output_path({}) is None


def test_resolve_output_path_fallback_filepath():
    """Older yt-dlp stores path directly in info['filepath']."""
    from downloader.yt_handler import resolve_output_path
    info = {"filepath": "/music/track.webm"}
    assert resolve_output_path(info) == "/music/track.webm"


# ---------------------------------------------------------------------------
# watcher — FolderWatcher (real filesystem events, no network)
# ---------------------------------------------------------------------------

def _make_direct_watcher(detected: list):
    """
    Create a FolderWatcher whose signal is connected with DirectConnection.
    DirectConnection delivers signals across threads without an event loop,
    which is required in pytest (no app.exec() running).
    """
    from downloader.watcher import FolderWatcher
    from PyQt6.QtCore import Qt
    watcher = FolderWatcher()
    watcher.file_detected.connect(detected.append, Qt.ConnectionType.DirectConnection)
    return watcher


def test_folder_watcher_detects_mp3(tmp_path):
    """FolderWatcher must emit file_detected when an mp3 is created."""
    detected = []
    watcher = _make_direct_watcher(detected)
    assert watcher.start(str(tmp_path))
    (tmp_path / "test.mp3").write_bytes(b"fake mp3 data")
    time.sleep(0.6)   # watchdog is async; give it time
    watcher.stop()
    assert any("test.mp3" in p for p in detected), \
        f"Expected test.mp3 in detected files, got: {detected}"


def test_folder_watcher_detects_flac(tmp_path):
    """FolderWatcher must emit for .flac files."""
    detected = []
    watcher = _make_direct_watcher(detected)
    watcher.start(str(tmp_path))
    (tmp_path / "track.flac").write_bytes(b"fake")
    time.sleep(0.6)
    watcher.stop()
    assert any("track.flac" in p for p in detected)


def test_folder_watcher_detects_renamed_file(tmp_path):
    """
    Simulate SoulSeek completion: file saved as .tmp then renamed to .flac.
    FolderWatcher must catch the on_moved event.
    """
    detected = []
    watcher = _make_direct_watcher(detected)
    watcher.start(str(tmp_path))
    tmp_file = tmp_path / "downloading.tmp"
    tmp_file.write_bytes(b"data")
    time.sleep(0.2)
    tmp_file.rename(tmp_path / "track.flac")
    time.sleep(0.6)
    watcher.stop()
    assert any("track.flac" in p for p in detected), \
        f"Expected track.flac via rename, got: {detected}"


def test_folder_watcher_ignores_non_audio(tmp_path):
    """FolderWatcher must NOT emit for .txt or .jpg files."""
    detected = []
    watcher = _make_direct_watcher(detected)
    watcher.start(str(tmp_path))
    (tmp_path / "readme.txt").write_bytes(b"text")
    (tmp_path / "cover.jpg").write_bytes(b"img")
    time.sleep(0.6)
    watcher.stop()
    assert detected == [], f"Expected no detections, got: {detected}"


def test_folder_watcher_returns_false_for_missing_dir(tmp_path):
    """start() must return False if the folder doesn't exist."""
    from downloader.watcher import FolderWatcher
    watcher = FolderWatcher()
    result = watcher.start(str(tmp_path / "nonexistent"))
    assert result is False


def test_folder_watcher_is_watching_property(tmp_path):
    """is_watching should reflect the actual observer state."""
    from downloader.watcher import FolderWatcher
    watcher = FolderWatcher()
    assert not watcher.is_watching
    watcher.start(str(tmp_path))
    assert watcher.is_watching
    watcher.stop()
    assert not watcher.is_watching


# ---------------------------------------------------------------------------
# playlist_sync — AppleMusicSource (plist parsing, no network)
# ---------------------------------------------------------------------------

def _write_itunes_xml(path: Path, tracks: dict, playlists: list) -> None:
    """Write a minimal iTunes-compatible plist XML for testing."""
    data = {"Tracks": tracks, "Playlists": playlists}
    with open(path, "wb") as f:
        plistlib.dump(data, f)


def test_apple_music_source_parses_shazam_playlist(tmp_path):
    """AppleMusicSource must correctly extract tracks from a named playlist."""
    xml_path = tmp_path / "library.xml"
    _write_itunes_xml(
        xml_path,
        tracks={
            "100": {"Track ID": 100, "Name": "Xtal",     "Artist": "Aphex Twin"},
            "101": {"Track ID": 101, "Name": "Archangel", "Artist": "Burial"},
        },
        playlists=[
            {
                "Name": "Shazam Library",
                "Playlist Items": [{"Track ID": 100}, {"Track ID": 101}],
            }
        ],
    )
    from downloader.playlist_sync import AppleMusicSource
    src = AppleMusicSource(str(xml_path), "Shazam Library")
    tracks = src.get_tracks()
    assert len(tracks) == 2
    assert tracks[0]["title"]  == "Xtal"
    assert tracks[0]["artist"] == "Aphex Twin"
    assert tracks[1]["title"]  == "Archangel"
    assert tracks[1]["artist"] == "Burial"


def test_apple_music_source_unknown_playlist(tmp_path):
    """AppleMusicSource returns [] when the playlist name isn't found."""
    xml_path = tmp_path / "library.xml"
    _write_itunes_xml(xml_path, tracks={}, playlists=[])
    from downloader.playlist_sync import AppleMusicSource
    src = AppleMusicSource(str(xml_path), "Nonexistent Playlist")
    assert src.get_tracks() == []


def test_apple_music_source_missing_xml():
    """AppleMusicSource returns [] gracefully when the XML file is absent."""
    from downloader.playlist_sync import AppleMusicSource
    src = AppleMusicSource("/nonexistent/path/library.xml", "Shazam Library")
    assert src.get_tracks() == []


def test_apple_music_source_id():
    """source_id must be stable and formatted as 'apple_music::<playlist>'."""
    from downloader.playlist_sync import AppleMusicSource
    src = AppleMusicSource("/tmp/lib.xml", "My Playlist")
    assert src.source_id == "apple_music::My Playlist"


# ---------------------------------------------------------------------------
# playlist_sync — AppleMusicURLSource (JSON-LD parsing, no network)
# ---------------------------------------------------------------------------

def test_apple_music_url_source_id():
    """source_id must include the URL."""
    from downloader.playlist_sync import AppleMusicURLSource
    url = "https://music.apple.com/us/playlist/house/pl.u-xyz"
    src = AppleMusicURLSource(url, "House")
    assert src.source_id == f"apple_music_url::{url}"
    assert src.label == "House"


def test_apple_music_url_parse_ld_single_artist():
    """_parse_ld correctly extracts tracks with a dict byArtist."""
    from downloader.playlist_sync import AppleMusicURLSource
    data = {
        "@type": "MusicPlaylist",
        "track": [
            {"name": "Xtal",     "byArtist": {"name": "Aphex Twin"}},
            {"name": "Archangel","byArtist": {"name": "Burial"}},
        ],
    }
    tracks = AppleMusicURLSource._parse_ld(data)
    assert len(tracks) == 2
    assert tracks[0]["title"]  == "Xtal"
    assert tracks[0]["artist"] == "Aphex Twin"
    assert tracks[0]["id"]     == "Xtal::Aphex Twin"
    assert tracks[1]["title"]  == "Archangel"
    assert tracks[1]["artist"] == "Burial"


def test_apple_music_url_parse_ld_list_artist():
    """_parse_ld handles byArtist as a list."""
    from downloader.playlist_sync import AppleMusicURLSource
    data = {
        "@type": "MusicPlaylist",
        "track": [
            {"name": "Collab Track", "byArtist": [{"name": "Artist A"}, {"name": "Artist B"}]},
        ],
    }
    tracks = AppleMusicURLSource._parse_ld(data)
    assert tracks[0]["artist"] == "Artist A"


def test_apple_music_url_parse_ld_skips_empty_names():
    """_parse_ld skips track entries with no name."""
    from downloader.playlist_sync import AppleMusicURLSource
    data = {
        "@type": "MusicPlaylist",
        "track": [
            {"name": "",    "byArtist": {"name": "Unknown"}},
            {"name": "   ", "byArtist": {"name": "Unknown"}},
            {"name": "Real Track", "byArtist": {"name": "Someone"}},
        ],
    }
    tracks = AppleMusicURLSource._parse_ld(data)
    assert len(tracks) == 1
    assert tracks[0]["title"] == "Real Track"


def test_apple_music_url_parse_ld_empty_playlist():
    """_parse_ld returns [] for a playlist with no tracks."""
    from downloader.playlist_sync import AppleMusicURLSource
    data = {"@type": "MusicPlaylist", "track": []}
    assert AppleMusicURLSource._parse_ld(data) == []


def test_apple_music_url_source_missing_url_returns_empty():
    """get_tracks returns [] gracefully for an invalid/unreachable URL."""
    from downloader.playlist_sync import AppleMusicURLSource
    src = AppleMusicURLSource("https://localhost:1/does-not-exist", "Test")
    # Should not raise — just return []
    result = src.get_tracks()
    assert result == []


# ---------------------------------------------------------------------------
# playlist_sync — sync state persistence
# ---------------------------------------------------------------------------

def test_sync_state_roundtrip(tmp_path, monkeypatch):
    """save_sync_state / load_sync_state must persist and restore correctly."""
    import downloader.playlist_sync as ps
    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "sync_state.json")

    state = {
        "PLxyz": ["id1", "id2"],
        "apple_music::Shazam Library": [{"id": "100", "title": "Xtal", "artist": "Aphex Twin"}],
    }
    ps.save_sync_state(state)
    loaded = ps.load_sync_state()
    assert loaded["PLxyz"] == ["id1", "id2"]
    assert loaded["apple_music::Shazam Library"][0]["title"] == "Xtal"


def test_load_sync_state_missing_file(tmp_path, monkeypatch):
    """load_sync_state must return {} when the file doesn't exist."""
    import downloader.playlist_sync as ps
    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "does_not_exist.json")
    assert ps.load_sync_state() == {}


# ---------------------------------------------------------------------------
# downloads_tab — config roundtrip (no Qt display required)
# ---------------------------------------------------------------------------

def test_downloads_config_roundtrip(tmp_path):
    """Config dict must survive a JSON write/read cycle."""
    config = {
        "yt_output_dir":  r"C:\Music\DJ Library",
        "watch_dir":      r"C:\SoulSeek\complete",
        "apple_music_xml": r"C:\Users\me\Music\iTunes\iTunes Music Library.xml",
        "subscriptions": [
            {"type": "youtube",     "url": "https://yt.be/list=XYZ", "label": "Techno"},
            {"type": "apple_music", "playlist": "Shazam Library"},
        ],
    }
    cfg_file = tmp_path / "downloads_config.json"
    with open(cfg_file, "w") as f:
        json.dump(config, f, indent=2)
    with open(cfg_file) as f:
        loaded = json.load(f)

    assert loaded["yt_output_dir"] == r"C:\Music\DJ Library"
    assert loaded["subscriptions"][0]["label"] == "Techno"
    assert loaded["subscriptions"][1]["playlist"] == "Shazam Library"


# ---------------------------------------------------------------------------
# MainWindow — import smoke (headless, no display needed for import)
# ---------------------------------------------------------------------------

def test_main_window_imports_with_downloads_tab():
    """MainWindow must import cleanly after the Downloads tab integration."""
    from ui.main_window import MainWindow
    assert MainWindow is not None


# ---------------------------------------------------------------------------
# Parallel download scheduler
# ---------------------------------------------------------------------------

_QAPP = None       # holds the QApplication alive for the whole session
_LIVE_TABS = []    # keeps created tabs from being collected mid-test

@pytest.fixture
def downloads_tab(tmp_path, monkeypatch):
    """A DownloadsTab with a stubbed worker and an isolated config file.

    Config is redirected into tmp_path — instantiating the tab saves
    settings, which would otherwise overwrite the developer's real
    downloads_config.json.
    """
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    # Keep a module-level reference: a QApplication that gets garbage
    # collected takes the interpreter down with it.
    global _QAPP
    if QApplication.instance() is None:
        _QAPP = QApplication([])

    import ui.downloads_tab as dt
    monkeypatch.setattr(dt, "CONFIG_FILE", tmp_path / "downloads_config.json")

    started: list[tuple[str, str]] = []

    class _StubWorker:
        """Records starts; never touches the network.

        Signals are served by __getattr__ so adding one to DownloadWorker
        does not break every scheduler test.
        """
        _REAL = ("start", "isRunning", "terminate", "wait",
                 "url", "output_dir")

        def __init__(self, url, output_dir, **kw):
            self.url = url
            self.output_dir = output_dir

        def __getattr__(self, name):
            if name.startswith("_") or name in self._REAL:
                raise AttributeError(name)
            return type("_Sig", (), {"connect": lambda *a, **k: None})()

        def start(self):
            started.append((self.url, str(self.output_dir)))

        def isRunning(self):
            return True

        def terminate(self):
            pass

        def wait(self, msec=0):
            return True

    monkeypatch.setattr(dt, "DownloadWorker", _StubWorker)

    tab = dt.DownloadsTab()
    tab._output_dir_edit.setText(str(tmp_path / "out"))
    tab._started = started
    _LIVE_TABS.append(tab)
    return tab


def test_scheduler_respects_parallel_cap(downloads_tab):
    """No more than _max_parallel downloads may run at once."""
    tab = downloads_tab
    for i in range(10):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")

    tab._max_parallel = 3
    tab._fill_download_slots()

    assert len(tab._workers) == 3
    assert len(tab._started) == 3


def test_scheduler_refills_slot_on_completion(downloads_tab):
    """Finishing one download starts exactly one replacement."""
    from ui.downloads_tab import _STATUS_DONE

    tab = downloads_tab
    for i in range(6):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 2
    tab._fill_download_slots()

    tab._on_dl_done(0, str(tab._output_dir_edit.text()) + "/T0.mp3")

    assert tab._queue[0]["status"] == _STATUS_DONE
    assert 0 not in tab._workers
    assert len(tab._workers) == 2      # back up to the cap
    assert len(tab._started) == 3      # exactly one new start


def test_scheduler_refills_slot_on_error(downloads_tab):
    """A failed download must not stall the pool."""
    tab = downloads_tab
    for i in range(6):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 2
    tab._fill_download_slots()

    tab._on_dl_error(0, "ERROR: unable to download video data: HTTP Error 403")

    assert tab._queue[0]["status"].startswith("⚠")
    assert len(tab._workers) == 2
    assert len(tab._started) == 3


def test_scheduler_never_starts_same_item_twice(downloads_tab):
    """Repeated fill calls must not double-start an in-flight item."""
    tab = downloads_tab
    for i in range(5):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 3

    for _ in range(4):
        tab._fill_download_slots()

    assert len(tab._started) == 3
    assert len(tab._started) == len(set(tab._started))


def test_lowering_cap_does_not_kill_running_downloads(downloads_tab):
    """Reducing concurrency lets in-flight work finish; it just stops refilling."""
    tab = downloads_tab
    for i in range(8):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 4
    tab._fill_download_slots()
    assert len(tab._workers) == 4

    tab._on_parallel_changed(2)
    assert len(tab._workers) == 4          # nothing terminated

    idx = next(iter(tab._workers))
    tab._on_dl_done(idx, "x.mp3")
    assert len(tab._workers) == 3          # drains toward the new cap


def test_per_item_output_dir_honoured_under_concurrency(downloads_tab, tmp_path):
    """Each queued track keeps its own folder when several run at once."""
    tab = downloads_tab
    special = tmp_path / "house-techno"
    tab._add_to_queue("https://example.test/a", title="A",
                      output_dir=str(special))
    tab._add_to_queue("https://example.test/b", title="B")
    tab._max_parallel = 2
    tab._fill_download_slots()

    dirs = dict(tab._started)
    assert dirs["https://example.test/a"] == str(special)
    assert dirs["https://example.test/b"] == str(tmp_path / "out")


def test_stop_cancels_all_in_flight_downloads(downloads_tab):
    """Stop must cancel every worker, not just one."""
    tab = downloads_tab
    for i in range(5):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 3
    tab._fill_download_slots()

    tab._on_stop_download()

    assert tab._workers == {}
    assert all(item["status"] == "✕ Cancelled" for item in tab._queue)


def test_find_recent_audio_ignores_other_downloads(tmp_path):
    """Output resolution must not return a file from a concurrent download.

    Several downloads share one folder, so picking the newest audio file
    would hand back another track's file.
    """
    from downloader.yt_handler import DownloadWorker

    mine = tmp_path / "My Track.webm"
    mine.write_bytes(b"x")
    worker = DownloadWorker("https://example.test/1", tmp_path)
    worker._output_file = str(mine)

    # A different, newer download lands in the same folder
    time.sleep(0.01)
    (tmp_path / "Someone Elses Track.mp3").write_bytes(b"y")

    assert worker._find_recent_audio() == str(mine)

    # After the postprocessor rewrites the extension, follow it
    mine.unlink()
    converted = tmp_path / "My Track.mp3"
    converted.write_bytes(b"z")
    assert worker._find_recent_audio() == str(converted)


def test_find_recent_audio_returns_none_without_output_file(tmp_path):
    """With nothing recorded, report failure rather than guessing."""
    from downloader.yt_handler import DownloadWorker

    (tmp_path / "unrelated.mp3").write_bytes(b"x")
    worker = DownloadWorker("https://example.test/1", tmp_path)
    assert worker._find_recent_audio() is None


# ---------------------------------------------------------------------------
# Resume an interrupted playlist
# ---------------------------------------------------------------------------

def test_completed_ids_treats_legacy_entries_as_done(tmp_path):
    """Plain-string entries predate completion tracking — keep trusting them.

    Otherwise an existing library would re-queue in full on upgrade.
    """
    from downloader.playlist_sync import completed_ids

    state = {"src": ["a", "b", "c"]}
    assert completed_ids(state, "src") == {"a", "b", "c"}


def test_completed_ids_excludes_unconfirmed_tracks(tmp_path):
    """A track queued but never downloaded must re-queue next sync."""
    from downloader.playlist_sync import completed_ids

    f = tmp_path / "ok.mp3"
    f.write_bytes(b"x")
    state = {"src": [
        {"id": "done",    "ok": True,  "file": str(f)},
        {"id": "failed",  "ok": False},
    ]}
    assert completed_ids(state, "src") == {"done"}


def test_completed_ids_excludes_tracks_whose_file_vanished(tmp_path):
    """If the downloaded file is gone, fetch it again."""
    from downloader.playlist_sync import completed_ids

    kept = tmp_path / "kept.mp3"
    kept.write_bytes(b"x")
    state = {"src": [
        {"id": "kept",    "ok": True, "file": str(kept)},
        {"id": "deleted", "ok": True, "file": str(tmp_path / "gone.mp3")},
    ]}
    assert completed_ids(state, "src") == {"kept"}


def test_completed_ids_counts_files_moved_into_playlist_folder(tmp_path):
    """Moving downloads into the playlist's folder (e.g. a USB stick) is not
    a deletion: only a file missing from both places re-downloads."""
    from downloader.playlist_sync import completed_ids

    old, new = tmp_path / "desktop", tmp_path / "usb"
    new.mkdir()
    (new / "moved.mp3").write_bytes(b"x")
    state = {"src": [
        {"id": "moved",   "ok": True, "file": str(old / "moved.mp3")},
        {"id": "deleted", "ok": True, "file": str(old / "gone.mp3")},
    ]}
    assert completed_ids(state, "src", str(new)) == {"moved"}
    assert completed_ids(state, "src") == set()      # no folder: old rule


def test_sync_worker_skips_tracks_moved_into_source_folder(tmp_path, monkeypatch):
    """The worker passes each source's folder, so moved files aren't re-queued."""
    import downloader.playlist_sync as ps

    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "sync_state.json")
    (tmp_path / "one.mp3").write_bytes(b"x")

    class _Source:
        source_id = "src"
        label = "Test"
        folder = str(tmp_path)
        def get_tracks(self):
            return [{"id": "t1", "title": "One", "url": "https://e.test/1"}]

    known = {"src": [{"id": "t1", "ok": True,
                      "file": str(tmp_path / "old" / "one.mp3")}]}
    worker = ps.PlaylistSyncWorker([_Source()], known)
    queued = []
    worker.new_track.connect(queued.append)
    worker.run()
    assert queued == []


def test_mark_track_downloaded_confirms_entry(tmp_path, monkeypatch):
    """Completing a download flips the entry to confirmed with its path."""
    import downloader.playlist_sync as ps

    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "sync_state.json")
    ps.save_sync_state({"src": [{"id": "t1", "ok": False},
                                {"id": "t2", "ok": False}]})

    f = tmp_path / "t1.mp3"
    f.write_bytes(b"x")
    ps.mark_track_downloaded("src", "t1", str(f))

    state = ps.load_sync_state()
    assert {"id": "t1", "ok": True, "file": str(f)} in state["src"]
    assert {"id": "t2", "ok": False} in state["src"]
    assert ps.completed_ids(state, "src") == {"t1"}


def test_interrupted_playlist_resumes_only_missing_tracks(tmp_path, monkeypatch):
    """The whole point: re-sync fetches only what didn't download.

    Simulates a playlist where the first two tracks downloaded and the
    rest were interrupted.
    """
    import downloader.playlist_sync as ps

    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "sync_state.json")

    all_ids = [f"t{i}" for i in range(5)]
    ps.save_sync_state({"src": [{"id": i, "ok": False} for i in all_ids]})

    for i in all_ids[:2]:                       # these two actually landed
        f = tmp_path / f"{i}.mp3"
        f.write_bytes(b"x")
        ps.mark_track_downloaded("src", i, str(f))

    done = ps.completed_ids(ps.load_sync_state(), "src")
    remaining = [i for i in all_ids if i not in done]

    assert done == {"t0", "t1"}
    assert remaining == ["t2", "t3", "t4"]      # resumes, not restarts


def test_sync_worker_records_new_tracks_as_unconfirmed(tmp_path, monkeypatch):
    """Queued-but-not-downloaded tracks must not count as synced."""
    import downloader.playlist_sync as ps

    monkeypatch.setattr(ps, "SYNC_STATE_FILE", tmp_path / "sync_state.json")

    class _Source:
        source_id = "src"
        label = "Test"
        def get_tracks(self):
            return [{"id": "t1", "title": "One", "url": "https://e.test/1"}]

    worker = ps.PlaylistSyncWorker([_Source()], {})
    worker.run()

    state = ps.load_sync_state()
    assert state["src"] == [{"id": "t1", "ok": False}]
    assert ps.completed_ids(state, "src") == set()


def test_bot_check_detection():
    """Recognise YouTube's bot challenge, and don't over-match."""
    from downloader.yt_handler import is_bot_check

    assert is_bot_check(
        "ERROR: [youtube] F8P8tHzR3Pw: Sign in to confirm you're not a bot. "
        "Use --cookies-from-browser or --cookies for the authentication.")
    assert not is_bot_check("ERROR: unable to download video data: HTTP Error 403")
    assert not is_bot_check("ERROR: Sign in to confirm your age")
    assert not is_bot_check("ERROR: Video unavailable")


def test_bot_check_pauses_the_queue(downloads_tab):
    """One bot check must stop the queue, not fail every remaining track."""
    tab = downloads_tab
    for i in range(6):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 2
    tab._fill_download_slots()
    assert len(tab._workers) == 2

    tab._on_dl_error(0, "ERROR: [youtube] x: Sign in to confirm you're not a bot.")

    assert tab._bot_checked
    assert not tab._bot_banner.isHidden()
    assert tab._queue[0]["status"] == "⚠ Blocked"
    # The freed slot must NOT be refilled while blocked
    assert len(tab._workers) == 1
    started_before = len(tab._started)
    tab._fill_download_slots()
    assert len(tab._started) == started_before


def test_retry_errors_clears_bot_check(downloads_tab):
    """Retrying is an explicit user decision to resume."""
    tab = downloads_tab
    for i in range(4):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 2
    tab._fill_download_slots()
    tab._on_dl_error(0, "Sign in to confirm you're not a bot.")
    assert tab._bot_checked

    tab._on_retry_errors()

    assert not tab._bot_checked
    assert tab._bot_banner.isHidden()
    assert len(tab._workers) == 2      # pool refilled


def test_retry_resumes_cancelled_downloads(downloads_tab):
    """Stop then Retry must resume — cancelled rows are not stranded."""
    from ui.downloads_tab import _STATUS_PENDING, _STATUS_CANCELLED

    tab = downloads_tab
    for i in range(5):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._max_parallel = 2
    tab._fill_download_slots()

    tab._on_stop_download()
    assert all(it["status"] == _STATUS_CANCELLED for it in tab._queue)
    assert tab._workers == {}

    tab._on_retry_errors()

    assert all(it["status"] != _STATUS_CANCELLED for it in tab._queue)
    assert len(tab._workers) == 2          # downloading again
    assert sum(1 for it in tab._queue
               if it["status"] == _STATUS_PENDING) == 3


def test_retry_picks_up_errors_and_cancellations_together(downloads_tab):
    """A mixed queue resumes both kinds of stopped row, leaving Done alone."""
    from ui.downloads_tab import (
        _STATUS_DONE, _STATUS_PENDING, _STATUS_CANCELLED,
    )

    tab = downloads_tab
    for i in range(4):
        tab._add_to_queue(f"https://example.test/{i}", title=f"T{i}")
    tab._queue[0]["status"] = "\u26a0 Error"
    tab._queue[1]["status"] = _STATUS_CANCELLED
    tab._queue[2]["status"] = _STATUS_DONE
    tab._queue[3]["status"] = _STATUS_PENDING
    tab._max_parallel = 4

    tab._on_retry_errors()

    assert not tab._queue[0]["status"].startswith("\u26a0")
    assert tab._queue[1]["status"] != _STATUS_CANCELLED
    assert tab._queue[2]["status"] == _STATUS_DONE     # finished rows untouched
    assert len(tab._workers) == 3                      # rows 0, 1 and 3


def test_is_retryable_classification():
    """Only stopped rows retry; in-flight and finished ones do not."""
    from ui.downloads_tab import (
        DownloadsTab, _STATUS_DONE, _STATUS_PENDING, _STATUS_DOWNLOADING,
        _STATUS_CANCELLED,
    )
    retryable = DownloadsTab._is_retryable
    assert retryable("\u26a0 Error")
    assert retryable("\u26a0 Age-restricted")
    assert retryable("\u26a0 Blocked")
    assert retryable(_STATUS_CANCELLED)
    assert not retryable(_STATUS_DONE)
    assert not retryable(_STATUS_PENDING)
    assert not retryable(_STATUS_DOWNLOADING)


# ---------------------------------------------------------------------------
# Subscription removal and opt-in startup sync
# ---------------------------------------------------------------------------

def test_remove_subscription_button_has_visible_label(downloads_tab):
    """The remove control must render readable text, not a bare glyph.

    It was previously a borderless dark-red multiplication sign, which is
    invisible against the dark table background.
    """
    tab = downloads_tab
    tab._config["subscriptions"] = [
        {"type": "youtube", "url": "https://y.test/1", "label": "Chill"},
    ]
    tab._refresh_subscription_tables()

    remove_btn = tab._subs_table.cellWidget(0, 5)
    assert remove_btn.text().strip() == "Remove"
    assert "border: 1px solid" in remove_btn.styleSheet()


def test_remove_subscription_deletes_only_that_row(downloads_tab, monkeypatch):
    """Removing one subscription leaves the others in place."""
    from PyQt6.QtWidgets import QMessageBox

    tab = downloads_tab
    tab._config["subscriptions"] = [
        {"type": "youtube", "url": "https://y.test/1", "label": "Chill"},
        {"type": "spotify", "url": "https://open.spotify.com/playlist/x",
         "label": "Sub Focus Selects"},
        {"type": "youtube", "url": "https://y.test/3", "label": "House"},
    ]
    tab._refresh_subscription_tables()
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))

    tab._remove_subscription_at(1)

    labels = [s["label"] for s in tab._config["subscriptions"]]
    assert labels == ["Chill", "House"]
    assert tab._subs_table.rowCount() == 2


def test_remove_subscription_cancel_is_a_noop(downloads_tab, monkeypatch):
    """Declining the confirmation must change nothing."""
    from PyQt6.QtWidgets import QMessageBox

    tab = downloads_tab
    tab._config["subscriptions"] = [
        {"type": "youtube", "url": "https://y.test/1", "label": "Chill"},
    ]
    tab._refresh_subscription_tables()
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Cancel))

    tab._remove_subscription_at(0)

    assert len(tab._config["subscriptions"]) == 1


def test_startup_sync_is_off_by_default(downloads_tab, monkeypatch):
    """A fresh install must not sync on launch."""
    tab = downloads_tab
    tab._config["subscriptions"] = [
        {"type": "youtube", "url": "https://y.test/1", "label": "Chill"},
    ]
    assert tab._auto_sync_chk.isChecked() is False

    called = []
    monkeypatch.setattr(tab, "_sync_sources", lambda srcs: called.append(srcs))
    tab.run_startup_sync()

    assert called == []


def test_startup_sync_runs_when_enabled(downloads_tab, monkeypatch):
    """Opting in restores the automatic check."""
    tab = downloads_tab
    tab._config["subscriptions"] = [
        {"type": "youtube", "url": "https://y.test/1", "label": "Chill"},
    ]
    tab._auto_sync_chk.setChecked(True)
    assert tab._config["auto_sync"] is True

    called = []
    monkeypatch.setattr(tab, "_sync_sources", lambda srcs: called.append(srcs))
    tab.run_startup_sync()

    assert len(called) == 1
    assert len(called[0]) == 1


def test_auto_sync_preference_persists(downloads_tab):
    """The checkbox writes through to config so it survives a restart."""
    tab = downloads_tab
    tab._auto_sync_chk.setChecked(True)
    assert tab._config["auto_sync"] is True
    tab._auto_sync_chk.setChecked(False)
    assert tab._config["auto_sync"] is False


# ---------------------------------------------------------------------------
# QThread lifetime (crash on macOS: "Destroyed while thread is still running")
# ---------------------------------------------------------------------------

class _FakeThread:
    """Stands in for a QThread; only isRunning() matters here."""

    def __init__(self, running=True):
        self._running = running

    def isRunning(self):
        return self._running

    def finish(self):
        self._running = False


def test_retire_thread_keeps_running_thread_referenced():
    """A replaced thread must stay referenced until it finishes.

    Dropping the last reference to a running QThread aborts the process
    on macOS — this is the Import crash.
    """
    from ui.main_window import MainWindow

    holder = type("H", (), {})()
    running = _FakeThread(running=True)
    MainWindow._retire_thread(holder, running)

    assert running in holder._retired_threads


def test_retire_thread_ignores_finished_threads():
    """Nothing to hold on to once the thread has exited."""
    from ui.main_window import MainWindow

    holder = type("H", (), {})()
    MainWindow._retire_thread(holder, _FakeThread(running=False))
    MainWindow._retire_thread(holder, None)

    assert holder._retired_threads == []


def test_retire_thread_prunes_so_it_does_not_grow():
    """Finished threads are dropped on the next call — no unbounded list."""
    from ui.main_window import MainWindow

    holder = type("H", (), {})()
    first = _FakeThread(running=True)
    MainWindow._retire_thread(holder, first)
    assert len(holder._retired_threads) == 1

    first.finish()
    second = _FakeThread(running=True)
    MainWindow._retire_thread(holder, second)

    assert holder._retired_threads == [second]


def test_thread_reassignment_sites_retire_first():
    """Every place that replaces a worker thread must retire the old one.

    Guards against a new reassignment being added without the call.
    """
    import inspect, re
    from pathlib import Path
    import ui.main_window as mw

    src = Path(inspect.getfile(mw)).read_text(encoding="utf-8")
    lines = src.split("\n")

    assigns = [
        (i, ln) for i, ln in enumerate(lines)
        if re.search(r"self\.(analysis_thread|batch_thread|_genre_worker)\s*=\s*"
                     r"(AnalysisThread|BatchThread|GenreWorker)\(", ln)
    ]
    assert assigns, "no thread assignments found - did they move?"

    for i, ln in assigns:
        window = "\n".join(lines[max(0, i - 6):i])
        assert "_retire_thread" in window, (
            f"line {i+1} replaces a running thread without retiring it: {ln.strip()}"
        )
