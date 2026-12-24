"""Presentational cash runway: walk cash on hand through the same reserved items
calc.py already counts, in date order, and show what is left after each one.

This does not invent a second safe-to-spend formula. The items included here are
exactly the ones reserved_cash() sums, and the ending remainder is cash minus
those items minus the protected floor — the same number safe_to_spend() returns.
Future income is never added. A paycheck can be named beside the walk; it does
not raise any figure on this list.
"""
import sqlite3
from datetime import date

from app.repositories import committed_purchases as purchases_repo
from app.repositories import debts as debts_repo
from app.repositories import obligations as obligations_repo
from app.services import calc


def reserved_items(
    conn: sqlite3.Connection, user_id: int, window_end: str, today: date
) -> list[dict]:
    """Dated reserved commitments, using the same inclusion rules as calc.py."""
    today_iso = today.isoformat()
    items: list[dict] = []

    for row in obligations_repo.list_obligations(conn, user_id):
        if row["due_date"] and row["due_date"] <= window_end:
            items.append({
                "kind": "bill",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": row["amount_cents"],
                "due_date": row["due_date"],
                "overdue": row["due_date"] < today_iso,
            })

    for row in debts_repo.list_debts(conn, user_id):
        if (
            row["next_due_date"]
            and row["next_due_date"] <= window_end
            and row["minimum_payment_cents"] > 0
        ):
            items.append({
                "kind": "debt",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": row["minimum_payment_cents"],
                "due_date": row["next_due_date"],
                "overdue": row["next_due_date"] < today_iso,
            })

    for row in purchases_repo.list_purchases(conn, user_id):
        if row["status"] in ("ordered", "arrived", "partially_paid"):
            due_date = row["payment_deadline"] or today_iso
            items.append({
                "kind": "purchase",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": row["remaining_cents"],
                "due_date": due_date,
                "overdue": bool(row["payment_deadline"] and row["payment_deadline"] < today_iso),
            })
        elif (
            row["status"] == "planned"
            and row["payment_deadline"]
            and row["payment_deadline"] <= window_end
        ):
            items.append({
                "kind": "purchase",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": row["remaining_cents"],
                "due_date": row["payment_deadline"],
                "overdue": row["payment_deadline"] < today_iso,
            })

    items.sort(key=lambda item: (item["due_date"], item["kind"], item["name"]))
    return items


def build_runway(
    conn: sqlite3.Connection, user_id: int, today: date | None = None
) -> dict:
    today = today or date.today()
    window_end = calc.reserved_window_end(conn, user_id, today)
    cash_on_hand_cents = calc.cash_on_hand(conn, user_id)
    floor_cents = int(calc.get_setting(conn, user_id, "protected_savings_floor_cents"))
    items = reserved_items(conn, user_id, window_end, today)

    running = cash_on_hand_cents
    steps = []
    low_point_cents = running
    first_short_name = None
    for item in items:
        running -= item["amount_cents"]
        if running < low_point_cents:
            low_point_cents = running
        if first_short_name is None and running < 0:
            first_short_name = item["name"]
        steps.append({**item, "remaining_cents": running})

    if floor_cents:
        running -= floor_cents
        if running < low_point_cents:
            low_point_cents = running
        steps.append({
            "kind": "floor",
            "id": None,
            "name": "Protected floor",
            "amount_cents": floor_cents,
            "due_date": None,
            "overdue": False,
            "remaining_cents": running,
        })

    return {
        "window_end": window_end,
        "cash_on_hand_cents": cash_on_hand_cents,
        "steps": steps,
        "ending_cents": running,
        "low_point_cents": low_point_cents,
        "first_short_name": first_short_name,
        "reserved_cents": sum(item["amount_cents"] for item in items),
    }
