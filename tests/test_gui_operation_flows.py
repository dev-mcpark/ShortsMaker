"""Offline operation-flow regressions; no API, scheduler, or browser is started."""

import asyncio
import hashlib
import json
import os
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from shorts_maker.gui.components import generation_tab, pipeline_tab, planning_tab, publishing_tab, sources_tab, scheduling_tab
from shorts_maker.gui.state.app_state import AppState
from shorts_maker.planner.models import ShortsScript, VideoScene
from shorts_maker.services.production_service import ProductionProgress, ProductionResult, ProductionService, script_sha256
from shorts_maker.uploader.youtube_uploader import YouTubeUploader
from shorts_maker.utils.scheduler import ScheduleManager


class _Element:
    def __init__(self, kind, args, kwargs):
        self.kind, self.args, self.kwargs = kind, args, kwargs
        self.value = kwargs.get('value')
        self.callback = kwargs.get('on_click')
        self.props_text = ''
        self._props = {}
        self.visible = True
        self.text = args[0] if args and isinstance(args[0], str) else ''
        self.enabled = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def props(self, text='', **kwargs):
        self.props_text += text
        return self

    def on_click(self, callback):
        self.callback = callback
        return self

    def on_value_change(self, callback):
        self.change_callback = callback
        return self

    def bind_enabled_from(self, target, name, backward=None):
        value = getattr(target, name)
        self.enabled = backward(value) if backward else bool(value)
        return self

    def enable(self):
        self.enabled = True

    def disable(self):
        self.enabled = False

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


class _UI:
    """Record rendered handlers while keeping NiceGUI and socket state untouched."""

    def __init__(self):
        self.elements = []
        self.context = SimpleNamespace(client=Mock())

    def refreshable(self, function):
        function.refresh = Mock()
        return function

    def __getattr__(self, kind):
        def create(*args, **kwargs):
            element = _Element(kind, args, kwargs)
            self.elements.append(element)
            return element
        return create

    def find(self, kind, label):
        return next(element for element in self.elements
                    if element.kind == kind and element.args and element.args[0] == label)


class CompletedOutputTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.output = self.root / 'outputs'
        self.output.mkdir()
        self.settings = patch.object(publishing_tab.settings, 'output_dir', self.output)
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def write_output(self, path=None, **overrides):
        video = path or self.output / 'completed.mp4'
        video.write_bytes(b'fixture video bytes')
        report = {
            'schema_version': 1, 'video_path': str(video), 'title': '검토 완료 영상',
            'quality_passed': True, 'video_sha256': hashlib.sha256(video.read_bytes()).hexdigest(),
        }
        report.update(overrides)
        video.with_suffix('.production.json').write_text(json.dumps(report), encoding='utf-8')
        return video, report

    def test_reopen_saved_completed_output_without_replacing_script(self):
        video, report = self.write_output()
        state = AppState(final_video_path='previous.mp4')
        previous_script = object()
        state.script = previous_script
        self.assertEqual(publishing_tab._load_completed_video(state, str(video)), report)
        self.assertEqual(state.final_video_path, str(video))
        self.assertIs(state.script, previous_script)
        self.assertIn('검토 완료 영상 · completed.mp4', publishing_tab._completed_outputs().values())

    def test_invalid_quality_or_changed_hash_preserves_selected_output(self):
        for overrides in ({'quality_passed': False}, {'video_sha256': 'wrong'}):
            with self.subTest(overrides=overrides):
                video, _ = self.write_output(**overrides)
                state = AppState(final_video_path='previous.mp4')
                with self.assertRaises(ValueError):
                    publishing_tab._load_completed_video(state, str(video))
                self.assertEqual(state.final_video_path, 'previous.mp4')

    def test_busy_replacement_is_rejected_for_both_operations(self):
        video, _ = self.write_output()
        for busy_field in ('pipeline_running', 'youtube_upload_in_progress'):
            state = AppState(final_video_path='previous.mp4')
            setattr(state, busy_field, True)
            with self.subTest(busy_field=busy_field), self.assertRaises(ValueError):
                publishing_tab._load_completed_video(state, str(video))
            self.assertEqual(state.final_video_path, 'previous.mp4')

    def test_outside_video_and_symlinked_report_are_rejected(self):
        outside, _ = self.write_output(self.root / 'outside.mp4')
        with self.assertRaises(ValueError):
            publishing_tab._completed_video(str(outside))
        video, _ = self.write_output()
        sidecar = video.with_suffix('.production.json')
        sidecar.unlink()
        sidecar.symlink_to(outside.with_suffix('.production.json'))
        with self.assertRaises(ValueError):
            publishing_tab._completed_video(str(video))
        self.assertEqual(publishing_tab._completed_outputs(), {})

    def test_corrupt_reports_do_not_break_output_list(self):
        video, _ = self.write_output()
        (self.output / 'bad.production.json').write_text('{')
        (self.output / 'list.production.json').write_text('[]')
        self.assertEqual(list(publishing_tab._completed_outputs()), [str(video)])

    def test_completed_outputs_use_file_time_instead_of_filename_order(self):
        old, _ = self.write_output(self.output / 'zzz_older.mp4')
        new, _ = self.write_output(self.output / 'aaa_latest.mp4')
        os.utime(old, (100, 100))
        os.utime(new, (200, 200))
        self.assertEqual(list(publishing_tab._completed_outputs()), [str(new), str(old)])

    def test_known_unloadable_legacy_records_are_not_offered_for_upload(self):
        for change in ({'video_sha256': None}, {'schema_version': 2}, {'quality_passed': False}):
            with self.subTest(change=change):
                video, _ = self.write_output(**change)
                self.assertEqual(publishing_tab._completed_outputs(), {})
                self.assertTrue(video.is_file())

    def render(self, state):
        recorder = _UI()
        with patch.object(publishing_tab, 'ui', recorder), \
                patch.object(publishing_tab, 'render_youtube_connection_panel'), \
                patch.object(publishing_tab, 'card_with_header', lambda *args: recorder.card()):
            publishing_tab.render_publishing_tab(state)
        return recorder

    def test_failed_saved_output_load_preserves_path_and_form(self):
        video, _ = self.write_output(video_sha256='wrong')
        state = AppState(final_video_path='previous.mp4')
        recorder = self.render(state)
        saved = next(element for element in recorder.elements
                     if element.kind == 'select' and element.kwargs.get('label') == '저장된 완성본')
        saved.value = str(video)
        title = recorder.find('input', '영상 제목')
        title.value = '기존 제목'
        with patch.object(publishing_tab, 'safe_notify'):
            recorder.find('button', '완성본 불러오기').callback()
        self.assertEqual(state.final_video_path, 'previous.mp4')
        self.assertEqual(title.value, '기존 제목')

    def test_other_scripts_metadata_cannot_replace_selected_video_metadata(self):
        video, _ = self.write_output(script_sha256='different script')
        state = AppState(final_video_path=str(video))
        state.script = Mock()
        state.script.model_dump.return_value = {'title': '다른 각본'}
        recorder = self.render(state)
        title = recorder.find('input', '영상 제목')
        title.value = '선택한 영상 제목'
        with patch.object(publishing_tab, 'safe_notify') as notify:
            recorder.find('button', '각본에서 게시 정보 가져오기').callback()
        self.assertEqual(title.value, '선택한 영상 제목')
        self.assertEqual(notify.call_args.kwargs['type'], 'warning')

    def test_saved_multi_source_cut_prefills_every_credit_without_reloading_a_script(self):
        primary = 'https://example.com/source'
        supporting = 'https://example.com/second'
        video, _ = self.write_output(source_url=primary, supporting_source_urls=[supporting, primary])
        recorder = self.render(AppState(final_video_path=str(video)))
        description = recorder.find('textarea', '영상 설명·출처').value
        self.assertEqual(description, f'출처: {primary}\n\n출처: {supporting}')

    def test_omitted_credit_stops_before_dispatch_and_can_be_added_without_overwriting_prose(self):
        primary = 'https://example.com/source'
        supporting = 'https://example.com/second'
        video, _ = self.write_output(source_url=primary, supporting_source_urls=[supporting])
        sidecar = video.with_suffix('.production.json')
        original = sidecar.read_bytes()
        state = AppState(final_video_path=str(video))
        service = Mock()
        service.upload_to_youtube = AsyncMock(return_value=ProductionResult(True, youtube_id='fixture_id'))
        state.get_or_create_service = Mock(return_value=service)
        recorder = self.render(state)
        self.set_form(recorder)
        field = recorder.find('textarea', '영상 설명·출처')
        text = f'직접 작성한 설명입니다.\n출처: {primary}'
        field.value = text
        upload = recorder.find('button', 'YouTube에 비공개 업로드')
        with patch.object(publishing_tab, 'safe_notify') as notify:
            asyncio.run(upload.callback())
            self.assertIn('누락된 출처 추가', notify.call_args.args[0])
            state.get_or_create_service.assert_not_called()
            self.assertEqual(field.value, text)
            add = recorder.find('button', '누락된 출처 추가')
            add.callback()
            add.callback()
            complete = f'{text}\n\n출처: {supporting}'
            self.assertEqual(field.value, complete)
            asyncio.run(upload.callback())
        service.upload_to_youtube.assert_awaited_once()
        self.assertEqual(service.upload_to_youtube.await_args.args[1]['description'], complete)
        self.assertEqual(sidecar.read_bytes(), original)

    def test_upload_uses_configured_service_before_busy_state(self):
        video, _ = self.write_output()
        state = AppState(final_video_path=str(video))
        service = Mock()
        service.upload_to_youtube = AsyncMock(return_value=ProductionResult(True, youtube_id='ABC123def45'))

        def get_service():
            self.assertFalse(state.is_busy)
            return service

        state.get_or_create_service = Mock(side_effect=get_service)
        recorder = self.render(state)
        recorder.find('input', '영상 제목').value = '검토 제목'
        next(element for element in recorder.elements if element.kind == 'radio').value = 'yes'
        with patch.object(publishing_tab, 'safe_notify'):
            asyncio.run(recorder.find('button', 'YouTube에 비공개 업로드').callback())
        service.upload_to_youtube.assert_awaited_once_with(str(video), {
            'title': '검토 제목', 'description': '', 'tags': [], 'contains_synthetic_media': True,
        }, expected_video_sha256=hashlib.sha256(video.read_bytes()).hexdigest())
        self.assertFalse(state.youtube_upload_in_progress)

    def test_active_planning_blocks_upload_before_service_creation(self):
        state = AppState(pipeline_running=True, final_video_path='previous.mp4')
        state.get_or_create_service = Mock()
        recorder = self.render(state)
        asyncio.run(recorder.find('button', 'YouTube에 비공개 업로드').callback())
        state.get_or_create_service.assert_not_called()

    def test_reopened_episode_video_waits_for_matching_script_review(self):
        script = ShortsScript(title='회차 대본', description='설명', tags=[], mood='calm', style='explainer',
                              generation_mode='video', source_name='테스트', source_url='https://example.com/story', scenes=[
            VideoScene(scene_number=1, script_text='회차 원문입니다.', visual_description='Market')
        ])
        from shorts_maker.utils.scheduler import ScheduleManager
        manager = ScheduleManager(str(self.root / 'episode-schedules.json'), queue_only=True)
        record = manager.create_schedule('회차', '09:00')
        manager.update_schedule(record['id'], {'last_episode_id': 'test'})
        state = AppState(script=script, operating_scope={'episode_id': 'test',
            'schedule_id': record['id'], 'schedules_file': str(manager.filename)})
        digest = script_sha256(script.model_dump(mode='json'))
        for recorded_hash, reviewed, expected in (
            (digest, False, '각본 확인 완료'),
            ('another-script', True, '현재 회차 대본과 다릅니다'),
        ):
            with self.subTest(reviewed=reviewed):
                video, _ = self.write_output(script_sha256=recorded_hash)
                state.final_video_path = str(video)
                state.reviewed_script_sha256 = None
                if reviewed:
                    state.confirm_script_review()
                state.get_or_create_service = Mock()
                recorder = self.render(state)
                button = recorder.find('button', 'YouTube에 비공개 업로드')
                self.assertFalse(button.enabled)
                self.assertTrue(any(expected in item.text for item in recorder.elements))
                self.set_form(recorder)
                with patch.object(publishing_tab, 'safe_notify'):
                    asyncio.run(button.callback())
                state.get_or_create_service.assert_not_called()
        video, _ = self.write_output(script_sha256=digest)
        state.final_video_path = str(video)
        self.assertTrue(self.render(state).find('button', 'YouTube에 비공개 업로드').enabled)
        state.remember_script_draft(state.script_editor_key(), '{')
        recorder = self.render(state)
        self.assertTrue(any('미적용 대본 수정' in item.text for item in recorder.elements))
        self.assertFalse(recorder.find('button', 'YouTube에 비공개 업로드').enabled)

    def test_upload_result_controls_distinguish_pending_and_confirmed(self):
        video, _ = self.write_output(youtube_id='already_saved')
        state = AppState(final_video_path=str(video))
        state.get_or_create_service = Mock()
        pending = video.with_suffix('.upload-pending.json')
        pending.symlink_to(pending.with_name('missing.json'))
        recorder = self.render(state)
        self.assertTrue(any('업로드 결과 대조' in item.text for item in recorder.elements))
        self.assertFalse(recorder.find('button', 'YouTube에 비공개 업로드').enabled)
        self.assertFalse(any(item.kind == 'link' and 'YouTube 검토본' in item.text for item in recorder.elements))
        pending.unlink()
        recorder = self.render(state)
        self.assertFalse(recorder.find('button', 'YouTube에 비공개 업로드').enabled)
        self.assertTrue(any('YouTube 검토본 열기' in item.text for item in recorder.elements))
        self.set_form(recorder)
        with patch.object(publishing_tab, 'safe_notify'):
            asyncio.run(recorder.find('button', 'YouTube에 비공개 업로드').callback())
        state.get_or_create_service.assert_not_called()

    def test_late_pending_marker_blocks_open_upload_button_before_dispatch(self):
        video, _ = self.write_output()
        state = AppState(final_video_path=str(video))
        state.get_or_create_service = Mock()
        recorder = self.render(state)
        self.set_form(recorder)
        button = recorder.find('button', 'YouTube에 비공개 업로드')
        self.assertTrue(button.enabled)
        video.with_suffix('.upload-pending.json').write_text('{}')
        with patch.object(publishing_tab, 'safe_notify') as notify:
            asyncio.run(button.callback())
        self.assertIn('업로드 결과 대조', notify.call_args.args[0])
        state.get_or_create_service.assert_not_called()

    def test_retained_upload_claim_requires_exact_later_result_before_reuse(self):
        video, report = self.write_output()
        metadata = {'title': '검토본', 'contains_synthetic_media': False}
        upload = YouTubeUploader.build_upload_body(metadata)
        pending = ProductionService._claim_upload(str(video), report['video_sha256'], upload)
        marker = json.loads(pending.read_text())
        service = ProductionService()
        service._get_uploader = Mock()
        self.assertIsNotNone(service._record_upload(str(video), 'already_saved', upload))
        state = AppState(final_video_path=str(video))
        recorder = self.render(state)
        self.assertFalse(recorder.find('button', 'YouTube에 비공개 업로드').enabled)
        self.assertTrue(any('YouTube 검토본 열기' in item.text for item in recorder.elements))
        with patch('shorts_maker.services.production_service.check_video_quality'):
            self.assertEqual(asyncio.run(service.upload_to_youtube(str(video), metadata)).youtube_id, 'already_saved')
            for corruption in ({'video_sha256': 'wrong'}, {'video_path': 'another.mp4'},
                               {'youtube_upload_request': {}},
                               {'started_at_utc': '2999-01-01T00:00:00Z'},
                               {'started_at_utc': '2000-01-01T00:00:00'}):
                with self.subTest(corruption=corruption):
                    pending.write_text(json.dumps({**marker, **corruption}))
                    before = pending.read_bytes()
                    recorder = self.render(state)
                    self.assertFalse(recorder.find('button', 'YouTube에 비공개 업로드').enabled)
                    self.assertFalse(any('YouTube 검토본 열기' in item.text for item in recorder.elements))
                    self.assertFalse(asyncio.run(service.upload_to_youtube(str(video), metadata)).success)
                    self.assertEqual(pending.read_bytes(), before)
        service._get_uploader.assert_not_called()

    def set_form(self, recorder, title='게시 초안', disclosure='no'):
        recorder.find('input', '영상 제목').value = title
        recorder.find('textarea', '영상 설명·출처').value = '직접 수정한 설명'
        recorder.find('input', '태그 (쉼표로 구분)').value = '건축,일상'
        next(e for e in recorder.elements if e.kind == 'radio').value = disclosure
        recorder.find('input', '영상 제목').change_callback()

    def test_publishing_input_survives_rerender_without_writing_report(self):
        video, _ = self.write_output()
        sidecar = video.with_suffix('.production.json')
        original = sidecar.read_bytes()
        state = AppState(final_video_path=str(video))
        first = self.render(state)
        self.set_form(first)
        second = self.render(state)
        self.assertEqual(second.find('input', '영상 제목').value, '게시 초안')
        self.assertEqual(second.find('textarea', '영상 설명·출처').value, '직접 수정한 설명')
        self.assertEqual(second.find('input', '태그 (쉼표로 구분)').value, '건축,일상')
        self.assertEqual(next(e for e in second.elements if e.kind == 'radio').value, 'no')
        self.assertEqual(sidecar.read_bytes(), original)

    def test_unselected_form_is_retained_but_does_not_transfer_to_selected_video(self):
        state = AppState()
        self.set_form(self.render(state))
        self.assertEqual(self.render(state).find('input', '영상 제목').value, '게시 초안')
        video, _ = self.write_output(title='실제 영상 제목')
        state.final_video_path = str(video)
        selected = self.render(state)
        self.assertEqual(selected.find('input', '영상 제목').value, '실제 영상 제목')
        self.assertIsNone(next(e for e in selected.elements if e.kind == 'radio').value)

    def test_different_videos_keep_separate_drafts_and_stale_widgets_cannot_change_selection(self):
        first, _ = self.write_output(self.output / 'first.mp4', title='첫 영상')
        second, _ = self.write_output(self.output / 'second.mp4', title='둘째 영상')
        state = AppState(final_video_path=str(first))
        old = self.render(state)
        self.set_form(old, '첫 영상 초안', 'yes')
        state.final_video_path = str(second)
        self.set_form(self.render(state), '둘째 영상 초안', 'no')
        self.set_form(old, '늦게 도착한 첫 영상 입력')
        self.assertEqual(self.render(state).find('input', '영상 제목').value, '둘째 영상 초안')
        state.final_video_path = str(first)
        self.assertEqual(self.render(state).find('input', '영상 제목').value, '첫 영상 초안')

    def test_changed_video_hash_resets_form_and_blocks_stale_upload_before_service(self):
        video, report = self.write_output(title='원래 영상')
        state = AppState(final_video_path=str(video))
        old = self.render(state)
        self.set_form(old, '원래 영상 초안', 'yes')
        video.write_bytes(b'new video identity')
        report.update(title='교체 영상', video_sha256=hashlib.sha256(video.read_bytes()).hexdigest())
        video.with_suffix('.production.json').write_text(json.dumps(report))
        fresh = self.render(state)
        self.assertEqual(fresh.find('input', '영상 제목').value, '교체 영상')
        self.assertIsNone(next(e for e in fresh.elements if e.kind == 'radio').value)
        state.get_or_create_service = Mock()
        with patch.object(publishing_tab, 'safe_notify'):
            asyncio.run(old.find('button', 'YouTube에 비공개 업로드').callback())
        state.get_or_create_service.assert_not_called()

    def test_explicit_reset_restores_recorded_metadata_without_editing_report(self):
        video, _ = self.write_output(title='저장된 제목', contains_synthetic_media=True)
        sidecar = video.with_suffix('.production.json')
        original = sidecar.read_bytes()
        state = AppState(final_video_path=str(video))
        recorder = self.render(state)
        self.set_form(recorder, '수정한 제목', 'no')
        recorder.find('button', '게시 입력 되돌리기').callback()
        self.assertEqual(recorder.find('input', '영상 제목').value, '저장된 제목')
        self.assertEqual(next(e for e in recorder.elements if e.kind == 'radio').value, 'yes')
        self.assertEqual(sidecar.read_bytes(), original)

    def test_failed_metadata_reset_preserves_existing_draft(self):
        video, _ = self.write_output()
        state = AppState(final_video_path=str(video))
        recorder = self.render(state)
        self.set_form(recorder)
        before = dict(state.publishing_drafts)
        video.write_bytes(b'changed without new quality record')
        with patch.object(publishing_tab, 'safe_notify'):
            recorder.find('button', '게시 입력 되돌리기').callback()
        self.assertEqual(state.publishing_drafts, before)
        self.assertEqual(recorder.find('input', '영상 제목').value, '게시 초안')


