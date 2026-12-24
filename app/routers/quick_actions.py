"""The 'Update today' quick-action forms on the dashboard. Every route here mutates
one thing, then returns a small confirmation fragment *plus* an out-of-band refresh
of the dashboard summary (safe-to-spend, sparkline, debt priority, etc.) so the
numbers visibly update in place — no navigation, no losing your scroll position.
This is the whole point of this screen: rapid repeated real-life actions (update a
balance, log a purchase, mark a bill paid) without feeling like you're editing a
database table.
"""
import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.deps import get_csrf_token, get_current_user_id, get_db, verify_csrf_token
from app.forms import parse_target
from app.money import format_cents, parse_dollars_to_cents
from app.repositories import accounts as accounts_repo
from app.repositories import committed_purchases as purchases_repo
from app.repositories import debts as debts_repo
from app.repositories import income_events as income_repo
from app.repositories import obligations as obligations_repo
from app.routers.dashboard import build_dashboard_context
from app.repositories import bank_sync as bank_sync_repo
from app.routers.bank import sync_one_connection
from app.services import bank_transactions, bills, payments, spending, whatif
from app.templating import templates

router = APIRouter(prefix="/today")


def _summary_fragment(request: Request, db: sqlite3.Connection, user_id: int) -> str:
    context = build_dashboard_context(db, user_id)
    # The stale-balance alert now embeds its own inline quick-update forms (PLAN.md
    # §3's reconciliation-screen item), so csrf_token has to ride along on every OOB
    # refresh too, not just the full-page render (dashboard.py sets it there
    # separately since build_dashboard_context itself stays request-agnostic).
    context["csrf_token"] = get_csrf_token(request, db)
    return templates.get_template("partials/_dashboard_summary.html").render(
        {"request": request, **context}
    )


def _response(request: Request, db: sqlite3.Connection, user_id: int, confirmation: str) -> HTMLResponse:
    return HTMLResponse(confirmation + _summary_fragment(request, db, user_id))


def _schedule_fragment(request: Request, db: sqlite3.Connection, user_id: int) -> str:
    """The bill and income quick lists sit outside #dashboard-summary so a typed
    form elsewhere on Today is not wiped. A catch-up action still has to refresh
    them, or the list keeps showing the due date from before the tap."""
    context = {
        "request": request,
        "csrf_token": get_csrf_token(request, db),
        "today_iso": date.today().isoformat(),
        "quick_bills": obligations_repo.list_obligations(db, user_id),
        "quick_income_events": income_repo.list_income_events(db, user_id),
        "oob": True,
    }
    bills = templates.get_template("partials/_quick_bills.html").render(context)
    income = templates.get_template("partials/_quick_income.html").render(context)
    return bills + income


def _schedule_response(request: Request, db: sqlite3.Connection, user_id: int) -> HTMLResponse:
    return HTMLResponse(_summary_fragment(request, db, user_id) + _schedule_fragment(request, db, user_id))


