import sqlite3
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app.deps import get_current_user_id, get_db
from app.repositories import accounts as accounts_repo
from app.repositories import bank_sync as bank_sync_repo
from app.repositories import committed_purchases as purchases_repo
from app.repositories import debts as debts_repo
from app.repositories import income_events as income_repo
from app.repositories import obligations as obligations_repo
from app.repositories import settings as settings_repo
from app.repositories import snapshots as snapshots_repo
from app.repositories import transactions as transactions_repo
from app.security import SESSION_COOKIE_NAME, get_valid_session
from app.services import calc
from app.services import dates
from app.services import match_suggest
from app.services import narrative
from app.services import runway
from app.sparkline import build_sparkline_svg
from app.templating import templates

router = APIRouter()

SPARKLINE_DAYS = 30


def _row_age(row: sqlite3.Row) -> timedelta | None:
    """None when updated_at can't be read (only reachable via a restored backup --
    see dates.parse_db_timestamp). Callers treat unknown as stale, but must not
    invent a number for it: claiming a precise age the data doesn't support is the
    one thing this app never does with a figure it shows."""
    updated_at = dates.parse_db_timestamp(row["updated_at"])
    if updated_at is None:
        return None
    return datetime.now(timezone.utc) - updated_at


def _stale_rows(rows: list[tuple[str, sqlite3.Row]], threshold_days: int) -> list[dict]:
    """Rows whose updated_at is older than the threshold, oldest first.
    An unreadable timestamp counts as stale and sorts first, without a made-up age."""
    threshold = timedelta(days=threshold_days)
    aged = []
    for kind, row in rows:
        age = _row_age(row)
        if age is None or age > threshold:
            aged.append((kind, row, age))
    aged.sort(key=lambda triple: -(triple[2].total_seconds() if triple[2] is not None else float("inf")))
    return [
        {
            "kind": kind,
            "id": row["id"],
            "name": row["name"],
            "days": age.days if age is not None else None,
            "balance_cents": row["balance_cents"],
        }
        for kind, row, age in aged
    ]


def _account_as_of(row: sqlite3.Row, bank_dates: dict[int, int]) -> datetime | None:
    """Bank-linked cash uses SimpleFIN's balance-date. accounts.updated_at moves
    when a sync writes the same stale figure again, so it cannot vouch for the
    bank having actually refreshed."""
    bank_ts = bank_dates.get(row["id"])
    if bank_ts:
        try:
            return datetime.fromtimestamp(int(bank_ts), tz=timezone.utc)
        except (OverflowError, OSError, ValueError, TypeError):
            pass
    return dates.parse_db_timestamp(row["updated_at"])


def _stale_accounts(
    accounts: list[sqlite3.Row], bank_dates: dict[int, int], threshold_days: int
) -> list[dict]:
    threshold = timedelta(days=threshold_days)
    aged = []
    for row in accounts:
        as_of = _account_as_of(row, bank_dates)
        age = None if as_of is None else datetime.now(timezone.utc) - as_of
        if age is None or age > threshold:
            aged.append((row, age, row["id"] in bank_dates))
    aged.sort(key=lambda triple: -(triple[1].total_seconds() if triple[1] is not None else float("inf")))
    return [
        {
            "kind": "account",
            "id": row["id"],
            "name": row["name"],
            "days": age.days if age is not None else None,
            "balance_cents": row["balance_cents"],
            "from_bank": from_bank,
        }
        for row, age, from_bank in aged
    ]


def _balance_freshness(
    accounts: list[sqlite3.Row], bank_dates: dict[int, int], threshold_days: int
) -> dict:
    """Whether the headline number has a basis to be shown at full confidence.

    Safe-to-spend is cash on hand minus reserved commitments. Debt balances do
    not enter that number — only minimum payments do — so an old debt balance
    must not mute the headline or claim the number is running on old cash.
    Linked cash accounts use the bank's own balance-date; unlinked accounts
    still use updated_at.
    """
    stale = _stale_accounts(accounts, bank_dates, threshold_days)
    if not stale:
        return {"is_stale": False}
    # Sparkline dashing uses the last day an account balance actually changed.
    # A snapshot can still shift from a bill rolling into the reserved window
    # with no balance edit; that is not itemized further here.
    freshest = None
    for row in accounts:
        as_of = _account_as_of(row, bank_dates)
        if as_of is not None and (freshest is None or as_of > freshest):
            freshest = as_of
    return {
        "is_stale": True,
        "stale_oldest_days": stale[0]["days"],
        "stale_rows": stale,
        "last_real_update_date": freshest.date().isoformat() if freshest else None,
    }