class ScheduleDeletionTests(TestCase):
    def test_uploaded_round_does_not_offer_old_draft_load_action(self):
        from test_gui_creation_flows import script
        with TemporaryDirectory() as temp:
            manager = ScheduleManager(str(Path(temp) / 'schedules.json'))
            for uploaded in (False, True):
                record = manager.create_schedule('검토', '09:00', 'Every 2 Weeks', enabled=False)
                manager.update_schedule(record['id'], {
                    'last_result': 'script_review_pending', 'review_operator': 'agent',
                    'last_script': script().model_dump(mode='json'), 'last_youtube_id': 'private1234' if uploaded else None,
                })
                if not uploaded:
                    draft_id = record['id']
            before = manager.filename.read_bytes()
            source = Mock()
            source.get_categories.return_value = []
            source.load_sources.return_value = {}
            recorder = _UI()
            state = AppState(final_video_path='newer-comparison.mp4')
            navigate = Mock()
            with patch.object(scheduling_tab, 'ui', recorder), \
                    patch.object(scheduling_tab, 'schedule_manager', manager), \
                    patch.object(scheduling_tab, 'SourceManager', return_value=source), \
                    patch.object(scheduling_tab, 'card_with_header', lambda *args: recorder.card()):
                scheduling_tab.render_scheduling_tab(state, navigate)
                actions = [e for e in recorder.elements if e.kind == 'button'
                           and e.args and e.args[0] == '검토할 각본 불러오기']
                self.assertEqual(len(actions), 1)
                self.assertEqual(manager.filename.read_bytes(), before)
                original = manager.get_schedule(draft_id)
                manager.update_schedule(draft_id, {'last_script': script().model_copy(
                    update={'title': '다음 대본'}).model_dump(mode='json')})
                with patch.object(scheduling_tab, 'safe_notify') as notify:
                    actions[0].callback()
                    self.assertIn('회차 상태가 변경됐습니다', notify.call_args.args[0])
                navigate.assert_not_called()
                self.assertIsNone(state.script)
                manager.update_schedule(draft_id, {'last_script': original['last_script']})
                manager.update_schedule(draft_id, {'last_youtube_id': 'nowattached1'})
                with patch.object(scheduling_tab, 'safe_notify'):
                    actions[0].callback()
                self.assertEqual(state.final_video_path, 'newer-comparison.mp4')
                self.assertIsNone(state.script)
            self.assertIsNotNone(manager.get_schedule(draft_id))

    def test_pending_or_active_round_cannot_be_deleted_and_history_survives(self):
        with TemporaryDirectory() as temp:
            manager = ScheduleManager(str(Path(temp) / 'schedules.json'))
            for status in ('operator_pending', 'run_in_progress', 'script_review_pending'):
                with self.subTest(status=status):
                    record = manager.create_schedule('작업', '09:00', 'Every 2 Weeks', enabled=False)
                    manager.update_schedule(record['id'], {
                        'last_result': status, 'review_operator': 'agent',
                        'last_run': '2026-11-04T10:06:00', 'run_count': 1,
                    })
                    before = manager.filename.read_bytes()
                    with self.assertRaises(ValueError):
                        manager.delete_schedule(record['id'])
                    self.assertEqual(manager.filename.read_bytes(), before)
                    self.assertIsNotNone(manager.get_schedule(record['id']))
                    self.assertTrue(any(row['schedule_id'] == record['id']
                                        for row in manager.get_execution_history()))

    def test_unused_inactive_schedule_can_still_be_deleted(self):
        with TemporaryDirectory() as temp:
            manager = ScheduleManager(str(Path(temp) / 'schedules.json'))
            record = manager.create_schedule('미사용', '09:00', enabled=False)
            self.assertTrue(manager.delete_schedule(record['id']))
            self.assertIsNone(manager.get_schedule(record['id']))


