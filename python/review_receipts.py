"""Review receipts by hand: the queue, and optionally an audit of
expenses the pipeline created on its own.

Queue (default): receipts in 'needs_review'. Each decision is recorded in
RECEIPT_REVIEW, and the receipt moves on:
    expense      -> 'categorised'  (create_expenses.py then builds it, verified)
    not expense  -> 'not_expense'
Audit (--audit, --audit-all): unverified pipeline expenses, by default only
those of AUDIT_THRESHOLD or more. Confirm marks one verified; a change
removes the expense and sends its receipt back to 'categorised', so
create_expenses.py rebuilds it with your values.

A property-scope expense needs an apportionment rule for its category, in
force in its months, or it can't be shared among the listings. Review
checks this exactly as create_expenses.py will, and if no rule covers it
(none for the category, or the expense predates them, e.g. preparation
before listing) you decide: add a rule (saved with the decision, and
printed for you to copy into config/property.json), make it listing scope,
mark it not an expense, or skip the receipt.

Runs against Azure, the system of record, unless 'local' is given.

Usage:
    python3 python/review_receipts.py [local]
    python3 python/review_receipts.py [local] --audit
    python3 python/review_receipts.py [local] --audit-all
Afterwards: python3 python/create_expenses.py azure
"""
import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial

import pyodbc
from create_expenses import (
    REVIEW_FIELDS,
    SUPPLIER_LIMIT,
    NeedsReview,
    build_expense,
    expense_types,
    latest_answer,
    listing_for,
    listing_properties,
    would_be_shared,
)
from engine_setup import connect_db
from open_receipts import open_receipt
from receipt_rules import load_rules, resolve
from setup_property import check as check_rules
from validate_receipts import load_receipts

AUDIT_THRESHOLD = Decimal("300.00")

SCOPES = ("listing", "property")
EXPENSE_TYPES = ("direct", "periodic", "capital", "consumable")
NOT_EXPENSE_REASONS = {"r": "report", "p": "payment_confirmation",
                       "d": "duplicate", "x": "personal", "o": "other"}

# The five values every expense decision records
KEY_FIELDS = ("expense_date", "expense_amount", "supplier", "category", "scope")
# set_field names (from the models) -> expense field names
SET_FIELD_MAP = {"transaction_date": "expense_date",
                 "total": "expense_amount",
                 "merchant_name": "supplier"}


# ------------------------------------------------------------------
# Input
# ------------------------------------------------------------------
def ask_choice(prompt, keys):
    """One key from keys (a string of one-letter keys, or a collection)."""
    while True:
        answer = input(prompt).strip().lower()
        if answer in set(keys):          # not 'in keys': '' and 'ae' are in 'aenqs'
            return answer
        print(f"  choose one of: {', '.join(keys)}")


def ask_value(label, current, parse):
    """Show the current value; Enter keeps it, typing replaces it."""
    while True:
        text = input(f"  {label} [{current}]: ").strip()
        if not text:
            return current
        try:
            return parse(text)
        except (ValueError, InvalidOperation) as e:
            print(f"    not valid: {e}")


def parse_date(text):
    return date.fromisoformat(text)


def parse_amount(text):
    amount = Decimal(text)
    if amount <= 0 or amount.as_tuple().exponent < -2:
        raise ValueError("a positive amount with at most two decimals")
    return amount


def parse_text(limit, text):
    if len(text) > limit:
        raise ValueError(f"at most {limit} characters")
    return text


def parse_from(options, text):
    if text not in options:
        raise ValueError(f"one of {', '.join(options)}")
    return text


def parse_id(text):
    return int(text)


def parse_rate(text):
    """A share between 0 and 1 (0 = this listing gets none), at most four decimals."""
    rate = Decimal(text)
    if not 0 <= rate <= 1 or rate.as_tuple().exponent < -4:
        raise ValueError("a share from 0 to 1 with at most four decimals, e.g. 0.4")
    return rate