def _bar_pct(amount_cents: int, denom_cents: int) -> float:
    if denom_cents <= 0:
        return 0.0
    return round(max(amount_cents, 0) / denom_cents * 100, 2)


def _composition_bar(
    cash_on_hand_cents: int,
    reserved_cash_cents: int,
    obligations_reserved_cents: int,
    debts_reserved_cents: int,
    purchases_reserved_cents: int,
    safe_to_spend_cents: int,
    is_stale: bool,
) -> dict:
    """Percentages for the composition bar (design/UI_AUDIT.md A3) — presentational
    derivation of numbers calc.py already produces, not a new calculation. Two
    shapes, matching design/STATE_SPEC.md: healthy/stale get a 4-segment
    bills/debts/purchases/free bar (denominator = cash on hand, since those four
    always sum to it exactly); negative gets a 2-segment covered/not-covered bar
    (denominator = reserved cash, since cash on hand no longer covers it). Stale
    wins over negative (design/STATE_SPEC.md) — an untrustworthy number must not
    also read as alarming, so a stale-and-negative balance still gets the
    4-segment shape, same as _balance_freshness's sibling suppressions in the
    hero markup."""
    if safe_to_spend_cents < 0 and not is_stale:
        denom = max(reserved_cash_cents, 1)
        return {
            "bar_negative": True,
            "covered_pct": _bar_pct(cash_on_hand_cents, denom),
            "uncovered_pct": _bar_pct(-safe_to_spend_cents, denom),
        }
    denom = max(cash_on_hand_cents, 1)
    return {
        "bar_negative": False,
        "bills_pct": _bar_pct(obligations_reserved_cents, denom),
        "debts_pct": _bar_pct(debts_reserved_cents, denom),
        "purchases_pct": _bar_pct(purchases_reserved_cents, denom),
        "free_pct": _bar_pct(safe_to_spend_cents, denom),
        # Clamped for display only -- a stale-and-actually-negative balance still
        # gets the 4-segment shape (stale wins), but "Free -$1,744.00" reads as
        # nonsense. The real number is never hidden: it's still the headline
        # figure and the callout above says the balances are old.
        "free_display_cents": max(safe_to_spend_cents, 0),
    }


def _negative_crossing_narrative(
    conn: sqlite3.Connection,
    user_id: int,
    today: date,
    window_end: str,
    cash_on_hand_cents: int,
    debt_priority_rows: list[sqlite3.Row],
    paycheck: sqlite3.Row | None,
) -> str | None:
    """STATE_SPEC.md's fuller negative-state sentence ("Verizon clears Friday and
    takes you under... paycheck lands Sat 12 Sep") -- deliberately not done in §1.3,
    since it needs new logic to identify *which* upcoming item actually pushes the
    balance under, not just that it's under. Walks every dated reserved item in
    due-date order, subtracting from cash on hand, and returns the one whose
    subtraction first takes the running total negative. Presentational derivation
    of calc.py's own inputs (same reasoning as _composition_bar above) -- reuses
    debt_priority_rows the caller already computed instead of re-querying debts.
    Returns None when nothing dated in the window actually crosses zero (e.g.
    already negative before any of them), so the caller can fall back to the
    existing narrower sentence."""
    items: list[tuple[str, str, int]] = []
    for row in obligations_repo.list_obligations(conn, user_id):
        if not row["is_paid"] and row["due_date"] and row["due_date"] <= window_end:
            items.append((row["due_date"], row["name"], row["amount_cents"]))
    for row in debt_priority_rows:
        if row["next_due_date"] and row["next_due_date"] <= window_end and row["minimum_payment_cents"] > 0:
            items.append((row["next_due_date"], row["name"], row["minimum_payment_cents"]))
    for row in purchases_repo.list_purchases(conn, user_id):
        if row["status"] in ("ordered", "arrived", "partially_paid"):
            # Always reserved regardless of any deadline -- treat as already due.
            due_date = row["payment_deadline"] or today.isoformat()
            items.append((due_date, row["name"], row["remaining_cents"]))
        elif row["status"] == "planned" and row["payment_deadline"] and row["payment_deadline"] <= window_end:
            items.append((row["payment_deadline"], row["name"], row["remaining_cents"]))

    items.sort(key=lambda item: item[0])
    running = cash_on_hand_cents
    crossing: tuple[str, str] | None = None
    for due_date, name, amount_cents in items:
        running -= amount_cents
        if running < 0:
            crossing = (due_date, name)
            break
    if crossing is None:
        return None

    due_date, name = crossing
    when = dates.human_date(due_date, today)
    if due_date < today.isoformat():
        sentence = f"{name} was due {when} and is still uncovered."
    else:
        sentence = f"{name} clears {when} and takes you under."
    if paycheck is not None:
        sentence += f" Paycheck lands {dates.human_date(paycheck['expected_date'], today)}."
    return sentence


