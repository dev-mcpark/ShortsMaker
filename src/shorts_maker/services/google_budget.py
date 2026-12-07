"""Local, conservative monthly reserve for this app's Google visual requests."""

import json
import math
import os
import sqlite3
import sys
import uuid
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING

from shorts_maker.services.budget_calendar import GOOGLE_BUDGET_TIMEZONE
from shorts_maker.services.monthly_opening import MonthOpeningRequired, save_month_opening, saved_month_opening
from shorts_maker.services.reservation_scope import reservation_episode_id
from shorts_maker.services.visual_cost import estimated_scene_cost
from shorts_maker.utils.config import settings


# shortcut: Cloud Billing is not queried; add verified SKU reconciliation before unattended spending.
_SCHEMA = """CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, period TEXT NOT NULL, model TEXT NOT NULL,
    estimated_usd TEXT NOT NULL, reserved_krw INTEGER NOT NULL,
    status TEXT NOT NULL, created_utc TEXT NOT NULL, source_url TEXT, episode_id TEXT
)"""
_RECONCILIATION_SCHEMA = """CREATE TABLE IF NOT EXISTS no_charge_reconciliations (
    request_id TEXT PRIMARY KEY, period TEXT NOT NULL, previous_status TEXT NOT NULL,
    original_reserved_krw INTEGER NOT NULL, evidence TEXT NOT NULL, reconciled_utc TEXT NOT NULL
)"""


def _period() -> str:
    return datetime.now(GOOGLE_BUDGET_TIMEZONE).strftime("%Y-%m")


def _reserve_krw(estimated_usd: float, *, usd_krw_rate: float | None = None) -> int:
    amount = Decimal(str(estimated_usd))
    if not amount.is_finite() or amount < 0:
        raise ValueError("Google 비용 추정액은 0 이상의 유한한 값이어야 합니다.")
    rate = settings.google_usd_krw_rate if usd_krw_rate is None else usd_krw_rate
    return int((amount * Decimal(str(rate))).to_integral_value(rounding=ROUND_CEILING))


def _budget_period() -> str | None:
    period = _period() if settings.google_monthly_budget_krw is not None else None
    scoped_period = os.getenv('SHORTSMAKER_GOOGLE_BUDGET_PERIOD')
    if scoped_period is not None and scoped_period != period:
        raise RuntimeError('GOOGLE_BUDGET_EXCEEDED: 제작 중 Google 기준 월이 바뀌었습니다. 같은 회차의 잔여액을 다시 확인하세요.')
    return period


def _database_path():
    return settings.output_dir / "evaluation" / "google_budget.sqlite3"


def _connect_existing() -> sqlite3.Connection:
    # Opening an absent ledger must never reset this month's recorded spend.
    return sqlite3.connect(_database_path().resolve().as_uri() + "?mode=rw", uri=True, timeout=5)


def initialize_google_budget() -> dict:
    """Create the ledger once, after the configured opening spend is checked."""
    if _budget_period() is None:
        raise ValueError("Google 월 예산 설정을 먼저 활성화하세요.")
    if settings.google_budget_month != _period():
        raise ValueError("장부 최초 생성에는 현재 월의 Google 사용액 기준이 필요합니다.")
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(_connect_existing()) as db, db:
            db.execute(_SCHEMA)
    except (OSError, sqlite3.Error):
        path.unlink(missing_ok=True)
        raise
    return budget_status()


def _total(db: sqlite3.Connection, period: str) -> int:
    row = db.execute("SELECT COALESCE(SUM(reserved_krw), 0) FROM requests WHERE period = ?", (period,)).fetchone()
    return row[0]


def _opening_krw(db: sqlite3.Connection, period: str) -> int:
    opening = saved_month_opening(db, period)
    if opening is not None:
        return opening
    if settings.google_budget_month == period:
        return settings.google_budget_opening_krw
    if settings.google_budget_month < period:
        raise MonthOpeningRequired(period, "GOOGLE_BUDGET_EXCEEDED: 이번 달 Google 사용액 기준을 다시 설정하세요.")
    raise ValueError("Google 장부 설정 월이 현재 월보다 앞서 있습니다. 월을 확인하세요.")


