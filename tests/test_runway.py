from datetime import date, timedelta

from app.repositories import accounts as accounts_repo
from app.repositories import committed_purchases as purchases_repo
from app.repositories import debts as debts_repo
from app.repositories import obligations as obligations_repo
from app.services import calc, runway


def test_runway_ending_matches_safe_to_spend(db, user_id):
    today = date.today()
    accounts_repo.create_account(db, user_id, "Checking", "checking", 50000)
    obligations_repo.create_obligation(db, user_id, "Rent", "housing", 12000, today.isoformat())
    debts_repo.create_debt(db, user_id, "Visa", "credit_card", 80000, 2500, "accruing", next_due_date=today.isoformat())
    purchases_repo.create_purchase(db, user_id, "Tires", "car", 9000, "ordered")
    db.commit()

    built = runway.build_runway(db, user_id, today)
    assert built["reserved_cents"] == calc.reserved_cash(
        db, user_id, calc.reserved_window_end(db, user_id, today)
    )
    assert built["ending_cents"] == calc.safe_to_spend(db, user_id, today)


def test_runway_excludes_future_income_and_out_of_window_bills(db, user_id):
    today = date.today()
    accounts_repo.create_account(db, user_id, "Checking", "checking", 20000)
    far = (today + timedelta(days=80)).isoformat()
    obligations_repo.create_obligation(db, user_id, "Later bill", "other", 5000, far)
    db.execute(
        """INSERT INTO income_events (user_id, source, expected_amount_cents, expected_date, confidence)
           VALUES (?, 'Paycheck', 999999, ?, 'confirmed')""",
        (user_id, (today + timedelta(days=3)).isoformat()),
    )
    db.commit()

    built = runway.build_runway(db, user_id, today)
    names = [step["name"] for step in built["steps"]]
    assert "Later bill" not in names
    assert "Paycheck" not in names
    assert built["ending_cents"] == 20000


def test_runway_includes_protected_floor(db, user_id):
    today = date.today()
    accounts_repo.create_account(db, user_id, "Checking", "checking", 20000)
    db.execute(
        "INSERT INTO settings (user_id, key, value) VALUES (?, 'protected_savings_floor_cents', '3000')",
        (user_id,),
    )
    db.commit()

    built = runway.build_runway(db, user_id, today)
    assert built["steps"][-1]["kind"] == "floor"
    assert built["ending_cents"] == calc.safe_to_spend(db, user_id, today)