def _debt_priority_reason(top_debt: sqlite3.Row) -> str:
    """Explains why the top row of the debt-priority table ranked first, mirroring
    calc.py::debt_priority's own tiering without duplicating its sort — a debt is
    tier B (paid off by due date, not balance-risk order) exactly when
    interest_status == 'not_accruing' or is_flexible_payment; tier A is ranked by
    APR descending, with unknown APR sorted as maximally risky (UI_AUDIT A7)."""
    if top_debt["priority"] != 0:
        return "manually prioritized"
    if top_debt["interest_status"] == "not_accruing":
        return "not accruing interest"
    if top_debt["is_flexible_payment"]:
        return "flexible payment"
    if top_debt["apr_bps"] is None:
        return "APR unknown — treated as highest risk"
    return "highest APR, accruing"


def _ensure_todays_snapshot(db: sqlite3.Connection, user_id: int, today: date) -> None:
    """Auto-captures today's snapshot on first dashboard view of the day, so the
    trend sparkline builds up on its own — no separate "go click capture" step."""
    existing = db.execute(
        "SELECT 1 FROM snapshots WHERE user_id = ? AND snapshot_date = ?",
        (user_id, today.isoformat()),
    ).fetchone()
    if existing is None:
        values = calc.snapshot_values(db, user_id, today)
        snapshots_repo.upsert_snapshot(db, user_id, today.isoformat(), values)
        db.commit()


