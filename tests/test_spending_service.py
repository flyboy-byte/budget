from app.repositories import accounts as accounts_repo
from app.services import calc, spending


def test_manual_spend_debits_default_account_and_lowers_safe_to_spend(db, user_id):
    accounts_repo.create_account(db, user_id, "Checking", "checking", 10000)
    db.commit()

    assert spending.record_manual_spending(db, user_id, 2500, "Coffee", "food")
    db.commit()

    account = accounts_repo.get_default_account(db, user_id)
    assert account["balance_cents"] == 7500
    assert calc.safe_to_spend(db, user_id) == 7500
    row = db.execute(
        "SELECT target_type, amount_cents, memo, category FROM transactions WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    assert row["target_type"] == "spending"
    assert row["amount_cents"] == 2500
    assert row["memo"] == "Coffee"
    assert row["category"] == "food"


def test_manual_spend_requires_an_account(db, user_id):
    assert spending.record_manual_spending(db, user_id, 100, "Nope") is False
