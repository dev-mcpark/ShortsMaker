"""Reuse approved frames through the real local decoder and Studio controls."""

import asyncio
import hashlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from moviepy import ColorClip, concatenate_videoclips
from nicegui import core
from nicegui.client import Client
from nicegui.page import page
from PIL import Image

from shorts_maker.gui.components.generation_tab import render_first_frame_reviews
from shorts_maker.gui.state.app_state import AppState
from shorts_maker.services.continuity_frames import extract_continuity_frame, retain_continuity_frame
from shorts_maker.services.existing_scene_clips import ExistingSceneClips
from shorts_maker.services.production_service import ProductionService
from shorts_maker.services.raw_review import save_raw_verdict
from shorts_maker.services.visual_review import approve_first_frame, inspect_frame, review_path
from shorts_maker.utils.config import settings
from test_gui_creation_flows import script


class ContinuityFrameTests(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'source.mp4'
            with ColorClip((360, 640), (200, 0, 0), duration=1) as red, \
                 ColorClip((360, 640), (0, 200, 0), duration=1) as green, \
                 concatenate_videoclips([red, green]) as combined:
                combined.write_videofile(str(path), fps=10, codec='libx264', audio=False, logger=None)
            cls.video = path.read_bytes()

    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(settings, 'output_dir', root / 'outputs'))
        self.enterContext(patch.object(settings, 'clips_dir', root / 'clips'))
        self.enterContext(patch.object(settings, 'paid_production_enabled', False))
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        self.enterContext(patch.object(ProductionService, '_get_generator', side_effect=AssertionError('provider call')))
        self.script = script()
        self.script.scenes.extend(self.script.scenes[0].model_copy(update={'scene_number': number}) for number in (2, 3))
        self.service = ProductionService(mode='video')
        self.sources = {}
        for scene, color, verdict in zip(self.script.scenes[1:], ('blue', 'red'), ('approved', 'rejected')):
            image = root / f'{color}.png'
            Image.new('RGB', (360, 640), color).save(image)
            frame_hash = inspect_frame(str(image))
            approve_first_frame(self.script, scene, str(image), ['대상'], ['왜곡'], '검토', frame_hash)
            directory = self.service._scene_cache_dir(scene, 'video', frame_hash)
            directory.mkdir(parents=True)
            clip = directory / 'clip.mp4'
            clip.write_bytes(self.video)
            record = save_raw_verdict(self.script, scene, str(clip), frame_hash, verdict, '원본 검토')
            self.sources[scene.scene_number] = (clip, frame_hash, record)
        self.reader = ExistingSceneClips(self.script, 2, self.service, None)
        self.client = Client(page('/continuity-frames'))
        self.addCleanup(self.client.delete)

    async def test_exact_video_frame_and_recheck_before_import(self):
        key, path, identity, duration = self.reader.approved_original()
        for invalid in (-1, duration, float('nan')):
            with self.assertRaisesRegex(ValueError, '원본 길이'):
                extract_continuity_frame(self.reader, key, identity, invalid, duration)
        content = extract_continuity_frame(self.reader, key, identity, 1.3, duration)
        with Image.open(BytesIO(content)) as frame:
            self.assertGreater(frame.getpixel((120, 240))[1], 150)
        sha = hashlib.sha256(content).hexdigest()
        with self.assertRaisesRegex(ValueError, '미리 본 이미지'):
            retain_continuity_frame(self.reader, key, identity, content, '0' * 64)
        clip, frame_sha, record = self.sources[2]
        before = record.read_bytes()
        saved = retain_continuity_frame(self.reader, key, identity, content, sha)
        self.assertEqual(saved.read_bytes(), content)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(Path(path).read_bytes(), self.video)
        save_raw_verdict(self.script, self.script.scenes[1], str(clip), frame_sha, 'rejected', '판정 변경')
        with self.assertRaisesRegex(ValueError, '승인된 Veo 원본'):
            retain_continuity_frame(self.reader, key, identity, content, sha)

    async def _click(self, label):
        button = next(e for e in self.client.elements.values() if getattr(e, 'text', '') == label)
        handler = next(listener.handler for listener in button._event_listeners.values() if listener.type == 'click')
        before = asyncio.all_tasks()
        handler(None)
        tasks = asyncio.all_tasks() - before
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

    async def test_studio_lists_only_approved_original_and_saves_a_draft(self):
        state = AppState(script=self.script, mode='video', final_video_path='previous.mp4')
        state.confirm_script_review()
        with self.client:
            render_first_frame_reviews(state)
            await self._click('승인 원본에서 프레임 가져오기')
            select = next(e for e in self.client.elements.values() if e._props.get('label') == '승인된 Veo 원본')
            self.assertEqual(set(select.options), {2})
            clock = next(e for e in self.client.elements.values() if e._props.get('label') == '프레임 시각 (초)')
            clock.value = 1.3
            await self._click('시각의 프레임 미리보기')
            self.assertFalse(state.has_unapplied_first_frame_drafts())
            clock.value = 0.2
            await self._click('첫 프레임 후보로 연결')
            self.assertFalse(state.has_unapplied_first_frame_drafts())
            await self._click('시각의 프레임 미리보기')
            await self._click('첫 프레임 후보로 연결')
        draft = state.first_frame_drafts[state.script_editor_key()][1]
        self.assertTrue(Path(draft['frame_path']).is_file())
        self.assertEqual(state.final_video_path, 'previous.mp4')
        self.assertFalse(review_path(self.script, self.script.scenes[0]).exists())

    async def test_previous_dialog_cannot_attach_to_another_script(self):
        state = AppState(script=self.script, mode='video')
        with self.client:
            render_first_frame_reviews(state)
            await self._click('승인 원본에서 프레임 가져오기')
            await self._click('시각의 프레임 미리보기')
            state.load_saved_script(script('다른 대본'))
            await self._click('첫 프레임 후보로 연결')
        self.assertFalse(state.first_frame_drafts)
        self.assertFalse((settings.output_dir / 'evaluation' / 'imported_frames').exists())