class PlanningCallbackTests(TestCase):
    def render(self, state, *, paid):
        recorder = _UI()
        source = Mock()
        source.get_categories.return_value = []
        source.load_sources.return_value = {}
        with patch.object(pipeline_tab, 'ui', recorder), \
                patch.object(pipeline_tab, 'SourceManager', Mock(return_value=source)), \
                patch.object(pipeline_tab, 'safe_notify'), \
                patch.object(pipeline_tab, 'settings', Mock(paid_production_enabled=paid)):
            pipeline_tab.render_pipeline_tab(state)
        return recorder, recorder.find('button', '각본 기획 시작').callback

    def test_disabled_paid_actions_do_not_clear_previous_result(self):
        state = AppState(final_video_path='existing.mp4', generated_clips=['scene.mp4'])
        state.script = object()
        previous = state.script
        state.new_production_service = Mock()
        _, callback = self.render(state, paid=False)
        with patch.object(pipeline_tab, 'settings', Mock(paid_production_enabled=False)), \
                patch.object(pipeline_tab, 'safe_notify'):
            asyncio.run(callback())
        state.new_production_service.assert_not_called()
        self.assertIs(state.script, previous)
        self.assertEqual(state.final_video_path, 'existing.mp4')
        self.assertEqual(state.generated_clips, ['scene.mp4'])

    def test_active_upload_blocks_planning_before_service_creation(self):
        state = AppState(youtube_upload_in_progress=True, final_video_path='existing.mp4')
        state.new_production_service = Mock()
        _, callback = self.render(state, paid=True)
        with patch.object(pipeline_tab, 'safe_notify'):
            asyncio.run(callback())
        state.new_production_service.assert_not_called()
        self.assertEqual(state.final_video_path, 'existing.mp4')

    def test_failed_planning_keeps_previous_assets_and_stops_monitor(self):
        state = AppState(final_video_path='existing.mp4', generated_clips=['scene.mp4'])
        state.script = object()
        previous = state.script
        service = Mock(progress=ProductionProgress())
        service.full_pipeline = AsyncMock(return_value=ProductionResult(False, error='fixture failure'))
        state.new_production_service = Mock(return_value=service)
        recorder, callback = self.render(state, paid=True)
        with patch.object(pipeline_tab, 'ui', recorder), \
                patch.object(pipeline_tab, 'settings', Mock(paid_production_enabled=True)), \
                patch.object(pipeline_tab, 'safe_notify'), patch.object(pipeline_tab, 'safe_refresh'), \
                patch.object(pipeline_tab, 'safe_set_visibility'):
            asyncio.run(callback())
        service.full_pipeline.assert_awaited_once()
        self.assertFalse(state.pipeline_running)
        self.assertIs(state.script, previous)
        self.assertEqual(state.final_video_path, 'existing.mp4')
        self.assertEqual(state.generated_clips, ['scene.mp4'])
        self.assertEqual(state.pipeline_history[-1]['title'], '각본 기획 실패')

    def test_successful_pipeline_keeps_context_for_workspace_feedback(self):
        from test_gui_creation_flows import script
        from shorts_maker.planner.models import ScriptGenerationContext
        state = AppState()
        context = ScriptGenerationContext(source_item={'url': 'https://example.com'})
        service = Mock(progress=ProductionProgress())
        service.full_pipeline = AsyncMock(return_value=ProductionResult(
            True, script=script(), review_pending=True, script_context=context))
        state.new_production_service = Mock(return_value=service)
        recorder, start = self.render(state, paid=True)
        with patch.object(pipeline_tab, 'ui', recorder), \
                patch.object(pipeline_tab, 'settings', Mock(paid_production_enabled=True)), \
                patch.object(pipeline_tab, 'safe_notify'), patch.object(pipeline_tab, 'safe_refresh'):
            asyncio.run(start())
        self.assertIs(state.script_context, context)
        self.assertFalse(state.is_busy)


