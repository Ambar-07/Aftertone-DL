"""Simple local web UI backend for Gamdl 5.0.

Uses Gamdl 5.0's built-in Apple Account sign-in + Kotone/FairPlay engine (no
wrapper, cookies.txt, or manual tokens) and keeps one authenticated session
alive across searches and downloads.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import sys
import uuid
import webbrowser
from contextlib import AsyncExitStack, aclosing, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from gamdl.api import (
    AppleMusicApi,
    GamdlApiError,
    GamdlAuthenticationError,
    GamdlRateLimitError,
    GamdlTransportError,
    ItunesApi,
)
from gamdl.cli.config.loader import ConfigError, _persist, _validate, load_config
from gamdl.cli.config.models import AppConfig
from gamdl.cli.errors import short_error
from gamdl.download import (
    Downloader,
    DownloadFinalizationError,
    FileStatus,
    PathFormatter,
    PlaylistTags,
    TagResolver,
)
from gamdl.download.events import DownloadEvent, DownloadStage, EventState
from gamdl.drm import Drm
from gamdl.exceptions import GamdlError
from gamdl.media import (
    MediaNotFoundError,
    MediaNotStreamableError,
    MediaResolver,
    MusicVideo,
    MusicVideoCodec,
    Song,
    SongCodec,
    UploadedVideo,
    UploadedVideoQuality,
)
from gamdl.media.base import Media
from gamdl.media.constants import ARTIST_AUTO_SELECT_NAMES, DEFAULT_AUTO_SELECT
from gamdl.media.cover import Cover
from gamdl.media.enums import SelectionKind
from gamdl.media.url import AppleMusicUrlInfo
from gamdl.cli.search import create_search_caches

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("AFTERTONE_DATA_DIR") or (APP_DIR / "data"))
IS_ANDROID = bool(os.environ.get("AFTERTONE_ANDROID")) or hasattr(sys, "getandroidapilevel")
SERVICE_KEY = web.AppKey("service", "GamdlService")
ISRC_RE = re.compile(r"^isrc:[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$", re.IGNORECASE)
AUTO_BEST_CODECS = ["alac-hires", "alac-lossless", "alac", "aac", "aac-web", "aac-he"]

CODEC_LABELS = {
    "alac-hires": "ALAC Hi-Res",
    "alac-lossless": "ALAC",
    "alac": "ALAC",
    "atmos": "Atmos",
    "ac3": "AC3",
    "aac": "AAC 256",
    "aac-web": "AAC 256",
    "aac-he": "AAC-HE",
    "aac-he-web": "AAC-HE",
    "aac-binaural": "AAC Binaural",
    "aac-downmix": "AAC Downmix",
    "h265": "H.265",
    "h264": "H.264",
}


def format_codec_label(codec: Any) -> str:
    raw = getattr(codec, "value", codec)
    if not raw:
        return ""
    return CODEC_LABELS.get(str(raw), str(raw).upper())


def is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) == 0


class CategoryPathFormatter(PathFormatter):
    """Organize downloads into Playlists/<Name>/, Albums/<Artist>/<Album>/, Songs/<Artist>/, Videos/<Artist>/."""

    def get_media_path(
        self,
        media: Media,
        tags,
        *,
        extension: str,
        playlist: PlaylistTags | None = None,
    ) -> Path:
        fields = self._fields(tags, playlist)
        if playlist is not None and playlist.title:
            file_tpl = "{playlist_track:02d} {title}" if playlist.track else "{title}"
            return self._path("Playlists/{playlist_title}", file_tpl, fields, extension)
        if isinstance(media, (MusicVideo, UploadedVideo)):
            return self._path("Videos/{artist}", "{title}", fields, extension)
        is_album = getattr(media, "_download_category", None) == "albums" or (
            getattr(media, "source", None) is not None
            and getattr(media.source, "kind", None) == "album_tracks"
        )
        if is_album:
            if tags.album:
                folder = (
                    "Albums/Compilations/{album}"
                    if tags.compilation
                    else "Albums/{album_artist}/{album}"
                )
            else:
                folder = "Albums/{artist}/Unknown Album"
            file_tpl = (
                self.multi_disc_file_template
                if tags.disc_total is not None and tags.disc_total > 1
                else self.single_disc_file_template
            )
            return self._path(folder, file_tpl, fields, extension)
        return self._path("Songs/{artist}", "{title}", fields, extension)

    def get_playlist_path(self, playlist: PlaylistTags) -> Path:
        fields = {
            "playlist_artist": (playlist.artist, "Unknown Playlist Artist"),
            "playlist_id": (playlist.playlist_id, "Unknown Playlist ID"),
            "playlist_title": (playlist.title, "Unknown Playlist Title"),
            "playlist_track": (playlist.track, ""),
        }
        return self._path("Playlists/{playlist_title}", "{playlist_title}", fields, ".m3u8")

STAGE_LABELS = {
    DownloadStage.FETCHING_TAGS: "Fetching info",
    DownloadStage.FETCHING_STREAMS: "Finding stream",
    DownloadStage.FETCHING_DECRYPTION_KEYS: "Unlocking stream",
    DownloadStage.DOWNLOADING: "Downloading",
    DownloadStage.MUXING: "Finalizing audio",
    DownloadStage.TAGGING: "Adding tags",
    DownloadStage.PUBLISHING: "Saving file",
    DownloadStage.SAVING_COVER: "Saving cover",
    DownloadStage.SAVING_LYRICS: "Saving lyrics",
    DownloadStage.UPDATING_DATABASE: "Updating library",
    DownloadStage.UPDATING_PLAYLIST: "Updating playlist",
    DownloadStage.COMPLETED: "Done",
}


def is_direct_target(token: str) -> bool:
    """Return True if token is a valid Apple Music URL or ISRC identifier."""
    token = token.strip()
    if not token:
        return False
    if ISRC_RE.fullmatch(token):
        return True
    try:
        AppleMusicUrlInfo.parse(token)
        return True
    except GamdlError:
        return False


def extract_targets(text: str) -> list[str]:
    """Split newline/whitespace-separated Apple Music URLs or ISRCs."""
    tokens = [part.strip() for part in re.split(r"[\r\n\s]+", text.strip()) if part.strip()]
    return [tok for tok in tokens if is_direct_target(tok)]


def default_output_dir(cfg: AppConfig) -> Path:
    if cfg.output.directory:
        return Path(cfg.output.directory).expanduser()
    env_out = os.environ.get("AFTERTONE_OUTPUT_DIR")
    if env_out:
        return Path(env_out).expanduser()
    return Path.home() / "Music" / "Apple Music"


def format_artwork_url(artwork: Any, size: int = 160) -> str | None:
    if not isinstance(artwork, dict) or not artwork.get("url"):
        return None
    try:
        return Cover.from_metadata(artwork).get_formatted_url(width=size, height=size)
    except (GamdlError, ValueError):
        return artwork.get("url")


def is_store_device_limit(exc: Exception) -> bool:
    """Detect Apple Store offline device limit refusal (failureType=3058)."""
    msg = str(exc)
    return "3058" in msg or "SlotLimitReachedFuseOffline" in msg


def friendly_error(exc: Exception) -> str:
    if is_store_device_limit(exc):
        return (
            "Apple device limit reached (3058). Deauthorize an unused computer in "
            "Apple Music for ALAC, or use Auto (Best) for AAC 256."
        )
    if isinstance(exc, GamdlRateLimitError):
        return "Apple Music rate limit reached. Wait a moment and try again."
    if isinstance(exc, GamdlAuthenticationError):
        return str(exc) or "Apple Account sign-in failed. Check your email, password, or code."
    if isinstance(exc, GamdlTransportError):
        return "Cannot reach Apple Music. Check your internet connection."
    if isinstance(exc, ConfigError):
        return str(exc)
    if isinstance(exc, GamdlError):
        return short_error(exc)[0]
    return str(exc) or type(exc).__name__


@dataclass
class TrackJob:
    id: str
    title: str
    artist: str = ""
    album: str = ""
    artwork: str | None = None
    media_type: str = "song"
    status: str = "queued"  # queued | active | done | skipped | failed | cancelled
    stage: str = "Queued"
    percent: float = 0.0
    speed: float = 0.0
    path: str | None = None
    error: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    media: Media | None = field(default=None, repr=False)
    lyrics_only: bool = field(default=False, repr=False)
    playlist_tags: PlaylistTags | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "artwork": self.artwork,
            "media_type": self.media_type,
            "status": self.status,
            "stage": self.stage,
            "percent": round(self.percent, 1),
            "speed": round(self.speed, 1),
            "path": self.path,
            "error": self.error,
            "can_retry": self.status in {"failed", "cancelled"} and self.media is not None,
        }


class GamdlService:
    """Manages local Gamdl 5.0 config, persistent Apple Account session, downloads, and SSE."""

    def __init__(
        self,
        data_dir: Path | None = None,
        on_file_saved: Any = None,
    ) -> None:
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.on_file_saved = on_file_saved
        self.cfg_path = self.data_dir / "config.yml"
        self.auth_path = self.data_dir / "apple-auth.json"
        self.db_path = self.data_dir / "media.sqlite3"
        self.config: AppConfig = self._init_config()

        self._stack: AsyncExitStack | None = None
        self.api: AppleMusicApi | None = None
        self.drm: Drm | None = None
        self.downloader: Downloader | None = None
        self.connected: bool = False
        self.last_error: str | None = None

        self._session_lock = asyncio.Lock()
        self._login_task: asyncio.Task | None = None
        self._2fa_needed = asyncio.Event()
        self._2fa_future: asyncio.Future[str] | None = None
        self._waiting_for_2fa: bool = False

        self._sem = asyncio.Semaphore(max(1, self.config.download.concurrent_downloads))
        self.jobs: dict[str, TrackJob] = {}
        self.job_order: list[str] = []
        self._bg_tasks: set[asyncio.Task] = set()
        self._resolve_tasks: set[asyncio.Task] = set()
        self._subscribers: set[asyncio.Queue[str]] = set()

    def _init_config(self) -> AppConfig:
        if not self.cfg_path.exists():
            data = asdict(AppConfig())
            data["auth"]["apple_auth_path"] = str(self.auth_path)
            data["auth"]["drm_fallback"] = "auto"
            data["auth"]["disable_kotone"] = False
            data["download"]["song_codec"] = None
            data["download"]["song_codec_priority"] = list(AUTO_BEST_CODECS)
            data["download"]["concurrent_downloads"] = 3 if IS_ANDROID else 4
            data["download"]["segment_concurrency"] = 8 if IS_ANDROID else 12
            env_out = os.environ.get("AFTERTONE_OUTPUT_DIR")
            data["output"]["directory"] = (
                env_out if env_out else str(Path.home() / "Music" / "Apple Music")
            )
            data["database"]["path"] = str(self.db_path)
            validated = _validate(data)
            _persist(self.cfg_path, data)
            return validated
        return load_config(self.cfg_path)

    def _effective_auth_path(self) -> Path:
        if self.config.auth.apple_auth_path:
            return Path(self.config.auth.apple_auth_path).expanduser()
        return self.auth_path

    def _broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        frame = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
        for queue in list(self._subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(frame)

    def status_dict(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "waiting_for_2fa": self._waiting_for_2fa,
            "has_saved_login": self._effective_auth_path().is_file(),
            "storefront": self.api.storefront if self.api else self.config.auth.storefront,
            "subscription": bool(self.api.active_subscription) if self.api else None,
            "output_dir": str(default_output_dir(self.config)),
            "platform": "android" if IS_ANDROID else "desktop",
            "error": self.last_error,
        }

    def public_config(self) -> dict[str, Any]:
        c = self.config
        if c.download.song_codec:
            song_codec = c.download.song_codec
        elif list(c.download.song_codec_priority) == AUTO_BEST_CODECS:
            song_codec = "auto"
        else:
            song_codec = c.download.song_codec_priority[0] if c.download.song_codec_priority else "auto"
        return {
            "auth": {
                "storefront": c.auth.storefront or "",
                "language": c.auth.language,
                "drm_fallback": c.auth.drm_fallback,
                "disable_kotone": c.auth.disable_kotone,
            },
            "download": {
                "song_codec": song_codec,
                "concurrent_downloads": c.download.concurrent_downloads,
                "segment_concurrency": c.download.segment_concurrency,
                "overwrite": c.download.overwrite,
                "max_height": c.download.max_height,
            },
            "output": {
                "directory": str(default_output_dir(c)),
                "save_cover": c.output.save_cover,
                "save_lyrics": not c.output.no_lyrics_file,
                "lyrics_file_format": c.output.lyrics_file_format,
                "save_playlist": c.output.save_playlist,
            },
            "search": {
                "api": c.search.api,
            },
        }

    def update_config(self, patch: dict[str, Any]) -> tuple[AppConfig, bool]:
        """Merge user-facing UI edits into local config.yml using Gamdl 5.0's validator."""
        data = asdict(load_config(self.cfg_path))
        rebuild_downloader = False

        if "auth" in patch and isinstance(patch["auth"], dict):
            a = patch["auth"]
            if "storefront" in a:
                sf = (a["storefront"] or "").strip().lower()
                data["auth"]["storefront"] = sf or None
                rebuild_downloader = True
            if "language" in a and isinstance(a["language"], str) and a["language"].strip():
                data["auth"]["language"] = a["language"].strip()
                rebuild_downloader = True
            if "drm_fallback" in a and isinstance(a["drm_fallback"], str):
                data["auth"]["drm_fallback"] = a["drm_fallback"].strip()
                rebuild_downloader = True
            if "disable_kotone" in a:
                data["auth"]["disable_kotone"] = bool(a["disable_kotone"])
                rebuild_downloader = True

        if "download" in patch and isinstance(patch["download"], dict):
            d = patch["download"]
            if "song_codec" in d and isinstance(d["song_codec"], str):
                codec = d["song_codec"].strip()
                data["download"]["song_codec"] = None
                data["download"]["song_codec_priority"] = (
                    list(AUTO_BEST_CODECS) if codec == "auto" else [codec]
                )
            if "concurrent_downloads" in d:
                data["download"]["concurrent_downloads"] = int(d["concurrent_downloads"])
            if "segment_concurrency" in d:
                data["download"]["segment_concurrency"] = int(d["segment_concurrency"])
                if self.downloader is not None:
                    self.downloader.concurrency = int(d["segment_concurrency"])
            if "overwrite" in d:
                data["download"]["overwrite"] = bool(d["overwrite"])
            if "max_height" in d:
                data["download"]["max_height"] = int(d["max_height"])

        if "output" in patch and isinstance(patch["output"], dict):
            o = patch["output"]
            if "directory" in o and isinstance(o["directory"], str) and o["directory"].strip():
                data["output"]["directory"] = o["directory"].strip()
                rebuild_downloader = True
            if "save_cover" in o:
                data["output"]["save_cover"] = bool(o["save_cover"])
            if "save_lyrics" in o:
                data["output"]["no_lyrics_file"] = not bool(o["save_lyrics"])
            if "lyrics_file_format" in o and isinstance(o["lyrics_file_format"], str):
                data["output"]["lyrics_file_format"] = o["lyrics_file_format"].strip()
            if "save_playlist" in o:
                data["output"]["save_playlist"] = bool(o["save_playlist"])

        if "search" in patch and isinstance(patch["search"], dict):
            if "api" in patch["search"]:
                data["search"]["api"] = patch["search"]["api"]

        validated = _validate(data)
        _persist(self.cfg_path, data)
        self.config = validated
        self._sem = asyncio.Semaphore(max(1, self.config.download.concurrent_downloads))
        self._broadcast("status", self.status_dict())
        return validated, rebuild_downloader

    async def disconnect(self) -> None:
        if self._stack is not None:
            with suppress(Exception):
                await self._stack.aclose()
        self._stack = None
        self.api = None
        self.drm = None
        self.downloader = None
        self.connected = False

    async def _attach_api(self, stack: AsyncExitStack, api: AppleMusicApi) -> None:
        cfg = self.config
        drm = Drm.from_account(
            api,
            drm_fallback=cfg.auth.drm_fallback,
            disable_kotone=cfg.auth.disable_kotone,
            widevine_device_path=cfg.auth.widevine_device_path,
            playready_device_path=cfg.auth.playready_device_path,
        )
        out_dir = default_output_dir(cfg)
        out_dir.mkdir(parents=True, exist_ok=True)
        o = cfg.output
        formatter = CategoryPathFormatter(
            out_dir,
            album_folder_template=o.album_folder_template,
            compilation_folder_template=o.compilation_folder_template,
            no_album_folder_template=o.no_album_folder_template,
            playlist_folder_template=o.playlist_folder_template,
            single_disc_file_template=o.single_disc_file_template,
            multi_disc_file_template=o.multi_disc_file_template,
            no_album_file_template=o.no_album_file_template,
            playlist_file_template=o.playlist_file_template,
            truncate=o.truncate,
        )
        album_itunes = (
            await stack.enter_async_context(
                await ItunesApi.create(
                    storefront=api.storefront,
                    language=cfg.auth.language,
                )
            )
            if cfg.download.use_album_date
            else None
        )
        # Keep database=None so each category folder checks its own target path via
        # destination.exists() instead of skipping playlist tracks already in Songs/ or Albums/.
        downloader = Downloader(
            drm=drm,
            itunes_api=album_itunes,
            tag_resolver=TagResolver(itunes_api=album_itunes, use_album_date=True)
            if cfg.download.use_album_date
            else None,
            temp_path=o.temp_path,
            path_formatter=formatter,
            database=None,
            concurrency=cfg.download.segment_concurrency,
        )
        self._stack = stack
        self.api = api
        self.drm = drm
        self.downloader = downloader
        self.connected = True
        self.last_error = None
        self._broadcast("status", self.status_dict())

    async def restore_session(self) -> dict[str, Any]:
        """Restore a previously saved Apple Account login without prompting."""
        async with self._session_lock:
            await self.disconnect()
            self.config = load_config(self.cfg_path)
            auth_file = self._effective_auth_path()
            if not auth_file.is_file():
                self.last_error = None
                self._broadcast("status", self.status_dict())
                raise GamdlAuthenticationError("Sign in with your Apple Account to get started.")

            stack = AsyncExitStack()
            try:
                api = await stack.enter_async_context(
                    await AppleMusicApi.from_apple_auth(
                        auth_file,
                        storefront=self.config.auth.storefront,
                        language=self.config.auth.language,
                    )
                )
                await self._attach_api(stack, api)
            except Exception as exc:
                await stack.aclose()
                self.last_error = friendly_error(exc)
                self._broadcast("status", self.status_dict())
                raise
            return self.status_dict()

    async def cancel_pending_login(self) -> None:
        if self._2fa_future and not self._2fa_future.done():
            self._2fa_future.cancel()
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._login_task
        self._login_task = None
        self._2fa_future = None
        self._waiting_for_2fa = False
        self._2fa_needed.clear()

    async def start_login(
        self, email: str, password: str, *, sign_in_again: bool = True
    ) -> dict[str, Any]:
        """Sign in with Apple Account; pauses cleanly inside the same call if 2FA is needed."""
        email = email.strip()
        if not email or not password:
            raise GamdlAuthenticationError("Enter both your Apple Account email and password.")

        await self.cancel_pending_login()
        self.config = load_config(self.cfg_path)
        self._2fa_needed.clear()
        self._waiting_for_2fa = False
        self._2fa_future = None

        async def _login_worker() -> dict[str, Any]:
            async with self._session_lock:
                await self.disconnect()
                stack = AsyncExitStack()
                try:
                    async def get_creds() -> tuple[str, str]:
                        return (email, password)

                    async def get_2fa() -> str:
                        loop = asyncio.get_running_loop()
                        self._2fa_future = loop.create_future()
                        self._waiting_for_2fa = True
                        self._2fa_needed.set()
                        self._broadcast("status", self.status_dict())
                        try:
                            return await self._2fa_future
                        finally:
                            self._waiting_for_2fa = False

                    api = await stack.enter_async_context(
                        await AppleMusicApi.from_apple_auth(
                            self._effective_auth_path(),
                            get_credentials=get_creds,
                            get_2fa_code=get_2fa,
                            sign_in_again=sign_in_again,
                            storefront=self.config.auth.storefront,
                            language=self.config.auth.language,
                        )
                    )
                    await self._attach_api(stack, api)
                    return self.status_dict()
                except Exception as exc:
                    await stack.aclose()
                    self.last_error = friendly_error(exc)
                    self._broadcast("status", self.status_dict())
                    raise

        self._login_task = asyncio.create_task(_login_worker())
        wait_2fa = asyncio.create_task(self._2fa_needed.wait())
        try:
            done, _ = await asyncio.wait(
                (self._login_task, wait_2fa), return_when=asyncio.FIRST_COMPLETED
            )
            if self._login_task in done:
                status = self._login_task.result()
                self._login_task = None
                return {"connected": True, "status": status}
            return {
                "connected": False,
                "needs": "2fa",
                "message": "Enter the 6-digit verification code sent to your Apple device.",
                "status": self.status_dict(),
            }
        finally:
            wait_2fa.cancel()
            with suppress(asyncio.CancelledError):
                await wait_2fa

    async def submit_2fa(self, code: str) -> dict[str, Any]:
        code = re.sub(r"\s+", "", code or "")
        if not code:
            raise GamdlAuthenticationError("Enter the verification code.")
        if not self._login_task or not self._2fa_future or self._2fa_future.done():
            raise GamdlAuthenticationError("No verification challenge is active. Sign in again.")
        self._2fa_future.set_result(code)
        try:
            status = await self._login_task
            return {"connected": True, "status": status}
        finally:
            self._login_task = None
            self._2fa_future = None
            self._waiting_for_2fa = False

    async def logout(self) -> dict[str, Any]:
        await self.cancel_pending_login()
        async with self._session_lock:
            await self.disconnect()
            auth_file = self._effective_auth_path()
            if auth_file.is_file():
                await AppleMusicApi.logout_apple_auth(auth_file)
            self.last_error = None
            self._broadcast("status", self.status_dict())
            return self.status_dict()

    async def ensure_connected(self) -> None:
        if not self.connected or self.api is None or self.downloader is None:
            await self.restore_session()

    def _build_resolver(self) -> MediaResolver:
        assert self.api is not None
        # shortcut: artist links default to top songs unless artist_auto_select is set in config.yml;
        # upgrade to an artist-album picker modal if users ask to select albums manually.
        auto_select = list(DEFAULT_AUTO_SELECT)
        if self.config.download.artist_auto_select:
            for name in self.config.download.artist_auto_select:
                if name == "all":
                    auto_select.extend(
                        (
                            ARTIST_AUTO_SELECT_NAMES["all-albums"],
                            ARTIST_AUTO_SELECT_NAMES["music-videos"],
                        )
                    )
                elif name in ARTIST_AUTO_SELECT_NAMES:
                    auto_select.append(ARTIST_AUTO_SELECT_NAMES[name])
        else:
            auto_select.append(SelectionKind.ARTIST_TOP_SONGS)
        return MediaResolver(self.api, auto_select=auto_select)

    async def search(self, query: str, media_type: str = "songs") -> list[dict[str, Any]]:
        await self.ensure_connected()
        assert self.api is not None
        allowed = {"songs", "albums", "playlists", "music-videos"}
        if media_type not in allowed:
            media_type = "songs"
        search_api = self.config.search.api
        if search_api == "itunes" and media_type == "playlists":
            search_api = "apple-music"
        async with AsyncExitStack() as stack:
            itunes = (
                await stack.enter_async_context(
                    await ItunesApi.create(
                        storefront=self.api.storefront, search_only=True
                    )
                )
                if search_api == "itunes"
                else None
            )
            caches = create_search_caches(
                self.api,
                query,
                (media_type,),
                search_api=search_api,
                itunes_api=itunes,
            )
            page = await caches[media_type].get(0)
        results: list[dict[str, Any]] = []
        for item in (page.items if page else ())[:30]:
            attrs = item.get("attributes") or {}
            results.append(
                {
                    "id": str(item.get("id", "")),
                    "type": media_type,
                    "name": attrs.get("name") or item.get("id", "Unknown"),
                    "artist": attrs.get("artistName") or attrs.get("curatorName") or "",
                    "album": attrs.get("albumName") or "",
                    "artwork": format_artwork_url(attrs.get("artwork"), 160),
                    "duration_ms": attrs.get("durationInMillis"),
                    "track_count": attrs.get("trackCount"),
                    "url": attrs.get("url") or "",
                }
            )
        return results

    async def get_library(
        self, media_type: str = "playlists", *, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        await self.ensure_connected()
        assert self.api is not None
        methods = {
            "playlists": "get_library_playlists",
            "albums": "get_library_albums",
            "songs": "get_library_songs",
            "music-videos": "get_library_music_videos",
        }
        if media_type not in methods:
            media_type = "playlists"
        offset = max(0, int(offset))
        limit = max(1, min(100, int(limit)))
        raw = await getattr(self.api, methods[media_type])(limit=limit, offset=offset)
        items: list[dict[str, Any]] = []
        for entry in raw.get("data") or ():
            if not isinstance(entry, dict):
                continue
            attrs = entry.get("attributes") or {}
            items.append(
                {
                    "id": str(entry.get("id", "")),
                    "type": media_type,
                    "is_library": True,
                    "name": attrs.get("name") or entry.get("id", "Unknown"),
                    "artist": attrs.get("artistName") or attrs.get("curatorName") or "",
                    "album": attrs.get("albumName") or "",
                    "artwork": format_artwork_url(attrs.get("artwork"), 160),
                    "track_count": attrs.get("trackCount"),
                }
            )
        return {
            "items": items,
            "next_offset": offset + len(items) if raw.get("next") else None,
        }

    async def get_collection(
        self, media_type: str, item_id: str, *, is_library: bool = False
    ) -> dict[str, Any]:
        await self.ensure_connected()
        assert self.api is not None
        kind = "playlists" if media_type == "user-playlists" else media_type
        if kind not in {"albums", "playlists"}:
            raise ValueError("Collection type must be 'albums' or 'playlists'.")
        item_id = (item_id or "").strip()
        if not item_id:
            raise ValueError("Missing collection ID.")

        if kind == "albums":
            raw = await (
                self.api.get_library_album(item_id)
                if is_library
                else self.api.get_album(item_id)
            )
        else:
            raw = await (
                self.api.get_library_playlist(item_id)
                if is_library
                else self.api.get_playlist(item_id)
            )

        data = raw.get("data") or ()
        entry = data[0] if data and isinstance(data[0], dict) else {}
        attrs = entry.get("attributes") or {}
        rel_catalog = (
            (entry.get("relationships") or {}).get("catalog", {}).get("data") or ()
        )
        cat_attrs = (
            rel_catalog[0].get("attributes") or {}
            if rel_catalog and isinstance(rel_catalog[0], dict)
            else {}
        )

        release_raw = attrs.get("releaseDate") or cat_attrs.get("releaseDate") or ""
        release_year = (
            str(release_raw)[:4]
            if len(str(release_raw)) >= 4 and str(release_raw)[:4].isdigit()
            else None
        )

        # shortcut: cap collection track listing at 500 tracks so massive playlists
        # stay snappy; upgrade to cursor pagination if users browse >500-track playlists.
        max_tracks = 500
        tracks: list[dict[str, Any]] = []
        truncated = False
        stream = (
            self.api.iter_album_tracks(item_id, is_library=is_library)
            if kind == "albums"
            else self.api.iter_playlist_tracks(item_id, is_library=is_library)
        )
        try:
            async with aclosing(stream) as it:
                async for track in it:
                    if not isinstance(track, dict):
                        continue
                    if len(tracks) >= max_tracks:
                        truncated = True
                        break
                    t_attrs = track.get("attributes") or {}
                    raw_type = str(track.get("type") or "")
                    t_type = "music-videos" if "music-video" in raw_type else "songs"
                    t_is_library = raw_type.startswith("library-")
                    rating = str(t_attrs.get("contentRating") or "").lower()
                    tracks.append(
                        {
                            "id": str(track.get("id", "")),
                            "type": t_type,
                            "is_library": t_is_library,
                            "name": t_attrs.get("name") or str(track.get("id", "Unknown")),
                            "artist": t_attrs.get("artistName") or "",
                            "album": t_attrs.get("albumName") or "",
                            "artwork": format_artwork_url(t_attrs.get("artwork"), 120),
                            "duration_ms": t_attrs.get("durationInMillis"),
                            "track_number": t_attrs.get("trackNumber") or (len(tracks) + 1),
                            "disc_number": t_attrs.get("discNumber") or 1,
                            "explicit": rating == "explicit",
                        }
                    )
        except GamdlApiError as exc:
            # Empty Apple Music library playlists return HTTP 404 on /tracks.
            if exc.status_code != 404:
                raise

        artwork = format_artwork_url(
            attrs.get("artwork") or cat_attrs.get("artwork"), 320
        )
        track_count = (
            attrs.get("trackCount") or cat_attrs.get("trackCount") or len(tracks)
        )
        return {
            "collection": {
                "id": item_id,
                "type": kind,
                "is_library": is_library,
                "name": attrs.get("name") or cat_attrs.get("name") or item_id,
                "artist": (
                    attrs.get("artistName")
                    or attrs.get("curatorName")
                    or cat_attrs.get("artistName")
                    or cat_attrs.get("curatorName")
                    or ""
                ),
                "artwork": artwork,
                "track_count": track_count,
                "release_year": release_year,
            },
            "tracks": tracks,
            "truncated": truncated,
        }

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _register_job(self, job: TrackJob) -> None:
        self.jobs[job.id] = job
        self.job_order.insert(0, job.id)
        self._broadcast("job", job.to_dict())

    async def enqueue_urls(self, urls: list[str], *, lyrics_only: bool = False) -> int:
        await self.ensure_connected()
        task = self._spawn(self._resolve_and_queue_urls(urls, lyrics_only=lyrics_only))
        self._resolve_tasks.add(task)
        task.add_done_callback(self._resolve_tasks.discard)
        return len(urls)

    async def enqueue_item(self, item: dict[str, Any], *, lyrics_only: bool = False) -> None:
        await self.ensure_connected()
        task = self._spawn(self._resolve_and_queue_item(item, lyrics_only=lyrics_only))
        self._resolve_tasks.add(task)
        task.add_done_callback(self._resolve_tasks.discard)

    async def enqueue_items(
        self, items: list[dict[str, Any]], *, lyrics_only: bool = False
    ) -> int:
        await self.ensure_connected()
        valid = [
            it for it in items if isinstance(it, dict) and str(it.get("id", "")).strip()
        ]
        if not valid:
            return 0
        task = self._spawn(
            self._resolve_and_queue_items(valid, lyrics_only=lyrics_only)
        )
        self._resolve_tasks.add(task)
        task.add_done_callback(self._resolve_tasks.discard)
        return len(valid)

    async def _resolve_and_queue_items(
        self, items: list[dict[str, Any]], *, lyrics_only: bool
    ) -> None:
        for item in items:
            await self._resolve_and_queue_item(item, lyrics_only=lyrics_only)

    async def _resolve_and_queue_urls(self, urls: list[str], *, lyrics_only: bool) -> None:
        resolver = self._build_resolver()
        for url in urls:
            try:
                async with aclosing(resolver.from_url(url)) as source:
                    found_any = False
                    async for media in source:
                        found_any = True
                        await self._queue_media(media, lyrics_only=lyrics_only)
                    if not found_any:
                        self._record_failed_source(url, "No playable tracks found at this link.")
            except Exception as exc:
                self._record_failed_source(url, friendly_error(exc))

    async def _resolve_and_queue_item(self, item: dict[str, Any], *, lyrics_only: bool) -> None:
        assert self.api is not None
        resolver = self._build_resolver()
        item_id = str(item.get("id", "")).strip()
        item_type = str(item.get("type", "songs")).strip()
        is_library = bool(item.get("is_library", False))
        fallback_title = str(item.get("name") or item_id or "Track")
        fallback_artist = str(item.get("artist") or "")
        fallback_art = item.get("artwork")
        col = item.get("collection") if isinstance(item.get("collection"), dict) else None
        col_type = str(col.get("type") or "") if col else ""
        col_playlist_tags: PlaylistTags | None = None
        if col and col_type in {"playlists", "user-playlists"} and col.get("name"):
            raw_pt = item.get("playlist_track")
            pt = int(raw_pt) if isinstance(raw_pt, int) and raw_pt >= 1 else None
            col_playlist_tags = PlaylistTags(
                title=str(col["name"]),
                artist=str(col.get("artist") or "") or None,
                playlist_id=str(col.get("id") or "") or None,
                track=pt,
            )
        try:
            if item_type == "albums":
                async with aclosing(
                    resolver.from_album(item_id, is_library=is_library)
                ) as source:
                    async for media in source:
                        media._download_category = "albums"
                        await self._queue_media(
                            media, fallback_art=fallback_art, lyrics_only=lyrics_only
                        )
            elif item_type in {"playlists", "user-playlists"}:
                async with aclosing(
                    resolver.from_playlist(item_id, is_library=is_library)
                ) as source:
                    idx = 0
                    async for media in source:
                        idx += 1
                        pl_tags = PlaylistTags(
                            title=fallback_title,
                            artist=fallback_artist or None,
                            playlist_id=item_id or None,
                            track=idx,
                        )
                        await self._queue_media(
                            media,
                            fallback_art=fallback_art,
                            lyrics_only=lyrics_only,
                            playlist_tags=pl_tags,
                        )
            elif item_type == "music-videos":
                async with aclosing(
                    resolver.from_music_video(item_id, is_library=is_library)
                ) as source:
                    async for media in source:
                        await self._queue_media(
                            media,
                            fallback_title=fallback_title,
                            fallback_artist=fallback_artist,
                            fallback_art=fallback_art,
                            lyrics_only=lyrics_only,
                            playlist_tags=col_playlist_tags,
                        )
            else:
                async with aclosing(
                    resolver.from_song(item_id, is_library=is_library)
                ) as source:
                    async for media in source:
                        if col and col_type == "albums":
                            media._download_category = "albums"
                        await self._queue_media(
                            media,
                            fallback_title=fallback_title,
                            fallback_artist=fallback_artist,
                            fallback_art=fallback_art,
                            lyrics_only=lyrics_only,
                            playlist_tags=col_playlist_tags,
                        )
        except Exception as exc:
            self._record_failed_source(fallback_title, friendly_error(exc))

    def _record_failed_source(self, label: str, message: str) -> None:
        job = TrackJob(
            id=uuid.uuid4().hex[:10],
            title=label,
            status="failed",
            stage="Failed",
            error=message,
        )
        self._register_job(job)

    async def _queue_media(
        self,
        media: Media,
        *,
        fallback_title: str | None = None,
        fallback_artist: str = "",
        fallback_art: str | None = None,
        lyrics_only: bool = False,
        playlist_tags: PlaylistTags | None = None,
    ) -> None:
        title = fallback_title or media.id
        artist = fallback_artist
        album = ""
        artwork = fallback_art
        try:
            meta = await media.get_metadata()
            attrs = meta.get("attributes") or {}
            title = attrs.get("name") or title
            artist = attrs.get("artistName") or artist
            album = attrs.get("albumName") or album
            artwork = format_artwork_url(attrs.get("artwork"), 120) or artwork
        except GamdlError:
            pass

        kind = (
            "music-video"
            if isinstance(media, MusicVideo)
            else "video"
            if isinstance(media, UploadedVideo)
            else "lyrics"
            if lyrics_only
            else "song"
        )
        job = TrackJob(
            id=uuid.uuid4().hex[:10],
            title=title,
            artist=artist,
            album=album,
            artwork=artwork,
            media_type=kind,
            media=media,
            lyrics_only=lyrics_only,
            playlist_tags=playlist_tags,
        )
        self._register_job(job)
        job.task = self._spawn(self._run_download(job, media, lyrics_only=lyrics_only))

    async def _run_download(self, job: TrackJob, media: Media, *, lyrics_only: bool) -> None:
        assert self.downloader is not None and self.api is not None
        cfg = self.config
        try:
            async with self._sem:
                if job.status == "cancelled":
                    return
                job.status = "active"
                job.stage = "Starting"
                self._broadcast("job", job.to_dict())

                last_emit = 0.0

                def on_event(event: DownloadEvent) -> None:
                    nonlocal last_emit
                    job.stage = STAGE_LABELS.get(event.stage, event.stage.value)
                    if event.progress is not None:
                        job.percent = event.progress.percentage
                        job.speed = event.progress.speed
                    now = asyncio.get_running_loop().time()
                    if event.state == EventState.PROGRESS and (now - last_emit) < 0.12:
                        return
                    last_emit = now
                    self._broadcast("job", job.to_dict())

                playlist_tags = job.playlist_tags
                if media.source is not None and media.source.playlist is not None:
                    with suppress(GamdlError):
                        pl_meta = await media.source.playlist.get_metadata()
                        playlist_tags = PlaylistTags(
                            title=pl_meta.title or (playlist_tags.title if playlist_tags else None),
                            artist=pl_meta.artist or (playlist_tags.artist if playlist_tags else None),
                            playlist_id=pl_meta.id or (playlist_tags.playlist_id if playlist_tags else None),
                            track=media.source.index + 1,
                        )

                if lyrics_only:
                    if not isinstance(media, Song):
                        job.status = "skipped"
                        job.stage = "Lyrics require a song"
                        job.percent = 100.0
                        self._broadcast("job", job.to_dict())
                        return
                    lyrics = await self.downloader.download_lyrics(
                        media,
                        overwrite=cfg.download.overwrite,
                        lyrics_file_format=cfg.output.lyrics_file_format,
                        playlist_tags=playlist_tags,
                        event_callback=on_event,
                    )
                    job.path = str(lyrics.path) if lyrics.path else None
                    job.percent = 100.0
                    if lyrics.status in {FileStatus.CREATED, FileStatus.OVERWRITTEN}:
                        job.status = "done"
                        job.stage = "Lyrics saved"
                    elif lyrics.status == FileStatus.UNAVAILABLE:
                        job.status = "skipped"
                        job.stage = "No lyrics available"
                    else:
                        job.status = "skipped"
                        job.stage = "Already downloaded"
                    self._broadcast("job", job.to_dict())
                    return

                if isinstance(media, MusicVideo) and self.downloader.itunes_api is None and self._stack:
                    with suppress(GamdlApiError):
                        itunes = await self._stack.enter_async_context(
                            await ItunesApi.create(
                                storefront=self.api.storefront,
                                language=cfg.auth.language,
                            )
                        )
                        self.downloader.itunes_api = itunes
                        self.downloader.tag_resolver.itunes_api = itunes

                kwargs: dict[str, Any] = {
                    "overwrite": cfg.download.overwrite,
                    "tag": not cfg.output.no_tag,
                    "exclude_tags": tuple(cfg.output.exclude_tags),
                    "save_cover": cfg.output.save_cover,
                    "cover_format": cfg.output.cover_format,
                    "embedded_cover_size": cfg.output.embedded_cover_size,
                    "file_cover_size": cfg.output.file_cover_size,
                    "save_lyrics": (not cfg.output.no_lyrics_file) and isinstance(media, Song),
                    "lyrics_file_format": cfg.output.lyrics_file_format,
                    "embedded_lyrics_format": cfg.output.embedded_lyrics_format,
                    "date_tag_template": cfg.output.date_tag_template,
                    "playlist_tags": playlist_tags,
                    "save_playlist": (
                        cfg.output.save_playlist
                        and playlist_tags is not None
                    ),
                    "event_callback": on_event,
                }
                if isinstance(media, Song):
                    kwargs.update(
                        codec=SongCodec(cfg.download.song_codec)
                        if cfg.download.song_codec
                        else None,
                        codec_priority=None
                        if cfg.download.song_codec
                        else [SongCodec(c) for c in cfg.download.song_codec_priority] or None,
                    )
                elif isinstance(media, MusicVideo):
                    kwargs.update(
                        video_extension=f".{cfg.output.music_video_container}",
                        video_codec=MusicVideoCodec(cfg.download.music_video_codec)
                        if cfg.download.music_video_codec
                        else None,
                        codec_priority=None
                        if cfg.download.music_video_codec
                        else [MusicVideoCodec(c) for c in cfg.download.music_video_codec_priority]
                        or None,
                        max_height=cfg.download.max_height,
                    )
                elif isinstance(media, UploadedVideo):
                    kwargs.update(
                        quality=UploadedVideoQuality(cfg.download.uploaded_video_quality)
                        if cfg.download.uploaded_video_quality
                        else None,
                    )

                used_web_fallback = False
                try:
                    result = await self.downloader.download(media, **kwargs)
                except Exception as exc:
                    allow_web_fallback = (
                        isinstance(media, Song)
                        and is_store_device_limit(exc)
                        and (
                            self.public_config()["download"]["song_codec"] in {"auto", "aac"}
                        )
                    )
                    if not allow_web_fallback:
                        raise
                    # Store playback refused due to Apple's offline device slot limit (3058);
                    # retry via webplayback + Widevine AAC 256 so the track still downloads.
                    used_web_fallback = True
                    job.stage = "Switching to AAC 256"
                    self._broadcast("job", job.to_dict())
                    web_kwargs = {**kwargs, "codec": SongCodec.AAC_WEB, "codec_priority": None}
                    result = await self.downloader.download(media, **web_kwargs)

                job.path = str(result.path) if result.path else None
                job.percent = 100.0
                job.speed = 0.0
                codec_label = format_codec_label(getattr(result, "codec", None))
                if result.status.value == "skipped":
                    job.status = "skipped"
                    job.stage = "Already downloaded"
                elif used_web_fallback:
                    job.status = "done"
                    job.stage = "Done · AAC 256"
                elif codec_label:
                    job.status = "done"
                    job.stage = f"Done · {codec_label}"
                else:
                    job.status = "done"
                    job.stage = "Done"
                if job.path and self.on_file_saved:
                    with suppress(Exception):
                        self.on_file_saved(job.path)
                self._broadcast("job", job.to_dict())
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.speed = 0.0
            self._broadcast("job", job.to_dict())
        except (MediaNotStreamableError, MediaNotFoundError) as exc:
            job.status = "skipped"
            job.stage = "Unavailable"
            job.error = friendly_error(exc)
            job.speed = 0.0
            self._broadcast("job", job.to_dict())
        except DownloadFinalizationError as exc:
            job.status = "failed"
            job.stage = "Partial error"
            job.error = friendly_error(exc)
            if exc.partial_result and exc.partial_result.path:
                job.path = str(exc.partial_result.path)
            job.speed = 0.0
            self._broadcast("job", job.to_dict())
        except Exception as exc:
            job.status = "failed"
            job.stage = "Failed"
            job.error = friendly_error(exc)
            job.speed = 0.0
            self._broadcast("job", job.to_dict())

    def cancel_job(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status not in {"queued", "active"}:
            return False
        job.status = "cancelled"
        job.stage = "Cancelling"
        if job.task and not job.task.done():
            job.task.cancel()
        self._broadcast("job", job.to_dict())
        return True

    def cancel_all(self) -> int:
        for task in list(self._resolve_tasks):
            if not task.done():
                task.cancel()
        count = 0
        for jid in list(self.job_order):
            if self.cancel_job(jid):
                count += 1
        return count

    async def retry_job(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.media is None or job.status not in {"failed", "cancelled"}:
            return False
        await self.ensure_connected()
        job.status = "queued"
        job.stage = "Queued"
        job.percent = 0.0
        job.speed = 0.0
        job.error = None
        self._broadcast("job", job.to_dict())
        job.task = self._spawn(
            self._run_download(job, job.media, lyrics_only=job.lyrics_only)
        )
        return True

    def clear_finished(self) -> int:
        removed = 0
        keep: list[str] = []
        for jid in self.job_order:
            job = self.jobs.get(jid)
            if job and job.status in {"queued", "active"}:
                keep.append(jid)
            else:
                self.jobs.pop(jid, None)
                removed += 1
        self.job_order = keep
        self._broadcast("jobs_reset", {"jobs": self.list_jobs()})
        return removed

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self.jobs[jid].to_dict() for jid in self.job_order if jid in self.jobs]

    async def shutdown(self) -> None:
        await self.cancel_pending_login()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.disconnect()


def _pick_folder_sync(initial: str) -> str | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        chosen = filedialog.askdirectory(
            initialdir=initial if Path(initial).is_dir() else str(Path.home()),
            title="Choose Music Download Folder",
        )
        return chosen or None
    finally:
        root.destroy()


def is_safe_open_target(target: Path, allowed_root: Path) -> bool:
    """Only allow opening the configured output folder or paths inside it."""
    try:
        resolved_root = allowed_root.expanduser().resolve()
        resolved_target = target.expanduser().resolve()
        return resolved_target == resolved_root or resolved_root in resolved_target.parents
    except OSError:
        return False


def create_app(service: GamdlService | None = None) -> web.Application:
    svc = service or GamdlService()
    app = web.Application()
    app[SERVICE_KEY] = svc

    async def index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(APP_DIR / "index.html")

    async def get_status(_request: web.Request) -> web.Response:
        return web.json_response(svc.status_dict())

    async def post_login(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        try:
            result = await svc.start_login(
                str(body.get("email") or ""),
                str(body.get("password") or ""),
                sign_in_again=bool(body.get("sign_in_again", True)),
            )
            return web.json_response(result, status=202 if result.get("needs") == "2fa" else 200)
        except Exception as exc:
            return web.json_response(
                {"error": friendly_error(exc), "status": svc.status_dict()},
                status=400,
            )

    async def post_login_2fa(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        try:
            result = await svc.submit_2fa(str(body.get("code") or ""))
            return web.json_response(result)
        except Exception as exc:
            return web.json_response(
                {"error": friendly_error(exc), "status": svc.status_dict()},
                status=400,
            )

    async def post_login_cancel(_request: web.Request) -> web.Response:
        await svc.cancel_pending_login()
        return web.json_response({"status": svc.status_dict()})

    async def post_logout(_request: web.Request) -> web.Response:
        try:
            status = await svc.logout()
            return web.json_response({"status": status})
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def get_config(_request: web.Request) -> web.Response:
        return web.json_response(svc.public_config())

    async def post_config(request: web.Request) -> web.Response:
        try:
            body = await request.json()
            _, rebuild = svc.update_config(body)
            if rebuild and svc.connected:
                try:
                    await svc.restore_session()
                except Exception as exc:
                    return web.json_response(
                        {
                            "config": svc.public_config(),
                            "status": svc.status_dict(),
                            "error": friendly_error(exc),
                        },
                        status=400,
                    )
            return web.json_response(
                {"config": svc.public_config(), "status": svc.status_dict()}
            )
        except (ConfigError, ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def post_pick_folder(_request: web.Request) -> web.Response:
        try:
            chosen = await asyncio.to_thread(
                _pick_folder_sync, str(default_output_dir(svc.config))
            )
            return web.json_response({"path": chosen})
        except Exception as exc:
            return web.json_response({"error": f"Folder picker unavailable: {exc}"}, status=500)

    async def post_open_folder(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        root = default_output_dir(svc.config)
        root.mkdir(parents=True, exist_ok=True)
        raw_path = body.get("path")
        target = Path(raw_path).expanduser() if raw_path else root
        if target.is_file():
            target = target.parent
        if not is_safe_open_target(target, root) or not target.is_dir():
            return web.json_response(
                {"error": "Requested folder is outside your configured music folder."},
                status=403,
            )
        if sys.platform == "win32":
            os.startfile(str(target))
            return web.json_response({"opened": str(target)})
        return web.json_response({"path": str(target)})

    async def get_search(request: web.Request) -> web.Response:
        query = request.query.get("q", "").strip()
        media_type = request.query.get("type", "songs").strip()
        if not query:
            return web.json_response({"results": []})
        try:
            results = await svc.search(query, media_type)
            return web.json_response({"results": results})
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def get_library(request: web.Request) -> web.Response:
        media_type = request.query.get("type", "playlists").strip()
        try:
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            offset = 0
        try:
            data = await svc.get_library(media_type, offset=offset)
            return web.json_response(data)
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def get_collection(request: web.Request) -> web.Response:
        media_type = request.query.get("type", "").strip()
        item_id = request.query.get("id", "").strip()
        raw_lib = request.query.get("is_library", "0").strip().lower()
        is_library = raw_lib in {"1", "true", "yes"}
        try:
            data = await svc.get_collection(media_type, item_id, is_library=is_library)
            return web.json_response(data)
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def get_downloads(_request: web.Request) -> web.Response:
        return web.json_response({"jobs": svc.list_jobs()})

    async def post_downloads(request: web.Request) -> web.Response:
        body = await request.json()
        lyrics_only = bool(body.get("lyrics_only", False))
        try:
            if "items" in body and isinstance(body["items"], list):
                valid_items = [
                    it
                    for it in body["items"]
                    if isinstance(it, dict) and str(it.get("id", "")).strip()
                ]
                if not valid_items:
                    return web.json_response(
                        {"error": "Select at least one track to download."},
                        status=400,
                    )
                count = await svc.enqueue_items(valid_items, lyrics_only=lyrics_only)
                return web.json_response({"queued": count})
            if "item" in body and isinstance(body["item"], dict):
                await svc.enqueue_item(body["item"], lyrics_only=lyrics_only)
                return web.json_response({"queued": 1})
            raw_text = body.get("text", "")
            urls = body.get("urls") if isinstance(body.get("urls"), list) else extract_targets(raw_text)
            valid = [u.strip() for u in urls if isinstance(u, str) and is_direct_target(u)]
            if not valid:
                return web.json_response(
                    {"error": "Paste a valid Apple Music link (song, album, playlist, artist, or video)."},
                    status=400,
                )
            count = await svc.enqueue_urls(valid, lyrics_only=lyrics_only)
            return web.json_response({"queued": count})
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def post_cancel(request: web.Request) -> web.Response:
        ok = svc.cancel_job(request.match_info["job_id"])
        return web.json_response({"cancelled": ok}, status=200 if ok else 404)

    async def post_cancel_all(_request: web.Request) -> web.Response:
        return web.json_response({"cancelled": svc.cancel_all()})

    async def post_retry(request: web.Request) -> web.Response:
        try:
            ok = await svc.retry_job(request.match_info["job_id"])
            return web.json_response({"retried": ok}, status=200 if ok else 404)
        except Exception as exc:
            return web.json_response({"error": friendly_error(exc)}, status=400)

    async def post_clear(_request: web.Request) -> web.Response:
        removed = svc.clear_finished()
        return web.json_response({"removed": removed})

    async def get_events(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        svc._subscribers.add(queue)
        try:
            init_payload = {"status": svc.status_dict(), "jobs": svc.list_jobs()}
            await resp.write(f"event: init\ndata: {json.dumps(init_payload)}\n\n".encode())
            while True:
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=20.0)
                    await resp.write(frame.encode())
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            svc._subscribers.discard(queue)
        return resp

    async def on_startup(_app: web.Application) -> None:
        if svc._effective_auth_path().is_file():
            svc._spawn(_try_restore(svc))

    async def on_cleanup(_app: web.Application) -> None:
        await svc.shutdown()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/api/status", get_status)
    app.router.add_post("/api/login", post_login)
    app.router.add_post("/api/login/2fa", post_login_2fa)
    app.router.add_post("/api/login/cancel", post_login_cancel)
    app.router.add_post("/api/logout", post_logout)
    app.router.add_get("/api/config", get_config)
    app.router.add_post("/api/config", post_config)
    app.router.add_post("/api/pick-folder", post_pick_folder)
    app.router.add_post("/api/open-folder", post_open_folder)
    app.router.add_get("/api/search", get_search)
    app.router.add_get("/api/library", get_library)
    app.router.add_get("/api/collection", get_collection)
    app.router.add_get("/api/downloads", get_downloads)
    app.router.add_post("/api/downloads", post_downloads)
    app.router.add_post("/api/downloads/clear", post_clear)
    app.router.add_post("/api/downloads/cancel-all", post_cancel_all)
    app.router.add_post("/api/downloads/{job_id}/cancel", post_cancel)
    app.router.add_post("/api/downloads/{job_id}/retry", post_retry)
    app.router.add_get("/api/events", get_events)
    return app


async def _try_restore(svc: GamdlService) -> None:
    with suppress(Exception):
        await svc.restore_session()


async def run_embedded_server(
    port: int = 8765,
    *,
    data_dir: Path | None = None,
    on_file_saved: Any = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run the aiohttp server inside an existing event loop (used by Android service)."""
    svc = GamdlService(data_dir=data_dir, on_file_saved=on_file_saved)
    app = create_app(svc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        if stop_event is not None:
            await stop_event.wait()
        else:
            await asyncio.Future()
    finally:
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Simple local web UI for Gamdl 5.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    if is_port_in_use("127.0.0.1", args.port):
        print(f"Already running at {url} — opening in browser.")
        if not args.no_browser:
            webbrowser.open(url)
        return
    print(f"Aftertone-DL running at {url}")
    print("Keep this window open while downloading. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    web.run_app(create_app(), host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
