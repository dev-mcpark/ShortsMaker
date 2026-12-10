"""Checks for resuming paid work and rejecting unfit output."""

import asyncio
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import numpy as np
from openai import APIConnectionError, BadRequestError, RateLimitError
from PIL import Image
from moviepy import AudioClip, AudioFileClip, ColorClip, TextClip, VideoFileClip, concatenate_videoclips

from scripts.paired_review import estimate_pair, render_pair
from shorts_maker.editor.quality_check import check_video_quality
from shorts_maker.editor.video_editor import VideoEditor
from shorts_maker.generator.video_generator import VideoGenerator
from shorts_maker.planner.content_enricher import ContentEnricher
from shorts_maker.planner.models import ShortsScript, VideoScene
from shorts_maker.planner.script_planner import ScriptPlanner
from shorts_maker.services.production_service import ProductionService
from shorts_maker.uploader.youtube_uploader import YouTubeAuthRequired, YouTubeUploader
from shorts_maker.utils.bgm_manager import BGMManager
from shorts_maker.utils.character_video_generator import CharacterVideoGenerator
from shorts_maker.utils.config import settings


def sample_script():
    return ShortsScript(
        title="Example", description="", tags=[], mood="calm", style="plain",
        source_name="test", source_url="https://example.com", generation_mode="image",
        scenes=[
            VideoScene(scene_number=1, visual_description="First", script_text="First"),
            VideoScene(scene_number=2, visual_description="Second", script_text="Second"),
        ],
    )


class SourceListTests(unittest.TestCase):
    def test_script_rejects_duplicate_or_local_supporting_source(self):
        script = sample_script()
        for urls in ([script.source_url], ["https://example.com/earlier"] * 2,
                     ["http://127.0.0.1/private"]):
            with self.subTest(urls=urls), self.assertRaises(ValueError):
                ShortsScript.model_validate({**script.model_dump(), "supporting_source_urls": urls})


def fake_editor(output):
    return SimpleNamespace(
        prepare_narration=AsyncMock(return_value=["one.mp3", "two.mp3"]),
        compose_video=AsyncMock(return_value=str(output)),
        cleanup_temp_files=Mock(),
    )


