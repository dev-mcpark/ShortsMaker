"""
ProductionService - 비디오 프로덕션 워크플로우를 추상화하는 서비스 레이어.

GUI와 비즈니스 로직을 분리하여 유지보수성과 테스트 용이성을 높입니다.
"""
import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Callable, Tuple
from dataclasses import dataclass, field
from enum import Enum
from PIL import Image
from shorts_maker.utils.media_validation import is_playable_video

from shorts_maker.planner.script_planner import ScriptPlanner, ShortsScript
from shorts_maker.planner.models import ScriptGenerationContext
from shorts_maker.generator.video_generator import VIDEO_PROMPT_VERSION, VideoGenerator
from shorts_maker.editor.video_editor import VideoEditor
from shorts_maker.uploader.youtube_uploader import YouTubeAuthRequired, YouTubeUploader
from shorts_maker.utils.logger import get_logger
from shorts_maker.utils.bgm_manager import BGMManager
from shorts_maker.utils.character_overlay import CharacterOverlayConfig
from shorts_maker.utils.config import settings
from shorts_maker.utils.source_manager import SourceManager
from shorts_maker.editor.quality_check import check_video_quality
from shorts_maker.services.visual_cost import estimated_scene_cost, minimum_planning_visuals, scene_mode
from shorts_maker.services.openai_models import ModelMigrationRequired, require_production_models_active
from shorts_maker.services.visual_review import verified_first_frame
from shorts_maker.services.raw_review import (
    begin_raw_request, complete_raw_request, retained_raw_request, verified_raw_clip,
)
from shorts_maker.services.google_budget import check_google_budget
from shorts_maker.services.upload_evidence import has_unresolved_upload_claim


def _required_source_urls(source_url: str | None, supporting: list[str] | tuple[str, ...] = ()) -> list[str]:
    if (source_url is not None and not isinstance(source_url, str)
            or not isinstance(supporting, (list, tuple))):
        raise ValueError("출처 URL 형식이 올바르지 않습니다.")
    urls = [url for url in (source_url, *supporting) if url]
    if any(not isinstance(url, str) or not SourceManager.is_allowed_url(url) for url in urls):
        raise ValueError("출처 URL 형식이 올바르지 않습니다.")
    return list(dict.fromkeys(urls))


def _has_source_credit(description: str, url: str) -> bool:
    return url in {
        match.rstrip(".,;!?)]}")
        for match in re.findall(r'''https?://[^\s<>"']+''', description)
    }


def source_credited_description(description: str, source_url: str | None,
                                supporting_source_urls: list[str] | tuple[str, ...] = ()) -> str:
    for url in _required_source_urls(source_url, supporting_source_urls):
        if not _has_source_credit(description, url):
            description = f"{description.rstrip()}\n\n출처: {url}".strip()
    return description


def script_sha256(script: dict) -> str:
    return hashlib.sha256(json.dumps(
        script, sort_keys=True, ensure_ascii=False,
    ).encode('utf-8')).hexdigest()


class ProductionPhase(Enum):
    """프로덕션 단계 열거형"""
    IDLE = "idle"
    PLANNING = "planning"
    GENERATING = "generating"
    EDITING = "editing"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class SceneProgress:
    """개별 씬의 진행 상황"""
    scene_number: int
    status: str = "pending"  # pending, processing, completed, failed
    thumbnail_path: Optional[str] = None
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    error: Optional[str] = None

    @property
    def elapsed_seconds(self) -> float:
        if self.start_time is None:
            return 0.0
        end = self.end_time if self.end_time else time.time()
        return end - self.start_time


@dataclass
class ProductionProgress:
    """프로덕션 진행 상황을 추적하는 데이터 클래스"""
    phase: ProductionPhase = ProductionPhase.IDLE
    progress_percent: float = 0.0
    message: str = ""
    error: Optional[str] = None

    # 세부 진행 정보
    total_scenes: int = 0
    completed_scenes: int = 0
    current_scene: int = 0
    scene_progresses: List[SceneProgress] = field(default_factory=list)

    # 시간 추적
    phase_start_time: Optional[float] = None
    estimated_total_seconds: float = 0.0

    @property
    def elapsed_seconds(self) -> float:
        if self.phase_start_time is None:
            return 0.0
        return time.time() - self.phase_start_time

    @property
    def remaining_seconds(self) -> float:
        if self.estimated_total_seconds <= 0 or self.progress_percent <= 0:
            return 0.0
        elapsed = self.elapsed_seconds
        if elapsed <= 0:
            return self.estimated_total_seconds
        # 현재 진행률 기반 예상
        estimated_total = elapsed / (self.progress_percent / 100)
        return max(0, estimated_total - elapsed)


@dataclass
class ProductionResult:
    """A planned script may succeed with review_pending and no video path."""
    success: bool
    video_path: Optional[str] = None
    youtube_id: Optional[str] = None
    error: Optional[str] = None
    clips: List[str] = field(default_factory=list)
    script: Optional[ShortsScript] = None
    ready_for_upload: bool = False
    estimated_visual_cost_usd: float = 0.0
    generated_scenes: int = 0
    reused_scenes: int = 0
    report_path: Optional[str] = None
    review_pending: bool = False
    script_context: Optional[ScriptGenerationContext] = field(default=None, repr=False)
    narration_manifest_path: Optional[str] = None
    video_sha256: Optional[str] = None


