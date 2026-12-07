"""Run the reviewed operator handoff; ordinary status/serve commands make no provider calls."""

import argparse
import asyncio
import hashlib
import json
import os
import plistlib
import signal
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from shorts_maker.services.queue_host_status import write_host_status
from shorts_maker.utils.config import PROJECT_ROOT, settings
from shorts_maker.utils.scheduler import ScheduleManager


def active_episode(manager, schedule_id):
    from shorts_maker.services.operating_budget import load_episode

    schedule = manager.get_schedule(schedule_id)
    if (not schedule or schedule.get('review_operator') != 'agent' or schedule.get('enabled')
            or schedule.get('last_result') not in {'operator_pending', 'script_review_pending'}):
        raise ValueError('에이전트 제작 대기 또는 각본 검토 중인 일정이 필요합니다.')
    return schedule, load_episode(schedule.get('last_episode_id'), schedule)


def run_scoped(manager, schedule_id, command, *, planning=False, expected_schedule_sha256=None,
               studio_request=None, request_sha256=None, revision_sha256=None):
    from shorts_maker.services.operating_budget import begin_episode, episode_environment, episode_path
    from shorts_maker.services.operating_status import schedule_sha256
    from shorts_maker.services.scheduled_script_history import current_revision_copy
    from shorts_maker.services.studio_episode_action import write_message

    lock_path = manager.filename.with_name(f'{manager.filename.name}.lock.sqlite3')
    connection = sqlite3.connect(lock_path, timeout=0, isolation_level=None)
    try:
        connection.execute('BEGIN EXCLUSIVE')
        if planning:
            schedule = manager.get_schedule(schedule_id)
            if (not schedule or schedule.get('review_operator') != 'agent' or schedule.get('enabled')
                    or schedule.get('last_result') != 'operator_pending'
                    or (expected_schedule_sha256 and schedule_sha256(schedule) != expected_schedule_sha256)):
                raise ValueError('실제 일정이 남긴 동일한 제작 대기 항목이 필요합니다.')
            manager.pending_planning_source(schedule)
            if not schedule.get('last_episode_id'):
                episode = begin_episode(schedule['id'], schedule['run_count'])
                manager.update_schedule(schedule['id'], {'last_episode_id': episode['id']})
        if revision_sha256 is not None:
            from shorts_maker.services.revision_validation import preflight, worker_command
            if planning or studio_request or command != worker_command(manager, schedule_id, revision_sha256):
                raise ValueError('수정 대본의 고정 검증 명령이 필요합니다.')
            schedule, record, *_ = preflight(manager, schedule_id, revision_sha256)
        else:
            schedule, record = active_episode(manager, schedule_id)
        generation_free_operation = None
        operation_kind = 'planning' if planning else None
        if studio_request is not None:
            from shorts_maker.services.studio_episode_action import read_request, worker_command
            request = read_request(studio_request, request_sha256)
            if (command != worker_command(studio_request, request_sha256)
                    or request.scope.schedule_id != schedule_id or request.scope.episode_id != record['id']
                    or Path(request.scope.schedules_file).resolve() != manager.filename.resolve()
                    or request.schedule_sha256 != schedule_sha256(schedule)):
                raise ValueError('변경되지 않은 회차의 고정 Studio 요청만 실행할 수 있습니다.')
            if request.operation == 'upload' and request.video_sha256 is None:
                raise ValueError('검토한 완성본의 파일 해시가 필요합니다.')
            receipt = Path(studio_request).with_suffix('.result.json')
            if receipt.exists() or receipt.is_symlink():
                raise ValueError('이미 실행 결과가 있는 요청입니다. 다시 제출하지 않습니다.')
            if request.operation in {'local_edit', 'upload'}:
                generation_free_operation = request.operation
            operation_kind = request.operation
        if schedule.get('last_youtube_id'):
            raise ValueError('비공개 완성본이 연결된 회차는 제작을 다시 실행할 수 없습니다. 완성본을 검토하세요.')
        if schedule.get('last_result') == 'script_review_pending':
            current_revision_copy(schedule)
        if generation_free_operation:
            env = {'SHORTSMAKER_EPISODE_ID': record['id'], 'PAID_PRODUCTION_ENABLED': 'false', 'MAX_VISUAL_COST_USD': '0'}
            status = {generation_free_operation: True}
        else:
            env, status = episode_environment(record)
        path = episode_path(record['id']).with_suffix('.operation.pending.json')
        audit = {'command_sha256': hashlib.sha256(json.dumps(command).encode()).hexdigest(), 'status': status}
        if operation_kind:
            audit['operation_kind'] = operation_kind
        if planning or studio_request is not None:
            audit['studio_parent_pid'] = os.getpid()
        with path.open('x') as file:
            json.dump(audit, file)
            file.flush()
            os.fsync(file.fileno())
    finally:
        connection.close()  # Release before the child takes the same scheduler lock.
    # A killed parent retains the marker. Inspect its child and provider records before recovery.
    result = subprocess.run(command, cwd=PROJECT_ROOT, env={**os.environ, **env})
    audit['returncode'] = result.returncode
    write_message(path, audit)
    if studio_request is not None:
        from shorts_maker.services.studio_episode_action import validate_receipt
        # Missing/corrupt results retain the existing episode pending gate for reconciliation.
        validate_receipt(studio_request, request_sha256)
    if revision_sha256 is not None and result.returncode:
        raise RuntimeError('검증 실행 결과 대조가 필요합니다. 대기 표식을 보존합니다.')
    path.replace(path.with_name(f'{record["id"]}.operation.{uuid.uuid4().hex}.json'))
    return result.returncode


