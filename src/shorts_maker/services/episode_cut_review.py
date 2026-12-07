"""Verify a scheduled cut's core Veo inputs and retain an explicit editorial receipt."""

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from shorts_maker.planner.models import ShortsScript
from shorts_maker.services.completed_video import completed_video
from shorts_maker.services.operating_budget import episode_path
from shorts_maker.services.operating_status import read_episode_object
from shorts_maker.services.production_service import script_sha256
from shorts_maker.services.raw_review import retained_raw_request, verified_raw_clip
from shorts_maker.services.raw_segments import read_approved_segment
from shorts_maker.services.script_reviews import read_script_reviews
from shorts_maker.services.upload_evidence import has_unresolved_upload_claim
from shorts_maker.services.visual_cost import VIDEO_USD_PER_SECOND, scene_mode
from shorts_maker.services.visual_review import verified_first_frame


def _planned_payoffs(script: ShortsScript) -> set[int]:
    opening = script.scenes[0].scene_number
    return {proof['payoff_scene_number'] for row in read_script_reviews(script)['records']
            if row['state'] == 'completed' and row['verdict']['is_valid']
            and (proof := row['verdict'].get('veo_story')) and proof['opening_scene_number'] == opening}


def requires_cut_review(schedule: dict, script: ShortsScript) -> bool:
    episode_id = schedule.get('last_episode_id')
    return bool(episode_id and schedule.get('review_operator') == 'agent' and (
        schedule.get('veo_story_episode_id') == episode_id
        or (script.generation_mode in {'hybrid', 'video'} and _planned_payoffs(script))))


def _receipt_path(schedule: dict, report: dict) -> Path:
    digest = report.get('video_sha256')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('완성본 해시를 확인하세요.')
    return episode_path(schedule['last_episode_id']).with_suffix(f'.cut-{digest}.json')


def _bound_evidence(schedule: dict, script: ShortsScript, report: dict, payoff: int) -> dict:
    script_digest = script_sha256(script.model_dump(mode='json'))
    if (report.get('veo_story_episode_id', schedule['last_episode_id']) != schedule['last_episode_id']
            or report.get('script_sha256') != script_digest or report.get('source_url') != script.source_url
            or report.get('quality_passed') is not True):
        raise ValueError('현재 회차 대본과 일치하는 품질 통과 영상이 필요합니다.')
    opening = script.scenes[0].scene_number
    planned = _planned_payoffs(script)
    mode = script.generation_mode
    if mode not in {'video', 'hybrid'}:
        mode = schedule.get('mode')
    eligible = {scene.scene_number: scene for index, scene in enumerate(script.scenes)
                if scene_mode(mode, scene, index) == 'video' and scene.motion_instruction.strip()}
    if (type(payoff) is not int or payoff == opening or opening not in eligible or payoff not in eligible
            or (planned and payoff not in planned)):
        raise ValueError('도입과 답을 보여주는 별도의 Veo 장면을 확인하세요.')
    rows = report.get('scenes')
    if not isinstance(rows, list):
        raise ValueError('현재 완성본에 사용된 핵심 Veo 원본 기록이 없습니다. 승인한 Veo 원본으로 다시 편집하세요.')
    evidence = []
    for number in (opening, payoff):
        matches = [row for row in rows if isinstance(row, dict) and row.get('number') == number]
        if len(matches) != 1:
            raise ValueError(f'완성본의 Veo 장면 {number} 기록을 확인하세요.')
        scene = eligible[number]
        _, frame = verified_first_frame(script, scene)
        raw = retained_raw_request(script, scene, frame)
        if not raw or raw['model'] not in VIDEO_USD_PER_SECOND:
            raise ValueError(f'장면 {number}의 저장된 Veo 원본 요청과 파일을 확인하세요.')
        raw_digest = verified_raw_clip(script, scene, raw['clip_path'], frame)
        row = matches[0]
        used_digest = row.get('manual_clip_sha256' if row.get('source') == 'manual' else 'raw_clip_sha256')
        shot = {'scene_number': number, 'frame_sha256': frame, 'clip_sha256': raw_digest, 'model': raw['model']}
        if used_digest != raw_digest:
            if row.get('source') != 'manual':
                raise ValueError(f'완성본의 장면 {number}에 승인한 Veo 원본을 연결하고 다시 편집하세요.')
            shot['trim'] = read_approved_segment(script, scene, raw, used_digest)
        evidence.append(shot)
    return {'schema_version': 1, 'episode_id': schedule['last_episode_id'], 'script_sha256': script_digest,
            'video_path': report['video_path'], 'video_sha256': report['video_sha256'], 'veo_scenes': evidence}


