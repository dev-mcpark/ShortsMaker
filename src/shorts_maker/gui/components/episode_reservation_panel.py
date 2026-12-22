"""Read-only details for the conservative difference from an episode baseline."""

import sqlite3
from collections import Counter
from functools import partial

from nicegui import run, ui

from shorts_maker.gui.components.common.safe_ui import safe_refresh
from shorts_maker.services.operating_budget import archived_episode_reservation_snapshot, episode_reservation_csv


GOOGLE_STATUS = {
    'reserved': '예약됨',
    'completed': '완료',
    'succeeded': '완료',
    'saved': '저장됨',
    'failed': '실패',
    'unknown': '결과 미확인',
    'provider_limited': '공급자 제한',
    'not_submitted_dns_failure': '제출 전 DNS 실패',
    'no_charge_verified': '미청구 확인',
}


def _format_amount(provider: str, reserved: int) -> str:
    return f'₩{reserved:,}' if provider == 'google' else f'${reserved / 1_000_000:.6f}'


def render_episode_reservation_panel(read_snapshot, *, archived: bool = False):
    snapshot = None
    error = ''
    loading = {'value': False}

    @ui.refreshable
    def details():
        if loading['value']:
            ui.label('장부를 읽는 중…').classes('text-xs text-slate-300').props('role=status')
        elif error:
            ui.label(error).classes('text-xs text-amber-200 break-words').props('role=alert')
        elif snapshot is not None:
            scope_totals = Counter()
            if not archived:
                for request in snapshot['requests']:
                    scope_totals[request['provider'], request['scope']] += request['reserved']
            for provider, name in (('google', 'Google · 미국 태평양 시간'), ('openai', 'OpenAI · UTC')):
                ui.label(name).classes('text-xs font-semibold text-slate-200')
                rows = snapshot['summary'][provider]
                if rows and not archived:
                    amounts = (f'{label} {_format_amount(provider, scope_totals[provider, scope])}'
                               for scope, label in (('this_episode', '이 회차'), ('other_episode', '다른 회차'),
                                                    ('unattributed', '귀속 미기록')))
                    ui.label(' · '.join(amounts)).classes('text-xs text-teal-200 break-words')
                if not rows:
                    ui.label('이 회차로 귀속이 기록된 예약 없음' if archived else '기준 이후 새 예약 없음').classes('text-xs text-slate-400')
                for row in rows:
                    amount = _format_amount(provider, row['reserved'])
                    status = GOOGLE_STATUS.get(row['status'], row['status']) if provider == 'google' else '결과 미기록'
                    day = row['day'] or '날짜 확인 필요'
                    tail = f'{row["model"]} · {status} · {row["requests"]}건 · {amount}'
                    ui.label(f'장부 월 {row["period"]} · {day} · {tail}').classes('text-xs text-slate-300 break-words')
            if snapshot['requests']:
                ui.button('비용 대조용 요청 CSV 내려받기', on_click=download).props('flat icon=download').classes('min-h-[44px]')

    def download():
        if snapshot is not None and not view.is_deleted:
            ui.download.content(episode_reservation_csv(snapshot),
                f'episode-reservations-{snapshot["episode_id"]}.csv', media_type='text/csv')

    async def refresh():
        nonlocal error, snapshot
        if view.is_deleted or loading['value']:
            return
        snapshot, error = None, ''
        loading['value'] = True
        safe_refresh(details)
        try:
            snapshot = await run.io_bound(read_snapshot)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as failure:
            error = f'예약 내역 확인 필요 · {failure}'
        finally:
            loading['value'] = False
            if not view.is_deleted:
                safe_refresh(details)

    with ui.expansion('회차 예약 내역', icon='list_alt').classes('w-full min-w-0') as view:
        if archived:
            ui.label('장부에서 이 회차에 귀속된 요청만 조회합니다. 귀속이 기록되지 않은 예전 요청의 비용은 공급자 보고서와 별도로 대조하세요.').classes(
                'text-xs text-slate-400')
        else:
            ui.label('이 회차가 시작된 뒤 장부에 추가된 요청입니다. 다른 앱 작업의 예약도 포함될 수 있습니다.').classes('text-xs text-slate-400')
            ui.label('CSV의 귀속 값은 이 회차(this_episode), 다른 회차(other_episode), 미기록(unattributed)입니다.').classes('text-xs text-slate-400')
        ui.label('날짜는 공급자별 시간대의 예약일이며 요청 ID는 앱 장부 번호입니다. 실제 사용일과 청구액은 공급자 보고서에서 확인하세요.').classes(
            'text-xs text-slate-400')
        ui.button('예약 내역 조회', on_click=refresh).props('flat icon=refresh').classes(
            'min-h-[44px]').bind_enabled_from(loading, 'value', lambda value: not value)
        details()
    return refresh


def render_archived_reservation_browser(manager, runs):
    available = {str(index): run for index, run in enumerate(runs)
                 if run.get('archived_reservation_sha256') and type(run.get('run_count')) is int}
    if not available:
        return

    @ui.refreshable
    def selected():
        if run := available.get(choice.value):
            render_episode_reservation_panel(partial(
                archived_episode_reservation_snapshot, manager, run['schedule_id'], run['run_count'],
                expected_run_sha256=run['archived_reservation_sha256']), archived=True)

    with ui.column().classes('w-full px-4 gap-2'):
        choice = ui.select(
            {key: f'{run["name"]} · 회차 {run["run_count"]} · {run.get("scheduled_for") or run.get("last_run", "")}'
             for key, run in available.items()},
            label='지난 회차 예약 내역 검색', with_input=True, on_change=lambda _: safe_refresh(selected),
        ).props('outlined dark clearable').classes('w-full')
        selected()