async def serve(manager):
    def report(state='running'):
        try:
            write_host_status(manager, state)
        except (OSError, ValueError) as error:
            manager.logger.warning('Queue host status unavailable: %s', error)

    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    state = 'error'
    try:
        manager.start_scheduler()
        await manager.queue_overdue()
        manager.sync_jobs()
        report()
        print(json.dumps({'state': 'queue_only_host_running', 'pid': os.getpid(),
                          'schedules': manager.get_next_run_times()}), flush=True)
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=30)
            except asyncio.TimeoutError:
                manager.sync_jobs()
                await manager.queue_overdue()
                manager.sync_jobs()
                report()
        state = 'stopped'
    finally:
        manager.stop_scheduler()
        report(state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schedules', default='schedules.json')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('status')
    sub.add_parser('serve')
    sub.add_parser('install-host')
    for action in ('plan', '_plan', '_validate-revision', 'run', 'attach', 'resume-after-review'):
        command = sub.add_parser(action)
        command.add_argument('schedule_id')
        if action == 'plan':
            command.add_argument('--expected-schedule-sha256')
        if action == '_validate-revision':
            command.add_argument('digest')
        if action == 'run':
            command.add_argument('--validate-revision')
            command.add_argument('--studio-request')
            command.add_argument('--request-sha256')
            command.add_argument('command', nargs=argparse.REMAINDER)
        elif action in {'attach', 'resume-after-review'}:
            command.add_argument('video_path')
            if action == 'resume-after-review':
                command.add_argument('--expected-schedule-sha256', required=True)
                command.add_argument('--note', required=True)
    args = parser.parse_args()
    manager = ScheduleManager(args.schedules, queue_only=True)
    if args.action == 'install-host':
        if sys.platform != 'darwin':
            raise ValueError('이 호스트 설치 명령은 macOS 사용자 LaunchAgent용입니다.')
        label = 'com.shortsmaker.scheduler'
        path = Path.home() / 'Library' / 'LaunchAgents' / f'{label}.plist'
        definition = {
            'Label': label,
            'ProgramArguments': [str(PROJECT_ROOT / '.venv/bin/python'), str(Path(__file__).resolve()),
                                 '--schedules', str(manager.filename.resolve()), 'serve'],
            'WorkingDirectory': str(PROJECT_ROOT), 'RunAtLoad': True,
            'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 30,
            'EnvironmentVariables': {'PAID_PRODUCTION_ENABLED': 'false', 'PYTHONUNBUFFERED': '1'},
            'StandardOutPath': str(settings.logs_dir / 'scheduler_host.out.log'),
            'StandardErrorPath': str(settings.logs_dir / 'scheduler_host.err.log'),
        }
        if path.exists() and plistlib.loads(path.read_bytes()) != definition:
            raise ValueError('다른 호스트 설정이 이미 있습니다. 기존 설정부터 검토하세요.')
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open('xb') as file:
                plistlib.dump(definition, file)
        existing = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{label}'], capture_output=True)
        if existing.returncode == 0:
            print('Queue-only host already loaded:', path)
            return
        subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(path)], check=True)
        print('Installed queue-only host:', path)
    elif args.action == 'serve':
        asyncio.run(serve(manager))
    elif args.action == 'status':
        from shorts_maker.services.operating_status import operator_status
        for schedule in manager.load_schedules():
            if schedule.get('review_operator') == 'agent':
                print(json.dumps(operator_status(schedule), ensure_ascii=False))
    elif args.action == 'plan':
        from shorts_maker.services.scheduled_planning import planning_worker_command
        raise SystemExit(run_scoped(manager, args.schedule_id, planning_worker_command(manager, args.schedule_id),
                                    planning=True, expected_schedule_sha256=args.expected_schedule_sha256))
    elif args.action == '_plan':
        from shorts_maker.services.operating_budget import episode_environment, episode_path
        schedule, record = active_episode(manager, args.schedule_id)
        expected, _ = episode_environment(record)
        if (settings.google_monthly_budget_krw > int(expected['GOOGLE_MONTHLY_BUDGET_KRW'])
                or settings.openai_monthly_budget_usd > float(expected['OPENAI_MONTHLY_BUDGET_USD'])
                or settings.veo_model_id != expected['VEO_MODEL_ID']):
            raise ValueError('회차 상한이 적용된 별도 프로세스로 기획해야 합니다.')
        asyncio.run(manager._execute_pipeline(schedule, operator=True))
        current = manager.get_schedule(args.schedule_id)
        if current['last_result'] != 'script_review_pending':
            raise RuntimeError('각본 제작 중단: ' + current['last_result'])
        script_path = episode_path(record['id']).with_suffix('.script.json')
        with script_path.open('x', encoding='utf-8') as file:
            json.dump(current['last_script'], file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        print('Script awaiting editorial review:', script_path)
    elif args.action == '_validate-revision':
        from shorts_maker.services.revision_validation import execute
        execute(manager, args.schedule_id, args.digest)
    elif args.action == 'run':
        if args.validate_revision:
            from shorts_maker.services.revision_validation import worker_command
            if args.command or args.studio_request or args.request_sha256:
                raise ValueError('수정 대본 검증에는 다른 명령을 함께 지정할 수 없습니다.')
            raise SystemExit(run_scoped(manager, args.schedule_id,
                worker_command(manager, args.schedule_id, args.validate_revision), revision_sha256=args.validate_revision))
        schedule, _ = active_episode(manager, args.schedule_id)
        if schedule['last_result'] != 'script_review_pending':
            raise ValueError('회차의 기획을 완료하고 각본부터 검토하세요.')
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if not command or Path(command[0]).resolve() != Path(sys.executable).resolve():
            raise ValueError('프로젝트 Python으로 기존 제작 경로를 실행하세요.')
        if bool(args.studio_request) != bool(args.request_sha256):
            raise ValueError('회차 작업 경로와 해시를 함께 지정하세요.')
        raise SystemExit(run_scoped(manager, args.schedule_id, command,
                                   studio_request=args.studio_request, request_sha256=args.request_sha256))
    elif args.action == 'resume-after-review':
        from shorts_maker.services.operating_status import operator_status
        current = manager.resume_after_video_review(args.schedule_id, args.video_path,
            expected_schedule_sha256=args.expected_schedule_sha256, note=args.note)
        print(json.dumps(operator_status(current), ensure_ascii=False))
    elif args.action == 'attach':
        active_episode(manager, args.schedule_id)
        result = manager.record_private_review_copy(args.schedule_id, args.video_path)
        print(json.dumps({'state': 'owner_acceptance_pending',
                          'youtube_id': result['last_youtube_id']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
