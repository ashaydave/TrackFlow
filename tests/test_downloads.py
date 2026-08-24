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
        """Records starts; never touches the network."""
        def __init__(self, url, output_dir, **kw):
            self.url = url
            self.output_dir = output_dir
            _sig = type("_Sig", (), {"connect": lambda *a, **k: None})
            for name in ("progress", "title_found", "done",
                         "error", "cookies_failed"):
                setattr(self, name, _sig())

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