def build_dashboard_context(db: sqlite3.Connection, user_id: int) -> dict:
    """Everything the dashboard shows, computed fresh from the DB. Shared by the full
    page (GET /) and by app/routers/quick_actions.py, which re-renders just the summary
    partial after each quick action so safe-to-spend visibly updates without a full
    page reload — the whole point of the 'Today' quick-actions screen is rapid repeated
    actions without losing your place."""
    today = date.today()
    window_end = calc.reserved_window_end(db, user_id, today)
    accounts = accounts_repo.list_accounts(db, user_id)
    is_first_run = len(accounts) == 0

    _ensure_todays_snapshot(db, user_id, today)

    recent_snapshots = list(reversed(snapshots_repo.list_snapshots(db, user_id, limit=SPARKLINE_DAYS)))
    sparkline_points = [(s["snapshot_date"], s["safe_to_spend_cents"]) for s in recent_snapshots]

    safe_to_spend_cents = calc.safe_to_spend(db, user_id, today)
    trend_delta_cents = None
    if len(recent_snapshots) >= 2:
        trend_delta_cents = safe_to_spend_cents - recent_snapshots[0]["safe_to_spend_cents"]

    change_narrative = narrative.build_change_narrative(db, user_id, today)

    debt_priority_rows = calc.debt_priority(db, user_id)
    debt_payoffs = {
        debt["id"]: calc.debt_payoff_projection(
            debt["balance_cents"], debt["apr_bps"], debt["minimum_payment_cents"], debt["interest_status"]
        )
        for debt in debt_priority_rows
    }

    saved_settings = settings_repo.get_all(db, user_id)
    stale_threshold_days = int(
        saved_settings.get("stale_balance_threshold_days", calc.DEFAULT_SETTINGS["stale_balance_threshold_days"])
    )
    bank_dates = bank_sync_repo.latest_applied_balance_dates(db, user_id)
    freshness = _balance_freshness(accounts, bank_dates, stale_threshold_days)
    # Coarse-tracking debts stay exempt: a high-churn card is only updated
    # statement to statement, and its balance still does not feed safe-to-spend.
    stale_debts = _stale_rows(
        [("debt", row) for row in debts_repo.list_debts(db, user_id) if not row["coarse_tracking"]],
        stale_threshold_days,
    )

    cash_on_hand_cents = calc.cash_on_hand(db, user_id)
    reserved_cash_cents = calc.reserved_cash(db, user_id, window_end)
    obligations_reserved_cents = calc.obligations_reserved(db, user_id, window_end)
    debts_reserved_cents = calc.debts_reserved(db, user_id, window_end)
    purchases_reserved_cents = calc.committed_purchases_reserved(db, user_id, window_end)
    composition_bar = _composition_bar(
        cash_on_hand_cents, reserved_cash_cents, obligations_reserved_cents,
        debts_reserved_cents, purchases_reserved_cents, safe_to_spend_cents,
        freshness["is_stale"],
    )

    today_iso = today.isoformat()
    overdue_bills = [
        row for row in obligations_repo.list_obligations(db, user_id) if row["due_date"] < today_iso
    ]
    overdue_income = [
        row for row in income_repo.list_income_events(db, user_id) if row["expected_date"] < today_iso
    ]
    all_debts = debts_repo.list_debts(db, user_id)
    incomplete_debts = [
        row for row in all_debts
        if row["minimum_payment_cents"] == 0 or row["next_due_date"] is None
    ]
    incomplete_ids = {row["id"] for row in incomplete_debts}
    # A debt with no minimum is already listed as incomplete, with a form that
    # sets both the minimum and the due date. Don't also ask for a date alone.
    overdue_debts = [
        row for row in all_debts
        if row["id"] not in incomplete_ids and row["next_due_date"] and row["next_due_date"] < today_iso
    ]
    bank_errors = [
        row for row in bank_sync_repo.list_connections(db, user_id)
        if row["status"] == "error" or row["last_error"]
    ]
    unmatched_transactions = bank_sync_repo.list_unmatched_transactions(db, user_id)
    open_bills = obligations_repo.list_obligations(db, user_id)
    open_purchases = purchases_repo.list_purchases(db, user_id)
    annotated_unmatched = match_suggest.annotate_transactions(
        unmatched_transactions, open_bills, open_purchases
    )
    pending_bank_transactions = [row for row in annotated_unmatched if row["pending"]]
    posted_unmatched = [row for row in annotated_unmatched if not row["pending"]]
    unmatched_bank_count = len(posted_unmatched)
    inbox_preview = posted_unmatched[:5]
    pending_spend_cents = sum(-row["amount_cents"] for row in pending_bank_transactions)
    auto_apply_max_change_cents = int(
        saved_settings.get(
            "bank_sync_auto_apply_max_change_cents",
            calc.DEFAULT_SETTINGS["bank_sync_auto_apply_max_change_cents"],
        )
    )
    pending_reviews = _pending_balance_reviews(db, user_id, auto_apply_max_change_cents)
    needs_catchup = bool(
        overdue_bills or overdue_income or overdue_debts or incomplete_debts
        or bank_errors or unmatched_bank_count or pending_bank_transactions
        or stale_debts or pending_reviews
    )

    connections = bank_sync_repo.list_connections(db, user_id)
    cash_runway = runway.build_runway(db, user_id, today)
    paycheck = calc.next_paycheck(db, user_id, today)
    negative_crossing_narrative = None
    if safe_to_spend_cents < 0 and not freshness["is_stale"]:
        negative_crossing_narrative = _negative_crossing_narrative(
            db, user_id, today, window_end, cash_on_hand_cents, debt_priority_rows, paycheck
        )

    return {
        **freshness,
        **composition_bar,
        "is_first_run": is_first_run,
        "cash_on_hand_cents": cash_on_hand_cents,
        "total_debt_cents": calc.total_debt(db, user_id),
        "net_position_cents": calc.net_position(db, user_id),
        "reserved_cash_cents": reserved_cash_cents,
        "obligations_reserved_cents": obligations_reserved_cents,
        "debts_reserved_cents": debts_reserved_cents,
        "purchases_reserved_cents": purchases_reserved_cents,
        "safe_to_spend_cents": safe_to_spend_cents,
        "forecast_position_cents": calc.forecast_position(db, user_id, today),
        "next_paycheck": paycheck,
        "next_due_payment": calc.next_due_payment(db, user_id),
        "negative_crossing_narrative": negative_crossing_narrative,
        "debt_priority": debt_priority_rows,
        "debt_payoffs": debt_payoffs,
        "debt_priority_reason": _debt_priority_reason(debt_priority_rows[0]) if debt_priority_rows else None,
        "sparkline_svg": build_sparkline_svg(sparkline_points, last_real_date=freshness.get("last_real_update_date")),
        "trend_delta_cents": trend_delta_cents,
        "trend_days": len(recent_snapshots),
        "change_narrative": change_narrative,
        "today_iso": today_iso,
        "overdue_bills": overdue_bills,
        "overdue_income": overdue_income,
        "overdue_debts": overdue_debts,
        "incomplete_debts": incomplete_debts,
        "stale_debts": stale_debts,
        "rail_stale": bool(freshness["is_stale"] or stale_debts),
        "bank_errors": bank_errors,
        "unmatched_bank_count": unmatched_bank_count,
        "pending_bank_transactions": pending_bank_transactions,
        "pending_spend_cents": pending_spend_cents,
        "inbox_preview": inbox_preview,
        "pending_reviews": pending_reviews,
        "needs_catchup": needs_catchup,
        "bank_connections": connections,
        "cash_runway": cash_runway,
        "rail_accounts": accounts,
        "protected_floor_cents": int(
            saved_settings.get(
                "protected_savings_floor_cents",
                calc.DEFAULT_SETTINGS["protected_savings_floor_cents"],
            )
        ),
    }


