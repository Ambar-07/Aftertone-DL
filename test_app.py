"""Self-checks for the local Gamdl 5.0 web UI backend."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from gamdl.api import GamdlApiError
from gamdl.download import PlaylistTags, Tags
from gamdl.download.enums import MediaStatus
from gamdl.download.models import DownloadResult
from gamdl.media import MusicVideo, Song, SongCodec

from app import (
    CategoryPathFormatter,
    GamdlService,
    TrackJob,
    create_app,
    extract_targets,
    format_codec_label,
    friendly_error,
    is_direct_target,
    is_port_in_use,
    is_safe_open_target,
)


class _FakeApi:
    storefront = "us"
    active_subscription = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def get_library_playlists(self, *, limit: int = 50, offset: int = 0):
        return {
            "data": [
                {
                    "id": "p.abc123",
                    "attributes": {
                        "name": "Late Night Drive",
                        "curatorName": "Me",
                        "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
                    },
                }
            ],
            "next": "/v1/me/library/playlists?offset=50",
        }

    async def get_album(self, album_id: str, **_kwargs):
        return {
            "data": [
                {
                    "id": album_id,
                    "attributes": {
                        "name": "Random Access Memories",
                        "artistName": "Daft Punk",
                        "releaseDate": "2013-05-17",
                        "trackCount": 2,
                        "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
                    },
                }
            ]
        }

    async def iter_album_tracks(self, _album_id: str, *, is_library: bool = False, **_kwargs):
        yield {
            "id": "101",
            "type": "songs",
            "attributes": {
                "name": "Give Life Back to Music",
                "artistName": "Daft Punk",
                "albumName": "Random Access Memories",
                "durationInMillis": 274000,
                "trackNumber": 1,
                "discNumber": 1,
                "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
            },
        }
        yield {
            "id": "102",
            "type": "songs",
            "attributes": {
                "name": "Get Lucky",
                "artistName": "Daft Punk",
                "albumName": "Random Access Memories",
                "durationInMillis": 369000,
                "trackNumber": 8,
                "discNumber": 1,
                "contentRating": "explicit",
                "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
            },
        }

    async def get_library_playlist(self, playlist_id: str, **_kwargs):
        return {
            "data": [
                {
                    "id": playlist_id,
                    "attributes": {
                        "name": "Late Night Drive" if playlist_id != "p.empty" else "Empty Mix",
                        "curatorName": "Me",
                        "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
                    },
                }
            ]
        }

    async def iter_playlist_tracks(self, playlist_id: str, *, is_library: bool = False, **_kwargs):
        if playlist_id == "p.empty":
            raise GamdlApiError("Not Found", status_code=404)
        yield {
            "id": "i.song1",
            "type": "library-songs",
            "attributes": {
                "name": "Nightcall",
                "artistName": "Kavinsky",
                "albumName": "OutRun",
                "durationInMillis": 258000,
                "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"},
            },
        }
        yield {
            "id": "i.vid1",
            "type": "library-music-videos",
            "attributes": {
                "name": "Instant Crush (Video)",
                "artistName": "Daft Punk",
                "durationInMillis": 339000,
            },
        }

    async def get_song(self, song_id: str, **_kwargs):
        return {
            "data": [
                {
                    "id": song_id,
                    "type": "songs",
                    "attributes": {"name": f"Song {song_id}", "artistName": "Artist"},
                }
            ]
        }


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.data_dir = self.tmp_dir / "data"
        self.music_dir = self.tmp_dir / "Music"
        self.music_dir.mkdir()
        self.service = GamdlService(data_dir=self.data_dir)
        self.service.update_config({"output": {"directory": str(self.music_dir)}})
        self.app = create_app(self.service)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    def test_target_detection(self) -> None:
        song = "https://music.apple.com/us/album/test/1624945511?i=1624945512"
        playlist = "https://music.apple.com/us/playlist/today/pl.f4d106fed2bd41149aaacabb233eb5eb"
        isrc = "isrc:USUM71703085"
        self.assertTrue(is_direct_target(song))
        self.assertTrue(is_direct_target(playlist))
        self.assertTrue(is_direct_target(isrc))
        self.assertFalse(is_direct_target("Daft Punk Random Access Memories"))
        self.assertFalse(is_direct_target("https://evil.example.com/us/album/x/123"))
        self.assertEqual(extract_targets(f"{song}\nnot-a-link\n{isrc}"), [song, isrc])

    def test_safe_open_target(self) -> None:
        inside = self.music_dir / "Artist" / "Album"
        inside.mkdir(parents=True)
        outside = self.tmp_dir / "Outside"
        outside.mkdir()
        self.assertTrue(is_safe_open_target(self.music_dir, self.music_dir))
        self.assertTrue(is_safe_open_target(inside, self.music_dir))
        self.assertFalse(is_safe_open_target(outside, self.music_dir))

    def test_category_path_formatter(self) -> None:
        fmt = CategoryPathFormatter(self.music_dir)
        api = _FakeApi()
        tags = Tags(
            title="Get Lucky",
            artist="Daft Punk",
            album_artist="Daft Punk",
            album="Random Access Memories",
            track_number=8,
        )

        # Playlist track -> Playlists/<Playlist Name>/<02 Title>.m4a
        song = Song.from_id("1", api=api)
        pl_path = fmt.get_media_path(
            song,
            tags,
            extension=".m4a",
            playlist=PlaylistTags(title="Road Trip", artist="Me", playlist_id="p.1", track=2),
        )
        self.assertEqual(pl_path, self.music_dir / "Playlists" / "Road Trip" / "02 Get Lucky.m4a")

        # Album track -> Albums/<Album Artist>/<Album>/<08 Title>.m4a
        album_song = Song.from_id("2", api=api)
        album_song._download_category = "albums"
        alb_path = fmt.get_media_path(album_song, tags, extension=".m4a")
        self.assertEqual(
            alb_path,
            self.music_dir / "Albums" / "Daft Punk" / "Random Access Memories" / "08 Get Lucky.m4a",
        )

        # Standalone single song -> Songs/<Artist>/<Title>.m4a
        single_path = fmt.get_media_path(song, tags, extension=".m4a")
        self.assertEqual(single_path, self.music_dir / "Songs" / "Daft Punk" / "Get Lucky.m4a")

        # Music video -> Videos/<Artist>/<Title>.m4v
        video = MusicVideo.from_id("3", api=api)
        vid_path = fmt.get_media_path(video, tags, extension=".m4v")
        self.assertEqual(vid_path, self.music_dir / "Videos" / "Daft Punk" / "Get Lucky.m4v")

    async def test_index_and_config_defaults_and_updates(self) -> None:
        res = await self.client.get("/")
        self.assertEqual(res.status, 200)
        self.assertIn("Aftertone-DL", await res.text())

        cfg = await (await self.client.get("/api/config")).json()
        self.assertEqual(cfg["download"]["song_codec"], "auto")
        self.assertFalse(cfg["auth"]["disable_kotone"])
        self.assertEqual(cfg["auth"]["drm_fallback"], "auto")
        self.assertEqual(cfg["download"]["concurrent_downloads"], 4)
        self.assertEqual(cfg["download"]["segment_concurrency"], 12)

        save = await self.client.post(
            "/api/config",
            json={
                "download": {"song_codec": "alac", "concurrent_downloads": 6, "segment_concurrency": 16},
                "output": {"lyrics_file_format": "enhanced-ttml", "save_cover": True},
            },
        )
        self.assertEqual(save.status, 200)
        updated = await (await self.client.get("/api/config")).json()
        self.assertEqual(updated["download"]["song_codec"], "alac")
        self.assertEqual(updated["output"]["lyrics_file_format"], "enhanced-ttml")
        self.assertTrue(updated["output"]["save_cover"])

        back_auto = await self.client.post("/api/config", json={"download": {"song_codec": "auto"}})
        self.assertEqual(back_auto.status, 200)
        self.assertEqual((await (await self.client.get("/api/config")).json())["download"]["song_codec"], "auto")
        self.assertEqual(self.service.config.download.song_codec_priority[0], "alac-hires")

    async def test_config_rejects_invalid_codec(self) -> None:
        res = await self.client.post("/api/config", json={"download": {"song_codec": "invalid-codec"}})
        self.assertEqual(res.status, 400)
        self.assertIn("error", await res.json())

    async def test_interactive_2fa_login_flow(self) -> None:
        seen: dict[str, object] = {}

        async def fake_from_apple_auth(_path, *, get_credentials=None, get_2fa_code=None, **_kwargs):
            seen["creds"] = await get_credentials()
            seen["code"] = await get_2fa_code()
            return _FakeApi()

        with (
            patch("app.AppleMusicApi.from_apple_auth", side_effect=fake_from_apple_auth),
            patch("app.Drm.from_account", return_value=object()),
        ):
            r1 = await self.client.post(
                "/api/login", json={"email": "user@icloud.com", "password": "secret"}
            )
            self.assertEqual(r1.status, 202)
            body1 = await r1.json()
            self.assertEqual(body1["needs"], "2fa")

            r2 = await self.client.post("/api/login/2fa", json={"code": "123 456"})
            self.assertEqual(r2.status, 200)
            body2 = await r2.json()
            self.assertTrue(body2["connected"])
            self.assertTrue(body2["status"]["connected"])
            self.assertEqual(seen["creds"], ("user@icloud.com", "secret"))
            self.assertEqual(seen["code"], "123456")

    async def test_downloads_validation_and_queue_controls(self) -> None:
        bad = await self.client.post("/api/downloads", json={"text": "just plain search text"})
        self.assertEqual(bad.status, 400)

        job = TrackJob(id="job1", title="Track 1", status="done", stage="Done", percent=100.0)
        self.service._register_job(job)
        listing = await (await self.client.get("/api/downloads")).json()
        self.assertEqual(len(listing["jobs"]), 1)

        cleared = await (await self.client.post("/api/downloads/clear")).json()
        self.assertEqual(cleared["removed"], 1)
        self.assertEqual((await (await self.client.get("/api/downloads")).json())["jobs"], [])

    async def test_sse_init_event(self) -> None:
        async with self.client.get("/api/events") as resp:
            self.assertEqual(resp.status, 200)
            line1 = (await asyncio.wait_for(resp.content.readline(), timeout=2)).decode()
            line2 = (await asyncio.wait_for(resp.content.readline(), timeout=2)).decode()
            self.assertEqual(line1.strip(), "event: init")
            payload = json.loads(line2.removeprefix("data:").strip())
            self.assertIn("status", payload)
            self.assertIn("jobs", payload)

    async def test_open_folder_blocks_path_escape(self) -> None:
        outside = self.tmp_dir / "Outside"
        outside.mkdir()
        res = await self.client.post("/api/open-folder", json={"path": str(outside)})
        self.assertEqual(res.status, 403)

    async def test_store_3058_falls_back_to_aac_web_in_auto_mode(self) -> None:
        calls: list[dict] = []

        class _FallbackDownloader:
            itunes_api = None

            async def download(self, _media, **kwargs):
                calls.append(kwargs)
                if kwargs.get("codec") != SongCodec.AAC_WEB:
                    raise RuntimeError(
                        "Store playback metadata request declined (HTTP 200, m-allowed=false, failureType=3058)."
                    )
                return DownloadResult(
                    media_id="12345",
                    path=self.music_dir / "Layla.m4a",
                    status=MediaStatus.DOWNLOADED,
                    bytes_written=100,
                    codec=SongCodec.AAC_WEB,
                )

        dl = _FallbackDownloader()
        dl.music_dir = self.music_dir
        self.service.api = _FakeApi()
        self.service.downloader = dl
        self.service.connected = True

        song = Song.from_id("12345", api=self.service.api)
        job = TrackJob(id="j3058", title="Layla")
        self.service._register_job(job)
        await self.service._run_download(job, song, lyrics_only=False)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["codec"], SongCodec.AAC_WEB)
        self.assertEqual(job.status, "done")
        self.assertEqual(job.stage, "Done · AAC 256")
        self.assertEqual(format_codec_label(SongCodec.ALAC_HIRES), "ALAC Hi-Res")
        self.assertEqual(format_codec_label(SongCodec.ALAC_LOSSLESS), "ALAC")
        self.assertIn("3058", friendly_error(RuntimeError("failureType=3058")))

    async def test_cancel_all_and_retry(self) -> None:
        class _OkDownloader:
            itunes_api = None

            async def download(self, _media, **_kwargs):
                return DownloadResult(
                    media_id="99",
                    path=self.music_dir / "Track.m4a",
                    status=MediaStatus.DOWNLOADED,
                    bytes_written=50,
                    codec=SongCodec.ALAC_HIRES,
                )

        dl = _OkDownloader()
        dl.music_dir = self.music_dir
        self.service.api = _FakeApi()
        self.service.downloader = dl
        self.service.connected = True

        song = Song.from_id("99", api=self.service.api)
        j1 = TrackJob(id="a1", title="T1", status="queued", media=song)
        j2 = TrackJob(id="a2", title="T2", status="active", media=song)
        self.service._register_job(j1)
        self.service._register_job(j2)

        res = await self.client.post("/api/downloads/cancel-all")
        self.assertEqual(res.status, 200)
        self.assertEqual((await res.json())["cancelled"], 2)
        self.assertTrue(j1.to_dict()["can_retry"])

        retry = await self.client.post("/api/downloads/a1/retry")
        self.assertEqual(retry.status, 200)
        self.assertTrue((await retry.json())["retried"])
        if j1.task:
            await j1.task
        self.assertEqual(j1.status, "done")
        self.assertEqual(j1.stage, "Done · ALAC Hi-Res")
        self.assertTrue(is_port_in_use("127.0.0.1", self.client.server.port))

    async def test_library_endpoint(self) -> None:
        self.service.api = _FakeApi()
        self.service.downloader = object()
        self.service.connected = True
        res = await self.client.get("/api/library?type=playlists&offset=0")
        self.assertEqual(res.status, 200)
        data = await res.json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["id"], "p.abc123")
        self.assertTrue(data["items"][0]["is_library"])
        self.assertEqual(data["items"][0]["name"], "Late Night Drive")
        self.assertEqual(data["next_offset"], 1)

    async def test_collection_endpoint(self) -> None:
        self.service.api = _FakeApi()
        self.service.downloader = object()
        self.service.connected = True

        alb_res = await self.client.get("/api/collection?type=albums&id=alb1&is_library=0")
        self.assertEqual(alb_res.status, 200)
        alb = await alb_res.json()
        self.assertEqual(alb["collection"]["name"], "Random Access Memories")
        self.assertEqual(alb["collection"]["release_year"], "2013")
        self.assertIn("320x320", alb["collection"]["artwork"])
        self.assertFalse(alb["collection"]["is_library"])
        self.assertFalse(alb["truncated"])
        self.assertEqual(len(alb["tracks"]), 2)
        self.assertEqual(alb["tracks"][0]["type"], "songs")
        self.assertFalse(alb["tracks"][0]["is_library"])
        self.assertFalse(alb["tracks"][0]["explicit"])
        self.assertTrue(alb["tracks"][1]["explicit"])
        self.assertEqual(alb["tracks"][1]["track_number"], 8)

        pl_res = await self.client.get("/api/collection?type=playlists&id=p.abc123&is_library=1")
        self.assertEqual(pl_res.status, 200)
        pl = await pl_res.json()
        self.assertEqual(pl["collection"]["name"], "Late Night Drive")
        self.assertTrue(pl["collection"]["is_library"])
        self.assertEqual(len(pl["tracks"]), 2)
        self.assertEqual(pl["tracks"][0]["type"], "songs")
        self.assertTrue(pl["tracks"][0]["is_library"])
        self.assertEqual(pl["tracks"][1]["type"], "music-videos")
        self.assertTrue(pl["tracks"][1]["is_library"])

        empty_res = await self.client.get("/api/collection?type=playlists&id=p.empty&is_library=1")
        self.assertEqual(empty_res.status, 200)
        self.assertEqual((await empty_res.json())["tracks"], [])

        bad_res = await self.client.get("/api/collection?type=songs&id=123")
        self.assertEqual(bad_res.status, 400)

    async def test_batch_items_downloads(self) -> None:
        class _BatchDownloader:
            itunes_api = None

            async def download(self, media, **_kwargs):
                return DownloadResult(
                    media_id=media.id,
                    path=self.music_dir / f"{media.id}.m4a",
                    status=MediaStatus.DOWNLOADED,
                    bytes_written=42,
                    codec=SongCodec.ALAC_LOSSLESS,
                )

        dl = _BatchDownloader()
        dl.music_dir = self.music_dir
        self.service.api = _FakeApi()
        self.service.downloader = dl
        self.service.connected = True

        empty = await self.client.post("/api/downloads", json={"items": []})
        self.assertEqual(empty.status, 400)

        res = await self.client.post(
            "/api/downloads",
            json={
                "items": [
                    {"id": "101", "type": "songs", "is_library": False, "name": "Track A"},
                    {"id": "102", "type": "songs", "is_library": False, "name": "Track B"},
                ],
                "lyrics_only": False,
            },
        )
        self.assertEqual(res.status, 200)
        self.assertEqual((await res.json())["queued"], 2)
        while self.service._bg_tasks:
            await asyncio.gather(*list(self.service._bg_tasks), return_exceptions=True)

        jobs = self.service.list_jobs()
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(j["status"] == "done" for j in jobs))
        self.assertTrue(all(j["stage"] == "Done · ALAC" for j in jobs))


if __name__ == "__main__":
    unittest.main()
