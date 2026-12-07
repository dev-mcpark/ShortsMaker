"""Retain the provenance of a local trim from an exact approved Veo raw clip."""

import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

from shorts_maker.services.operating_status import read_episode_object
from shorts_maker.services.raw_review import retained_raw_request, verified_raw_clip
from shorts_maker.services.visual_review import review_path, verified_first_frame
from shorts_maker.utils.config import settings


def _binding(raw: dict, digest: str) -> dict:
    return {key: raw[key] for key in ('script_sha256', 'scene_number', 'first_frame_sha256', 'clip_sha256')} | {
        'schema_version': 1, 'segment_sha256': digest,
    }


def _path(script, scene, binding: dict) -> Path:
    review = review_path(script, scene)
    identity = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    path = review.with_name(f'{review.stem}.trim-{identity}.json')
    if not path.parent.resolve().is_relative_to(settings.output_dir.resolve()):
        raise ValueError('Veo 구간 검토 기록의 경로를 확인하세요.')
    return path


def read_approved_segment(script, scene, raw: dict, digest: str) -> dict:
    """Read proof for the rendered scene digest after its current original has been verified."""
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('승인한 Veo 원본에서 잘라낸 구간 기록을 확인하세요.')
    binding = _binding(raw, digest)
    try:
        _, saved = read_episode_object(_path(script, scene, binding))
    except (OSError, ValueError) as error:
        raise ValueError('승인한 Veo 원본 또는 Studio에서 잘라낸 구간을 연결하세요.') from error
    start, end = saved.get('start_seconds'), saved.get('end_seconds')
    if (any(saved.get(key) != value for key, value in binding.items())
            or not all(type(value) in (int, float) for value in (start, end))
            or not 0 <= start < end < math.inf):
        raise ValueError('승인한 Veo 원본의 구간 기록이 변경됐습니다. 장면을 다시 확인하세요.')
    return {**binding, 'start_seconds': start, 'end_seconds': end}


def retain_rendered_segment(script, scene, source: Path, source_digest: str,
                            content: bytes, segment: tuple[float, float]) -> None:
    """Persist the FFmpeg output identity before handing its bytes to the manual importer."""
    _, frame = verified_first_frame(script, scene)
    raw = retained_raw_request(script, scene, frame)
    if raw is None:
        return  # Older approved media can still be edited locally without a native request receipt.
    if (Path(raw['clip_path']).resolve() != source.resolve() or raw['clip_sha256'] != source_digest
            or verified_raw_clip(script, scene, raw['clip_path'], frame) != source_digest):
        raise ValueError('구간을 자르는 동안 승인한 Veo 원본이 변경됐습니다. 다시 선택하세요.')
    digest = hashlib.sha256(content).hexdigest()
    binding = _binding(raw, digest)
    path = _path(script, scene, binding)
    start, end = segment
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({**binding, 'start_seconds': start, 'end_seconds': end}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            read_approved_segment(script, scene, raw, digest)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