def _pending_balance_reviews(
    db: sqlite3.Connection, user_id: int, threshold_cents: int
) -> list[dict]:
    """Unapplied bank balances, named for Today. A jump over the auto-apply
    threshold is the usual reason a row is still sitting here."""
    reviews = []
    for staging in bank_sync_repo.list_unapplied_staging_for_user(db, user_id):
        if staging["account_id"] is not None:
            target = accounts_repo.get_account(db, user_id, staging["account_id"])
            kind = "account"
        elif staging["debt_id"] is not None:
            target = debts_repo.get_debt(db, user_id, staging["debt_id"])
            kind = "debt"
        else:
            continue
        if target is None:
            continue
        delta = staging["synced_balance_cents"] - target["balance_cents"]
        reviews.append({
            "connection_id": staging["bank_connection_id"],
            "connection_label": staging["connection_label"],
            "name": target["name"],
            "kind": kind,
            "old_balance_cents": target["balance_cents"],
            "synced_balance_cents": staging["synced_balance_cents"],
            "delta_cents": delta,
            "threshold_cents": threshold_cents,
            "over_threshold": abs(delta) > threshold_cents,
        })
    return reviews


@router.get("/today")
def today_page():
    """PWA shortcuts and push notifications point at /today. The dashboard itself
    lives at /, so this is only a landing alias."""
    return RedirectResponse(url="/", status_code=303)


@router.get("/")
def dashboard(
    request: Request,
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    session = get_valid_session(db, request.cookies[SESSION_COOKIE_NAME])
    context = build_dashboard_context(db, user_id)
    context["csrf_token"] = session["csrf_secret"]
    context["quick_accounts"] = accounts_repo.list_accounts(db, user_id)
    context["quick_debts"] = debts_repo.list_debts(db, user_id)
    context["quick_purchases"] = purchases_repo.list_purchases(db, user_id)
    context["quick_bills"] = obligations_repo.list_obligations(db, user_id)
    context["quick_income_events"] = income_repo.list_income_events(db, user_id)
    context["quick_purchase_categories"] = purchases_repo.list_distinct_categories(db, user_id)
    context["spending_categories"] = transactions_repo.list_distinct_spending_categories(db, user_id)
    return templates.TemplateResponse(request, "dashboard.html", context)
