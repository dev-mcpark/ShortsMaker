"""Regression checks for production and local data boundaries."""

import asyncio
import hashlib
import httpx
import importlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from openai import AuthenticationError, PermissionDeniedError, RateLimitError
from PIL import Image
from moviepy import ColorClip, VideoFileClip

from shorts_maker.generator.video_generator import VideoGenerator
from shorts_maker.gui.components.scheduling_tab import (
    _reviewable_video_path, _reviewable_youtube_url, _schedule_readiness_messages,
)
from shorts_maker.editor.video_editor import VideoEditor
from shorts_maker.planner.content_enricher import ContentEnricher
from shorts_maker.planner.content_analyzer import ContentAnalyzer
from shorts_maker.planner.models import ShortsScript, VideoScene
from shorts_maker.planner.script_planner import ScriptPlanner
from shorts_maker.planner.script_validator import ScriptValidator, ValidationResult
from shorts_maker.services.production_service import ProductionResult, ProductionService, script_sha256
from shorts_maker.utils.character_overlay import CharacterOverlay
from shorts_maker.utils.character_video_generator import CharacterVideoGenerator
from shorts_maker.utils.config import PROJECT_ROOT, _find_project_root, settings
from shorts_maker.utils.scheduler import ScheduleManager
from shorts_maker.utils.source_manager import DEFAULT_SOURCES, SourceManager
from shorts_maker.utils.veo_prompt_exporter import VeoPromptExporter


