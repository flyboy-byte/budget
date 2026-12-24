"""Manual 'I spent' capture, and bulk logging of posted bank charges as spending.

A bank-fed posted charge is already inside the synced balance, so recording it
as spending writes the ledger and leaves the account alone. A spend the user
types in before the next sync has not reached that balance yet, so this path
debits the default account the same way marking a bill paid does. The next
absolute bank sync replaces the interim debit instead of stacking on it.
"""
import sqlite3
from datetime import date

from app.repositories import accounts as accounts_repo
from app.repositories import bank_sync as bank_sync_repo
from app.repositories import transactions as transactions_repo
from app.services import bank_transactions


def record_manual_spending(
    conn: sqlite3.Connection,
    user_id: int,
    amount_cents: int,
    memo: str,
    category: str | None = None,
    today: date | None = None,
) -> bool:
    if amount_cents <= 0:
        return False
    account = accounts_repo.get_default_account(conn, user_id)
    if account is None:
        return False

    today = today or date.today()
    memo = (memo or "").strip() or "Spending"
    category = (category or "").strip() or None
    accounts_repo.adjust_balance(conn, user_id, account["id"], -amount_cents)
    transactions_repo.create_transaction(
        conn,
        user_id,
        today.isoformat(),
        amount_cents,
        "spending",
        account_id=account["id"],
        category=category,
        memo=memo,
    )
    return True


def record_posted_unmatched_as_spending(conn: sqlite3.Connection, user_id: int) -> int:
    """Log every unmatched posted charge as ordinary spending. Pending rows stay
    in the inbox: they can still change amount or disappear before they post."""
    recorded = 0
    for row in bank_sync_repo.list_unmatched_transactions(conn, user_id):
        if row["pending"]:
            continue
        if bank_transactions.record_as_spending(conn, user_id, row["id"]):
            recorded += 1
    return recorded
