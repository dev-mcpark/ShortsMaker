"""Extract first-frame candidates from approved Veo originals in the same script."""

import hashlib
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from moviepy.config import FFMPEG_BINARY

from shorts_maker.services.visual_review import import_frame
from shorts_maker.utils.media_validation import inspect_frame_bytes


def extract_continuity_frame(reader, key, identity, seconds, duration):
    if (type(seconds) not in (int, float) or not math.isfinite(seconds)
            or not 0 <= seconds < duration):
        raise ValueError('원본 길이보다 작은 0 이상의 초를 입력하세요.')
    content = reader.read(key, {'workspace': None}, identity)
    with TemporaryDirectory(prefix='shortsmaker-frame-') as folder:
        source = Path(folder) / 'approved.mp4'
        source.write_bytes(content)
        try:
            result = subprocess.run([
                FFMPEG_BINARY, '-v', 'error', '-nostdin', '-ss', f'{seconds:.6f}', '-i', str(source),
                '-map', '0:v:0', '-vf', 'scale=min(720\\,iw):-2', '-frames:v', '1',
                '-f', 'image2pipe', '-c:v', 'png', 'pipe:1',
            ], capture_output=True, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError('원본에서 프레임을 추출하지 못했습니다.') from error
    if not result.stdout:
        raise ValueError('이 시각에 읽을 프레임이 없습니다. 조금 앞선 시각을 선택하세요.')
    inspect_frame_bytes(result.stdout)
    _require_source(reader, key, identity)
    return result.stdout


def _require_source(reader, key, identity):
    current_key, _, current, _ = reader.approved_original()
    if current != identity or key != current_key:
        raise ValueError('미리보기 이후 승인된 원본이 변경됐습니다. 다시 선택하세요.')


def retain_continuity_frame(reader, key, identity, content, preview_sha256):
    _require_source(reader, key, identity)
    if hashlib.sha256(content).hexdigest() != preview_sha256:
        raise ValueError('미리 본 이미지와 저장할 이미지가 다릅니다. 다시 추출하세요.')
    return import_frame(content)