class ProductionGateTests(unittest.TestCase):
    def setUp(self):
        paid = patch.object(settings, "paid_production_enabled", True)
        paid.start()
        self.addCleanup(paid.stop)
        budget = patch.object(settings, "google_monthly_budget_krw", None)
        budget.start()
        self.addCleanup(budget.stop)
        openai_budget = patch.object(settings, "openai_monthly_budget_usd", None)
        openai_budget.start()
        self.addCleanup(openai_budget.stop)

    def test_optional_google_budget_does_not_require_an_exchange_rate(self):
        from shorts_maker.services.google_budget import check_google_budget

        with patch.object(settings, "google_usd_krw_rate", None), patch(
                "shorts_maker.services.google_budget._connect_existing") as connect:
            check_google_budget(0.24)
        connect.assert_not_called()

    def test_prepared_narration_manifest_rejects_wrong_script_or_file(self):
        script = sample_script()
        script.scenes = script.scenes[:1]
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "scene_1.wav"
            audio.write_bytes(b"recorded")
            manifest = {"schema_version": 1, "scenes": {"1": {
                "status": "complete",
                "text_sha256": hashlib.sha256(b"First").hexdigest(),
                "file_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
            }}}
            (Path(directory) / "narration.json").write_text(json.dumps(manifest))
            with patch("shorts_maker.editor.video_editor.AudioFileClip",
                       return_value=SimpleNamespace(duration=1.0, get_frame=Mock(return_value=np.array([0.2])), close=Mock())):
                VideoEditor.validate_narration([str(audio)], script)
                script.scenes[0].script_text = "Different claim"
                with self.assertRaisesRegex(ValueError, "대본"):
                    VideoEditor.validate_narration([str(audio)], script)
                script.scenes[0].script_text = "First"
                audio.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "준비 기록"):
                    VideoEditor.validate_narration([str(audio)], script)

    def test_silent_narration_is_rejected_before_visual_work(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, amplitude in (("silent", 0.0), ("quiet", 0.01)):
                path = Path(directory) / f"{name}.wav"
                audio = AudioClip(lambda t: amplitude * np.sin(2 * np.pi * 220 * t),
                                  duration=1, fps=8000)
                try:
                    audio.write_audiofile(str(path), fps=8000, logger=None)
                finally:
                    audio.close()
                paths.append(str(path))
            with self.assertRaisesRegex(ValueError, "내레이션이 무음"):
                VideoEditor.validate_narration(paths)
            VideoEditor.validate_narration(paths[1:])

    def test_direct_provider_helpers_respect_paid_switch(self):
        video_client = SimpleNamespace(models=SimpleNamespace(generate_videos=Mock()))
        image_client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock()))
        video = object.__new__(VideoGenerator)
        video.client = video_client
        video.image_client = image_client
        voice = object.__new__(VideoEditor)
        voice.client = SimpleNamespace(audio=SimpleNamespace(
            speech=SimpleNamespace(create=AsyncMock())))
        character = object.__new__(CharacterVideoGenerator)
        character.client = video_client
        enricher = object.__new__(ContentEnricher)
        enricher.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock())))
        enricher.search_api_key = "test-key"
        enricher.logger = Mock()

        with patch.object(settings, "paid_production_enabled", False):
            with self.assertRaisesRegex(RuntimeError, "PAID_PRODUCTION_ENABLED"):
                video._run_image_generation("image-model", SimpleNamespace(
                    visual_description="scene"), "unused.png")
            with self.assertRaisesRegex(RuntimeError, "PAID_PRODUCTION_ENABLED"):
                video._retry_veo_call("video-model", "prompt", "unused.mp4", "fallback")
            with self.assertRaisesRegex(RuntimeError, "PAID_PRODUCTION_ENABLED"):
                character._run_veo_generation("video-model", "prompt", object(), "unused.mp4", 6)
            with self.assertRaisesRegex(RuntimeError, "PAID_PRODUCTION_ENABLED"):
                asyncio.run(voice._generate_tts("문장", 0, "nova"))
            with self.assertRaisesRegex(RuntimeError, "PAID_PRODUCTION_ENABLED"):
                asyncio.run(enricher._generate_search_query("topic", "message", []))
            with patch("shorts_maker.planner.content_enricher.requests.get") as search:
                self.assertEqual(asyncio.run(enricher._search_web_brave("query")), [])
                search.assert_not_called()

        image_client.models.generate_content.assert_not_called()
        video_client.models.generate_videos.assert_not_called()
        voice.client.audio.speech.create.assert_not_awaited()
        enricher.client.chat.completions.create.assert_not_awaited()

        character.logger = Mock()
        video_client.models.generate_videos.side_effect = RuntimeError("500 provider error")
        self.assertFalse(character._run_veo_generation(
            settings.veo_model_id, "prompt", object(), "unused.mp4", 6))
        video_client.models.generate_videos.assert_called_once()

    def test_character_video_checks_cost_before_request_and_stays_silent(self):
        character = object.__new__(CharacterVideoGenerator)
        operation = SimpleNamespace(done=False)
        character.client = SimpleNamespace(
            models=SimpleNamespace(generate_videos=Mock(return_value=operation)),
            operations=SimpleNamespace(get=Mock(return_value=operation)),
        )
        character.logger = Mock()
        with patch.object(settings, "max_visual_cost_usd", 0.1):
            with self.assertRaisesRegex(ValueError, "상한"):
                character._run_veo_generation(
                    settings.veo_model_id, "prompt", object(), "unused.mp4", 8)
        with self.assertRaisesRegex(ValueError, "생성 길이"):
            character._run_veo_generation(
                settings.veo_model_id, "prompt", object(), "unused.mp4", 0)
        with self.assertRaisesRegex(ValueError, "비용을 알 수 없는"):
            character._run_veo_generation(
                "unknown-model", "prompt", object(), "unused.mp4", 6)
        character.client.models.generate_videos.assert_not_called()
        with patch("shorts_maker.utils.character_video_generator.time.sleep"):
            self.assertFalse(character._run_veo_generation(
                settings.veo_model_id, "prompt", object(), "unused.mp4", 6))
        config = character.client.models.generate_videos.call_args.kwargs["config"]
        self.assertIs(config["generate_audio"], False)
        self.assertEqual(config["resolution"], "720p")

    def test_local_editor_needs_no_openai_key_until_tts(self):
        with patch.object(settings, "openai_api_key", ""), patch(
            "shorts_maker.editor.video_editor.AsyncOpenAI"
        ) as client_class:
            editor = VideoEditor(bgm_volume=0)
            self.assertIsNone(editor.preflight_music(sample_script()))
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY is required"):
                asyncio.run(editor._generate_tts("확인", 0, "nova"))
            client_class.assert_not_called()

    def test_tts_retries_only_transient_failure_and_keeps_voice(self):
        request = httpx.Request("POST", "https://api.openai.com/v1/audio/speech")
        with patch.object(settings, "openai_api_key", "test-key"), patch(
            "shorts_maker.editor.video_editor.AsyncOpenAI"
        ) as client_class:
            editor = VideoEditor(bgm_volume=0)
            client_class.assert_not_called()
            client_class.return_value = SimpleNamespace(
                audio=SimpleNamespace(speech=SimpleNamespace(create=AsyncMock(
                    return_value=SimpleNamespace(stream_to_file=Mock())
                )))
            )
            with tempfile.TemporaryDirectory() as directory, patch.object(settings, "temp_dir", Path(directory)):
                asyncio.run(editor._generate_tts("확인", 0, "nova"))
            client_class.assert_called_once_with(api_key="test-key", max_retries=0)

        editor = object.__new__(VideoEditor)
        editor.logger = Mock()
        editor._temp_files = []
        response = SimpleNamespace(stream_to_file=Mock())
        create = AsyncMock(side_effect=[APIConnectionError(request=request), response])
        editor.client = SimpleNamespace(audio=SimpleNamespace(speech=SimpleNamespace(create=create)))
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "temp_dir", Path(directory)):
            with patch("shorts_maker.editor.video_editor.asyncio.sleep", new_callable=AsyncMock) as sleep:
                asyncio.run(editor._generate_tts("확인", 0, "nova"))
            self.assertEqual(create.await_count, 2)
            sleep.assert_awaited_once_with(2)
            self.assertEqual(create.await_args.kwargs["voice"], "nova")

            for error in (
                BadRequestError("bad request", response=httpx.Response(400, request=request), body=None),
                RateLimitError("quota", response=httpx.Response(429, request=request), body=None),
            ):
                create.reset_mock()
                create.side_effect = error
                with patch("shorts_maker.editor.video_editor.asyncio.sleep", new_callable=AsyncMock) as sleep:
                    with self.assertRaises(type(error)):
                        asyncio.run(editor._generate_tts("확인", 1, "nova"))
                create.assert_awaited_once()
                sleep.assert_not_awaited()

            create.reset_mock()
            create.side_effect = APIConnectionError(request=request)
            with patch("shorts_maker.editor.video_editor.asyncio.sleep", new_callable=AsyncMock) as sleep:
                with self.assertRaises(APIConnectionError):
                    asyncio.run(editor._generate_tts("확인", 2, "nova"))
            self.assertEqual(create.await_count, 2)
            sleep.assert_awaited_once_with(2)

    def test_music_requires_matching_documented_track_before_paid_work(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "bgm_dir", Path(directory)):
            track = Path(directory) / "calm_review.mp3"
            track.write_bytes(b"local music sample")
            manager = BGMManager()
            self.assertIsNone(manager.get_bgm_path("calm"))
            record = Path(f"{track}.license.json")
            record.write_text(json.dumps({
                "title": "Review track", "artist": "Example artist",
                "source_url": "https://example.com/music", "license": "No attribution required",
                "attribution_required": False,
                "sha256": hashlib.sha256(track.read_bytes()).hexdigest(),
            }), encoding="utf-8")
            self.assertEqual(manager.get_bgm_path("calm"), str(track))
            self.assertEqual(manager.get_track_path("calm_review.mp3"), str(track))
            self.assertEqual(manager.list_documented_tracks(), {
                "calm_review.mp3": "Review track — Example artist",
            })
            self.assertIsNone(manager.get_track_path("../calm_review.mp3"))
            self.assertIsNone(manager.get_track_path("other.mp3"))
            editor = object.__new__(VideoEditor)
            editor.bgm_manager = manager
            editor.bgm_mood = "auto"
            editor.bgm_volume = 0.4
            self.assertEqual(editor.preflight_music(sample_script()), str(track))
            editor.bgm_mood = "calm"
            track.write_bytes(b"replaced music")
            self.assertIsNone(manager.get_bgm_path("calm"))
            self.assertIsNone(manager.get_track_path("calm_review.mp3"))
            self.assertEqual(manager.list_documented_tracks(), {})
            with self.assertRaisesRegex(ValueError, "사용 권한이 기록된 BGM"):
                editor.preflight_music(sample_script())
            editor.bgm_volume = 0
            self.assertIsNone(editor.preflight_music(sample_script()))

        service = ProductionService()
        service._editor = fake_editor("unused.mp4")
        service._editor.preflight_music = Mock(side_effect=ValueError("documented BGM missing"))
        service._generator = SimpleNamespace(generate_scene_clip=AsyncMock())
        result = asyncio.run(service.produce_video(sample_script()))
        self.assertFalse(result.success)
        self.assertIn("documented BGM missing", result.error)
        service._editor.prepare_narration.assert_not_awaited()
        service._generator.generate_scene_clip.assert_not_awaited()

        planning = ProductionService(editor_options={"bgm_mood": "calm"})
        planning._editor = SimpleNamespace(preflight_music=Mock(side_effect=ValueError("music missing")))
        planning._planner = SimpleNamespace(plan_content=AsyncMock())
        self.assertEqual(asyncio.run(planning.generate_script()), (None, None))
        planning._planner.plan_content.assert_not_awaited()

        exact_track = ProductionService(editor_options={"bgm_track": "missing.mp3"})
        exact_track._editor = SimpleNamespace(preflight_music=Mock(side_effect=ValueError("exact music missing")))
        exact_track._planner = SimpleNamespace(plan_content=AsyncMock())
        self.assertEqual(asyncio.run(exact_track.generate_script()), (None, None))
        exact_track._planner.plan_content.assert_not_awaited()

        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "bgm_dir", Path(directory)):
            track = Path(directory) / "candidate_review.mp3"
            track.write_bytes(b"documented automatic music")
            record = Path(f"{track}.license.json")
            record.write_text(json.dumps({
                "title": "Review", "artist": "Test artist",
                "source_url": "https://example.com/music", "license": "No attribution required",
                "attribution_required": False,
                "sha256": hashlib.sha256(track.read_bytes()).hexdigest(),
            }), encoding="utf-8")
            automatic_mood = ProductionService(editor_options={"bgm_mood": "auto"})
            automatic_mood._planner = SimpleNamespace(plan_content=AsyncMock())
            self.assertEqual(asyncio.run(automatic_mood.generate_script()), (None, None))
            automatic_mood._planner.plan_content.assert_not_awaited()

            new_track = Path(directory) / "futuristic_review.mp3"
            track.rename(new_track)
            record.rename(Path(f"{new_track}.license.json"))
            track = new_track
            script = sample_script()
            script.mood = "sci-fi"
            automatic_mood._planner.plan_content.return_value = (script, None)
            self.assertEqual(asyncio.run(automatic_mood.generate_script())[0].mood, "sci-fi")
            self.assertEqual(automatic_mood._planner.allowed_moods, ["sci-fi"])
            self.assertFalse(automatic_mood._planner.music_brief_only)

            exact_track = ProductionService(editor_options={"bgm_track": track.name})
            exact_track._editor = SimpleNamespace(preflight_music=Mock(return_value=str(track)))
            exact_track._planner = SimpleNamespace(plan_content=AsyncMock(return_value=(script, None)))
            self.assertEqual(asyncio.run(exact_track.generate_script())[0].mood, "sci-fi")
            self.assertEqual(exact_track._planner.allowed_moods, list(ScriptPlanner.SUPPORTED_MOODS))

            muted_planning = ProductionService(editor_options={"bgm_volume": 0.0})
            muted_planning._planner = SimpleNamespace(plan_content=AsyncMock(return_value=(script, None)))
            with patch('shorts_maker.services.production_service.BGMManager',
                       side_effect=AssertionError('Planning should not read the music catalog')):
                self.assertEqual(asyncio.run(muted_planning.generate_script())[0], script)
            self.assertTrue(muted_planning._planner.music_brief_only)
            self.assertIn('emotional', muted_planning._planner.allowed_moods)

    def test_sci_fi_music_prefers_documented_futuristic_track(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "bgm_dir", Path(directory)):
            for mood in ("mysterious", "futuristic"):
                track = Path(directory) / f"{mood}_sample.mp3"
                track.write_bytes(mood.encode())
                Path(f"{track}.license.json").write_text(json.dumps({
                    "title": mood, "artist": "Test artist",
                    "source_url": "https://example.com/music",
                    "license": "No attribution required", "attribution_required": False,
                    "sha256": hashlib.sha256(track.read_bytes()).hexdigest(),
                }), encoding="utf-8")
            self.assertEqual(
                BGMManager().get_bgm_path("sci-fi"),
                str(Path(directory) / "futuristic_sample.mp3"),
            )

    def test_youtube_refresh_failure_preserves_saved_token(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token.json"
            saved_token = json.dumps({"scopes": ["https://www.googleapis.com/auth/youtube.upload"]})
            token.write_text(saved_token, encoding="utf-8")
            secrets = Path(directory) / "client_secrets.json"
            secrets.write_text("{}", encoding="utf-8")
            uploader = object.__new__(YouTubeUploader)
            uploader.token_file = str(token)
            uploader.client_secrets_file = str(secrets)
            uploader.scopes = ["https://www.googleapis.com/auth/youtube.upload"]
            uploader.logger = Mock()
            credentials = SimpleNamespace(
                valid=False, expired=True, refresh_token="saved",
                scopes=uploader.scopes, granted_scopes=None,
                refresh=Mock(side_effect=OSError("offline")),
            )
            with patch("shorts_maker.uploader.youtube_uploader.Credentials.from_authorized_user_info", return_value=credentials):
                with patch("shorts_maker.uploader.youtube_uploader.InstalledAppFlow.from_client_secrets_file") as login:
                    login.return_value.run_local_server.side_effect = OSError("offline")
                    with self.assertRaisesRegex(OSError, "offline"):
                        uploader.get_authenticated_service()
            credentials.refresh.assert_called_once()
            self.assertEqual(token.read_text(encoding="utf-8"), saved_token)
            login.assert_called_once()

    def test_noninteractive_upload_auth_does_not_launch_login(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token.json"
            saved_token = json.dumps({"scopes": ["https://www.googleapis.com/auth/youtube.upload"]})
            token.write_text(saved_token, encoding="utf-8")
            uploader = object.__new__(YouTubeUploader)
            uploader.token_file = str(token)
            uploader.client_secrets_file = str(Path(directory) / "client_secrets.json")
            uploader.scopes = ["https://www.googleapis.com/auth/youtube.upload"]
            uploader.logger = Mock()
            credentials = SimpleNamespace(
                valid=False, expired=True, refresh_token="saved",
                scopes=uploader.scopes, granted_scopes=None,
                refresh=Mock(side_effect=OSError("invalid_grant")),
            )
            with patch("shorts_maker.uploader.youtube_uploader.Credentials.from_authorized_user_info",
                       return_value=credentials), patch(
                "shorts_maker.uploader.youtube_uploader.InstalledAppFlow.from_client_secrets_file",
            ) as login:
                with self.assertRaisesRegex(RuntimeError, "YOUTUBE_AUTH_REQUIRED"):
                    uploader.get_authenticated_service(interactive=False)
            login.assert_not_called()
            credentials.refresh.assert_called_once()
            self.assertEqual(token.read_text(encoding="utf-8"), saved_token)

    def test_upload_auth_failure_occurs_before_media_request(self):
        uploader = object.__new__(YouTubeUploader)
        uploader.logger = Mock()
        uploader.get_authenticated_service = Mock(side_effect=OSError("offline"))
        with patch("shorts_maker.uploader.youtube_uploader.MediaFileUpload") as media:
            with self.assertRaisesRegex(YouTubeAuthRequired, "YOUTUBE_AUTH_REQUIRED"):
                uploader._upload_sync("unused.mp4", {"contains_synthetic_media": True})
        media.assert_not_called()

    def test_youtube_upload_sends_private_synthetic_disclosure(self):
        uploader = object.__new__(YouTubeUploader)
        uploader.logger = Mock()
        youtube = Mock()
        youtube.videos.return_value.insert.return_value.next_chunk.return_value = (None, {"id": "video-id"})
        uploader.get_authenticated_service = Mock(return_value=youtube)
        with patch("shorts_maker.uploader.youtube_uploader.MediaFileUpload"):
            for metadata, expected in (
                ({"title": "Generated"}, True),
                ({"title": "Documentary", "contains_synthetic_media": False}, False),
            ):
                self.assertEqual(uploader._upload_sync("review.mp4", metadata), "video-id")
                body = youtube.videos.return_value.insert.call_args.kwargs["body"]
                self.assertEqual(body["status"]["privacyStatus"], "private")
                self.assertIs(body["status"]["containsSyntheticMedia"], expected)
                self.assertEqual(body["snippet"]["defaultLanguage"], "ko")
            uploader.get_authenticated_service.reset_mock()
            self.assertIsNone(uploader._upload_sync("review.mp4", {"contains_synthetic_media": "no"}))
            uploader.get_authenticated_service.assert_not_called()

    def test_rendered_audio_is_normalized_without_reencoding_video(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "quiet.mp4"
            audio = AudioClip(lambda t: 0.02 * np.sin(2 * np.pi * 220 * t), duration=3, fps=8000)
            video = ColorClip((108, 192), color=(60, 90, 120), duration=3).with_audio(audio)
            try:
                video.write_videofile(str(output), fps=4, codec="libx264", audio_codec="aac", logger=None)
            finally:
                video.close()
                audio.close()

            with VideoFileClip(str(output)) as rendered:
                before = np.sqrt(np.mean(rendered.audio.to_soundarray(fps=8000) ** 2))
            VideoEditor._normalize_output_audio(str(output))
            with VideoFileClip(str(output)) as normalized:
                after = np.sqrt(np.mean(normalized.audio.to_soundarray(fps=8000) ** 2))
                self.assertAlmostEqual(normalized.duration, 3, delta=0.1)
                self.assertEqual((normalized.w, normalized.h), (108, 192))
            self.assertGreater(after, before * 5)
            self.assertLess(after, 0.7)
            self.assertFalse((Path(directory) / "quiet.normalized.mp4").exists())

    def test_quiet_narration_is_normalized_before_music_without_changing_source(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "temp_dir", Path(directory)):
            source = Path(directory) / "quiet.wav"
            audio = AudioClip(lambda t: 0.01 * np.sin(2 * np.pi * 220 * t), duration=2, fps=8000)
            try:
                audio.write_audiofile(str(source), fps=8000, logger=None)
            finally:
                audio.close()
            original = source.read_bytes()
            editor = VideoEditor(bgm_volume=0)
            normalized_path = editor._normalize_narration_audio(str(source))
            with AudioFileClip(str(source)) as before, AudioFileClip(normalized_path) as after:
                self.assertGreater(after.max_volume(), before.max_volume() * 4)
                self.assertAlmostEqual(after.duration, before.duration, delta=0.05)
            self.assertEqual(source.read_bytes(), original)
            editor.cleanup_temp_files()
            self.assertFalse(Path(normalized_path).exists())

    def test_music_tracks_start_at_comparable_levels_without_changing_sources(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "temp_dir", Path(directory)):
            editor = VideoEditor(bgm_volume=0.2)
            output_levels = []
            for amplitude in (0.02, 0.2):
                source = Path(directory) / f"music_{amplitude}.wav"
                audio = AudioClip(lambda t: amplitude * np.sin(2 * np.pi * 220 * t), duration=3, fps=8000)
                try:
                    audio.write_audiofile(str(source), fps=8000, logger=None)
                finally:
                    audio.close()
                original = source.read_bytes()
                normalized = editor._normalize_bgm_audio(str(source))
                with AudioFileClip(normalized) as clip:
                    output_levels.append(np.sqrt(np.mean(clip.to_soundarray() ** 2)))
                self.assertEqual(source.read_bytes(), original)
            self.assertLess(max(output_levels) / min(output_levels), 1.3)
            paths = list(editor._temp_files)
            editor.cleanup_temp_files()
            self.assertTrue(all(not Path(path).exists() for path in paths))

    def test_short_video_holds_final_frame_without_retiming_reveal(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "scene.mp4"
            first = ColorClip((8, 16), color=(255, 0, 0), duration=0.5)
            second = ColorClip((8, 16), color=(0, 0, 255), duration=0.5)
            clip = concatenate_videoclips([first, second])
            try:
                clip.write_videofile(str(source), fps=12, codec="libx264", audio=False, logger=None)
            finally:
                clip.close()
                first.close()
                second.close()
            extended = VideoEditor(bgm_volume=0)._create_visual_clip(str(source), 1.5)
            try:
                self.assertAlmostEqual(extended.duration, 1.5, delta=0.02)
                self.assertGreater(extended.get_frame(0.65)[900, 500, 2], 200)
                self.assertGreater(extended.get_frame(1.1)[900, 500, 2], 200)
            finally:
                extended.close()

    def test_veo_prompt_version_only_invalidates_video_cache(self):
        service = object.__new__(ProductionService)
        service.character_overlay_config = None
        service.mode = "hybrid"
        scene = sample_script().scenes[0]
        image_key = service._scene_cache_dir(scene, "image")
        video_key = service._scene_cache_dir(scene, "video")

        with patch("shorts_maker.services.production_service.VIDEO_PROMPT_VERSION", 999):
            self.assertEqual(service._scene_cache_dir(scene, "image"), image_key)
            self.assertNotEqual(service._scene_cache_dir(scene, "video"), video_key)

    def test_pair_budget_stops_before_paid_narration(self):
        script = sample_script()
        script.scenes[0].visual_mode = "video"
        script.scenes[1].visual_mode = "image"
        image, hybrid = estimate_pair(script)
        self.assertAlmostEqual(image + hybrid, 0.102)
        with patch("scripts.paired_review.VideoEditor") as editor:
            with self.assertRaisesRegex(ValueError, "비교 실험 상한"):
                asyncio.run(render_pair(script, budget_usd=0.05))
        editor.assert_not_called()

    def test_pair_requires_reviewed_raw_video_before_paid_narration(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, 'clips_dir', Path(directory) / 'clips',
        ), patch.object(settings, 'output_dir', Path(directory) / 'outputs'), patch.object(
            settings, 'paid_production_enabled', True,
        ), patch('scripts.paired_review.VideoEditor') as narrator:
            with self.assertRaisesRegex(ValueError, 'FIRST_FRAME_REVIEW_REQUIRED'):
                asyncio.run(render_pair(sample_script(), budget_usd=1.25))
            narrator.assert_not_called()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_zero_paid_round_blocks_api_work_but_allows_complete_local_edit(self, _check):
        with patch.object(settings, "paid_production_enabled", False):
            planning = ProductionService(editor_options={"bgm_volume": 0})
            planning._planner = SimpleNamespace(plan_content=AsyncMock())
            self.assertEqual(asyncio.run(planning.generate_script()), (None, None))
            planning._planner.plan_content.assert_not_awaited()
            full = asyncio.run(planning.full_pipeline())
            self.assertFalse(full.success)
            self.assertIn("PAID_PRODUCTION_ENABLED", full.error)
            planning._planner.plan_content.assert_not_awaited()

            context = SimpleNamespace(attempt_count=0, max_attempts=2, source_item={})
            planning._planner.regenerate = AsyncMock()
            self.assertIsNone(asyncio.run(planning.regenerate_script(context, "revise")))
            self.assertEqual(context.attempt_count, 0)
            planning._planner.regenerate.assert_not_awaited()

            paid_video = ProductionService(mode="image", editor_options={"bgm_volume": 0})
            paid_video._editor = fake_editor("unused.mp4")
            paid_video._generator = SimpleNamespace(generate_scene_clip=AsyncMock())
            result = asyncio.run(paid_video.produce_video(sample_script()))
            self.assertFalse(result.success)
            self.assertIn("PAID_PRODUCTION_ENABLED", result.error)
            paid_video._editor.prepare_narration.assert_not_awaited()
            paid_video._generator.generate_scene_clip.assert_not_awaited()

            with tempfile.TemporaryDirectory() as directory:
                clip = Path(directory) / "scene.mp4"
                output = Path(directory) / "review.mp4"
                clip.touch()
                output.touch()
                script = sample_script()
                script.scenes = script.scenes[:1]
                local = ProductionService(mode="video", editor_options={"bgm_volume": 0})
                local._valid_clip = Mock(return_value=True)  # This wiring fixture has no encoded video bytes.
                local._editor = fake_editor(output)
                local._editor.validate_narration = Mock()
                result = asyncio.run(local.produce_video(
                    script, manual_clip_paths={1: str(clip)},
                    prepared_audio_paths=["prepared.wav"],
                ))
                self.assertTrue(result.success)
                report = json.loads(Path(result.report_path).read_text())
                self.assertEqual(report['prepared_audio_paths'], ['prepared.wav'])
                local._editor.prepare_narration.assert_not_awaited()

            with patch("scripts.paired_review.VideoEditor") as narrator:
                with self.assertRaisesRegex(ValueError, "PAID_PRODUCTION_ENABLED"):
                    asyncio.run(render_pair(sample_script(), budget_usd=2.0))
            narrator.assert_not_called()

    @patch("shorts_maker.services.production_service.check_video_quality")
    @patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock)
    def test_retry_only_generates_missing_scene(self, _sleep, _check):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "clips_dir", Path(directory)):
            source1, source2, output = (Path(directory) / name for name in ("one.png", "two.png", "out.mp4"))
            Image.new("RGB", (4, 8), "red").save(source1)
            Image.new("RGB", (4, 8), "blue").save(source2)
            output.touch()
            script = sample_script()
            first = ProductionService()
            first._editor = fake_editor(output)
            first._generator = SimpleNamespace(generate_scene_clip=AsyncMock(
                side_effect=[str(source1), RuntimeError("API failed")]
            ))

            failed = asyncio.run(first.produce_video(script))
            self.assertFalse(failed.success)
            self.assertEqual(len(failed.clips), 1)
            self.assertTrue(Path(failed.clips[0]).is_file())

            retry = ProductionService()
            retry._editor = fake_editor(output)
            retry._generator = SimpleNamespace(generate_scene_clip=AsyncMock(return_value=str(source2)))
            script.scenes[0].script_text = "Narration revised without changing the visual"
            result = asyncio.run(retry.produce_video(script))

            self.assertTrue(result.success)
            self.assertTrue(result.ready_for_upload)
            retry._generator.generate_scene_clip.assert_awaited_once_with(
                script.scenes[1], source_url=script.source_url,
            )
            self.assertEqual(Path(result.clips[0]).read_bytes(), source1.read_bytes())
            self.assertEqual(Path(result.clips[1]).read_bytes(), source2.read_bytes())
            self.assertEqual(retry._editor.compose_video.await_args.kwargs["audio_paths"], ["one.mp3", "two.mp3"])

    def test_corrupt_cached_scene_is_regenerated(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            cached = cache / "clip.png"
            cached.write_bytes(b"corrupt")
            self.assertIsNone(ProductionService._cached_clip(cache, "image"))

    def test_raw_veo_cost_cap_blocks_paid_calls_and_tts(self):
        service = ProductionService(mode="hybrid")
        service._editor = fake_editor("unused.mp4")
        service._generator = SimpleNamespace(generate_scene_clip=AsyncMock())
        with patch.object(settings, "max_visual_cost_usd", 0.10), patch(
            "shorts_maker.services.production_service.verified_first_frame",
            return_value=("reviewed.png", "frame-hash"),
        ):
            with self.assertRaisesRegex(ValueError, "VISUAL_COST_CAP_EXCEEDED"):
                asyncio.run(service.generate_review_clip(sample_script(), 0))
        service._editor.prepare_narration.assert_not_awaited()
        service._generator.generate_scene_clip.assert_not_awaited()

    def test_full_video_pipeline_rejects_impossible_round_before_paid_planning(self):
        service = ProductionService(mode="video")
        service.generate_script = AsyncMock()
        with patch.object(settings, "veo_model_id", "veo-3.1-fast-generate-001"), patch.object(
            settings, "veo_duration_seconds", 8,
        ), patch.object(settings, "max_visual_cost_usd", 1.0):
            result = asyncio.run(service.full_pipeline())
        self.assertFalse(result.success)
        self.assertIn("VISUAL_COST_CAP_EXCEEDED", result.error)
        self.assertIn("$3.200", result.error)
        service.generate_script.assert_not_awaited()

    def test_full_hybrid_pipeline_checks_two_video_shots_before_paid_planning(self):
        service = ProductionService(mode="hybrid")
        service.generate_script = AsyncMock()
        with patch.object(settings, "veo_model_id", "veo-3.1-fast-generate-001"), patch.object(
            settings, "hybrid_veo_duration_seconds", 6,
        ), patch.object(settings, "max_visual_cost_usd", 0.5):
            result = asyncio.run(service.full_pipeline())
        self.assertFalse(result.success)
        self.assertIn("VISUAL_COST_CAP_EXCEEDED", result.error)
        self.assertIn("$1.062", result.error)
        service.generate_script.assert_not_awaited()

    def test_full_hybrid_pipeline_checks_monthly_room_for_two_video_shots_and_images(self):
        service = ProductionService(mode="hybrid", max_veo_attempts=2)
        service.generate_script = AsyncMock(return_value=(None, None))
        with patch.object(settings, "veo_model_id", "veo-3.1-fast-generate-001"), patch.object(
            settings, "hybrid_veo_duration_seconds", 6,
        ), patch.object(settings, "max_visual_cost_usd", 2.1), patch(
            "shorts_maker.services.production_service.check_google_budget",
        ) as check:
            asyncio.run(service.full_pipeline())
        check.assert_called_once_with(2.022, 7)

    def test_full_video_pipeline_checks_monthly_room_before_paid_planning(self):
        service = ProductionService(mode="video")
        service.generate_script = AsyncMock()
        with patch.object(settings, "veo_model_id", "veo-3.1-fast-generate-001"), patch.object(
            settings, "veo_duration_seconds", 8,
        ), patch.object(settings, "max_visual_cost_usd", 4.0), patch(
            "shorts_maker.services.production_service.check_google_budget",
            side_effect=RuntimeError("GOOGLE_BUDGET_EXCEEDED: monthly room"),
        ) as check:
            result = asyncio.run(service.full_pipeline())
        self.assertEqual(result.error, "GOOGLE_BUDGET_EXCEEDED: monthly room")
        check.assert_called_once_with(3.2, 5)
        service.generate_script.assert_not_awaited()

    def test_monthly_google_budget_blocks_before_tts(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ProductionService(mode="image")
            service._editor = fake_editor("unused.mp4")
            service._generator = SimpleNamespace(generate_scene_clip=AsyncMock())
            with patch.object(settings, "google_monthly_budget_krw", 1000), patch.object(
                settings, "google_budget_month", "2026-10"
            ), patch.object(settings, "google_budget_opening_krw", 1000), patch.object(
                settings, "google_usd_krw_rate", 2000
            ), patch.object(settings, "output_dir", Path(directory)), patch.object(
                settings, "clips_dir", Path(directory) / "clips"
            ), patch("shorts_maker.services.google_budget._period", return_value="2026-10"):
                result = asyncio.run(service.produce_video(sample_script()))
            self.assertFalse(result.success)
            self.assertIn("GOOGLE_BUDGET_EXCEEDED", result.error)
            service._editor.prepare_narration.assert_not_awaited()
            service._generator.generate_scene_clip.assert_not_awaited()

    def test_veo_retry_reserve_blocks_before_paid_work(self):
        self.assertEqual(ProductionService(mode="hybrid").max_veo_attempts, 1)
        with self.assertRaisesRegex(ValueError, "max_veo_attempts"):
            ProductionService(mode="hybrid", max_veo_attempts=0)
        service = ProductionService(mode="hybrid", max_veo_attempts=2)
        service._editor = fake_editor("unused.mp4")
        service._generator = SimpleNamespace(generate_scene_clip=AsyncMock())
        with patch.object(settings, "max_visual_cost_usd", 0.90), patch(
            "shorts_maker.services.production_service.verified_first_frame",
            return_value=("reviewed.png", "frame-hash"),
        ):
            with self.assertRaisesRegex(ValueError, "자동 재시도 없이 1회"):
                asyncio.run(service.generate_review_clip(sample_script(), 0))
        service._editor.prepare_narration.assert_not_awaited()
        service._generator.generate_scene_clip.assert_not_awaited()

    @patch("shorts_maker.services.production_service.check_video_quality")
    @patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock)
    def test_hybrid_reuses_reviewed_video_hook_and_generates_image_remainder(self, _sleep, _check):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "clips_dir", Path(directory)):
            output = Path(directory) / "output.mp4"
            output.touch()
            script = sample_script()
            script.supporting_source_urls = ["https://example.com/context"]
            script.music_direction = "조용한 호기심, 강한 드럼은 피함"
            service = ProductionService(mode="hybrid")
            service._editor = fake_editor(output)
            service._editor.selected_bgm_path = "/tmp/documented.mp3"
            service._editor.bgm_volume = 0.35
            service._generator = SimpleNamespace(generate_scene_clip=AsyncMock(return_value=str(output)))
            with patch.object(ProductionService, "_save_clip", side_effect=lambda _dir, _mode, path: path), patch(
                "shorts_maker.services.production_service.verified_first_frame",
                return_value=("reviewed.png", "frame-hash"),
            ), patch.object(ProductionService, "_cached_clip", side_effect=lambda _dir, mode: str(output) if mode == 'video' else None), patch(
                "shorts_maker.services.production_service.verified_raw_clip", return_value="raw-hash",
            ):
                result = asyncio.run(service.produce_video(script))
            self.assertTrue(result.success)
            self.assertEqual(result.generated_scenes, 1)
            self.assertEqual(result.reused_scenes, 1)
            self.assertAlmostEqual(result.estimated_visual_cost_usd, 0.034)
            calls = service._generator.generate_scene_clip.await_args_list
            self.assertEqual([call.kwargs["mode_override"] for call in calls], ["image"])
            self.assertEqual([call.kwargs["source_url"] for call in calls], [script.source_url])
            self.assertNotIn("first_frame_path", calls[0].kwargs)
            report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
            self.assertTrue(report["quality_passed"])
            self.assertEqual(report["video_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            self.assertEqual(report["source_url"], script.source_url)
            self.assertEqual(report["script_sha256"], hashlib.sha256(json.dumps(
                script.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
            ).encode("utf-8")).hexdigest())
            self.assertEqual(report["supporting_source_urls"], script.supporting_source_urls)
            self.assertEqual(report["production_mode"], "hybrid")
            self.assertEqual(report["music_direction"], script.music_direction)
            self.assertEqual(report["bgm_track"], "documented.mp3")
            self.assertEqual(report["bgm_volume"], 0.35)
            self.assertEqual(report["bgm_source_target_lufs"], -14)
            self.assertTrue(report["paired_comparison_eligible"])
            self.assertEqual([scene["visual_mode"] for scene in report["scenes"]], ["video", "image"])
            self.assertEqual([scene["source"] for scene in report["scenes"]], ["cache", "generated"])
            self.assertEqual(report["scenes"][0]["raw_clip_sha256"], "raw-hash")
            self.assertAlmostEqual(report["estimated_visual_output_cost_usd"], 0.034)

    @patch("shorts_maker.services.production_service.check_video_quality")
    @patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock)
    def test_parallel_retry_keeps_successful_scene(self, _sleep, _check):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "clips_dir", Path(directory)):
            source = Path(directory) / "first.png"
            output = Path(directory) / "output.mp4"
            Image.new("RGB", (4, 8), "red").save(source)
            output.touch()
            script = sample_script()

            async def generate(scene, **_kwargs):
                if scene.scene_number == 2:
                    raise RuntimeError("API failed")
                return str(source)

            first = ProductionService(parallel_clips=True)
            first._editor = fake_editor(output)
            first._generator = SimpleNamespace(generate_scene_clip=AsyncMock(side_effect=generate))
            failed = asyncio.run(first.produce_video(script))
            self.assertFalse(failed.success)
            self.assertEqual(len(failed.clips), 1)

            second = ProductionService(parallel_clips=True)
            second._editor = fake_editor(output)
            second._generator = SimpleNamespace(generate_scene_clip=AsyncMock(return_value=str(source)))
            result = asyncio.run(second.produce_video(script))
            self.assertTrue(result.success)
            second._generator.generate_scene_clip.assert_awaited_once_with(
                script.scenes[1], source_url=script.source_url,
            )

    def test_narration_failure_stops_before_paid_visual_generation(self):
        service = ProductionService()
        service._editor = fake_editor("unused.mp4")
        service._editor.prepare_narration.side_effect = ValueError("내레이션이 너무 깁니다")
        service._generator = SimpleNamespace(generate_scene_clip=AsyncMock())

        result = asyncio.run(service.produce_video(sample_script()))

        self.assertFalse(result.success)
        self.assertIn("내레이션", result.error)
        service._generator.generate_scene_clip.assert_not_awaited()

    @patch("shorts_maker.services.production_service.check_video_quality", side_effect=ValueError("무음"))
    @patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock)
    def test_failed_quality_keeps_preview_without_upload_readiness(self, _sleep, _check):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "clips_dir", Path(directory)):
            source = Path(directory) / "scene.png"
            output = Path(directory) / "output.mp4"
            Image.new("RGB", (4, 8), "red").save(source)
            output.touch()
            service = ProductionService()
            service._editor = fake_editor(output)
            service._generator = SimpleNamespace(generate_scene_clip=AsyncMock(return_value=str(source)))

            result = asyncio.run(service.produce_video(sample_script()))

            self.assertFalse(result.success)
            self.assertFalse(result.ready_for_upload)
            self.assertEqual(result.video_path, str(output))
            self.assertAlmostEqual(result.estimated_visual_cost_usd, 0.068)
            report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
            self.assertFalse(report["quality_passed"])
            self.assertEqual(report["quality_error"], "무음")
            self.assertIsNone(report["youtube_id"])

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_upload_records_video_id_in_existing_report(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "scene.mp4"
            output = Path(directory) / "output.mp4"
            clip.touch()
            output.touch()
            service = ProductionService(mode="video")
            service._valid_clip = Mock(return_value=True)  # This wiring fixture has no encoded video bytes.
            service._editor = fake_editor(output)
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))
            script = sample_script()
            script.scenes = script.scenes[:1]
            produced = asyncio.run(service.produce_video(script, manual_clip_paths={1: str(clip)}))
            output.write_bytes(b"changed before upload")
            changed_before = asyncio.run(service.upload_to_youtube(str(output), {"title": script.title}))
            self.assertFalse(changed_before.success)
            service._uploader.upload.assert_not_awaited()
            output.write_bytes(b"")
            metadata = {"title": script.title, "description": "출처: https://example.com",
                        "tags": ["Shorts", "자료"], "contains_synthetic_media": False}
            uploaded = asyncio.run(service.upload_to_youtube(str(output), metadata))
            repeated = asyncio.run(service.upload_to_youtube(str(output), {"title": "changed"}))

            self.assertTrue(produced.success)
            self.assertTrue(uploaded.success)
            self.assertTrue(repeated.success)
            self.assertEqual(repeated.youtube_id, "video-id")
            service._uploader.upload.assert_awaited_once()
            report = json.loads(Path(produced.report_path).read_text(encoding="utf-8"))
            self.assertEqual(report["scenes"][0]["source"], "manual")
            self.assertFalse(report["paired_comparison_eligible"])
            self.assertEqual(report["estimated_visual_output_cost_usd"], 0)
            self.assertEqual(report["youtube_id"], "video-id")
            self.assertIs(report["contains_synthetic_media"], False)
            self.assertEqual(report["youtube_upload_request"],
                             YouTubeUploader.build_upload_body(metadata))
            self.assertIn("uploaded_at_utc", report)
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())

            output.write_bytes(b"different video at the same path")
            changed = asyncio.run(service.upload_to_youtube(str(output), {"title": "changed"}))
            self.assertFalse(changed.success)
            self.assertIn("변경", changed.error)
            service._uploader.upload.assert_awaited_once()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_replaced_cut_cannot_inherit_an_upload_result_or_be_retried(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            report = output.with_suffix(".production.json")
            output.write_bytes(b"reviewed cut")
            original = {"video_path": str(output), "quality_passed": True,
                        "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "youtube_id": None}
            report.write_text(json.dumps(original), encoding="utf-8")
            service = ProductionService()

            async def send(staged_path, _metadata):
                output.write_bytes(b"replaced while request was pending")
                self.assertNotEqual(Path(staged_path), output)
                self.assertEqual(Path(staged_path).read_bytes(), b"reviewed cut")
                report.write_text(json.dumps({
                    **original, "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                }), encoding="utf-8")
                return "video-id"

            service._uploader = SimpleNamespace(upload=AsyncMock(side_effect=send))
            result = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example"}, expected_video_sha256=original["video_sha256"],
            ))
            self.assertFalse(result.success)
            self.assertIsNone(json.loads(report.read_text())["youtube_id"])
            pending = output.with_suffix(".upload-pending.json")
            self.assertEqual(json.loads(pending.read_text())["video_sha256"], original["video_sha256"])
            again = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertFalse(again.success)
            service._uploader.upload.assert_awaited_once()

    def test_delayed_legacy_upload_does_not_overwrite_a_completed_id_or_submit_again(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            report = output.with_suffix(".production.json")
            report.write_text(json.dumps({"video_path": str(output), "quality_passed": True}))
            delayed, first = ProductionService(), ProductionService()
            delayed._uploader = SimpleNamespace(upload=AsyncMock(return_value="duplicate-id"))
            first._uploader = SimpleNamespace(upload=AsyncMock(return_value="first-id"))
            reached, release = threading.Event(), threading.Event()

            def check(_path):
                if not reached.is_set():
                    reached.set()
                    self.assertTrue(release.wait(5))

            async def run():
                wait = asyncio.create_task(delayed.upload_to_youtube(str(output), {"title": "Delayed"}))
                try:
                    self.assertTrue(await asyncio.to_thread(reached.wait, 5))
                    result = await first.upload_to_youtube(str(output), {"title": "First"})
                    self.assertTrue(result.success, result.error)
                finally:
                    release.set()
                return await wait

            with patch("shorts_maker.services.production_service.check_video_quality", side_effect=check):
                asyncio.run(run())
            delayed._uploader.upload.assert_not_awaited()
            self.assertEqual(json.loads(report.read_text())["youtube_id"], "first-id")
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_invalid_upload_metadata_stops_before_claim_or_provider(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            output.with_suffix(".production.json").write_text(json.dumps({
                "video_path": str(output), "quality_passed": True,
                "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "youtube_id": None,
            }), encoding="utf-8")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))

            result = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example", "tags": ["okay", object()]},
            ))

            self.assertFalse(result.success)
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())
            service._uploader.upload.assert_not_awaited()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_upload_requires_recorded_source_in_description(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            report_path = output.with_suffix(".production.json")
            report_path.write_text(json.dumps({
                "video_path": str(output), "quality_passed": True,
                "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "source_url": "https://example.com/article",
                "supporting_source_urls": ["https://example.com/earlier"],
                "youtube_id": None,
            }), encoding="utf-8")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))

            missing = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example", "description": "요약만 있음"},
            ))
            self.assertFalse(missing.success)
            self.assertIn("출처 URL", missing.error)
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())
            service._uploader.upload.assert_not_awaited()

            primary_only = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example", "description": "출처: https://example.com/article"},
            ))
            self.assertFalse(primary_only.success)
            service._uploader.upload.assert_not_awaited()

            malformed_report = json.loads(report_path.read_text(encoding="utf-8"))
            malformed_report["supporting_source_urls"] = "https://example.com/earlier"
            report_path.write_text(json.dumps(malformed_report), encoding="utf-8")
            malformed = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example", "description": (
                    "출처: https://example.com/article\n"
                    "출처: https://example.com/earlier")},
            ))
            self.assertFalse(malformed.success)
            self.assertIn("형식", malformed.error)
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())
            service._uploader.upload.assert_not_awaited()
            malformed_report["supporting_source_urls"] = ["https://example.com/earlier"]
            report_path.write_text(json.dumps(malformed_report), encoding="utf-8")

            credited = asyncio.run(service.upload_to_youtube(
                str(output), {"title": "Example", "description": (
                    "출처: https://example.com/article\n"
                    "출처: https://example.com/earlier")},
            ))
            self.assertTrue(credited.success)
            service._uploader.upload.assert_awaited_once()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_auth_failure_clears_upload_claim_for_retry(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            output.with_suffix(".production.json").write_text(json.dumps({
                "video_path": str(output), "quality_passed": True,
                "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "youtube_id": None,
            }), encoding="utf-8")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(
                side_effect=YouTubeAuthRequired("YOUTUBE_AUTH_REQUIRED"),
            ))

            failed = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertFalse(failed.success)
            self.assertIn("YOUTUBE_AUTH_REQUIRED", failed.error)
            self.assertFalse(output.with_suffix(".upload-pending.json").exists())

            service._uploader.upload = AsyncMock(return_value="video-id")
            retried = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertTrue(retried.success)
            self.assertEqual(retried.youtube_id, "video-id")

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_uncertain_upload_requires_studio_check_before_retry(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            report_path = output.with_suffix(".production.json")
            report_path.write_text(json.dumps({
                "video_path": str(output), "quality_passed": True,
                "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "youtube_id": None,
            }), encoding="utf-8")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value=None))

            first = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            pending = output.with_suffix(".upload-pending.json")
            self.assertFalse(first.success)
            self.assertTrue(pending.exists())
            claim = json.loads(pending.read_text(encoding="utf-8"))
            self.assertEqual(claim["video_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            self.assertEqual(claim["youtube_upload_request"]["snippet"]["title"], "Example")
            self.assertEqual(claim["youtube_upload_request"]["status"]["privacyStatus"], "private")

            second = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertFalse(second.success)
            self.assertIn("Studio", second.error)
            service._uploader.upload.assert_awaited_once()

            pending.unlink()
            service._uploader.upload.return_value = "video-id"
            with patch.object(service, "_record_upload", return_value=None):
                missing_record = asyncio.run(service.upload_to_youtube(
                    str(output), {"title": "Example"},
                ))
            self.assertFalse(missing_record.success)
            self.assertIn("video-id", missing_record.error)
            self.assertTrue(pending.exists())

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_concurrent_upload_claim_allows_one_provider_call(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"reviewed video")
            output.with_suffix(".production.json").write_text(json.dumps({
                "video_path": str(output), "quality_passed": True,
                "video_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "youtube_id": None,
            }), encoding="utf-8")
            first = ProductionService()
            second = ProductionService()
            started = asyncio.Event()
            release = asyncio.Event()

            async def upload(*_args):
                started.set()
                await release.wait()
                return "video-id"

            first._uploader = SimpleNamespace(upload=AsyncMock(side_effect=upload))
            second._uploader = SimpleNamespace(upload=AsyncMock(return_value="duplicate-id"))

            async def run_both():
                task = asyncio.create_task(first.upload_to_youtube(str(output), {"title": "Example"}))
                await started.wait()
                blocked = await second.upload_to_youtube(str(output), {"title": "Example"})
                release.set()
                return await task, blocked

            uploaded, blocked = asyncio.run(run_both())
            self.assertTrue(uploaded.success)
            self.assertFalse(blocked.success)
            self.assertIn("Studio", blocked.error)
            first._uploader.upload.assert_awaited_once()
            second._uploader.upload.assert_not_awaited()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_legacy_upload_record_requires_hash_before_id_reuse(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.write_bytes(b"legacy reviewed video")
            report_path = output.with_suffix(".production.json")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))
            report = {"video_path": str(output), "quality_passed": True, "youtube_id": "old-id"}
            report_path.write_text(json.dumps(report), encoding="utf-8")

            old_uploaded = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertFalse(old_uploaded.success)
            self.assertIn("Studio", old_uploaded.error)
            service._uploader.upload.assert_not_awaited()

            report["youtube_id"] = None
            report_path.write_text(json.dumps(report), encoding="utf-8")
            newly_uploaded = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
            self.assertTrue(newly_uploaded.success)
            saved = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["video_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            self.assertEqual(saved["youtube_id"], "video-id")
            service._uploader.upload.assert_awaited_once()

    @patch("shorts_maker.services.production_service.check_video_quality")
    def test_upload_refuses_missing_or_unverified_production_record(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            output.touch()
            report_path = output.with_suffix(".production.json")
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))

            for record in (None, {"video_path": str(output), "quality_passed": False},
                           {"video_path": "another.mp4", "quality_passed": True}):
                if record is None:
                    report_path.unlink(missing_ok=True)
                else:
                    report_path.write_text(json.dumps(record), encoding="utf-8")
                result = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
                self.assertFalse(result.success)
                self.assertIn("제작 기록", result.error)
            service._uploader.upload.assert_not_awaited()
            _check.assert_not_called()

    def test_narration_duration_limit_and_audio_reuse(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, 'output_dir', Path(directory)), patch.object(
                settings, 'openai_api_key', 'offline-test'):
            source = Path(directory) / 'tone.mp3'
            source.write_bytes(b'fixture speech')
            editor = VideoEditor(bgm_volume=0)
            audio = SimpleNamespace(duration=40, get_frame=Mock(return_value=np.array([0.2])), close=Mock())
            with patch("shorts_maker.editor.video_editor.AudioFileClip", return_value=audio), patch.object(
                VideoEditor, '_generate_tts', new_callable=AsyncMock, return_value=str(source)
            ) as speech:
                with self.assertRaisesRegex(ValueError, "내레이션"):
                    asyncio.run(editor.prepare_narration(sample_script()))
                self.assertEqual([call.kwargs["source_url"] for call in speech.await_args_list],
                                 ["https://example.com"] * 2)
                manifests = list(Path(directory).rglob('narration.json'))
                self.assertEqual(len(manifests), 1)
                self.assertTrue(all(entry['status'] == 'complete' for entry in json.loads(manifests[0].read_text())['scenes'].values()))
                self.assertIsNone(editor.prepared_narration_manifest)
                speech.reset_mock()
                with self.assertRaisesRegex(ValueError, '내레이션'):
                    asyncio.run(editor.prepare_narration(sample_script()))
                speech.assert_not_awaited()

        editor._generate_tts = AsyncMock()
        editor.cleanup_old_temp_files = Mock()
        editor._cleanup_clips = Mock()
        editor._track_temp_file = Mock()
        with patch("shorts_maker.editor.video_editor.AudioFileClip", return_value=audio):
            with self.assertRaisesRegex(RuntimeError, "취소"):
                asyncio.run(editor.compose_video(
                    ["one.png", "two.png"], sample_script(),
                    audio_paths=["one.mp3", "two.mp3"], is_cancelled=lambda: True,
                ))
        editor._generate_tts.assert_not_awaited()

    @patch("shorts_maker.services.production_service.check_video_quality")
    @patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock)
    def test_prepared_narration_skips_tts_and_remains_caller_owned(self, _sleep, _check):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "clips_dir", Path(directory)):
            source = Path(directory) / "scene.png"
            output = Path(directory) / "output.mp4"
            audio = Path(directory) / "narration.mp3"
            Image.new("RGB", (4, 8), "red").save(source)
            output.touch()
            audio.write_bytes(b"caller-owned")
            service = ProductionService()
            service._editor = fake_editor(output)
            service._editor.validate_narration = Mock()
            service._generator = SimpleNamespace(generate_scene_clip=AsyncMock(return_value=str(source)))

            script = sample_script()
            result = asyncio.run(service.produce_video(
                script, prepared_audio_paths=[str(audio), str(audio)],
            ))

            self.assertTrue(result.success)
            service._editor.prepare_narration.assert_not_awaited()
            service._editor.validate_narration.assert_called_once_with([str(audio)] * 2, script)
            self.assertEqual(service._editor.compose_video.await_args.kwargs["audio_paths"], [str(audio)] * 2)
            service._editor.cleanup_temp_files.assert_not_called()
            self.assertTrue(audio.exists())

            editor = object.__new__(VideoEditor)
            editor._temp_files = []
            editor.logger = Mock()
            editor.cleanup_old_temp_files = Mock()
            editor._get_voice_for_mood = Mock(return_value="alloy")
            editor._normalize_narration_audio = Mock(return_value=str(audio))
            editor._create_visual_clip = Mock(side_effect=RuntimeError("stop before render"))
            one_scene_script = sample_script()
            one_scene_script.scenes = one_scene_script.scenes[:1]
            with patch("shorts_maker.editor.video_editor.AudioFileClip", return_value=SimpleNamespace(duration=1, close=Mock())):
                with self.assertRaisesRegex(RuntimeError, "stop before render"):
                    asyncio.run(editor.compose_video([str(source)], one_scene_script, audio_paths=[str(audio)]))
            self.assertTrue(audio.exists())

    def test_subtitle_is_placed_inside_frame(self):
        editor = object.__new__(VideoEditor)
        editor.logger = Mock()
        editor.subtitle_size = 60
        editor.subtitle_color = "white"
        editor.subtitle_y_position = 1900
        clip = Mock(h=500)
        with patch("shorts_maker.editor.video_editor.TextClip", return_value=clip):
            editor._create_subtitle_clips("Caption", 3)
        clip.with_position.assert_called_once_with(("center", settings.video_height - 500 - 80))

    def test_card_subtitle_is_a_local_style_option(self):
        with self.assertRaisesRegex(ValueError, "subtitle_style"):
            VideoEditor(bgm_volume=0, subtitle_style="unknown")
        soft = VideoEditor(bgm_volume=0)._create_subtitle_clips(
            "드론은 잠깐 멈춰 새 지점을 검토했습니다.", 3,
        )
        with patch("shorts_maker.editor.video_editor.TextClip", wraps=TextClip) as text_clip:
            card = VideoEditor(bgm_volume=0, subtitle_style="card")._create_subtitle_clips(
                "드론은 잠깐 멈춰 새 지점을 검토했습니다.", 3,
            )
        self.assertEqual(text_clip.call_args.kwargs["horizontal_align"], "left")
        try:
            self.assertEqual(card[0].w, 940)
            self.assertGreater(card[0].h, soft[0].h)
            self.assertEqual(card[0].get_frame(0.1).shape[1], 940)
        finally:
            for clip in soft + card:
                clip.close()

    def test_scene_subtitle_color_overrides_default_soft_color(self):
        editor = VideoEditor(bgm_volume=0, subtitle_color="#F6F8FA",
                             subtitle_colors_by_scene={1: "#19384a"})
        with patch("shorts_maker.editor.video_editor.TextClip", wraps=TextClip) as text_clip:
            clips = editor._create_subtitle_clips("한 장면의 자막입니다.", 2,
                                                   color=editor.subtitle_colors_by_scene[1])
        try:
            self.assertEqual(text_clip.call_args.kwargs["color"], "#19384a")
            self.assertEqual(editor.subtitle_style, "soft")
        finally:
            for clip in clips:
                clip.close()

    def test_caption_segments_reveal_without_early_payoff(self):
        text = "드론이 새 지점을 찾았습니다. 하던 임무는 멈춰야 할까요?"
        segments = VideoEditor._caption_segments(text, 4.0)
        self.assertEqual([part for part, _, _ in segments], [
            "드론이 새 지점을 찾았습니다.", "하던 임무는 멈춰야 할까요?",
        ])
        self.assertEqual(segments[0][1], 0)
        self.assertGreater(segments[1][1], 0)
        self.assertAlmostEqual(segments[-1][1] + segments[-1][2], 4.0)
        self.assertTrue(all(length > 0 for _, _, length in segments))

        widow = "AI가 사람의 우선순위에 맞춰 팀을 재배치한 겁니다. 아직은 지구 시험이죠."
        phrases = [part for part, _, _ in VideoEditor._caption_segments(widow, 5.38)]
        self.assertEqual(phrases[0:2], ["AI가 사람의 우선순위에 맞춰 팀을", "재배치한 겁니다."])
        self.assertNotIn("겁니다.", phrases)
        short_previous = "가나다라마바사아자차카타파하 가나다라마바사 겁니다."
        phrases = [part for part, _, _ in VideoEditor._caption_segments(short_previous, 3.0)]
        self.assertEqual(phrases, [short_previous])

    def test_korean_subtitle_keeps_punctuation_with_word(self):
        text = "올여름 NASA 팀은 드론 한 대와 로버 두 대의 협업을 시험했습니다."
        wrapped = VideoEditor._wrap_subtitle(text, "AppleGothic", 60)
        self.assertGreater(len(wrapped.splitlines()), 1)
        self.assertEqual(wrapped.replace("\n", " "), text)
        self.assertNotIn("\n.", wrapped)
        self.assertEqual(
            VideoEditor._wrap_subtitle("AI가 사람의 우선순위에 맞춰 팀을", "AppleGothic", 60),
            "AI가 사람의 우선순위에\n맞춰 팀을",
        )
        self.assertEqual(
            VideoEditor._wrap_subtitle("2026년 버지니아에서 NASA는 드론 한 대와",
                                        "/System/Library/Fonts/AppleSDGothicNeo.ttc", 54),
            "2026년 버지니아에서 NASA는\n드론 한 대와",
        )

    @patch("shorts_maker.editor.quality_check.VideoFileClip")
    def test_quality_check_rejects_silent_video(self, open_video):
        clip = SimpleNamespace(
            duration=30, w=1080, h=1920,
            get_frame=Mock(return_value=np.full((2, 2, 3), 50)),
            audio=SimpleNamespace(get_frame=Mock(return_value=np.zeros(2))),
            close=Mock(),
        )
        open_video.return_value = clip
        with self.assertRaisesRegex(ValueError, "무음"):
            check_video_quality("output.mp4")
        clip.close.assert_called_once()
        clip.audio.get_frame.return_value = np.full(2, 0.1)
        clip.get_frame.return_value = np.zeros((2, 2, 3))
        with self.assertRaisesRegex(ValueError, "검은 화면"):
            check_video_quality("output.mp4")
        clip.duration = 70
        with self.assertRaisesRegex(ValueError, "영상 길이"):
            check_video_quality("output.mp4")
        clip.duration = 30
        clip.w = 1062
        clip.h = 1920
        with self.assertRaisesRegex(ValueError, "9:16"):
            check_video_quality("output.mp4")

    def test_quality_check_reads_rendered_media(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "preview.mp4"
            audio = AudioClip(lambda t: 0.2 * np.sin(2 * np.pi * 123 * t), duration=1, fps=8000)
            video = ColorClip((108, 192), color=(60, 90, 120), duration=1).with_audio(audio)
            try:
                video.write_videofile(str(output), fps=4, codec="libx264", audio_codec="aac", logger=None)
            finally:
                video.close()
                audio.close()
            check_video_quality(str(output))

    @patch("shorts_maker.services.production_service.check_video_quality", side_effect=ValueError("무음"))
    def test_quality_failure_blocks_upload(self, _check):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out.mp4"
            output.touch()
            service = ProductionService()
            service._uploader = SimpleNamespace(upload=AsyncMock(return_value="video-id"))
            result = asyncio.run(service.upload_to_youtube(str(output), {"title": "Example"}))
        self.assertFalse(result.success)
        self.assertEqual(result.video_path, str(output))
        service._uploader.upload.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
