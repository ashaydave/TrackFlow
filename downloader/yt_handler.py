"""
YouTube download worker using yt-dlp Python API.

Format preference:
  - If ffmpeg is found on the system → downloads as MP3 320 kbps (preferred for DJs)
  - If ffmpeg is not found          → downloads best-quality m4a (no conversion needed)

Use find_ffmpeg() to detect the ffmpeg binary, or pass ffmpeg_path explicitly
to DownloadWorker if you want to override.
"""

from __future__ import annotations

import glob
import shutil
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

import yt_dlp


# ---------------------------------------------------------------------------
# ffmpeg detection
# ---------------------------------------------------------------------------

def find_ffmpeg() -> str | None:
    """
    Locate the ffmpeg executable.
    Checks PATH first, then common Windows install locations.
    Returns the full path string, or None if not found.
    """
    # 1. Standard PATH lookup
    p = shutil.which("ffmpeg")
    if p:
        return p

    # 2. Common Windows locations (Chocolatey, manual installs, bundled apps)
    candidates = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
        r"C:\tools\ffmpeg\bin\ffmpeg.exe",
    ]
    for c in candidates:
        if Path(c).exists():
            return c

    # 3. Broad glob across Program Files (catches bundled installs like
    #    "YouTube Playlist Downloader", "Handbrake", etc.)
    for pattern in [
        r"C:\Program Files*\*\bin\ffmpeg.exe",
        r"C:\Program Files*\*\ffmpeg.exe",
        r"C:\Program Files*\*\*\ffmpeg.exe",
    ]:
        results = glob.glob(pattern)
        if results:
            return results[0]

    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_cookie_error(message: str) -> bool:
    """True if a yt-dlp failure came from reading browser cookies.

    These are environment problems (browser running, OS-level cookie
    encryption), not problems with the video — so the download should be
    retried without cookies rather than failed outright. Covers the two
    common Windows cases: a locked Chrome cookie DB and DPAPI /
    app-bound decryption failures.
    """
    m = message.lower()
    return any(s in m for s in (
        "cookie", "dpapi", "keyring", "could not copy", "chromium",
    ))


def is_bot_check(message: str) -> bool:
    """True if YouTube demanded proof the client isn't a bot.

    This is applied per-IP once request volume looks automated, so it hits
    every subsequent download regardless of video or player client. There
    is no client-side workaround: the only fixes are authenticating with
    cookies and slowing down. Retrying immediately makes it worse, so
    callers should stop the queue rather than burn through it.
    """
    m = message.lower()
    return "not a bot" in m or "confirm you" in m and "bot" in m


def is_unavailable(message: str) -> bool:
    """True if YouTube refuses to serve this particular video.

    Usually a YouTube Music "Art Track" (an auto-generated upload on an
    "<Artist> - Topic" channel), which plays for a signed-in viewer but
    is unavailable anonymously. The song itself is normally on YouTube
    as an ordinary upload, so searching for it again is worth a try.
    """
    m = message.lower()
    return ("video unavailable" in m
            or "this video is not available" in m
            or "video is private" in m
            or "has been terminated" in m)


def resolve_output_path(info: dict) -> str | None:
    """Extract the final downloaded file path from a yt-dlp info dict."""
    rd = info.get("requested_downloads", [])
    if rd:
        return rd[0].get("filepath")
    # Fallback: older yt-dlp versions store it at top level
    return info.get("filepath") or info.get("_filename")


# ---------------------------------------------------------------------------
# Download worker
# ---------------------------------------------------------------------------

