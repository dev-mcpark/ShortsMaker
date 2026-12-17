"""Real local clocks/ledgers; provider planning and uploads remain offline."""

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from scripts.operate_schedule import run_scoped
from shorts_maker.planner.models import ShortsScript, VideoScene
from shorts_maker.services import google_budget, openai_budget, operating_budget
from shorts_maker.services import scheduled_planning
from shorts_maker.services.operating_status import operator_status, schedule_sha256
from shorts_maker.services.work_drafts import script_draft_key
from shorts_maker.services.operating_budget import begin_episode, episode_environment, episode_path, load_episode
from shorts_maker.services.production_service import ProductionResult, script_sha256
from shorts_maker.utils.config import settings
from shorts_maker.utils.scheduler import ScheduleManager


class OperatingHandoffTests(unittest.TestCase):
    def test_single_revision_uses_only_validator_and_same_episode(self):
        from shorts_maker.services import revision_validation as rv
        from shorts_maker.services.audio_choices import save_audio_choices
        from shorts_maker.services.work_drafts import save_work_draft, read_work_draft
        from test_gui_creation_flows import script as sample
        from unittest.mock import Mock
        record = self.queued_episode()
        sid = self.schedule['id']
        expected = self.manager.update_schedule(sid, {'last_result': 'music_selection_required'})
        script = sample()
        script.scenes = [script.scenes[0].model_copy(update={'scene_number': n}) for n in range(1, 6)]
        script.mood = 'calm'
        draft = save_work_draft(None, script.model_dump_json(), {})
        original = save_work_draft(None, script.model_copy(update={'title': '원래 대본'}).model_dump_json(), {})
        save_audio_choices(script, {'tts_voice': 'nova', 'bgm_mood': 'auto', 'bgm_track': '', 'bgm_volume': 0})
        messages = rv.ScriptValidator.review_messages(script, '확인한 원문')
        price = rv.chat_reservation_usd(rv.PRIMARY_CHAT_MODEL, messages, rv.ScriptValidator.MAX_COMPLETION_TOKENS)
        ep = episode_path(record['id'])
        request = ep.with_suffix('.revision-request.json')
        request.write_text(json.dumps({'episode_id': record['id'], 'schedule_sha256': schedule_sha256(expected),
            'source_excerpt': '확인한 원문', 'source_url': script.source_url,
            'original': original.name, 'original_sha256': read_work_draft(original.name)[1],
            'candidate': draft.name, 'candidate_sha256': read_work_draft(draft.name)[1],
            'request_messages_sha256': hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).hexdigest(),
            'model': rv.PRIMARY_CHAT_MODEL, 'reservation_estimate_usd': str(price)}))
        digest = hashlib.sha256(request.read_bytes()).hexdigest()
        cmd = rv.worker_command(self.manager, sid, digest)
        with self.assertRaises(ValueError):
            run_scoped(self.manager, sid, ['other'], revision_sha256=digest)
        with self.assertRaises(ValueError):
            rv.preflight(self.manager, sid, 'wrong digest')
        self.assertEqual(rv.prepared_revision(self.manager, expected)[0], digest)
        planner = Mock(_validate_and_save=AsyncMock(return_value=script))
        def child(command, cwd, env):
            with patch.dict(os.environ, env), patch.object(settings, 'paid_production_enabled', True), patch.object(
                    settings, 'openai_monthly_budget_usd', float(env['OPENAI_MONTHLY_BUDGET_USD'])), patch.object(
                    rv, 'ScriptPlanner', wraps=rv.ScriptPlanner) as factory:
                factory.SUPPORTED_MOODS = ('calm',)
                factory.MIN_SCENES, factory.MAX_SCENES = 5, 7
                factory.return_value = planner
                rv.execute(self.manager, sid, digest)
            return SimpleNamespace(returncode=0)
        with patch('subprocess.run', side_effect=child):
            self.assertEqual(run_scoped(self.manager, sid, cmd, revision_sha256=digest), 0)
        planner._validate_and_save.assert_awaited_once_with(script, {'content': '확인한 원문'})
        after = self.manager.get_schedule(sid)
        self.assertEqual(after['last_episode_id'], record['id'])
        self.assertEqual(after['last_result'], 'script_review_pending')
        self.assertFalse(after['enabled'])
        self.assertEqual(json.loads(ep.with_suffix('.script.json').read_text()), after['last_script'])
        self.assertFalse(ep.with_suffix('.operation.pending.json').exists())
        self.manager.update_schedule(sid, {'last_result': 'music_selection_required', 'last_script': None})
        with self.assertRaises(ValueError):
            rv.preflight(self.manager, sid, digest)

    def test_revision_cli_routes_only_fixed_command_before_any_spend(self):
        from scripts import operate_schedule
        digest = 'a' * 64
        sid = self.schedule['id']
        with patch.object(sys, 'argv', ['operate_schedule.py', '--schedules', str(self.manager.filename),
                'run', '--validate-revision', digest, sid]), patch.object(operate_schedule, 'run_scoped', return_value=0) as scoped:
            with self.assertRaises(SystemExit) as exit_code:
                operate_schedule.main()
        self.assertEqual(exit_code.exception.code, 0)
        self.assertEqual(scoped.call_args.args[2][-3:], ['_validate-revision', sid, digest])
        self.assertEqual(scoped.call_args.kwargs, {'revision_sha256': digest})

    def stopped_revision_fixture(self):
        from shorts_maker.services import revision_validation as rv
        from shorts_maker.services.audio_choices import save_audio_choices
        from shorts_maker.services.work_drafts import WriterSource, save_work_draft
        from test_gui_creation_flows import script as sample

        record = self.queued_episode()
        expected = self.manager.update_schedule(self.schedule['id'], {'last_result': 'music_selection_required'})
        self.enterContext(patch.object(settings, 'scripts_dir', self.root / 'scripts'))
        rejected = sample()
        rejected.scenes = [rejected.scenes[0].model_copy(update={'scene_number': n}) for n in range(1, 6)]
        rejected.mood = 'calm'
        excerpt = '지상 횡단보도를 이용할 때 보행거리가 110미터입니다.'
        save_work_draft(None, rejected.model_dump_json(), {},
                        writer_source=WriterSource(source_url=rejected.source_url, excerpt=excerpt,
                                                   episode_id=record['id']))
        corrected = rejected.model_copy(deep=True)
        corrected.scenes[0].script_text = excerpt
        choices = {'tts_voice': 'nova', 'bgm_mood': 'auto', 'bgm_track': '', 'bgm_volume': 0}
        for script in (rejected, corrected):
            save_audio_choices(script, choices)
        rv.prepare_recovery(self.manager, expected, rejected, rv.preview_recovery(self.manager, expected, rejected))
        base = episode_path(record['id'])
        request = base.with_suffix('.revision-request.json')
        request.with_suffix('.started').write_text(hashlib.sha256(request.read_bytes()).hexdigest())
        review, verdict = self.record_revision_rejection(rejected, excerpt, 'first')
        failed = self.manager.update_schedule(expected['id'], {'last_result': 'planning_failed'})
        return failed, base, rejected, corrected, excerpt, (request, request.with_suffix('.started'), review, verdict)

    def record_revision_rejection(self, script, excerpt, name):
        from shorts_maker.services.openai_models import PRIMARY_CHAT_MODEL

        reviews = settings.scripts_dir / 'reviews'
        reviews.mkdir(parents=True, exist_ok=True)
        review, verdict = reviews / f'{name}.request.json', reviews / f'{name}.verdict.json'
        review.write_text(json.dumps({'script': script.model_dump(), 'script_json_sha256': script_sha256(script.model_dump()),
            'source_excerpt': excerpt, 'source_sha256': hashlib.sha256(excerpt.encode()).hexdigest(),
            'validator_model': PRIMARY_CHAT_MODEL}))
        verdict.write_text(json.dumps({'is_valid': False, 'reason': 'unsupported_claim', 'score': 68,
                                       'feedback': '보행거리 표현을 다시 확인하세요.'}))
        return review, verdict

    def test_second_revision_can_pass_through_same_scoped_worker_and_preserves_first_rejection(self):
        from shorts_maker.services import revision_validation as rv

        current, base, _, corrected, excerpt, evidence = self.stopped_revision_fixture()
        before = [p.read_bytes() for p in evidence]
        preview = rv.preview_recovery(self.manager, current, corrected)
        rv.prepare_recovery(self.manager, current, corrected, preview)
        digest, candidate, _ = rv.prepared_revision(self.manager, current)
        self.assertEqual(candidate, corrected)
        self.assertNotEqual(digest, hashlib.sha256(before[0]).hexdigest())
        current_path = base.with_suffix('.revision-request-02.json')
        self.assertTrue(current_path.is_file())
        with self.assertRaises(ValueError):
            rv.prepare_recovery(self.manager, current, corrected, preview)

        def child(command, cwd, env):
            with patch.dict(os.environ, env), patch.object(settings, 'paid_production_enabled', True), patch.object(
                    settings, 'openai_monthly_budget_usd', float(env['OPENAI_MONTHLY_BUDGET_USD'])), patch.object(
                    rv.ScriptPlanner, '_validate_and_save', new=AsyncMock(return_value=corrected)) as validate:
                rv.execute(self.manager, current['id'], digest)
                validate.assert_awaited_once_with(corrected, {'content': excerpt})
            return SimpleNamespace(returncode=0)

        with patch.object(rv.ScriptPlanner, '__init__', return_value=None), patch('subprocess.run', side_effect=child):
            run_scoped(self.manager, current['id'], rv.worker_command(self.manager, current['id'], digest),
                       revision_sha256=digest)
        saved = self.manager.get_schedule(current['id'])
        self.assertEqual(saved['last_episode_id'], current['last_episode_id'])
        self.assertEqual(saved['run_count'], current['run_count'])
        self.assertEqual(saved['last_result'], 'script_review_pending')
        self.assertEqual(saved['last_script'], corrected.model_dump())
        self.assertEqual([p.read_bytes() for p in evidence], before)

    def test_second_revision_blocks_duplicates_budget_and_incomplete_prior_results(self):
        from shorts_maker.services import revision_validation as rv

        current, base, rejected, corrected, _, evidence = self.stopped_revision_fixture()
        with self.assertRaisesRegex(ValueError, '같은 출처의 수정'):
            rv.preview_recovery(self.manager, current, rejected)
        with patch.object(rv, 'budget_status', return_value={'remaining_usd': 0}):
            with self.assertRaisesRegex(ValueError, '회차 또는 월 잔액'):
                rv.preview_recovery(self.manager, current, corrected)
        with patch.object(rv, 'episode_environment', return_value=({}, {'openai_remaining_usd': 0})):
            with self.assertRaisesRegex(ValueError, '회차 또는 월 잔액'):
                rv.preview_recovery(self.manager, current, corrected)
        marker = base.with_suffix('.operation.pending.json')
        marker.write_text('{}')
        with self.assertRaisesRegex(ValueError, '실행.*대조'):
            rv.preview_recovery(self.manager, current, corrected)
        marker.unlink()
        preview = rv.preview_recovery(self.manager, current, corrected)
        rv.prepare_recovery(self.manager, current, corrected, preview)
        digest = rv.prepared_revision(self.manager, current)[0]
        with patch.object(rv, 'budget_status', return_value={'remaining_usd': 0}), patch('subprocess.run') as child:
            with self.assertRaisesRegex(ValueError, '회차 또는 월 잔액'):
                run_scoped(self.manager, current['id'], rv.worker_command(self.manager, current['id'], digest),
                           revision_sha256=digest)
            child.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertFalse(base.with_suffix('.revision-request-02.started').exists())
        evidence[-1].unlink()
        with self.assertRaisesRegex(ValueError, '완료된 모델 미통과'):
            rv.prepared_revision(self.manager, current)

    def test_outdated_unstarted_revision_can_be_requoted_without_using_an_attempt(self):
        from shorts_maker.services import revision_validation as rv

        current, base, _, corrected, _, evidence = self.stopped_revision_fixture()
        messages = rv.ScriptValidator.review_messages

        def earlier_messages(script, excerpt):
            original, *rest = messages(script, excerpt)
            return [{**original, 'content': original['content'] + '\nEarlier revision rules.'}, *rest]

        with patch.object(rv.ScriptValidator, 'review_messages', side_effect=earlier_messages):
            rv.prepare_recovery(self.manager, current, corrected, rv.preview_recovery(self.manager, current, corrected))
            old_digest = rv.prepared_revision(self.manager, current)[0]
        request = base.with_suffix('.revision-request-02.json')
        old_bytes = request.read_bytes()
        protected = [self.manager.filename, google_budget._database_path(), openai_budget._database_path(), *evidence]
        before = [path.read_bytes() for path in protected]
        with self.assertRaises(ValueError):
            rv.prepared_revision(self.manager, current)
        preview = rv.preview_recovery(self.manager, current, corrected)
        self.assertEqual(preview['replaces_request_sha256'], old_digest)

        for marker in (base.with_suffix('.operation.pending.json'), request.with_suffix('.started')):
            target = marker.with_name('missing-marker-file')
            marker.symlink_to(target)
            try:
                with self.assertRaises(ValueError):
                    rv.prepare_recovery(self.manager, current, corrected, preview)
            finally:
                marker.unlink()
        self.assertEqual(request.read_bytes(), old_bytes)
        archive = request.with_name(f'{request.stem}.unstarted.{old_digest}.json')
        self.assertFalse(archive.exists())
        archive.write_bytes(b'An unrelated file at the archive path.')
        with self.assertRaises(ValueError):
            rv.prepare_recovery(self.manager, current, corrected, preview)
        self.assertEqual(request.read_bytes(), old_bytes)
        archive.unlink()
        os.link(request, archive)  # An interruption left the archived bytes with the still-active request.

        with patch('subprocess.run') as child:
            rv.prepare_recovery(self.manager, current, corrected, preview)
            child.assert_not_called()
        self.assertEqual(archive.read_bytes(), old_bytes)
        self.assertNotEqual(rv.prepared_revision(self.manager, current)[0], old_digest)
        self.assertEqual(rv.started_revision_count(current['last_episode_id']), 1)
        with self.assertRaisesRegex(ValueError, '요청이 변경되었습니다'):
            rv.preflight(self.manager, current['id'], old_digest)
        with self.assertRaises(ValueError):
            rv.prepare_recovery(self.manager, current, corrected, preview)
        self.assertEqual(before, [path.read_bytes() for path in protected])

    def test_cheaper_revision_can_replace_an_unaffordable_unstarted_quote(self):
        from shorts_maker.services import revision_validation as rv
        from shorts_maker.services.audio_choices import load_audio_choices, save_audio_choices

        current, base, _, corrected, _, evidence = self.stopped_revision_fixture()
        shorter = corrected.model_copy(update={'title': '짧은 수정본'})
        save_audio_choices(shorter, load_audio_choices(corrected))
        request = base.with_suffix('.revision-request-02.json')
        protected = [self.manager.filename, google_budget._database_path(), openai_budget._database_path(), *evidence]
        before = [path.read_bytes() for path in protected]

        with patch.object(rv, 'chat_reservation_usd', return_value=Decimal('0.08')):
            rv.prepare_recovery(self.manager, current, corrected, rv.preview_recovery(self.manager, current, corrected))
            old_digest = rv.prepared_revision(self.manager, current)[0]
        old_bytes = request.read_bytes()

        def new_quote(model, messages, tokens):
            return Decimal('0.03') if any(shorter.title in message['content'] for message in messages) else old_price

        with patch.object(rv, 'chat_reservation_usd', side_effect=new_quote), patch.object(
                rv, 'budget_status', return_value={'remaining_usd': 0.06}), patch('subprocess.run') as child:
            old_price = Decimal('0.09')
            stale_preview = rv.preview_recovery(self.manager, current, shorter)
            old_price = Decimal('0.08')
            preview = rv.preview_recovery(self.manager, current, shorter)
            self.assertEqual(preview, stale_preview)
            self.assertEqual(preview['replaces_request_sha256'], old_digest)
            self.assertEqual(preview['reservation_estimate_usd'], '0.03')
            with patch.object(rv, 'episode_environment', return_value=({}, {'openai_remaining_usd': 0.02})):
                with self.assertRaisesRegex(ValueError, '회차 또는 월 잔액'):
                    rv.prepare_recovery(self.manager, current, shorter, preview)
            self.assertEqual(request.read_bytes(), old_bytes)

            rv.prepare_recovery(self.manager, current, shorter, preview)
            new_digest, prepared, amount = rv.prepared_revision(self.manager, current)
            self.assertEqual((prepared, amount), (shorter, '0.03'))
            self.assertNotEqual(new_digest, old_digest)
            with self.assertRaisesRegex(ValueError, '요청이 변경되었습니다'):
                rv.preflight(self.manager, current['id'], old_digest)
            child.assert_not_called()

        archive = request.with_name(f'{request.stem}.unstarted.{old_digest}.json')
        self.assertEqual(archive.read_bytes(), old_bytes)
        self.assertEqual(rv.started_revision_count(current['last_episode_id']), 1)
        self.assertEqual(before, [path.read_bytes() for path in protected])

    def test_rejected_second_revision_exhausts_limit_and_preserves_owner_reassessment(self):
        from shorts_maker.services import revision_validation as rv
        from shorts_maker.services.audio_choices import load_audio_choices, save_audio_choices

        current, base, _, corrected, excerpt, _ = self.stopped_revision_fixture()
        rv.prepare_recovery(self.manager, current, corrected, rv.preview_recovery(self.manager, current, corrected))
        digest = rv.prepared_revision(self.manager, current)[0]
        base.with_suffix('.revision-request-02.started').write_text(digest)
        self.record_revision_rejection(corrected, excerpt, 'second')
        third = corrected.model_copy(update={'title': '보행거리의 범위를 명시한 새 수정본'})
        save_audio_choices(third, load_audio_choices(corrected))
        with self.assertRaisesRegex(ValueError, '최대 2회'):
            rv.preview_recovery(self.manager, current, third)
        owner = rv.preview_reassessment(self.manager, current, third)
        self.assertEqual(owner['request_sha256'], digest)
        self.assertEqual(owner['review']['name'], 'second.request.json')
        rv.save_reassessment(self.manager, current, third, owner, '저장된 원문과 거리 표현을 확인했습니다.')
        scope = {'schedule_id': current['id'], 'episode_id': current['last_episode_id'],
                 'schedules_file': str(self.manager.filename.resolve())}
        self.assertEqual(rv.read_applied_reassessment(scope, third)['rejected_score'], 68)

    def revision_fixture(self):
        from test_gui_creation_flows import script
        record = self.queued_episode()
        original = script()
        current = self.manager.update_schedule(self.schedule['id'], {
            'last_result': 'script_review_pending', 'last_script': original.model_dump(mode='json')})
        modified = original.model_copy(update={'title': '수정 대본'})
        return record, current, original, modified

    def revise(self, current, modified, **options):
        return self.manager.revise_pending_script(current['id'], modified.model_dump(mode='json'),
            expected_schedule_sha256=options.get('expected', schedule_sha256(current)),
            reviewed_script_sha256=options.get('receipt', script_draft_key(modified)))

    def test_reviewed_revision_preserves_episode_costs_and_enables_exact_video_attachment(self):
        record, current, original, modified = self.revision_fixture()
        reservation = google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 4)
        google_budget.mark_google_result(reservation, 'failed')
        original_file = episode_path(record['id']).with_suffix('.script.json')
        original_file.write_text(original.model_dump_json(indent=2))
        paths = [episode_path(record['id']), google_budget._database_path(), openai_budget._database_path(), original_file]
        before = [p.read_bytes() for p in paths]
        video = settings.output_dir / 'revision.mp4';video.write_bytes(b'local fixture')
        report = {'schema_version': 1, 'video_path': str(video), 'source_url': modified.source_url,
                  'script_sha256': script_sha256(modified.model_dump(mode='json')), 'quality_passed': True,
                  'video_sha256': hashlib.sha256(video.read_bytes()).hexdigest(), 'youtube_id': 'fixture_private',
                  'youtube_upload_request': {'status': {'privacyStatus': 'private'}}, 'uploaded_at_utc': '2026-11-11T00:00:00Z'}
        video.with_suffix('.production.json').write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            self.manager.pending_video_info(current['id'], str(video))
        revised = self.revise(current, modified)
        self.assertEqual(before, [p.read_bytes() for p in paths])
        self.assertEqual(revised['last_episode_id'], current['last_episode_id'])
        self.assertEqual(revised['run_count'], current['run_count'])
        self.assertEqual(revised['last_result'], 'script_review_pending')
        self.assertFalse(revised['enabled'])
        self.assertNotIn('last_youtube_id', revised)
        self.assertEqual(revised['script_revisions'][0]['script'], original.model_dump(mode='json'))
        self.assertEqual(revised['script_revisions'][0]['script_path'], str(original_file))
        replacement = Path(revised['last_script_path'])
        self.assertNotEqual(replacement, original_file)
        self.assertEqual(json.loads(replacement.read_text()), modified.model_dump(mode='json'))
        self.assertEqual(operator_status(revised)['planned_script_path'], str(replacement))
        self.assertEqual(self.manager.pending_video_info(current['id'], str(video))['youtube_id'], 'fixture_private')
        report['script_sha256'] = script_sha256(original.model_dump(mode='json'))
        video.with_suffix('.production.json').write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            self.manager.pending_video_info(current['id'], str(video))
        replacement.write_text('{}')
        status = operator_status(revised)
        self.assertIsNone(status['planned_script_path'])
        self.assertIn('planned_script_error', status)
        for pointer in ('', None, str(self.root / 'outside.json')):
            status = operator_status({**revised, 'last_script_path': pointer})
            self.assertIsNone(status['planned_script_path'])
            self.assertIn('planned_script_error', status)

    def test_revision_file_failure_preserves_current_schedule_and_history(self):
        _, current, _, modified = self.revision_fixture()
        before = self.manager.filename.read_bytes()
        with patch('shorts_maker.services.script_store.os.fsync', side_effect=OSError('fixture disk full')):
            with self.assertRaises(OSError):
                self.revise(current, modified)
        self.assertEqual(self.manager.filename.read_bytes(), before)
        self.assertEqual(list((settings.output_dir / 'evaluation/scheduled_script_revisions').glob('*.tmp')), [])

    def test_revision_rejects_stale_review_and_changed_source_without_mutating_schedule(self):
        _, current, _, modified = self.revision_fixture()
        before = self.manager.filename.read_bytes()
        for script, options in ((modified, {'expected': 'stale'}), (modified, {'receipt': 'unreviewed'}),
                                (modified.model_copy(update={'source_url': 'https://example.com/other'}), {})):
            with self.assertRaises(ValueError):
                self.revise(current, script, **options)
            self.assertEqual(self.manager.filename.read_bytes(), before)

    def test_attached_enabled_rejected_and_uncertain_operation_cannot_be_revised(self):
        record, current, _, modified = self.revision_fixture()
        for changes in ({'last_youtube_id': 'existing_video'}, {'last_video_path': '/kept.mp4'},
                        {'enabled': True}, {'last_result': 'script_rejected'}):
            self.manager.save_schedules([{**current, **changes}])
            changed = self.manager.get_schedule(current['id']);before = self.manager.filename.read_bytes()
            with self.assertRaises(ValueError):
                self.revise(changed, modified)
            self.assertEqual(self.manager.filename.read_bytes(), before)
        self.manager.save_schedules([current])
        marker = episode_path(record['id']).with_suffix('.operation.pending.json')
        marker.write_text('unknown request')
        with self.assertRaises(ValueError):
            self.revise(current, modified)
        self.assertEqual(marker.read_text(), 'unknown request')

    def test_paid_execution_lock_blocks_revision_until_the_other_child_finishes(self):
        _, current, _, modified = self.revision_fixture()
        lock = self.manager.filename.with_name(self.manager.filename.name + '.lock.sqlite3')
        with closing(sqlite3.connect(lock, isolation_level=None)) as db:
            db.execute('BEGIN EXCLUSIVE')
            with self.assertRaisesRegex(ValueError, '실행'):
                self.revise(current, modified)
        self.assertEqual(self.revise(current, modified)['last_script']['title'], modified.title)

    def test_revision_history_is_append_only_noop_safe_and_moves_with_its_original_run(self):
        _, current, original, modified = self.revision_fixture()
        revised = self.revise(current, modified)
        before = self.manager.filename.read_bytes()
        self.assertEqual(self.revise(revised, modified), revised)
        self.assertEqual(before, self.manager.filename.read_bytes())
        newest = modified.model_copy(update={'title': '세 번째 대본'})
        second = self.revise(revised, newest)
        self.assertEqual(len(second['script_revisions']), 2)
        self.assertEqual(second['script_revisions'][0]['script'], original.model_dump(mode='json'))
        damaged = {**second, 'script_revisions': [*second['script_revisions'], {}]}
        self.manager.save_schedules([damaged]);before = self.manager.filename.read_bytes()
        with self.assertRaises(ValueError):
            self.revise(damaged, newest.model_copy(update={'title': '아직 저장하면 안됨'}))
        self.assertEqual(self.manager.filename.read_bytes(), before)
        self.manager.save_schedules([second])
        next_run = self.manager.update_schedule(current['id'], {
            'run_count': current['run_count'] + 1, 'last_run': datetime.now().isoformat(), 'last_result': 'operator_pending'})
        self.assertNotIn('script_revisions', next_run)
        self.assertEqual(next_run['run_history'][-1]['script_revisions'], second['script_revisions'])

    def test_uncertain_upload_blocks_replacing_the_draft_and_preserves_both_files(self):
        _, current, original, modified = self.revision_fixture()
        marker = settings.output_dir / 'unknown.upload-pending.json';marker.write_text('unverified')
        report = settings.output_dir / 'unknown.production.json'
        report.write_text(json.dumps({'script_sha256': script_sha256(original.model_dump(mode='json'))}))
        before = [p.read_bytes() for p in (self.manager.filename, marker, report)]
        with self.assertRaisesRegex(ValueError, '업로드'):
            self.revise(current, modified)
        self.assertEqual(before, [p.read_bytes() for p in (self.manager.filename, marker, report)])

    def pending_schedule(self):
        return self.manager.update_schedule(self.schedule['id'], {
            'enabled': False, 'last_result': 'operator_pending', 'run_count': 1})

    def test_concurrent_first_planning_creates_one_baseline_and_one_child(self):
        self.pending_schedule()
        entered, release = Event(), Event()
        records = []
        def begin(*args):
            record = begin_episode(*args)
            records.append(record['id'])
            entered.set()
            self.assertTrue(release.wait(5))
            return record
        def invoke():
            return run_scoped(self.manager, self.schedule['id'], [sys.executable, '-c', 'pass'], planning=True)
        with patch.object(operating_budget, 'begin_episode', side_effect=begin), \
                patch('scripts.operate_schedule.subprocess.run', return_value=SimpleNamespace(returncode=0)) as child:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(invoke)
                try:
                    self.assertTrue(entered.wait(5))
                    with self.assertRaises(sqlite3.OperationalError):
                        pool.submit(invoke).result(timeout=5)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5), 0)
            child.assert_called_once()
        self.assertEqual(len(records), 1)
        self.assertEqual(self.manager.get_schedule(self.schedule['id'])['last_episode_id'], records[0])
        base = episode_path(records[0])
        archive, = base.parent.glob(f'{base.stem}.operation.*.json')
        audit = json.loads(archive.read_text())
        self.assertEqual(audit['operation_kind'], 'planning')
        self.assertEqual(audit['studio_parent_pid'], os.getpid())
        self.assertEqual(audit['returncode'], 0)

    def test_planning_snapshot_recheck_happens_before_baseline_or_child(self):
        expected = self.pending_schedule()
        before = self.manager.filename.read_bytes()
        with patch.object(operating_budget, 'begin_episode') as begin, patch('scripts.operate_schedule.subprocess.run') as child:
            with self.assertRaises(ValueError):
                run_scoped(self.manager, expected['id'], [sys.executable, '-c', 'pass'],
                           planning=True, expected_schedule_sha256='old dialog')
            begin.assert_not_called()
            child.assert_not_called()
        self.assertEqual(before, self.manager.filename.read_bytes())

    def test_selected_source_reaches_scoped_planner_and_archives_with_its_own_run(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        current = self.manager.get_schedule(sid)
        selected = 'https://example.com/owner-selected'
        episode_before = episode_path(record['id']).read_bytes()
        schedule = self.manager.set_pending_episode_source(sid, selected,
                                                          expected_schedule_sha256=schedule_sha256(current))
        self.assertEqual(schedule, {**current, 'episode_source_url': selected,
                                    'episode_source_run_count': current['run_count']})
        story = ShortsScript(title='Source story', description='Facts', tags=[], mood='calm',
            style='documentary', generation_mode='video', source_name='Source', source_url=selected,
            scenes=[VideoScene(scene_number=1, visual_description='Model', script_text='사실')])
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
                settings, 'paid_production_enabled', True), patch(
                'shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
                'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service') as auth, patch(
                'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
                return_value=ProductionResult(success=True, review_pending=True, script=story)) as pipeline:
            asyncio.run(self.manager._execute_pipeline(schedule, operator=True))
            auth.assert_called_once_with(interactive=False)
            self.assertEqual(pipeline.await_args.kwargs['direct_url'], selected)
        result = self.manager.get_schedule(sid)
        self.assertEqual(result['last_script']['source_url'], selected)
        self.assertEqual(result['last_episode_id'], record['id'])
        self.assertEqual(episode_path(record['id']).read_bytes(), episode_before)
        self.assertIsNone(result.get('direct_url'))
        following = self.manager.update_schedule(sid, {'run_count': result['run_count'] + 1,
            'last_result': 'operator_pending', 'last_run': '2026-12-09T10:06:00'})
        self.assertEqual(following['run_history'][-1]['episode_source_url'], selected)
        self.assertIsNone(self.manager.pending_planning_source(following))
        carried_by_old_clock = {**following, 'episode_source_url': selected,
                                'episode_source_run_count': result['run_count']}
        self.assertIsNone(self.manager.pending_planning_source(carried_by_old_clock))
        with self.assertRaisesRegex(ValueError, '이미 제작 이력'):
            self.manager.set_pending_episode_source(sid, selected,
                                                   expected_schedule_sha256=schedule_sha256(following))

    def test_pending_source_rejects_local_stale_and_unresolved_requests_then_can_restore_rss(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        current = self.manager.get_schedule(sid)
        expected = schedule_sha256(current)
        before = self.manager.filename.read_bytes()
        for url, digest in (('http://127.0.0.1/story', expected), ('https://example.com/story', 'stale')):
            with self.assertRaises(ValueError):
                self.manager.set_pending_episode_source(sid, url, expected_schedule_sha256=digest)
        pending = episode_path(record['id']).with_suffix('.operation.pending.json')
        pending.symlink_to(pending.with_name('missing'))
        with self.assertRaisesRegex(ValueError, '미확인'):
            self.manager.set_pending_episode_source(sid, 'https://example.com/story', expected_schedule_sha256=expected)
        self.assertEqual(self.manager.filename.read_bytes(), before)
        pending.unlink()
        saved = self.manager.set_pending_episode_source(sid, 'https://example.com/story',
                                                       expected_schedule_sha256=expected)
        restored = self.manager.set_pending_episode_source(sid, '',
                                                         expected_schedule_sha256=schedule_sha256(saved))
        self.assertIsNone(self.manager.pending_planning_source(restored))
        self.assertEqual(restored['last_episode_id'], record['id'])

    def test_studio_planning_preflight_reads_current_room_without_creating_episode(self):
        expected = self.pending_schedule()
        before = self.manager.filename.read_bytes()
        with patch.object(settings, 'paid_production_enabled', True):
            room = scheduled_planning.planning_preflight(self.manager, expected)
            self.assertEqual(room, {'google_remaining_krw': 3000, 'openai_remaining_usd': .30,
                                    'minimum_visual_scenes': 5, 'minimum_video_scenes': 2, 'source_url': None,
                                    'minimum_visual_reservation_krw': 928,
                                    'new_visual_reservation_krw': 1066, 'max_fully_new_scenes': 7})
            self.assertNotIn('last_episode_id', self.manager.get_schedule(expected['id']))
            self.manager.update_schedule(expected['id'], {'name': 'changed since preview'})
            with self.assertRaises(ValueError):
                scheduled_planning.planning_preflight(self.manager, expected)
        self.assertNotEqual(before, self.manager.filename.read_bytes())

    def test_positive_google_balance_below_minimum_blocks_planning_before_child_or_episode(self):
        expected = self.pending_schedule()
        expected = self.manager.update_schedule(expected['id'], {'mode': 'video'})
        before = self.manager.filename.read_bytes()
        ledgers = [google_budget._database_path(), openai_budget._database_path()]
        ledger_bytes = [path.read_bytes() for path in ledgers]
        with patch.object(settings, 'paid_production_enabled', True), patch.object(
                settings, 'google_budget_opening_krw', 8000), patch.object(
                scheduled_planning.subprocess, 'run') as child:
            with self.assertRaisesRegex(ValueError, '₩2,404.*₩2,000'):
                asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, expected))
            child.assert_not_called()
        self.assertEqual(self.manager.filename.read_bytes(), before)
        self.assertEqual(ledger_bytes, [path.read_bytes() for path in ledgers])

    def test_all_new_video_plan_counts_first_frames_and_reaches_scoped_writer(self):
        record = self.queued_episode()
        expected = self.manager.update_schedule(self.schedule['id'], {'mode': 'video'})
        with patch.object(settings, 'paid_production_enabled', True), patch.object(
                settings, 'google_budget_opening_krw', 7500):
            room = scheduled_planning.planning_preflight(self.manager, expected)
            self.assertEqual(room['google_remaining_krw'], 2500)
            self.assertEqual(room['new_visual_reservation_krw'], 2749)
            self.assertIsNone(room['max_fully_new_scenes'])
        with patch.object(settings, 'paid_production_enabled', True), patch.object(
                settings, 'max_visual_cost_usd', 1.5), patch.dict(
                os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch(
                'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service'), patch(
                'shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=False) as music, patch(
                'shorts_maker.services.production_service.ProductionService') as service:
            service.return_value.full_pipeline = AsyncMock(return_value=ProductionResult(success=False))
            room = scheduled_planning.planning_preflight(self.manager, expected)
            self.assertEqual(room['max_fully_new_scenes'], 5)
            asyncio.run(self.manager._execute_pipeline(expected, operator=True))
            service.assert_called_once_with(mode='video', editor_options={'bgm_volume': 0.0},
                                            preferred_max_scenes=5, excluded_rss_urls=())
            music.assert_not_called()

    def test_studio_planning_runs_only_fixed_existing_scoped_command(self):
        from test_gui_creation_flows import script
        expected = self.pending_schedule()
        def child(command, **kwargs):
            self.assertEqual(command[0], sys.executable)
            self.assertEqual(command[-4:], ['plan', expected['id'], '--expected-schedule-sha256', schedule_sha256(expected)])
            self.assertNotIn('shell', kwargs)
            self.manager.update_schedule(expected['id'], {'last_result': 'script_review_pending',
                                                          'last_script': script().model_dump(mode='json')})
            return SimpleNamespace(returncode=0, stderr='', stdout='')
        with patch.object(settings, 'paid_production_enabled', True), \
                patch.object(scheduled_planning.subprocess, 'run', side_effect=child) as process:
            result = asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, expected))
            self.assertEqual(result['last_result'], 'script_review_pending')
            process.assert_called_once()
        self.assertNotIn('last_youtube_id', result)

    def test_studio_planning_gate_and_unknown_result_do_not_launch_or_retry(self):
        record = self.queued_episode()
        expected = self.manager.get_schedule(self.schedule['id'])
        with patch.object(scheduled_planning.subprocess, 'run') as child:
            with patch.object(settings, 'paid_production_enabled', False):
                with self.assertRaises(RuntimeError):
                    asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, expected))
            pending = episode_path(record['id']).with_suffix('.operation.pending.json')
            pending.write_text('unreconciled')
            with patch.object(settings, 'paid_production_enabled', True):
                with self.assertRaises(ValueError):
                    asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, expected))
            child.assert_not_called()
        self.assertEqual(pending.read_text(), 'unreconciled')

    def test_studio_planning_auth_failure_is_actionable_and_not_retried(self):
        expected = self.pending_schedule()
        for code, guidance in (('YOUTUBE_AUTH_REQUIRED', '다시 연결'),
                               ('YOUTUBE_AUTH_CHECK_UNAVAILABLE', '같은 회차에서 다시 시도')):
            result = SimpleNamespace(returncode=1, stderr=f'{code}: fixture', stdout='')
            with self.subTest(code=code), patch.object(settings, 'paid_production_enabled', True), \
                    patch.object(scheduled_planning.subprocess, 'run', return_value=result) as child:
                with self.assertRaisesRegex(RuntimeError, f'{code}:.*{guidance}'):
                    asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, expected))
                child.assert_called_once()
        self.assertEqual(self.manager.get_schedule(expected['id']), expected)

    def test_studio_reports_saved_veo_rejection_only_for_the_completed_same_run(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        url = 'https://example.com/underground'
        expected = self.manager.set_pending_episode_source(
            sid, url, expected_schedule_sha256=schedule_sha256(self.manager.get_schedule(sid)))
        pending = episode_path(record['id']).with_suffix('.operation.pending.json')
        for outcome, guidance in (
            ('rejected', '다른 기사 지정 또는 RSS로 변경'),
            ('first_attempt', '다른 기사 지정 또는 RSS로 변경'),
            ('unverified', '운영 기록을 확인'),
            ('different_run', '운영 기록을 확인'),
            ('other_source', '운영 기록을 확인'),
        ):
            with self.subTest(outcome=outcome):
                start = self.manager.update_schedule(sid, {
                    **expected, 'episode_source_rejections': None,
                    'last_episode_id': None if outcome == 'first_attempt' else record['id'],
                })

                def child(*args, **kwargs):
                    if outcome == 'unverified':
                        pending.write_text('{}')
                    rejection = 'https://example.com/other' if outcome == 'other_source' else url
                    self.manager.update_schedule(sid, {
                        'last_episode_id': record['id'],
                        'run_count': expected['run_count'] + (outcome == 'different_run'),
                        'episode_source_rejections': {'episode_id': record['id'], 'urls': [rejection]},
                    })
                    return SimpleNamespace(returncode=1, stderr='RuntimeError: 각본 제작 중단: operator_pending',
                                           stdout='')

                with patch.object(settings, 'paid_production_enabled', True), patch.object(
                        scheduled_planning.subprocess, 'run', side_effect=child) as run:
                    with self.assertRaisesRegex(RuntimeError, guidance):
                        asyncio.run(scheduled_planning.plan_pending_schedule(self.manager, start))
                    run.assert_called_once()
                if outcome == 'unverified':
                    self.assertEqual(pending.read_text(), '{}')
                    pending.unlink()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for target, value in (
            ('output_dir', self.root / 'outputs'), ('google_monthly_budget_krw', 10000),
            ('google_budget_month', '2026-10'), ('google_budget_opening_krw', 3000),
            ('google_usd_krw_rate', 2000), ('openai_monthly_budget_usd', 1.0),
            ('openai_budget_month', '2026-10'), ('openai_budget_opening_usd', .2),
            ('paid_production_enabled', False),
        ):
            p = patch.object(settings, target, value)
            p.start()
            self.addCleanup(p.stop)
        for module in (google_budget, openai_budget):
            p = patch.object(module, '_period', return_value='2026-10')
            p.start()
            self.addCleanup(p.stop)
        google_budget.initialize_google_budget()
        openai_budget.initialize_openai_budget()
        self.manager = ScheduleManager(str(self.root / 'schedules.json'), queue_only=True)
        self.schedule = self.manager.create_schedule('Bounded operator', '19:00', frequency='Every 4 Weeks')
        self.manager.update_schedule(self.schedule['id'], {'review_operator': 'agent'})

    def queued_episode(self):
        first = datetime.now(ZoneInfo('Asia/Seoul')).replace(tzinfo=None) - timedelta(seconds=1)
        self.manager.update_schedule(self.schedule['id'], {'first_run_at': first.isoformat()})
        asyncio.run(self.manager._execute_pipeline(self.schedule))
        queued = self.manager.get_schedule(self.schedule['id'])
        record = begin_episode(queued['id'], queued['run_count'])
        self.manager.update_schedule(queued['id'], {'last_episode_id': record['id']})
        return record

    def test_child_ceilings_stop_real_ledger_reservations(self):
        record = self.queued_episode()
        env, _ = episode_environment(record)
        with patch.object(settings, 'google_monthly_budget_krw', int(env['GOOGLE_MONTHLY_BUDGET_KRW'])):
            for _ in range(6):
                google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
            with self.assertRaisesRegex(RuntimeError, 'GOOGLE_BUDGET_EXCEEDED'):
                google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        with patch.object(settings, 'openai_monthly_budget_usd', float(env['OPENAI_MONTHLY_BUDGET_USD'])):
            for _ in range(20):
                openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
            with self.assertRaises(openai_budget.OpenAIBudgetExceeded):
                openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
        _, current = episode_environment(record)
        self.assertEqual(current['google_remaining_krw'], 120)
        self.assertEqual(current['openai_remaining_usd'], 0)

    def test_month_rollover_preserves_episode_spend_and_old_rows(self):
        old = google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        record = self.queued_episode()
        google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
        with patch.object(google_budget, '_period', return_value='2026-11'), patch.object(
            openai_budget, '_period', return_value='2026-11',
        ):
            with self.assertRaisesRegex(RuntimeError, 'Google'):
                episode_environment(record)
            with patch.object(settings, 'google_budget_month', '2026-11'), patch.object(
                settings, 'openai_budget_month', '2026-11',
            ), patch.object(settings, 'google_budget_opening_krw', 0), patch.object(
                settings, 'openai_budget_opening_usd', 0,
            ):
                env, current = episode_environment(record)
                self.assertEqual(env['GOOGLE_MONTHLY_BUDGET_KRW'], '2520')
                self.assertAlmostEqual(float(env['OPENAI_MONTHLY_BUDGET_USD']), .285)
                self.assertEqual(current['google_new_reserved_krw'], 480)
        with closing(sqlite3.connect(google_budget._database_path())) as db, db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM requests WHERE id=?', (old,)).fetchone()[0], 1)
            db.execute('DELETE FROM requests WHERE id=?', (old,))
        with self.assertRaisesRegex(ValueError, '사라졌습니다'):
            episode_environment(record)

    def test_running_episode_cannot_reserve_against_a_new_provider_month(self):
        record = self.queued_episode()
        env, _ = episode_environment(record)
        october = '2026-10'
        november = '2026-11'
        with patch.object(openai_budget, '_period', return_value=november):
            openai_budget.record_openai_opening(november, Decimal('0'), 'verified fixture')
        with patch.object(google_budget, '_period', return_value=november):
            google_budget.record_google_opening(november, 0, 'verified fixture')
        with patch.dict(os.environ, env), patch.object(settings, 'openai_monthly_budget_usd',
                float(env['OPENAI_MONTHLY_BUDGET_USD'])), patch.object(settings, 'google_monthly_budget_krw',
                int(env['GOOGLE_MONTHLY_BUDGET_KRW'])):
            self.assertEqual(env['SHORTSMAKER_OPENAI_BUDGET_PERIOD'], october)
            self.assertEqual(env['SHORTSMAKER_GOOGLE_BUDGET_PERIOD'], october)
            openai_budget._reserve('fixture', Decimal('.29'))
            with patch.object(openai_budget, '_period', return_value=november):
                with self.assertRaisesRegex(openai_budget.OpenAIBudgetExceeded, '기준 월이 바뀌었습니다'):
                    openai_budget._reserve('fixture', Decimal('.25'))
                google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
            with patch.object(google_budget, '_period', return_value=november):
                with self.assertRaisesRegex(RuntimeError, '기준 월이 바뀌었습니다'):
                    google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        _, status = episode_environment(record)
        self.assertEqual(status['openai_remaining_usd'], .01)
        self.assertEqual(status['google_new_reserved_krw'], 480)

    def test_reservation_rolls_back_if_provider_month_changes_at_transaction_start(self):
        cases = (
            (google_budget, 'SHORTSMAKER_GOOGLE_BUDGET_PERIOD',
             lambda: google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 4)),
            (openai_budget, 'SHORTSMAKER_OPENAI_BUDGET_PERIOD',
             lambda: openai_budget.reserve_openai_speech('tts-1', '검토할 문장')),
        )
        for provider, pin, reserve in cases:
            reserve()
            original_connect = provider._connect_existing
            before = provider._database_path().read_bytes()
            for scoped in (False, True):
                with self.subTest(provider=provider.__name__, scoped=scoped), patch.dict(os.environ), patch.object(
                        provider, '_period', return_value='2026-10') as period:
                    os.environ.pop(pin, None)
                    if scoped:
                        os.environ[pin] = '2026-10'

                    def connect_at_boundary():
                        db = original_connect()

                        def advance_clock(statement):
                            if statement == 'BEGIN IMMEDIATE':
                                period.return_value = '2026-11'

                        db.set_trace_callback(advance_clock)
                        return db

                    with patch.object(provider, '_connect_existing', side_effect=connect_at_boundary):
                        with self.assertRaisesRegex(RuntimeError, '기준 월이 바뀌었습니다'):
                            reserve()
                    self.assertEqual(provider._database_path().read_bytes(), before)

    def test_explicit_cap_extension_preserves_spend_and_future_default(self):
        record = self.queued_episode()
        self.assertEqual(record['openai_cap_micro_usd'], 300000)
        openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
        path = episode_path(record['id'])
        extended = {**record, 'openai_cap_micro_usd': 350000}
        path.write_text(json.dumps(extended))
        schedule = self.manager.get_schedule(self.schedule['id'])
        with self.assertRaisesRegex(ValueError, '사용자 승인'):
            load_episode(record['id'], schedule)
        extended['openai_cap_extension'] = {
            'previous_cap_micro_usd': 300000, 'approved_cap_micro_usd': 350000,
            'owner_approval': 'This episode only, $0.35 approved.',
        }
        path.write_text(json.dumps(extended))
        loaded = load_episode(record['id'], schedule)
        self.assertEqual(loaded['baseline'], record['baseline'])
        _, current = episode_environment(loaded)
        self.assertEqual(current['openai_new_reserved_usd'], .015)
        self.assertEqual(current['openai_remaining_usd'], .335)
        future = begin_episode('future-schedule', 1)
        self.assertEqual(future['openai_cap_micro_usd'], 300000)
        for changes in ({'openai_cap_micro_usd': 350001},
                        {'openai_cap_extension': {**extended['openai_cap_extension'], 'owner_approval': ''}},
                        {'openai_cap_extension': {**extended['openai_cap_extension'], 'approved_cap_micro_usd': 340000}}):
            path.write_text(json.dumps({**extended, **changes}))
            with self.assertRaises(ValueError):
                load_episode(record['id'], schedule)

    def test_followup_openai_extension_requires_both_approvals_and_keeps_history(self):
        record = self.queued_episode()
        openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
        previous = {'previous_cap_micro_usd': 300000, 'approved_cap_micro_usd': 350000,
                    'owner_approval': 'Previous one-episode approval'}
        followup = {'previous_cap_micro_usd': 350000, 'approved_cap_micro_usd': 450000,
                    'owner_approval': 'This episode only, $0.45 for text validation'}
        extended = {**record, 'openai_cap_micro_usd': 450000,
                    'openai_cap_extension': previous, 'openai_cap_extension_followup': followup}
        path = episode_path(record['id'])
        path.write_text(json.dumps(extended))
        loaded = load_episode(record['id'], self.manager.get_schedule(self.schedule['id']))
        self.assertEqual(loaded['baseline'], record['baseline'])
        self.assertEqual(loaded['openai_cap_extension'], previous)
        self.assertAlmostEqual(episode_environment(loaded)[1]['openai_remaining_usd'], .435)
        with patch.object(settings, 'openai_monthly_budget_usd', .22):
            env, _ = episode_environment(loaded)
            self.assertEqual(env['OPENAI_MONTHLY_BUDGET_USD'], '0.22')
        self.assertEqual(begin_episode(record['schedule_id'], 2)['openai_cap_micro_usd'], 300000)
        for changes in (
            {'openai_cap_extension': None}, {'openai_cap_extension_followup': None},
            {'openai_cap_micro_usd': 450001},
            {'openai_cap_extension_followup': {**followup, 'owner_approval': ''}},
            {'openai_cap_extension_followup': {**followup, 'previous_cap_micro_usd': 300000}},
        ):
            path.write_text(json.dumps({**extended, **changes}))
            with self.assertRaises(ValueError):
                load_episode(record['id'], self.manager.get_schedule(self.schedule['id']))

    def test_video_comparison_extension_retains_all_previous_approvals(self):
        record = self.queued_episode()
        google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        openai_budget.reserve_openai_speech('tts-1', 'a' * 1000)
        old_google = {'previous_cap_krw': 3000, 'approved_cap_krw': 3300, 'owner_approval': 'Earlier media'}
        old_openai = {'previous_cap_micro_usd': 300000, 'approved_cap_micro_usd': 350000,
                      'owner_approval': 'Earlier validation'}
        followup = {'previous_cap_micro_usd': 350000, 'approved_cap_micro_usd': 450000,
                    'owner_approval': 'Earlier text comparison'}
        approval = {'previous_google_cap_krw': 3300, 'approved_google_cap_krw': 6300,
                    'previous_openai_cap_micro_usd': 450000, 'approved_openai_cap_micro_usd': 500000,
                    'owner_approval': 'New video comparison approved'}
        extended = {**record, 'google_cap_krw': 6300, 'openai_cap_micro_usd': 500000,
                    'google_cap_extension': old_google, 'openai_cap_extension': old_openai,
                    'openai_cap_extension_followup': followup, 'video_comparison_extension': approval}
        path = episode_path(record['id'])
        path.write_text(json.dumps(extended))
        schedule = self.manager.get_schedule(self.schedule['id'])
        loaded = load_episode(record['id'], schedule)
        self.assertEqual(loaded['baseline'], record['baseline'])
        self.assertEqual(loaded['openai_cap_extension_followup'], followup)
        self.assertEqual(loaded['google_cap_extension'], old_google)
        _, status = episode_environment(loaded)
        self.assertEqual(status['google_new_reserved_krw'], 480)
        self.assertAlmostEqual(status['openai_remaining_usd'], .485)
        with patch.object(settings, 'google_monthly_budget_krw', 2000), patch.object(
                settings, 'openai_monthly_budget_usd', .2):
            env, _ = episode_environment(loaded)
            self.assertEqual(env['GOOGLE_MONTHLY_BUDGET_KRW'], '2000')
            self.assertEqual(env['OPENAI_MONTHLY_BUDGET_USD'], '0.2')
        future = begin_episode(record['schedule_id'], 2)
        self.assertEqual((future['google_cap_krw'], future['openai_cap_micro_usd']), (3000, 300000))
        for changes in (
            {'google_cap_extension': None}, {'openai_cap_extension_followup': None},
            {'video_comparison_extension': None}, {'google_cap_krw': 6301},
            {'openai_cap_micro_usd': 500001},
            {'video_comparison_extension': {**approval, 'owner_approval': ''}},
            {'video_comparison_extension': {**approval, 'previous_google_cap_krw': 3000}},
            {'video_comparison_extension': {**approval, 'approved_openai_cap_micro_usd': 450000}},
            {'openai_cap_micro_usd': 350000, 'openai_cap_extension_followup': None,
             'video_comparison_extension': {**approval, 'approved_openai_cap_micro_usd': 350000}},
        ):
            path.write_text(json.dumps({**extended, **changes}))
            with self.assertRaises(ValueError):
                load_episode(record['id'], schedule)

    def test_paid_planning_extension_requires_new_and_all_previous_approvals(self):
        record = self.queued_episode()
        previous = {
            **record, 'google_cap_krw': 6300, 'openai_cap_micro_usd': 500000,
            'google_cap_extension': {'previous_cap_krw': 3000, 'approved_cap_krw': 3300,
                                     'owner_approval': 'Earlier media'},
            'openai_cap_extension': {'previous_cap_micro_usd': 300000,
                'approved_cap_micro_usd': 350000, 'owner_approval': 'Earlier validation'},
            'openai_cap_extension_followup': {'previous_cap_micro_usd': 350000,
                'approved_cap_micro_usd': 450000, 'owner_approval': 'Earlier text'},
            'video_comparison_extension': {'previous_google_cap_krw': 3300,
                'approved_google_cap_krw': 6300, 'previous_openai_cap_micro_usd': 450000,
                'approved_openai_cap_micro_usd': 500000, 'owner_approval': 'Earlier comparison'},
        }
        approval = {'previous_cap_micro_usd': 500000, 'approved_cap_micro_usd': 650000,
                    'owner_approval': 'New $0.15 planning validation'}
        extended = {**previous, 'planning_validation_extension': approval}
        path = episode_path(record['id'])
        schedule = self.manager.get_schedule(self.schedule['id'])
        path.write_text(json.dumps(extended))
        loaded = load_episode(record['id'], schedule)
        self.assertEqual(loaded['baseline'], record['baseline'])
        self.assertEqual(loaded['openai_cap_micro_usd'], previous['openai_cap_micro_usd'])
        self.assertEqual(loaded['video_comparison_extension'], previous['video_comparison_extension'])
        _, status = episode_environment(loaded)
        self.assertEqual(status['openai_remaining_usd'], .65)
        self.assertEqual(begin_episode(record['schedule_id'], 2)['openai_cap_micro_usd'], 300000)
        for changes in ({'planning_validation_extension': None},
                {'planning_validation_extension': {**approval, 'owner_approval': ''}},
                {'planning_validation_extension': {**approval, 'previous_cap_micro_usd': 450000}},
                {'planning_validation_extension': {**approval, 'approved_cap_micro_usd': 660000}},
                {'openai_cap_micro_usd': 650001}, {'openai_cap_micro_usd': 640000},
                {'video_comparison_extension': None}, {'openai_cap_extension_followup': None},
                {'openai_cap_extension': None}, {'google_cap_extension': None}):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**extended, **changes}))
                with self.assertRaises(ValueError):
                    load_episode(record['id'], schedule)

    def test_google_extension_keeps_old_reserves_and_monthly_ceiling(self):
        record = self.queued_episode()
        google_budget.reserve_google_output('video', 'veo-3.1-lite-generate-001', 8)
        path = episode_path(record['id'])
        extended = {**record, 'google_cap_krw': 3300, 'google_cap_extension': {
            'previous_cap_krw': 3000, 'approved_cap_krw': 3300,
            'owner_approval': 'This episode only, KRW3300 and frame v3 approved.',
        }}
        path.write_text(json.dumps(extended))
        loaded = load_episode(record['id'], self.manager.get_schedule(self.schedule['id']))
        self.assertEqual(loaded['baseline'], record['baseline'])
        env, current = episode_environment(loaded)
        self.assertEqual(current['google_new_reserved_krw'], 480)
        self.assertEqual(current['google_remaining_krw'], 2820)
        self.assertEqual(env['GOOGLE_MONTHLY_BUDGET_KRW'], '6300')
        with patch.object(settings, 'google_monthly_budget_krw', 4000):
            self.assertEqual(episode_environment(loaded)[0]['GOOGLE_MONTHLY_BUDGET_KRW'], '4000')
        self.assertEqual(begin_episode('future-schedule', 1)['google_cap_krw'], 3000)
        for changes in ({'google_cap_krw': 3301}, {'google_cap_extension': None},
                        {'google_cap_extension': {**extended['google_cap_extension'], 'owner_approval': ''}},
                        {'google_cap_extension': {**extended['google_cap_extension'], 'previous_cap_krw': 0}},
                        {'google_cap_extension': {**extended['google_cap_extension'], 'approved_cap_krw': 3200}}):
            path.write_text(json.dumps({**extended, **changes}))
            with self.assertRaises(ValueError):
                load_episode(record['id'], self.manager.get_schedule(self.schedule['id']))

    def test_scope_identity_corruption_and_operation_marker_fail_closed(self):
        record = self.queued_episode()
        schedule = self.manager.get_schedule(self.schedule['id'])
        self.manager.update_schedule(schedule['id'], {'last_result': 'script_review_pending'})
        path = episode_path(record['id'])
        invalid = {**record, 'google_cap_krw': 3001}
        path.write_text(json.dumps(invalid))
        with self.assertRaises(ValueError):
            load_episode(record['id'], schedule)
        path.write_text(json.dumps(record))
        pending = path.with_suffix('.operation.pending.json')
        pending.write_text('unverified prior child')
        with patch('scripts.operate_schedule.subprocess.run') as child:
            with self.assertRaises(FileExistsError):
                run_scoped(self.manager, schedule['id'], [sys.executable, '-c', 'pass'])
            child.assert_not_called()
        self.assertEqual(pending.read_text(), 'unverified prior child')

    def test_scope_process_environment_and_audit_do_not_enable_the_parent(self):
        record = self.queued_episode()
        seen = []

        def child(command, *, cwd, env):
            self.assertTrue(episode_path(record['id']).with_suffix('.operation.pending.json').is_file())
            seen.append(env)
            return SimpleNamespace(returncode=2)

        with patch('scripts.operate_schedule.subprocess.run', side_effect=child):
            self.assertEqual(run_scoped(self.manager, self.schedule['id'], [sys.executable, '-c', 'pass']), 2)
        self.assertFalse(settings.paid_production_enabled)
        self.assertEqual(settings.google_monthly_budget_krw, 10000)
        self.assertEqual(seen[0]['SHORTSMAKER_EPISODE_ID'], record['id'])
        self.assertEqual(seen[0]['GOOGLE_MONTHLY_BUDGET_KRW'], '6000')
        self.assertEqual(seen[0]['OPENAI_MONTHLY_BUDGET_USD'], '0.5')
        self.assertFalse(episode_path(record['id']).with_suffix('.operation.pending.json').exists())
        audit = next(episode_path(record['id']).parent.glob('*.operation.*.json'))
        self.assertEqual(json.loads(audit.read_text())['returncode'], 2)

    def test_real_child_loads_reduced_settings_without_provider_calls(self):
        record = self.queued_episode()
        command = [sys.executable, '-c',
                   'from shorts_maker.utils.config import settings; '
                   'assert settings.google_monthly_budget_krw == 6000; '
                   'assert settings.openai_monthly_budget_usd == .5; '
                   'assert settings.google_usd_krw_rate == 2000; '
                   'assert settings.paid_production_enabled; '
                   'assert settings.veo_model_id == "veo-3.1-lite-generate-001"']
        with patch.dict(os.environ, {
            'GOOGLE_BUDGET_MONTH': '2026-10',
            'GOOGLE_BUDGET_OPENING_KRW': '3000',
            'GOOGLE_USD_KRW_RESERVE_RATE': '1000',
            'OPENAI_BUDGET_MONTH': '2026-10',
            'OPENAI_BUDGET_OPENING_USD': '0.2',
        }):
            self.assertEqual(run_scoped(self.manager, self.schedule['id'], command), 0)
        self.assertFalse(settings.paid_production_enabled)
        self.assertEqual(episode_environment(record)[1]['google_new_reserved_krw'], 0)

    def test_queue_only_host_does_not_run_a_legacy_paid_job(self):
        legacy = self.manager.create_schedule('Legacy daily', '19:00', enabled=True)
        with patch.object(settings, 'paid_production_enabled', True), patch(
            'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
        ) as pipeline:
            asyncio.run(self.manager._execute_pipeline(legacy))
            pipeline.assert_not_awaited()
        self.assertEqual(self.manager.get_schedule(legacy['id'])['run_count'], 0)

    def test_real_clock_queues_once_and_recovers_without_provider_calls(self):
        first = datetime.now(ZoneInfo('Asia/Seoul')).replace(tzinfo=None) + timedelta(seconds=.15)
        self.manager.update_schedule(self.schedule['id'], {'first_run_at': first.isoformat()})

        async def run_clock():
            self.manager.start_scheduler()
            deadline = asyncio.get_running_loop().time() + 3
            while asyncio.get_running_loop().time() < deadline:
                if self.manager.get_schedule(self.schedule['id']).get('last_result') == 'operator_pending':
                    break
                await asyncio.sleep(.02)
            self.manager.stop_scheduler()
            await asyncio.sleep(0)

        with patch('shorts_maker.services.production_service.ProductionService.full_pipeline',
                   new_callable=AsyncMock) as pipeline, patch(
            'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service',
        ) as auth:
            asyncio.run(run_clock())
            asyncio.run(self.manager._execute_pipeline(self.schedule))
            pipeline.assert_not_awaited()
            auth.assert_not_called()
        restarted = ScheduleManager(str(self.manager.filename), queue_only=True)
        queued = restarted.get_schedule(self.schedule['id'])
        self.assertEqual(queued['last_result'], 'operator_pending')
        self.assertEqual(queued['run_count'], 1)
        self.assertFalse(queued['enabled'])
        with self.assertRaises(ValueError):
            restarted.toggle_schedule(queued['id'])

    def test_operator_planning_keeps_one_attempt_and_unknown_result_blocks_replay(self):
        record = self.queued_episode()
        script = ShortsScript(title='Source story', description='Facts', tags=[], mood='calm',
                              style='documentary', generation_mode='video', source_name='Source', source_url='https://example.com/story',
                              scenes=[VideoScene(scene_number=1, visual_description='Model', script_text='사실')])
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
            settings, 'paid_production_enabled', True,
        ), patch('shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
            'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
            return_value=ProductionResult(success=True, review_pending=True, script=script),
        ) as pipeline:
            with patch('shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service',
                       return_value=object()):
                asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
            pipeline.assert_awaited_once()
            with self.assertRaises(ValueError):
                asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
        current = self.manager.get_schedule(self.schedule['id'])
        self.assertEqual(current['run_count'], 1)
        self.assertEqual(current['last_result'], 'script_review_pending')
        self.assertEqual(current['last_episode_id'], record['id'])
        self.assertFalse(current.get('run_history'))

    def test_host_sync_retains_anchor_and_tracks_external_pause_resume(self):
        first = datetime.now(ZoneInfo('Asia/Seoul')).replace(tzinfo=None) + timedelta(minutes=10)
        self.manager.update_schedule(self.schedule['id'], {'first_run_at': first.isoformat(), 'frequency': 'Every 2 Weeks'})

        async def check():
            self.manager.start_scheduler()
            job = self.manager._scheduler.get_job(self.schedule['id'])
            initial = job.next_run_time
            self.manager.sync_jobs()
            self.assertIs(self.manager._scheduler.get_job(job.id), job)
            external = ScheduleManager(str(self.manager.filename))
            external.update_schedule(job.id, {'enabled': False})
            self.manager.sync_jobs()
            self.assertIsNone(self.manager._scheduler.get_job(job.id))
            external.update_schedule(job.id, {'enabled': True})
            self.manager.sync_jobs()
            restored = self.manager._scheduler.get_job(job.id)
            self.assertEqual(restored.next_run_time, initial)
            self.assertEqual(restored.trigger.interval, timedelta(weeks=2))
            self.manager.stop_scheduler()
            await asyncio.sleep(0)

        asyncio.run(check())

    def test_operator_auth_failure_preserves_episode_before_planning(self):
        from shorts_maker.uploader.youtube_uploader import YouTubeAuthRequired
        record = self.queued_episode()
        before = self.manager.get_schedule(self.schedule['id'])
        episode_before = episode_path(record['id']).read_bytes()
        budget_before = episode_environment(record)[1]
        script = ShortsScript(title='Source story', description='Facts', tags=[], mood='calm',
                              style='documentary', generation_mode='video', source_name='Source',
                              source_url='https://example.com/story',
                              scenes=[VideoScene(scene_number=1, visual_description='Model', script_text='사실')])
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
            settings, 'paid_production_enabled', True,
        ), patch('shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
            'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
            return_value=ProductionResult(success=True, review_pending=True, script=script),
        ) as pipeline, patch(
            'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service',
            side_effect=YouTubeAuthRequired('expired consent', code='refresh_rejected'),
        ) as auth:
            with self.assertRaisesRegex(RuntimeError, 'YOUTUBE_AUTH_REQUIRED'):
                asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
            auth.assert_called_once_with(interactive=False)
            pipeline.assert_not_awaited()
            failed = self.manager.get_schedule(self.schedule['id'])
            self.assertTrue(failed.pop('planning_auth_required', False))
            self.assertEqual(failed, before)
            self.assertEqual(episode_path(record['id']).read_bytes(), episode_before)
            self.assertEqual(episode_environment(record)[1], budget_before)
            auth.side_effect = None
            auth.return_value = object()
            asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
        pipeline.assert_awaited_once()
        after = self.manager.get_schedule(self.schedule['id'])
        self.assertEqual(after['last_episode_id'], record['id'])
        self.assertEqual(after['run_count'], 1)
        self.assertEqual(after['last_result'], 'script_review_pending')
        self.assertFalse(after['enabled'])
        self.assertFalse(after.get('planning_auth_required'))

    def test_operator_auth_check_unavailable_does_not_mark_reconnect_required(self):
        from shorts_maker.uploader.youtube_uploader import YouTubeAuthRequired

        record = self.queued_episode()
        schedule_before = self.manager.filename.read_bytes()
        ledgers_before = episode_environment(record)[1]
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
            settings, 'paid_production_enabled', True,
        ), patch('shorts_maker.services.production_service.ProductionService') as service, patch(
            'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service',
        ) as auth:
            for error in (YouTubeAuthRequired('private diagnostic', code='refresh_unavailable'),
                          YouTubeAuthRequired('private diagnostic', code='busy'),
                          OSError('private diagnostic')):
                with self.subTest(error=type(error).__name__):
                    auth.reset_mock(side_effect=True)
                    auth.side_effect = error
                    with self.assertRaisesRegex(RuntimeError, 'YOUTUBE_AUTH_CHECK_UNAVAILABLE') as caught:
                        asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
                    self.assertNotIn('private diagnostic', str(caught.exception))
                    auth.assert_called_once_with(interactive=False)
        service.assert_not_called()
        self.assertEqual(self.manager.filename.read_bytes(), schedule_before)
        self.assertEqual(episode_environment(record)[1], ledgers_before)

    def test_interrupted_planning_remains_unverified_and_cannot_be_submitted_again(self):
        record = self.queued_episode()
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
            settings, 'paid_production_enabled', True,
        ), patch('shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
            'shorts_maker.services.production_service.ProductionService.full_pipeline',
            new_callable=AsyncMock, side_effect=asyncio.CancelledError,
        ) as pipeline:
            with patch('shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service',
                       return_value=object()), self.assertRaises(asyncio.CancelledError):
                asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
            current = self.manager.get_schedule(self.schedule['id'])
            self.assertEqual(current['last_result'], 'run_in_progress')
            self.assertFalse(current['enabled'])
            with self.assertRaises(ValueError):
                asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
            pipeline.assert_awaited_once()

    def test_unreadable_rss_keeps_same_slot_for_explicit_source_selection(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        episode_before = episode_path(record['id']).read_bytes()
        budget_before = episode_environment(record)[1]
        selected = 'https://example.com/manual-source'
        draft = ShortsScript(title='Source story', description='Facts', tags=[], mood='calm',
            style='documentary', generation_mode='video', source_name='Source', source_url=selected,
            scenes=[VideoScene(scene_number=1, visual_description='Model', script_text='사실')])
        failure = ProductionResult(success=False,
            error='PLANNING_UNVERIFIED: RSS_SOURCE_UNVERIFIED: no readable feeds')
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
                settings, 'paid_production_enabled', True), patch(
                'shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
                'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service'), patch(
                'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
                side_effect=[failure, ProductionResult(success=True, review_pending=True, script=draft)]) as pipeline:
            asyncio.run(self.manager._execute_pipeline(self.schedule, operator=True))
            stopped = self.manager.get_schedule(sid)
            self.assertEqual(stopped['last_result'], 'operator_pending')
            self.assertFalse(stopped['enabled'])
            self.assertTrue(operator_status(stopped)['planning_source_unavailable'])
            asyncio.run(self.manager.queue_overdue())
            pipeline.assert_awaited_once()
            self.assertEqual(self.manager.get_schedule(sid), stopped)
            queued = self.manager.set_pending_episode_source(sid, selected,
                expected_schedule_sha256=schedule_sha256(stopped))
            asyncio.run(self.manager._execute_pipeline(queued, operator=True))
            self.assertEqual(pipeline.await_args.kwargs['direct_url'], selected)
        recovered = self.manager.get_schedule(sid)
        self.assertEqual(recovered['last_result'], 'script_review_pending')
        self.assertFalse(recovered.get('planning_source_unavailable'))
        for key in ('last_episode_id', 'scheduled_for', 'run_count'):
            self.assertEqual(recovered.get(key), stopped.get(key))
        self.assertEqual(episode_path(record['id']).read_bytes(), episode_before)
        self.assertEqual(episode_environment(record)[1], budget_before)

    def test_veo_story_rejection_allows_new_article_without_restarting_the_episode(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        current = self.manager.get_schedule(sid)
        rejected = 'https://example.com/unsuitable'
        replacement = 'https://example.com/visible-action'
        selected = self.manager.set_pending_episode_source(sid, rejected,
            expected_schedule_sha256=schedule_sha256(current))
        draft = ShortsScript(title='Visible action', description='Facts', tags=[], mood='calm',
            style='documentary', generation_mode='video', source_name='Source', source_url=replacement,
            scenes=[VideoScene(scene_number=1, visual_description='Action', script_text='원문 근거')])
        failure = ProductionResult(success=False,
            error='PLANNING_UNVERIFIED: VEO_STORY_UNSUITABLE: Veo 장면의 원문 근거가 부족합니다.')
        no_candidates = ProductionResult(success=False,
            error='PLANNING_UNVERIFIED: RSS_NO_ELIGIBLE_SOURCE: 이번 회차에 쓸 새 RSS 기사가 없습니다.')
        base = episode_path(record['id'])
        original_record = base.read_bytes()

        async def reject_first_source(**kwargs):
            self.assertEqual(kwargs['direct_url'], rejected)
            openai_budget.reserve_openai_chat('gpt-4o-mini', [{'role': 'user', 'content': 'Fixture article'}], 128,
                                              source_url=rejected)
            return failure

        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
                settings, 'paid_production_enabled', True), patch(
                'shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
                'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service'), patch(
                'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
                side_effect=reject_first_source) as pipeline:
            asyncio.run(self.manager._execute_pipeline(selected, operator=True))
            stopped = self.manager.get_schedule(sid)
            self.assertEqual(stopped['last_result'], 'operator_pending')
            self.assertFalse(stopped['enabled'])
            self.assertEqual(operator_status(stopped)['rejected_episode_source_urls'], [rejected])
            spent = operator_status(stopped)['budget']['openai_new_reserved_usd']
            self.assertGreater(spent, 0)
            with self.assertRaisesRegex(ValueError, '제외된 기사'):
                self.manager.pending_planning_source(stopped)
            with self.assertRaisesRegex(ValueError, '제외된 기사'):
                self.manager.set_pending_episode_source(sid, rejected, expected_schedule_sha256=schedule_sha256(stopped))
            pipeline.assert_awaited_once()
            pending = base.with_suffix('.operation.pending.json')
            pending.write_text('{}')
            with self.assertRaisesRegex(ValueError, '미확인'):
                self.manager.set_pending_episode_source(sid, replacement, expected_schedule_sha256=schedule_sha256(stopped))
            pending.unlink()
            rss = self.manager.set_pending_episode_source(sid, '', expected_schedule_sha256=schedule_sha256(stopped))
            pipeline.side_effect = [no_candidates, ProductionResult(success=True, review_pending=True, script=draft)]
            asyncio.run(self.manager._execute_pipeline(rss, operator=True))
            rss_stopped = self.manager.get_schedule(sid)
            self.assertEqual(rss_stopped['last_result'], 'operator_pending')
            self.assertTrue(operator_status(rss_stopped)['planning_rss_no_eligible_source'])
            changed = self.manager.set_pending_episode_source(sid, replacement,
                expected_schedule_sha256=schedule_sha256(rss_stopped))
            asyncio.run(self.manager._execute_pipeline(changed, operator=True))
            self.assertEqual(pipeline.await_args.kwargs['direct_url'], replacement)
        recovered = self.manager.get_schedule(sid)
        self.assertEqual(recovered['last_result'], 'script_review_pending')
        for key in ('last_episode_id', 'scheduled_for', 'run_count'):
            self.assertEqual(recovered.get(key), stopped.get(key))
        self.assertEqual(base.read_bytes(), original_record)
        self.assertEqual(operator_status(recovered)['rejected_episode_source_urls'], [rejected])
        self.assertEqual(operator_status(recovered)['budget']['openai_new_reserved_usd'], spent)

    def test_unreadable_chosen_article_preserves_the_slot_and_accepts_a_replacement(self):
        record = self.queued_episode()
        sid = self.schedule['id']
        current = self.manager.get_schedule(sid)
        episode_before = episode_path(record['id']).read_bytes()
        budget_before = episode_environment(record)[1]
        old_url = 'https://example.com/maintenance'
        new_url = 'https://example.com/usable-story'
        selected = self.manager.set_pending_episode_source(sid, old_url,
            expected_schedule_sha256=schedule_sha256(current))
        halt = ProductionResult(success=False,
            error='PLANNING_UNVERIFIED: ARTICLE_SOURCE_UNAVAILABLE: 추출된 본문이 너무 적습니다.')
        draft = ShortsScript(title='Replacement article', description='Facts', tags=[], mood='calm',
            style='documentary', generation_mode='video', source_name='Source', source_url=new_url,
            scenes=[VideoScene(scene_number=1, visual_description='A visible object', script_text='원문 근거')])
        with patch.dict(os.environ, {'SHORTSMAKER_EPISODE_ID': record['id']}), patch.object(
                settings, 'paid_production_enabled', True), patch(
                'shorts_maker.utils.bgm_manager.BGMManager.has_documented_track', return_value=True), patch(
                'shorts_maker.uploader.youtube_uploader.YouTubeUploader.get_authenticated_service'), patch(
                'shorts_maker.services.production_service.ProductionService.full_pipeline', new_callable=AsyncMock,
                side_effect=[halt, ProductionResult(success=True, review_pending=True, script=draft)]) as pipeline:
            asyncio.run(self.manager._execute_pipeline(selected, operator=True))
            stopped = self.manager.get_schedule(sid)
            snapshot = operator_status(stopped)
            self.assertEqual(stopped['last_result'], 'operator_pending')
            self.assertTrue(snapshot['planning_article_unreadable'])
            self.assertFalse(stopped['enabled'])
            self.assertNotIn('rejected_episode_source_urls', snapshot)
            self.assertEqual(self.manager.pending_planning_source(stopped), old_url)
            asyncio.run(self.manager.queue_overdue())
            pipeline.assert_awaited_once()
            changed = self.manager.set_pending_episode_source(sid, new_url,
                expected_schedule_sha256=schedule_sha256(stopped))
            asyncio.run(self.manager._execute_pipeline(changed, operator=True))
            self.assertEqual(pipeline.await_args.kwargs['direct_url'], new_url)
        recovered = self.manager.get_schedule(sid)
        self.assertEqual(recovered['last_result'], 'script_review_pending')
        self.assertEqual(recovered['last_script']['source_url'], new_url)
        self.assertFalse(recovered.get('planning_source_unavailable'))
        self.assertEqual({key: recovered[key] for key in ('last_episode_id', 'scheduled_for', 'run_count')},
                         {key: stopped[key] for key in ('last_episode_id', 'scheduled_for', 'run_count')})
        self.assertEqual(episode_path(record['id']).read_bytes(), episode_before)
        self.assertEqual(episode_environment(record)[1], budget_before)

    def test_overdue_recovery_queues_latest_slot_once_and_records_missed_dates(self):
        first = datetime.now(ZoneInfo('Asia/Seoul')).replace(tzinfo=None) - timedelta(weeks=4, minutes=10)
        self.manager.update_schedule(self.schedule['id'], {'first_run_at': first.isoformat(), 'frequency': 'Every 2 Weeks'})
        with patch('shorts_maker.services.production_service.ProductionService.full_pipeline',
                   new_callable=AsyncMock) as pipeline:
            asyncio.run(self.manager.queue_overdue())
            asyncio.run(self.manager.queue_overdue())
            pipeline.assert_not_awaited()
        queued = self.manager.get_schedule(self.schedule['id'])
        self.assertEqual(queued['run_count'], 1)
        self.assertEqual(queued['scheduled_for'], (first + timedelta(weeks=4)).isoformat())
        self.assertEqual(queued['skipped_slots'], [first.isoformat(), (first + timedelta(weeks=2)).isoformat()])
        self.assertGreater(queued['late_by_seconds'], 599)

    def test_attaching_private_copy_does_not_accept_or_reenable_it(self):
        self.queued_episode()
        script = {'title': 'Reviewed story', 'source_url': 'https://example.com/story'}
        self.manager.update_schedule(self.schedule['id'], {'last_result': 'script_review_pending', 'last_script': script})
        video = settings.output_dir / 'review.mp4'
        video.write_bytes(b'local fixture, not a real render')
        report = {'video_path': str(video), 'source_url': script['source_url'],
                  'script_sha256': script_sha256(script), 'quality_passed': True,
                  'video_sha256': hashlib.sha256(video.read_bytes()).hexdigest(), 'youtube_id': 'private_12345',
                  'youtube_upload_request': {'status': {'privacyStatus': 'private'}},
                  'uploaded_at_utc': '2026-11-01T00:00:00Z'}
        video.with_suffix('.production.json').write_text(json.dumps(report))
        attached = self.manager.record_private_review_copy(self.schedule['id'], str(video))
        self.assertEqual(attached['last_result'], 'script_review_pending')
        self.assertFalse(attached['enabled'])
        self.assertNotIn('accepted_at', attached)
        episode = episode_path(attached['last_episode_id'])
        baseline = episode.read_bytes()
        budget = episode_environment(load_episode(attached['last_episode_id'], attached))[1]
        with patch('scripts.operate_schedule.subprocess.run', return_value=SimpleNamespace(returncode=0)) as child:
            with self.assertRaisesRegex(ValueError, '완성본'):
                run_scoped(self.manager, self.schedule['id'], [sys.executable, '-c', 'pass'])
            child.assert_not_called()
        self.assertEqual(list(episode.parent.glob('*.operation.*.json')), [])
        self.assertEqual(episode.read_bytes(), baseline)
        self.assertEqual(episode_environment(load_episode(attached['last_episode_id'], attached))[1], budget)
        with self.assertRaisesRegex(ValueError, '비공개'):
            self.manager.reject_pending_script(self.schedule['id'])
        self.assertEqual(self.manager.get_schedule(self.schedule['id']), attached)
        self.assertEqual(self.manager.record_private_review_copy(self.schedule['id'], str(video)), attached)
        original_bytes = video.read_bytes()
        for label, candidate, content, upload_id in (
            ('different_path', settings.output_dir / 'other.mp4', original_bytes, report['youtube_id']),
            ('changed_content', video, b'another cut of the same script', report['youtube_id']),
            ('changed_upload', video, original_bytes, 'another_12345'),
        ):
            with self.subTest(label=label):
                candidate.write_bytes(content)
                candidate.with_suffix('.production.json').write_text(json.dumps({
                    **report, 'video_path': str(candidate), 'youtube_id': upload_id,
                    'video_sha256': hashlib.sha256(content).hexdigest(),
                }))
                for action in (self.manager.record_private_review_copy, self.manager.accept_pending_video):
                    with self.assertRaisesRegex(ValueError, '연결된'):
                        action(self.schedule['id'], str(candidate))
                    self.assertEqual(self.manager.get_schedule(self.schedule['id']), attached)
                video.write_bytes(original_bytes)
                video.with_suffix('.production.json').write_text(json.dumps(report))
        accepted = self.manager.accept_pending_video(self.schedule['id'], str(video))
        self.assertTrue(accepted['enabled'])
        self.assertEqual(accepted['last_result'], 'private_review_accepted')