def _notes(opening: str, payoff: str) -> dict:
    if any(not isinstance(note, str) or not 1 <= len(note.strip()) <= 500 for note in (opening, payoff)):
        raise ValueError('도입에서 보이는 질문과 답이 보이는 시각·내용을 각각 500자 이내로 적으세요.')
    return {'opening_note': opening.strip(), 'payoff_note': payoff.strip()}


def save_cut_review(manager, scope: dict, script: ShortsScript, video_path: str, digest: str,
                    payoff: int, opening_note: str, payoff_note: str) -> None:
    """Receipt writes share the scheduler lock and re-read the exact cut selected in Studio."""
    notes = _notes(opening_note, payoff_note)
    with manager._review_transition_lock():
        schedule = manager.get_schedule(scope['schedule_id'])
        if (not schedule or schedule.get('last_episode_id') != scope['episode_id']
                or schedule.get('enabled') or schedule.get('last_result') != 'script_review_pending'
                or schedule.get('last_youtube_id') or not requires_cut_review(schedule, script)
                or script_sha256(schedule.get('last_script')) != script_sha256(script.model_dump(mode='json'))):
            raise ValueError('현재 회차의 미첨부 완성본을 다시 확인하세요.')
        pending = episode_path(scope['episode_id']).with_suffix('.operation.pending.json')
        if os.path.lexists(pending):
            raise ValueError('미확인 회차 실행 결과를 먼저 대조하세요.')
        report = completed_video(video_path)
        if report['video_sha256'] != digest or report.get('youtube_id') or has_unresolved_upload_claim(
                Path(report['video_path']), report, digest):
            raise ValueError('영상 파일 또는 업로드 상태가 바뀌었습니다. 완성본을 다시 확인하세요.')
        evidence = _bound_evidence(schedule, script, report, payoff)
        path = _receipt_path(schedule, report)
        if path.is_symlink():
            raise ValueError('Veo 완성본 검토 기록의 경로를 확인하세요.')
        temporary = None
        try:
            with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({**evidence, **notes, 'reviewed_at': datetime.now(timezone.utc).isoformat()},
                          stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def verify_cut_review(schedule: dict, script: ShortsScript, report: dict) -> dict:
    try:
        _, review = read_episode_object(_receipt_path(schedule, report))
    except FileNotFoundError as error:
        raise ValueError('완성본·업로드에서 이 영상의 Veo 완성본 검토를 먼저 기록하세요.') from error
    rows = review.get('veo_scenes')
    if not isinstance(rows, list) or len(rows) != 2 or not isinstance(rows[1], dict):
        raise ValueError('Veo 완성본 검토 기록을 다시 확인하세요.')
    evidence = _bound_evidence(schedule, script, report, rows[1].get('scene_number'))
    if any(review.get(key) != value for key, value in evidence.items()):
        raise ValueError('대본·영상 또는 승인한 Veo 원본이 달라졌습니다. 완성본을 다시 검토하세요.')
    notes = _notes(review.get('opening_note'), review.get('payoff_note'))
    return {**evidence, **notes, 'source_url': script.source_url}


def check_upload_review_binding(review: object, report: dict, episode_id: str | None, *,
                                youtube_id: str | None = None) -> None:
    """Check a captured review's identity without reading mutable scene assets."""
    expected = {'schema_version': 1, 'episode_id': episode_id, 'script_sha256': report.get('script_sha256'),
                'video_path': report.get('video_path'), 'video_sha256': report.get('video_sha256'),
                'source_url': report.get('source_url')}
    if youtube_id is not None:
        expected['youtube_id'] = youtube_id
    if (not episode_id or not isinstance(review, dict)
            or any(review.get(key) != value for key, value in expected.items())):
        raise ValueError('회차·대본·영상 또는 YouTube ID와 Veo 업로드 검토 기록이 일치하지 않습니다.')
