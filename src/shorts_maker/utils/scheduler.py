"""
ScheduleManager - 자동 비디오 프로덕션 스케줄링 관리 모듈

정기적인 비디오 생성 작업을 스케줄링하고 실행합니다.
"""
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import List, Dict, Optional, Any
from datetime import datetime, timedelta
from contextlib import contextmanager
from zoneinfo import ZoneInfo

from shorts_maker.utils.logger import get_logger
from shorts_maker.utils.source_manager import SourceManager


INTERVAL_WEEKS = {"Every Week": 1, "Every 2 Weeks": 2, "Every 4 Weeks": 4}
TRIGGER_FIELDS = ('time', 'frequency', 'interval_anchor_at', 'first_run_at', 'review_operator')
SEOUL = ZoneInfo('Asia/Seoul')


_PROVIDER_LIMIT = re.compile(r"(?<!\d)429(?!\d)|RESOURCE_EXHAUSTED", re.IGNORECASE)
_VEO_RESULT_UNVERIFIED = "VEO_RESULT_UNVERIFIED"
_GOOGLE_BUDGET_EXCEEDED = "GOOGLE_BUDGET_EXCEEDED"
_OPENAI_BUDGET_EXCEEDED = "OPENAI_BUDGET_EXCEEDED"
_OPENAI_MODEL_RETIRED = "OPENAI_MODEL_RETIRED"
_VISUAL_COST_CAP_EXCEEDED = "VISUAL_COST_CAP_EXCEEDED"
_BGM_SELECTION_REQUIRED = "BGM_SELECTION_REQUIRED"
_ARTICLE_ANALYSIS_UNVERIFIED = "ARTICLE_ANALYSIS_UNVERIFIED"
_TOPIC_SCORING_UNVERIFIED = "TOPIC_SCORING_UNVERIFIED"
_PLANNING_UNVERIFIED = "PLANNING_UNVERIFIED"
_RUN_FIELDS = (
    'last_run', 'run_count', 'last_result', 'last_script', 'last_planned_url',
    'last_rendered_url', 'last_video_path', 'last_video_sha256', 'last_youtube_id', 'accepted_at',
    'queued_at', 'last_episode_id',
    'scheduled_for', 'late_by_seconds', 'skipped_slots', 'script_revisions', 'last_script_path', 'review_continuation',
    'planning_auth_required', 'planning_source_unavailable', 'episode_source_url', 'episode_source_run_count',
    'veo_story_episode_id', 'episode_source_rejections',
)