class ReviewRegressions(unittest.TestCase):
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
        for target, balance in (
            ("shorts_maker.services.google_budget.budget_status",
             {"enabled": True, "remaining_krw": 10000}),
            ("shorts_maker.services.openai_budget.budget_status",
             {"enabled": True, "remaining_usd": 1.0}),
        ):
            budget_status = patch(target, return_value=balance)
            budget_status.start()
            self.addCleanup(budget_status.stop)

    def test_planning_openai_clients_have_no_hidden_sdk_retries(self):
        with patch.object(settings, "openai_api_key", "test-key"):
            planner = ScriptPlanner()
        clients = [
            planner.client, planner.validator.client,
            planner.content_analyzer.client, planner.content_enricher.client,
        ]
        self.assertEqual([client.max_retries for client in clients], [0, 0, 0, 0])

        async def close_clients():
            await asyncio.gather(*(client.close() for client in clients))

        asyncio.run(close_clients())

    def test_project_root_does_not_depend_on_launch_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("shorts_maker.utils.config.Path.cwd", return_value=Path(directory)):
                self.assertEqual(_find_project_root(), PROJECT_ROOT)

    def test_source_category_can_be_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = object.__new__(SourceManager)
            manager.filepath = Path(directory) / "sources.json"
            manager.save_sources({"Tech": ["https://example.com/feed"]})

            manager.remove_category("Tech")

            self.assertEqual(manager.load_sources(), {})

    def test_default_rss_example_excludes_misattributed_feed(self):
        example = json.loads((PROJECT_ROOT / "rss_sources.json.example").read_text(encoding="utf-8"))
        self.assertEqual(example, DEFAULT_SOURCES)
        self.assertIn("https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690",
                      example["Finance_Economy"])
        self.assertNotIn("https://feeds.feedburner.com/TechCrunch/", example["Tech_IT"])
        self.assertNotIn("https://kedglobal.com/newsRss", example["Tech_IT"])
        self.assertNotIn("https://mediahub.seoul.go.kr/news/rss/04", example["Finance_Economy"])
        self.assertIn("https://mediahub.seoul.go.kr/news/rss/04", example["City_Life"])

    def test_corrupt_sources_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = object.__new__(SourceManager)
            manager.filepath = Path(directory) / "sources.json"
            manager.filepath.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                manager.add_source("Tech", "https://example.com/feed")
            self.assertEqual(manager.filepath.read_text(encoding="utf-8"), "{broken")

    def test_private_rss_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = object.__new__(SourceManager)
            manager.filepath = Path(directory) / "sources.json"
            with self.assertRaises(ValueError):
                manager.add_source("Tech", "http://127.0.0.1/feed")
            self.assertFalse(manager.filepath.exists())

    def test_failed_source_replace_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = object.__new__(SourceManager)
            manager.filepath = Path(directory) / "sources.json"
            manager.filepath.write_text('{"Tech": []}', encoding="utf-8")
            with patch("shorts_maker.utils.source_manager.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    manager.save_sources({"News": []})
            self.assertEqual(manager.filepath.read_text(encoding="utf-8"), '{"Tech": []}')

    def test_scheduler_can_restart_after_stop(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                manager = ScheduleManager(str(Path(directory) / "schedules.json"))
                manager.start_scheduler()
                manager.stop_scheduler()
                manager.start_scheduler()
                self.assertTrue(manager._scheduler_running)
                manager.stop_scheduler()

        asyncio.run(exercise())

    def test_four_week_schedule_uses_persisted_start_anchor(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Monthly pilot", "09:00", frequency="Every 4 Weeks")
            schedule["interval_anchor_at"] = "2026-10-31T10:30:00"
            backend = Mock()
            manager._scheduler = backend

            manager._register_job(schedule)
            manager._register_job(schedule)

            self.assertEqual(backend.add_job.call_count, 2)
            for call in backend.add_job.call_args_list:
                self.assertEqual(call.args[1], "interval")
                self.assertEqual(call.kwargs["weeks"], 4)
                self.assertEqual(call.kwargs["start_date"].isoformat(), "2026-11-01T09:00:00")

    def test_disabled_four_week_schedule_anchors_on_first_enable(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Later pilot", "09:00", frequency="Every 4 Weeks",
                                               enabled=False)
            self.assertNotIn("interval_anchor_at", schedule)

            enabled = manager.update_schedule(schedule["id"], {"enabled": True})
            self.assertIsNotNone(enabled.get("interval_anchor_at"))
            first_anchor = enabled["interval_anchor_at"]
            manager.update_schedule(schedule["id"], {"enabled": False})
            resumed = manager.update_schedule(schedule["id"], {"enabled": True})
            self.assertEqual(resumed["interval_anchor_at"], first_anchor)

            daily = manager.update_schedule(schedule["id"], {
                "frequency": "Daily", "interval_anchor_at": "2020-01-01T00:00:00",
            })
            self.assertEqual(daily["frequency"], "Daily")
            converted = manager.update_schedule(schedule["id"], {"frequency": "Every 4 Weeks"})
            self.assertNotEqual(converted["interval_anchor_at"], "2020-01-01T00:00:00")

    def test_schedule_status_shows_missing_paid_prerequisites(self):
        self.assertEqual(_schedule_readiness_messages(), [])
        with patch.object(settings, "paid_production_enabled", False), patch(
            "shorts_maker.services.google_budget.budget_status",
            return_value={"enabled": True, "remaining_krw": 0},
        ), patch(
            "shorts_maker.services.openai_budget.budget_status",
            side_effect=RuntimeError("missing ledger"),
        ):
            self.assertEqual(_schedule_readiness_messages(), [
                "유료 제작 스위치 꺼짐", "Google 월 장부 확인 필요", "OpenAI 월 장부 확인 필요",
            ])

    def test_new_scheduled_attempt_preserves_previous_review_and_clears_its_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "schedules.json")
            manager = ScheduleManager(filename)
            schedule = manager.create_schedule("Four-week pilot", "09:00", frequency="Every 4 Weeks")
            previous_script = {"source_url": "https://example.com/first", "title": "First"}
            manager.update_schedule(schedule["id"], {
                "run_count": 1, "last_run": "2026-10-01T09:00:00",
                "last_result": "private_review_accepted", "last_script": previous_script,
                "last_video_path": "outputs/first.mp4", "last_youtube_id": "private_12345",
                "accepted_at": "2026-10-02T12:00:00", "last_video_sha256": "first-hash",
            })
            with patch.object(settings, "paid_production_enabled", False):
                asyncio.run(manager._execute_pipeline(schedule))
            restarted = ScheduleManager(filename)
            current = restarted.get_schedule(schedule["id"])
            self.assertEqual(current["last_result"], "paid_production_disabled")
            for field in ("last_script", "last_video_path", "last_youtube_id", "accepted_at",
                          "last_video_sha256"):
                self.assertNotIn(field, current)
            history = restarted.get_execution_history()
            self.assertEqual([item["last_result"] for item in history],
                             ["paid_production_disabled", "private_review_accepted"])
            self.assertEqual(history[1]["last_script"], previous_script)
            self.assertEqual(history[1]["last_youtube_id"], "private_12345")
            self.assertEqual(history[1]["last_video_sha256"], "first-hash")

    def test_scheduled_review_updates_one_attempt_and_retains_rejection_next_run(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            first = ShortsScript(title="First", description="Source", tags=[], mood="calm",
                                 style="documentary", source_name="Source", generation_mode="hybrid",
                                 source_url="https://example.com/first",
                                 scenes=[VideoScene(scene_number=1, script_text="First story",
                                                    visual_description="First scene")])
            second = first.model_copy(update={"source_url": "https://example.com/second"})
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, side_effect=[
                    ProductionResult(success=True, script=first, review_pending=True),
                    ProductionResult(success=True, script=second, review_pending=True),
                ],
            ):
                asyncio.run(manager._execute_pipeline(schedule))
                manager.reject_pending_script(schedule["id"])
                self.assertEqual(len(manager.get_execution_history()), 1)
                asyncio.run(manager._execute_pipeline(schedule))
            history = manager.get_execution_history()
            self.assertEqual([item["run_count"] for item in history], [2, 1])
            self.assertEqual([item["last_result"] for item in history],
                             ["script_review_pending", "script_rejected"])
            self.assertEqual([item["last_script"]["source_url"] for item in history],
                             [second.source_url, first.source_url])

    def test_corrupt_run_history_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "schedules.json"
            manager = ScheduleManager(str(filename))
            schedule = manager.create_schedule("RSS", "09:00")
            for corrupt_history in ({"run_count": 1}, ["not a run"]):
                original = json.dumps([{**schedule, "run_history": corrupt_history}])
                filename.write_text(original, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "실행 이력"):
                    manager.update_schedule(schedule["id"], {"enabled": False})
                self.assertEqual(filename.read_text(encoding="utf-8"), original)

    def test_corrupt_schedule_does_not_leave_scheduler_running(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "schedules.json"
                path.write_text("{broken", encoding="utf-8")
                manager = ScheduleManager(str(path))
                with self.assertRaises(ValueError):
                    manager.start_scheduler()
                self.assertFalse(manager._scheduler_running)

        asyncio.run(exercise())

    def test_scheduler_start_reports_missing_backend(self):
        manager = ScheduleManager("unused-schedules.json")
        with patch.object(manager, "_ensure_scheduler", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "APScheduler"):
                manager.start_scheduler()
        self.assertFalse(manager._scheduler_running)

    def test_failed_job_registration_stops_startup_and_disables_new_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            existing = manager.create_schedule("Existing", "09:00")
            backend = Mock()
            backend.add_job.side_effect = RuntimeError("cron unavailable")
            with patch.object(manager, "_ensure_scheduler", return_value=backend):
                manager._scheduler = backend
                with self.assertRaisesRegex(RuntimeError, "cron unavailable"):
                    manager.start_scheduler()
            self.assertFalse(manager._scheduler_running)
            backend.shutdown.assert_called_once()
            self.assertTrue(manager.get_schedule(existing["id"])["enabled"])

            manager._scheduler = backend
            manager._scheduler_running = True
            with self.assertRaisesRegex(RuntimeError, "cron unavailable"):
                manager.create_schedule("New", "10:00")
            created = next(item for item in manager.load_schedules() if item["name"] == "New")
            self.assertFalse(created["enabled"])
            self.assertEqual(created["last_result"], "registration_failed")

    def test_disabled_schedule_is_not_registered_and_failed_update_is_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            backend = Mock()
            manager._scheduler = backend
            manager._scheduler_running = True
            disabled = manager.create_schedule("Disabled", "09:00", enabled=False)
            backend.add_job.assert_not_called()
            self.assertFalse(manager.get_schedule(disabled["id"])["enabled"])

            active = manager.create_schedule("Active", "10:00")
            backend.add_job.side_effect = RuntimeError("cron unavailable")
            with self.assertRaisesRegex(RuntimeError, "cron unavailable"):
                manager.update_schedule(active["id"], {"time": "11:00"})
            stored = manager.get_schedule(active["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "registration_failed")

    def test_schedule_save_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(directory)
            with self.assertRaises(OSError):
                manager.save_schedules([])

    def test_corrupt_schedules_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedules.json"
            path.write_text("{broken", encoding="utf-8")
            manager = ScheduleManager(str(path))
            with self.assertRaises(ValueError):
                manager.create_schedule("Daily", "09:00")
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_invalid_schedule_is_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedules.json"
            manager = ScheduleManager(str(path))
            with self.assertRaises(ValueError):
                manager.create_schedule("Broken", "25:99")
            with self.assertRaises(ValueError):
                manager.create_schedule("Blank direct URL", "09:00", direct_url="")
            with self.assertRaises(ValueError):
                manager.create_schedule("Wrong interval", "09:00", frequency="Every 5 Weeks")
            self.assertFalse(path.exists())
            schedule = manager.create_schedule("Valid", "09:00",
                                               direct_url="https://example.com/article")
            with self.assertRaises(ValueError):
                manager.update_schedule(schedule["id"], {"direct_url": "http://localhost/article"})
            self.assertEqual(manager.get_schedule(schedule["id"])["direct_url"],
                             "https://example.com/article")

    def test_billing_disabled_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Pilot", "09:00")
            failed = ProductionService()._failed_result("403 BILLING_DISABLED: verbose provider details")
            self.assertNotIn("verbose provider details", failed.error)
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failed,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "billing_disabled")

    def test_scheduled_production_requires_both_monthly_ledgers(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            for provider, result, expected in (
                ("google", {"enabled": False}, "google_budget_exceeded"),
                ("google", RuntimeError("missing ledger"), "google_budget_exceeded"),
                ("openai", {"enabled": False}, "openai_budget_exceeded"),
                ("openai", RuntimeError("stale month"), "openai_budget_exceeded"),
            ):
                with self.subTest(provider=provider, result=result):
                    schedule = manager.create_schedule("Pilot", "09:00")
                    target = f"shorts_maker.services.{provider}_budget.budget_status"
                    with patch(target) as status, patch(
                        "shorts_maker.utils.bgm_manager.BGMManager.has_documented_track"
                    ) as music, patch(
                        "shorts_maker.services.production_service.ProductionService.full_pipeline",
                        new_callable=AsyncMock,
                    ) as pipeline:
                        if isinstance(result, Exception):
                            status.side_effect = result
                        else:
                            status.return_value = result
                        asyncio.run(manager._execute_pipeline(schedule))
                    stored = manager.get_schedule(schedule["id"])
                    self.assertFalse(stored["enabled"])
                    self.assertEqual(stored["last_result"], expected)
                    self.assertEqual(stored["run_count"], 1)
                    music.assert_not_called()
                    pipeline.assert_not_awaited()

    def test_provider_limit_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            for error in ("429 RESOURCE_EXHAUSTED", "RESOURCE_EXHAUSTED"):
                schedule = manager.create_schedule("Pilot", "09:00")
                failure = ProductionService()._failed_result(error)
                with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                    "shorts_maker.services.production_service.ProductionService.full_pipeline",
                    new_callable=AsyncMock, return_value=failure,
                ):
                    asyncio.run(manager._execute_pipeline(schedule))
                stored = manager.get_schedule(schedule["id"])
                self.assertFalse(stored["enabled"])
                self.assertEqual(stored["last_result"], "provider_limit")
                self.assertEqual(stored["run_count"], 1)

            schedule = manager.create_schedule("Thrown", "10:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, side_effect=RuntimeError("429 provider error"),
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "provider_limit")
            self.assertEqual(stored["run_count"], 1)

            schedule = manager.create_schedule("Transient", "11:00")
            failure = ProductionService()._failed_result("503 temporary server error")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "failed")

    def test_unclassified_schedule_failures_pause_without_repeating_paid_work(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            manager._scheduler = Mock()
            manager._scheduler_running = True
            for outcome, expected in (
                (ProductionService()._failed_result("local edit failed"), "failed"),
                (RuntimeError("unexpected failure after request"), "error_paused"),
            ):
                with self.subTest(expected=expected):
                    schedule = manager.create_schedule("RSS", "09:00")
                    with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                        "shorts_maker.services.production_service.ProductionService.full_pipeline",
                        new_callable=AsyncMock,
                    ) as pipeline:
                        if isinstance(outcome, Exception):
                            pipeline.side_effect = outcome
                        else:
                            pipeline.return_value = outcome
                        asyncio.run(manager._execute_pipeline(schedule))
                        asyncio.run(manager._execute_pipeline(schedule))
                        pipeline.assert_awaited_once()
                    stored = manager.get_schedule(schedule["id"])
                    self.assertFalse(stored["enabled"])
                    self.assertEqual(stored["last_result"], expected)
                    self.assertEqual(stored["run_count"], 1)
                    manager._scheduler.remove_job.assert_any_call(schedule["id"])

            no_story = manager.create_schedule("No story", "10:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock,
                return_value=ProductionService()._failed_result("스크립트 생성 실패"),
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(no_story))
                asyncio.run(manager._execute_pipeline(no_story))
                self.assertEqual(pipeline.await_count, 2)
            self.assertTrue(manager.get_schedule(no_story["id"])["enabled"])

    def test_two_due_schedules_do_not_overlap_production(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            first = manager.create_schedule("RSS one", "09:00")
            second = manager.create_schedule("RSS two", "09:00")
            active = peak = 0

            async def production(*args, **kwargs):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0)
                active -= 1
                return ProductionService()._failed_result("스크립트 생성 실패")

            async def run_due_jobs():
                await asyncio.gather(manager._execute_pipeline(first),
                                     manager._execute_pipeline(second))

            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new=production,
            ):
                asyncio.run(run_due_jobs())

            self.assertEqual(peak, 1)
            self.assertEqual(manager.get_schedule(first["id"])["run_count"], 1)
            self.assertEqual(manager.get_schedule(second["id"])["run_count"], 1)

    def test_separate_schedule_managers_do_not_repeat_one_paid_run(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "schedules.json")
            first_manager = ScheduleManager(filename)
            second_manager = ScheduleManager(filename)
            schedule = first_manager.create_schedule("Shared RSS", "09:00")
            result = SimpleNamespace(success=True, video_path="/retained/video.mp4", error=None)
            calls = 0

            async def production(*args, **kwargs):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.05)
                return result

            async def run_due_jobs():
                await asyncio.gather(first_manager._execute_pipeline(schedule),
                                     second_manager._execute_pipeline(schedule))

            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new=production,
            ):
                asyncio.run(run_due_jobs())

            self.assertEqual(calls, 1)
            self.assertEqual(first_manager.get_schedule(schedule["id"])["run_count"], 1)
            self.assertFalse(second_manager.get_schedule(schedule["id"])["enabled"])

    def test_interrupted_schedule_stays_paused_before_another_paid_run(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "schedules.json")
            manager = ScheduleManager(filename)
            schedule = manager.create_schedule("RSS", "09:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, side_effect=asyncio.CancelledError,
            ) as pipeline:
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(manager._execute_pipeline(schedule))
                asyncio.run(ScheduleManager(filename)._execute_pipeline(schedule))

            pipeline.assert_awaited_once()
            stored = manager.get_schedule(schedule["id"])
            self.assertEqual(stored["last_result"], "run_in_progress")
            self.assertEqual(stored["run_count"], 1)
            self.assertFalse(stored["enabled"])

    def test_unreadable_rss_sources_retry_without_treating_them_as_no_story(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            failure = ProductionService()._failed_result(
                "PLANNING_UNVERIFIED: RSS_SOURCE_UNVERIFIED: no readable feeds")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
                asyncio.run(manager._execute_pipeline(schedule))

            self.assertEqual(pipeline.await_count, 2)
            stored = manager.get_schedule(schedule["id"])
            self.assertEqual(stored["last_result"], "source_unavailable")
            self.assertEqual(stored["run_count"], 2)
            self.assertTrue(stored["enabled"])

            direct = manager.create_schedule("Direct", "10:00",
                                             direct_url="https://example.com/article")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(direct))
            self.assertFalse(manager.get_schedule(direct["id"])["enabled"])

    def test_corrupt_schedule_lock_stops_before_paid_run(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            Path(directory, "schedules.json.lock.sqlite3").write_bytes(b"not a database")
            with patch("shorts_maker.services.production_service.ProductionService.full_pipeline",
                       new_callable=AsyncMock) as pipeline:
                with self.assertRaises(sqlite3.DatabaseError):
                    asyncio.run(manager._execute_pipeline(schedule))
            pipeline.assert_not_awaited()

    def test_two_due_schedules_for_one_article_render_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            article_url = "https://example.com/article"
            first = manager.create_schedule("First", "09:00", direct_url=article_url)
            second = manager.create_schedule("Second", "09:00", direct_url=article_url)
            result = SimpleNamespace(success=True, video_path="/retained/video.mp4", error=None)

            async def run_due_jobs():
                await asyncio.gather(manager._execute_pipeline(first),
                                     manager._execute_pipeline(second))

            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=result,
            ) as pipeline:
                asyncio.run(run_due_jobs())

            pipeline.assert_awaited_once()
            self.assertEqual(manager.get_schedule(first["id"])["last_result"], "success")
            self.assertEqual(manager.get_schedule(second["id"])["last_result"], "duplicate_url")
            self.assertFalse(manager.get_schedule(second["id"])["enabled"])

    def test_successful_rss_schedule_waits_for_review_before_another_run(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00", auto_upload=True)
            result = SimpleNamespace(success=True, video_path="/retained/video.mp4",
                                     youtube_id="Mrlr_6IVgf8", error=None)
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=result,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
                paused = manager.get_schedule(schedule["id"])
                asyncio.run(manager._execute_pipeline(schedule))

            self.assertEqual(paused["last_result"], "success")
            self.assertFalse(paused["enabled"])
            self.assertEqual(paused["run_count"], 1)
            self.assertEqual(paused["last_video_path"], "/retained/video.mp4")
            self.assertEqual(paused["last_youtube_id"], "Mrlr_6IVgf8")
            pipeline.assert_awaited_once()

    def test_scheduled_script_survives_restart_without_visual_purchase(self):
        script = ShortsScript(
            title="One article", description="A source-backed change", tags=[],
            mood="calm", style="documentary", source_name="Source",
            source_url="https://example.com/article", generation_mode="video",
            scenes=[VideoScene(scene_number=1, visual_description="Show the decision",
                               script_text="Explain the decision")],
        )
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "schedules.json")
            manager = ScheduleManager(filename)
            direct_url = "https://example.com/redirect"
            schedule = manager.create_schedule("Article", "09:00", direct_url=direct_url)
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=ProductionResult(
                    success=True, script=script, review_pending=True,
                ),
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
                saved = ScheduleManager(filename).get_schedule(schedule["id"])
                self.assertEqual(saved["last_result"], "script_review_pending")
                self.assertEqual(saved["last_script"], script.model_dump())
                self.assertEqual(saved["last_planned_url"], direct_url)
                self.assertFalse(saved["enabled"])
                self.assertNotIn("last_rendered_url", saved)
                with self.assertRaisesRegex(ValueError, "바로 재개할 수 없습니다"):
                    manager.toggle_schedule(schedule["id"])
                manager.update_schedule(schedule["id"], {"enabled": True})
                asyncio.run(manager._execute_pipeline(schedule))
                self.assertEqual(manager.get_schedule(schedule["id"])["last_result"],
                                 "script_review_pending")
                self.assertFalse(manager.get_schedule(schedule["id"])["enabled"])
                manager.reject_pending_script(schedule["id"])
                self.assertFalse(manager.get_schedule(schedule["id"])["enabled"])
                manager.toggle_schedule(schedule["id"])
                asyncio.run(manager._execute_pipeline(schedule))
                second = manager.create_schedule("Same article", "10:00", direct_url=direct_url)
                asyncio.run(manager._execute_pipeline(second))
            pipeline.assert_awaited_once()
            self.assertEqual(manager.get_schedule(schedule["id"])["last_result"], "duplicate_url")
            self.assertEqual(manager.get_schedule(second["id"])["last_result"], "duplicate_url")

    def test_rejected_rss_script_resumes_discovery_only_after_explicit_rejection(self):
        script = ShortsScript(
            title="First lead", description="A source-backed change", tags=[],
            mood="calm", style="documentary", source_name="Source",
            source_url="https://example.com/first", generation_mode="video",
            scenes=[VideoScene(scene_number=1, visual_description="Show the decision",
                               script_text="Explain the decision")],
        )
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=ProductionResult(
                    success=True, script=script, review_pending=True,
                ),
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
                with self.assertRaisesRegex(ValueError, "바로 재개할 수 없습니다"):
                    manager.toggle_schedule(schedule["id"])
                self.assertEqual(pipeline.await_count, 1)
                rejected = manager.reject_pending_script(schedule["id"])
                self.assertEqual(rejected["last_result"], "script_rejected")
                self.assertEqual(rejected["last_script"], script.model_dump())
                self.assertEqual(rejected["last_planned_url"], script.source_url)
                self.assertTrue(rejected["enabled"])
                asyncio.run(manager._execute_pipeline(schedule))
                self.assertEqual(pipeline.await_count, 2)
                self.assertEqual(manager.get_schedule(schedule["id"])["last_result"],
                                 "script_review_pending")

    def test_private_review_handoff_requires_matching_uploaded_video(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            output.mkdir()
            video = output / "cut.mp4"
            video.write_bytes(b"reviewed private cut")
            report_path = video.with_suffix(".production.json")
            source_url = "https://example.com/first"
            pending_script = {"source_url": source_url, "title": "Pending story",
                              "scenes": [{"script_text": "Original narration",
                                          "visual_description": "Original shot"}]}
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            manager.update_schedule(schedule["id"], {
                "last_result": "script_review_pending", "enabled": False,
                "last_script": pending_script, "last_planned_url": source_url,
            })
            report = {
                "video_path": str(video), "source_url": source_url,
                "script_sha256": script_sha256(pending_script),
                "quality_passed": True,
                "video_sha256": hashlib.sha256(video.read_bytes()).hexdigest(),
                "youtube_id": "private_12345", "uploaded_at_utc": "2026-10-29T00:00:00Z",
                "youtube_upload_request": {"status": {"privacyStatus": "private"}},
            }
            with patch.object(settings, "output_dir", output):
                with self.assertRaisesRegex(ValueError, "제작 기록"):
                    manager.accept_pending_video(schedule["id"], str(video))
                for field, bad_value in (
                    ("source_url", "https://example.com/other"),
                    ("script_sha256", "wrong"),
                    ("script_sha256", None),
                    ("video_sha256", "wrong"),
                    ("youtube_id", None),
                    ("youtube_upload_request", {"status": {"privacyStatus": "public"}}),
                ):
                    invalid = {**report, field: bad_value}
                    report_path.write_text(json.dumps(invalid), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        manager.accept_pending_video(schedule["id"], str(video))
                    self.assertEqual(manager.get_schedule(schedule["id"])["last_result"],
                                     "script_review_pending")
                manager.update_schedule(schedule["id"], {
                    "last_script": {**pending_script, "scenes": [{"script_text": "Original narration",
                                                                   "visual_description": "Different shot"}]},
                })
                report_path.write_text(json.dumps(report), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "각본"):
                    manager.accept_pending_video(schedule["id"], str(video))
                manager.update_schedule(schedule["id"], {"last_script": pending_script})
                report_path.write_text(json.dumps(report), encoding="utf-8")
                accepted = manager.accept_pending_video(schedule["id"], str(video))
                self.assertEqual(accepted["last_result"], "private_review_accepted")
                self.assertEqual(accepted["last_video_path"], str(video.resolve()))
                self.assertEqual(accepted["last_youtube_id"], "private_12345")
                self.assertEqual(accepted["last_video_sha256"], report["video_sha256"])
                self.assertTrue(accepted["enabled"])
                self.assertEqual(ScheduleManager(str(Path(directory) / "schedules.json")).get_schedule(
                    schedule["id"])["last_result"], "private_review_accepted")
                with self.assertRaisesRegex(ValueError, "검토 대기"):
                    manager.accept_pending_video(schedule["id"], str(video))

    def test_direct_url_private_review_does_not_repeat_same_article(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            output.mkdir()
            video = output / "cut.mp4"
            video.write_bytes(b"reviewed private cut")
            direct_url = "https://example.com/redirect"
            source_url = "https://example.com/first"
            pending_script = {"source_url": source_url, "title": "Direct story",
                              "scenes": [{"script_text": "Original narration"}]}
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Direct", "09:00", direct_url=direct_url)
            manager.update_schedule(schedule["id"], {
                "last_result": "script_review_pending", "enabled": False,
                "last_script": pending_script, "last_planned_url": direct_url,
            })
            video.with_suffix(".production.json").write_text(json.dumps({
                "video_path": str(video), "source_url": source_url,
                "script_sha256": script_sha256(pending_script),
                "quality_passed": True,
                "video_sha256": hashlib.sha256(video.read_bytes()).hexdigest(),
                "youtube_id": "private_12345", "uploaded_at_utc": "2026-10-29T00:00:00Z",
                "youtube_upload_request": {"status": {"privacyStatus": "private"}},
            }), encoding="utf-8")
            with patch.object(settings, "output_dir", output):
                accepted = manager.accept_pending_video(schedule["id"], str(video))
            self.assertFalse(accepted["enabled"])
            self.assertEqual(accepted["last_planned_url"], direct_url)

    def test_reviewed_script_local_cut_private_upload_and_schedule_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "outputs"
            output.mkdir()
            clip = root / "manual.mp4"
            clip.write_bytes(b"local visual")
            audio = root / "scene.wav"
            audio.write_bytes(b"local voice")
            video = output / "cut.mp4"
            video.write_bytes(b"finished local cut")
            script = ShortsScript(
                title="Reviewed episode", description="Source-backed", tags=[],
                mood="calm", style="documentary", source_name="Source",
                source_url="https://example.com/reviewed", generation_mode="image",
                scenes=[VideoScene(scene_number=1, visual_description="Show the change",
                                   script_text="Explain the change")],
            )
            manager = ScheduleManager(str(root / "schedules.json"))
            schedule = manager.create_schedule("RSS", "09:00")
            manager.update_schedule(schedule["id"], {
                "last_result": "script_review_pending", "enabled": False,
                "last_script": script.model_dump(), "last_planned_url": script.source_url,
            })
            service = ProductionService(mode="image")
            service._valid_clip = Mock(return_value=True)  # This wiring fixture has no encoded video bytes.
            service._editor = SimpleNamespace(
                validate_narration=Mock(), compose_video=AsyncMock(return_value=str(video)),
                selected_bgm_path=None, bgm_volume=0,
            )
            service._uploader = SimpleNamespace(
                get_authenticated_service=Mock(return_value=object()),
                upload=AsyncMock(return_value="private_12345"),
            )
            metadata = {"title": script.title, "description": script.source_url,
                        "contains_synthetic_media": False}
            with patch.object(settings, "output_dir", output), patch.object(
                settings, "paid_production_enabled", False,
            ), patch("shorts_maker.services.production_service.check_video_quality"):
                result = asyncio.run(service.full_pipeline(
                    approved_script=script, manual_clip_paths={1: str(clip)},
                    prepared_audio_paths=[str(audio)], auto_upload=True,
                    upload_metadata=metadata,
                ))
                self.assertTrue(result.success, result.error)
                self.assertEqual(result.youtube_id, "private_12345")
                report = json.loads(video.with_suffix(".production.json").read_text(encoding="utf-8"))
                self.assertEqual(report["script_sha256"], script_sha256(script.model_dump()))
                self.assertEqual(report["youtube_upload_request"]["status"]["privacyStatus"], "private")
                accepted = manager.accept_pending_video(schedule["id"], str(video))
            self.assertEqual(accepted["last_result"], "private_review_accepted")
            self.assertTrue(accepted["enabled"])
            service._editor.validate_narration.assert_called_once()
            service._uploader.upload.assert_awaited_once()

    def test_three_reviewed_rss_cycles_survive_restart_without_replanning_pending_script(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "schedules.json")
            output = Path(directory) / "outputs"
            output.mkdir()
            schedule = ScheduleManager(filename).create_schedule("RSS", "09:00")
            scripts = [ShortsScript(
                title=f"Episode {number}", description="Source-backed", tags=[],
                mood="calm", style="documentary", source_name="Source",
                source_url=f"https://example.com/{number}", generation_mode="video",
                scenes=[VideoScene(scene_number=1, visual_description="Show the change",
                                   script_text="Explain the change")],
            ) for number in range(1, 4)]
            results = [ProductionResult(success=True, script=script, review_pending=True)
                       for script in scripts]
            with patch.object(settings, "output_dir", output), patch(
                "shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True,
            ), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, side_effect=results,
            ) as pipeline:
                for number, script in enumerate(scripts, 1):
                    manager = ScheduleManager(filename)
                    asyncio.run(manager._execute_pipeline(schedule))
                    stored = manager.get_schedule(schedule["id"])
                    self.assertFalse(stored["enabled"])
                    self.assertEqual(stored["last_result"], "script_review_pending")
                    self.assertEqual(stored["run_count"], number)
                    asyncio.run(manager._execute_pipeline(schedule))
                    self.assertEqual(pipeline.await_count, number)

                    video = output / f"episode_{number}.mp4"
                    video.write_bytes(f"reviewed episode {number}".encode())
                    video_id = f"private_{number:06d}"
                    video.with_suffix(".production.json").write_text(json.dumps({
                        "video_path": str(video), "source_url": script.source_url,
                        "script_sha256": script_sha256(script.model_dump(mode="json")),
                        "quality_passed": True,
                        "video_sha256": hashlib.sha256(video.read_bytes()).hexdigest(),
                        "youtube_id": video_id, "uploaded_at_utc": "2026-10-29T00:00:00Z",
                        "youtube_upload_request": {"status": {"privacyStatus": "private"}},
                    }), encoding="utf-8")
                    accepted = manager.accept_pending_video(schedule["id"], str(video))
                    self.assertTrue(accepted["enabled"])
                    self.assertEqual(accepted["last_result"], "private_review_accepted")
                    self.assertEqual(accepted["last_youtube_id"], video_id)
                    self.assertEqual(ScheduleManager(filename).get_schedule(schedule["id"])["last_result"],
                                     "private_review_accepted")
            self.assertTrue(all(not call.kwargs["auto_upload"] for call in pipeline.await_args_list))

    def test_schedule_review_player_rejects_missing_and_external_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory) / "outputs"
        ):
            output = settings.output_dir
            output.mkdir()
            video = output / "review.mp4"
            video.write_bytes(b"video")
            outside = Path(directory) / "outside.mp4"
            outside.write_bytes(b"video")
            self.assertEqual(_reviewable_video_path(str(video)), str(video.resolve()))
            self.assertIsNone(_reviewable_video_path(str(outside)))
            self.assertIsNone(_reviewable_video_path(str(output / "missing.mp4")))
            self.assertIsNone(_reviewable_video_path(42))
            self.assertIsNone(_reviewable_video_path("bad\x00path.mp4"))

    def test_schedule_review_link_accepts_only_video_ids(self):
        self.assertEqual(_reviewable_youtube_url("Mrlr_6IVgf8"),
                         "https://www.youtube.com/shorts/Mrlr_6IVgf8")
        self.assertIsNone(_reviewable_youtube_url("https://evil.example/video"))
        self.assertIsNone(_reviewable_youtube_url("bad?id=1"))
        self.assertIsNone(_reviewable_youtube_url(42))

    def test_unverified_planning_result_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            for marker, expected in (("ARTICLE_ANALYSIS_UNVERIFIED", "analysis_failed"),
                                     ("TOPIC_SCORING_UNVERIFIED", "scoring_failed"),
                                     ("OPENAI_BUDGET_EXCEEDED", "openai_budget_exceeded"),
                                     ("PLANNING_UNVERIFIED", "planning_failed")):
                failure = ProductionService()._failed_result(f"{marker}: planning failed")
                for outcome in (failure, RuntimeError(failure.error)):
                    with self.subTest(marker=marker, thrown=isinstance(outcome, Exception)):
                        schedule = manager.create_schedule("RSS", "09:00")
                        with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                            "shorts_maker.services.production_service.ProductionService.full_pipeline",
                            new_callable=AsyncMock,
                        ) as pipeline:
                            if isinstance(outcome, Exception):
                                pipeline.side_effect = outcome
                            else:
                                pipeline.return_value = outcome
                            asyncio.run(manager._execute_pipeline(schedule))
                        stored = manager.get_schedule(schedule["id"])
                        self.assertFalse(stored["enabled"])
                        self.assertEqual(stored["last_result"], expected)
                        self.assertEqual(stored["run_count"], 1)

    def test_rendered_upload_failure_pauses_schedule_before_next_paid_run(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            url = "https://example.com/article"
            schedule = manager.create_schedule("Private upload", "09:00", auto_upload=True,
                                               direct_url=url)
            manager.update_schedule(schedule["id"], {"last_youtube_id": "stale-id"})
            backend = Mock()
            manager._scheduler = backend
            manager._scheduler_running = True
            failure = ProductionService()._failed_result("업로드 실패", video_path="/retained/video.mp4")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "rendered_failed")
            self.assertIsNone(stored["last_youtube_id"])
            self.assertEqual(stored["last_rendered_url"], url)
            self.assertEqual(stored["run_count"], 1)
            pipeline.assert_awaited_once()
            backend.remove_job.assert_called_once_with(schedule["id"])
            manager.update_schedule(schedule["id"], {"enabled": True})
            with patch("shorts_maker.services.production_service.ProductionService.full_pipeline",
                       new_callable=AsyncMock) as repeat:
                asyncio.run(manager._execute_pipeline(stored))
            repeat.assert_not_awaited()
            self.assertEqual(manager.get_schedule(schedule["id"])["last_result"],
                             "duplicate_url")

    def test_direct_url_schedule_finishes_once_and_new_url_can_run(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            first_url = "https://example.com/one"
            second_url = "https://example.com/two"
            schedule = manager.create_schedule("Article", "09:00", direct_url=first_url)
            manager._scheduler = Mock()
            manager._scheduler_running = True
            result = SimpleNamespace(success=True, video_path="/retained/video.mp4", error=None)
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True) as music, patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=result,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
                stored = manager.get_schedule(schedule["id"])
                self.assertFalse(stored["enabled"])
                self.assertEqual(stored["last_result"], "success")
                self.assertEqual(stored["last_rendered_url"], first_url)
                manager.update_schedule(schedule["id"], {"enabled": True})
                asyncio.run(manager._execute_pipeline(stored))
                self.assertEqual(pipeline.await_count, 1)
                self.assertEqual(music.call_count, 1)
                self.assertEqual(manager.get_schedule(schedule["id"])["last_result"],
                                 "duplicate_url")

                manager.update_schedule(schedule["id"], {"direct_url": second_url, "enabled": True})
                asyncio.run(manager._execute_pipeline(manager.get_schedule(schedule["id"])))
                self.assertEqual(pipeline.await_count, 2)
                self.assertEqual(manager.get_schedule(schedule["id"])["last_rendered_url"], second_url)
                self.assertFalse(manager.get_schedule(schedule["id"])["enabled"])

    def test_old_direct_url_success_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Old article", "09:00",
                                               direct_url="https://example.com/old")
            manager.update_schedule(schedule["id"], {"last_result": "success", "run_count": 1})
            with patch("shorts_maker.services.production_service.ProductionService.full_pipeline",
                       new_callable=AsyncMock) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
            pipeline.assert_not_awaited()
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "duplicate_url")
            self.assertNotIn("last_rendered_url", stored)
            manager.update_schedule(schedule["id"], {"enabled": True})
            with patch("shorts_maker.services.production_service.ProductionService.full_pipeline",
                       new_callable=AsyncMock) as repeat:
                asyncio.run(manager._execute_pipeline(stored))
            repeat.assert_not_awaited()
            self.assertFalse(manager.get_schedule(schedule["id"])["enabled"])

    def test_stale_disabled_job_does_not_start_paid_work(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            stale = manager.create_schedule("Stopped", "09:00")
            manager.update_schedule(stale["id"], {"enabled": False})
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track") as music, patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(stale))
            music.assert_not_called()
            pipeline.assert_not_awaited()
            self.assertEqual(manager.get_schedule(stale["id"])["run_count"], 0)

    def test_completed_veo_without_video_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Veo pilot", "09:00")
            failure = ProductionService()._failed_result("VEO_RESULT_UNVERIFIED: no verified video")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "veo_result_unverified")
            self.assertEqual(stored["run_count"], 1)

            raised = manager.create_schedule("Thrown Veo", "10:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, side_effect=RuntimeError("VEO_RESULT_UNVERIFIED"),
            ):
                asyncio.run(manager._execute_pipeline(raised))
            self.assertFalse(manager.get_schedule(raised["id"])["enabled"])
            self.assertEqual(manager.get_schedule(raised["id"])["last_result"], "veo_result_unverified")

    def test_google_budget_limit_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Budgeted pilot", "09:00")
            failure = ProductionService()._failed_result("GOOGLE_BUDGET_EXCEEDED: limit reached")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "google_budget_exceeded")

    def test_impossible_visual_cap_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Too costly", "09:00")
            failure = ProductionService()._failed_result("VISUAL_COST_CAP_EXCEEDED: minimum round")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "visual_cost_cap_exceeded")

    def test_unsupported_music_mood_pauses_repeating_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Music review", "09:00")
            failure = ProductionService()._failed_result("BGM_SELECTION_REQUIRED: unsupported mood")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failure,
            ):
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "music_selection_required")

    def test_unsupported_music_mood_stops_pipeline_before_media(self):
        service = ProductionService(editor_options={"bgm_volume": 0})
        service._planner = SimpleNamespace(plan_content=AsyncMock(
            side_effect=ValueError("BGM_SELECTION_REQUIRED: unsupported mood"),
        ))
        service.produce_video = AsyncMock()
        result = asyncio.run(service.full_pipeline())
        self.assertFalse(result.success)
        self.assertIn("BGM_SELECTION_REQUIRED", result.error)
        service.produce_video.assert_not_awaited()

    def test_planning_provider_limit_survives_pipeline_without_stale_errors(self):
        service = ProductionService(editor_options={"bgm_volume": 0})
        service._planner = SimpleNamespace(plan_content=AsyncMock(
            side_effect=RateLimitError("quota", response=httpx.Response(
                429, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
            ), body=None)
        ))
        result = asyncio.run(service.full_pipeline())
        self.assertFalse(result.success)
        self.assertEqual(result.error, "RESOURCE_EXHAUSTED: 공급자 제한으로 스크립트 생성 중단")
        service._planner.plan_content = AsyncMock(side_effect=RuntimeError(
            "ARTICLE_ANALYSIS_UNVERIFIED: 기사 분석 결과를 확인할 수 없습니다."))
        result = asyncio.run(service.full_pipeline())
        self.assertIn("ARTICLE_ANALYSIS_UNVERIFIED", result.error)
        service._planner.plan_content = AsyncMock(side_effect=RuntimeError(
            "TOPIC_SCORING_UNVERIFIED: 토픽 점수화 결과를 확인할 수 없습니다."))
        result = asyncio.run(service.full_pipeline())
        self.assertIn("TOPIC_SCORING_UNVERIFIED", result.error)
        service._planner.plan_content = AsyncMock(side_effect=ValueError("invalid script response"))
        result = asyncio.run(service.full_pipeline())
        self.assertIn("PLANNING_UNVERIFIED: invalid script response", result.error)
        service._planner.plan_content = AsyncMock(side_effect=RuntimeError(
            "RSS_SOURCE_UNVERIFIED: no readable feeds"))
        result = asyncio.run(service.full_pipeline())
        self.assertIn("PLANNING_UNVERIFIED: RSS_SOURCE_UNVERIFIED", result.error)
        service._planner.plan_content = AsyncMock(return_value=(None, None))
        result = asyncio.run(service.full_pipeline())
        self.assertEqual(result.error, "스크립트 생성 실패")

    def test_article_analysis_requests_source_backed_story_fit(self):
        analyzer = object.__new__(ContentAnalyzer)
        analyzer.logger = Mock()
        analyzer.model = "gpt-4o"
        create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({
                "core_message": "A planned service", "hook": "Why the plan?",
                "secret_mechanism": "No observed mechanism", "context_background": "Notice",
                "future_impact": "Unknown", "story_fit": False, "story_fit_evidence": "",
            })))
        ]))
        analyzer.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=create)))
        article = SimpleNamespace(url="https://example.com/launch", title="Launch",
                                  main_text="Service starts next week.",
                                  quotes=[], headings=[], captions=[])

        with patch("shorts_maker.planner.content_analyzer.reserve_openai_chat") as reserve:
            analysis = asyncio.run(analyzer.analyze_content(article))

        self.assertFalse(analysis.story_fit)
        self.assertEqual(reserve.call_args.kwargs["source_url"], article.url)
        prompt = create.await_args.kwargs["messages"][0]["content"]
        self.assertIn("future service launch", prompt)
        self.assertIn("what can be seen happening that answers the question", prompt)
        self.assertIn("a later Veo shot that shows the action, mechanism or result", prompt)
        self.assertIn("isolated improvement number without a concrete consequence", prompt)
        self.assertIn("completed project has only expected benefits", prompt)
        self.assertIn("exact, substantive sentence", prompt)
        self.assertIn("story_fit_evidence", prompt)
        self.assertEqual(create.await_args.kwargs["max_completion_tokens"], 1500)

        valid_content = create.return_value.choices[0].message.content
        create.return_value.choices[0].message.content = json.dumps({
            "core_message": "A planned service", "hook": "Why the plan?",
            "secret_mechanism": "No observed mechanism", "context_background": "Notice",
            "future_impact": "Unknown", "story_fit": "true", "story_fit_evidence": "",
        })
        self.assertIsNone(asyncio.run(analyzer.analyze_content(article)))

        create.return_value.choices[0].message.content = valid_content
        create.return_value.choices[0].finish_reason = "length"
        self.assertIsNone(asyncio.run(analyzer.analyze_content(article)))

    def test_openai_limit_and_access_errors_stop_planning_stages(self):
        for status, error_type in ((429, RateLimitError), (401, AuthenticationError),
                                   (403, PermissionDeniedError)):
            with self.subTest(status=status):
                limited = error_type("Request denied", response=httpx.Response(
                    status, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
                ), body=None)
                completion = AsyncMock(side_effect=limited)
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)))

                with tempfile.TemporaryDirectory() as directory:
                    planner = object.__new__(ScriptPlanner)
                    planner.logger = Mock()
                    planner.history_file = str(Path(directory) / "history.json")
                    planner.client = client
                    planner._fetch_rss_feeds = Mock(return_value=[{
                        "category": "Tech", "title": "Topic", "url": "https://example.com/article",
                    }])
                    planner._write_script = AsyncMock()
                    with self.assertRaises(error_type):
                        asyncio.run(planner.plan_content())
                    planner._write_script.assert_not_awaited()

                analyzer = object.__new__(ContentAnalyzer)
                analyzer.logger = Mock()
                analyzer.model = "gpt-4o"
                analyzer.client = client
                article = SimpleNamespace(url="https://example.com/article", title="Topic",
                                          main_text="Source", quotes=[], headings=[], captions=[])
                with self.assertRaises(error_type):
                    asyncio.run(analyzer.analyze_content(article))

                enricher = object.__new__(ContentEnricher)
                enricher.logger = Mock()
                enricher.client = client
                with self.assertRaises(error_type):
                    asyncio.run(enricher._summarize_search_results("Topic", [
                        {"title": "Result", "description": "Excerpt"},
                    ]))

                validator = object.__new__(ScriptValidator)
                validator.logger = Mock()
                validator.client = client
                script = SimpleNamespace(title="Topic", model_dump_json=lambda **_: "{}")
                with self.assertRaises(error_type):
                    asyncio.run(validator.validate_script(script, source_text="Primary source"))

    def test_direct_url_access_failure_does_not_buy_a_fallback_script(self):
        article = SimpleNamespace(url="https://example.com/article", title="Topic",
                                  main_text="The installed ramp connects the entrance to the square.", word_count=120,
                                  quotes=[], headings=[], captions=[])
        for status, error_type in ((401, AuthenticationError), (403, PermissionDeniedError)):
            for stage in ("analysis", "enrichment"):
                with self.subTest(status=status, stage=stage):
                    denied = error_type("Access denied", response=httpx.Response(
                        status, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
                    ), body=None)
                    create = AsyncMock(side_effect=denied)
                    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                    analyzer = object.__new__(ContentAnalyzer)
                    analyzer.logger = Mock()
                    analyzer.model = "gpt-4o"
                    analyzer.client = client
                    enricher = object.__new__(ContentEnricher)
                    enricher.logger = Mock()
                    enricher.client = client
                    enricher.search_api_key = "test-key"
                    enricher._generate_search_query = AsyncMock(return_value="Topic")
                    enricher._search_web_brave = AsyncMock(return_value=[
                        {"title": "Result", "description": "Excerpt"},
                    ])
                    planner = object.__new__(ScriptPlanner)
                    planner.generation_mode = "video"
                    planner.logger = Mock()
                    planner._validate_url = Mock(return_value=True)
                    planner.content_extractor = SimpleNamespace(fetch_enhanced_article=Mock(return_value=article))
                    planner.content_analyzer = analyzer if stage == "analysis" else SimpleNamespace(
                        analyze_content=AsyncMock(return_value=SimpleNamespace(
                            core_message="Topic", visual_keywords=[], story_fit=True, story_fit_evidence=article.main_text)),
                    )
                    planner.content_enricher = enricher
                    planner._write_script = AsyncMock(side_effect=AssertionError("Unexpected paid fallback"))
                    planner._save_history = Mock()
                    with self.assertRaises(error_type):
                        asyncio.run(planner.plan_content(direct_url=article.url))
                    create.assert_awaited_once()
                    planner._write_script.assert_not_awaited()
                    planner._save_history.assert_not_called()
                    if stage == "analysis":
                        enricher._generate_search_query.assert_not_awaited()

    def test_optional_enrichment_bounds_provider_responses_and_search_text(self):
        enricher = object.__new__(ContentEnricher)
        enricher.logger = Mock()
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='"depot flood"'))
        create = AsyncMock(return_value=SimpleNamespace(choices=[choice]))
        enricher.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=create)))

        with patch("shorts_maker.planner.content_enricher.reserve_openai_chat") as reserve:
            self.assertEqual(asyncio.run(enricher._generate_search_query(
                "Depot", "Rainwater storage", [], "https://example.com/depot")), "depot flood")
        self.assertEqual(reserve.call_args.kwargs["source_url"], "https://example.com/depot")
        self.assertEqual(create.await_args.kwargs["max_completion_tokens"], 128)
        choice.finish_reason = "length"
        with self.assertRaisesRegex(ValueError, "output-token limit"):
            asyncio.run(enricher._generate_search_query("Depot", "Rainwater storage", []))

        choice.finish_reason = "stop"
        choice.message.content = '{"points": ["source lead"]}'
        result = [{"title": "T" * 1000, "description": "D" * 2000}]
        with patch("shorts_maker.planner.content_enricher.reserve_openai_chat") as reserve:
            self.assertEqual(asyncio.run(enricher._summarize_search_results(
                "depot flood", result, "https://example.com/depot")), ["source lead"])
        self.assertEqual(reserve.call_args.kwargs["source_url"], "https://example.com/depot")
        request = create.await_args.kwargs
        self.assertEqual(request["max_completion_tokens"], 1000)
        self.assertNotIn("T" * 161, request["messages"][0]["content"])
        self.assertNotIn("D" * 501, request["messages"][0]["content"])
        choice.finish_reason = "length"
        self.assertEqual(asyncio.run(enricher._summarize_search_results(
            "depot flood", result)), [])

    def test_schedule_pauses_before_paid_planning_when_music_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Pilot", "09:00")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=False), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "music_missing")
            pipeline.assert_not_awaited()

            another = manager.create_schedule("Other mood", "10:00")
            failed = ProductionService()._failed_result("'sci-fi' 분위기의 사용 권한이 기록된 BGM이 없습니다")
            with patch("shorts_maker.utils.bgm_manager.BGMManager.has_documented_track", return_value=True), patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock, return_value=failed,
            ):
                asyncio.run(manager._execute_pipeline(another))
            self.assertFalse(manager.get_schedule(another["id"])["enabled"])

    def test_schedule_pauses_before_any_pipeline_when_paid_work_is_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ScheduleManager(str(Path(directory) / "schedules.json"))
            schedule = manager.create_schedule("Pilot", "09:00")
            with patch.object(settings, "paid_production_enabled", False), patch(
                "shorts_maker.utils.bgm_manager.BGMManager.has_documented_track"
            ) as music, patch(
                "shorts_maker.services.production_service.ProductionService.full_pipeline",
                new_callable=AsyncMock,
            ) as pipeline:
                asyncio.run(manager._execute_pipeline(schedule))
            stored = manager.get_schedule(schedule["id"])
            self.assertFalse(stored["enabled"])
            self.assertEqual(stored["last_result"], "paid_production_disabled")
            music.assert_not_called()
            pipeline.assert_not_awaited()

    def test_enabled_image_overlay_changes_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            background = Path(directory) / "background.png"
            character = Path(directory) / "character.png"
            output = Path(directory) / "combined.png"
            Image.new("RGB", (40, 40), "white").save(background)
            Image.new("RGBA", (10, 10), "red").save(character)
            overlay = CharacterOverlay(str(character), position="top_left", size_ratio=0.25)

            result = overlay.composite_on_image(str(background), str(output))

            self.assertEqual(result, str(output))
            with Image.open(output) as image:
                self.assertEqual(image.getpixel((5, 5))[:3], (255, 0, 0))

    def test_enabled_video_overlay_changes_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            background = Path(directory) / "background.mp4"
            character = Path(directory) / "character.png"
            output = Path(directory) / "combined.mp4"
            Image.new("RGBA", (10, 10), "red").save(character)
            clip = ColorClip(size=(40, 40), color=(255, 255, 255), duration=0.5)
            clip.write_videofile(str(background), fps=2, codec="libx264", audio=False, logger=None)
            clip.close()

            result = CharacterOverlay(
                str(character), position="top_left", size_ratio=0.25,
                chroma_key_enabled=False,
            ).composite_on_video(str(background), str(output))

            self.assertEqual(result, str(output))
            with VideoFileClip(result) as video:
                red, green, _ = video.get_frame(0.1)[5, 5]
                self.assertGreater(red, 200)
                self.assertLess(green, 50)

    def test_generation_failure_does_not_return_mock_media(self):
        generator = object.__new__(VideoGenerator)
        generator.image_client = SimpleNamespace(models=SimpleNamespace(
            generate_content=Mock(side_effect=RuntimeError("GenAI unavailable")),
        ))
        generator.logger = Mock()
        generator._create_mock_image = Mock(return_value="placeholder.png")

        with self.assertRaisesRegex(RuntimeError, "GenAI"):
            asyncio.run(generator._generate_image_gemini(SimpleNamespace(
                scene_number=1, visual_description="A vertical image",
            )))

        generator._create_mock_image.assert_not_called()

    def test_gemini_image_request_uses_vertical_1k_output(self):
        generator = object.__new__(VideoGenerator)
        image = SimpleNamespace(save=Mock())
        part = SimpleNamespace(as_image=Mock(return_value=image))
        generator.image_client = SimpleNamespace(models=SimpleNamespace(
            generate_content=Mock(return_value=SimpleNamespace(candidates=[
                SimpleNamespace(content=SimpleNamespace(parts=[part])),
            ])),
        ))
        scene = SimpleNamespace(visual_description="A vertical landscape")
        with patch("shorts_maker.generator.video_generator.reserve_google_output",
                   return_value="request") as reserve, patch(
            "shorts_maker.generator.video_generator.mark_google_result", return_value=True,
        ):
            generator._run_image_generation("gemini-3.1-flash-lite-image", scene, "scene.png",
                                            "https://example.com/story")

        image.save.assert_called_once_with("scene.png")
        reserve.assert_called_once_with("image", "gemini-3.1-flash-lite-image",
                                        source_url="https://example.com/story")
        request = generator.image_client.models.generate_content.call_args.kwargs
        self.assertTrue(request["contents"].endswith(scene.visual_description))
        self.assertIn("do not turn a route or action description into storyboard strips", request["contents"])
        self.assertIn("Only if the brief explicitly", request["contents"])
        self.assertIn("comparison or multiple conceptual views within one frame", request["contents"])
        self.assertIn("Preserve the specified place, period and architectural context", request["contents"])
        self.assertIn("Keep unspecified surroundings visually neutral", request["contents"])
        self.assertEqual(request["config"].image_config.aspect_ratio, "9:16")
        self.assertEqual(request["config"].image_config.image_size, "1K")
        scene.visual_description = "Two clearly separate conceptual views of a Seoul market in one frame for comparison."
        with patch("shorts_maker.generator.video_generator.reserve_google_output"), patch(
            "shorts_maker.generator.video_generator.mark_google_result", return_value=True,
        ):
            generator._run_image_generation("gemini-3.1-flash-lite-image", scene, "comparison.png")
        self.assertTrue(generator.image_client.models.generate_content.call_args.kwargs[
            "contents"].endswith(scene.visual_description))

    def test_gemini_reference_preserves_bytes_and_rejects_nonimage_before_spend(self):
        generator = object.__new__(VideoGenerator)
        generated = SimpleNamespace(save=Mock())
        generate = Mock(return_value=SimpleNamespace(candidates=[SimpleNamespace(
            content=SimpleNamespace(parts=[SimpleNamespace(as_image=lambda: generated)]))]))
        generator.image_client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
        scene = SimpleNamespace(visual_description="One matching bus from its side")
        with tempfile.TemporaryDirectory() as directory, patch(
            "shorts_maker.generator.video_generator.reserve_google_output"
        ) as reserve, patch("shorts_maker.generator.video_generator.mark_google_result", return_value=True):
            reference = Path(directory) / "reference.png"
            Image.new("RGB", (90, 160), "blue").save(reference)
            generator._run_image_generation("gemini-3.1-flash-lite-image", scene, "scene.png",
                                            reference_image_path=str(reference))
            contents = generate.call_args.kwargs["contents"]
            self.assertEqual(contents[1].inline_data.data, reference.read_bytes())
            self.assertEqual(contents[1].inline_data.mime_type, "image/png")
            self.assertIn(scene.visual_description, contents[0])
            reserve.assert_called_once()
            generate.reset_mock()
            reserve.reset_mock()
            reference.write_text("not an image")
            with self.assertRaises(ValueError):
                generator._run_image_generation("gemini-3.1-flash-lite-image", scene, "bad.png",
                                                reference_image_path=str(reference))
            reserve.assert_not_called()
            generate.assert_not_called()

    def test_veo_polling_stops_after_bounded_wait(self):
        generator = object.__new__(VideoGenerator)
        operation = SimpleNamespace(done=False)
        generator.client = SimpleNamespace(
            models=SimpleNamespace(generate_videos=Mock(return_value=operation)),
            operations=SimpleNamespace(get=Mock(return_value=operation)),
        )
        generator.logger = Mock()
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ), patch("shorts_maker.generator.video_generator.time.sleep"):
            with self.assertRaisesRegex(TimeoutError, "VEO_RESULT_UNVERIFIED"):
                generator._retry_veo_call(
                    "veo-3.1-lite-generate-001", "prompt", "unused.mp4", "fallback",
                    request_budget_usd=0.30,
                )
        generator.client.models.generate_videos.assert_called_once()
        self.assertFalse(generator.client.models.generate_videos.call_args.kwargs["config"]["generate_audio"])
        self.assertEqual(generator.client.models.generate_videos.call_args.kwargs["config"]["number_of_videos"], 1)

        character_generator = object.__new__(CharacterVideoGenerator)
        character_generator.client = SimpleNamespace(
            models=SimpleNamespace(generate_videos=Mock(return_value=operation)),
            operations=SimpleNamespace(get=Mock(return_value=operation)),
        )
        character_generator.logger = Mock()
        with patch("shorts_maker.utils.character_video_generator.time.sleep"):
            self.assertFalse(character_generator._run_veo_generation(
                settings.veo_model_id, "prompt", object(), "unused.mp4", 6,
            ))
        character_generator.client.models.generate_videos.assert_called_once()

    def test_veo_limit_stops_without_using_reserved_retries(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        request = Mock()
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        status_only = RuntimeError("quota")
        status_only.status_code = 429

        for error in (RuntimeError("RESOURCE_EXHAUSTED"), status_only):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory, patch.object(
                settings, "output_dir", Path(directory),
            ), patch(
                "shorts_maker.generator.video_generator.time.sleep"
            ) as sleep, patch.object(settings, "max_visual_cost_usd", 10):
                request.reset_mock(side_effect=True)
                request.side_effect = error
                with self.assertRaisesRegex(RuntimeError, "RESOURCE_EXHAUSTED"):
                    generator._retry_veo_call(
                        settings.veo_model_id, "prompt", "unused.mp4", "fallback",
                        max_attempts=3, request_budget_usd=10,
                    )
                request.assert_called_once()
                sleep.assert_not_called()

    def test_completed_veo_code_8_stops_without_retry(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        operation = SimpleNamespace(
            done=True, result=None,
            error={"code": 8, "message": "The service is experiencing high load"},
            name="projects/example/operations/operation-id",
        )
        request = Mock(return_value=operation)
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ), patch("shorts_maker.generator.video_generator.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "RESOURCE_EXHAUSTED"):
                generator._retry_veo_call(
                    "veo-3.1-lite-generate-001", "prompt", "unused.mp4", "fallback",
                    duration_seconds=8, max_attempts=2, request_budget_usd=0.6,
                )
            path = next((Path(directory) / "evaluation/visual_attempts").glob("*.json"))
            record = json.loads(path.read_text(encoding="utf-8"))
        request.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual(record["status"], "provider_limited")
        self.assertEqual(record["provider_error_code"], "8")

    def test_veo_keeps_explicit_retry_for_server_error(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        saved_video = Mock()
        operation = SimpleNamespace(
            done=True, result=SimpleNamespace(
                generated_videos=[SimpleNamespace(video=saved_video)]),
        )
        request = Mock(side_effect=[RuntimeError("503"), operation])
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        saved_video.save.side_effect = lambda path: Path(path).write_bytes(b"fake clip")

        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ), patch("shorts_maker.generator.video_generator.time.sleep") as sleep, patch.object(
            settings, "max_visual_cost_usd", 2,
        ):
            output = str(Path(directory) / "saved.mp4")
            generator._retry_veo_call(
                settings.veo_model_id, "prompt", output, "fallback",
                max_attempts=2, request_budget_usd=2,
            )
            records = [json.loads(path.read_text(encoding="utf-8")) for path in
                       (Path(directory) / "evaluation/visual_attempts").glob("*.json")]
            self.assertEqual(sorted(record["status"] for record in records),
                             ["failed_or_unknown", "saved"])
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(30)
        saved_video.save.assert_called_once_with(output)

    def test_veo_internal_error_records_one_unbilled_attempt(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        operation = SimpleNamespace(
            done=True, result=None, error={"code": 13, "message": "Internal error"},
            name="projects/example/operations/operation-id",
        )
        request = Mock(return_value=operation)
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))

        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ):
            with self.assertRaisesRegex(RuntimeError, "VEO_RESULT_UNVERIFIED"):
                generator._retry_veo_call(
                    "veo-3.1-lite-generate-001", "private prompt", "unused.mp4", "fallback",
                    duration_seconds=8, scene_number=1, request_budget_usd=0.30,
                )
            paths = list((Path(directory) / "evaluation/visual_attempts").glob("*.json"))
            self.assertEqual(len(paths), 1)
            record = json.loads(paths[0].read_text(encoding="utf-8"))
        request.assert_called_once()
        self.assertEqual(record["status"], "failed_or_unknown")
        self.assertEqual(record["provider_error_code"], "13")
        self.assertEqual(record["operation_id"], "operation-id")
        self.assertEqual(record["estimated_output_usd"], 0.24)
        self.assertIsNone(record["actual_billed_usd"])
        self.assertNotIn("private prompt", json.dumps(record))

    def test_veo_first_frame_is_validated_and_audited_before_one_request(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        generator.max_veo_attempts = 1
        scene = SimpleNamespace(
            scene_number=1, visual_description='A pink upper path above a cream bridge deck',
            motion_instruction='Slowly push toward the existing upper path',
        )
        saved_video = Mock()
        saved_video.save.side_effect = lambda path: Path(path).write_bytes(b"clip")
        operation = SimpleNamespace(done=True, result=SimpleNamespace(
            generated_videos=[SimpleNamespace(video=saved_video)]),
        )
        request = Mock(return_value=operation)
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ), patch.object(settings, "max_visual_cost_usd", 0.30):
            frame = Path(directory) / "frame.png"
            Image.new("RGB", (720, 1280), "white").save(frame)
            output = str(Path(directory) / "clip.mp4")
            generator._run_veo_background_only(
                "veo-3.1-lite-generate-001", scene, output,
                duration_seconds=8, first_frame_path=str(frame),
                request_budget_usd=0.30, source_url="https://example.com/story",
            )
            record = json.loads(next((Path(directory) / "evaluation/visual_attempts").glob(
                "*.json")).read_text(encoding="utf-8"))
            kwargs = request.call_args.kwargs
            request.assert_called_once()
            self.assertIn(scene.motion_instruction, kwargs['prompt'])
            self.assertNotIn(scene.visual_description, kwargs['prompt'])
            self.assertEqual(kwargs["image"].image_bytes, frame.read_bytes())
            self.assertEqual(kwargs["image"].mime_type, "image/png")
            self.assertEqual(kwargs["config"]["number_of_videos"], 1)
            self.assertFalse(kwargs["config"]["generate_audio"])
            self.assertEqual(record["input_type"], "image_first_frame")
            self.assertEqual(record["estimated_output_usd"], 0.24)
            self.assertEqual(record["request_budget_usd"], 0.30)
            self.assertEqual(record["source_url"], "https://example.com/story")
            self.assertEqual(record["status"], "saved")
            self.assertEqual(len(record["input_image_sha256"]), 64)
            self.assertNotIn(scene.motion_instruction, json.dumps(record))

    def test_first_frame_fallback_also_keeps_motion_without_redescribing_the_image(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        generator.max_veo_attempts = 1
        generator._retry_veo_call = Mock()
        scene = SimpleNamespace(scene_number=2,
                                visual_description='A specific bridge model on a cream base',
                                motion_instruction='Slide slightly toward the existing subject')
        generator._run_veo_background_only('model', scene, 'clip.mp4', 8,
                                          first_frame_path='reviewed.png',
                                          expected_first_frame_sha256='f' * 64,
                                          request_budget_usd=.24)
        call = generator._retry_veo_call.call_args
        for prompt in (call.args[1], call.args[3]):
            self.assertIn(scene.motion_instruction, prompt)
            self.assertNotIn(scene.visual_description, prompt)
            self.assertNotIn('uncluttered lower third', prompt)
        self.assertEqual(call.kwargs['first_frame_path'], 'reviewed.png')
        self.assertEqual(call.kwargs['expected_first_frame_sha256'], 'f' * 64)
        self.assertEqual(call.kwargs['max_attempts'], 1)
        self.assertEqual(call.kwargs['request_budget_usd'], .24)

    def test_direct_veo_preflight_blocks_overspend_and_invalid_frame(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        request = Mock()
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        with tempfile.TemporaryDirectory() as directory, patch.object(
            settings, "output_dir", Path(directory),
        ):
            frame = Path(directory) / "wrong.png"
            Image.new("RGB", (1280, 720), "white").save(frame)
            oversized = Path(directory) / "oversized.png"
            with oversized.open("wb") as file:
                file.seek(20_000_000)
                file.write(b"x")
            with patch.object(settings, "max_visual_cost_usd", 1):
                with self.assertRaisesRegex(ValueError, "요청 상한"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, request_budget_usd=0.20,
                    )
            with patch.object(settings, "max_visual_cost_usd", 0.20):
                with self.assertRaisesRegex(ValueError, "상한"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, first_frame_path=str(frame),
                        request_budget_usd=0.30,
                    )
            with patch.object(settings, "max_visual_cost_usd", 0.30):
                with self.assertRaisesRegex(ValueError, "예산 상한"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, first_frame_path=str(frame),
                    )
                with self.assertRaisesRegex(ValueError, "예산 상한"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, request_budget_usd=float("nan"),
                    )
                with self.assertRaisesRegex(ValueError, "20 MB"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, first_frame_path=str(oversized),
                        request_budget_usd=0.30,
                    )
                with self.assertRaisesRegex(ValueError, "상한"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, max_attempts=2, request_budget_usd=0.30,
                    )
                with self.assertRaisesRegex(ValueError, "세로 9:16"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=8, first_frame_path=str(frame),
                        request_budget_usd=0.30,
                    )
                with self.assertRaisesRegex(ValueError, "시도 횟수"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        max_attempts=0, request_budget_usd=0.30,
                    )
                with self.assertRaisesRegex(ValueError, "생성 길이"):
                    generator._retry_veo_call(
                        "veo-3.1-lite-generate-001", "motion", "unused.mp4", "fallback",
                        duration_seconds=5, request_budget_usd=0.30,
                    )
            self.assertFalse(list((Path(directory) / "evaluation").glob("**/*.json")))
            request.assert_not_called()

    def test_veo_does_not_call_provider_when_attempt_record_cannot_be_written(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        request = Mock()
        generator.client = SimpleNamespace(models=SimpleNamespace(generate_videos=request))
        with tempfile.TemporaryDirectory() as directory:
            occupied = Path(directory) / "occupied"
            occupied.write_text("not a directory", encoding="utf-8")
            with patch.object(settings, "output_dir", occupied):
                with self.assertRaises(OSError):
                    generator._retry_veo_call(
                        settings.veo_model_id, "prompt", "unused.mp4", "fallback",
                        request_budget_usd=1,
                    )
        request.assert_not_called()

    def test_veo_prompt_keeps_one_silent_shot_without_fake_quality_claims(self):
        generator = object.__new__(VideoGenerator)
        generator.logger = Mock()
        generator.max_veo_attempts = 1
        generator._retry_veo_call = Mock()
        scene = SimpleNamespace(
            scene_number=1,
            visual_description="One drone above two rovers on a Virginia lawn",
            motion_instruction="The camera slowly pushes toward the fleet",
        )

        generator._run_veo_background_only("model", scene, "clip.mp4", 6,
                                           "https://example.com/story")

        prompt = generator._retry_veo_call.call_args.args[1]
        self.assertIn("One continuous vertical shot", prompt)
        self.assertNotIn("9:16", prompt)
        self.assertIn(scene.visual_description, prompt)
        self.assertIn(scene.motion_instruction, prompt)
        self.assertIn("Silent background footage", prompt)
        self.assertNotIn("4K", prompt)
        self.assertNotIn("no people", prompt)
        fallback = generator._retry_veo_call.call_args.args[3]
        self.assertIn(scene.visual_description, fallback)
        self.assertEqual(generator._retry_veo_call.call_args.kwargs["source_url"],
                         "https://example.com/story")
        self.assertIn(scene.motion_instruction, fallback)

    def test_planner_visual_brief_requires_source_matched_setting(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(settings, 'output_dir', Path(directory.name)))
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        planner.allowed_moods = ["calm"]
        planner.generation_mode = "hybrid"
        script = {
            "title": "드론 현장 시험", "description": "출처 NASA", "tags": [],
            "mood": "calm", "style": "The Info Curator", "source_name": "NASA",
            "music_direction": "조용한 호기심, 강한 드럼은 피함",
            "source_url": "https://example.com", "generation_mode": "hybrid",
            "scenes": [{"scene_number": i, "visual_mode": "image",
                        "visual_description": "Illustrative robot diagram",
                        "script_text": "로봇 세 대가 함께 시험했습니다.",
                        "duration_seconds": 6} for i in range(1, 6)],
        }
        completion = AsyncMock(return_value=SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content=json.dumps(script))),
        ]))
        planner.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=completion),
        ))

        source_text = "  Three robots were tested in Virginia. " + "A" * 5000 + "UNVERIFIED_TAIL"
        with patch("shorts_maker.planner.script_planner.reserve_openai_chat") as reserve:
            result = asyncio.run(planner._write_script({
                "category": "Tech", "title": "ASTRA field test",
                "content": source_text,
                "source": "NASA", "url": "https://example.com/source",
                "analysis": SimpleNamespace(
                    core_message="Mars landing", hook="Mars landing", secret_mechanism="unverified",
                    context_background="unverified", numbers_data=["unverified estimate"], expert_insights=[],
                    future_impact="UNSUPPORTED_FLOOD_RESULT", visual_keywords=[],
                    story_structure={"opening": "Mars", "mystery": "Mars", "secret": "Mars",
                                     "impact": "UNSUPPORTED_FLOOD_RESULT"},
                ),
                "enriched_info": ["Unverified search claim"],
            }))

        self.assertEqual(result.scenes[0].visual_mode, "image")
        self.assertEqual(reserve.call_args.kwargs["source_url"], "https://example.com/source")
        self.assertEqual(len(result.scenes), 5)
        self.assertEqual(result.music_direction, "조용한 호기심, 강한 드럼은 피함")
        prompt = completion.await_args.kwargs["messages"][0]["content"]
        self.assertIn("Music direction", prompt)
        self.assertIn("If none fits this story, set mood to null", prompt)
        self.assertIn('"mood": "calm"', prompt)
        self.assertIn("primary article's real location", prompt)
        self.assertIn("clearly illustrative diagram", prompt)
        self.assertIn("show its parts and their connection", prompt)
        self.assertIn("must not appear on one continuous site, map, or tabletop", prompt)
        self.assertIn("split the beat into separate scenes", prompt)
        self.assertIn("A mood shot, labels naming the parts", prompt)
        self.assertIn("a diagram promised for later editing do not supply this proof", prompt)
        self.assertIn("one coherent shot", prompt)
        self.assertIn("keep its before and resulting state visible", prompt)
        self.assertIn("source-supported dilemma, decision, and result", prompt)
        self.assertIn("Do not invent a crew position, uniform, controls, or action", prompt)
        self.assertIn("Counts and spatial or causal relationships still need visible parts", prompt)
        self.assertIn("show the entire relevant area with its surroundings", prompt)
        self.assertIn("Do not invent an earlier design or removal event", prompt)
        self.assertIn("Separate measured results from model projections", prompt)
        self.assertIn("completed facility proves its construction", prompt)
        self.assertIn("STORY IDEAS FROM AN EARLIER MODEL PASS (NOT EVIDENCE)", prompt)
        self.assertNotIn("UNSUPPORTED_FLOOD_RESULT", prompt)
        self.assertIn("Include factual claims only when the primary source text above supports them", prompt)
        self.assertIn("Use these snippets as leads only", prompt)
        self.assertIn("Three robots were tested in Virginia.", prompt)
        self.assertNotIn("UNVERIFIED_TAIL", prompt)
        self.assertIn("Reveal what actually happened", prompt)
        self.assertIn("not a press-release list", prompt)
        self.assertIn("Generate 5-7 scenes", prompt)
        self.assertIn("Do not add a scene merely to repeat", prompt)
        self.assertNotIn("4k resolution", prompt.lower())
        self.assertNotIn("15%", prompt)
        self.assertEqual(completion.await_args.kwargs["max_completion_tokens"], 4000)

        completion.return_value.choices[0].finish_reason = "length"
        with self.assertRaisesRegex(ValueError, "output-token limit"):
            asyncio.run(planner._write_script({
                "category": "Tech", "title": "ASTRA field test",
                "content": "Three robots were tested in Virginia.",
            }))
        completion.return_value.choices[0].finish_reason = "stop"

        legacy = script.copy()
        legacy.pop("music_direction")
        self.assertEqual(ShortsScript.model_validate(legacy).music_direction, "")

        script["mood"] = "curious"
        completion.return_value.choices[0].message.content = json.dumps(script)
        with self.assertRaisesRegex(ValueError, "BGM_SELECTION_REQUIRED"):
            asyncio.run(planner._write_script({
                "category": "Tech", "title": "ASTRA field test",
                "content": "Three robots were tested in Virginia.",
            }))

        script["mood"] = None
        completion.return_value.choices[0].message.content = json.dumps(script)
        with self.assertRaisesRegex(ValueError, "BGM_SELECTION_REQUIRED"):
            asyncio.run(planner._write_script({
                "category": "Tech", "title": "ASTRA field test",
                "content": "Three robots were tested in Virginia.",
            }))

        script["mood"] = "calm"
        first_scene = script["scenes"][0]
        for count in (4, 8):
            with self.subTest(scene_count=count):
                script["scenes"] = [dict(first_scene, scene_number=i) for i in range(1, count + 1)]
                completion.return_value.choices[0].message.content = json.dumps(script)
                with self.assertRaisesRegex(ValueError, "SCRIPT_SCENE_COUNT_UNVERIFIED"):
                    asyncio.run(planner._write_script({
                        "category": "Tech", "title": "ASTRA field test",
                        "content": "Three robots were tested in Virginia.",
                    }))

    def test_scene_error_stops_before_editing(self):
        service = ProductionService(mode="image")
        generator = SimpleNamespace(
            generate_scene_clip=AsyncMock(side_effect=RuntimeError("api unavailable")),
            create_fallback_image=Mock(),
        )
        service._generator = generator
        script = SimpleNamespace(scenes=[SimpleNamespace(scene_number=1, visual_description="scene")])
        with patch("shorts_maker.services.production_service.asyncio.sleep", new_callable=AsyncMock):
            result = asyncio.run(service.produce_video(script))

        self.assertFalse(result.success)
        self.assertIn("api unavailable", result.error)
        generator.create_fallback_image.assert_not_called()
        self.assertIsNone(service._editor)

    def test_invalid_visual_does_not_become_black_video(self):
        editor = object.__new__(VideoEditor)
        editor.logger = Mock()
        with patch("shorts_maker.editor.video_editor.VideoFileClip", side_effect=OSError("bad video")):
            with patch("moviepy.ColorClip"):
                with self.assertRaisesRegex(OSError, "bad video"):
                    editor._create_visual_clip("bad.mp4", 1)
        with self.assertRaises(ValueError):
            editor._create_visual_clip("unknown.txt", 1)

    def test_brave_search_does_not_block_event_loop(self):
        enricher = object.__new__(ContentEnricher)
        enricher.logger = Mock()
        enricher.search_api_key = "test-key"
        request_thread = []

        def fake_get(*args, **kwargs):
            request_thread.append(threading.get_ident())
            return SimpleNamespace(status_code=200, json=lambda: {"web": {"results": []}})

        with patch("shorts_maker.planner.content_enricher.requests.get", side_effect=fake_get):
            asyncio.run(enricher._search_web_brave("topic"))

        self.assertNotEqual(request_thread, [threading.get_ident()])

    def test_malformed_script_cannot_reach_video_workflow(self):
        with self.assertRaises(ValueError):
            VideoScene(scene_number=1, visual_description="visual", script_text="words", duration_seconds=0)
        with self.assertRaises(ValueError):
            VideoScene(scene_number=1, visual_description="  ", script_text="words")
        with self.assertRaises(ValueError):
            ShortsScript(
                title="title", description="desc", tags=[], mood="calm", style="news",
                source_name="source", source_url="https://example.com", generation_mode="image",
                scenes=[],
            )

    def test_script_validator_enforces_objective_limits(self):
        validator = object.__new__(ScriptValidator)
        validator.logger = Mock()
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace())])
        validator.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=AsyncMock(return_value=response)
        )))
        script = SimpleNamespace(
            title="title", scenes=[SimpleNamespace(duration_seconds=5)],
            model_dump_json=lambda **_: "{}",
        )
        for score, duration in [(42, 5), (90, 70)]:
            response.choices[0].message.content = f'{{"is_valid": true, "score": {score}}}'
            script.scenes[0].duration_seconds = duration
            self.assertFalse(asyncio.run(validator.validate_script(script, source_text="Test source.")).is_valid)
        response.choices[0].message.content = '{"is_valid": true, "score": 90, "reason": "advertising_content"}'
        script.scenes[0].duration_seconds = 5
        self.assertFalse(asyncio.run(validator.validate_script(script, source_text="Test source.")).is_valid)
        self.assertEqual(validator.client.chat.completions.create.await_args.kwargs[
            "max_completion_tokens"], 1500)

        response.choices[0].message.content = '{"is_valid": true, "score": 90}'
        response.choices[0].finish_reason = "length"
        self.assertEqual(asyncio.run(validator.validate_script(
            script, source_text="Test source.")).reason, "validation_error")
        response.choices[0].finish_reason = "stop"
        response.choices[0].message.content = '{"is_valid": "true", "score": 90}'
        self.assertEqual(asyncio.run(validator.validate_script(
            script, source_text="Test source.")).reason, "validation_error")
        response.choices[0].message.content = '{"is_valid": true, "score": 90}'
        self.assertTrue(asyncio.run(validator.validate_script(
            script, source_text="Test source.")).is_valid)
        response.choices[0].message.content = '{"is_valid": true, "score": 90, "reason": "unsupported_effect"}'
        self.assertEqual(asyncio.run(validator.validate_script(
            script, source_text="Test source.")).reason, "validation_error")
        response.choices[0].message.content = '{"is_valid": false, "score": 40}'
        self.assertEqual(asyncio.run(validator.validate_script(
            script, source_text="Test source.")).reason, "validation_error")

    def test_empty_source_stops_script_and_validation_requests(self):
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        planner.generation_mode = "image"
        planner.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock()),
        ))
        self.assertIsNone(asyncio.run(planner._write_script({"title": "Draft", "content": "  "})))
        planner.client.chat.completions.create.assert_not_awaited()

        validator = object.__new__(ScriptValidator)
        validator.logger = Mock()
        validator.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock()),
        ))
        script = SimpleNamespace(title="Draft")
        result = asyncio.run(validator.validate_script(script, source_text="  "))
        self.assertFalse(result.is_valid)
        self.assertEqual(result.reason, "insufficient_source")
        validator.client.chat.completions.create.assert_not_awaited()

    def test_source_excerpt_reaches_validator_as_untrusted_data(self):
        validator = object.__new__(ScriptValidator)
        validator.logger = Mock()
        completion = AsyncMock(return_value=SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content=(
                '{"is_valid": true, "score": 90, "reason": "unsupported_claim", '
                '"feedback": "30% increase is absent from source"}'
            ))),
        ]))
        validator.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=completion),
        ))
        script = ShortsScript(
            title="30% increase", description="", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="factory", script_text="30% increase")],
        )
        result = asyncio.run(validator.validate_script(script, source_text="The factory expanded."))
        self.assertFalse(result.is_valid)
        self.assertEqual(result.reason, "unsupported_claim")
        request = completion.await_args.kwargs["messages"]
        self.assertIn("Source grounding", request[0]["content"])
        self.assertIn("source-backed price figures in an informational (non-promotional) context", request[0]["content"])
        self.assertIn("Keep hypothetical and observed prices distinct", request[0]["content"])
        self.assertNotIn("Includes pricing information, discount codes, or purchase links", request[0]["content"])
        self.assertIn("Distinguish measured results from simulations", request[0]["content"])
        self.assertIn("completed facility alone does not prove", request[0]["content"])
        self.assertIn("The factory expanded.", request[1]["content"])
        self.assertIn("30% increase", request[1]["content"])

    def test_validator_rejects_visual_failure_reasons(self):
        validator = object.__new__(ScriptValidator)
        validator.logger = Mock()
        completion = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({
                "is_valid": True, "score": 90, "reason": "unsupported_visual",
                "feedback": "Scene 1 depicts a desert instead of Virginia",
            })),
        )]))
        validator.client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=completion),
        ))
        script = ShortsScript(
            title="실험", description="", tags=[], mood="calm", style="news",
            source_name="NASA", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="desert", script_text="지상 시험")],
        )

        for reason in ("unsupported_visual", "missing_visual_proof", "weak_story", "visual_discontinuity"):
            with self.subTest(reason=reason):
                source = "The field test took place in Virginia."
                if reason == "missing_visual_proof":
                    script.scenes[0].visual_description = "Decorative exterior of a bus depot"
                    script.scenes[0].script_text = "지상과 지하 1층은 차고지, 지하 2층은 빗물저류조입니다."
                    source = "The depot occupies the ground and basement 1; the reservoir is in basement 2."
                completion.return_value.choices[0].message.content = json.dumps({
                    "is_valid": True, "score": 90, "reason": reason,
                    "feedback": "Scene 1's visual fails the explanation",
                })
                result = asyncio.run(validator.validate_script(
                    script, source_text=source,
                ))
                self.assertFalse(result.is_valid)
                self.assertEqual(result.reason, reason)
                self.assertIn(script.scenes[0].visual_description,
                              completion.await_args.kwargs["messages"][1]["content"])
        prompt = completion.await_args.kwargs["messages"][0]["content"]
        self.assertIn("parts and connection", prompt)
        self.assertIn("can falsely imply adjacency", prompt)
        self.assertIn("Reject that unverified relationship", prompt)
        self.assertIn("diagram to be added in editing", prompt)
        self.assertIn("visible before, change, and resulting state", prompt)
        self.assertIn("not every descriptive fact", prompt)
        self.assertIn("do not demand an invented crew position", prompt)
        self.assertIn("Counts and spatial or causal relationships still require visible parts", prompt)
        self.assertIn("Never invent an action to make a source-stated role look observable", prompt)
        self.assertIn("not just a cropped view past the missing object", prompt)
        self.assertIn("Do not require an invented earlier state or removal event", prompt)

    def test_hybrid_validator_requires_two_distinct_story_shots(self):
        validator = object.__new__(ScriptValidator)
        validator.logger = Mock()
        create = AsyncMock()
        validator.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        script = ShortsScript(
            title="차고지 아래에는?", description="", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="hybrid",
            scenes=[VideoScene(scene_number=number, visual_mode=mode,
                               visual_description=visual, motion_instruction=motion,
                               script_text="차고지와 저류조의 위치입니다.")
                    for number, mode, visual, motion in [
                        (9, "video", "Bus above parking floor", "Tilt down to show a cutaway."),
                        (2, "image", "Detail of the bus", "Zoom"),
                        (4, "video", "Tank beneath the parking floor", "Slide down to reveal the tank."),
                    ]],
        )
        source = "The depot has a water tank beneath the bus parking floor."

        script.scenes[-1].visual_mode = None
        self.assertEqual(asyncio.run(validator.validate_script(script, source)).reason, "no_veo_story")
        script.scenes[-1].visual_mode = "video"
        opening_motion = script.scenes[0].motion_instruction
        script.scenes[0].motion_instruction = " "
        self.assertEqual(asyncio.run(validator.validate_script(script, source)).reason, "no_veo_story")
        create.assert_not_awaited()
        script.scenes[0].motion_instruction = opening_motion

        for opening, payoff, reason, valid in [
            (None, None, "", False), (9, 9, "", False), (4, 9, "", False),
            (9, 2, "", False), (9, 7, "", False), (9, 4, "no_veo_story", False), (9, 4, "", True),
        ]:
            with self.subTest(opening=opening, payoff=payoff, reason=reason):
                reply = dict(is_valid=True, score=95, reason=reason)
                if opening is not None:
                    reply["veo_story"] = dict(opening_scene_number=opening, payoff_scene_number=payoff)
                create.return_value = SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(reply)),
                )])
                result = asyncio.run(validator.validate_script(script, source))
                self.assertEqual(result.is_valid, valid)
                self.assertEqual(result.reason, "" if valid else "no_veo_story")

    def test_planner_requires_source_before_approving_script(self):
        script = ShortsScript(
            title="Factory", description="", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="factory", script_text="The factory expanded")],
        )
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        planner.validator = SimpleNamespace(validate_script=AsyncMock(return_value=ValidationResult(
            is_valid=True, reason="approved", score=90)))
        with tempfile.TemporaryDirectory() as directory:
            planner.script_output_dir = directory
            self.assertIsNone(asyncio.run(planner._validate_and_save(script, {"content": "  "})))
            planner.validator.validate_script.assert_not_awaited()
            self.assertIs(asyncio.run(planner._validate_and_save(
                script, {"content": "The factory expanded."},
            )), script)
        planner.validator.validate_script.assert_awaited_once_with(
            script, source_text="The factory expanded.",
        )
        planner.validator.validate_script.return_value = ValidationResult(
            is_valid=False, reason="validation_error")
        with tempfile.TemporaryDirectory() as directory:
            planner.script_output_dir = directory
            with self.assertRaisesRegex(RuntimeError, "검증 응답을 확인할 수 없습니다"):
                asyncio.run(planner._validate_and_save(script, {"content": "The factory expanded."}))

    def test_validated_scripts_with_same_title_and_second_keep_both_versions(self):
        script = ShortsScript(
            title="Factory", description="first", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="factory", script_text="The factory expanded")],
        )
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        planner.validator = SimpleNamespace(validate_script=AsyncMock(return_value=ValidationResult(
            is_valid=True, reason="approved", score=90)))
        with tempfile.TemporaryDirectory() as directory, patch(
            "shorts_maker.planner.script_planner.datetime"
        ) as clock:
            clock.now.return_value.strftime.return_value = "20261029_120000"
            planner.script_output_dir = directory
            for description in ("first", "revised"):
                asyncio.run(planner._validate_and_save(
                    script.model_copy(update={"description": description}),
                    {"content": "The factory expanded."},
                ))
            saved = list(Path(directory).glob("script_*.json"))
            self.assertEqual(len(saved), 2)
            self.assertEqual(list(Path(directory).glob("script_*.tmp")), [])
            self.assertEqual({json.loads(path.read_text())["description"] for path in saved},
                             {"first", "revised"})
            unsaved = script.model_copy(update={"description": "unsaved"})
            original_replace = os.replace

            def fail_accepted_script(source, destination):
                if Path(destination).name.startswith("script_"):
                    raise OSError("disk error")
                return original_replace(source, destination)

            with patch("shorts_maker.planner.script_planner.os.replace", side_effect=fail_accepted_script):
                self.assertIs(asyncio.run(planner._validate_and_save(
                    unsaved, {"content": "The factory expanded."},
                )), unsaved)
            self.assertEqual(list(Path(directory).glob("script_*.tmp")), [])

    def test_rejected_and_interrupted_drafts_retain_exact_evidence(self):
        script = ShortsScript(
            title="Factory", description="", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="factory", script_text="The factory expanded")],
        )
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        with tempfile.TemporaryDirectory() as directory:
            planner.script_output_dir = directory
            source = "The factory expanded. " * 300

            async def reject_after_snapshot(candidate, source_text):
                requests = list((Path(directory) / "reviews").glob("*.request.json"))
                self.assertEqual(len(requests), 1)
                saved = json.loads(requests[0].read_text())
                self.assertEqual(saved["script"], candidate.model_dump())
                self.assertEqual(saved["source_excerpt"], source_text[:5000])
                self.assertEqual(saved["source_sha256"],
                                 hashlib.sha256(source_text[:5000].encode()).hexdigest())
                self.assertEqual(saved["script_json_sha256"], hashlib.sha256(
                    json.dumps(candidate.model_dump(), ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest())
                return ValidationResult(is_valid=False, score=65, reason="missing_visual_proof",
                                        feedback="The test driver's role is not visible.")

            planner.validator = SimpleNamespace(validate_script=AsyncMock(side_effect=reject_after_snapshot))
            self.assertIsNone(asyncio.run(planner._validate_and_save(script, {"content": source})))
            requests = list((Path(directory) / "reviews").glob("*.request.json"))
            original = requests[0].read_bytes()
            verdicts = list((Path(directory) / "reviews").glob("*.verdict.json"))
            self.assertEqual(len(verdicts), 1)
            self.assertEqual(json.loads(verdicts[0].read_text())["feedback"],
                             "The test driver's role is not visible.")
            planner.validator.validate_script.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(planner._validate_and_save(script, {"content": source}))
            self.assertEqual(requests[0].read_bytes(), original)
            self.assertEqual(len(list((Path(directory) / "reviews").glob("*.request.json"))), 2)
            self.assertEqual(len(list((Path(directory) / "reviews").glob("*.verdict.json"))), 1)
            self.assertEqual(list(Path(directory).glob("script_*.json")), [])

    def test_review_snapshot_failure_stops_before_paid_validation(self):
        script = ShortsScript(
            title="Factory", description="", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="factory", script_text="Expanded")],
        )
        planner = object.__new__(ScriptPlanner)
        planner.logger = Mock()
        planner.validator = SimpleNamespace(validate_script=AsyncMock())
        with tempfile.TemporaryDirectory() as directory:
            planner.script_output_dir = directory
            with patch("shorts_maker.planner.script_planner.tempfile.NamedTemporaryFile",
                       side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    asyncio.run(planner._validate_and_save(script, {"content": "Source evidence"}))
        planner.validator.validate_script.assert_not_awaited()

    def test_subtitle_failure_is_not_silently_accepted(self):
        editor = object.__new__(VideoEditor)
        editor.logger = Mock()
        editor.subtitle_size = 60
        editor.subtitle_color = "white"
        with patch("shorts_maker.editor.video_editor.TextClip", side_effect=OSError("font unavailable")):
            with self.assertRaisesRegex(OSError, "font unavailable"):
                editor._create_subtitle_clips("caption", 1)

    def test_clip_directory_cannot_escape_storage_root(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(settings, "clips_dir", Path(directory) / "clips"):
                with self.assertRaises(ValueError):
                    VeoPromptExporter().get_clips_dir("../escape")

    def test_failed_clip_replace_preserves_previous_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(settings, "clips_dir", Path(directory)):
                exporter = VeoPromptExporter()
                path = exporter.get_clip_path("script", 1)
                path.write_bytes(b"old video")
                with patch("shorts_maker.utils.veo_prompt_exporter.is_playable_video", return_value=True), \
                        patch("shorts_maker.utils.veo_prompt_exporter.os.replace", side_effect=OSError("disk error")):
                    with self.assertRaises(OSError):
                        exporter.save_uploaded_clip(b"new video", "script", 1)
                self.assertEqual(path.read_bytes(), b"old video")

    def test_manual_script_ids_are_unique(self):
        exporter = VeoPromptExporter()
        script = SimpleNamespace(title="Same title")
        self.assertNotEqual(exporter.get_script_id(script), exporter.get_script_id(script))

    def test_character_video_passes_selected_duration_and_image_type(self):
        with tempfile.TemporaryDirectory() as directory:
            character = Path(directory) / "character.jpg"
            output = Path(directory) / "character.mp4"
            Image.new("RGB", (10, 10), "blue").save(character)
            generator = object.__new__(CharacterVideoGenerator)
            generator.client = object()
            generator.logger = Mock()

            def generate(*args):
                output.write_bytes(b"video")
                return True

            generator._run_veo_generation = Mock(side_effect=generate)
            result = asyncio.run(generator.generate_speaking_video(
                str(character), str(output), duration_seconds=6,
            ))

            self.assertEqual(result, str(output))
            self.assertEqual(generator._run_veo_generation.call_args.args[2].mime_type, "image/jpeg")
            self.assertEqual(generator._run_veo_generation.call_args.args[-1], 6)

    def test_manual_generation_helper_accepts_saved_script(self):
        helper = importlib.import_module("test_generation")
        script = ShortsScript(
            title="title", description="desc", tags=[], mood="calm", style="news",
            source_name="source", source_url="https://example.com", generation_mode="image",
            scenes=[VideoScene(scene_number=1, visual_description="visual", script_text="words")],
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "script.json"
            path.write_text(script.model_dump_json(), encoding="utf-8")
            loaded = helper.load_script(str(path))
            with patch.object(helper, "VideoGenerator") as generator_class:
                generator_class.return_value.generate_clips = AsyncMock(return_value=[])
                asyncio.run(helper.test_single_scene_generation(loaded))

        produced_script = generator_class.return_value.generate_clips.call_args.args[0]
        self.assertIsInstance(produced_script, ShortsScript)
        self.assertEqual(len(produced_script.scenes), 1)


if __name__ == "__main__":
    unittest.main()
