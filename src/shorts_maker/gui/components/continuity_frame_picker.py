"""Preview and explicitly retain a frame from another approved Veo scene."""

import base64
import hashlib

from nicegui import run, ui

from shorts_maker.gui.components.common.media_preview import media_sources
from shorts_maker.services.continuity_frames import extract_continuity_frame, retain_continuity_frame
from shorts_maker.services.existing_scene_clips import ExistingSceneClips


def _approved_sources(script, target_scene, service):
    originals = {}
    for scene in script.scenes:
        if scene.scene_number != target_scene:
            reader = ExistingSceneClips(script, scene.scene_number, service, None)
            try:
                originals[scene.scene_number] = (reader, *reader.approved_original())
            except (OSError, ValueError):
                continue
    return originals


async def open_continuity_frame_picker(script, target_scene, service, on_select, can_select):
    if not can_select():
        return
    sources = {}
    preview = {}
    loading = {'active': True}
    media = media_sources(ui.context.client)
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl bg-slate-900 text-white'):
        ui.label(f'장면 {target_scene} 첫 프레임 · 승인 원본에서 가져오기').classes('font-bold')
        ui.label('같은 대본의 다른 장면에서 이어지는 구도를 고르세요. 추출한 이미지는 현재 장면의 후보로 저장됩니다.').classes('text-xs text-slate-300')
        message = ui.label('승인된 원본을 찾는 중…').classes('text-sm text-amber-200 break-words').props('aria-live=polite')
        choice = ui.select({}, label='승인된 Veo 원본').classes('w-full').props('outlined')
        time = ui.number('프레임 시각 (초)', value=0.0, min=0, step=0.01).classes('w-full').props('outlined')
        for field in (choice, time):
            field.bind_enabled_from(loading, 'active', lambda active: not active and bool(sources))
        video_area, image_area = ui.column().classes('w-full'), ui.column().classes('w-full')

        def current():
            return not dialog.is_deleted and dialog.value and can_select()

        def clear_preview():
            preview.clear()
            image_area.clear()

        def show_original():
            clear_preview()
            video_area.clear()
            if current() and choice.value in sources:
                _, _, path, _, duration = sources[choice.value]
                with video_area:
                    ui.video(media(path)).props('controls muted').classes('w-full max-w-[160px] bg-black')
                message.text = f'원본을 재생해 시각을 확인하세요. 0 이상 {duration:g}초 미만입니다.'

        choice.on_value_change(show_original)
        time.on_value_change(clear_preview)

        async def extract():
            number, seconds = choice.value, time.value
            if not current() or loading['active'] or number not in sources:
                return
            reader, key, _, identity, duration = sources[number]
            clear_preview()
            loading['active'] = True
            try:
                content = await run.io_bound(extract_continuity_frame, reader, key, identity, seconds, duration)
                if content is None or not current() or (number, seconds) != (choice.value, time.value):
                    return
                preview.update(number=number, seconds=seconds, content=content,
                               sha256=hashlib.sha256(content).hexdigest())
                with image_area:
                    ui.image('data:image/png;base64,' + base64.b64encode(content).decode('ascii')).classes(
                        'w-full max-w-[180px] aspect-[9/16]')
                message.text = '이미지가 이어지는 구도와 맞으면 후보로 연결하세요. 별도 검토 후 승인할 수 있습니다.'
            except (OSError, ValueError, RuntimeError) as error:
                if current():
                    message.text = str(error)
            finally:
                loading['active'] = False

        async def connect():
            number, seconds = choice.value, time.value
            if (not current() or loading['active'] or number not in sources
                    or (number, seconds) != (preview.get('number'), preview.get('seconds'))):
                return
            reader, key, _, identity, _ = sources[number]
            loading['active'] = True
            try:
                path = await run.io_bound(retain_continuity_frame, reader, key, identity,
                                          preview['content'], preview['sha256'])
                if path is not None and current() and (number, seconds) == (choice.value, time.value):
                    on_select(str(path))
                    dialog.close()
            except (OSError, ValueError, RuntimeError) as error:
                if current():
                    message.text = str(error)
            finally:
                loading['active'] = False

        with ui.row().classes('w-full flex-wrap'):
            ui.button('닫기', on_click=dialog.close).props('flat').classes('min-h-[44px]')
            ui.button('시각의 프레임 미리보기', on_click=extract).classes('min-h-[44px]').bind_enabled_from(
                loading, 'active', lambda active: not active and choice.value in sources)
            ui.button('첫 프레임 후보로 연결', on_click=connect).props('color=teal').classes('min-h-[44px]').bind_enabled_from(
                loading, 'active', lambda active: not active and 'content' in preview)
    dialog.open()
    try:
        available = await run.io_bound(_approved_sources, script, target_scene, service)
        if available is None or not current():
            dialog.close()
            return
        sources.update(available)
        choice.set_options({number: f'장면 {number} · {source[4]:g}초' for number, source in sources.items()})
        message.text = ('다른 장면의 원본을 선택하세요.' if sources else
                        '이 대본의 다른 장면에 승인된 Veo 원본이 없습니다.')
        if len(sources) == 1:
            choice.value = next(iter(sources))
    except (OSError, ValueError, RuntimeError) as error:
        if current():
            message.text = str(error)
    finally:
        loading['active'] = False