class DownloadWorker(QThread):
    """
    Downloads a single YouTube URL in a background thread.

    Parameters
    ----------
    url             : YouTube video or playlist URL
    output_dir      : destination folder
    prefer_mp3      : if True *and* ffmpeg_path is set, convert to MP3 320 kbps
    ffmpeg_path     : path to ffmpeg binary (use find_ffmpeg() to detect)
    cookies_file    : path to a Netscape-format cookies.txt (age-restricted videos)
    cookies_browser : browser name ("chrome", "edge", "firefox", "brave") to
                      read YouTube cookies from directly — alternative to
                      cookies_file. Note: recent Chrome versions encrypt
                      cookies (DPAPI/app-bound) and may fail; Firefox and
                      Edge are the most reliable.
    search_title    : song title; if the URL turns out to be unplayable,
                      the song is looked up again and the best alternative
                      upload is downloaded instead. Omit to disable.
    search_artist   : artist, to make that lookup specific.

    Signals
    -------
    progress(url, fraction)   — 0.0–1.0 download progress
    title_found(url, title)   — fires once the video title is known
    done(url, file_path)      — fires when file is fully written to disk
    substituted(url, new_url)  — the original was unplayable; this other
                                upload of the same song was used instead
    error(url, message)       — fires on any exception
    cookies_failed(message)   — the configured cookie source could not be
                                read; the download was retried without it
    """

    progress       = pyqtSignal(str, float)
    title_found    = pyqtSignal(str, str)
    done           = pyqtSignal(str, str)
    error          = pyqtSignal(str, str)
    cookies_failed = pyqtSignal(str)   # cookie source unusable; retried without
    substituted    = pyqtSignal(str, str)  # unplayable original -> replacement

    def __init__(
        self,
        url: str,
        output_dir: Path,
        prefer_mp3: bool = True,
        ffmpeg_path: str | None = None,
        cookies_file: str | None = None,
        cookies_browser: str | None = None,
        search_title: str = "",
        search_artist: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.url              = url
        self.output_dir       = Path(output_dir)
        self._prefer_mp3      = prefer_mp3
        self._ffmpeg          = ffmpeg_path
        self._cookies_file    = cookies_file
        self._cookies_browser = cookies_browser
        self._search_title    = search_title
        self._search_artist   = search_artist
        self._output_file: str | None = None

    # ------------------------------------------------------------------
    # QThread entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        want_cookies = bool(self._cookies_file or self._cookies_browser)
        try:
            try:
                info = self._try_extract_or_substitute(want_cookies)
            except Exception as exc:
                # A broken cookie source must not fail every download — only
                # age-restricted videos actually need cookies, so drop them
                # and retry rather than erroring out the whole queue.
                if not (want_cookies and is_cookie_error(str(exc))):
                    raise
                self.cookies_failed.emit(str(exc))
                info = self._try_extract_or_substitute(use_cookies=False)

            if info is None:
                raise RuntimeError("Download produced no result.")

            title = info.get("title", "Unknown")
            self.title_found.emit(self.url, title)

            fp = resolve_output_path(info)
            if fp:
                self.done.emit(self.url, fp)
            else:
                fp = self._find_recent_audio()
                if fp:
                    self.done.emit(self.url, fp)
                else:
                    self.error.emit(self.url, "Download finished but output file not found.")
        except Exception as exc:
            self.error.emit(self.url, str(exc))

    def _try_extract_or_substitute(self, use_cookies: bool) -> dict:
        """Extract, falling back to another upload if this one won't play.

        Art Tracks are unplayable anonymously but the same song is
        usually on YouTube as a normal upload, so one re-search beats
        failing the track outright. Only ever substitutes once.
        """
        try:
            return self._extract(use_cookies=use_cookies)
        except Exception as exc:
            if not (self._search_title and is_unavailable(str(exc))):
                raise
            from downloader.playlist_sync import search_youtube
            alt = search_youtube(self._search_title, self._search_artist)
            if not alt or alt == self.url:
                raise
            self.substituted.emit(self.url, alt)
            self.url = alt
            return self._extract(use_cookies=use_cookies)

    def _extract(self, use_cookies: bool) -> dict:
        with yt_dlp.YoutubeDL(self._build_opts(use_cookies=use_cookies)) as ydl:
            return ydl.extract_info(self.url, download=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_opts(self, use_cookies: bool = True) -> dict:
        base = {
            "outtmpl":        str(self.output_dir / "%(title)s.%(ext)s"),
            "progress_hooks": [self._hook],
            "quiet":          True,
            "no_warnings":    True,
            # Ride out transient YouTube HTTP 403s / throttling
            "retries":          5,
            "fragment_retries": 5,
            # Small pause between metadata requests. Bursts of them are
            # what trigger YouTube's "confirm you're not a bot" check,
            # and downloads run concurrently, so this costs little.
            "sleep_interval_requests": 1,
            # No player_client pin. Pinning android+web once worked around
            # 403s, but YouTube now hands those clients a starved format
            # list (0 audio-only formats vs 42/5 for yt-dlp's own default),
            # so "bestaudio/best" intermittently finds nothing and fails
            # with "Requested format is not available". yt-dlp's default
            # client selection tracks these changes; let it choose.
        }
        # Cookies — unlocks age-restricted videos
        if use_cookies:
            if self._cookies_file:
                base["cookiefile"] = self._cookies_file
            elif self._cookies_browser:
                base["cookiesfrombrowser"] = (self._cookies_browser.lower(),)
        if self._prefer_mp3 and self._ffmpeg:
            # Convert to MP3 320 kbps — preferred for DJ software compatibility
            base.update({
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key":              "FFmpegExtractAudio",
                    "preferredcodec":   "mp3",
                    "preferredquality": "320",
                }],
                "ffmpeg_location": str(Path(self._ffmpeg).parent),
            })
        else:
            # No ffmpeg: download native best-quality audio (usually m4a/webm)
            base.update({
                "format": "bestaudio[ext=m4a]/bestaudio",
            })
        return base

    def _hook(self, d: dict) -> None:
        if d["status"] == "downloading":
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total > 0:
                self.progress.emit(self.url, downloaded / total)
        elif d["status"] == "finished":
            self._output_file = d.get("filename")
            self.progress.emit(self.url, 1.0)

    _AUDIO_EXTS = (".mp3", ".m4a", ".webm", ".ogg", ".opus", ".wav", ".flac")

    def _find_recent_audio(self) -> str | None:
        """Locate this download's own output file.

        Resolves by the filename yt-dlp reported for THIS download, only
        swapping the extension (the postprocessor rewrites e.g. .webm to
        .mp3). Deliberately does not fall back to "newest audio file in
        the folder": several downloads share an output folder, so that
        would happily return another track's file.
        """
        if not self._output_file:
            return None
        base = Path(self._output_file)
        if base.exists():
            return str(base)
        for ext in self._AUDIO_EXTS:
            cand = base.with_suffix(ext)
            if cand.exists():
                return str(cand)
        return None