class ScheduleManager:
    """
    스케줄 관리 클래스

    JSON 파일 기반으로 스케줄을 저장하고 관리합니다.
    APScheduler는 선택적으로 통합됩니다.
    """

    def __init__(self, filename: str = "schedules.json", *, queue_only: bool = False):
        """
        ScheduleManager 초기화

        Args:
            filename: 스케줄 저장 파일 경로
        """
        self.logger = get_logger(__name__)
        self.filename = Path(filename)
        self.queue_only = queue_only
        self._scheduler = None
        self._scheduler_running = False
        self._production_lock = asyncio.Lock()

    def _ensure_scheduler(self):
        """APScheduler 인스턴스 생성 (지연 초기화)"""
        if self._scheduler is None:
            try:
                from apscheduler.schedulers.asyncio import AsyncIOScheduler
                self._scheduler = AsyncIOScheduler(timezone='Asia/Seoul') if self.queue_only else AsyncIOScheduler()
                self.logger.info("APScheduler initialized")
            except ImportError:
                self.logger.warning("APScheduler not installed. Scheduling features disabled.")
                return None
        return self._scheduler

    def start_scheduler(self):
        """스케줄러 시작"""
        scheduler = self._ensure_scheduler()
        if scheduler is None:
            raise RuntimeError("APScheduler를 사용할 수 없습니다.")
        if not self._scheduler_running:
            scheduler.start()
            self._scheduler_running = True
            self.logger.info("Scheduler started")

            # 저장된 스케줄 로드 및 등록
            try:
                self._load_and_register_jobs()
            except Exception:
                self.stop_scheduler()
                raise

    def stop_scheduler(self):
        """스케줄러 중지"""
        if self._scheduler and self._scheduler_running:
            scheduler = self._scheduler
            self._scheduler = None
            self._scheduler_running = False
            scheduler.shutdown(wait=False)
            self.logger.info("Scheduler stopped")

    def _owns_enabled_clock_job(self, schedule: dict) -> bool:
        is_agent_schedule = schedule.get('review_operator') == 'agent'
        return bool(schedule.get('enabled', True)) and is_agent_schedule == self.queue_only

    def _load_and_register_jobs(self):
        """저장된 스케줄을 로드하여 작업 등록"""
        for schedule in self.load_schedules():
            self._register_job(schedule)

    def sync_jobs(self):
        """Reload external review changes without replacing an unchanged clock trigger."""
        if not self._scheduler_running:
            return
        desired = {s['id']: s for s in self.load_schedules() if self._owns_enabled_clock_job(s)}
        jobs = {job.id: job for job in self._scheduler.get_jobs()}
        for job_id in jobs.keys() - desired.keys():
            self._unregister_job(job_id)
        for job_id, schedule in desired.items():
            previous = jobs[job_id].args[0] if job_id in jobs else {}
            if not previous or any(previous.get(key) != schedule.get(key) for key in TRIGGER_FIELDS):
                self._register_job(schedule)

    @staticmethod
    def _interval_start(schedule):
        if schedule.get('first_run_at'):
            return datetime.fromisoformat(schedule['first_run_at'])
        created = datetime.fromisoformat(schedule.get('interval_anchor_at') or schedule['created_at'])
        hour, minute = map(int, schedule['time'].split(':'))
        first = created.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return first + timedelta(days=1) if first <= created else first

    @classmethod
    def _due_slot(cls, schedule, *, now=None):
        if now is None:
            now = datetime.now(SEOUL).replace(tzinfo=None)
        first = cls._interval_start(schedule)
        if now < first:
            return None
        interval = timedelta(weeks=INTERVAL_WEEKS[schedule["frequency"]])
        slot = first + ((now - first) // interval) * interval
        previous = datetime.fromisoformat(schedule['scheduled_for']) if schedule.get('scheduled_for') else None
        if previous and slot <= previous:
            return None
        missed_start = first
        if previous and previous >= first:
            missed_start += ((previous - first) // interval + 1) * interval
        count = max(0, (slot - missed_start) // interval)
        return {'scheduled_for': slot.isoformat(), 'late_by_seconds': round((now - slot).total_seconds(), 3),
                'skipped_slots': [(missed_start + i * interval).isoformat() for i in range(count)]}

    @classmethod
    def review_continuation_slot(cls, schedule: dict) -> tuple[datetime, bool]:
        """Return the projected KST slot and whether the host would recover it as due."""
        now = datetime.now(SEOUL).replace(tzinfo=None)
        if due := cls._due_slot(schedule, now=now):
            return datetime.fromisoformat(due['scheduled_for']), True
        first = cls._interval_start(schedule)
        previous = datetime.fromisoformat(schedule['scheduled_for'])
        if previous < first:
            return first, False
        interval = timedelta(weeks=INTERVAL_WEEKS[schedule['frequency']])
        return first + ((previous - first) // interval + 1) * interval, False

    async def queue_overdue(self):
        """Recover at most the latest due slot, recording skipped slots without paying or replaying them."""
        if not self.queue_only:
            return
        for schedule in self.load_schedules():
            if self._owns_enabled_clock_job(schedule) and self._due_slot(schedule):
                await self._execute_pipeline(schedule)

    def load_schedules(self) -> List[Dict[str, Any]]:
        """
        저장된 스케줄 목록 로드

        Returns:
            스케줄 딕셔너리 리스트
        """
        if not self.filename.exists():
            return []
        try:
            schedules = json.loads(self.filename.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError) as e:
            raise ValueError(f"일정 파일을 읽을 수 없습니다: {self.filename}") from e
        if not isinstance(schedules, list) or any(not isinstance(item, dict) for item in schedules):
            raise ValueError(f"일정 파일 형식이 잘못되었습니다: {self.filename}")
        for schedule in schedules:
            history = schedule.get('run_history', [])
            if not isinstance(history, list) or any(not isinstance(run, dict) for run in history):
                raise ValueError(f"일정 실행 이력 형식이 잘못되었습니다: {self.filename}")
        return schedules

    def save_schedules(self, schedules: List[Dict[str, Any]]):
        """
        스케줄 목록 저장

        Args:
            schedules: 저장할 스케줄 리스트
        """
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=self.filename.parent,
                prefix=f'.{self.filename.name}.', delete=False,
            ) as file:
                temp_path = Path(file.name)
                json.dump(schedules, file, indent=2, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.filename)
            self.logger.info(f"Saved {len(schedules)} schedules")
        except OSError as e:
            self.logger.error(f"Failed to save schedules: {e}")
            raise
        finally:
            if temp_path:
                temp_path.unlink(missing_ok=True)

    def create_schedule(
        self,
        name: str,
        time: str,
        frequency: str = "Daily",
        topic: Optional[str] = None,
        direct_url: Optional[str] = None,
        auto_upload: bool = False,
        mode: str = "hybrid",
        enabled: bool = True
    ) -> Dict[str, Any]:
        """
        새 스케줄 생성

        Args:
            name: 스케줄 이름
            time: 실행 시간 (HH:MM 형식)
            frequency: 반복 주기 ('Daily', 'Weekly (Mon)', 'Every 4 Weeks' 등)
            topic: 등록된 RSS 분야 (선택, None이면 전체)
            direct_url: 직접 URL (선택)
            auto_upload: YouTube 자동 업로드 여부
            mode: 생성 모드 ('hybrid', 'image' 또는 'video')
            enabled: 활성화 여부

        Returns:
            생성된 스케줄 딕셔너리
        """
        self._validate_schedule(name, time, frequency, mode, direct_url)
        created_at = datetime.now().isoformat()
        schedule = {
            'id': str(uuid.uuid4()),
            'name': name,
            'time': time,
            'frequency': frequency,
            'topic': topic,
            'direct_url': direct_url,
            'auto_upload': auto_upload,
            'mode': mode,
            'enabled': enabled,
            'created_at': created_at,
            'last_run': None,
            'run_count': 0
        }
        if frequency in INTERVAL_WEEKS and enabled:
            schedule['interval_anchor_at'] = created_at

        # 저장
        with self._review_transition_lock():
            schedules = self.load_schedules()
            schedules.append(schedule)
            self.save_schedules(schedules)

        # 스케줄러에 등록
        if self._scheduler_running and enabled:
            try:
                self._register_job(schedule)
            except Exception:
                with self._review_transition_lock():
                    self.update_schedule(schedule['id'], {'enabled': False,
                                                          'last_result': 'registration_failed'})
                raise

        self.logger.info(f"Created schedule: {name} at {time}")
        return schedule

    def update_schedule(self, schedule_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        스케줄 업데이트

        Args:
            schedule_id: 업데이트할 스케줄 ID
            updates: 업데이트할 필드 딕셔너리

        Returns:
            업데이트된 스케줄 또는 None
        """
        schedules = self.load_schedules()
        for i, schedule in enumerate(schedules):
            if schedule['id'] == schedule_id:
                updated = {**schedule, **updates}
                if updates.get('run_count', 0) > schedule.get('run_count', 0):
                    if schedule.get('last_run'):
                        previous_run = {key: schedule[key] for key in _RUN_FIELDS if key in schedule}
                        updated['run_history'] = [*schedule.get('run_history', []), previous_run]
                    # A new attempt must not inherit another episode's script or review copy.
                    for key in _RUN_FIELDS:
                        if key not in updates:
                            updated.pop(key, None)
                self._validate_schedule(updated['name'], updated['time'], updated['frequency'],
                                        updated['mode'], updated.get('direct_url'))
                if updated.get('review_operator') == 'agent' and updated['frequency'] not in INTERVAL_WEEKS:
                    raise ValueError('에이전트 운영 일정은 1주, 2주 또는 4주 주기를 사용하세요.')
                if updated.get('first_run_at'):
                    first = datetime.fromisoformat(updated['first_run_at'])
                    if updated['frequency'] not in INTERVAL_WEEKS or first.tzinfo is not None:
                        raise ValueError('첫 회차 시작은 1주, 2주 또는 4주 일정의 로컬 날짜·시간이어야 합니다.')
                if (updated['frequency'] in INTERVAL_WEEKS and updated.get('enabled')
                        and (schedule['frequency'] not in INTERVAL_WEEKS
                             or not updated.get('interval_anchor_at'))):
                    updated['interval_anchor_at'] = datetime.now().isoformat()
                reschedule = any(schedule.get(key) != updated.get(key)
                                 for key in ('enabled', 'time', 'frequency', 'first_run_at', 'review_operator'))
                schedule = updated
                schedules[i] = schedule
                self.save_schedules(schedules)

                # 스케줄러 작업 갱신
                if self._scheduler_running and reschedule:
                    self._unregister_job(schedule_id)
                    if schedule.get('enabled', True):
                        try:
                            self._register_job(schedule)
                        except Exception:
                            self.update_schedule(schedule_id, {'enabled': False,
                                                               'last_result': 'registration_failed'})
                            raise

                self.logger.info(f"Updated schedule: {schedule_id}")
                return schedule

        self.logger.warning(f"Schedule not found: {schedule_id}")
        return None

    @staticmethod
    def _validate_schedule(name: str, time: str, frequency: str, mode: str,
                           direct_url: Optional[str] = None):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("일정 이름이 필요합니다.")
        if not isinstance(time, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', time):
            raise ValueError("시간은 HH:MM 형식이어야 합니다.")
        days = {'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'}
        if frequency != 'Daily' and frequency not in INTERVAL_WEEKS and frequency not in {f'Weekly ({day})' for day in days}:
            raise ValueError("지원하지 않는 반복 주기입니다.")
        if mode not in {'hybrid', 'image', 'video'}:
            raise ValueError("지원하지 않는 생성 모드입니다.")
        if direct_url is not None and not SourceManager.is_allowed_url(direct_url):
            raise ValueError("공개된 http 또는 https 기사 URL이 필요합니다.")

    def delete_schedule(self, schedule_id: str) -> bool:
        """
        스케줄 삭제

        Args:
            schedule_id: 삭제할 스케줄 ID

        Returns:
            삭제 성공 여부
        """
        with self._review_transition_lock():
            schedules = self.load_schedules()
            current = next((row for row in schedules if row['id'] == schedule_id), None)
            if current is None:
                self.logger.warning(f"Schedule not found for deletion: {schedule_id}")
                return False
            if current.get('last_result') in {
                    'operator_pending', 'run_in_progress', 'script_review_pending', 'private_review_deferred'}:
                raise ValueError('미해결 제작 회차는 삭제할 수 없습니다. 결과·검토를 먼저 정리하세요.')
            schedules = [row for row in schedules if row['id'] != schedule_id]
            self.save_schedules(schedules)
        self._unregister_job(schedule_id)
        self.logger.info(f"Deleted schedule: {schedule_id}")
        return True

    def toggle_schedule(self, schedule_id: str) -> Optional[bool]:
        """
        스케줄 활성화/비활성화 토글

        Args:
            schedule_id: 토글할 스케줄 ID

        Returns:
            새로운 활성화 상태 또는 None
        """
        with self._review_transition_lock():
            schedule = self.get_schedule(schedule_id)
            if schedule is None:
                return None
            if (schedule.get('review_operator') == 'agent' and not schedule.get('enabled')
                    and schedule.get('last_result') in {'operator_pending', 'run_in_progress'}):
                raise ValueError('제작 인계·실행 결과를 먼저 확인하세요. 새 회차로 건너뛸 수 없습니다.')
            if not schedule.get('enabled', True) and schedule.get('last_result') == 'script_review_pending':
                raise ValueError("검토 대기 각본은 바로 재개할 수 없습니다. 다음 소재를 찾으려면 각본을 제외하세요.")
            new_state = not schedule.get('enabled', True)
            return self.update_schedule(schedule_id, {'enabled': new_state}) is not None and new_state

    def reject_pending_script(self, schedule_id: str, *,
                              expected_schedule_sha256: str | None = None) -> Optional[Dict[str, Any]]:
        """Leave a reviewed-out script in history and resume only RSS discovery."""
        from shorts_maker.services.operating_budget import episode_path
        from shorts_maker.services.operating_status import schedule_sha256
        from shorts_maker.services.production_service import script_sha256

        with self._review_transition_lock():
            schedule = self.get_schedule(schedule_id)
            if schedule is None:
                return None
            if expected_schedule_sha256 is not None and schedule_sha256(schedule) != expected_schedule_sha256:
                raise ValueError('회차가 바뀌었습니다. 현재 각본을 다시 확인하세요.')
            if schedule.get('last_result') != 'script_review_pending' or schedule.get('enabled'):
                raise ValueError("제외할 검토 대기 각본이 없습니다.")
            if schedule.get('last_youtube_id'):
                raise ValueError("비공개 완성본이 연결된 회차는 각본 제외로 재개할 수 없습니다. 완성본을 검토하세요.")
            if episode_id := schedule.get('last_episode_id'):
                pending = episode_path(episode_id).with_suffix('.operation.pending.json')
                if pending.exists() or pending.is_symlink():
                    raise ValueError('이전 회차 실행 결과를 먼저 대조하세요.')
                if schedule.get('review_operator') == 'agent':
                    from shorts_maker.services.episode_review_recovery import recovered_review_copies
                    if recovered_review_copies(self, schedule):
                        raise ValueError('이 회차의 저장된 비공개 검토본을 먼저 연결하고 검토하세요.')
            if isinstance(schedule.get('last_script'), dict):
                self._require_no_pending_upload(script_sha256(schedule['last_script']))
            return self.update_schedule(schedule_id, {
                'last_result': 'script_rejected',
                'enabled': not bool(schedule.get('direct_url')),
            })

    @staticmethod
    def _require_no_pending_upload(script_hash: str) -> None:
        from shorts_maker.utils.config import settings

        for marker in settings.output_dir.glob('*.upload-pending.json'):
            report = marker.with_name(marker.name.removesuffix('.upload-pending.json') + '.production.json')
            try:
                if report.is_symlink() or not report.resolve().is_relative_to(settings.output_dir.resolve()):
                    raise ValueError('invalid upload record path')
                info = json.loads(report.read_text(encoding='utf-8'))
                if not isinstance(info, dict):
                    raise ValueError('invalid upload record')
            except (OSError, ValueError, TypeError) as error:
                raise ValueError('미확인 업로드 기록을 먼저 대조하세요. 현재 각본은 유지됩니다.') from error
            if info.get('script_sha256') == script_hash:
                raise ValueError('이 각본의 업로드 결과를 먼저 대조하세요.')

    @contextmanager
    def _review_transition_lock(self):
        db = None
        try:
            db = sqlite3.connect(self.filename.with_name(f'{self.filename.name}.lock.sqlite3'), timeout=0, isolation_level=None)
            db.execute('BEGIN EXCLUSIVE')
            yield
        except sqlite3.Error as error:
            raise ValueError('다른 회차 작업이 진행 중이거나 일정 잠금을 읽을 수 없습니다. 완료 후 다시 확인하세요.') from error
        finally:
            if db:
                db.close()

    def pending_planning_source(self, schedule: dict) -> str | None:
        """Resolve a scheduled source, checking a one-episode choice against retained work."""
        from shorts_maker.services.operating_status import rejected_episode_source_urls

        rejected = rejected_episode_source_urls(schedule)
        url = schedule.get('episode_source_url')
        if url is None:
            return schedule.get('direct_url')
        bound_run, current_run = schedule.get('episode_source_run_count'), schedule.get('run_count')
        if type(bound_run) is not int or type(current_run) is not int or not 0 < bound_run <= current_run:
            raise ValueError('저장한 기사 주소의 회차 번호를 확인하세요.')
        if bound_run < current_run:
            return schedule.get('direct_url')
        if (schedule.get('direct_url') or not isinstance(url, str) or len(url) > 4096
                or not SourceManager.is_allowed_url(url)):
            raise ValueError('이번 회차에 저장된 공개 기사 주소를 확인하세요.')
        if url in rejected:
            raise ValueError('Veo 장면 검토에서 제외된 기사입니다. 이번 회차에 다른 기사를 선택하세요.')
        for stored in self.load_schedules():
            for run in (stored, *stored.get('run_history', [])):
                script = run.get('last_script')
                if (url in (run.get('last_planned_url'), run.get('last_rendered_url'))
                        or (isinstance(script, dict) and script.get('source_url') == url)):
                    raise ValueError('이미 제작 이력에 있는 출처입니다. 이번 회차에는 다른 기사를 선택하세요.')
        return url

    def set_pending_episode_source(self, schedule_id: str, url: str, *, expected_schedule_sha256: str) -> Dict[str, Any]:
        """Save an editorial choice on an agent slot awaiting a source."""
        from shorts_maker.services.operating_budget import episode_path
        from shorts_maker.services.operating_status import episode_source_url, schedule_sha256

        with self._review_transition_lock():
            schedule = self.get_schedule(schedule_id)
            if (not schedule or schedule_sha256(schedule) != expected_schedule_sha256
                    or schedule.get('review_operator') != 'agent' or schedule.get('enabled')
                    or schedule.get('last_result') != 'operator_pending'
                    or type(schedule.get('run_count')) is not int or schedule['run_count'] < 1
                    or schedule.get('direct_url') or schedule.get('last_script')
                    or schedule.get('last_video_path') or schedule.get('last_youtube_id')):
                raise ValueError('현재 제작 대기 중인 RSS 회차에서만 이번 출처를 변경할 수 있습니다.')
            if schedule.get('last_episode_id'):
                pending = episode_path(schedule['last_episode_id']).with_suffix('.operation.pending.json')
                if pending.exists() or pending.is_symlink():
                    raise ValueError('미확인 회차 실행 결과를 먼저 대조하세요.')
            if not isinstance(url, str):
                raise ValueError('공개 기사 주소를 입력하세요.')
            source = url.strip() or None
            fields = {'episode_source_url': source, 'episode_source_run_count': schedule['run_count']}
            self.pending_planning_source({**schedule, **fields})
            if source == episode_source_url(schedule):
                return schedule
            updated = self.update_schedule(schedule_id, fields)
            if updated is None:
                raise ValueError('일정이 사라졌습니다. 목록을 다시 확인하세요.')
            return updated

    def accept_pending_video(self, schedule_id: str, video_path: str, *,
                             expected_schedule_sha256: Optional[str] = None) -> Dict[str, Any]:
        """Adopt the verified review copy and respect any pause set after deferral."""
        from shorts_maker.services.operating_status import schedule_sha256

        with self._review_transition_lock():
            current_digest = schedule_sha256(self.get_schedule(schedule_id) or {})
            if expected_schedule_sha256 is not None and expected_schedule_sha256 != current_digest:
                raise ValueError('일정이 변경됐습니다. 현재 검토본과 예약 상태를 다시 확인하세요.')
            schedule, video, video_sha256, video_id = self._verified_pending_video(schedule_id, video_path, allow_deferred=True)
            if schedule_sha256(self.get_schedule(schedule_id) or {}) != current_digest:
                raise ValueError('검토 중 일정이 변경됐습니다. 현재 검토본과 예약 상태를 다시 확인하세요.')
            # Deferred reviews already made the cadence decision. Preserve subsequent pauses.
            enabled = not bool(schedule.get('direct_url'))
            if schedule.get('last_result') == 'private_review_deferred':
                enabled = bool(schedule.get('enabled'))
            updated = self.update_schedule(schedule_id, {
                'last_result': 'private_review_accepted',
                'last_video_path': str(video),
                'last_video_sha256': video_sha256,
                'last_youtube_id': video_id,
                'accepted_at': datetime.now().isoformat(),
                'enabled': enabled,
            })
            if updated is None:
                raise ValueError('일정이 사라져 완료 기록을 저장하지 못했습니다.')
            return updated

    def resume_after_video_review(self, schedule_id: str, video_path: str, *,
                                  expected_schedule_sha256: str, note: str,
                                  expected_slot: tuple[datetime, bool] | None = None) -> Dict[str, Any]:
        """Continue the same RSS cadence without adopting or replacing its review copy."""
        from shorts_maker.services.operating_status import schedule_sha256
        from shorts_maker.services.operating_budget import episode_path, load_episode

        if not isinstance(note, str) or not note.strip() or len(note) > 500:
            raise ValueError('다음 회차를 예약하는 검토 메모를 500자 이내로 입력하세요.')
        with self._review_transition_lock():
            current = self.get_schedule(schedule_id)
            if not current or schedule_sha256(current) != expected_schedule_sha256:
                raise ValueError('일정이 변경됐습니다. 현재 완성본과 예약을 다시 확인하세요.')
            if (current.get('direct_url') or current.get('frequency') not in INTERVAL_WEEKS
                    or not current.get('last_youtube_id') or not current.get('scheduled_for')):
                raise ValueError('확인된 검토본과 기준 회차가 있는 반복 RSS 일정만 재개할 수 있습니다.')
            if current.get('last_episode_id'):
                pending = episode_path(current['last_episode_id']).with_suffix('.operation.pending.json')
                if pending.exists() or pending.is_symlink():
                    raise ValueError('미확인 회차 실행 결과를 먼저 대조하세요.')
                if current.get('review_operator') == 'agent':
                    load_episode(current['last_episode_id'], current)
            _, video, digest, video_id = self._verified_pending_video(schedule_id, video_path)
            if schedule_sha256(self.get_schedule(schedule_id)) != expected_schedule_sha256:
                raise ValueError('검토 중 일정이 변경됐습니다. 현재 예약을 다시 확인하세요.')
            if expected_slot is not None and self.review_continuation_slot(current) != expected_slot:
                raise ValueError('예정 시각을 지났거나 대기 회차가 변경됐습니다. 확인 창을 다시 여세요.')
            fields = {
                'enabled': True, 'last_result': 'private_review_deferred',
                'review_continuation': {'continued_at': datetime.now().astimezone().isoformat(),
                    'note': note.strip(), 'without_acceptance': True,
                    'previous_result': current['last_result'], 'video_path': str(video),
                    'video_sha256': digest, 'youtube_id': video_id},
            }
            if not current.get('interval_anchor_at') and not current.get('first_run_at'):
                fields['interval_anchor_at'] = current['created_at']
            updated = self.update_schedule(schedule_id, fields)
            if updated is None:
                raise ValueError('일정이 사라져 다음 회차 예약을 저장하지 못했습니다.')
            return updated

    def revise_pending_script(self, schedule_id: str, script_data: dict, *,
                              expected_schedule_sha256: str, reviewed_script_sha256: str) -> Dict[str, Any]:
        """Explicitly retain/replace an unattached reviewed draft without reopening spending."""
        from shorts_maker.planner.models import ShortsScript
        from shorts_maker.services.operating_budget import episode_path, load_episode
        from shorts_maker.services.operating_status import schedule_sha256
        from shorts_maker.services.production_service import script_sha256
        from shorts_maker.services.script_store import save_script_copy
        from shorts_maker.services.scheduled_script_history import current_revision_copy, validated_revisions
        from shorts_maker.services.work_drafts import script_draft_key
        from shorts_maker.utils.config import settings

        db = None
        try:
            db = sqlite3.connect(self.filename.with_name(f'{self.filename.name}.lock.sqlite3'), timeout=0, isolation_level=None)
            db.execute('BEGIN EXCLUSIVE')
            schedule = self.get_schedule(schedule_id)
            if (not schedule or schedule_sha256(schedule) != expected_schedule_sha256
                    or schedule.get('last_result') != 'script_review_pending' or schedule.get('enabled')
                    or schedule.get('last_video_path') or schedule.get('last_youtube_id')):
                raise ValueError('변경되지 않은 각본 검토 대기 회차만 수정할 수 있습니다. 연결된 완성본은 유지합니다.')
            if schedule.get('last_episode_id'):
                path = episode_path(schedule['last_episode_id'])
                pending = path.with_suffix('.operation.pending.json')
                if pending.exists() or pending.is_symlink():
                    raise ValueError('이전 회차 실행 결과를 먼저 대조하세요.')
                if schedule.get('review_operator') == 'agent':
                    load_episode(schedule['last_episode_id'], schedule)
            current_revision_copy(schedule)
            old = ShortsScript.model_validate(schedule.get('last_script'))
            script = ShortsScript.model_validate(script_data)
            if reviewed_script_sha256 != script_draft_key(script):
                raise ValueError('현재 수정 각본을 먼저 확인하세요.')
            if not old.source_url or script.source_url != old.source_url:
                raise ValueError('같은 출처의 수정본만 저장하세요. 다른 소재는 새 작업으로 진행하세요.')
            replacement = script.model_dump(mode='json')
            original_hash = script_sha256(schedule['last_script'])
            replacement_hash = script_sha256(replacement)
            if original_hash == replacement_hash:
                return schedule
            self._require_no_pending_upload(original_hash)
            history = validated_revisions(schedule['last_script'], schedule.get('script_revisions', []))
            stored = save_script_copy(script, settings.output_dir / 'evaluation' / 'scheduled_script_revisions')
            previous_path = schedule.get('last_script_path')
            if not previous_path and schedule.get('last_episode_id'):
                original_path = episode_path(schedule['last_episode_id']).with_suffix('.script.json')
                previous_path = str(original_path) if original_path.is_file() else None
            updated = self.update_schedule(schedule_id, {
                'last_script': replacement,
                'last_script_path': str(stored.resolve()),
                'script_revisions': [*history, {
                    'script': schedule['last_script'], 'script_sha256': original_hash,
                    'script_path': previous_path,
                    'replacement_sha256': replacement_hash, 'review_receipt_sha256': reviewed_script_sha256,
                    'replaced_at': datetime.now().astimezone().isoformat(),
                }],
            })
            if updated is None:
                raise ValueError('일정이 사라져 수정본을 저장하지 못했습니다.')
            return updated
        except sqlite3.Error as error:
            raise ValueError('다른 회차 실행이 진행 중이거나 일정 잠금을 읽을 수 없습니다. 실행 상태를 확인하세요.') from error
        finally:
            if db:
                db.close()

    def pending_video_info(self, schedule_id: str, video_path: str) -> Dict[str, str]:
        """Preview an exact verified attachment without adopting it or changing the schedule."""
        _, video, video_hash, video_id = self._verified_pending_video(schedule_id, video_path)
        return {'video_path': str(video), 'video_sha256': video_hash, 'youtube_id': video_id}

    def attached_video_info(self, schedule_id: str, *, expected_schedule_sha256: str) -> Dict[str, str]:
        """Identify the current uploaded review before previewing its local bytes."""
        from shorts_maker.services.operating_status import schedule_sha256

        schedule = self.get_schedule(schedule_id)
        if (not schedule or schedule_sha256(schedule) != expected_schedule_sha256
                or schedule.get('last_result') not in {
                    'script_review_pending', 'private_review_accepted', 'private_review_deferred'}
                or not schedule.get('last_youtube_id')):
            raise ValueError('회차가 변경됐습니다. 현재 검토본을 다시 확인하세요.')
        video, video_hash, video_id = self._verified_review_media(schedule, schedule.get('last_video_path'))
        if self.get_schedule(schedule_id) != schedule:
            raise ValueError('파일 확인 중 회차가 변경됐습니다. 현재 검토본을 다시 확인하세요.')
        return {'video_path': str(video), 'video_sha256': video_hash, 'youtube_id': video_id}

    @staticmethod
    def _archived_run(schedule, run_count: int, expected_run_sha256: str) -> tuple[int, dict]:
        from shorts_maker.services.operating_status import schedule_sha256

        if (not schedule or type(run_count) is not int or type(schedule.get('run_count')) is not int
                or not 0 < run_count < schedule['run_count']):
            raise ValueError('보관된 지난 회차를 선택하세요.')
        matches = [(i, run) for i, run in enumerate(schedule.get('run_history', []))
                   if type(run.get('run_count')) is int and run['run_count'] == run_count]
        if len(matches) != 1 or schedule_sha256(matches[0][1]) != expected_run_sha256:
            raise ValueError('이전 회차 기록이 변경됐습니다. 실행 이력을 다시 열어 주세요.')
        return matches[0]

    @classmethod
    def _archived_review(cls, schedule, run_count: int, expected_run_sha256: str) -> tuple[int, dict]:
        index, run = cls._archived_run(schedule, run_count, expected_run_sha256)
        if (run.get('last_result') not in {'private_review_deferred', 'private_review_accepted'}
                or not all(isinstance(run.get(key), str) and run[key]
                           for key in ('last_video_path', 'last_video_sha256', 'last_youtube_id'))):
            raise ValueError('이전 회차에 연결된 완성본 기록을 확인할 수 없습니다.')
        if run['last_result'] == 'private_review_deferred':
            receipt = run.get('review_continuation')
            if (not isinstance(receipt, dict) or receipt.get('without_acceptance') is not True
                    or run.get('accepted_at')
                    or any(receipt.get(key) != run[field] for key, field in (
                        ('video_path', 'last_video_path'), ('video_sha256', 'last_video_sha256'),
                        ('youtube_id', 'last_youtube_id')))):
                raise ValueError('첨부된 검토본과 당시 채택 보류 기록이 일치하지 않습니다.')
        return index, run

    def archived_video_info(self, schedule_id: str, run_count: int, *, expected_run_sha256: str) -> Dict[str, str]:
        run = self.archived_review_record(schedule_id, run_count, expected_run_sha256=expected_run_sha256)
        video, video_hash, video_id = self._verified_review_media(run, run['last_video_path'])
        return {'video_path': str(video), 'video_sha256': video_hash, 'youtube_id': video_id}

    def archived_review_record(self, schedule_id: str, run_count: int, *, expected_run_sha256: str) -> dict:
        _, run = self._archived_review(self.get_schedule(schedule_id), run_count, expected_run_sha256)
        return run

    def archived_run_record(self, schedule_id: str, run_count: int, *, expected_run_sha256: str) -> dict:
        _, run = self._archived_run(self.get_schedule(schedule_id), run_count, expected_run_sha256)
        return run

    def accept_archived_video(self, schedule_id: str, run_count: int, *, expected_run_sha256: str) -> Dict[str, Any]:
        """Record owner acceptance on the retained run alone."""
        with self._review_transition_lock():
            _, run = self._archived_review(self.get_schedule(schedule_id), run_count, expected_run_sha256)
            if run['last_result'] != 'private_review_deferred':
                raise ValueError('채택 보류 상태인 이전 회차를 선택하세요.')
            self._verified_review_media(run, run['last_video_path'])
            current = self.get_schedule(schedule_id)
            index, run = self._archived_review(current, run_count, expected_run_sha256)
            history = list(current['run_history'])
            history[index] = {**run, 'last_result': 'private_review_accepted', 'accepted_at': datetime.now().isoformat()}
            if self.update_schedule(schedule_id, {'run_history': history}) is None:
                raise ValueError('일정이 사라졌습니다. 실행 이력을 다시 열어 주세요.')
            return history[index]

    def record_private_review_copy(self, schedule_id: str, video_path: str, *,
                                   expected_schedule_sha256: str | None = None,
                                   expected_video_info: dict[str, str] | None = None) -> Dict[str, Any]:
        """Attach a matching upload without claiming owner acceptance or re-enabling the next slot."""
        from shorts_maker.services.operating_status import schedule_sha256

        with self._review_transition_lock():
            schedule, video, video_hash, video_id = self._verified_pending_video(schedule_id, video_path)
            if (expected_schedule_sha256 is not None
                    and schedule_sha256(schedule) != expected_schedule_sha256):
                raise ValueError('회차가 변경됐습니다. 연결할 검토본을 다시 확인하세요.')
            info = {'video_path': str(video), 'video_sha256': video_hash, 'youtube_id': video_id}
            if expected_video_info is not None and info != expected_video_info:
                raise ValueError('영상 또는 업로드 기록이 변경됐습니다.')
            if self.get_schedule(schedule_id) != schedule:
                raise ValueError('파일 확인 중 회차가 변경됐습니다.')
            updated = self.update_schedule(schedule_id, {
                'last_video_path': info['video_path'], 'last_video_sha256': info['video_sha256'],
                'last_youtube_id': info['youtube_id'],
            })
            if updated is None:
                raise ValueError('일정이 사라져 업로드 기록을 연결하지 못했습니다.')
            return updated

    def _verified_pending_video(self, schedule_id: str, video_path: str, *, allow_deferred: bool = False) -> tuple:
        schedule = self.get_schedule(schedule_id)
        if schedule is None or not (
                (schedule.get('last_result') == 'script_review_pending' and not schedule.get('enabled'))
                or (allow_deferred and schedule.get('last_result') == 'private_review_deferred')):
            raise ValueError("검토 대기 중인 각본 일정이 없습니다.")
        return (schedule, *self._verified_review_media(schedule, video_path))

    @staticmethod
    def _verified_review_media(schedule: dict, video_path: str) -> tuple[Path, str, str]:
        if schedule.get('last_episode_id'):
            from shorts_maker.services.operating_budget import episode_path
            pending = episode_path(schedule['last_episode_id']).with_suffix('.operation.pending.json')
            if pending.exists() or pending.is_symlink():
                raise ValueError('회차 실행 결과를 먼저 대조하세요. 미확인 실행 중에는 영상을 연결·채택할 수 없습니다.')
        return ScheduleManager._verified_uploaded_file(schedule, video_path)

    @staticmethod
    def _verified_uploaded_file(schedule: dict, video_path: str) -> tuple[Path, str, str]:
        """Verify output evidence, independently of the caller's episode operation guard."""
        from shorts_maker.services.production_service import script_sha256
        from shorts_maker.services.upload_evidence import has_unresolved_upload_claim
        from shorts_maker.utils.config import settings

        if not isinstance(video_path, str) or not video_path:
            raise ValueError("완성 영상 경로가 필요합니다.")
        try:
            video = Path(video_path).resolve()
            if (video.suffix.lower() != '.mp4' or not video.is_file()
                    or not video.is_relative_to(settings.output_dir.resolve())):
                raise ValueError("출력 폴더의 완성 MP4를 선택하세요.")
            report_path = video.with_suffix('.production.json').resolve()
            if not report_path.is_relative_to(settings.output_dir.resolve()):
                raise ValueError('출력 폴더의 제작 기록이 필요합니다.')
            report = json.loads(report_path.read_text(encoding='utf-8'))
            with video.open('rb') as stream:
                video_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
        except (OSError, TypeError, UnicodeError, ValueError) as error:
            raise ValueError("영상과 제작 기록을 확인할 수 없습니다.") from error
        if (not isinstance(report, dict) or not isinstance(report.get('video_path'), str)
                or Path(report['video_path']).resolve() != video
                or not isinstance(schedule.get('last_script'), dict)
                or report.get('source_url') != schedule['last_script'].get('source_url')
                or report.get('script_sha256') != script_sha256(schedule['last_script'])
                or report.get('quality_passed') is not True
                or report.get('video_sha256') != video_sha256):
            raise ValueError("저장된 각본·출처·품질·영상 해시가 제작 기록과 일치하지 않습니다.")
        if has_unresolved_upload_claim(video, report, video_sha256):
            raise ValueError('업로드 결과를 먼저 대조하세요.')
        video_id = report.get('youtube_id')
        upload = report.get('youtube_upload_request')
        if (not isinstance(video_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{6,64}', video_id)
                or not isinstance(upload, dict) or not isinstance(upload.get('status'), dict)
                or upload['status'].get('privacyStatus') != 'private'
                or not isinstance(report.get('uploaded_at_utc'), str)
                or not report['uploaded_at_utc']):
            raise ValueError("확인된 YouTube 비공개 업로드 기록이 필요합니다.")
        if schedule.get('last_youtube_id') and (
                schedule.get('last_video_path') != str(video)
                or schedule.get('last_video_sha256') != video_sha256
                or schedule['last_youtube_id'] != video_id):
            raise ValueError("이미 연결된 비공개 검토본의 경로·영상 해시·YouTube ID와 일치해야 합니다.")
        if not schedule.get('last_youtube_id') and 'youtube_veo_cut_review' in report:
            from shorts_maker.services.episode_cut_review import check_upload_review_binding

            check_upload_review_binding(report['youtube_veo_cut_review'], report, schedule.get('last_episode_id'),
                                        youtube_id=video_id)
        elif (not schedule.get('last_youtube_id') and schedule.get('review_operator') == 'agent'
                and schedule.get('last_episode_id') and (report.get('veo_story_episode_id')
                    or schedule.get('veo_story_episode_id') == schedule['last_episode_id']
                    or schedule['last_script'].get('generation_mode') in {'hybrid', 'video'})):
            from shorts_maker.planner.models import ShortsScript
            from shorts_maker.services.episode_cut_review import requires_cut_review, verify_cut_review

            script = ShortsScript.model_validate(schedule['last_script'])
            if report.get('veo_story_episode_id') or requires_cut_review(schedule, script):
                verify_cut_review(schedule, script, report)
        return video, video_sha256, video_id

    def get_execution_history(self) -> List[Dict[str, Any]]:
        """Return retained attempts and the current review state, newest first."""
        from shorts_maker.services.operating_status import schedule_sha256

        history = []
        for schedule in self.load_schedules():
            runs = []
            for run in schedule.get('run_history', []):
                entry = dict(run)
                if (run.get('last_result') in {'private_review_deferred', 'private_review_accepted'}
                        and run.get('last_youtube_id') and run.get('last_video_path')):
                    entry['archived_review_sha256'] = schedule_sha256(run)
                elif schedule.get('review_operator') == 'agent' and run.get('last_episode_id'):
                    entry['archived_reservation_sha256'] = schedule_sha256(run)
                runs.append(entry)
            if schedule.get('last_run'):
                runs.append({key: schedule[key] for key in _RUN_FIELDS if key in schedule})
            history.extend({**run, 'schedule_id': schedule['id'], 'name': schedule['name']}
                           for run in runs)
        return sorted(history, key=lambda run: run.get('last_run', ''), reverse=True)

    def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        """
        특정 스케줄 조회

        Args:
            schedule_id: 조회할 스케줄 ID

        Returns:
            스케줄 딕셔너리 또는 None
        """
        schedules = self.load_schedules()
        for schedule in schedules:
            if schedule['id'] == schedule_id:
                return schedule
        return None

    def _register_job(self, schedule: Dict[str, Any]):
        """APScheduler에 작업 등록"""
        if not self._scheduler or not self._owns_enabled_clock_job(schedule):
            return

        try:
            hour, minute = map(int, schedule['time'].split(':'))
            frequency = schedule.get('frequency', 'Daily')

            if frequency in INTERVAL_WEEKS:
                first_run = self._interval_start(schedule)
                trigger, trigger_kwargs = 'interval', {'weeks': INTERVAL_WEEKS[frequency], 'start_date': first_run}
            else:
                trigger, trigger_kwargs = 'cron', {'hour': hour, 'minute': minute}
            if frequency.startswith('Weekly'):
                # Weekly (Mon), Weekly (Fri) 등에서 요일 추출
                day_map = {
                    'Mon': 0, 'Tue': 1, 'Wed': 2, 'Thu': 3,
                    'Fri': 4, 'Sat': 5, 'Sun': 6
                }
                for day_name, day_num in day_map.items():
                    if day_name in frequency:
                        trigger_kwargs['day_of_week'] = day_num
                        break

            self._scheduler.add_job(
                self._execute_pipeline,
                trigger,
                id=schedule['id'],
                args=[schedule],
                replace_existing=True,
                **trigger_kwargs
            )

            self.logger.info(f"Registered job: {schedule['name']} at {schedule['time']}")

        except Exception as e:
            self.logger.error(f"Failed to register job {schedule['id']}: {e}")
            raise

    def _unregister_job(self, schedule_id: str):
        """APScheduler에서 작업 제거"""
        if not self._scheduler:
            return

        try:
            self._scheduler.remove_job(schedule_id)
            self.logger.info(f"Unregistered job: {schedule_id}")
        except Exception as e:
            self.logger.debug(f"Job {schedule_id} not found for removal: {e}")

    async def _execute_pipeline(self, schedule: Dict[str, Any], *, operator: bool = False):
        """스케줄된 파이프라인 실행"""
        # The saved schedule must be re-read after both in-process and cross-process waiting.
        async with self._production_lock:
            lock_path = self.filename.with_name(f"{self.filename.name}.lock.sqlite3")
            connection = sqlite3.connect(lock_path, timeout=0, isolation_level=None)
            locked = False
            try:
                while not locked:
                    try:
                        connection.execute("BEGIN EXCLUSIVE")
                        locked = True
                    except sqlite3.OperationalError as error:
                        if error.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                            raise
                        await asyncio.sleep(0.1)
                await self._execute_pipeline_serial(schedule, operator=operator)
            finally:
                connection.close()

    async def _execute_pipeline_serial(self, schedule: Dict[str, Any], *, operator: bool = False):
        schedule = self.get_schedule(schedule['id'])
        if schedule is None:
            return
        if not operator:
            if not self._owns_enabled_clock_job(schedule):
                return
            if self.queue_only:
                slot = self._due_slot(schedule)
                if slot is None:
                    return
                now = datetime.now().isoformat()
                self.update_schedule(schedule['id'], {
                    'last_run': now, 'queued_at': now, 'run_count': schedule.get('run_count', 0) + 1,
                    'last_result': 'operator_pending', 'enabled': False, **slot,
                })
                return

        # The clock above needs only the schedule store, even while production code is changing.
        from shorts_maker.planner.script_planner import ScriptPlanner
        from shorts_maker.services.operating_budget import episode_new_visual_plan
        from shorts_maker.services.production_service import ProductionService
        from shorts_maker.services.google_budget import budget_status as google_budget_status
        from shorts_maker.services.openai_budget import budget_status as openai_budget_status
        from shorts_maker.services.operating_status import episode_source_url, rejected_episode_source_urls
        from shorts_maker.utils.bgm_manager import BGMManager
        from shorts_maker.utils.config import settings

        if operator:
            if (schedule.get('enabled') or schedule.get('review_operator') != 'agent'
                    or schedule.get('last_result') != 'operator_pending'
                    or not schedule.get('last_episode_id')
                    or os.getenv('SHORTSMAKER_EPISODE_ID') != schedule['last_episode_id']):
                raise ValueError('저장된 에이전트 회차와 제작 대기가 일치하지 않습니다.')
            article_url = self.pending_planning_source(schedule)
            if settings.paid_production_enabled:
                from shorts_maker.uploader.youtube_uploader import YouTubeAuthRequired, YouTubeUploader
                try:
                    await asyncio.to_thread(YouTubeUploader().get_authenticated_service, interactive=False)
                except Exception as error:
                    if (not isinstance(error, YouTubeAuthRequired)
                            or error.code not in {'auth_required', 'refresh_rejected'}):
                        raise RuntimeError(
                            'YOUTUBE_AUTH_CHECK_UNAVAILABLE: 저장된 YouTube 업로드 인증을 확인하지 못했습니다. '
                            '연결이나 다른 인증 작업 상태를 확인한 뒤 같은 회차에서 다시 확인하세요.'
                        ) from None
                    self.update_schedule(schedule['id'], {'planning_auth_required': True})
                    raise YouTubeAuthRequired(
                        'YOUTUBE_AUTH_REQUIRED: 유료 기획 전에 YouTube 업로드 계정을 다시 연결하세요. '
                        '기존 auth-only 절차 후 같은 회차를 재개할 수 있습니다.'
                    ) from None
                if schedule.get('planning_auth_required'):
                    self.update_schedule(schedule['id'], {'planning_auth_required': False})
        if schedule.get('last_result') == 'script_review_pending':
            self.update_schedule(schedule['id'], {'enabled': False})
            return
        self.logger.info(f"=== Executing scheduled pipeline: {schedule['name']} ===")
        run_count = schedule.get('run_count', 0) + (0 if operator else 1)

        try:
            # A fixed article URL is one story; use topic discovery for a repeating source.
            if not operator:
                article_url = schedule.get('direct_url')
            prior_article_run = article_url and any(
                other.get('id') != schedule['id']
                and (other.get('last_rendered_url') == article_url
                     or other.get('last_planned_url') == article_url
                     or (other.get('direct_url') == article_url
                         and not other.get('last_rendered_url')
                         and other.get('last_result') == 'success'))
                for other in self.load_schedules()
            )
            if (article_url and (prior_article_run
                    or schedule.get('last_rendered_url') == article_url
                    or schedule.get('last_planned_url') == article_url
                    or (not schedule.get('last_rendered_url')
                        and schedule.get('last_result') == 'success'))):
                self.update_schedule(schedule['id'], {
                    'last_run': datetime.now().isoformat(),
                    'run_count': run_count,
                    'last_result': 'duplicate_url',
                    'last_planned_url': article_url,
                    'enabled': False,
                })
                return
            if not settings.paid_production_enabled:
                self.update_schedule(schedule['id'], {
                    'last_run': datetime.now().isoformat(),
                    'run_count': run_count,
                    'last_result': 'paid_production_disabled',
                    'enabled': False,
                })
                self.logger.warning("Scheduled pipeline paused: paid production disabled")
                return
            google_room = None
            for status, remaining, reason in (
                (google_budget_status, 'remaining_krw', 'google_budget_exceeded'),
                (openai_budget_status, 'remaining_usd', 'openai_budget_exceeded'),
            ):
                try:
                    snapshot = status()
                    if snapshot.get('enabled') and snapshot.get(remaining, 0) > 0:
                        if remaining == 'remaining_krw':
                            google_room = snapshot[remaining]
                        continue
                except (RuntimeError, ValueError, OSError):
                    pass
                self.update_schedule(schedule['id'], {
                    'last_run': datetime.now().isoformat(),
                    'run_count': run_count,
                    'last_result': reason,
                    'enabled': False,
                })
                self.logger.warning("Scheduled pipeline paused: %s", reason)
                return
            if not operator and not BGMManager().has_documented_track():
                self.update_schedule(schedule['id'], {
                    'last_run': datetime.now().isoformat(),
                    'run_count': run_count,
                    'last_result': 'music_missing',
                    'enabled': False,
                })
                self.logger.warning("Scheduled pipeline paused: documented BGM missing")
                return

            mode = schedule.get('mode', 'image')
            preferred_max_scenes = None
            if operator:
                _, max_fitting = episode_new_visual_plan(
                    mode, range(ScriptPlanner.MIN_SCENES, ScriptPlanner.MAX_SCENES + 1), google_room,
                    usd_krw_rate=settings.google_usd_krw_rate, visual_cap=settings.max_visual_cost_usd,
                )
                preferred_max_scenes = max_fitting or ScriptPlanner.MIN_SCENES
            rejected_sources = rejected_episode_source_urls(schedule) if operator else ()
            # The operator child only returns a script. The later edit checks its own audio choices.
            service = ProductionService(mode=mode, editor_options={'bgm_volume': 0.0} if operator else None,
                                        preferred_max_scenes=preferred_max_scenes,
                                        excluded_rss_urls=rejected_sources)

            # Persist the pause before the first paid call; a killed process cannot save a final result.
            started = {
                'last_run': datetime.now().isoformat(),
                'run_count': run_count,
                'last_result': 'run_in_progress',
                'enabled': False,
            }
            if operator and schedule.get('planning_source_unavailable'):
                started['planning_source_unavailable'] = False
            self.update_schedule(schedule['id'], started)

            result = await service.full_pipeline(
                topic=schedule.get('topic'),
                direct_url=article_url,
                auto_upload=schedule.get('auto_upload', False)
            )

            if getattr(result, 'review_pending', False):
                if episode_source_url(schedule) and result.script.source_url != article_url:
                    raise ValueError(f'{_PLANNING_UNVERIFIED}: 결과 대본과 이번 회차에 지정한 출처가 다릅니다.')
                self.update_schedule(schedule['id'], {
                    'last_run': datetime.now().isoformat(),
                    'run_count': run_count,
                    'last_result': 'script_review_pending',
                    'last_planned_url': article_url or result.script.source_url,
                    'last_script': result.script.model_dump(),
                    'enabled': False,
                    **({'veo_story_episode_id': schedule['last_episode_id']}
                       if operator and mode in {'video', 'hybrid'} else {}),
                })
                self.logger.info("Scheduled script awaits visual review: %s", result.script.title)
                return

            billing_disabled = "BILLING_DISABLED" in (result.error or "")
            music_missing = "사용 권한이 기록된 BGM이 없습니다" in (result.error or "")
            provider_limited = not result.success and bool(_PROVIDER_LIMIT.search(result.error or ""))
            veo_unverified = not result.success and _VEO_RESULT_UNVERIFIED in (result.error or "")
            google_budget_exceeded = not result.success and _GOOGLE_BUDGET_EXCEEDED in (result.error or "")
            openai_budget_exceeded = not result.success and _OPENAI_BUDGET_EXCEEDED in (result.error or "")
            visual_cost_cap_exceeded = not result.success and _VISUAL_COST_CAP_EXCEEDED in (result.error or "")
            music_selection_required = not result.success and _BGM_SELECTION_REQUIRED in (result.error or "")
            analysis_unverified = not result.success and _ARTICLE_ANALYSIS_UNVERIFIED in (result.error or "")
            scoring_unverified = not result.success and _TOPIC_SCORING_UNVERIFIED in (result.error or "")
            planning_unverified = not result.success and _PLANNING_UNVERIFIED in (result.error or "")
            # These exact outcomes occur before the paid topic-scoring request.
            pre_scoring_stop = not article_url and not result.success and not result.video_path
            source_unavailable = pre_scoring_stop and (result.error or '').startswith(
                'PLANNING_UNVERIFIED: RSS_SOURCE_UNVERIFIED:')
            no_eligible_source = pre_scoring_stop and (result.error or '').startswith(
                'PLANNING_UNVERIFIED: RSS_NO_ELIGIBLE_SOURCE:')
            # A directly selected article can stop at extraction, before its first model call.
            article_unavailable = (article_url and article_url == episode_source_url(schedule)
                and not result.success and not result.video_path
                and (result.error or '').startswith('PLANNING_UNVERIFIED: ARTICLE_SOURCE_UNAVAILABLE:'))
            if operator and (source_unavailable or no_eligible_source or article_unavailable):
                source_stop = ('article_unreadable' if article_unavailable else
                               'no_eligible_source' if no_eligible_source else True)
                self.update_schedule(schedule['id'], {
                    'last_result': 'operator_pending',
                    'planning_source_unavailable': source_stop,
                })
                self.logger.warning("No usable source before model planning; waiting for the same episode's source.")
                return
            # A confirmed Veo rejection at source analysis or script review allows a new lead.
            if (operator and article_url and article_url == episode_source_url(schedule) and not result.success
                    and not result.video_path and (result.error or '').startswith('PLANNING_UNVERIFIED: VEO_STORY_UNSUITABLE:')):
                self.update_schedule(schedule['id'], {
                    'last_result': 'operator_pending',
                    'episode_source_rejections': {'episode_id': schedule['last_episode_id'],
                                                  'urls': [*rejected_sources, article_url]},
                })
                self.logger.info('The chosen source did not support a Veo story; waiting for another source.')
                return
            rendered_failed = not result.success and bool(result.video_path)
            # Other failures pause before another scheduled paid round.
            # 공급자 제한 뒤의 다음 일정이 계획·내레이션 비용을 다시 쓰지 않도록 멈춘다.
            last_result = 'success' if result.success else 'failed'
            if billing_disabled:
                last_result = 'billing_disabled'
            elif music_missing:
                last_result = 'music_missing'
            elif provider_limited:
                last_result = 'provider_limit'
            elif veo_unverified:
                last_result = 'veo_result_unverified'
            elif google_budget_exceeded:
                last_result = 'google_budget_exceeded'
            elif openai_budget_exceeded:
                last_result = 'openai_budget_exceeded'
            elif _OPENAI_MODEL_RETIRED in (result.error or ''):
                last_result = 'model_migration_required'
            elif visual_cost_cap_exceeded:
                last_result = 'visual_cost_cap_exceeded'
            elif music_selection_required:
                last_result = 'music_selection_required'
            elif analysis_unverified:
                last_result = 'analysis_failed'
            elif scoring_unverified:
                last_result = 'scoring_failed'
            elif source_unavailable:
                last_result = 'source_unavailable'
            elif planning_unverified:
                last_result = 'planning_failed'
            elif rendered_failed:
                last_result = 'rendered_failed'
            updates = {
                'last_run': datetime.now().isoformat(),
                'run_count': run_count,
                'last_result': last_result,
                'enabled': source_unavailable or (
                    not result.success and result.error == "스크립트 생성 실패" and not result.video_path),
            }
            if result.video_path:
                updates['last_video_path'] = str(result.video_path)
                updates['last_youtube_id'] = (getattr(result, 'youtube_id', None)
                                              if result.success and schedule.get('auto_upload') else None)
            if schedule.get('direct_url') and (result.success or result.video_path):
                updates['last_rendered_url'] = schedule['direct_url']
                updates['enabled'] = False
            self.update_schedule(schedule['id'], updates)

            if result.success:
                self.logger.info(f"Scheduled pipeline completed: {result.video_path}")
            else:
                self.logger.error(f"Scheduled pipeline failed: {result.error}; video_path={result.video_path}")

        except Exception as e:
            self.logger.error(f"Scheduled pipeline error: {e}")
            updates = {
                'last_run': datetime.now().isoformat(),
                'run_count': run_count,
                'last_result': 'error_paused',
                'enabled': False,
            }
            if _PROVIDER_LIMIT.search(str(e)):
                updates['last_result'] = 'provider_limit'
            elif _VEO_RESULT_UNVERIFIED in str(e):
                updates['last_result'] = 'veo_result_unverified'
            elif _GOOGLE_BUDGET_EXCEEDED in str(e):
                updates['last_result'] = 'google_budget_exceeded'
            elif _OPENAI_BUDGET_EXCEEDED in str(e):
                updates['last_result'] = 'openai_budget_exceeded'
            elif _OPENAI_MODEL_RETIRED in str(e):
                updates['last_result'] = 'model_migration_required'
            elif _VISUAL_COST_CAP_EXCEEDED in str(e):
                updates['last_result'] = 'visual_cost_cap_exceeded'
            elif _BGM_SELECTION_REQUIRED in str(e):
                updates['last_result'] = 'music_selection_required'
            elif _ARTICLE_ANALYSIS_UNVERIFIED in str(e):
                updates['last_result'] = 'analysis_failed'
            elif _TOPIC_SCORING_UNVERIFIED in str(e):
                updates['last_result'] = 'scoring_failed'
            elif _PLANNING_UNVERIFIED in str(e):
                updates['last_result'] = 'planning_failed'
            self.update_schedule(schedule['id'], updates)

    def get_next_run_times(self) -> List[Dict[str, Any]]:
        """
        다음 실행 시간 목록 조회

        Returns:
            스케줄 ID와 다음 실행 시간 리스트
        """
        if not self._scheduler:
            return []

        result = []
        for job in self._scheduler.get_jobs():
            result.append({
                'id': job.id,
                'next_run': job.next_run_time.isoformat() if job.next_run_time else None
            })
        return result
