"""
Playlist sync: detects new tracks in subscribed YouTube playlists,
Apple Music / iTunes XML playlists, and Spotify playlists, and queues
them for download.

Sources
-------
- YouTubePlaylistSource  — uses yt-dlp extract_flat to list a playlist
- AppleMusicSource       — parses Apple Music for Windows / iTunes XML via stdlib plistlib
- AppleMusicURLSource    — scrapes public Apple Music playlist URLs
- SpotifyPlaylistSource  — scrapes public Spotify playlist URLs

For Apple Music / Shazam / Spotify tracks (no YouTube URL),
search_youtube() tries 3 query variants and returns the first match.

State persistence
-----------------
Sync state is stored in get_data_dir() / 'sync_state.json' as:
  { source_id: [id_or_title, ...] }
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

import yt_dlp

sys.path.insert(0, str(Path(__file__).parent.parent))
from paths import get_data_dir


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SYNC_STATE_FILE = get_data_dir() / "sync_state.json"


# ---------------------------------------------------------------------------
# YouTube search helper
# ---------------------------------------------------------------------------

def is_art_track(entry: dict) -> bool:
    """True for YouTube Music auto-generated tracks ("<Artist> - Topic").

    These are frequently playable only to a signed-in viewer and return
    "Video unavailable" to anonymous requests, so a normal upload of the
    same song is a better download target.
    """
    channel = entry.get("channel") or entry.get("uploader") or ""
    return channel.endswith(" - Topic")


def search_youtube(title: str, artist: str = "") -> str | None:
    """
    Try up to 3 query variants and return the first matching YouTube URL.
    Returns None if all queries fail or no results are found.

    Takes several results per query and prefers a normal upload over an
    Art Track, falling back to the top hit if every result is one.
    """
    queries = [
        f"{artist} - {title}" if artist else title,
        f"{title} {artist}".strip(),
        f"{artist} {title} official audio".strip(),
    ]
    opts = {
        "quiet": True,
        "extract_flat": True,
        "no_warnings": True,
    }
    fallback = None
    with yt_dlp.YoutubeDL(opts) as ydl:
        for q in queries:
            try:
                info = ydl.extract_info(f"ytsearch5:{q}", download=False)
                entries = [e for e in ((info or {}).get("entries") or []) if e]
            except Exception:
                continue
            for e in entries:
                url = e.get("url") or e.get("webpage_url")
                if not url:
                    continue
                if not is_art_track(e):
                    return url
                fallback = fallback or url
    return fallback


# ---------------------------------------------------------------------------
# Playlist sources
# ---------------------------------------------------------------------------

class YouTubePlaylistSource:
    """
    Fetches the current track list of a YouTube playlist without downloading.

    Parameters
    ----------
    source_id : str
        The playlist URL (used as the unique key in sync_state).
    label : str
        Human-readable name shown in the UI.
    """

    def __init__(self, source_id: str, label: str = ""):
        self.source_id = source_id
        self.label = label or source_id

    def get_tracks(self) -> list[dict]:
        """
        Returns list of dicts: {id, title, url}.
        Returns [] on any error (network, private playlist, etc.).
        """
        opts = {
            "quiet": True,
            "extract_flat": True,
            "no_warnings": True,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.source_id, download=False)
            return [
                {
                    "id": e.get("id", ""),
                    "title": e.get("title", ""),
                    "url": e.get("url") or e.get("webpage_url", ""),
                    # "<Artist> - Topic" is the only artist signal a flat
                    # playlist entry carries; it lets the download fall
                    # back to searching for the same song elsewhere.
                    "artist": (e.get("channel") or e.get("uploader") or "")
                              .removesuffix(" - Topic"),
                }
                for e in (info.get("entries") or [])
                if e
            ]
        except Exception:
            return []


class AppleMusicSource:
    """
    Reads a named playlist from an Apple Music for Windows / iTunes XML library file.
    Uses Python's stdlib plistlib — no extra dependencies.

    Parameters
    ----------
    xml_path : str
        Path to the iTunes Music Library.xml file.
    playlist_name : str
        Exact playlist name to watch (e.g. "Shazam Library").
    """

    def __init__(self, xml_path: str, playlist_name: str):
        self.xml_path = xml_path
        self.playlist_name = playlist_name
        self.source_id = f"apple_music::{playlist_name}"

    def get_tracks(self) -> list[dict]:
        """
        Returns list of dicts: {id, title, artist}.
        Returns [] if the XML doesn't exist or the playlist isn't found.
        """
        import plistlib

        xml = Path(self.xml_path)
        if not xml.exists():
            return []

        try:
            with open(xml, "rb") as f:
                data = plistlib.load(f)
        except Exception:
            return []

        track_map = data.get("Tracks", {})
        for pl in data.get("Playlists", []):
            if pl.get("Name") == self.playlist_name:
                result = []
                for item in pl.get("Playlist Items", []):
                    tid = str(item.get("Track ID", ""))
                    t = track_map.get(tid, {})
                    result.append({
                        "id": tid,
                        "title": t.get("Name", ""),
                        "artist": t.get("Artist", ""),
                    })
                return result
        return []


class AppleMusicURLSource:
    """
    Fetches the track list from a public Apple Music playlist URL.

    Parses JSON-LD structured data (MusicPlaylist schema) embedded in the
    page — works for any public playlist without authentication.
    For each track found, PlaylistSyncWorker will call search_youtube()
    to locate a matching YouTube video.

    Parameters
    ----------
    url   : Full https://music.apple.com/… playlist URL
    label : Human-readable name shown in the Queue source column
    """

    # Class-level token cache — shared across all instances so we only fetch once per session
    _cached_token: str | None = None

    def __init__(self, url: str, label: str = ""):
        self.url = url
        self.label = label or "Apple Music"
        self.source_id = f"apple_music_url::{url}"
        self.last_error: str | None = None  # set on fetch failure

    def get_tracks(self) -> list[dict]:
        """
        Returns list of dicts: {id, title, artist}.
        Tries three approaches in order:
          1. Apple Music catalog API using the bearer token embedded in the web app HTML
          2. JSON-LD / Next.js data in the page source (SSR fallback)
          3. yt-dlp (unlikely to work for music.apple.com but harmless to try)
        Sets self.last_error if all approaches fail.
        """
        self.last_error = None

        tracks = self._try_apple_api()
        if tracks is not None:
            return tracks

        tracks = self._try_page_scrape()
        if tracks is not None:
            return tracks

        # yt-dlp last — it doesn't support music.apple.com playlists but costs little to try
        try:
            opts = {"quiet": True, "extract_flat": True, "no_warnings": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False) or {}
            entries = info.get("entries") or []
            result = []
            for e in entries:
                title = (e.get("title") or "").strip()
                if title:
                    artist = (e.get("artist") or e.get("creator") or e.get("uploader") or "").strip()
                    result.append({"id": e.get("id") or f"{title}::{artist}",
                                   "title": title, "artist": artist})
            if result:
                return result
        except Exception:
            pass

        self.last_error = (
            "Could not fetch tracks — check that the playlist is public, "
            "or try 'Add via iTunes XML' for local Apple Music playlists."
        )
        return []

    # ------------------------------------------------------------------
    # Approach 1: Apple Music catalog API + embedded bearer token
    # ------------------------------------------------------------------

    def _try_apple_api(self) -> list[dict] | None:
        """
        Use the Apple Music catalog API.
        The homepage embeds a short-lived JWT bearer token in a <meta> tag;
        this token is sufficient to read public playlist contents.
        Returns None if the approach fails entirely, [] if the playlist is empty.
        """
        import json
        import re
        import urllib.request

        token = self._get_apple_token()
        if not token:
            return None

        # Extract storefront and playlist ID from the URL
        m = re.search(r'music\.apple\.com/([a-z]{2})/playlist/[^/]+/(pl\.[^?/\s]+)', self.url)
        if not m:
            return None
        storefront, playlist_id = m.group(1), m.group(2)

        tracks: list[dict] = []
        next_url: str | None = (
            f"https://amp-api.music.apple.com/v1/catalog/{storefront}"
            f"/playlists/{playlist_id}/tracks?limit=100"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Origin": "https://music.apple.com",
            "Referer": "https://music.apple.com/",
        }

        for _ in range(10):  # follow up to 10 pages
            if not next_url:
                break
            if not next_url.startswith("http"):
                next_url = "https://amp-api.music.apple.com" + next_url
            try:
                req = urllib.request.Request(next_url, headers=headers)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode())
            except Exception:
                break
            for item in data.get("data", []):
                attrs = item.get("attributes", {})
                name = (attrs.get("name") or "").strip()
                artist = (attrs.get("artistName") or "").strip()
                if name:
                    tracks.append({
                        "id":     item.get("id") or f"{name}::{artist}",
                        "title":  name,
                        "artist": artist,
                    })
            next_url = data.get("next")

        return tracks  # may be [] if playlist is genuinely empty

    @classmethod
    def _get_apple_token(cls) -> str | None:
        """
        Extract the Apple Music developer bearer token (JWT) needed to call
        the catalog API.  Apple embeds this token in their main web-player JS
        bundle rather than in the HTML page itself.

        Strategy
        --------
        1. Fetch https://music.apple.com/ to get the list of <script src=...> files.
        2. Check the page HTML for the token in a <meta> tag or inline script
           (older deployments sometimes had it there).
        3. Fetch the main app bundle (the "index~*.js" file, skipping legacy /
           polyfill variants) and extract the JWT from its source.

        The token is a long-lived JWT (valid for ~6 months) and is cached at
        class level so we only pay the one-time JS-bundle fetch cost once per
        session.
        """
        import gzip
        import re
        import urllib.request

        if cls._cached_token:
            return cls._cached_token

        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
        )
        hdrs = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        # JWT pattern: three base64url segments, middle segment long enough to be a real payload
        JWT_RE = re.compile(
            r'["\']?(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{10,})["\']?'
        )

        def _find_jwt(text: str) -> str | None:
            # Named patterns first (most precise)
            for pat in [
                r'<meta[^>]*name="desktop-music-app/config/amp-authorization"[^>]*content="([^"]+)"',
                r'<meta[^>]*content="([^"]+)"[^>]*name="desktop-music-app/config/amp-authorization"',
                r'developerToken["\s]*:["\s]*["\']([^"\']{50,})["\']',
            ]:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    tok = m.group(1).strip()
                    if tok.count(".") == 2 and tok.startswith("eyJ"):
                        return tok
            # Broad JWT scan
            for m in JWT_RE.finditer(text):
                tok = m.group(1)
                if tok.count(".") == 2:
                    return tok
            return None

        def _fetch_text(url: str, timeout: int = 30) -> str | None:
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                try:
                    return gzip.decompress(raw).decode("utf-8", errors="replace")
                except Exception:
                    return raw.decode("utf-8", errors="replace")
            except Exception:
                return None

        # --- Step 1: Fetch Apple Music homepage ---
        page = _fetch_text("https://music.apple.com/", timeout=15)
        if not page:
            return None

        # --- Step 2: Check page HTML itself (older Apple Music versions) ---
        tok = _find_jwt(page)
        if tok:
            cls._cached_token = tok
            return tok

        # --- Step 3: Find and fetch the main JS bundle ---
        # The page lists <script src="/assets/index~HASH.js"> for the main bundle.
        # Skip "legacy" and "polyfills" variants — the main bundle has the token.
        js_srcs = re.findall(r'<script[^>]+src=["\']([^"\']+\.js[^"\']*)["\']', page)
        ordered: list[tuple[int, str]] = []
        for src in js_srcs:
            if src.startswith("/"):
                src = "https://music.apple.com" + src
            base = src.split("/")[-1].split("?")[0].lower()
            if "legacy" in base or "polyfill" in base:
                continue
            priority = 0 if base.startswith("index") else 1
            ordered.append((priority, src))
        ordered.sort()

        for _, js_url in ordered[:5]:
            content = _fetch_text(js_url, timeout=30)
            if content:
                tok = _find_jwt(content)
                if tok:
                    cls._cached_token = tok
                    return tok

        return None

    # ------------------------------------------------------------------
    # Approach 2: Page scraping (JSON-LD / Next.js SSR data)
    # ------------------------------------------------------------------

    def _try_page_scrape(self) -> list[dict] | None:
        """
        Fetch the public playlist page and look for track data in:
          - JSON-LD <script type="application/ld+json"> (MusicPlaylist schema)
          - Apple Music "serialized-server-data" script tag
          - Next.js __NEXT_DATA__ hydration blob
        Returns None if the fetch itself fails, [] if found but no tracks.
        """
        import json
        import re
        import urllib.request

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }

        for url in [self.url, self.url.replace("music.apple.com", "embed.music.apple.com")]:
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    page = resp.read().decode("utf-8", errors="replace")
            except Exception:
                continue

            # JSON-LD MusicPlaylist
            for raw in re.findall(
                r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                page, re.DOTALL,
            ):
                try:
                    data = json.loads(raw)
                    if data.get("@type") == "MusicPlaylist":
                        return self._parse_ld(data)
                except Exception:
                    continue

            # Apple Music "serialized-server-data" (present in all modern AM pages)
            m = re.search(r'<script[^>]+id="serialized-server-data"[^>]*>(.*?)</script>',
                          page, re.DOTALL)
            if m:
                try:
                    result = self._extract_tracks_from_json(json.loads(m.group(1)))
                    if result:
                        return result
                except Exception:
                    pass

            # Next.js __NEXT_DATA__
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.DOTALL)
            if m:
                try:
                    result = self._extract_tracks_from_json(json.loads(m.group(1)))
                    if result:
                        return result
                except Exception:
                    pass

        return None  # page fetch failed or no data found

    @staticmethod
    def _extract_tracks_from_json(obj, _depth: int = 0) -> list[dict]:
        """Recursively hunt for track-like objects in arbitrary JSON."""
        if _depth > 12 or not obj:
            return []
        if isinstance(obj, dict):
            name = (obj.get("name") or obj.get("trackName") or "")
            if (isinstance(name, str) and name and
                    any(k in obj for k in ("trackNumber", "isrc", "albumName",
                                           "artistName", "discNumber", "duration"))):
                artist = (obj.get("artistName") or obj.get("artist") or "")
                if isinstance(artist, dict):
                    artist = artist.get("name", "")
                return [{"id": f"{name}::{artist}", "title": name, "artist": str(artist)}]
            results: list[dict] = []
            for v in obj.values():
                results.extend(AppleMusicURLSource._extract_tracks_from_json(v, _depth + 1))
            return results
        if isinstance(obj, list):
            results = []
            for item in obj:
                results.extend(AppleMusicURLSource._extract_tracks_from_json(item, _depth + 1))
            return results
        return []

    @staticmethod
    def _parse_ld(data: dict) -> list[dict]:
        tracks = []
        for item in data.get("track", []):
            name = item.get("name", "").strip()
            if not name:
                continue
            by_artist = item.get("byArtist", {})
            if isinstance(by_artist, dict):
                artist = by_artist.get("name", "")
            elif isinstance(by_artist, list) and by_artist:
                artist = by_artist[0].get("name", "")
            else:
                artist = ""
            tracks.append({
                "id":     f"{name}::{artist}",
                "title":  name,
                "artist": artist,
            })
        return tracks


class SpotifyPlaylistSource:
    """
    Fetches the track list from a public Spotify playlist URL.

    Scrapes embedded JSON data from the playlist page — works for any
    public playlist without authentication.  For each track found,
    PlaylistSyncWorker will call search_youtube() to locate a matching
    YouTube video.

    Parameters
    ----------
    url   : Full https://open.spotify.com/playlist/… URL
    label : Human-readable name shown in the Queue source column
    """

    def __init__(self, url: str, label: str = ""):
        self.url = url
        self.label = label or "Spotify"
        self.source_id = f"spotify::{url}"
        self.last_error: str | None = None  # set on fetch failure

    def get_tracks(self) -> list[dict]:
        """
        Returns list of dicts: {id, title, artist}.
        Fetches the embed page to get the first 100 tracks + an access
        token.  If the embed returned exactly 100 tracks (likely
        truncated), uses the Spotify Web API to paginate the rest.
        Falls back to yt-dlp if scraping fails entirely.
        Sets self.last_error if all strategies fail.
        """
        self.last_error = None

        page = self._fetch_page()
        if page:
            # Strategy 1: JSON-LD MusicPlaylist
            tracks = self._try_json_ld(page)
            if tracks:
                return tracks

            # Strategy 2: __NEXT_DATA__ / Spotify.Entity (primary path)
            tracks = self._try_embedded_json(page)
            if tracks:
                # Embed caps at 100 — paginate via API if needed
                if len(tracks) >= 100:
                    extra = self._fetch_remaining_via_api(page, len(tracks))
                    if extra:
                        tracks.extend(extra)
                    else:
                        self.last_error = (
                            f"Got first {len(tracks)} tracks; "
                            f"remaining tracks will appear on next sync."
                        )
                return tracks

            # Strategy 3: Broad script-tag hunt
            tracks = self._try_broad_script_hunt(page)
            if tracks:
                return tracks

        # Strategy 4: yt-dlp fallback
        tracks = self._try_ytdlp()
        if tracks:
            return tracks

        self.last_error = (
            "Could not fetch tracks — check that the Spotify playlist is public."
        )
        return []

    # ------------------------------------------------------------------
    # Page fetch
    # ------------------------------------------------------------------

    def _fetch_page(self) -> str | None:
        """Fetch the Spotify embed page HTML.

        The main open.spotify.com page is a client-side SPA with no track
        data in the HTML.  The /embed/ variant is server-rendered and
        includes a __NEXT_DATA__ JSON blob with the full track list.
        """
        import re
        import urllib.request

        # Convert open.spotify.com/playlist/ID → open.spotify.com/embed/playlist/ID
        embed_url = re.sub(
            r'(open\.spotify\.com)/playlist/',
            r'\1/embed/playlist/',
            self.url,
        )

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }
        try:
            req = urllib.request.Request(embed_url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Strategy 1: JSON-LD
    # ------------------------------------------------------------------

    def _try_json_ld(self, page: str) -> list[dict] | None:
        """Parse JSON-LD MusicPlaylist schema from the page."""
        import json
        import re

        for raw in re.findall(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            page, re.DOTALL,
        ):
            try:
                data = json.loads(raw)
                if data.get("@type") == "MusicPlaylist":
                    return self._parse_ld(data)
            except Exception:
                continue
        return None

    @staticmethod
    def _parse_ld(data: dict) -> list[dict]:
        """Extract tracks from a JSON-LD MusicPlaylist object."""
        tracks = []
        for item in data.get("track", []):
            name = item.get("name", "").strip()
            if not name:
                continue
            by_artist = item.get("byArtist", {})
            if isinstance(by_artist, dict):
                artist = by_artist.get("name", "")
            elif isinstance(by_artist, list) and by_artist:
                artist = by_artist[0].get("name", "")
            else:
                artist = ""
            tracks.append({
                "id":     f"{name}::{artist}",
                "title":  name,
                "artist": artist,
            })
        return tracks

    # ------------------------------------------------------------------
    # Strategy 2: __NEXT_DATA__ / Spotify.Entity
    # ------------------------------------------------------------------

    def _try_embedded_json(self, page: str) -> list[dict] | None:
        """Look for track data in Next.js or Spotify.Entity JSON blobs."""
        import json
        import re

        # __NEXT_DATA__ — the embed page stores trackList here
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group(1))
                # Direct path: props.pageProps.state.data.entity.trackList
                entity = (data.get("props", {}).get("pageProps", {})
                          .get("state", {}).get("data", {}).get("entity", {}))
                track_list = entity.get("trackList", [])
                if track_list:
                    return self._parse_embed_tracklist(track_list)
                # Fallback: recursive hunt
                result = self._extract_tracks_from_json(data)
                if result:
                    return result
            except Exception:
                pass

        # Spotify.Entity — embedded in a <script> tag
        m = re.search(r'Spotify\.Entity\s*=\s*({.*?});\s*</script>', page, re.DOTALL)
        if m:
            try:
                result = self._extract_tracks_from_json(json.loads(m.group(1)))
                if result:
                    return result
            except Exception:
                pass

        return None

    @staticmethod
    def _parse_embed_tracklist(track_list: list[dict]) -> list[dict]:
        """Parse the trackList array from Spotify's embed __NEXT_DATA__."""
        tracks = []
        for item in track_list:
            title = (item.get("title") or "").strip()
            if not title:
                continue
            artist = (item.get("subtitle") or "").replace("\xa0", " ").strip()
            track_id = item.get("uri") or f"{title}::{artist}"
            tracks.append({"id": track_id, "title": title, "artist": artist})
        return tracks

    # ------------------------------------------------------------------
    # API pagination for playlists > 100 tracks
    # ------------------------------------------------------------------

    def _fetch_remaining_via_api(self, page: str, already_have: int) -> list[dict]:
        """Use the Spotify partner (GraphQL) API to fetch tracks beyond
        the 100-track embed limit.

        The partner API (api-partner.spotify.com) uses a different rate-
        limit pool than the public Web API and supports pages of 200.
        Requires an access token (from the embed page) plus a client
        token from clienttoken.spotify.com.

        Returns an empty list (gracefully) if anything fails — the
        caller already has the first 100 tracks.
        """
        import json
        import re
        import urllib.parse
        import urllib.request

        # Extract access token from the embed page
        m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', page)
        if not m:
            return []
        access_token = m.group(1)

        # Extract playlist ID from URL
        m_id = re.search(r'playlist/([A-Za-z0-9]+)', self.url)
        if not m_id:
            return []
        playlist_id = m_id.group(1)

        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
        )

        # Obtain a client token (required by partner API)
        try:
            ct_body = json.dumps({
                "client_data": {
                    "client_version": "1.2.52.442.g0f1fed42",
                    "client_id": "d8a5ed958d274c2e8ee717e6a4b0971d",
                    "js_sdk_data": {},
                }
            }).encode()
            ct_req = urllib.request.Request(
                "https://clienttoken.spotify.com/v1/clienttoken",
                data=ct_body,
                headers={
                    "User-Agent": ua,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(ct_req, timeout=10) as resp:
                ct_data = json.loads(resp.read().decode("utf-8"))
            client_token = ct_data.get("granted_token", {}).get("token", "")
            if not client_token:
                return []
        except Exception:
            return []

        # GraphQL persisted-query hash for fetchPlaylistContents
        GQL_HASH = (
            "32b05e92e438438408674f95d0fdad8082865dc32acd55bd97f5113b8579092b"
        )

        api_headers = {
            "User-Agent": ua,
            "Authorization": f"Bearer {access_token}",
            "client-token": client_token,
            "app-platform": "WebPlayer",
        }

        extra_tracks: list[dict] = []
        offset = already_have
        limit = 200  # partner API supports 200 per page

        while True:
            variables = json.dumps({
                "uri": f"spotify:playlist:{playlist_id}",
                "offset": offset,
                "limit": limit,
            })
            extensions = json.dumps({
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": GQL_HASH,
                }
            })
            url = (
                "https://api-partner.spotify.com/pathfinder/v1/query"
                f"?operationName=fetchPlaylistContents"
                f"&variables={urllib.parse.quote(variables)}"
                f"&extensions={urllib.parse.quote(extensions)}"
            )
            req = urllib.request.Request(url, headers=api_headers)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                break

            content = (data.get("data", {})
                       .get("playlistV2", {})
                       .get("content", {}))
            total = content.get("totalCount", 0)
            items = content.get("items") or []

            for item in items:
                track_data = (item.get("itemV2", {})
                              .get("data", {}))
                title = (track_data.get("name") or "").strip()
                if not title:
                    continue
                artist_items = (track_data.get("artists", {})
                                .get("items") or [])
                artist = ", ".join(
                    a.get("profile", {}).get("name", "")
                    for a in artist_items
                    if a.get("profile", {}).get("name")
                )
                uri = track_data.get("uri") or f"{title}::{artist}"
                extra_tracks.append({
                    "id": uri, "title": title, "artist": artist,
                })

            offset += limit
            if offset >= total or not items:
                break

        return extra_tracks

    # ------------------------------------------------------------------
    # Strategy 3: Broad script-tag hunt
    # ------------------------------------------------------------------

    def _try_broad_script_hunt(self, page: str) -> list[dict] | None:
        """Search all <script> tags for track-like JSON objects."""
        import json
        import re

        for raw in re.findall(r'<script[^>]*>(.*?)</script>', page, re.DOTALL):
            if len(raw) < 50 or "track" not in raw.lower():
                continue
            # Try to find JSON objects/arrays in the script content
            for json_match in re.finditer(r'(\{["\']@type["\'].*?\}|\[.*?\])', raw, re.DOTALL):
                try:
                    data = json.loads(json_match.group(1))
                    result = self._extract_tracks_from_json(data)
                    if result:
                        return result
                except Exception:
                    continue
        return None

    # ------------------------------------------------------------------
    # Strategy 4: yt-dlp fallback
    # ------------------------------------------------------------------

    def _try_ytdlp(self) -> list[dict] | None:
        """Use yt-dlp flat extraction as a last resort."""
        try:
            opts = {"quiet": True, "extract_flat": True, "no_warnings": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False) or {}
            entries = info.get("entries") or []
            result = []
            for e in entries:
                title = (e.get("title") or "").strip()
                if title:
                    artist = (e.get("artist") or e.get("creator")
                              or e.get("uploader") or "").strip()
                    result.append({
                        "id": e.get("id") or f"{title}::{artist}",
                        "title": title,
                        "artist": artist,
                    })
            if result:
                return result
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # Recursive track extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_tracks_from_json(obj, _depth: int = 0) -> list[dict]:
        """Recursively hunt for track-like objects in arbitrary JSON."""
        if _depth > 12 or not obj:
            return []
        if isinstance(obj, dict):
            name = (obj.get("name") or obj.get("title") or "")
            if (isinstance(name, str) and name and
                    any(k in obj for k in ("artists", "duration_ms",
                                           "track_number", "uri",
                                           "is_playable"))):
                # Extract artist name from Spotify's nested structure
                artists = obj.get("artists", [])
                if isinstance(artists, list) and artists:
                    if isinstance(artists[0], dict):
                        artist = artists[0].get("name", "")
                    else:
                        artist = str(artists[0])
                else:
                    artist = (obj.get("artist") or obj.get("subtitle") or "")
                return [{"id": f"{name}::{artist}", "title": name, "artist": str(artist).replace("\xa0", " ")}]
            results: list[dict] = []
            for v in obj.values():
                results.extend(SpotifyPlaylistSource._extract_tracks_from_json(v, _depth + 1))
            return results
        if isinstance(obj, list):
            results = []
            for item in obj:
                results.extend(SpotifyPlaylistSource._extract_tracks_from_json(item, _depth + 1))
            return results
        return []


def detect_apple_music_xml() -> str | None:
    """
    Auto-detect the Apple Music / iTunes library XML on Windows.
    Checks the two common locations and returns the first that exists.
    """
    home = Path.home()
    candidates = [
        home / "Music" / "iTunes" / "iTunes Music Library.xml",
        home / "Music" / "Music" / "Music Library.xml",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


# ---------------------------------------------------------------------------
# Sync state helpers
# ---------------------------------------------------------------------------

def load_sync_state() -> dict:
    """Load known-track-IDs from disk. Returns {} on any error."""
    try:
        if SYNC_STATE_FILE.exists():
            with open(SYNC_STATE_FILE) as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def completed_ids(state: dict, source_id: str, folder: str = "") -> set:
    """Ids in ``state`` for ``source_id`` that are confirmed downloaded.

    Entry forms:
      "abc"                                  legacy — assumed complete
      {"id": "abc", "ok": True, "file": p}   complete if p still exists,
                                             or a file of the same name is
                                             in ``folder`` (moved there)
      {"id": "abc", "ok": False}             queued but never confirmed
    """
    result = set()
    for item in state.get(source_id, []):
        if isinstance(item, str):
            result.add(item)                       # pre-existing entry
            continue
        if not isinstance(item, dict):
            continue
        tid = item.get("id") or item.get("title", "")
        if not tid or not item.get("ok"):
            continue
        path = item.get("file")
        if path and not Path(path).exists():
            # Moving files into the playlist's current folder (e.g. a USB
            # DJ library) must not trigger a re-download; deleting them does.
            if not (folder and (Path(folder) / Path(path).name).exists()):
                continue                           # file was removed
        result.add(tid)
    return result


def mark_track_downloaded(source_id: str, track_id: str, file_path: str) -> None:
    """Confirm a track finished downloading, recording where it landed."""
    if not source_id or not track_id:
        return
    state = load_sync_state()
    entries = state.setdefault(source_id, [])
    for i, item in enumerate(entries):
        same = (item == track_id if isinstance(item, str)
                else isinstance(item, dict) and item.get("id") == track_id)
        if same:
            entries[i] = {"id": track_id, "ok": True, "file": file_path}
            break
    else:
        entries.append({"id": track_id, "ok": True, "file": file_path})
    save_sync_state(state)


def save_sync_state(state: dict) -> None:
    """Persist known-track-IDs to disk."""
    try:
        SYNC_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SYNC_STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as exc:
        print(f"[playlist_sync] Could not save sync state: {exc}")


# ---------------------------------------------------------------------------
# Sync worker (QThread)
# ---------------------------------------------------------------------------

class PlaylistSyncWorker(QThread):
    """
    Checks all subscribed playlist sources for new tracks.
    For YouTube sources: emits new_track directly (URL already known).
    For Apple Music sources: calls search_youtube() and emits new_track if found,
    or track_not_found if all 3 queries fail.

    After finishing, updates sync_state on disk.

    Signals
    -------
    new_track(dict)          — {title, artist?, url, source_id, source_label}
    track_not_found(dict)    — {title, artist, source_id, source_label}
    source_done(str, int)    — source_id, count of new tracks found
    all_done()
    """

    new_track       = pyqtSignal(dict)
    track_not_found = pyqtSignal(dict)
    source_done     = pyqtSignal(str, int)
    source_error    = pyqtSignal(str, str)   # source_id, error_message
    all_done        = pyqtSignal()

    def __init__(
        self,
        sources: list,          # list of YouTubePlaylistSource | AppleMusicSource
        known_state: dict,      # from load_sync_state()
        parent=None,
    ):
        super().__init__(parent)
        self._sources = sources
        self._known = known_state
        self._new_state: dict = {k: list(v) for k, v in known_state.items()}

    def run(self) -> None:
        for source in self._sources:
            tracks = source.get_tracks()
            # Surface fetch errors to the UI
            last_err = getattr(source, "last_error", None)
            if last_err:
                self.source_error.emit(source.source_id, last_err)
            known_ids = self._known_ids_for(
                source.source_id, getattr(source, "folder", ""))
            new_count = 0

            for t in tracks:
                tid = t.get("id") or t.get("title")
                if not tid or tid in known_ids:
                    continue

                # Record the track as queued-but-unconfirmed. It is only
                # marked complete once the file actually lands on disk (see
                # mark_track_downloaded), so a track that failed to download
                # is picked up again on the next sync instead of being
                # silently treated as done.
                self._new_state.setdefault(source.source_id, [])
                self._new_state[source.source_id].append(
                    {"id": tid, "ok": False})

                if "url" not in t or not t["url"]:
                    # Apple Music track — search YouTube
                    url = search_youtube(t.get("title", ""), t.get("artist", ""))
                    if url:
                        t["url"] = url
                        t["source_id"] = source.source_id
                        t["source_label"] = getattr(source, "label", source.source_id)
                        self.new_track.emit(dict(t))
                        new_count += 1
                    else:
                        t["source_id"] = source.source_id
                        t["source_label"] = getattr(source, "label", source.source_id)
                        self.track_not_found.emit(dict(t))
                else:
                    t["source_id"] = source.source_id
                    t["source_label"] = getattr(source, "label", source.source_id)
                    self.new_track.emit(dict(t))
                    new_count += 1

            self.source_done.emit(source.source_id, new_count)

        save_sync_state(self._new_state)
        self.all_done.emit()

    # ------------------------------------------------------------------

    def _known_ids_for(self, source_id: str, folder: str = "") -> set:
        """Track ids to skip: downloaded, with the file still on disk
        (where it landed, or moved into the playlist's current ``folder``).

        A track queued by an earlier sync that never finished downloading
        is deliberately NOT counted, so an interrupted playlist resumes
        where it stopped rather than needing a full cache reset.
        """
        return completed_ids(self._known, source_id, folder)