@router.post("/spent", dependencies=[Depends(verify_csrf_token)])
def quick_record_spending(
    request: Request,
    amount: str = Form(...),
    memo: str = Form(""),
    category: str = Form(""),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    """Event capture for money that already left, before the next bank sync.
    Debits the default account so safe-to-spend moves now. The next absolute
    bank balance replaces that interim debit."""
    amount_cents = parse_dollars_to_cents(amount)
    if amount_cents <= 0:
        return _response(
            request, db, user_id,
            '<p class="alert alert--error">Enter a positive amount.</p>',
        )
    recorded = spending.record_manual_spending(db, user_id, amount_cents, memo, category)
    if not recorded:
        return _response(
            request, db, user_id,
            '<p class="alert alert--error">Add an account before logging a spend.</p>',
        )
    db.commit()
    return _response(request, db, user_id, '<p class="alert alert--success">Spend recorded.</p>')


@router.post("/sync", dependencies=[Depends(verify_csrf_token)])
def quick_sync_banks(
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    """Same pull as Bank Sync, started from Today. A finished sync lands on the
    review screen when a balance is waiting, otherwise back on Today."""
    connections = bank_sync_repo.list_connections(db, user_id)
    if not connections:
        return RedirectResponse(url="/bank/connect", status_code=303)
    synced_id = None
    saw_cooldown = False
    for connection in connections:
        outcome = sync_one_connection(db, user_id, connection["id"])
        if outcome == "synced":
            synced_id = connection["id"]
        elif outcome == "cooldown":
            saw_cooldown = True
    if synced_id is not None and bank_sync_repo.list_unapplied_staging(db, user_id, synced_id):
        return RedirectResponse(url=f"/bank/{synced_id}/review", status_code=303)
    if synced_id is not None:
        return RedirectResponse(url="/", status_code=303)
    if saw_cooldown:
        return RedirectResponse(url="/?sync=recent", status_code=303)
    return RedirectResponse(url="/", status_code=303)


@router.post("/inbox-spend/{staging_id}", dependencies=[Depends(verify_csrf_token)])
def quick_inbox_spend(
    request: Request,
    staging_id: int,
    category: str = Form(""),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    recorded = bank_transactions.record_as_spending(db, user_id, staging_id, category)
    if not recorded:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    db.commit()
    return _response(request, db, user_id, "")


@router.post("/inbox-match/{staging_id}", dependencies=[Depends(verify_csrf_token)])
def quick_inbox_match(
    request: Request,
    staging_id: int,
    target: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    target_type, target_id = parse_target(target, ("obligation", "purchase"))
    try:
        if target_type == "obligation":
            matched = bank_transactions.confirm_obligation_match(db, user_id, staging_id, target_id)
        else:
            matched = bank_transactions.confirm_purchase_match(db, user_id, staging_id, target_id)
    except sqlite3.IntegrityError:
        db.rollback()
        return _response(
            request, db, user_id,
            '<p class="alert alert--error">That match is more than what\'s left on the purchase.</p>',
        )
    if not matched:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    db.commit()
    return _response(request, db, user_id, "")


@router.post("/balance", dependencies=[Depends(verify_csrf_token)])
def quick_update_balance(
    request: Request,
    target: str = Form(...),
    amount: str = Form(...),
    mode: str = Form("set"),
    direction: str = Form("+"),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    """Covers both accounts and debts (debts previously had no quick-update path at
    all -- the full edit form was the only way to touch a debt's balance). `target`
    is "account:<id>" or "debt:<id>", the same encoding bank.py's match_transaction
    already uses. `mode` "set" is the original behavior (amount *is* the new
    balance); "adjust" does the arithmetic for you -- amount is a delta applied to
    the current balance_cents, signed by `direction` -- the "calculator style" ask.
    A "+" always raises balance_cents and a "-" always lowers it, identically for
    both entity types (for a debt that means charging more vs. paying down); no
    per-type sign flipping needed since it operates on the raw stored number."""
    target_type, target_id = parse_target(target, ("account", "debt"))
    amount_cents = parse_dollars_to_cents(amount)

    repo = accounts_repo if target_type == "account" else debts_repo
    current = accounts_repo.get_account(db, user_id, target_id) if target_type == "account" else debts_repo.get_debt(db, user_id, target_id)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    if mode == "adjust":
        new_balance_cents = current["balance_cents"] + (amount_cents if direction == "+" else -amount_cents)
    else:
        new_balance_cents = amount_cents

    try:
        updated = repo.update_balance(db, user_id, target_id, new_balance_cents)
    except sqlite3.IntegrityError:
        db.rollback()
        return _response(
            request, db, user_id,
            '<p class="alert alert--error">That would take the balance below zero.</p>',
        )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _response(request, db, user_id, '<p class="alert alert--success">Balance updated.</p>')


@router.post("/payment", dependencies=[Depends(verify_csrf_token)])
def quick_record_payment(
    request: Request,
    purchase_id: int = Form(...),
    amount: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        result = payments.record_purchase_payment(db, user_id, purchase_id, parse_dollars_to_cents(amount))
    except sqlite3.IntegrityError:
        db.rollback()
        return _response(
            request, db, user_id,
            '<p class="alert alert--error">That\'s more than what\'s left on this purchase.</p>',
        )
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _response(request, db, user_id, '<p class="alert alert--success">Payment recorded.</p>')


@router.post("/purchase", dependencies=[Depends(verify_csrf_token)])
def quick_add_purchase(
    request: Request,
    name: str = Form(...),
    category: str = Form(...),
    amount: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    purchases_repo.create_purchase(db, user_id, name, category, parse_dollars_to_cents(amount), "ordered")
    db.commit()
    return _response(request, db, user_id, '<p class="alert alert--success">Purchase added.</p>')


@router.post("/bill-paid/{obligation_id}", dependencies=[Depends(verify_csrf_token)])
def quick_mark_bill_paid(
    request: Request,
    obligation_id: int,
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    updated = bills.mark_obligation_paid(db, user_id, obligation_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _schedule_response(request, db, user_id)


@router.post("/bill-settled/{obligation_id}", dependencies=[Depends(verify_csrf_token)])
def quick_settle_bill(
    request: Request,
    obligation_id: int,
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    updated = bills.settle_obligation_already_done(db, user_id, obligation_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _schedule_response(request, db, user_id)


@router.post("/afford", dependencies=[Depends(verify_csrf_token)])
def quick_afford_check(
    amount: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    """Read-only — never commits, never mutates. Models "if I bought this right
    now" as an unconditionally-reserved (status='ordered') hypothetical purchase,
    the same conservative rule committed_purchases_reserved() already applies to
    real ordered purchases, then reuses the exact same calc.py functions via
    whatif.run_whatif — no new financial logic."""
    amount_cents = parse_dollars_to_cents(amount)
    if amount_cents < 0:
        return HTMLResponse('<p class="alert alert--error">Enter a positive amount.</p>')
    result = whatif.run_whatif(
        db, user_id, date.today(),
        hypothetical_purchases=[{"amount_cents": amount_cents, "status": "ordered"}],
    )
    remaining = result["hypothetical"]["safe_to_spend_cents"]
    if remaining >= 0:
        return HTMLResponse(
            f'<p class="alert alert--success">Yes — you\'d still have {format_cents(remaining)} left.</p>'
        )
    return HTMLResponse(
        f'<p class="alert alert--error">No — you\'d be {format_cents(abs(remaining))} short.</p>'
    )


@router.post("/income-received/{income_event_id}", dependencies=[Depends(verify_csrf_token)])
def quick_mark_income_received(
    request: Request,
    income_event_id: int,
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    updated = bills.mark_income_received(db, user_id, income_event_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _schedule_response(request, db, user_id)


@router.post("/income-settled/{income_event_id}", dependencies=[Depends(verify_csrf_token)])
def quick_settle_income(
    request: Request,
    income_event_id: int,
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    updated = bills.settle_income_already_done(db, user_id, income_event_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _schedule_response(request, db, user_id)


@router.post("/debt-due/{debt_id}", dependencies=[Depends(verify_csrf_token)])
def quick_set_debt_due(
    request: Request,
    debt_id: int,
    next_due_date: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        date.fromisoformat(next_due_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    updated = debts_repo.update_next_due_date(db, user_id, debt_id, next_due_date)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _response(request, db, user_id, "")


@router.post("/debt-terms/{debt_id}", dependencies=[Depends(verify_csrf_token)])
def quick_set_debt_terms(
    request: Request,
    debt_id: int,
    minimum_payment: str = Form(...),
    next_due_date: str = Form(...),
    user_id: int = Depends(get_current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        date.fromisoformat(next_due_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    minimum_cents = parse_dollars_to_cents(minimum_payment)
    if minimum_cents <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    updated = debts_repo.update_minimum_and_due(db, user_id, debt_id, minimum_cents, next_due_date)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    db.commit()
    return _response(request, db, user_id, "")
