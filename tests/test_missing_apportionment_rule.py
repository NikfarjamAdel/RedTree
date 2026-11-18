"""A property-scope expense that no apportionment rule covers: none for its
category, or the expense predates the rules (e.g. preparation before listing).

create_expenses.py must not keep it (it would fail check 5 in
30_data_quality.sql and stop load_airbnb.py): it sends the receipt to review.
Review asks the same question (would_be_shared) and lets the reviewer add a
rule, make it listing scope, mark it not an expense, or skip.

The input and settle_rule tests are pure; the database tests run the real
queries against the LOCAL database, inside a transaction that is rolled back,
and are skipped when it isn't reachable.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
import review_receipts
from create_expenses import is_shared, no_rule_message, would_be_shared
from review_receipts import (
    ask_choice,
    config_entries,
    expense_as_built,
    first_rule_date,
    parse_rate,
    save_rule,
    settle_rule,
)

DECISION = {"expense_date": date(2026, 11, 1), "expense_amount": Decimal("528.83"),
            "supplier": "HARDWARE STORE", "category": "garden", "scope": "property"}


def expense(property_id, category="garden", expense_date=date(2026, 11, 1), scope="property"):
    """An EXPENSE row as create_expenses.build_expense makes it."""
    return {"property_id": property_id, "listing_id": None, "booking_id": None,
            "expense_date": expense_date, "expense_amount": Decimal("100.00"),
            "category": category, "expense_type": "periodic", "supplier": "HARDWARE STORE",
            "receipt_id": None, "scope": scope, "supplier_abn": None, "invoice_number": None,
            "verified_by_user": 1}


def answers(monkeypatch, *typed):
    """Feed typed lines to input(), in order."""
    lines = iter(typed)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(lines))


# --- input ------------------------------------------------------------------
def test_ask_choice_refuses_enter_and_several_keys(monkeypatch):
    # '' and 'ae' are both substrings of 'aenqs'; neither is a choice
    answers(monkeypatch, "", "ae", "e")
    assert ask_choice("? ", "aenqs") == "e"


@pytest.mark.parametrize("text, rate", [("0.4", Decimal("0.4")), ("0", Decimal("0")),
                                        ("1", Decimal("1")), ("0.6525", Decimal("0.6525"))])
def test_valid_rates(text, rate):
    assert parse_rate(text) == rate


@pytest.mark.parametrize("text", ["1.1", "-0.1", "0.12345", "forty"])
def test_invalid_rates(text):
    with pytest.raises(Exception):
        parse_rate(text)


def test_config_entries_are_ready_to_paste():
    rows = [{"listing_id": 3, "listing": "redtree", "category": "garden", "rate": Decimal("0.4"),
             "valid_from": date(2025, 11, 1), "valid_to": date(2026, 4, 6), "basis": None}]
    assert config_entries(rows) == [{"listing": "redtree", "category": "garden", "rate": 0.4,
                                     "valid_from": "2025-11-01", "valid_to": "2026-04-06"}]


def test_the_review_message_names_the_date_and_the_choices():
    message = no_rule_message(expense(2, expense_date=date(2025, 11, 13)))
    assert "'garden'" in message and "2025-11-13" in message
    assert "add a rule" in message and "listing scope" in message and "not an expense" in message
    assert len(message) <= 500                    # fits RECEIPT_ISSUE.detail


def test_a_decision_without_a_category_is_left_to_create_expenses(monkeypatch):
    # create_expenses can't build it (it sends it back, saying the category is
    # missing), so review must not walk through a rule for category None
    monkeypatch.setattr(review_receipts, "latest_answer", lambda cur, rid: (None, None))
    receipt = {"receipt_id": 1, "total": Decimal("10"), "invoice_number": None}
    resolved = {"rule": None, "transaction_date": date(2026, 11, 1),
                "merchant_name": "SHOP", "abn": None, "abn_valid": None}
    chosen = {**DECISION, "category": None}
    assert expense_as_built(None, receipt, resolved, chosen, 3, {}, {3: 2}) is None


# --- settle_rule, with the database calls faked ------------------------------
@pytest.fixture
def uncovered(monkeypatch):
    """Property 2 with two listings and no rule covering the expense; the
    probe finds it shared once a rule is saved. Returns the saved rows."""
    saved = []
    monkeypatch.setattr(review_receipts, "would_be_shared", lambda cur, e: bool(saved))
    monkeypatch.setattr(review_receipts, "category_rules", lambda cur, pid, category: [])
    monkeypatch.setattr(review_receipts, "property_listings",
                        lambda cur, pid: [(3, "suite"), (4, "house")])
    monkeypatch.setattr(review_receipts, "first_rule_date", lambda cur, pid: date(2026, 4, 6))
    monkeypatch.setattr(review_receipts, "covering_rule_start", lambda cur, ids, c, day: None)
    monkeypatch.setattr(review_receipts, "next_rule_start", lambda cur, lid, c, day: None)
    monkeypatch.setattr(review_receipts, "save_rule", lambda cur, rows: saved.extend(rows))
    return saved


def test_listing_scope_is_not_checked(uncovered):
    assert settle_rule(None, DECISION, expense(2, scope="listing")) == ("expense", DECISION, [])


def test_an_expense_that_cannot_be_built_is_not_checked(uncovered):
    assert settle_rule(None, DECISION, None) == ("expense", DECISION, [])


def test_a_covered_expense_is_not_asked(monkeypatch, uncovered):
    monkeypatch.setattr(review_receipts, "would_be_shared", lambda cur, e: True)
    assert settle_rule(None, DECISION, expense(2)) == ("expense", DECISION, [])


def test_a_duplicate_is_left_to_create_expenses(monkeypatch, uncovered):
    monkeypatch.setattr(review_receipts, "would_be_shared", lambda cur, e: None)
    assert settle_rule(None, DECISION, expense(2)) == ("expense", DECISION, [])


@pytest.mark.parametrize("key, action", [("s", "skip"), ("n", "not_expense")])
def test_skip_or_not_an_expense(monkeypatch, uncovered, key, action):
    answers(monkeypatch, key)
    assert settle_rule(None, DECISION, expense(2)) == (action, DECISION, [])
    assert uncovered == []


def test_listing_scope_instead(monkeypatch, uncovered):
    answers(monkeypatch, "l")
    assert settle_rule(None, DECISION, expense(2)) == (
        "expense", {**DECISION, "scope": "listing"}, [])


def test_add_a_rule(monkeypatch, uncovered):
    # shares above 100% are asked again; a 0 share makes no row;
    # Enter keeps the suggested start date
    answers(monkeypatch, "a", "0.7", "0.5", "0.4", "0", "", "Provisional 40%")
    action, decision, rule = settle_rule(None, DECISION, expense(2))
    assert (action, decision) == ("expense", DECISION)
    assert rule == uncovered == [{"listing_id": 3, "listing": "suite", "category": "garden",
                                  "rate": Decimal("0.4"), "valid_from": date(2026, 4, 6),
                                  "valid_to": None, "basis": "Provisional 40%"}]


def test_the_suggested_start_covers_an_expense_before_the_other_rules(monkeypatch, uncovered):
    # other rules start 2026-04-06; preparation bought in November 2025
    answers(monkeypatch, "a", "0.4", "0", "", "")
    _, _, rule = settle_rule(None, DECISION, expense(2, expense_date=date(2025, 11, 13)))
    assert rule[0]["valid_from"] == date(2025, 11, 1)


def test_enter_cancels_adding_a_rule_and_returns_to_the_menu(monkeypatch, uncovered):
    answers(monkeypatch, "a", "", "l")
    assert settle_rule(None, DECISION, expense(2)) == (
        "expense", {**DECISION, "scope": "listing"}, [])
    assert uncovered == []


def test_a_rule_that_still_does_not_cover_it_is_refused(monkeypatch, uncovered):
    monkeypatch.setattr(review_receipts, "would_be_shared", lambda cur, e: False)
    answers(monkeypatch, "a", "0.4", "0", "", "")
    with pytest.raises(RuntimeError, match="doesn't cover"):
        settle_rule(None, DECISION, expense(2))


# --- the real queries ---------------------------------------------------------
@pytest.fixture
def cur(local_db):
    cursor = local_db.cursor()
    yield cursor
    cursor.close()


def add_property(cur, rules=()):
    """A property with one listing (listed 2030-01-01) and the given
    (category, rate, valid_from) rules; returns (property_id, listing_id)."""
    key = f"test-{uuid.uuid4().hex[:8]}"
    cur.execute("INSERT INTO PROPERTY (property_key, property_name) VALUES (?, ?)", key, key)
    cur.execute("SELECT property_id FROM PROPERTY WHERE property_key = ?", key)
    property_id = cur.fetchone()[0]
    cur.execute("INSERT INTO LISTING (listing_title, listing_key, listing_status, listed_from, "
                "property_id) VALUES (?, ?, 'active', '2030-01-01', ?)", key, key, property_id)
    cur.execute("SELECT MAX(listing_id) FROM LISTING WHERE property_id = ?", property_id)
    listing_id = cur.fetchone()[0]
    for category, rate, valid_from in rules:
        cur.execute("INSERT INTO APPORTIONMENT_RULE (listing_id, category, rate, valid_from) "
                    "VALUES (?, ?, ?, ?)", listing_id, category, rate, valid_from)
    return property_id, listing_id


def count_expenses(cur, property_id):
    cur.execute("SELECT COUNT(*) FROM EXPENSE WHERE property_id = ?", property_id)
    return cur.fetchone()[0]


@pytest.mark.db
@pytest.mark.parametrize("rules, expense_date, shared", [
    ([], date(2030, 6, 15), False),                                  # no rule at all
    ([("electricity", 0.5, "2030-01-01")], date(2030, 6, 15), False),  # another category's
    ([("garden", 0.4, "2030-01-01")], date(2030, 6, 15), True),
    ([("garden", 0.4, "2030-01-01")], date(2029, 6, 15), False),     # before the rule starts
])
def test_would_be_shared_answers_as_check_5_would(cur, rules, expense_date, shared):
    property_id, _ = add_property(cur, rules)
    assert would_be_shared(cur, expense(property_id, expense_date=expense_date)) is shared
    assert count_expenses(cur, property_id) == 0          # the probe left nothing behind


@pytest.mark.db
def test_the_probe_keeps_what_the_transaction_did_before_it(cur):
    property_id, listing_id = add_property(cur)
    save_rule(cur, [{"listing_id": listing_id, "category": "garden", "rate": Decimal("0.4"),
                     "valid_from": date(2030, 1, 1), "valid_to": None, "basis": None}])
    assert would_be_shared(cur, expense(property_id, expense_date=date(2030, 6, 15)))
    cur.execute("SELECT COUNT(*) FROM APPORTIONMENT_RULE WHERE listing_id = ?", listing_id)
    assert cur.fetchone()[0] == 1


@pytest.mark.db
def test_is_shared_after_a_real_insert(cur):
    from create_expenses import insert_expense
    property_id, _ = add_property(cur, [("garden", 0.4, "2030-01-01")])
    assert is_shared(cur, insert_expense(cur, expense(property_id, expense_date=date(2030, 6, 15))))


@pytest.mark.db
def test_a_new_rule_suggests_the_property_s_first_rule_date(cur):
    with_rules, _ = add_property(cur, [("electricity", 0.5, "2030-02-01")])
    without_rules, _ = add_property(cur)
    assert first_rule_date(cur, with_rules) == date(2030, 2, 1)
    assert first_rule_date(cur, without_rules) == date(2030, 1, 1)     # listed_from


@pytest.mark.db
def test_preparation_before_listing_gets_an_earlier_rule(cur, monkeypatch):
    # The garden rule starts 2030-04-06; garden supplies bought in November
    # 2029 to prepare the suite. Adding a rule with the suggested start date
    # covers it, and ends where the existing rule begins, so they don't overlap.
    property_id, listing_id = add_property(cur, [("garden", 0.4, "2030-04-06")])
    prep = expense(property_id, expense_date=date(2029, 11, 13))
    answers(monkeypatch, "a", "0.4", "", "Preparation before listing")
    action, _, rule = settle_rule(cur, DECISION, prep)
    assert action == "expense"
    assert [(r["valid_from"], r["valid_to"]) for r in rule] == [(date(2029, 11, 1), date(2030, 4, 6))]
    assert would_be_shared(cur, prep)


@pytest.mark.db
def test_a_start_date_inside_an_existing_rule_is_asked_again(cur, monkeypatch):
    property_id, _ = add_property(cur, [("garden", 0.4, "2030-04-06")])
    prep = expense(property_id, expense_date=date(2029, 11, 13))
    answers(monkeypatch, "a", "0.4", "2030-05-01", "2029-11-01", "")
    _, _, rule = settle_rule(cur, DECISION, prep)
    assert rule[0]["valid_from"] == date(2029, 11, 1)


@pytest.mark.db
def test_a_rule_overlapping_another_is_refused(cur):
    _, listing_id = add_property(cur, [("garden", 0.4, "2030-01-01")])
    with pytest.raises(RuntimeError, match="overlapping"):
        save_rule(cur, [{"listing_id": listing_id, "category": "garden", "rate": Decimal("0.5"),
                         "valid_from": date(2030, 3, 1), "valid_to": None, "basis": None}])
