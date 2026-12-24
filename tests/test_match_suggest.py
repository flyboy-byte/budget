from app.services.match_suggest import suggest_match


def test_suggests_bill_when_amount_and_name_agree():
    txn = {"amount_cents": -798, "description": "OVH US LLC XXX-XX6703 VA"}
    suggestion = suggest_match(
        txn,
        [{"id": 1, "name": "Ovh Us", "amount_cents": 798}],
        [],
    )
    assert suggestion["target"] == "obligation:1"


def test_exact_amount_alone_suggests_when_unique():
    txn = {"amount_cents": -2124, "description": "GOOGLE *CHAT"}
    suggestion = suggest_match(
        txn,
        [
            {"id": 1, "name": "Google Chatgpt", "amount_cents": 2124},
            {"id": 2, "name": "Ente.Com", "amount_cents": 299},
        ],
        [],
    )
    assert suggestion["name"] == "Google Chatgpt"


def test_ambiguous_same_amount_is_not_suggested():
    txn = {"amount_cents": -1000, "description": "UNKNOWN MERCHANT"}
    suggestion = suggest_match(
        txn,
        [
            {"id": 1, "name": "Alpha", "amount_cents": 1000},
            {"id": 2, "name": "Beta", "amount_cents": 1000},
        ],
        [],
    )
    assert suggestion is None