def record_google_opening(period: str, amount_krw: int, evidence: str) -> None:
    with closing(_connect_existing()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if period != _budget_period() or settings.google_budget_month >= period:
            raise ValueError("현재 Google 월과 기존 사용액 설정을 다시 확인하세요.")
        save_month_opening(db, period, amount_krw, evidence)


def _check(db: sqlite3.Connection, period: str, additional_krw: int) -> int:
    used = _opening_krw(db, period) + _total(db, period)
    if used + additional_krw > settings.google_monthly_budget_krw:
        raise RuntimeError(
            f"GOOGLE_BUDGET_EXCEEDED: 이번 달 예약액 {used + additional_krw:,}원이 "
            f"프로그램 상한 {settings.google_monthly_budget_krw:,}원을 초과합니다."
        )
    return used


def google_batch_reservation_krw(estimated_usd: float, request_count: int, *,
                                usd_krw_rate: float | None = None) -> int:
    """Reserve conservatively for per-request won rounding."""
    if not math.isfinite(estimated_usd) or estimated_usd < 0:
        raise ValueError("Google 비용 추정액은 0 이상의 유한한 값이어야 합니다.")
    if not isinstance(request_count, int) or isinstance(request_count, bool) or request_count < 1:
        raise ValueError("Google 요청 수는 1 이상이어야 합니다.")
    if not estimated_usd:
        return 0
    return _reserve_krw(estimated_usd, usd_krw_rate=usd_krw_rate) + request_count - 1


def check_google_budget(estimated_usd: float, request_count: int = 1) -> None:
    """Preflight a batch before narration; each actual request reserves atomically later."""
    period = _budget_period()
    if period is None:
        return
    amount = google_batch_reservation_krw(estimated_usd, request_count)
    if not amount:
        return
    try:
        with closing(_connect_existing()) as db:
            _check(db, period, amount)
    except (OSError, sqlite3.Error) as error:
        raise RuntimeError("GOOGLE_BUDGET_EXCEEDED: 비용 장부에 접근할 수 없습니다.") from error


def reserve_google_output(mode: str, model: str, duration_seconds: int = 0,
                          *, source_url: str | None = None) -> str | None:
    """Persist one model-priced request before sending it; failed calls stay reserved."""
    if source_url is not None and not isinstance(source_url, str):
        raise ValueError("Google 요청 출처는 URL 문자열이어야 합니다.")
    if source_url is not None:
        source_url = source_url.strip() or None
    estimate = estimated_scene_cost(mode, model, duration_seconds)
    period = _budget_period()
    if period is None:
        return None
    amount = _reserve_krw(estimate)
    request_id = uuid.uuid4().hex
    try:
        with closing(_connect_existing()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _check(db, period, amount)
            columns = {column[1] for column in db.execute("PRAGMA table_info(requests)")}
            if "source_url" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN source_url TEXT")
            episode_id = reservation_episode_id(db, columns)
            db.execute(
                "INSERT INTO requests (id, period, model, estimated_usd, reserved_krw, status, created_utc, source_url, episode_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request_id, period, model, str(estimate), amount, "reserved",
                 datetime.now(timezone.utc).isoformat(), source_url, episode_id),
            )
            # Acquiring the ledger lock or writing the row can outlast the initial month check.
            if _budget_period() != period:
                raise RuntimeError("GOOGLE_BUDGET_EXCEEDED: 예약 중 Google 기준 월이 바뀌었습니다. 새 월 잔여액을 다시 확인하세요.")
    except (OSError, sqlite3.Error) as error:
        raise RuntimeError("GOOGLE_BUDGET_EXCEEDED: 비용 장부에 접근할 수 없습니다.") from error
    return request_id


def mark_google_result(request_id: str | None, status: str) -> bool:
    if request_id is None:
        return True
    try:
        with closing(_connect_existing()) as db, db:
            return db.execute(
                "UPDATE requests SET status = ? WHERE id = ? AND status != 'no_charge_verified'",
                (status, request_id),
            ).rowcount == 1
    except (OSError, sqlite3.Error):
        return False  # The existing reservation still counts if its status cannot be updated.


def reconcile_google_no_charge(request_ids: list[str], evidence: str) -> int:
    """Release verified unbilled failed requests while preserving their original reserves."""
    period = _budget_period()
    if period is None or not request_ids or len(set(request_ids)) != len(request_ids):
        raise ValueError("현재 월의 서로 다른 Google 요청 ID가 필요합니다.")
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("미청구 확인 근거가 필요합니다.")
    released = 0
    try:
        with closing(_connect_existing()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _opening_krw(db, period)
            rows = db.execute(
                f"SELECT id, period, status, reserved_krw FROM requests "
                f"WHERE id IN ({','.join('?' for _ in request_ids)})", request_ids,
            ).fetchall()
            if (len(rows) != len(request_ids) or any(
                row_period != period or status not in {"not_submitted_dns_failure", "provider_limited"}
                or reserved <= 0 for _, row_period, status, reserved in rows
            )):
                raise ValueError("미청구 확인 대상은 이번 달의 제출 전 실패 또는 공급자 제한 예약이어야 합니다.")
            db.execute(_RECONCILIATION_SCHEMA)
            now = datetime.now(timezone.utc).isoformat()
            for request_id, row_period, status, reserved in rows:
                db.execute(
                    "INSERT INTO no_charge_reconciliations VALUES (?, ?, ?, ?, ?, ?)",
                    (request_id, row_period, status, reserved, evidence.strip(), now),
                )
                db.execute(
                    "UPDATE requests SET reserved_krw = 0, status = 'no_charge_verified' WHERE id = ?",
                    (request_id,),
                )
                released += reserved
    except (OSError, sqlite3.Error) as error:
        raise RuntimeError("GOOGLE_BUDGET_EXCEEDED: 비용 장부의 미청구 확인을 저장할 수 없습니다.") from error
    return released


def budget_status() -> dict:
    """Show local reserves and the manually entered opening spend, never billed cost."""
    period = _budget_period()
    if period is None:
        return {"enabled": False}
    try:
        with closing(_connect_existing()) as db:
            local = _total(db, period)
            opening = _opening_krw(db, period)
            by_model = dict(db.execute(
                "SELECT model, SUM(reserved_krw) FROM requests WHERE period = ? GROUP BY model", (period,),
            ).fetchall())
            by_status = {status: {"requests": count, "reserved_krw": reserved}
                         for status, count, reserved in db.execute(
                             "SELECT status, COUNT(*), SUM(reserved_krw) FROM requests "
                             "WHERE period = ? GROUP BY status", (period,),
                         )}
            by_source = dict(db.execute(
                "SELECT source_url, SUM(reserved_krw) FROM requests "
                "WHERE period = ? AND source_url IS NOT NULL GROUP BY source_url", (period,),
            )) if "source_url" in {column[1] for column in db.execute("PRAGMA table_info(requests)")} else {}
            reconciled = db.execute(
                "SELECT COALESCE(SUM(original_reserved_krw), 0) FROM no_charge_reconciliations "
                "WHERE period = ?", (period,),
            ).fetchone()[0] if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'no_charge_reconciliations'"
            ).fetchone() else 0
    except (OSError, sqlite3.Error) as error:
        raise RuntimeError("GOOGLE_BUDGET_EXCEEDED: 비용 장부에 접근할 수 없습니다. 기존 장부와 월 사용 기준을 확인·복구하세요.") from error
    used = opening + local
    return {"enabled": True, "period": period,
            "budget_krw": settings.google_monthly_budget_krw,
            "opening_krw": opening,
            "local_reserved_krw": local,
            "reserved_by_model_krw": by_model,
            "reserved_by_source_krw": by_source,
            "unattributed_reserved_krw": local - sum(by_source.values()),
            "verified_no_charge_krw": reconciled,
            "requests_by_status": by_status,
            "remaining_krw": max(0, settings.google_monthly_budget_krw - used),
            "usd_krw_reserve_rate": settings.google_usd_krw_rate}


if __name__ == "__main__":
    print(json.dumps(initialize_google_budget() if sys.argv[1:] == ["--init"] else budget_status(),
                     ensure_ascii=False))