class ProductionService:
    """
    비디오 프로덕션 워크플로우를 관리하는 서비스 클래스.

    이 클래스는 스크립트 생성, 비주얼 생성, 비디오 편집, YouTube 업로드의
    전체 프로덕션 파이프라인을 조율합니다.
    """

    # 단계별 예상 소요 시간 (초) - 모드에 따라 다름
    ESTIMATED_TIMES = {
        "image": {
            "planning": 30,
            "generating_per_scene": 15,
            "editing_per_scene": 20,
            "uploading": 60
        },
        "hybrid": {
            "planning": 30,
            "generating_per_scene": 35,
            "editing_per_scene": 20,
            "uploading": 60,
        },
        "video": {
            "planning": 30,
            "generating_per_scene": 120,  # Veo는 훨씬 오래 걸림
            "editing_per_scene": 25,
            "uploading": 60
        }
    }

    PAID_WORK_DISABLED = (
        "유료 제작 호출이 꺼져 있습니다. 이번 라운드 예산과 제공자 사용량을 "
        "확인한 뒤 PAID_PRODUCTION_ENABLED=true로 설정하세요."
    )

    def __init__(self, mode: str = "image", parallel_clips: bool = False,
                 character_overlay_config: Optional[CharacterOverlayConfig] = None,
                 editor_options: Optional[Dict[str, Any]] = None,
                 max_veo_attempts: int = 1, preferred_max_scenes: int | None = None,
                 excluded_rss_urls: tuple[str, ...] = ()):
        """
        ProductionService 초기화

        Args:
            mode: 'hybrid', 'image' 또는 'video'
            parallel_clips: True면 이미지 모드에서 병렬 처리
            character_overlay_config: 캐릭터 오버레이 설정 (None이면 기본값 사용)
        """
        self.logger = get_logger(__name__)
        self.mode = mode
        self.parallel_clips = parallel_clips
        self.character_overlay_config = character_overlay_config
        self.editor_options = editor_options or {}
        if max_veo_attempts < 1:
            raise ValueError("max_veo_attempts는 1 이상이어야 합니다.")
        self.max_veo_attempts = max_veo_attempts
        self._preferred_max_scenes = preferred_max_scenes
        self._excluded_rss_urls = excluded_rss_urls
        self._progress = ProductionProgress()
        self._cancelled = False

        # 서비스 인스턴스 (지연 초기화)
        self._planner: Optional[ScriptPlanner] = None
        self._generator: Optional[VideoGenerator] = None
        self._editor: Optional[VideoEditor] = None
        self._uploader: Optional[YouTubeUploader] = None

        # 진행 콜백 (GUI 업데이트용)
        self._progress_callback: Optional[Callable[[ProductionProgress], None]] = None

    def set_progress_callback(self, callback: Callable[[ProductionProgress], None]):
        """진행 상황 콜백 설정"""
        self._progress_callback = callback

    def cancel(self):
        """파이프라인 취소 요청"""
        self._cancelled = True
        self.logger.warning("⚠️ Pipeline cancellation requested")

    def is_cancelled(self) -> bool:
        """취소 여부 확인"""
        return self._cancelled

    @property
    def progress(self) -> ProductionProgress:
        """현재 진행 상황 반환"""
        return self._progress

    def _notify_progress(self):
        """진행 콜백 호출"""
        if self._progress_callback:
            try:
                self._progress_callback(self._progress)
            except Exception as e:
                self.logger.warning(f"Progress callback error: {e}")

    def _update_progress(self, phase: ProductionPhase, percent: float, message: str):
        """진행 상황 업데이트"""
        self._progress.phase = phase
        self._progress.progress_percent = percent
        self._progress.message = message
        self.logger.info(f"[{phase.value}] {percent:.0f}% - {message}")
        self._notify_progress()

    async def prepare_narration(self, script: ShortsScript, *, request_budget_usd: float) -> str:
        """Prepare retained speech independently of visuals, music and editing."""
        from shorts_maker.services.narration_preparation import prepare_script_narration

        self._update_progress(ProductionPhase.GENERATING, 0, '내레이션 준비 중 · 현재 요청이 끝난 뒤 중지할 수 있습니다.')
        manifest = await prepare_script_narration(
            script, self.editor_options.get('tts_voice', 'alloy'), request_budget_usd,
            cancelled=self.is_cancelled)
        self._update_progress(ProductionPhase.GENERATING, 100, '내레이션 보관 완료 · 연결 후 들어보세요.')
        return manifest

    def _init_scene_progresses(self, script: ShortsScript):
        """씬별 진행 상황 초기화"""
        self._progress.total_scenes = len(script.scenes)
        self._progress.completed_scenes = 0
        self._progress.current_scene = 0
        self._progress.scene_progresses = [
            SceneProgress(scene_number=scene.scene_number) for scene in script.scenes
        ]

    def _update_scene_progress(self, scene_idx: int, status: str,
                                thumbnail_path: Optional[str] = None,
                                error: Optional[str] = None):
        """특정 씬의 진행 상황 업데이트"""
        if 0 <= scene_idx < len(self._progress.scene_progresses):
            sp = self._progress.scene_progresses[scene_idx]
            sp.status = status

            if status == "processing" and sp.start_time is None:
                sp.start_time = time.time()
            elif status in ["completed", "failed"]:
                sp.end_time = time.time()

            if thumbnail_path:
                sp.thumbnail_path = thumbnail_path
            if error:
                sp.error = error

            if status == "completed":
                self._progress.completed_scenes += 1

            self._progress.current_scene = scene_idx + 1
            self._notify_progress()

    def _start_phase(self, phase: ProductionPhase, num_scenes: int = 5):
        """단계 시작 - 시간 추적 및 예상 시간 계산"""
        self._progress.phase = phase
        self._progress.progress_percent = 0
        self._progress.phase_start_time = time.time()

        times = self.ESTIMATED_TIMES.get(self.mode, self.ESTIMATED_TIMES["image"])

        if phase == ProductionPhase.PLANNING:
            self._progress.estimated_total_seconds = times["planning"]
        elif phase == ProductionPhase.GENERATING:
            per_scene = times["generating_per_scene"]
            if self.parallel_clips and self.mode == "image":
                # 병렬 처리 시 약 1/3 시간
                self._progress.estimated_total_seconds = per_scene * num_scenes / 3
            else:
                self._progress.estimated_total_seconds = per_scene * num_scenes
        elif phase == ProductionPhase.EDITING:
            self._progress.estimated_total_seconds = times["editing_per_scene"] * num_scenes
        elif phase == ProductionPhase.UPLOADING:
            self._progress.estimated_total_seconds = times["uploading"]

        self._notify_progress()

    def _get_planner(self) -> ScriptPlanner:
        """ScriptPlanner 인스턴스 반환 (지연 초기화)"""
        if self._planner is None:
            self._planner = ScriptPlanner(generation_mode=self.mode)
            self._planner.preferred_max_scenes = self._preferred_max_scenes
            self._planner.excluded_rss_urls = self._excluded_rss_urls
        return self._planner

    def _get_generator(self) -> VideoGenerator:
        """VideoGenerator 인스턴스 반환 (지연 초기화)"""
        if self._generator is None:
            self._generator = VideoGenerator(
                mode=self.mode,
                character_overlay_config=self.character_overlay_config,
                max_veo_attempts=self.max_veo_attempts,
            )
        return self._generator

    def _get_editor(self) -> VideoEditor:
        """VideoEditor 인스턴스 반환 (지연 초기화)"""
        if self._editor is None:
            self._editor = VideoEditor(**self.editor_options)
        return self._editor

    def _get_uploader(self) -> YouTubeUploader:
        """YouTubeUploader 인스턴스 반환 (지연 초기화)"""
        if self._uploader is None:
            self._uploader = YouTubeUploader()
        return self._uploader

    def _failed_result(
        self, error: str, clips: Optional[List[str]] = None,
        video_path: Optional[str] = None,
    ) -> ProductionResult:
        if "BILLING_DISABLED" in error:
            error = "BILLING_DISABLED: Google Cloud 프로젝트의 결제 계정을 활성화하고 예산을 확인하세요."
        self._progress.error = error
        self._update_progress(ProductionPhase.FAILED, 0, f"오류: {error}")
        return ProductionResult(success=False, video_path=video_path, clips=clips or [], error=error)

    def _scene_cache_dir(self, scene, mode: str, first_frame_sha256: str | None = None,
                         *, model_id: str | None = None, duration_seconds: int | None = None) -> Path:
        overlay = (self.character_overlay_config or CharacterOverlayConfig()).to_dict()
        for key in ("character_image", "character_video"):
            path = overlay.get(key)
            if path and Path(path).is_file():
                stat = Path(path).stat()
                overlay[f"{key}_version"] = (stat.st_size, stat.st_mtime_ns)
        identity_data = {
            "visual_description": scene.visual_description,
            "motion_instruction": scene.motion_instruction if mode == "video" else None,
            "mode": mode,
            "model": model_id or (self.video_spec()[0] if mode == "video" else settings.image_model_id),
            "format": "720p-silent" if mode == "video" else "1K-vertical",
            "duration": (duration_seconds if duration_seconds is not None else
                         self.video_spec()[1]) if mode == "video" else None,
            "overlay": overlay,
        }
        if mode == "video":
            identity_data["prompt_version"] = VIDEO_PROMPT_VERSION
            identity_data["first_frame_sha256"] = first_frame_sha256
        identity = json.dumps(identity_data, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        return settings.clips_dir / "scenes" / digest

    @staticmethod
    def _cached_clip(directory: Path, mode: str) -> Optional[str]:
        suffix = ".mp4" if mode == "video" else ".png"
        path = directory / f"clip{suffix}"
        return str(path) if ProductionService._valid_clip(path, mode) else None

    @staticmethod
    def _valid_clip(path: Path, mode: str) -> bool:
        if mode == 'video':
            return is_playable_video(path)
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return False
            with Image.open(path) as image:
                image.verify()
            return True
        except Exception:
            return False

    @staticmethod
    def _save_clip(directory: Path, mode: str, source: str) -> str:
        suffix = ".mp4" if mode == "video" else ".png"
        destination = directory / f"clip{suffix}"
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / f".{destination.stem}.{uuid.uuid4().hex}{suffix}"
        try:
            shutil.copyfile(source, temporary)
            if not ProductionService._valid_clip(temporary, mode):
                raise ValueError("생성 결과 파일을 읽을 수 없습니다.")
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return str(destination)

    def video_spec(self) -> tuple[str, int]:
        return settings.veo_model_id, (settings.hybrid_veo_duration_seconds if self.mode == 'hybrid' else settings.veo_duration_seconds)

    def review_clip_path(self, script: ShortsScript, scene_index: int) -> tuple[str | None, str]:
        """Find the cached raw Veo clip for one reviewed scene, without an API request."""
        scene = script.scenes[scene_index]
        if scene_mode(self.mode, scene, scene_index) != 'video':
            raise ValueError('Veo 장면만 원본 검토할 수 있습니다.')
        _, frame_hash = verified_first_frame(script, scene)
        retained = retained_raw_request(script, scene, frame_hash)
        if retained:
            original_directory = self._scene_cache_dir(
                scene, 'video', frame_hash, model_id=retained['model'],
                duration_seconds=retained['duration_seconds'],
            )
            if Path(retained['clip_path']).resolve() != (original_directory / 'clip.mp4').resolve():
                raise ValueError('RAW_CLIP_CONFIG_CHANGED: 저장된 원본의 오버레이·캐시 설정을 확인하세요.')
            if not self._valid_clip(Path(retained['clip_path']), 'video'):
                raise ValueError('RAW_CLIP_REQUEST_UNVERIFIED: 저장된 원본 파일을 읽을 수 없습니다.')
            return retained['clip_path'], frame_hash
        directory = self._scene_cache_dir(scene, 'video', frame_hash)
        return self._cached_clip(directory, 'video'), frame_hash

    def _remaining_visual_reserve(self, script: ShortsScript,
                                  manual_clip_paths: Optional[Dict[int, str]] = None) -> tuple[float, int]:
        """Price all still-missing outputs before the first staged Veo request."""
        manual = manual_clip_paths or {}
        numbers = {scene.scene_number for scene in script.scenes}
        if any(type(number) is not int or number not in numbers
               or not path or not self._valid_clip(Path(path), 'video')
               for number, path in manual.items()):
            raise ValueError('수동 편집 장면의 번호와 재생 가능한 로컬 클립을 확인하세요.')
        total = 0.0
        requests = 0
        for index, scene in enumerate(script.scenes):
            if scene.scene_number in manual:
                continue
            mode = scene_mode(self.mode, scene, index)
            frame_hash = None
            if mode == 'video':
                try:
                    _, frame_hash = verified_first_frame(script, scene)
                except ValueError:
                    pass
                if frame_hash and self.review_clip_path(script, index)[0]:
                    continue
            directory = self._scene_cache_dir(scene, mode, frame_hash)
            if self._cached_clip(directory, mode):
                continue
            model = self.video_spec()[0] if mode == 'video' else settings.image_model_id
            duration = self.video_spec()[1]
            total += estimated_scene_cost(mode, model, duration)
            requests += 1
        return total, requests

    async def generate_first_frame(self, script: ShortsScript, scene_index: int,
                                   *, request_budget_usd: float) -> str:
        from shorts_maker.services.first_frame_candidates import generate_candidate

        return await generate_candidate(self, script, scene_index, request_budget_usd)

    async def generate_review_clip(self, script: ShortsScript, scene_index: int,
                                   *, request_budget_usd: float | None = None,
                                   expected_frame_sha256: str | None = None,
                                   manual_clip_paths: Optional[Dict[int, str]] = None) -> str:
        """Generate at most one new Veo scene for a separate muted raw verdict."""
        if self.max_veo_attempts != 1:
            raise ValueError('원본 검토용 Veo 요청은 자동 재시도 없이 1회만 허용됩니다.')
        scene = script.scenes[scene_index]
        if manual_clip_paths and scene.scene_number in manual_clip_paths:
            raise ValueError('이미 로컬 편집 클립이 지정된 장면입니다.')
        frame_path, frame_hash = verified_first_frame(script, scene)
        if expected_frame_sha256 is not None and expected_frame_sha256 != frame_hash:
            raise ValueError('FIRST_FRAME_CHANGED: 원본 검토 화면을 다시 확인한 뒤 요청하세요.')
        cached, _ = self.review_clip_path(script, scene_index)
        if cached:
            return cached
        duration = settings.hybrid_veo_duration_seconds if self.mode == 'hybrid' else settings.veo_duration_seconds
        estimate = estimated_scene_cost('video', settings.veo_model_id, duration)
        cap = estimate if request_budget_usd is None else request_budget_usd
        if (not isinstance(cap, (int, float)) or isinstance(cap, bool)
                or not math.isfinite(cap) or cap < 0 or estimate > cap):
            raise ValueError('VISUAL_REQUEST_CAP_EXCEEDED: 장면 요청의 유효한 예산 상한이 필요하며 현재 추정액 이상이어야 합니다.')
        reserve, requests = self._remaining_visual_reserve(script, manual_clip_paths)
        if reserve > settings.max_visual_cost_usd:
            raise ValueError('VISUAL_COST_CAP_EXCEEDED: 남은 장면 전체의 예상 비주얼 비용이 설정 상한을 초과합니다.')
        check_google_budget(reserve, requests)
        if not settings.paid_production_enabled:
            raise ValueError(self.PAID_WORK_DISABLED)
        directory = self._scene_cache_dir(scene, 'video', frame_hash)
        directory.mkdir(parents=True, exist_ok=True)
        begin_raw_request(script, scene, str(directory / 'clip.mp4'), frame_hash,
                          settings.veo_model_id, duration)
        marker = directory / 'request.pending.json'
        try:
            descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as error:
            raise ValueError('RAW_CLIP_REQUEST_UNVERIFIED: 이전 Veo 요청 결과와 청구를 확인한 뒤 재시도하세요.') from error
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            json.dump({'scene_number': scene.scene_number, 'source_url': script.source_url,
                       'first_frame_sha256': frame_hash, 'model': settings.veo_model_id,
                       'duration_seconds': duration, 'request_budget_usd': cap}, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        kwargs = {'source_url': script.source_url,
                  'first_frame_path': frame_path,
                  'expected_first_frame_sha256': frame_hash,
                  'request_budget_usd': cap}
        if self.mode == 'hybrid':
            kwargs['mode_override'] = 'video'
        generated = await self._get_generator().generate_scene_clip(scene, **kwargs)
        saved = await asyncio.to_thread(self._save_clip, directory, 'video', generated)
        complete_raw_request(script, scene, frame_hash)
        marker.unlink()
        return saved

    def _write_report(self, video_path: str, report: Dict[str, Any]) -> Optional[str]:
        path = Path(video_path).with_suffix(".production.json")
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as file:
                json.dump(report, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return str(path)
        except (OSError, TypeError, ValueError) as error:
            self.logger.warning(f"제작 기록 저장 실패: {error}")
            return None
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _video_hash(video_path: str) -> str:
        with open(video_path, "rb") as video:
            return hashlib.file_digest(video, "sha256").hexdigest()

    @staticmethod
    def _claim_upload(video_path: str, video_sha256: str, upload_body: dict) -> Path:
        path = Path(video_path).with_suffix(".upload-pending.json")
        with path.open("x", encoding="utf-8") as file:
            json.dump({
                "video_path": video_path,
                "video_sha256": video_sha256,
                "youtube_upload_request": upload_body,
                "started_at_utc": datetime.now(timezone.utc).isoformat(),
            }, file)
            file.flush()
            os.fsync(file.fileno())
        return path

    def _record_upload(
        self, video_path: str, video_id: str, upload_body: dict, *, expected_video_sha256: str | None = None,
        veo_cut_review: dict | None = None,
    ) -> Optional[str]:
        path = Path(video_path).with_suffix(".production.json")
        if not path.is_file():
            return None
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or report.get("video_path") != video_path:
                raise ValueError("영상 경로가 일치하지 않는 제작 기록")
            if expected_video_sha256 is not None and (
                report.get("quality_passed") is not True
                or report.get("youtube_id") is not None
                or report.get("video_sha256") != expected_video_sha256
                or self._video_hash(video_path) != expected_video_sha256
            ):
                raise ValueError("업로드 중 완성본 또는 제작 기록이 변경됐습니다")
            if veo_cut_review is not None:
                from shorts_maker.services.episode_cut_review import check_upload_review_binding

                episode_id = report.get('veo_story_episode_id') or veo_cut_review.get('episode_id')
                check_upload_review_binding(veo_cut_review, report, episode_id)
                report['youtube_veo_cut_review'] = {**veo_cut_review, 'youtube_id': video_id}
        except (OSError, ValueError, TypeError) as error:
            self.logger.warning(f"제작 기록을 갱신할 수 없습니다: {error}")
            return None
        report["youtube_id"] = video_id
        report["contains_synthetic_media"] = upload_body["status"]["containsSyntheticMedia"]
        report["youtube_upload_request"] = upload_body
        report["uploaded_at_utc"] = datetime.now(timezone.utc).isoformat()
        return self._write_report(video_path, report)

    async def generate_script(
        self,
        topic: Optional[str] = None,
        direct_url: Optional[str] = None
    ) -> Tuple[Optional[ShortsScript], Optional[ScriptGenerationContext]]:
        """
        스크립트 생성

        Args:
            topic: 등록된 RSS 분야 (선택, None이면 전체)
            direct_url: 직접 URL 입력 (선택)

        Returns:
            (ShortsScript, ScriptGenerationContext) 튜플. 실패 시 (None, None)
        """
        try:
            self._progress.error = None
            self._start_phase(ProductionPhase.PLANNING)
            if not settings.paid_production_enabled:
                raise ValueError(self.PAID_WORK_DISABLED)
            self._update_progress(ProductionPhase.PLANNING, 10, "콘텐츠 소스 분석 중...")

            if self.is_cancelled():
                self._update_progress(ProductionPhase.FAILED, 0, "사용자에 의해 취소됨")
                return None, None

            bgm_volume = self.editor_options.get("bgm_volume", 0.2)
            auto_music = (bgm_volume > 0
                          and not self.editor_options.get("bgm_track")
                          and self.editor_options.get("bgm_mood") in (None, "", "auto"))
            available_moods = list(ScriptPlanner.SUPPORTED_MOODS)
            if auto_music:
                manager = BGMManager()
                available_moods = [mood for mood in available_moods
                                   if manager.get_bgm_path(mood)]
                if not available_moods:
                    raise ValueError("BGM_SELECTION_REQUIRED: 자동 분위기에 맞는 사용 권한이 기록된 BGM이 없습니다")
            elif bgm_volume > 0:
                self._get_editor().preflight_music(None)

            planner = self._get_planner()
            planner.allowed_moods = available_moods
            planner.music_brief_only = bgm_volume == 0

            self._update_progress(ProductionPhase.PLANNING, 30, "RSS 피드 스캔 중...")

            if self.is_cancelled():
                self._update_progress(ProductionPhase.FAILED, 0, "사용자에 의해 취소됨")
                return None, None

            self._update_progress(ProductionPhase.PLANNING, 50, "각본·장면 계획 생성 중...")

            script, context = await planner.plan_content(topic=topic, direct_url=direct_url)

            if self.is_cancelled():
                self._update_progress(ProductionPhase.FAILED, 0, "사용자에 의해 취소됨")
                return None, None

            if script:
                num_scenes = len(script.scenes)
                self._init_scene_progresses(script)
                self._update_progress(ProductionPhase.PLANNING, 100,
                                       f"✓ 스크립트 완료: {script.title} ({num_scenes}개 씬)")
                return script, context
            else:
                self._update_progress(ProductionPhase.FAILED, 0, "스크립트 생성 실패")
                return None, None

        except Exception as e:
            self._progress.error = ("RESOURCE_EXHAUSTED: 공급자 제한으로 스크립트 생성 중단"
                                    if getattr(e, "status_code", None) == 429
                                    else f"PLANNING_UNVERIFIED: {e}")
            self.logger.error(f"스크립트 생성 오류: {self._progress.error}")
            self._update_progress(ProductionPhase.FAILED, 0, f"오류: {self._progress.error}")
            return None, None

    async def regenerate_script(
        self,
        context: ScriptGenerationContext,
        feedback: str
    ) -> Optional[ShortsScript]:
        """
        피드백을 반영하여 동일 주제로 스크립트 재생성.

        Args:
            context: 이전 생성 컨텍스트 (소스 데이터 재사용)
            feedback: 사용자 피드백 텍스트

        Returns:
            재생성된 ShortsScript 또는 실패 시 None
        """
        if context.attempt_count >= context.max_attempts:
            self.logger.warning("스크립트 재생성 최대 횟수에 도달했습니다")
            return None

        try:
            self._progress.error = None
            self._start_phase(ProductionPhase.PLANNING)
            if not settings.paid_production_enabled:
                raise ValueError(self.PAID_WORK_DISABLED)
            self._update_progress(ProductionPhase.PLANNING, 20, "피드백 반영 재생성 중...")
            if self.is_cancelled():
                self._update_progress(ProductionPhase.FAILED, 0, "사용자에 의해 취소됨")
                return None

            context.attempt_count += 1
            planner = self._get_planner()
            final_script = await planner.regenerate(context.source_item, feedback=feedback)

            if self.is_cancelled():
                self._update_progress(ProductionPhase.FAILED, 0, "사용자에 의해 취소됨")
                return None

            if final_script:
                self._init_scene_progresses(final_script)
                self._update_progress(ProductionPhase.PLANNING, 100,
                                       f"✓ 재생성 완료 (시도 {context.attempt_count}/{context.max_attempts})")
                return final_script
            else:
                self._update_progress(ProductionPhase.FAILED, 0, "재생성 검증 실패")
                return None

        except Exception as e:
            self.logger.error(f"스크립트 재생성 오류: {e}")
            self._progress.error = str(e)
            self._update_progress(ProductionPhase.FAILED, 0, f"오류: {e}")
            return None

    async def produce_video(
        self,
        script: ShortsScript,
        manual_clip_paths: Optional[Dict[int, str]] = None,
        finish_phase: bool = True,
        prepared_audio_paths: Optional[List[str]] = None,
        retain_narration: bool = False,
        *,
        veo_story_episode_id: str | None = None,
    ) -> ProductionResult:
        """
        스크립트에서 비디오 생성

        Args:
            script: 비디오를 생성할 ShortsScript
            manual_clip_paths: 수동 모드 시 {scene_number: file_path} 딕셔너리.
                               None이면 VEO API를 통한 자동 생성.
            prepared_audio_paths: 재사용할 씬별 내레이션 파일. 호출자가 보관/삭제합니다.
            retain_narration: 보관 기록 경로를 결과에 포함합니다. 기본 음성 생성도 장면별로 보관합니다.

        Returns:
            ProductionResult 객체
        """
        num_scenes = len(script.scenes)
        clips = []
        editor = None
        audio_paths = None
        narration_manifest = None
        estimated_cost = 0.0
        generated_scenes = 0
        reused_scenes = 0

        try:
            # Phase 1: Visual Generation
            self._init_scene_progresses(script)
            self._start_phase(ProductionPhase.GENERATING, num_scenes)

            if manual_clip_paths is not None and not manual_clip_paths:
                return self._failed_result(f"씬 {script.scenes[0].scene_number}의 클립 파일이 없습니다.", clips)
            manual_paths = manual_clip_paths or {}
            scene_numbers = {scene.scene_number for scene in script.scenes}
            if any(type(number) is not int or number not in scene_numbers for number in manual_paths):
                return self._failed_result('현재 대본에 있는 장면 번호로 클립을 연결하세요.', clips)
            for scene_number, path in manual_paths.items():
                if not path or not await asyncio.to_thread(self._valid_clip, Path(path), 'video'):
                    return self._failed_result(
                        f"씬 {scene_number}의 클립 파일이 없거나 재생할 수 없습니다.", clips,
                    )
            if self.is_cancelled():
                return self._failed_result("사용자에 의해 취소됨", clips)

            # Estimate only new API requests; manual clips and valid cache entries cost nothing.
            visual_modes = [scene_mode(self.mode, scene, i) for i, scene in enumerate(script.scenes)]
            first_frames = {
                scene.scene_number: verified_first_frame(script, scene)
                for scene, mode in zip(script.scenes, visual_modes)
                if mode == "video" and scene.scene_number not in manual_paths
            }
            cache_dirs = [
                self._scene_cache_dir(scene, mode, first_frames.get(scene.scene_number, (None, None))[1])
                if isinstance(script, ShortsScript) and scene.scene_number not in manual_paths else None
                for scene, mode in zip(script.scenes, visual_modes)
            ]
            cached_paths = []
            raw_hashes = {}
            raw_requests = {}
            visual_request_count = 0
            for index, (scene, mode, directory) in enumerate(zip(script.scenes, visual_modes, cache_dirs)):
                cached = None
                if directory and scene.scene_number not in manual_paths:
                    cached = (self.review_clip_path(script, index)[0] if mode == 'video' else
                              await asyncio.to_thread(self._cached_clip, directory, mode))
                cached_paths.append(cached)
                if mode == 'video' and scene.scene_number not in manual_paths:
                    if not cached:
                        return self._failed_result(
                            f'RAW_CLIP_REVIEW_REQUIRED: 씬 {scene.scene_number}의 Veo 원본을 먼저 한 장면씩 생성·검토하세요.', clips,
                        )
                    raw_hashes[scene.scene_number] = verified_raw_clip(
                        script, scene, cached, first_frames[scene.scene_number][1],
                    )
                    raw_requests[scene.scene_number] = retained_raw_request(
                        script, scene, first_frames[scene.scene_number][1],
                    ) or {}
                if scene.scene_number not in manual_paths and not cached:
                    model = settings.veo_model_id if mode == "video" else settings.image_model_id
                    duration = (settings.hybrid_veo_duration_seconds if self.mode == "hybrid"
                                else settings.veo_duration_seconds)
                    attempts = self.max_veo_attempts if mode == "video" else 1
                    estimated_cost += attempts * estimated_scene_cost(mode, model, duration)
                    visual_request_count += attempts
            if estimated_cost > settings.max_visual_cost_usd:
                return self._failed_result(
                    f"VISUAL_COST_CAP_EXCEEDED: 예상 비주얼 비용 ${estimated_cost:.3f}가 설정 상한 "
                    f"${settings.max_visual_cost_usd:.2f}를 초과합니다. "
                    "이미지 모드 또는 MAX_VISUAL_COST_USD 설정을 확인하세요.", clips,
                )
            if visual_request_count:
                check_google_budget(estimated_cost, visual_request_count)
            if not settings.paid_production_enabled and (
                estimated_cost > 0 or prepared_audio_paths is None
            ):
                return self._failed_result(self.PAID_WORK_DISABLED, clips)
            self.logger.info(f"Visual API estimate: ${estimated_cost:.3f} (cap ${settings.max_visual_cost_usd:.2f})")
            if isinstance(script, ShortsScript):
                self._update_progress(ProductionPhase.GENERATING, 0, "내레이션 길이 확인 중...")
                editor = self._get_editor()
                if hasattr(editor, "preflight_text_overlays"):
                    await asyncio.to_thread(editor.preflight_text_overlays, script)
                if hasattr(editor, "preflight_music"):
                    editor.preflight_music(script)
                if prepared_audio_paths is None:
                    audio_paths = await editor.prepare_narration(script, is_cancelled=self.is_cancelled)
                    if retain_narration:
                        narration_manifest = getattr(editor, 'prepared_narration_manifest', None)
                        if narration_manifest is None:
                            from shorts_maker.services.prepared_narration import retain_narration_set
                            narration_manifest = await asyncio.to_thread(
                                retain_narration_set, script, audio_paths, getattr(editor, 'tts_voice', 'alloy'))
                else:
                    if len(prepared_audio_paths) != num_scenes:
                        raise ValueError("씬 수와 내레이션 수가 일치하지 않습니다.")
                    await asyncio.to_thread(editor.validate_narration, prepared_audio_paths, script)
                    audio_paths = prepared_audio_paths
                if self.is_cancelled():
                    return self._failed_result("사용자에 의해 취소됨", clips)

            self._update_progress(ProductionPhase.GENERATING, 0,
                                   f"비주얼 준비 시작 (예상 API 비용 ${estimated_cost:.3f})")

            async def generate_one(index, scene):
                if self.is_cancelled():
                    raise RuntimeError("사용자에 의해 취소됨")
                self._update_scene_progress(index, "processing")
                cached = cached_paths[index]
                manual = manual_paths.get(scene.scene_number)
                self._update_progress(
                    ProductionPhase.GENERATING,
                    self._progress.completed_scenes / num_scenes * 100,
                    f"장면 {scene.scene_number} ({index + 1}/{num_scenes}) "
                    f"{'수동 클립 사용' if manual else '저장된 결과 사용' if cached else '생성 중'}",
                )
                try:
                    if manual or cached:
                        if cached and visual_modes[index] == 'video':
                            verified_raw_clip(script, scene, cached, first_frames[scene.scene_number][1])
                        path = manual or cached
                    else:
                        if visual_modes[index] == 'video':
                            raise ValueError('RAW_CLIP_REVIEW_REQUIRED: 승인된 Veo 원본이 사라졌습니다.')
                        generator = self._get_generator()
                        kwargs = {'source_url': getattr(script, "source_url", None)}
                        if self.mode == "hybrid":
                            kwargs['mode_override'] = visual_modes[index]
                        if scene.scene_number in first_frames:
                            kwargs['first_frame_path'], kwargs['expected_first_frame_sha256'] = first_frames[
                                scene.scene_number]
                        path = await generator.generate_scene_clip(scene, **kwargs)
                        if cache_dirs[index]:
                            path = await asyncio.to_thread(
                                self._save_clip, cache_dirs[index], visual_modes[index], path,
                            )
                    self._update_scene_progress(index, "completed", thumbnail_path=path)
                    return path, bool(manual or cached)
                except Exception as scene_error:
                    self._update_scene_progress(index, "failed", error=str(scene_error))
                    raise

            if self.parallel_clips and self.mode == "image":
                semaphore = asyncio.Semaphore(getattr(self._generator, "max_concurrent", 3))

                async def bounded(index, scene):
                    async with semaphore:
                        path, reused = await generate_one(index, scene)
                        if not reused:
                            await asyncio.sleep(2)
                        return path, reused

                results = await asyncio.gather(
                    *(bounded(i, scene) for i, scene in enumerate(script.scenes)),
                    return_exceptions=True,
                )
                clips = [result[0] for result in results if isinstance(result, tuple)]
                errors = [error for error in results if isinstance(error, BaseException)]
                if errors:
                    raise errors[0]
                generated_scenes = sum(not result[1] for result in results)
                reused_scenes = num_scenes - generated_scenes
            else:
                for i, scene in enumerate(script.scenes):
                    path, reused = await generate_one(i, scene)
                    clips.append(path)
                    generated_scenes += not reused
                    reused_scenes += reused
                    if i < num_scenes - 1 and not reused and not self.is_cancelled():
                        await asyncio.sleep(2)

            if len(clips) != num_scenes or not clips:
                return self._failed_result("씬 수와 클립 수가 일치하지 않습니다.", clips)
            if any(not path or not os.path.isfile(path) for path in clips):
                return self._failed_result("생성된 클립 파일이 없습니다.", clips)

            self._update_progress(ProductionPhase.GENERATING, 100,
                                   f"✓ {len(clips)}개 클립 생성 완료")

            # Phase 2: Video Editing (씬별 상세 진행)
            if self.is_cancelled():
                return self._failed_result("사용자에 의해 취소됨", clips)

            self._start_phase(ProductionPhase.EDITING, num_scenes)
            self._update_progress(ProductionPhase.EDITING, 0, "비디오 편집 시작...")

            editor = editor or self._get_editor()
            manual_hashes = {
                scene.scene_number: await asyncio.to_thread(self._video_hash, manual_paths[scene.scene_number])
                for index, scene in enumerate(script.scenes)
                if (veo_story_episode_id and scene.scene_number in manual_paths
                    and scene_mode(script.generation_mode, scene, index) == 'video')
            }

            if self.is_cancelled():
                return self._failed_result("사용자에 의해 취소됨", clips)
            video_path = await editor.compose_video(
                clips, script,
                progress_callback=lambda percent, message: self._update_progress(
                    ProductionPhase.EDITING, percent, message,
                ),
                is_cancelled=self.is_cancelled,
                **({"audio_paths": audio_paths} if audio_paths is not None else {}),
            )

            if self.is_cancelled():
                return self._failed_result("사용자에 의해 취소됨", clips, video_path)

            if not video_path or not os.path.exists(video_path):
                return self._failed_result("비디오 편집 실패", clips)
            for number, digest in manual_hashes.items():
                if await asyncio.to_thread(self._video_hash, manual_paths[number]) != digest:
                    return self._failed_result(f'편집 중 장면 {number}의 원본 파일이 변경됐습니다.', clips, video_path)

            quality_error = None
            video_sha256 = None
            try:
                await asyncio.to_thread(check_video_quality, video_path)
                video_sha256 = await asyncio.to_thread(self._video_hash, video_path)
            except Exception as error:
                quality_error = str(error)

            script_key = hashlib.sha256(json.dumps({
                "source_url": getattr(script, "source_url", None),
                "title": getattr(script, "title", None),
                "narration": [getattr(scene, "script_text", None) for scene in script.scenes],
            }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
            music_path = getattr(editor, "selected_bgm_path", None)
            report_path = await asyncio.to_thread(self._write_report, video_path, {
                "schema_version": 1,
                "completed_at_utc": datetime.now(timezone.utc).isoformat(),
                "video_path": video_path,
                "title": getattr(script, "title", None),
                "source_url": getattr(script, "source_url", None),
                "supporting_source_urls": getattr(script, "supporting_source_urls", []),
                "script_key": script_key,
                "script_sha256": (script_sha256(script.model_dump(mode='json'))
                                  if isinstance(script, ShortsScript) else None),
                "production_mode": self.mode,
                **({"veo_story_episode_id": veo_story_episode_id} if veo_story_episode_id else {}),
                "paired_comparison_eligible": not bool(manual_paths),
                "scenes": [
                    {
                        "number": scene.scene_number,
                        "visual_mode": mode,
                        "model_id": None if scene.scene_number in manual_paths else (
                            raw_requests.get(scene.scene_number, {}).get('model', settings.veo_model_id)
                            if mode == "video" else settings.image_model_id
                        ),
                        "source": "manual" if scene.scene_number in manual_paths else (
                            "cache" if cached_paths[index] else "generated"
                        ),
                        "raw_clip_sha256": raw_hashes.get(scene.scene_number),
                        **({"manual_clip_sha256": manual_hashes[scene.scene_number]}
                           if scene.scene_number in manual_hashes else {}),
                    }
                    for index, (scene, mode) in enumerate(zip(script.scenes, visual_modes))
                ],
                "estimated_visual_output_cost_usd": round(estimated_cost, 4),
                "prepared_audio_paths": list(prepared_audio_paths) if prepared_audio_paths is not None else None,
                "narration_manifest_path": narration_manifest,
                "music_direction": getattr(script, "music_direction", ""),
                "bgm_track": Path(music_path).name if music_path else None,
                "bgm_volume": (getattr(editor, "bgm_volume", self.editor_options.get("bgm_volume", 0.2))
                               if music_path else 0.0),
                "bgm_source_target_lufs": VideoEditor.BGM_TARGET_LUFS if music_path else None,
                "subtitle_style": getattr(editor, "subtitle_style", "soft"),
                "subtitle_color": getattr(editor, "subtitle_color", "#F6F8FA"),
                "subtitle_colors_by_scene": getattr(editor, "subtitle_colors_by_scene", {}),
                "text_overlays": getattr(editor, "text_overlays", {}),
                "generated_scenes": generated_scenes,
                "reused_or_manual_scenes": reused_scenes,
                "quality_passed": quality_error is None,
                "quality_error": quality_error,
                "video_sha256": video_sha256,
                "youtube_id": None,
            })
            if quality_error:
                result = self._failed_result(f"영상 품질 검사 실패: {quality_error}", clips, video_path)
                result.report_path = report_path
                result.estimated_visual_cost_usd = round(estimated_cost, 4)
                result.generated_scenes = generated_scenes
                result.reused_scenes = reused_scenes
                result.narration_manifest_path = narration_manifest
                return result

            self._update_progress(ProductionPhase.EDITING, 100, "✓ 편집 완료")
            if finish_phase:
                self._update_progress(ProductionPhase.COMPLETED, 100,
                                       f"🎬 프로덕션 완료: {video_path}")

            return ProductionResult(
                success=True,
                video_path=video_path,
                clips=clips,
                ready_for_upload=True,
                estimated_visual_cost_usd=round(estimated_cost, 4),
                generated_scenes=generated_scenes,
                reused_scenes=reused_scenes,
                report_path=report_path,
                narration_manifest_path=narration_manifest,
                video_sha256=video_sha256,
            )

        except Exception as e:
            self.logger.error(f"비디오 프로덕션 오류: {e}")
            result = self._failed_result(str(e), clips)
            result.narration_manifest_path = narration_manifest
            return result
        finally:
            if audio_paths and editor and prepared_audio_paths is None:
                editor.cleanup_temp_files()

    async def upload_to_youtube(
        self,
        video_path: str,
        metadata: Dict[str, Any],
        *,
        expected_video_sha256: str | None = None,
        veo_cut_review: dict | None = None,
    ) -> ProductionResult:
        """
        YouTube에 비디오 업로드

        Args:
            video_path: 업로드할 비디오 파일 경로
            metadata: 제목, 설명, 태그 등 메타데이터

        Returns:
            ProductionResult 객체
        """
        staging = None
        try:
            self._start_phase(ProductionPhase.UPLOADING)
            self._update_progress(ProductionPhase.UPLOADING, 0, "YouTube 업로드 시작...")

            if not os.path.exists(video_path):
                return self._failed_result("비디오 파일이 존재하지 않습니다")
            if self.is_cancelled():
                return self._failed_result("사용자에 의해 취소됨", video_path=video_path)

            report_path = Path(video_path).with_suffix(".production.json")
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
                if (not isinstance(report, dict) or report.get("video_path") != video_path
                        or report.get("quality_passed") is not True):
                    raise ValueError("영상과 일치하는 품질 통과 기록이 없습니다")
                existing_id = report.get("youtube_id")
                if not existing_id:
                    episode_id = report.get('veo_story_episode_id')
                    if episode_id and veo_cut_review is None:
                        raise ValueError('이 영상은 기존 예약 회차를 연결한 뒤 Veo 완성본 검토와 업로드를 진행하세요.')
                    if veo_cut_review is not None:
                        from shorts_maker.services.episode_cut_review import check_upload_review_binding

                        check_upload_review_binding(veo_cut_review, report, episode_id or veo_cut_review.get('episode_id'))
                if existing_id is not None and (not isinstance(existing_id, str)
                                                or not existing_id.strip()):
                    raise ValueError("기존 YouTube ID가 올바르지 않습니다")
            except (OSError, ValueError, TypeError, UnicodeError) as error:
                return self._failed_result(f"제작 기록 확인 실패: {error}", video_path=video_path)

            staging = tempfile.TemporaryDirectory(prefix='shortsmaker-private-upload-')
            staged_video = str(Path(staging.name) / 'reviewed.mp4')
            await asyncio.to_thread(shutil.copyfile, video_path, staged_video)
            await asyncio.to_thread(check_video_quality, staged_video)
            current_hash = await asyncio.to_thread(self._video_hash, staged_video)
            recorded_hash = report.get("video_sha256")
            if expected_video_sha256 is not None and (
                current_hash != expected_video_sha256 or recorded_hash != expected_video_sha256
            ):
                return self._failed_result("검토한 완성본 또는 제작 기록이 변경됐습니다. 영상을 다시 확인하세요.",
                                           video_path=video_path)
            if recorded_hash and recorded_hash != current_hash:
                return self._failed_result("제작 이후 영상 파일이 변경되었습니다. 다시 검토하세요.",
                                           video_path=video_path)
            if existing_id and not recorded_hash:
                return self._failed_result("기존 업로드 기록에 영상 해시가 없습니다. Studio에서 확인하세요.",
                                           video_path=video_path)

            if existing_id:
                if await asyncio.to_thread(has_unresolved_upload_claim, Path(video_path), report, current_hash):
                    return self._failed_result("이전 업로드 결과가 확인되지 않았습니다. YouTube Studio에서 확인하세요.",
                                               video_path=video_path)
                self._update_progress(ProductionPhase.COMPLETED, 100,
                                      f"이미 비공개 업로드됨: {existing_id}")
                return ProductionResult(
                    success=True, video_path=video_path, youtube_id=existing_id,
                    ready_for_upload=True, report_path=str(report_path),
                )

            upload_body = YouTubeUploader.build_upload_body(metadata)
            try:
                source_urls = _required_source_urls(
                    report.get("source_url"), report.get("supporting_source_urls", []))
            except ValueError as error:
                return self._failed_result(f"제작 기록의 {error}", video_path=video_path)
            if any(not _has_source_credit(upload_body["snippet"]["description"], url)
                   for url in source_urls):
                return self._failed_result("설명에 제작 기록의 모든 출처 URL을 포함하세요.",
                                           video_path=video_path)
            try:
                pending_path = await asyncio.to_thread(
                    self._claim_upload, video_path, current_hash, upload_body,
                )
            except FileExistsError:
                return self._failed_result("이전 업로드 결과가 확인되지 않았습니다. YouTube Studio에서 확인하세요.",
                                           video_path=video_path)
            try:
                # The earlier snapshot may predate a completed upload by another window.
                latest_report = json.loads(report_path.read_text(encoding="utf-8"))
                if (latest_report != report or report.get("uploaded_at_utc") or report.get("youtube_upload_request")
                        or await asyncio.to_thread(self._video_hash, video_path) != current_hash):
                    raise ValueError("완성본이나 업로드 기록을 다시 확인하세요.")
                if not recorded_hash:
                    report["video_sha256"] = current_hash
                    if not await asyncio.to_thread(self._write_report, video_path, report):
                        raise ValueError("영상 해시를 제작 기록에 저장하지 못했습니다.")
                uploader = self._get_uploader()
            except (OSError, ValueError, TypeError, UnicodeError) as error:
                pending_path.unlink()
                return self._failed_result(str(error), video_path=video_path)
            try:
                send = asyncio.create_task(uploader.upload(staged_video, metadata))
                try:
                    video_id = await asyncio.shield(send)
                except asyncio.CancelledError:
                    await asyncio.gather(send, return_exceptions=True)
                    raise
            except YouTubeAuthRequired as error:
                try:
                    pending_path.unlink()
                except OSError:
                    return self._failed_result(
                        "YouTube 인증에 실패했고 업로드 보류 기록을 지우지 못했습니다. "
                        "Studio에서 확인하세요.", video_path=video_path,
                    )
                return self._failed_result(str(error), video_path=video_path)

            if video_id:
                report_path = await asyncio.to_thread(
                    self._record_upload, video_path, video_id, upload_body, expected_video_sha256=current_hash,
                    veo_cut_review=veo_cut_review,
                )
                if not report_path:
                    return self._failed_result(
                        f"YouTube ID {video_id}를 제작 기록에 저장하지 못했습니다. Studio에서 확인하세요.",
                        video_path=video_path,
                    )
                try:
                    pending_path.unlink()
                except OSError as error:
                    self.logger.warning("업로드 보류 기록을 지우지 못했습니다: %s", error)
                self._update_progress(ProductionPhase.COMPLETED, 100, f"업로드 완료: {video_id}")
                return ProductionResult(
                    success=True,
                    video_path=video_path,
                    youtube_id=video_id,
                    ready_for_upload=True,
                    report_path=report_path,
                )
            else:
                return self._failed_result("업로드 결과를 확인할 수 없습니다. YouTube Studio에서 확인하세요.",
                                           video_path=video_path)

        except Exception as e:
            self.logger.error(f"YouTube 업로드 오류: {e}")
            return self._failed_result(str(e), video_path=video_path)
        finally:
            if staging is not None:
                staging.cleanup()

    async def full_pipeline(
        self,
        topic: Optional[str] = None,
        direct_url: Optional[str] = None,
        auto_upload: bool = False,
        upload_metadata: Optional[Dict[str, Any]] = None,
        approved_script: Optional[ShortsScript] = None,
        manual_clip_paths: Optional[Dict[int, str]] = None,
        prepared_audio_paths: Optional[List[str]] = None,
    ) -> ProductionResult:
        """
        새 소재는 각본 검토에서 멈추고, 승인된 각본은 영상 제작까지 실행

        Args:
            topic: 등록된 RSS 분야 (선택, None이면 전체)
            direct_url: 직접 URL 입력 (선택)
            auto_upload: 승인된 각본의 영상 제작 후 비공개 YouTube 업로드
            upload_metadata: 업로드 메타데이터 (auto_upload가 True일 때 필요)
            approved_script: 이미 검토한 대본. 지정하면 새 대본 생성 생략.
            manual_clip_paths: 재사용할 씬별 영상 클립.
            prepared_audio_paths: 재사용할 씬별 내레이션.

        Returns:
            ProductionResult 객체
        """
        if approved_script is not None and (topic or direct_url):
            return self._failed_result("승인된 대본과 새 소재 입력을 함께 사용할 수 없습니다.")
        if approved_script is None and (manual_clip_paths is not None or prepared_audio_paths is not None):
            return self._failed_result("재사용 클립과 음성에는 승인된 대본이 필요합니다.")
        if approved_script is not None and auto_upload and (
            not isinstance(upload_metadata, dict)
            or not isinstance(upload_metadata.get("title"), str)
            or not upload_metadata["title"].strip()
            or not isinstance(upload_metadata.get("description"), str)
            or not upload_metadata["description"].strip()
            or not isinstance(upload_metadata.get("contains_synthetic_media"), bool)
        ):
            return self._failed_result("승인된 대본의 자동 업로드에는 검토한 제목·설명·AI 공개 선택이 필요합니다.")
        if auto_upload and upload_metadata:
            try:
                YouTubeUploader.build_upload_body(upload_metadata)
            except (TypeError, ValueError) as error:
                return self._failed_result(f"업로드 메타데이터 확인 실패: {error}")

        if auto_upload and approved_script is not None:
            try:
                await asyncio.to_thread(self._get_uploader().get_authenticated_service,
                                        interactive=False)
            except Exception:
                return self._failed_result(
                    "YOUTUBE_AUTH_REQUIRED: 비공개 자동 업로드 인증을 확인할 수 없습니다. "
                    "제작 전에 YouTube 계정을 다시 연결하세요."
                )

        # Step 1: Script Generation, or a reviewed script supplied by the caller.
        script = approved_script
        if script is None:
            if settings.paid_production_enabled:
                try:
                    require_production_models_active()
                except ModelMigrationRequired as error:
                    return self._failed_result(str(error))
                # shortcut: future cache hits are unknown; use approved_script to reuse existing visuals.
                try:
                    minimum_cost, request_count = minimum_planning_visuals(
                        self.mode, ScriptPlanner.MIN_SCENES, image_model=settings.image_model_id,
                        video_model=settings.veo_model_id, video_attempts=self.max_veo_attempts,
                        video_seconds=(settings.hybrid_veo_duration_seconds if self.mode == "hybrid"
                                       else settings.veo_duration_seconds),
                    )
                    if minimum_cost > settings.max_visual_cost_usd:
                        return self._failed_result(
                            f"VISUAL_COST_CAP_EXCEEDED: 자동 대본의 {ScriptPlanner.MIN_SCENES}장면 기준 "
                            f"비주얼 예약액 ${minimum_cost:.3f}가 상한 "
                            f"${settings.max_visual_cost_usd:.2f}를 초과합니다."
                        )
                    check_google_budget(minimum_cost, request_count)
                except (ValueError, RuntimeError) as error:
                    return self._failed_result(str(error))
            script, _context = await self.generate_script(topic=topic, direct_url=direct_url)
        if not script:
            if self.is_cancelled():
                reason = "사용자에 의해 취소됨"
            elif not settings.paid_production_enabled:
                reason = self.PAID_WORK_DISABLED
            elif self._progress.error and (
                "429" in self._progress.error or "RESOURCE_EXHAUSTED" in self._progress.error.upper()
            ):
                reason = "RESOURCE_EXHAUSTED: 공급자 제한으로 스크립트 생성 중단"
            elif self._progress.error and "BGM_SELECTION_REQUIRED" in self._progress.error:
                reason = self._progress.error
            elif self._progress.error and "PLANNING_UNVERIFIED" in self._progress.error:
                reason = self._progress.error
            else:
                reason = "스크립트 생성 실패"
            return self._failed_result(reason)

        if approved_script is None:
            self._update_progress(ProductionPhase.COMPLETED, 100,
                                  "대본 생성 완료 · 장면 검토 후 제작을 이어가세요")
            return ProductionResult(success=True, script=script, review_pending=True, script_context=_context)

        metadata = None
        if auto_upload:
            try:
                metadata = upload_metadata
                description = YouTubeUploader.build_upload_body(metadata)["snippet"]["description"]
                source_urls = _required_source_urls(
                    getattr(script, "source_url", ""),
                    getattr(script, "supporting_source_urls", []))
                if any(not _has_source_credit(description, url) for url in source_urls):
                    return self._failed_result("설명에 대본의 모든 출처 URL을 포함하세요.")
            except (TypeError, ValueError) as error:
                return self._failed_result(f"업로드 메타데이터 확인 실패: {error}")

        # Step 2: Video Production
        production_options = {}
        if manual_clip_paths is not None:
            production_options["manual_clip_paths"] = manual_clip_paths
        if prepared_audio_paths is not None:
            production_options["prepared_audio_paths"] = prepared_audio_paths
        result = await self.produce_video(
            script, finish_phase=not auto_upload, **production_options,
        )
        result.script = script
        if not result.success:
            return result

        # Step 3: Upload (optional)
        if auto_upload and result.video_path:
            upload_result = await self.upload_to_youtube(result.video_path, metadata)
            result.success = upload_result.success
            result.youtube_id = upload_result.youtube_id
            result.error = upload_result.error

        return result

    def reset(self):
        """서비스 상태 초기화"""
        self._progress = ProductionProgress()
        self._planner = None
        self._generator = None
        self._editor = None
        self._uploader = None
        self._cancelled = False
        self.logger.info("ProductionService 상태 초기화됨")
