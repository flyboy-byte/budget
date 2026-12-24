"""Suggests one bill or purchase a staged bank transaction probably paid.

Suggestions only. Nothing is matched until the user taps. A wrong guess costs a
glance; an automatic match would move reserved cash and the account balance.
"""
from app.services.bill_detection import normalize_merchant


def _amount_close(left: int, right: int) -> bool:
    return abs(left - right) <= 100


def _name_hit(description: str, name: str) -> bool:
    desc = (description or "").lower()
    label = (name or "").strip().lower()
    if label and label in desc:
        return True
    merchant = normalize_merchant(description or "").lower()
    key = normalize_merchant(name or "").lower()
    return bool(merchant and key and (key in merchant or merchant in key))


def suggest_match(txn, obligations, purchases) -> dict | None:
    """Return one candidate when the evidence is unambiguous, else None.

    Exact amount plus a name hit is enough. Exact amount alone is enough only
    when no other open commitment shares that amount. A name hit with a nearby
    amount is enough only when it is the single such candidate.
    """
    amount = abs(int(txn["amount_cents"]))
    description = txn["description"] or ""
    scored: list[tuple[int, dict]] = []

    for row in obligations:
        score = 0
        if row["amount_cents"] == amount:
            score += 3
        elif _amount_close(row["amount_cents"], amount):
            score += 1
        if _name_hit(description, row["name"]):
            score += 2
        if score >= 3:
            scored.append((score, {
                "target": f"obligation:{row['id']}",
                "kind": "bill",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": row["amount_cents"],
            }))

    for row in purchases:
        remaining = row["remaining_cents"]
        score = 0
        if remaining == amount:
            score += 3
        elif _amount_close(remaining, amount):
            score += 1
        if _name_hit(description, row["name"]):
            score += 2
        if score >= 3:
            scored.append((score, {
                "target": f"purchase:{row['id']}",
                "kind": "purchase",
                "id": row["id"],
                "name": row["name"],
                "amount_cents": remaining,
            }))

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best = scored[0][0]
    winners = [candidate for score, candidate in scored if score == best]
    if len(winners) != 1:
        return None
    return winners[0]


def annotate_transactions(transactions, obligations, purchases) -> list[dict]:
    annotated = []
    for txn in transactions:
        row = dict(txn)
        row["suggestion"] = suggest_match(txn, obligations, purchases)
        annotated.append(row)
    return annotated