class SourceCallbackTests(TestCase):
    def render(self, manager):
        recorder = _UI()
        manager.load_sources.return_value = {}
        with patch.object(sources_tab, 'ui', recorder), \
                patch.object(sources_tab, 'SourceManager', Mock(return_value=manager)):
            sources_tab.render_sources_tab(AppState())
        return recorder

    def test_whitespace_category_is_rejected_before_persistence(self):
        manager = Mock()
        recorder = self.render(manager)
        recorder.find('input', '카테고리').value = '   '
        recorder.find('input', 'RSS 피드 URL').value = 'https://example.com/rss'
        with patch.object(sources_tab, 'safe_notify'):
            recorder.find('button', 'RSS 소스 추가').callback()
        manager.add_source.assert_not_called()

    def test_recommended_feed_write_failure_is_reported(self):
        manager = Mock()
        manager.add_source.side_effect = OSError('fixture disk failure')
        recorder = self.render(manager)
        button = next(element for element in recorder.elements
                      if element.kind == 'button' and 'TechCrunch 피드 추가' in element.props_text)
        with patch.object(sources_tab, 'safe_notify') as notify, \
                patch.object(sources_tab, 'safe_refresh') as refresh:
            button.callback()
        self.assertEqual(notify.call_args.kwargs['type'], 'negative')
        manager.add_source.assert_called_once()


class LocalReviewInterfaceTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = ShortsScript(title='파일명이 아닌 실제 이야기 제목', description='Source', tags=[], mood='calm', style='explainer',
            source_url='https://example.com/article', source_name='Source', generation_mode='video',
            scenes=[VideoScene(scene_number=n, script_text=f'Scene {n}', visual_description='One bus')
                    for n in range(1, 4)])
        self.state = AppState(script=self.script, mode='video')
        self.state.confirm_script_review()
        self.record = self.root / 'review.json'
        self.record.write_text(json.dumps({'frame_path': 'approved.png', 'must_show': ['one bus'],
            'must_avoid': ['extra bus'], 'reviewer_note': 'Reviewed'}))

    def test_script_search_keeps_older_titles_and_skips_invalid_or_outside_files(self):
        for n in range(7):
            path = self.root / f'script_{9-n}.json'
            path.write_text(self.script.model_copy(update={'title': f'Full title {n}'}).model_dump_json())
            os.utime(path, (100+n, 100+n))
        (self.root / 'broken.json').write_text('{')
        (self.root / 'list.json').write_text('[]')
        outside = self.root / 'outside'
        outside.mkdir()
        secret = outside / 'script.json'
        secret.write_text(self.script.model_dump_json())
        # A separate script root must not follow a link to another workspace location.
        script_dir = self.root / 'scripts'
        script_dir.mkdir()
        (script_dir / 'outside.json').symlink_to(secret)
        with patch.object(planning_tab.settings, 'scripts_dir', script_dir):
            self.assertEqual(planning_tab._saved_script_options(), {})
        with patch.object(planning_tab.settings, 'scripts_dir', self.root):
            options = planning_tab._saved_script_options()
        self.assertEqual(len(options), 7)
        self.assertEqual(next(iter(options)), 'script_3.json')
        self.assertIn('Full title 0 · script_9.json', options.values())

    def test_frame_summary_folds_approved_scenes_and_updates_after_explicit_review(self):
        recorder = _UI()
        changed = Mock()
        def verified(script, scene):
            if scene.scene_number == 3:
                raise ValueError('unreviewed')
            return 'approved.png', 'hash'
        with patch.object(generation_tab, 'ui', recorder), patch.object(
                generation_tab, 'verified_first_frame', side_effect=verified), patch.object(
                generation_tab, 'review_path', return_value=self.record), patch.object(
                generation_tab, 'inspect_frame', return_value='hash'), patch.object(
                generation_tab, 'approve_first_frame') as approve, patch.object(generation_tab, 'safe_notify'):
            generation_tab.render_first_frame_reviews(self.state, on_review_change=changed)
            panels = [e for e in recorder.elements if e.kind == 'expansion']
            self.assertIn('승인 2/3', panels[0].text)
            self.assertEqual([e.value for e in panels[1:]], [False, False, True])
            approve.assert_not_called()
            inputs = [e for e in recorder.elements if e.kind == 'input' and e.text == '첫 프레임 PNG/JPEG 경로']
            notes = [e for e in recorder.elements if e.kind == 'input' and e.text == '검토 의견']
            criteria = [e for e in recorder.elements if e.kind == 'textarea']
            inputs[-1].value, notes[-1].value = 'candidate.png', 'Source and image checked'
            criteria[-2].value, criteria[-1].value = 'one bus', 'extra bus'
            [e for e in recorder.elements if e.kind == 'button' and e.text == '이미지 미리보기'][-1].callback()
            [e for e in recorder.elements if e.kind == 'button' and e.text == '이 첫 프레임 승인'][-1].callback()
            approve.assert_called_once()
            changed.assert_called_once()
            self.assertIn('승인 3/3', panels[0].text)
            self.assertIn('승인됨', panels[-1].text)

    def test_raw_summary_keeps_rejected_and_unknown_results_open_without_paid_calls(self):
        recorder = _UI()
        verdicts = {1: 'approved', 2: 'rejected', 3: 'stale'}
        service = Mock(max_veo_attempts=1)
        service.video_spec.return_value = ('veo-3.1-fast-generate-001', 6)
        service.review_clip_path.side_effect = lambda script, index: ('cached.mp4', 'hash')
        self.state.get_or_create_service = lambda: service
        with patch.object(generation_tab, 'ui', recorder), patch.object(
                generation_tab, 'review_path', return_value=self.record), patch.object(
                generation_tab, 'raw_clip_sha256', return_value='preview-digest'), patch.object(
                generation_tab, 'raw_review_status', side_effect=lambda script, scene, *args: verdicts[scene.scene_number]), patch.object(
                generation_tab, 'load_raw_verdict', return_value={'reviewer_note': 'Stored note'}), patch.object(
                generation_tab, 'save_raw_verdict') as save, patch.object(generation_tab, 'safe_notify'), patch.object(
                generation_tab.settings, 'paid_production_enabled', False):
            generation_tab.render_raw_clip_reviews(self.state)
            panels = [e for e in recorder.elements if e.kind == 'expansion']
            self.assertIn('승인 1/3', panels[0].text)
            self.assertEqual([e.value for e in panels[1:]], [False, True, True])
            self.assertIn('원본 제외', panels[2].text)
            self.assertIn('판정 무효', panels[3].text)
            self.assertEqual(len([e for e in recorder.elements if e.kind == 'button' and e.text == '저장된 원본 다시 확인']), 3)
            verdicts[2] = 'approved'
            [e for e in recorder.elements if e.kind == 'button' and e.text == '원본 승인'][1].callback()
            save.assert_called_once()
            self.assertEqual(save.call_args.kwargs['expected_clip_sha256'], 'preview-digest')
            self.assertIn('승인 2/3', panels[0].text)
            self.assertFalse(panels[2].value)
            service.generate_review_clip.assert_not_called()

    def test_missing_raw_cannot_be_generated_in_review_mode(self):
        recorder = _UI()
        service = Mock(max_veo_attempts=1)
        service.video_spec.return_value = ('veo-3.1-fast-generate-001', 6)
        service.review_clip_path.side_effect = [
            (None, 'hash'), ValueError('uncertain request'), (None, 'hash')]
        self.state.get_or_create_service = lambda: service
        with patch.object(generation_tab, 'ui', recorder), patch.object(
                generation_tab, 'review_path', return_value=self.record), patch.object(
                generation_tab.settings, 'paid_production_enabled', False):
            generation_tab.render_raw_clip_reviews(self.state)
        buttons = [e for e in recorder.elements if e.kind == 'button' and e.text == '이 장면 Veo 원본 생성']
        self.assertTrue(all(not e.enabled for e in buttons))
        group = next(e for e in recorder.elements if e.kind == 'expansion')
        self.assertIn('승인 0/3', group.text)
        service.generate_review_clip.assert_not_called()

    def test_old_raw_card_cannot_judge_a_replacement_or_submit_from_recheck(self):
        recorder = _UI()
        service = Mock(max_veo_attempts=1)
        service.video_spec.return_value = ('veo-3.1-lite-generate-001', 6)
        service.review_clip_path.return_value = ('old/clip.mp4', 'old-frame')
        service.generate_review_clip = AsyncMock(return_value='unexpected-new.mp4')
        self.state.get_or_create_service = Mock(return_value=service)
        with patch.object(generation_tab, 'ui', recorder), patch.object(
                generation_tab, 'review_path', return_value=self.record), patch.object(
                generation_tab, 'raw_review_status', return_value='pending'), patch.object(
                generation_tab, 'raw_clip_sha256', return_value='old-digest'), patch.object(
                generation_tab, 'save_raw_verdict') as save, patch.object(
                generation_tab, 'safe_notify') as notify, patch.object(
                generation_tab.settings, 'paid_production_enabled', True):
            generation_tab.render_raw_clip_reviews(self.state)
            recorder.find('input', '원본 판정 의견').value = '이전 구도 검토'
            recheck = next(e.callback for e in recorder.elements
                           if e.kind == 'button' and e.text == '저장된 원본 다시 확인')
            service.review_clip_path.return_value = ('new/clip.mp4', 'new-frame')
            recorder.find('button', '원본 승인').callback()
            with self.subTest('stale verdict'):
                save.assert_not_called()
                self.assertIn('다시 확인', notify.call_args.args[0])
            service.review_clip_path.return_value = (None, 'new-frame')
            result = recheck()
            if asyncio.iscoroutine(result):
                asyncio.run(result)
            with self.subTest('read-only recheck'):
                service.generate_review_clip.assert_not_awaited()
