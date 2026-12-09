"""Episode UI/process boundary: only temporary ledgers and mocked provider services."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from nicegui import core, ui
from nicegui.client import Client
from nicegui.page import page
from moviepy.config import FFMPEG_BINARY

from scripts.operate_schedule import run_scoped
from shorts_maker.gui.components.episode_workspace import render_episode_workspace
from shorts_maker.gui.components import generation_tab
from shorts_maker.gui.state.app_state import AppState
from shorts_maker.services import google_budget, openai_budget, scoped_production, studio_episode_action as action
from shorts_maker.services.operating_budget import begin_episode, episode_environment, episode_path
from shorts_maker.services.operating_status import schedule_sha256
from shorts_maker.services.production_service import ProductionResult, ProductionService, script_sha256
from shorts_maker.services.work_drafts import script_draft_key
from shorts_maker.utils.config import settings
from shorts_maker.utils.scheduler import ScheduleManager
from test_gui_creation_flows import script


class EpisodeWorkspaceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name, value in [('output_dir', self.root / 'outputs'),
                            ('google_monthly_budget_krw', 10000), ('google_budget_opening_krw', 0),
                            ('google_budget_month', google_budget._period()), ('google_usd_krw_rate', 2000),
                            ('openai_monthly_budget_usd', 1.), ('openai_budget_opening_usd', 0),
                            ('openai_budget_month', openai_budget._period()), ('paid_production_enabled', True)]:
            p = patch.object(settings, name, value);p.start();self.addCleanup(p.stop)
        google_budget.initialize_google_budget();openai_budget.initialize_openai_budget()
        self.manager = ScheduleManager(str(self.root / 'schedules.json'), queue_only=True)
        scheduled = self.manager.create_schedule('임시 회차', '19:00', frequency='Every 2 Weeks')
        self.script = script().model_copy(update={'generation_mode': 'video'})
        self.schedule = self.manager.update_schedule(scheduled['id'], {'review_operator': 'agent',
            'enabled': False, 'run_count': 1, 'last_result': 'script_review_pending',
            'last_script': self.script.model_dump(mode='json')})
        self.record = begin_episode(scheduled['id'], 1)
        self.schedule = self.manager.update_schedule(scheduled['id'], {'last_episode_id': self.record['id']})
        self.state = AppState()
        self.state.load_scheduled_script(self.manager, scheduled['id'])
        self.scope = action.EpisodeScope.model_validate(self.state.operating_scope)
        self.pending = episode_path(self.record['id']).with_suffix('.operation.pending.json')

    def request(self, operation='raw', **kw):
        fields = dict(scope=self.scope, operation=operation, schedule_sha256=schedule_sha256(self.schedule),
            script_sha256=script_sha256(self.script.model_dump(mode='json')), review_receipt=script_draft_key(self.script),
            mode='video', image_model=settings.image_model_id, scene_index=0, request_budget_usd=.24)
        fields.update(kw)
        request = action.StudioAction(**fields)
        directory = action.action_directory();directory.mkdir(parents=True, exist_ok=True)
        path = directory / f'{uuid4().hex}.request.json'
        path.write_text(request.model_dump_json())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if self.pending.exists():
            self.pending.write_text(json.dumps({'command_sha256': hashlib.sha256(json.dumps(action.worker_command(path, digest)).encode()).hexdigest()}))
        return request, path, digest

    def scoped_env(self):
        env, _ = episode_environment(self.record)
        self.enterContext(patch.dict(os.environ, env))
        for key, value in env.items():
            if key.startswith('SHORTSMAKER_'):
                continue
            name = {'GOOGLE_USD_KRW_RESERVE_RATE': 'google_usd_krw_rate'}.get(key, key.lower())
            old = getattr(settings, name)
            self.enterContext(patch.object(settings, name, type(old)(value) if type(old) is not bool else value == 'true'))
        self.pending.write_text('{}')

    async def test_binding_pins_lite_without_changing_global_settings_and_survives_free_edits(self):
        old = settings.veo_model_id, settings.veo_duration_seconds, settings.openai_api_key
        self.state.confirm_script_review()
        service = self.state.new_production_service()
        self.assertIsInstance(service, scoped_production.ScopedProductionService)
        self.assertEqual(service.video_spec(), ('veo-3.1-lite-generate-001', 8))
        self.assertIn('lite', self.state.video_model_label)
        self.assertIs(service, self.state.get_or_create_service())
        before = self.state.execution_key()
        with patch.object(settings, 'paid_production_enabled', False):
            with self.assertRaises(RuntimeError):
                self.state.require_execution_context(before)
            self.assertFalse(generation_tab._auto_edit_ready(self.state, {}))
        self.state.load_saved_script(self.script.model_copy(update={'title': '무료 수정'}))
        self.assertEqual(before, self.state.execution_key())
        with self.assertRaisesRegex(ValueError, '회차에 저장'):
            self.state.require_execution_context(before)
        self.state.detach_operating_scope()
        self.assertNotIn('회차 고정', self.state.video_model_label)
        with self.assertRaisesRegex(ValueError, '연결이 바뀌'):
            self.state.require_execution_context(before)
        self.assertIs(type(self.state.new_production_service()), ProductionService)
        self.assertEqual(old, (settings.veo_model_id, settings.veo_duration_seconds, settings.openai_api_key))

    async def test_pending_attached_wrong_episode_and_stale_review_cannot_dispatch(self):
        for change in ({'enabled': True}, {'last_youtube_id': 'already_uploaded'}, {'last_video_path': 'existing.mp4'},
                       {'last_episode_id': 'f' * 32}):
            self.manager.update_schedule(self.schedule['id'], change)
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.state.load_scheduled_script(self.manager, self.schedule['id'])
            self.manager.save_schedules([self.schedule])
        self.pending.write_text('{}')
        with self.assertRaisesRegex(ValueError, '먼저 대조'):
            action.scope_status(self.scope)
        self.pending.unlink()
        with patch.object(scoped_production.asyncio, 'create_subprocess_exec', new_callable=AsyncMock) as start:
            with self.assertRaisesRegex(ValueError, '먼저 확인'):
                await self.state.new_production_service().generate_first_frame(self.script, 0, request_budget_usd=.034)
            start.assert_not_awaited()

    async def test_reopening_exact_episode_preserves_in_progress_workspace(self):
        self.state.confirm_script_review()
        self.state.manual_script_id = 'existing-manual-workspace'
        self.state.prepared_narration_manifest = 'existing-narration.json'
        self.state.prepared_narration_sha256 = 'a' * 64
        self.state.final_video_path = 'retained-result.mp4'
        self.state.bgm_volume = 0.35
        execution_key = self.state.execution_key()
        before = self.manager.filename.read_bytes()

        self.state.load_scheduled_script(self.manager, self.schedule['id'], expected_schedule=self.schedule)

        self.assertTrue(self.state.is_script_reviewed())
        self.assertEqual(self.state.execution_key(), execution_key)
        self.assertEqual(self.state.manual_script_id, 'existing-manual-workspace')
        self.assertEqual(self.state.prepared_narration_manifest, 'existing-narration.json')
        self.assertEqual(self.state.prepared_narration_sha256, 'a' * 64)
        self.assertEqual(self.state.final_video_path, 'retained-result.mp4')
        self.assertEqual(self.state.bgm_volume, 0.35)
        self.assertEqual(self.manager.filename.read_bytes(), before)

        revised = self.script.model_copy(update={'title': '새로 저장된 회차 대본'})
        current = self.manager.update_schedule(
            self.schedule['id'], {'last_script': revised.model_dump(mode='json')})
        with patch.object(self.state, '_backup_text_work'), self.assertRaisesRegex(ValueError, '회차 상태'):
            self.state.load_scheduled_script(self.manager, self.schedule['id'], expected_schedule=self.schedule)
        self.assertTrue(self.state.is_script_reviewed())
        self.assertEqual(self.state.final_video_path, 'retained-result.mp4')

        with patch.object(self.state, '_backup_text_work') as backup:
            self.state.load_scheduled_script(self.manager, self.schedule['id'], expected_schedule=current)
            backup.assert_called_once_with(revised, save_applied=True)
        self.assertEqual(self.state.script, revised)
        self.assertFalse(self.state.is_script_reviewed())
        self.assertIsNone(self.state.final_video_path)
        self.assertNotEqual(self.state.execution_key(), execution_key)

    async def test_fresh_workspace_recovers_explicit_review_for_the_same_episode_script(self):
        protected = [self.manager.filename, episode_path(self.record['id']),
                     google_budget._database_path(), openai_budget._database_path()]
        before = [path.read_bytes() for path in protected]
        open_elsewhere = AppState()
        open_elsewhere.load_scheduled_script(self.manager, self.schedule['id'])
        self.assertFalse(open_elsewhere.is_script_reviewed())
        self.assertTrue(self.state.record_script_review())

        restored = AppState()
        restored.load_scheduled_script(self.manager, self.schedule['id'])
        self.assertTrue(restored.is_script_reviewed())
        self.assertEqual(restored.script, self.script)
        self.assertEqual(restored.operating_scope, self.state.operating_scope)
        self.assertEqual([path.read_bytes() for path in protected], before)
        open_elsewhere.load_scheduled_script(self.manager, self.schedule['id'])
        self.assertTrue(open_elsewhere.is_script_reviewed())

    async def test_exact_script_review_never_moves_to_an_unsaved_revision_or_unknown_run(self):
        base = episode_path(self.record['id'])
        edited = self.script.model_copy(update={'title': '이 회차에 아직 저장하지 않은 수정본'})
        self.state.load_saved_script(edited)
        self.assertFalse(self.state.record_script_review())
        self.assertTrue(self.state.is_script_reviewed())
        self.assertEqual(list(base.parent.glob(f'{base.stem}.script-review.*.json')), [])
        self.state.load_saved_script(self.script)
        self.assertTrue(self.state.record_script_review())
        receipt, = base.parent.glob(f'{base.stem}.script-review.*.json')
        original = receipt.read_bytes()

        self.pending.write_text('{}')
        fresh = AppState()
        with self.assertRaisesRegex(ValueError, '먼저 대조'):
            fresh.load_scheduled_script(self.manager, self.schedule['id'])
        self.assertFalse(fresh.is_script_reviewed())
        self.assertEqual(receipt.read_bytes(), original)
        self.pending.unlink()

        receipt.write_text('{}')
        fresh.load_scheduled_script(self.manager, self.schedule['id'])
        self.assertFalse(fresh.is_script_reviewed())
        self.assertTrue(fresh.record_script_review())
        self.assertEqual(receipt.read_bytes(), original)

    async def test_episode_loader_blocks_missing_current_revision_even_with_embedded_script(self):
        from shorts_maker.services.scheduled_script_history import restore_missing_revision_copy

        revised = self.script.model_copy(update={'title': '확인된 수정본'})
        revision = self.manager.revise_pending_script(
            self.schedule['id'], revised.model_dump(mode='json'),
            expected_schedule_sha256=schedule_sha256(self.schedule), reviewed_script_sha256=script_draft_key(revised),
        )
        revision_file = Path(revision['last_script_path'])
        revision_file.unlink()
        self.state.final_video_path = 'retain.mp4'
        with self.assertRaisesRegex(ValueError, '수정 대본.*파일'):
            self.state.load_scheduled_script(self.manager, revision['id'], expected_schedule=revision)
        self.assertEqual(self.state.script, self.script)
        self.assertEqual(self.state.final_video_path, 'retain.mp4')
        with patch('scripts.operate_schedule.subprocess.run') as child:
            with self.assertRaisesRegex(ValueError, '수정 대본.*파일'):
                run_scoped(self.manager, revision['id'], [sys.executable])
            child.assert_not_called()
            self.assertFalse(self.pending.exists())

        protected = self.manager.filename, episode_path(self.record['id']), google_budget._database_path()
        before = [path.read_bytes() for path in protected]
        self.assertEqual(restore_missing_revision_copy(self.manager, revision), revision_file)
        self.assertEqual(json.loads(revision_file.read_text()), revised.model_dump(mode='json'))
        self.assertEqual([path.read_bytes() for path in protected], before)
        with patch.object(self.state, '_backup_text_work'):
            self.state.load_scheduled_script(self.manager, revision['id'], expected_schedule=revision)
        self.assertEqual(self.state.script, revised)
        self.assertFalse(self.state.is_script_reviewed())

    async def test_restore_does_not_replace_existing_file_or_use_a_changed_review_record(self):
        from shorts_maker.services.scheduled_script_history import restore_missing_revision_copy

        revised = self.script.model_copy(update={'title': '확인된 수정본'})
        revision = self.manager.revise_pending_script(
            self.schedule['id'], revised.model_dump(mode='json'),
            expected_schedule_sha256=schedule_sha256(self.schedule), reviewed_script_sha256=script_draft_key(revised),
        )
        target = Path(revision['last_script_path'])
        target.write_text('{}')
        with self.assertRaisesRegex(ValueError, '파일 해시'):
            restore_missing_revision_copy(self.manager, revision)
        self.assertEqual(target.read_text(), '{}')
        damaged = [dict(revision['script_revisions'][0], review_receipt_sha256='bad')]
        updated = self.manager.update_schedule(revision['id'], {'script_revisions': damaged})
        target.unlink()
        with self.assertRaisesRegex(ValueError, '회차가 바뀌었습니다'):
            restore_missing_revision_copy(self.manager, revision)
        with self.assertRaisesRegex(ValueError, '이전 검토 기록'):
            restore_missing_revision_copy(self.manager, updated)
        self.assertFalse(target.exists())

    async def test_worker_uses_existing_services_and_typed_local_inputs(self):
        self.scoped_env()
        clips = {0: str(self.root / 'clip.mp4')}
        for operation, method, result in [('frame', 'generate_first_frame', 'frame.png'),
                ('raw', 'generate_review_clip', 'raw.mp4'), ('narration', 'prepare_narration', 'narration.json'), ('edit', 'produce_video', ProductionResult(True)),
                ('upload', 'upload_to_youtube', ProductionResult(True, youtube_id='private_test'))]:
            video = settings.output_dir / 'test.mp4'
            video.write_bytes(b'fixture')
            video_digest = hashlib.sha256(video.read_bytes()).hexdigest()
            video.with_suffix('.production.json').write_text(json.dumps({
                'script_sha256': script_sha256(self.script.model_dump(mode='json')), 'video_sha256': video_digest,
                'source_url': self.script.source_url,
            }))
            request, path, digest = self.request(operation, manual_clip_paths=clips,
                prepared_audio_paths=['scene.mp3'], narration_budget_usd=.002, video_path=str(video),
                metadata={'title': '한글'}, video_sha256=video_digest if operation == 'upload' else None)
            parsed = action.read_request(path, digest)
            self.assertEqual(parsed.manual_clip_paths, clips)
            mock = AsyncMock(return_value=result)
            cap = 0 if operation == 'upload' else settings.max_visual_cost_usd
            with patch.object(ProductionService, method, mock), patch.object(
                    settings, 'paid_production_enabled', operation != 'upload'), patch.object(settings, 'max_visual_cost_usd', cap):
                response = await action.execute_action(parsed, path, digest)
            mock.assert_awaited_once()
            self.assertEqual(response['kind'], 'path' if operation in {'frame', 'raw', 'narration'} else 'production')
            if operation == 'edit':
                self.assertTrue(mock.await_args.kwargs['retain_narration'])
                self.assertEqual(mock.await_args.kwargs['prepared_audio_paths'], ['scene.mp3'])
            if operation == 'upload':
                mock.assert_awaited_once_with(str(video), {'title': '한글'}, expected_video_sha256=video_digest)

    async def test_worker_forwards_the_same_notice_to_the_existing_editor_path(self):
        self.scoped_env()
        self.state.screen_notice = '설명용 개념 모형'
        options = self.state._editor_options()
        request, path, digest = self.request('edit', editor_options=options)
        with patch.object(action, 'ProductionService', wraps=ProductionService) as factory, \
                patch.object(ProductionService, 'produce_video', AsyncMock(return_value=ProductionResult(True))):
            await action.execute_action(request, path, digest)
        self.assertEqual(factory.call_args.kwargs['editor_options']['text_overlays'], options['text_overlays'])

    async def test_scoped_upload_rejects_a_different_cut_with_a_new_valid_report(self):
        self.scoped_env()
        self.enterContext(patch.object(settings, 'paid_production_enabled', False))
        self.enterContext(patch.object(settings, 'max_visual_cost_usd', 0))
        video = settings.output_dir / 'reviewed.mp4'
        video.write_bytes(b'reviewed cut')
        reviewed = hashlib.sha256(video.read_bytes()).hexdigest()
        request, path, digest = self.request('upload', video_path=str(video),
                                             metadata={'title': '검토본'}, video_sha256=reviewed)
        video.write_bytes(b'different cut of the same script')
        report = video.with_suffix('.production.json')
        report.write_text(json.dumps({'script_sha256': request.script_sha256, 'video_path': str(video),
                                      'quality_passed': True,
                                      'video_sha256': hashlib.sha256(video.read_bytes()).hexdigest()}))
        before = video.read_bytes(), report.read_bytes()
        with patch.object(ProductionService, 'upload_to_youtube', new_callable=AsyncMock) as upload:
            with self.assertRaisesRegex(ValueError, '완성본.*변경'):
                await action.execute_action(request, path, digest)
            upload.assert_not_awaited()
        self.assertEqual((video.read_bytes(), report.read_bytes()), before)
        self.assertFalse(video.with_suffix('.upload-pending.json').exists())

    async def test_scoped_worker_cannot_submit_when_reviewed_video_identity_is_missing(self):
        self.scoped_env()
        self.enterContext(patch.object(settings, 'paid_production_enabled', False))
        self.enterContext(patch.object(settings, 'max_visual_cost_usd', 0))
        video = settings.output_dir / 'reviewed.mp4'
        video.write_bytes(b'different cut of the same script')
        request, path, digest = self.request('upload', video_path=str(video), metadata={'title': '검토본'})
        video.with_suffix('.production.json').write_text(json.dumps({
            'script_sha256': request.script_sha256, 'video_path': str(video), 'quality_passed': True,
            'video_sha256': hashlib.sha256(video.read_bytes()).hexdigest(),
        }))
        with patch.object(ProductionService, 'upload_to_youtube', new_callable=AsyncMock,
                          return_value=ProductionResult(True, youtube_id='fixture_123')) as upload:
            with self.assertRaisesRegex(ValueError, '완성본.*해시'):
                await action.execute_action(request, path, digest)
            upload.assert_not_awaited()

    async def test_scoped_upload_stops_before_submission_if_generation_is_enabled_or_source_differs(self):
        self.scoped_env()
        video = settings.output_dir / 'reviewed.mp4'
        video.write_bytes(b'fixture cut')
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        request, path, request_digest = self.request('upload', video_path=str(video),
            metadata={'title': '검토본'}, video_sha256=digest)
        report = video.with_suffix('.production.json')
        report.write_text(json.dumps({'script_sha256': request.script_sha256, 'video_path': str(video),
            'quality_passed': True, 'video_sha256': digest, 'source_url': 'https://example.com/other-story'}))
        with patch.object(ProductionService, 'upload_to_youtube', new_callable=AsyncMock) as upload:
            with self.assertRaisesRegex(ValueError, '생성 API가 꺼진'):
                await action.execute_action(request, path, request_digest)
            with patch.object(settings, 'paid_production_enabled', False), patch.object(settings, 'max_visual_cost_usd', 0):
                with self.assertRaisesRegex(ValueError, '완성본의 출처'):
                    await action.execute_action(request, path, request_digest)
            upload.assert_not_awaited()

    async def test_worker_rejects_wrong_profile_caps_hash_and_unreviewed_before_paid_work(self):
        self.scoped_env()
        request, path, digest = self.request()
        with patch.object(ProductionService, 'generate_review_clip', new_callable=AsyncMock) as paid:
            for change in ({'schedule_sha256': 'a' * 64}, {'script_sha256': 'a' * 64},
                           {'review_receipt': 'a' * 64}, {'image_model': 'unexpected'}, {'scene_index': 99}):
                with self.assertRaises(ValueError):
                    await action.execute_action(request.model_copy(update=change), path, digest)
            for name, value in [('veo_model_id', 'expensive-model'), ('veo_duration_seconds', 4),
                                ('google_monthly_budget_krw', 10001), ('openai_monthly_budget_usd', 2.)]:
                with patch.object(settings, name, value), self.assertRaises(ValueError):
                    await action.execute_action(request, path, digest)
            paid.assert_not_awaited()
            self.pending.write_text('{}')
            with self.assertRaisesRegex(ValueError, '다른 회차 요청'):
                await action.execute_action(request, path, digest)
            paid.assert_not_awaited()

    async def test_old_frame_and_edit_buttons_cannot_spend_after_explicit_scope_switch(self):
        import ast
        from test_gui_operation_flows import _UI
        self.state.confirm_script_review()
        self.state.new_production_service = Mock()
        recorder = _UI()
        with patch.object(generation_tab, 'ui', recorder), patch.object(generation_tab, 'media_sources', return_value=lambda p: p), \
             patch.object(generation_tab, 'safe_notify') as notify:
            generation_tab.render_first_frame_reviews(self.state)
            core = next(n for n in ast.walk(ast.parse(Path(generation_tab.__file__).read_text()))
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == '_run_production_core')
            wrapper = ast.parse('def factory():\n video_player = None\n placeholder_content = None\n return _run_production_core\n')
            wrapper.body[0].body.insert(-1, core)
            namespace = {'state': self.state, 'rendered_script': self.script.model_dump_json(),
                         'safe_notify': notify, 'settings': settings}
            exec(compile(ast.fix_missing_locations(wrapper), 'scope-edit', 'exec'), namespace)
            edit = namespace['factory']()
            self.state.final_video_path = 'keep-existing.mp4'
            self.state.detach_operating_scope()
            await recorder.find('button', '첫 프레임 후보 생성').callback()
            await edit()
        self.state.new_production_service.assert_not_called()
        self.assertEqual(self.state.final_video_path, 'keep-existing.mp4')
        self.assertTrue(all('연결이 바뀌' in call.args[0] for call in notify.call_args_list))

    async def test_root_requires_fixed_worker_and_preserves_unknown_receipt_pending_gate(self):
        request, path, digest = self.request()
        command = [sys.executable, '-m', 'shorts_maker.services.studio_episode_action', str(path), digest]
        before = self.manager.filename.read_bytes(), episode_path(self.record['id']).read_bytes()
        with patch('scripts.operate_schedule.subprocess.run', return_value=SimpleNamespace(returncode=0)) as child:
            with self.assertRaises(ValueError):
                run_scoped(self.manager, self.schedule['id'], [sys.executable, '-c', 'pass'], studio_request=path, request_sha256=digest)
            self.assertFalse(self.pending.exists());child.assert_not_called()
            with self.assertRaises(FileNotFoundError):
                run_scoped(self.manager, self.schedule['id'], command, studio_request=path, request_sha256=digest)
            self.assertTrue(self.pending.exists())
            audit = json.loads(self.pending.read_text())
            self.assertEqual(audit['studio_parent_pid'], os.getpid())
            self.assertEqual(audit['returncode'], 0)
        self.assertEqual(before, (self.manager.filename.read_bytes(), episode_path(self.record['id']).read_bytes()))
        self.pending.unlink()  # Only this isolated, zero-provider fixture.
        result_path = path.with_suffix('.result.json')
        def child(*args, **kwargs):
            action.write_message(result_path, {'request_sha256': digest, 'status': 'returned', 'kind': 'path', 'value': 'raw.mp4'})
            return SimpleNamespace(returncode=0)
        with patch('scripts.operate_schedule.subprocess.run', side_effect=child):
            self.assertEqual(run_scoped(self.manager, self.schedule['id'], command, studio_request=path, request_sha256=digest), 0)
            self.assertFalse(self.pending.exists())
            with self.assertRaisesRegex(ValueError, '이미 실행'):
                run_scoped(self.manager, self.schedule['id'], command, studio_request=path, request_sha256=digest)

    async def test_proxy_fixed_argv_progress_and_production_receipt_roundtrip(self):
        self.state.confirm_script_review()
        service = self.state.new_production_service()
        async def start(*argv, **kw):
            self.assertEqual(argv[4:6], ('run', '--studio-request'))
            path, digest = Path(argv[-2]), argv[-1]
            request = action.read_request(path, digest)
            self.assertEqual(request.scope, self.scope)
            self.assertLessEqual(path.stat().st_mode & 0o777, 0o600)
            async def wait():
                action.write_message(path.with_suffix('.result.json'), {'status': 'returned', 'request_sha256': digest,
                    'kind': 'production', 'value': asdict(ProductionResult(True, video_path='fixture.mp4'))})
                return 0
            return SimpleNamespace(wait=wait)
        with patch.object(scoped_production.asyncio, 'create_subprocess_exec', side_effect=start):
            result = await service.produce_video(self.script)
        self.assertTrue(result.success)
        self.assertEqual(result.video_path, 'fixture.mp4')
        self.assertIsNone(service._request_path)

    async def test_malformed_or_changed_receipt_keeps_episode_pending_and_cannot_resubmit(self):
        for payload in ({'kind': 'path', 'value': ''}, {'kind': 'production', 'value': {'success': 'yes'}},
                        {'kind': 'path', 'value': 'raw.mp4', 'cancelled': 'false'}):
            _, path, digest = self.request()
            command = [sys.executable, '-m', 'shorts_maker.services.studio_episode_action', str(path), digest]
            def child(*args, **kwargs):
                action.write_message(path.with_suffix('.result.json'), {'status': 'returned', 'request_sha256': digest, **payload})
                return SimpleNamespace(returncode=0)
            with patch('scripts.operate_schedule.subprocess.run', side_effect=child) as run:
                with self.assertRaises(ValueError):
                    run_scoped(self.manager, self.schedule['id'], command, studio_request=path, request_sha256=digest)
                self.assertTrue(self.pending.exists())
                with self.assertRaises(ValueError):
                    run_scoped(self.manager, self.schedule['id'], command, studio_request=path, request_sha256=digest)
                run.assert_called_once()
            self.pending.unlink()  # Only isolated mocked executions; real unknown work remains locked.

    async def test_proxy_cancellation_waits_for_child_receipt_without_killing_or_retrying(self):
        self.state.confirm_script_review()
        service = self.state.new_production_service()
        started = asyncio.Event()
        async def start(*argv, **kw):
            path, digest = Path(argv[-2]), argv[-1]
            async def wait():
                started.set()
                for _ in range(100):
                    if path.with_suffix('.cancel').exists():
                        self.assertEqual(path.with_suffix('.cancel').read_text(), digest)
                        action.write_message(path.with_suffix('.result.json'), {'status': 'returned', 'request_sha256': digest,
                            'kind': 'production', 'cancelled': True, 'value': asdict(ProductionResult(False, error='cancelled'))})
                        return 0
                    await asyncio.sleep(.001)
                self.fail('Cancellation marker missing')
            return SimpleNamespace(wait=wait)
        with patch.object(scoped_production.asyncio, 'create_subprocess_exec', side_effect=start) as child:
            task = asyncio.create_task(service.produce_video(self.script))
            await started.wait();service.cancel()
            result = await task
            self.assertFalse(result.success);self.assertTrue(service.is_cancelled())
            child.assert_awaited_once()
        self.assertFalse(self.pending.exists())

    async def test_proxy_process_failure_does_not_fall_back_to_unscoped_paid_service(self):
        self.state.confirm_script_review()
        service = self.state.new_production_service()
        with patch.object(scoped_production.asyncio, 'create_subprocess_exec', side_effect=OSError('fixture start error')) as child, \
             patch.object(ProductionService, 'produce_video', new_callable=AsyncMock) as unsafe:
            with self.assertRaises(OSError):
                await service.produce_video(self.script)
            child.assert_awaited_once();unsafe.assert_not_awaited()
        self.assertIsNone(service._request_path)
        self.assertFalse(self.pending.exists())

    async def test_real_cli_child_transports_scoped_action_with_offline_provider_only(self):
        await self.exercise_scoped_transport('frame')

    async def test_local_edit_uses_same_episode_with_stale_ledgers_and_provider_calls_disabled(self):
        video, audio = settings.output_dir / 'input.mp4', settings.output_dir / 'input.mp3'
        await asyncio.to_thread(subprocess.run, [
            FFMPEG_BINARY, '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=blue:s=360x640:r=12:d=2',
            '-f', 'lavfi', '-i', 'sine=f=440:d=2',
            '-map', '0:v', '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video),
            '-map', '1:a', str(audio),
        ], capture_output=True, check=True)
        hooks = self.root / 'hooks'
        hooks.mkdir()
        (hooks / 'sitecustomize.py').write_text('''import os
from pathlib import Path
import httpx
from shorts_maker.editor.video_editor import VideoEditor
from shorts_maker.services.production_service import ProductionService
from shorts_maker.utils.config import settings
settings.output_dir = Path(os.environ['STUDIO_TEST_OUTPUT'])
settings.temp_dir = settings.output_dir / 'temp'
settings.temp_dir.mkdir(exist_ok=True)
settings.google_budget_month = settings.openai_budget_month = '2000-01'
settings.google_monthly_budget_krw = 10000
settings.openai_monthly_budget_usd = 1
def blocked(*args, **kwargs):
    raise AssertionError('No paid or outbound requests in local edit fixture')
ProductionService._get_generator = ProductionService.upload_to_youtube = blocked
VideoEditor.prepare_narration = blocked
httpx.HTTPTransport.handle_request = httpx.AsyncHTTPTransport.handle_async_request = blocked
''')
        self.state.confirm_script_review()
        self.state.bgm_volume = 0
        protected = [self.manager.filename, episode_path(self.record['id']),
                     google_budget._database_path(), openai_budget._database_path(), video, audio]
        before = [path.read_bytes() for path in protected]
        with patch.dict(os.environ, {'PYTHONPATH': str(hooks), 'STUDIO_TEST_OUTPUT': str(settings.output_dir)}), patch.object(
                settings, 'paid_production_enabled', False):
            service = self.state.new_production_service()
            with self.assertRaisesRegex(RuntimeError, '유료 API'):
                await service.produce_video(self.script, {1: str(video)})
            result = await asyncio.wait_for(
                service.produce_video(self.script, {1: str(video)}, prepared_audio_paths=[str(audio)]), 45)
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.ready_for_upload)
        self.assertIsNone(result.youtube_id)
        self.assertEqual(result.estimated_visual_cost_usd, 0)
        self.assertEqual(result.reused_scenes, 1)
        self.assertFalse(self.pending.exists())
        record = episode_path(self.record['id'])
        audit, = record.parent.glob(f'{record.stem}.operation.*.json')
        self.assertEqual(json.loads(audit.read_text())['operation_kind'], 'local_edit')
        self.assertEqual([path.read_bytes() for path in protected], before)
        from shorts_maker.services.episode_review_recovery import recovered_episode_edits
        self.assertIn(result.video_path, recovered_episode_edits(self.manager, self.schedule))
        digest = hashlib.sha256(Path(result.video_path).read_bytes()).hexdigest()
        self.assertEqual(result.video_sha256, digest)
        request_path, = action.action_directory().glob('*.request.json')
        request_digest = hashlib.sha256(request_path.read_bytes()).hexdigest()
        self.assertEqual(action.read_request(request_path, request_digest).schema_version, 2)
        self.assertEqual(action.validate_receipt(request_path, request_digest)['video_sha256'], digest)
        receipt_path = request_path.with_suffix('.result.json')
        receipt = json.loads(receipt_path.read_text())
        del receipt['video_sha256']
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, '영상 해시'):
            action.validate_receipt(request_path, request_digest)
        self.assertEqual(recovered_episode_edits(self.manager, self.schedule), {})

    async def test_new_veo_episode_blocks_upload_without_verified_core_shots(self):
        self.schedule = self.manager.update_schedule(self.schedule['id'], {
            'veo_story_episode_id': self.record['id'],
        })
        video = settings.output_dir / 'still-cut.mp4'
        video.write_bytes(b'a local fixture; no Veo evidence')
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        video.with_suffix('.production.json').write_text(json.dumps({
            'schema_version': 1, 'video_path': str(video), 'video_sha256': digest,
            'script_sha256': script_sha256(self.script.model_dump(mode='json')),
            'source_url': self.script.source_url, 'quality_passed': True,
        }))
        self.scoped_env()
        request, path, request_digest = self.request('upload', video_path=str(video), video_sha256=digest,
                                                     metadata={'title': '비공개 검토본'})
        with patch.object(settings, 'paid_production_enabled', False), patch.object(
                settings, 'max_visual_cost_usd', 0), patch.object(
                ProductionService, 'upload_to_youtube', new_callable=AsyncMock) as upload:
            upload.return_value = ProductionResult(success=True)
            with self.assertRaisesRegex(ValueError, 'Veo'):
                await action.execute_action(request, path, request_digest)
            upload.assert_not_awaited()

    async def test_veo_upload_binds_review_and_both_approved_originals_to_the_cut(self):
        from PIL import Image
        from shorts_maker.gui.components.publishing_tab import render_publishing_tab
        from shorts_maker.services.episode_cut_review import _bound_evidence
        from shorts_maker.services.existing_scene_clips import ExistingSceneClips
        from shorts_maker.services.raw_review import begin_raw_request, complete_raw_request, save_raw_verdict
        from shorts_maker.services.visual_review import approve_first_frame, inspect_frame
        from shorts_maker.utils.veo_prompt_exporter import VeoPromptExporter

        opening = self.script.scenes[0].model_copy(update={'motion_instruction': 'Tilt down to show the opening.'})
        answer = opening.model_copy(update={'scene_number': 4, 'motion_instruction': 'Reveal the answer.'})
        self.script = self.script.model_copy(update={'scenes': [opening, answer]})
        self.schedule = self.manager.update_schedule(self.schedule['id'], {
            'mode': 'video', 'last_script': self.script.model_dump(mode='json'),
            'veo_story_episode_id': self.record['id'],
        })
        self.enterContext(patch.object(settings, 'clips_dir', settings.output_dir / 'clips'))
        self.enterContext(patch.object(settings, 'scripts_dir', self.root / 'scripts'))
        self.enterContext(patch.object(settings, 'temp_dir', settings.output_dir / 'temp'))
        service = ProductionService(mode='video', editor_options={'bgm_volume': 0})
        rows, raw_paths = [], []
        for scene, color in zip(self.script.scenes, ('blue', 'green')):
            frame = settings.output_dir / f'{color}.png'
            Image.new('RGB', (360, 640), color).save(frame)
            frame_digest = inspect_frame(str(frame))
            raw = service._scene_cache_dir(scene, 'video', frame_digest, model_id='veo-3.1-lite-generate-001',
                                           duration_seconds=4) / 'clip.mp4'
            raw.parent.mkdir(parents=True)
            approve_first_frame(self.script, scene, str(frame), ['대상'], ['문구'], '승인', frame_digest)
            begin_raw_request(self.script, scene, str(raw), frame_digest, 'veo-3.1-lite-generate-001', 4)
            subprocess.run([FFMPEG_BINARY, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                '-i', f'color={color}:s=360x640:r=12:d=1', '-c:v', 'libx264', str(raw)], check=True)
            complete_raw_request(self.script, scene, frame_digest)
            save_raw_verdict(self.script, scene, str(raw), frame_digest, 'approved', '승인')
            raw_paths.append(raw)
            row = {'number': scene.scene_number, 'source': 'cache' if not rows else 'manual'}
            row['raw_clip_sha256' if not rows else 'manual_clip_sha256'] = hashlib.sha256(raw.read_bytes()).hexdigest()
            rows.append(row)
        full_shots = {'video_path': str(settings.output_dir / 'full.mp4'), 'video_sha256': '0' * 64,
            'quality_passed': True, 'source_url': self.script.source_url, 'scenes': rows,
            'veo_story_episode_id': self.record['id'], 'script_sha256': script_sha256(self.script.model_dump(mode='json'))}
        original_digest = rows[1]['manual_clip_sha256']
        self.assertEqual(_bound_evidence(self.schedule, self.script, full_shots, 4)['veo_scenes'][1]['clip_sha256'],
                         original_digest)
        reader = ExistingSceneClips(self.script, 4, service, None)
        key, candidate = next((key, item) for key, item in reader.candidates().items()
                              if item['label'].startswith('승인된 Veo 원본'))
        self.assertEqual(candidate['label'], '승인된 Veo 원본 · 장면 4')
        _, identity, _ = reader.preview(key, candidate)
        segment = await asyncio.to_thread(reader.read, key, candidate, identity, (.25, .75))
        exporter = VeoPromptExporter()
        trimmed_clip = exporter.save_uploaded_clip(segment, exporter.create_workspace(self.script), 4)
        audio = settings.output_dir / 'local-narration.mp3'
        await asyncio.to_thread(subprocess.run, [FFMPEG_BINARY, '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'sine=f=440:d=1', str(audio)], check=True)
        with patch.object(settings, 'paid_production_enabled', False), patch.object(
                service, '_get_generator', side_effect=AssertionError('No paid visual requests')):
            cut = await service.produce_video(self.script, {4: str(trimmed_clip)},
                prepared_audio_paths=[str(audio)] * 2, veo_story_episode_id=self.record['id'])
        self.assertTrue(cut.success, cut.error)
        self.assertEqual(cut.estimated_visual_cost_usd, 0)
        video = Path(cut.video_path)
        report = json.loads(Path(cut.report_path).read_text())
        digest = report['video_sha256']
        rows = report['scenes']
        self.assertEqual(rows[1]['manual_clip_sha256'], hashlib.sha256(segment).hexdigest())
        self.assertNotEqual(rows[1]['manual_clip_sha256'], original_digest)
        evidence = _bound_evidence(self.schedule, self.script, report, 4)['veo_scenes'][1]
        self.assertEqual(evidence['clip_sha256'], original_digest)
        self.assertEqual(evidence['trim']['segment_sha256'], rows[1]['manual_clip_sha256'])
        self.assertEqual((evidence['trim']['start_seconds'], evidence['trim']['end_seconds']), (.25, .75))
        with self.assertRaisesRegex(ValueError, '승인한 Veo 원본'):
            changed = {**report, 'scenes': [rows[0], {**rows[1], 'manual_clip_sha256': 'a' * 64}]}
            _bound_evidence(self.schedule, self.script, changed, 4)
        self.state.load_scheduled_script(self.manager, self.schedule['id'])
        self.state.confirm_script_review()
        self.state.final_video_path = str(video)
        with patch.object(core, 'loop', asyncio.get_running_loop()):
            client = Client(page('/episode-cut-review'))
            try:
                with client:
                    render_publishing_tab(self.state)
                    entries = {widget._props.get('label'): widget for widget in client.elements.values()
                               if 'label' in widget._props}
                    entries['답을 보여주는 Veo 장면'].value = 4
                    entries['첫 장면에서 보이는 질문'].value = '첫 화면에서 질문이 보입니다.'
                    entries['답이 보이는 시각과 내용'].value = '0:01에 답이 보입니다.'
                    record_button = next(widget for widget in client.elements.values()
                                         if getattr(widget, 'text', '') == '이 완성본의 Veo 검토 저장')
                    callback = next(event.handler for event in record_button._event_listeners.values()
                                    if event.type == 'click')
                    before = asyncio.all_tasks()
                    callback(None)
                    tasks = [task for task in asyncio.all_tasks() - before if 'record_cut_review' in task.get_name()]
                    self.assertEqual(len(tasks), 1)
                    await asyncio.wait_for(tasks[0], 3)
                self.assertTrue(episode_path(self.record['id']).with_suffix(f'.cut-{digest}.json').is_file())
            finally:
                client.delete()
        self.scoped_env()
        request, path, request_digest = self.request('upload', video_path=str(video), video_sha256=digest,
            metadata={'title': '검토본', 'description': self.script.source_url, 'contains_synthetic_media': False})
        upload = AsyncMock(return_value='fixture_cut_123')
        original_raw = raw_paths[1].read_bytes()
        with patch.object(settings, 'paid_production_enabled', False), patch.object(
                settings, 'max_visual_cost_usd', 0), patch.object(
                ProductionService, '_get_uploader', return_value=SimpleNamespace(upload=upload)):
            trim_record, = (settings.output_dir / 'evaluation' / 'visual_reviews').glob('*.trim-*.json')
            original_record = trim_record.read_bytes()
            trim_record.write_text(json.dumps({**json.loads(original_record), 'start_seconds': .3}))
            with self.assertRaisesRegex(ValueError, '승인한 Veo 원본이 달라졌습니다'):
                await action.execute_action(request, path, request_digest)
            trim_record.write_bytes(original_record)
            raw_paths[1].write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, '원본'):
                await action.execute_action(request, path, request_digest)
            upload.assert_not_awaited()
            raw_paths[1].write_bytes(original_raw)
            response = await action.execute_action(request, path, request_digest)
            self.assertTrue(response['value']['success'], response['value']['error'])
            upload.assert_awaited_once()

        self.pending.unlink()
        info = self.manager.pending_video_info(self.schedule['id'], str(video))
        raw_paths[1].write_bytes(b'changed after submission')
        sidecar = video.with_suffix('.production.json')
        saved = json.loads(sidecar.read_text())
        self.assertEqual(info['youtube_id'], 'fixture_cut_123')
        receipt = saved['youtube_veo_cut_review']
        self.assertEqual(receipt['youtube_id'], info['youtube_id'])
        self.assertEqual(receipt['veo_scenes'][1]['clip_sha256'], hashlib.sha256(original_raw).hexdigest())
        # Earlier reports have no upload-time snapshot and still use the original check.
        sidecar.write_text(json.dumps({key: value for key, value in saved.items() if key != 'youtube_veo_cut_review'}))
        with self.assertRaisesRegex(ValueError, '원본'):
            self.manager.pending_video_info(self.schedule['id'], str(video))
        for field, different in (('youtube_id', 'another_id'), ('episode_id', 'another_episode'),
                                 ('video_sha256', 'a' * 64), ('script_sha256', 'b' * 64)):
            sidecar.write_text(json.dumps({**saved, 'youtube_veo_cut_review': {**receipt, field: different}}))
            with self.assertRaisesRegex(ValueError, '업로드 검토 기록'):
                self.manager.pending_video_info(self.schedule['id'], str(video))
        sidecar.write_text(json.dumps(saved))
        attached = self.manager.record_private_review_copy(self.schedule['id'], str(video), expected_video_info=info)
        self.assertEqual(attached['last_youtube_id'], 'fixture_cut_123')
        self.assertFalse(attached['enabled'])
        self.assertEqual(attached['last_result'], 'script_review_pending')

    async def test_private_upload_of_finished_cut_uses_same_episode_with_stale_ledgers(self):
        from shorts_maker.gui.components.publishing_tab import render_publishing_tab

        video = settings.output_dir / 'finished.mp4'
        await asyncio.to_thread(subprocess.run, [
            FFMPEG_BINARY, '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=blue:s=360x640:r=12:d=2',
            '-f', 'lavfi', '-i', 'sine=f=440:d=2', '-c:v', 'libx264',
            '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(video),
        ], capture_output=True, check=True)
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        report = video.with_suffix('.production.json')
        report.write_text(json.dumps({'schema_version': 1, 'video_path': str(video), 'video_sha256': digest,
            'script_sha256': script_sha256(self.script.model_dump(mode='json')),
            'source_url': self.script.source_url, 'quality_passed': True}))
        hooks = self.root / 'hooks'
        hooks.mkdir()
        (hooks / 'sitecustomize.py').write_text('''import os
from pathlib import Path
import httpx
from shorts_maker.services.production_service import ProductionService
from shorts_maker.uploader.youtube_uploader import YouTubeUploader
from shorts_maker.utils.config import settings
settings.output_dir = Path(os.environ['STUDIO_TEST_OUTPUT'])
settings.google_budget_month = settings.openai_budget_month = '2000-01'
settings.google_monthly_budget_krw = 10000
settings.openai_monthly_budget_usd = 1
def blocked(*args, **kwargs):
    raise AssertionError('No real provider or transport in this upload fixture')
ProductionService._get_generator = blocked
ProductionService._get_planner = blocked
YouTubeUploader.get_authenticated_service = blocked
httpx.HTTPTransport.handle_request = httpx.AsyncHTTPTransport.handle_async_request = blocked
async def upload(self, video, metadata):
    assert not settings.paid_production_enabled
    assert settings.max_visual_cost_usd == 0
    assert self.build_upload_body(metadata)['status']['privacyStatus'] == 'private'
    return 'fixture_review_123'
YouTubeUploader.upload = upload
''')
        self.state.confirm_script_review()
        protected = [self.manager.filename, episode_path(self.record['id']),
                     google_budget._database_path(), openai_budget._database_path(), video]
        before = [path.read_bytes() for path in protected]
        self.state.final_video_path = str(video)
        with patch.dict(os.environ, {'PYTHONPATH': str(hooks), 'STUDIO_TEST_OUTPUT': str(settings.output_dir)}), patch.object(
                settings, 'paid_production_enabled', False), patch.object(core, 'loop', asyncio.get_running_loop()):
            client = Client(page('/review-mode-upload'))
            try:
                with client:
                    render_publishing_tab(self.state)
                    disclosure = next(widget for widget in client.elements.values()
                                      if isinstance(widget, ui.radio) and 'yes' in widget.options)
                    disclosure.value = 'yes'
                    upload = next(widget for widget in client.elements.values()
                                  if getattr(widget, 'text', '') == 'YouTube에 비공개 업로드')
                    callback = next(event.handler for event in upload._event_listeners.values() if event.type == 'click')
                    before_tasks = asyncio.all_tasks()
                    callback(None)
                    task, = (task for task in asyncio.all_tasks() - before_tasks if 'upload_video' in task.get_name())
                    await asyncio.wait_for(task, 25)
            finally:
                client.delete()
        self.assertEqual(json.loads(report.read_text())['youtube_id'], 'fixture_review_123')
        self.assertEqual(json.loads(report.read_text())['youtube_upload_request']['status']['privacyStatus'], 'private')
        self.assertFalse(self.pending.exists())
        self.assertFalse(video.with_suffix('.upload-pending.json').exists())
        self.assertEqual([path.read_bytes() for path in protected], before)
        from shorts_maker.services.episode_review_recovery import recovered_review_copies
        self.assertEqual(recovered_review_copies(self.manager, self.schedule)[str(video)]['youtube_id'], 'fixture_review_123')

    async def test_local_worker_requires_complete_media_and_disabled_paid_mode(self):
        request, path, digest = self.request('local_edit')
        self.pending.write_text(json.dumps({
            'command_sha256': hashlib.sha256(json.dumps(action.worker_command(path, digest)).encode()).hexdigest()
        }))
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': self.record['id']}), patch.object(
                ProductionService, 'produce_video', new_callable=AsyncMock) as edit:
            with self.assertRaisesRegex(ValueError, 'API가 꺼진'):
                await action.execute_action(request, path, digest)
            with patch.object(settings, 'paid_production_enabled', False), patch.object(settings, 'max_visual_cost_usd', 0):
                with self.assertRaisesRegex(ValueError, '모든 장면'):
                    await action.execute_action(request, path, digest)
                outside = request.model_copy(update={'manual_clip_paths': {1: str(self.root / 'outside.mp4')},
                                                     'prepared_audio_paths': [str(settings.output_dir / 'input.mp3')]})
                with self.assertRaisesRegex(ValueError, '출력 폴더'):
                    await action.execute_action(outside, path, digest)
            edit.assert_not_awaited()

    async def exercise_scoped_transport(self, operation, *, new_openings=False):
        hooks = self.root / 'hooks';hooks.mkdir()
        (hooks / 'sitecustomize.py').write_text('''import os
from decimal import Decimal
from pathlib import Path
from shorts_maker.utils.config import settings
from shorts_maker.services import google_budget, openai_budget
from shorts_maker.services.production_service import ProductionService
settings.output_dir=Path(os.environ['STUDIO_TEST_OUTPUT'])
new_openings=os.environ.get('STUDIO_TEST_NEW_OPENINGS')=='yes'
settings.google_budget_month='2000-01' if new_openings else google_budget._period()
settings.openai_budget_month='2000-01' if new_openings else openai_budget._period()
settings.google_budget_opening_krw=0
settings.openai_budget_opening_usd=0
settings.google_monthly_budget_krw=int(os.getenv('GOOGLE_MONTHLY_BUDGET_KRW','10000'))
settings.openai_monthly_budget_usd=float(os.getenv('OPENAI_MONTHLY_BUDGET_USD','1'))
settings.openai_api_key='';settings.gcp_project_id='offline-fixture'
async def blocked(*args,**kwargs):
 raise AssertionError('All real provider actions are blocked in the transport fixture')
for method in ('produce_video','generate_script','regenerate_script','generate_review_clip','upload_to_youtube'):
 setattr(ProductionService,method,blocked)
async def frame(self,script,scene_index,**kwargs):
 assert os.environ['SHORTSMAKER_EPISODE_ID']
 assert settings.veo_model_id=='veo-3.1-lite-generate-001'
 if new_openings:
  assert google_budget.budget_status()['opening_krw']==9000
  assert openai_budget.budget_status()['opening_usd']==.88
  try:
   openai_budget._reserve('fixture over cap',Decimal('.13'))
  except openai_budget.OpenAIBudgetExceeded:
   pass
  else:
   raise AssertionError('Worker accepted a reservation above the new monthly room')
  hold=google_budget.reserve_google_output('image',settings.image_model_id)
  assert google_budget.mark_google_result(hold,'failed')
 else:
  assert settings.google_monthly_budget_krw<=3000 and settings.openai_monthly_budget_usd<=.3
 output=settings.output_dir/'offline-transport.png';output.write_bytes(b'mocked image, not paid media')
 return str(output)
ProductionService.generate_first_frame=frame
async def narration(self,script,**kwargs):
 assert kwargs['request_budget_usd']==.002
 assert os.environ['SHORTSMAKER_EPISODE_ID']
 assert settings.openai_monthly_budget_usd<=.3
 output=settings.output_dir/'offline-narration.json';output.write_text('mocked receipt, not paid speech')
 return str(output)
ProductionService.prepare_narration=narration
''')
        env = {'PYTHONPATH': str(hooks), 'STUDIO_TEST_OUTPUT': str(settings.output_dir),
               'GOOGLE_MONTHLY_BUDGET_KRW': '10000', 'OPENAI_MONTHLY_BUDGET_USD': '1'}
        if new_openings:
            self.state.confirm_script_review()
            service = self.state.new_production_service()
            with patch.dict(os.environ, {**env, 'STUDIO_TEST_NEW_OPENINGS': 'yes'}):
                result = await asyncio.wait_for(
                    service.generate_first_frame(self.script, 0, request_budget_usd=.10), 20)
            self.assertTrue(Path(result).is_file())
            self.assertFalse(self.pending.exists())
            return
        _, path, digest = self.request(operation, narration_budget_usd=.002)
        command = [sys.executable, str(Path('scripts/operate_schedule.py').resolve()), '--schedules',
            str(self.manager.filename), 'run', '--studio-request', str(path), '--request-sha256', digest,
            self.schedule['id'], '--', sys.executable, '-m', 'shorts_maker.services.studio_episode_action', str(path), digest]
        before = google_budget._database_path().read_bytes(), openai_budget._database_path().read_bytes()
        result = await asyncio.to_thread(subprocess.run, command, env={**os.environ, **env},
                                         capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = action.validate_receipt(path, digest)
        self.assertEqual(receipt['kind'], 'path', receipt)
        self.assertTrue(Path(receipt['value']).is_file())
        self.assertFalse(self.pending.exists())
        self.assertEqual(before, (google_budget._database_path().read_bytes(), openai_budget._database_path().read_bytes()))

    async def test_real_cli_child_transports_narration_action_with_existing_episode_caps(self):
        await self.exercise_scoped_transport('narration')

    async def test_studio_dispatch_uses_saved_month_openings_in_the_scoped_child(self):
        protected = self.manager.filename, episode_path(self.record['id'])
        before = [path.read_bytes() for path in protected]
        with patch.object(settings, 'google_budget_month', '2000-01'), patch.object(
                settings, 'openai_budget_month', '2000-01'):
            google_budget.record_google_opening(google_budget._period(), 9000, 'fixture monthly statement')
            openai_budget.record_openai_opening(openai_budget._period(), Decimal('.88'), 'fixture monthly statement')
            await self.exercise_scoped_transport('frame', new_openings=True)
            google = google_budget.budget_status()
            self.assertGreater(google['local_reserved_krw'], 0)
            self.assertEqual(google['requests_by_status']['failed']['requests'], 1)
            self.assertEqual(openai_budget.budget_status()['local_reserved_usd'], 0)
            _, costs = episode_environment(self.record)
            self.assertEqual(costs['google_new_reserved_krw'], google['local_reserved_krw'])
        self.assertEqual([path.read_bytes() for path in protected], before)

    async def test_scoped_narration_dispatch_uses_distinct_zero_cap_and_requires_typed_path_receipt(self):
        self.state.confirm_script_review()
        service = self.state.new_production_service()
        with patch.object(service, '_dispatch', new_callable=AsyncMock, return_value='narration.json') as dispatch:
            self.assertEqual(await service.prepare_narration(self.script, request_budget_usd=0), 'narration.json')
            dispatch.assert_awaited_once_with('narration', self.script, narration_budget_usd=0)
        request, path, digest = self.request('narration', narration_budget_usd=0)
        action.write_message(path.with_suffix('.result.json'), dict(status='returned', request_sha256=digest,
                                                                  kind='production', value=asdict(ProductionResult(True))))
        with self.assertRaisesRegex(ValueError, '단계'):
            action.validate_receipt(path, digest)

    def balance_panel(self):
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        client = Client(page('/episode-balance-fixture'));self.addCleanup(client.delete)
        with client, ui.column() as root:
            render_episode_workspace(self.state, Mock())
        button = next(e for e in root.descendants() if getattr(e, 'text', '') == '회차 잔여 확인')
        handler = next(e.handler for e in button._event_listeners.values() if e.type == 'click')
        async def inspect():
            with client:
                before = asyncio.all_tasks()
                result = handler(None)
                if asyncio.iscoroutine(result):
                    await result
                tasks = asyncio.all_tasks() - before
                if tasks:
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    self.assertFalse(any(isinstance(result, BaseException) for result in results), results)
        return client, root, inspect

    async def test_episode_balance_failure_replaces_old_amount_and_explicit_retry_recovers_readonly(self):
        client, root, inspect = self.balance_panel()
        paths = [self.manager.filename, episode_path(self.record['id']),
                 google_budget._database_path(), openai_budget._database_path()]
        before = [p.read_bytes() for p in paths]
        scope = dict(self.state.operating_scope)
        await inspect()
        text = lambda: '\n'.join(getattr(e, 'text', '') for e in root.descendants())
        self.assertIn('월·회차 중 작은 잔여:', text())
        for provider in (google_budget, openai_budget):
            ledger = provider._database_path()
            backup = ledger.with_suffix('.held')
            ledger.rename(backup)
            try:
                await inspect()
                self.assertNotIn('월·회차 중 작은 잔여:', text())
                self.assertIn('확인 필요', text())
                self.assertIn('기존 장부와 월 사용 기준', text())
                self.assertNotIn('--init', text())
                self.assertFalse(ledger.exists())
            finally:
                backup.rename(ledger)
            await inspect()
            self.assertIn('월·회차 중 작은 잔여:', text())
        self.assertEqual(before, [p.read_bytes() for p in paths])
        self.assertEqual(self.state.operating_scope, scope)
        self.assertIsNone(self.state.production_service)

    async def test_episode_balance_ignores_duplicate_refresh_while_reader_is_inflight(self):
        client, root, inspect = self.balance_panel()
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(function):
            entered.set();await release.wait();return function()
        with patch('shorts_maker.gui.components.episode_workspace.asyncio.to_thread', side_effect=delayed) as read:
            first = asyncio.create_task(inspect())
            await entered.wait()
            second = asyncio.create_task(inspect())
            await asyncio.sleep(0);await asyncio.sleep(0)
            count = read.await_count
            release.set()
            await asyncio.gather(first, second)
            self.assertEqual(count, 1)
        self.assertFalse(self.state.is_busy)

    async def test_episode_balance_shows_smaller_monthly_room_and_clears_stale_period_and_sqlite_errors(self):
        client, root, inspect = self.balance_panel()
        text = lambda: '\n'.join(getattr(e, 'text', '') for e in root.descendants())
        with patch.object(settings, 'google_budget_opening_krw', 9000), patch.object(
                settings, 'openai_budget_opening_usd', .9):
            await inspect()
        self.assertIn('Google ₩1,000 · OpenAI $0.100000', text())
        self.assertIn('KST', text())
        with patch.object(settings, 'google_budget_month', '2000-01'):
            await inspect()
        self.assertNotIn('월·회차 중 작은 잔여:', text())
        self.assertIn('확인 필요', text())
        await inspect()
        with patch('shorts_maker.gui.components.episode_workspace.episode_environment',
                   side_effect=sqlite3.OperationalError('fixture locked ledger')):
            await inspect()
        self.assertNotIn('월·회차 중 작은 잔여:', text())
        self.assertIn('확인 필요', text())

    async def test_episode_balance_ignores_busy_stale_deleted_views_and_late_results(self):
        client, root, inspect = self.balance_panel()
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(function):
            entered.set();await release.wait();return (123, .01)
        with patch('shorts_maker.gui.components.episode_workspace.asyncio.to_thread', side_effect=delayed) as read:
            self.state.pipeline_running = True
            await inspect();read.assert_not_awaited()
            self.state.pipeline_running = False
            task = asyncio.create_task(inspect());await entered.wait()
            root.clear();release.set();await task
            self.assertNotIn('Google ₩123', '\n'.join(getattr(e, 'text', '') for e in client.elements.values()))
            await inspect();self.assertEqual(read.await_count, 1)
        client2, root2, inspect2 = self.balance_panel()
        self.state.detach_operating_scope()
        with patch('shorts_maker.gui.components.episode_workspace.asyncio.to_thread') as read:
            await inspect2();read.assert_not_called()

    async def test_explicit_scope_detach_dialog_preserves_inputs_and_stale_events(self):
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        client = Client(page('/scope-fixture'));self.addCleanup(client.delete)
        refresh = Mock()
        before = self.manager.filename.read_bytes()
        with client:
            render_episode_workspace(self.state, refresh)
            def click(text):
                button = next(e for e in client.elements.values() if getattr(e, 'text', '') == text)
                next(e.handler for e in button._event_listeners.values() if e.type == 'click')(None)
            click('회차 연결 해제');click('취소')
            self.assertIsNotNone(self.state.operating_scope)
            click('회차 연결 해제');click('수동 제작으로 전환')
        self.assertIsNone(self.state.operating_scope)
        self.assertEqual(self.state.script, self.script)
        self.assertEqual(before, self.manager.filename.read_bytes())
        refresh.assert_called_once()
