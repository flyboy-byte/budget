"""Date math for rolling a recurring obligation/income event forward to its next
occurrence. Pure stdlib — no dateutil dependency for something this small.
"""
import calendar
from datetime import date, timedelta

RECURRENCE_RULES = ("weekly", "biweekly", "monthly", "yearly")


def next_after_settling(date_str: str, rule: str, today: date) -> str:
    """Roll a settled occurrence forward to the next date strictly after `today`.

    One payment (or one "already settled" catch-up) always moves the schedule at
    least one cycle. If the stored date is months behind, keep advancing until the
    next occurrence is in the future — otherwise a returning user has to tap Paid
    once per missed cycle, and the bill stays overdue the whole time.
    """
    nxt = advance_date(date_str, rule)
    for _ in range(600):
        if date.fromisoformat(nxt) > today:
            return nxt
        nxt = advance_date(nxt, rule)
    raise ValueError(f"recurrence {rule!r} did not advance past {today.isoformat()}")


def advance_date(date_str: str, rule: str) -> str:
    """'2026-07-15' + 'monthly' -> '2026-08-15'. Clamps day-of-month/leap-day
    overflow (Jan 31 + monthly -> Feb 28/29, not Mar 3)."""
    d = date.fromisoformat(date_str)

    if rule == "weekly":
        return (d + timedelta(days=7)).isoformat()
    if rule == "biweekly":
        return (d + timedelta(days=14)).isoformat()
    if rule == "monthly":
        month = d.month + 1
        year = d.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, min(d.day, last_day)).isoformat()
    if rule == "yearly":
        last_day = calendar.monthrange(d.year + 1, d.month)[1]
        return date(d.year + 1, d.month, min(d.day, last_day)).isoformat()

    raise ValueError(f"Unknown recurrence rule: {rule!r}")