# ------------------------------------------------------------------
# Reading
# ------------------------------------------------------------------
def model_answers(cur, receipt_id):
    """Each model's most recent answer for this receipt."""
    cur.execute("""
        SELECT c.model, c.document_type, c.category, c.scope, c.action,
               c.action_field, c.action_value, c.action_reason
        FROM RECEIPT_CATEGORISATION c
        WHERE c.receipt_id = ?
          AND c.created_at = (SELECT MAX(c2.created_at) FROM RECEIPT_CATEGORISATION c2
                              WHERE c2.receipt_id = c.receipt_id AND c2.model = c.model)
        ORDER BY c.model
    """, receipt_id)
    columns = [d[0] for d in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def open_issue_rows(cur, receipt_id):
    cur.execute("SELECT check_name, detail FROM RECEIPT_ISSUE "
                "WHERE receipt_id = ? AND resolved_at IS NULL", receipt_id)
    return cur.fetchall()


def agreed(answers, key):
    """The models' common value for key, or None if they differ or are absent."""
    if answers and all(a[key] == answers[0][key] for a in answers):
        return answers[0][key]
    return None


def proposal(receipt, resolved, answers):
    """The pipeline's values: the starting point for a decision."""
    rule = resolved["rule"]
    values = {
        "expense_date": resolved["transaction_date"],
        "expense_amount": receipt["total"],
        "supplier": resolved["merchant_name"],
        "category": (rule and rule["category"]) or agreed(answers, "category"),
        "scope": (rule and rule["scope"]) or agreed(answers, "scope"),
    }
    # A set_field both models agree on becomes the starting value
    field = SET_FIELD_MAP.get(agreed(answers, "action_field") or "")
    value = agreed(answers, "action_value")
    if agreed(answers, "action") == "set_field" and field and value:
        try:
            values[field] = (parse_date(value) if field == "expense_date"
                             else parse_amount(value) if field == "expense_amount"
                             else value)
        except (ValueError, InvalidOperation):
            pass                                  # unusable suggestion: ignore it
    return values


# ------------------------------------------------------------------
# Display
# ------------------------------------------------------------------
def open_file(receipt):
    """Download the receipt and open it in Preview, unless it is refused."""
    open_receipt(receipt["receipt_id"], receipt["blob_url"], receipt["content_type"])


def show(receipt, resolved, values, issues, answers):
    print("\n" + "=" * 72)
    print(f"Receipt {receipt['receipt_id']}   ({receipt['status']})   from {receipt['sender']}")
    for key, value in values.items():
        print(f"  {key:16} {value}")
    abn_state = {True: "valid", False: "INVALID", None: "none found"}[resolved["abn_valid"]]
    print(f"  {'abn':16} {resolved['abn']}  ({abn_state})")
    if resolved["rule"]:
        print(f"  {'rule':16} {resolved['rule']['merchant_name']} ({resolved['rule']['match_type']})")
    if issues:
        print("Open issues:")
        for check_name, detail in issues:
            print(f"  - {check_name}: {detail}")
    for a in answers:
        extra = f"  {a['action_field']}={a['action_value']}" if a["action_field"] else ""
        print(f"{a['model']}: {a['document_type']}/{a['category']}/{a['scope']}/{a['action']}{extra}")
        print(f"    {a['action_reason']}")


# ------------------------------------------------------------------
# Writing (callers commit)
# ------------------------------------------------------------------
def edit(values, categories):
    """Ask for each field; return all values after editing."""
    print("Edit (Enter keeps the value in brackets):")
    new = dict(values)
    new["expense_date"] = ask_value("date (YYYY-MM-DD)", values["expense_date"], parse_date)
    new["expense_amount"] = ask_value("total", values["expense_amount"], parse_amount)
    new["supplier"] = ask_value("supplier", values["supplier"], partial(parse_text, SUPPLIER_LIMIT))
    new["category"] = ask_value("category", values["category"], partial(parse_from, categories))
    new["scope"] = ask_value("scope", values["scope"], partial(parse_from, SCOPES))
    new["expense_type"] = ask_value("expense type (blank = category default)",
                                    values.get("expense_type"),
                                    partial(parse_from, EXPENSE_TYPES))
    new["booking_id"] = ask_value("booking id (blank = none)",
                                  values.get("booking_id"), parse_id)
    return new


def record_review(cur, receipt_id, decision, values=None, reason=None,
                  duplicate_of=None, note=None):
    """One RECEIPT_REVIEW row. values: the expense fields to record."""
    values = {k: v for k, v in (values or {}).items() if v is not None}
    columns = ["receipt_id", "decision", "not_expense_reason",
               "duplicate_of_receipt_id", "note"] + list(values)
    params = [receipt_id, decision, reason, duplicate_of, note] + list(values.values())
    cur.execute(f"INSERT INTO RECEIPT_REVIEW ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})", *params)


def resolve_issues(cur, receipt_id, note):
    cur.execute("UPDATE RECEIPT_ISSUE SET resolved_at = SYSDATETIME(), resolution = ? "
                "WHERE receipt_id = ? AND resolved_at IS NULL", note[:200], receipt_id)


def set_status(cur, receipt_id, status):
    cur.execute("UPDATE RECEIPT SET status = ? WHERE receipt_id = ?", status, receipt_id)


def ask_not_expense():
    """(reason, duplicate_of, note) for a not-an-expense decision."""
    key = ask_choice("  reason: [r]eport  [p]ayment confirmation  [d]uplicate  "
                     "[x] personal  [o]ther: ", NOT_EXPENSE_REASONS)
    reason = NOT_EXPENSE_REASONS[key]
    duplicate_of = (ask_value("duplicate of receipt id", None, parse_id)
                    if reason == "duplicate" else None)
    note = input("  note (optional): ").strip() or None
    return reason, duplicate_of, note


def maybe_remember(cur, resolved, chosen, listing_id):
    """Offer a learned rule for this ABN. Sender rules stay manual: forwarded
    receipts come from your own address, which a rule would wrongly match.
    listing_id: the receipt's listing (from listing_for), or None if unknown."""
    if resolved["rule"] or not resolved["abn_valid"] or len(chosen["supplier"]) > 100:
        return
    if ask_choice(f"Remember '{chosen['supplier']}' for ABN {resolved['abn']}? [y/n]: ",
                  "yn") == "n":
        return
    fixed = ask_choice(f"  Also always {chosen['category']} / {chosen['scope']}? [y/n]: ",
                       "yn") == "y"
    category = chosen["category"] if fixed else None
    scope = chosen["scope"] if fixed else None
    if scope == "listing" and listing_id is None:
        print("  The receipt's listing is unknown, so only the name is remembered.")
        category = scope = None
    cur.execute(
        "INSERT INTO MERCHANT_RULE (match_type, match_value, merchant_name, "
        "category, scope, listing_id, source, notes) "
        "VALUES ('abn', ?, ?, ?, ?, ?, 'learned', 'learned from review')",
        resolved["abn"], chosen["supplier"], category, scope,
        listing_id if scope == "listing" else None)
    print("  Rule saved. Add it to config/property.json as well.")


# ------------------------------------------------------------------
# Apportionment rules (callers commit)
# ------------------------------------------------------------------
class Cancelled(Exception):
    """Enter on its own at a question that needs an answer: back to the menu."""


def expense_as_built(cur, receipt, resolved, chosen, routed_listing, types, properties):
    """The EXPENSE row create_expenses.py would build from this decision, or
    None if it can't build one (it then sends the receipt back, saying why)."""
    review = {field: chosen.get(field) for field in REVIEW_FIELDS}
    try:
        return build_expense(receipt, resolved, latest_answer(cur, receipt["receipt_id"]),
                             review, types, routed_listing, properties)
    except NeedsReview:
        return None


def category_rules(cur, property_id, category):
    """[(listing, rate, valid_from, valid_to)]: the property's rules for the category."""
    cur.execute("SELECT COALESCE(l.listing_key, l.listing_title), r.rate, r.valid_from, r.valid_to "
                "FROM APPORTIONMENT_RULE r JOIN LISTING l ON l.listing_id = r.listing_id "
                "WHERE l.property_id = ? AND r.category = ? ORDER BY r.valid_from, l.listing_id",
                property_id, category)
    return [tuple(row) for row in cur.fetchall()]


def property_listings(cur, property_id):
    """[(listing_id, name)] of the property: name is the config's listing key,
    else the title."""
    cur.execute("SELECT listing_id, COALESCE(listing_key, listing_title) FROM LISTING "
                "WHERE property_id = ? ORDER BY listing_id", property_id)
    return [(listing_id, name) for listing_id, name in cur.fetchall()]


def first_rule_date(cur, property_id):
    """Where the property's other rules start; with none, when its first
    listing was listed."""
    cur.execute("""
        SELECT COALESCE(
            (SELECT MIN(r.valid_from) FROM APPORTIONMENT_RULE r
             JOIN LISTING l ON l.listing_id = r.listing_id WHERE l.property_id = ?),
            (SELECT MIN(listed_from) FROM LISTING WHERE property_id = ?))
    """, property_id, property_id)
    return cur.fetchone()[0]


def covering_rule_start(cur, listing_ids, category, day):
    """Start of an existing rule for one of these listings in force on day, or None."""
    placeholders = ", ".join("?" * len(listing_ids))
    cur.execute(f"SELECT MIN(valid_from) FROM APPORTIONMENT_RULE "
                f"WHERE listing_id IN ({placeholders}) AND category = ? "
                f"AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)",
                *listing_ids, category, day, day)
    return cur.fetchone()[0]


def next_rule_start(cur, listing_id, category, day):
    """Where the listing's next rule for the category starts after day (the
    new rule ends there), or None."""
    cur.execute("SELECT MIN(valid_from) FROM APPORTIONMENT_RULE "
                "WHERE listing_id = ? AND category = ? AND valid_from > ?",
                listing_id, category, day)
    return cur.fetchone()[0]


def ask_required(label, parse):
    """Like ask_value, but with nothing to keep: Enter on its own cancels."""
    while True:
        text = input(f"  {label}: ").strip()
        if not text:
            raise Cancelled
        try:
            return parse(text)
        except (ValueError, InvalidOperation) as e:
            print(f"    not valid: {e}")


def ask_rule(cur, listings, category, start):
    """The new rule, asked for: each listing's share, from when, and why.
    Returns one row per listing with a share above 0, ending where that
    listing's next rule for the category starts. Raises Cancelled."""
    print(f"  New rule: each listing's share of a whole-property '{category}' expense "
          f"(Enter on its own cancels).")
    while True:
        rates = [(listing_id, name, ask_required(f"share for {name} (0 to 1, e.g. 0.4)", parse_rate))
                 for listing_id, name in listings]
        if 0 < sum(rate for _, _, rate in rates) <= 1:
            break
        print("    the shares must add up to more than 0 and at most 1")
    rates = [(listing_id, name, rate) for listing_id, name, rate in rates if rate > 0]
    while True:
        valid_from = ask_value("valid from (YYYY-MM-DD)", start, parse_date)
        clash = covering_rule_start(cur, [listing_id for listing_id, _, _ in rates],
                                    category, valid_from)
        if clash is None:
            break
        print(f"    a '{category}' rule from {clash} already covers that date: choose an earlier one")
    basis = ask_value("basis, why this share (blank = none)", None, partial(parse_text, 200))
    return [{"listing_id": listing_id, "listing": name, "category": category, "rate": rate,
             "valid_from": valid_from,
             "valid_to": next_rule_start(cur, listing_id, category, valid_from),
             "basis": basis}
            for listing_id, name, rate in rates]


def save_rule(cur, rows):
    """Insert the rule; refuse it (RuntimeError) if it overlaps another or
    takes a property's shares above 100%, the checks setup_property.py makes."""
    for r in rows:
        cur.execute("INSERT INTO APPORTIONMENT_RULE "
                    "(listing_id, category, rate, valid_from, valid_to, basis) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    r["listing_id"], r["category"], r["rate"], r["valid_from"],
                    r["valid_to"], r["basis"])
    check_rules(cur)


def config_entries(rows):
    """The rule as config/property.json 'apportionment' entries."""
    entries = []
    for r in rows:
        entry = {"listing": r["listing"], "category": r["category"], "rate": float(r["rate"]),
                 "valid_from": r["valid_from"].isoformat()}
        if r["valid_to"]:
            entry["valid_to"] = r["valid_to"].isoformat()
        if r["basis"]:
            entry["basis"] = r["basis"]
        entries.append(entry)
    return entries


def report_rule(rows):
    """After the rule is committed: the entries to copy into the config."""
    if rows:
        print('  Rule saved. Add it to config/property.json as well, under "apportionment":')
        for entry in config_entries(rows):
            print(f"    {json.dumps(entry)},")


def settle_rule(cur, chosen, expense):
    """Make sure a property-scope expense will be shared among the listings,
    asking the same question create_expenses.py does (would_be_shared). If
    not, the reviewer decides: add a rule, make it listing scope, mark it not
    an expense, or skip the receipt.

    expense: from expense_as_built(); None leaves it to create_expenses.py.
    Returns (action, decision, rule rows added, not yet committed); action is
    'expense', 'not_expense' or 'skip'."""
    if expense is None or expense["scope"] != "property" or would_be_shared(cur, expense) is not False:
        return "expense", chosen, []
    category, when, property_id = expense["category"], expense["expense_date"], expense["property_id"]
    rules = category_rules(cur, property_id, category)
    if rules:
        print(f"The '{category}' rules at this property don't cover this expense ({when}):")
        for name, rate, valid_from, valid_to in rules:
            print(f"  {name}: {rate} from {valid_from}" + (f" to {valid_to}" if valid_to else ""))
    else:
        print(f"No apportionment rule for '{category}' at this property, "
              f"so the listings' shares of it are unknown.")
    while True:
        choice = ask_choice("  [a]dd a rule  [l]isting scope instead  [n]ot an expense  "
                            "[s]kip this receipt: ", "alns")
        if choice == "s":
            return "skip", chosen, []
        if choice == "n":
            return "not_expense", chosen, []
        if choice == "l":
            return "expense", {**chosen, "scope": "listing"}, []
        # Suggested start: the month of the expense, or earlier if other rules are
        start = min(first_rule_date(cur, property_id), when.replace(day=1))
        try:
            rows = ask_rule(cur, property_listings(cur, property_id), category, start)
        except Cancelled:
            print("  no rule added")
            continue
        save_rule(cur, rows)
        if would_be_shared(cur, expense) is False:
            raise RuntimeError(f"Not saved: the new rule doesn't cover this expense's months "
                               f"({when}); start it earlier")
        return "expense", chosen, rows


# ------------------------------------------------------------------
# Modes
# ------------------------------------------------------------------
def review_queue(db, cur, categories, rules):
    todo = [r for r in load_receipts(cur) if r["status"] == "needs_review"]
    print(f"{len(todo)} receipts to review")
    types, properties = expense_types(cur), listing_properties(cur)

    for receipt in todo:
        rid = receipt["receipt_id"]
        resolved = resolve(receipt, rules)
        routed = listing_for(cur, receipt["recipient"])
        answers = model_answers(cur, rid)
        values = proposal(receipt, resolved, answers)
        show(receipt, resolved, values, open_issue_rows(cur, rid), answers)
        open_file(receipt)

        complete = all(values[k] is not None for k in KEY_FIELDS)
        menu = (("[a]ccept as shown  " if complete else "")
                + "[e]xpense with changes  [n]ot an expense  [s]kip  [q]uit: ")
        choice = ask_choice(menu, "aenqs" if complete else "enqs")
        if choice == "q":
            return
        if choice == "s":
            continue

        new_rule = []
        try:
            if choice in ("a", "e"):
                chosen = values if choice == "a" else edit(values, categories)
                action, chosen, new_rule = settle_rule(
                    cur, chosen,
                    expense_as_built(cur, receipt, resolved, chosen, routed, types, properties))
                if action == "skip":
                    db.rollback()
                    print("  skipped")
                    continue
                if action == "not_expense":
                    choice = "n"
            if choice in ("a", "e"):
                if choice == "a" and chosen == values:
                    record_review(cur, rid, "expense", chosen, note="accepted as shown")
                    resolve_issues(cur, rid, "review: accepted")
                else:
                    record_review(cur, rid, "expense", chosen, note="expense with changes")
                    resolve_issues(cur, rid, "review: expense with changes")
                set_status(cur, rid, "categorised")
            else:
                reason, duplicate_of, note = ask_not_expense()
                record_review(cur, rid, "not_expense", reason=reason,
                              duplicate_of=duplicate_of, note=note)
                resolve_issues(cur, rid, f"review: not an expense ({reason})")
                set_status(cur, rid, "not_expense")
                chosen = None
            db.commit()
            print("  saved")
            report_rule(new_rule)
        except pyodbc.Error as e:
            db.rollback()
            print(f"  NOT saved: {e}")
            continue
        except RuntimeError as e:                # the new rule failed its checks
            db.rollback()
            print(f"  {e}")
            continue

        if chosen is not None and (choice == "e" or chosen["supplier"] != values["supplier"]):
            try:
                maybe_remember(cur, resolved, chosen, routed)
                db.commit()
            except pyodbc.Error as e:
                db.rollback()
                print(f"  rule NOT saved: {e}")


def review_audit(db, cur, categories, rules, show_all, expense_ids=None):
    """Audit pipeline expenses: the given IDs (whatever their state), or else
    unverified ones of AUDIT_THRESHOLD or more (all unverified with show_all)."""
    types, properties = expense_types(cur), listing_properties(cur)
    columns_sql = ("expense_id, receipt_id, expense_date, expense_amount, supplier, "
                   "category, scope, expense_type, booking_id")
    if expense_ids:
        placeholders = ", ".join("?" * len(expense_ids))
        cur.execute(f"SELECT {columns_sql} FROM EXPENSE "
                    f"WHERE expense_id IN ({placeholders}) ORDER BY expense_id",
                    *expense_ids)
    else:
        cur.execute(f"""
            SELECT {columns_sql}
            FROM EXPENSE
            WHERE extracted_by = 'pipeline' AND verified_by_user = 0
              AND (? = 1 OR expense_amount >= ?)
            ORDER BY expense_amount DESC
        """, 1 if show_all else 0, AUDIT_THRESHOLD)
    columns = [d[0] for d in cur.description]
    expenses = [dict(zip(columns, row)) for row in cur.fetchall()]
    receipts = {r["receipt_id"]: r for r in load_receipts(cur)}
    print(f"{len(expenses)} expenses to audit")

    for expense in expenses:
        rid = expense["receipt_id"]
        receipt = receipts.get(rid)
        if receipt is None:
            # Only receipt-based expenses can be rebuilt by create_expenses
            print(f"\nExpense {expense['expense_id']} has no receipt; skipped")
            continue

        values = {k: expense[k] for k in KEY_FIELDS + ("expense_type", "booking_id")}
        print("\n" + "=" * 72)
        print(f"Expense {expense['expense_id']}   from receipt {rid}")
        for key, value in values.items():
            print(f"  {key:16} {value}")
        for a in model_answers(cur, rid):
            print(f"{a['model']}: {a['category']}/{a['scope']}  {a['action_reason']}")
        open_file(receipt)

        choice = ask_choice("[c]onfirm  [e] change  [n]ot an expense  [s]kip  [q]uit: ",
                            "cenqs")
        if choice == "q":
            return
        if choice == "s":
            continue

        new_rule = []
        try:
            if choice == "c":
                cur.execute("UPDATE EXPENSE SET verified_by_user = 1 WHERE expense_id = ?",
                            expense["expense_id"])
                record_review(cur, rid, "expense", values, note="audit: confirmed")
            elif choice == "e":
                # Removed first: settle_rule's check would meet it as a duplicate invoice
                cur.execute("DELETE FROM EXPENSE WHERE expense_id = ?", expense["expense_id"])
                chosen = edit(values, categories)
                action, chosen, new_rule = settle_rule(
                    cur, chosen,
                    expense_as_built(cur, receipt, resolve(receipt, rules), chosen,
                                     listing_for(cur, receipt["recipient"]), types, properties))
                if action == "skip":
                    db.rollback()                    # the expense stays as it was
                    print("  skipped")
                    continue
                if action == "not_expense":
                    choice = "n"
                else:
                    record_review(cur, rid, "expense", chosen, note="audit: changed")
                    set_status(cur, rid, "categorised")
            if choice == "n":
                reason, duplicate_of, note = ask_not_expense()
                record_review(cur, rid, "not_expense", reason=reason,
                              duplicate_of=duplicate_of, note=note)
                cur.execute("DELETE FROM EXPENSE WHERE expense_id = ?", expense["expense_id"])
                set_status(cur, rid, "not_expense")
            db.commit()
            print("  saved")
            report_rule(new_rule)
        except pyodbc.Error as e:
            db.rollback()
            print(f"  NOT saved: {e}")
        except RuntimeError as e:                # the new rule failed its checks
            db.rollback()
            print(f"  {e}")


def main():
    args = sys.argv[1:]
    target = "local" if "local" in args else "azure"
    expense_ids = ([int(a) for a in args[args.index("--expense") + 1:] if a.isdigit()]
                   if "--expense" in args else None)

    db = connect_db(target)
    cur = db.cursor()
    try:
        cur.execute("SELECT category_code FROM CATEGORY ORDER BY category_code")
        categories = [row[0] for row in cur.fetchall()]
        if expense_ids or "--audit" in args or "--audit-all" in args:
            review_audit(db, cur, categories, load_rules(cur), show_all="--audit-all" in args,
                         expense_ids=expense_ids)
        else:
            review_queue(db, cur, categories, load_rules(cur))
    finally:
        db.close()
    print("\nDone. Run create_expenses.py to build expenses for reviewed receipts.")


if __name__ == "__main__":
    main()