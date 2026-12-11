"""Checks 3 and 6 to 9 in 31_load_assertions.sql, run against the LOCAL
database inside a transaction that is rolled back, and skipped when it isn't
reachable.

Check 3: a real booking missing from the latest export must have been
cancelled. Airbnb leaves cancelled reservations that paid out nothing out of
later exports, so a booking cancelled after it was loaded is expected to be
missing; any other missing booking fails the load.

Checks 6 to 8: the export's Booking status as a safety net for the calendar,
which alone records cancellations. Check 9: guest counts match the export.

Every test booking stays 1 to 3 February 2030 and is staged from an export
dated 1 March 2030.
"""
import uuid

import pytest
from engine_setup import REPO_ROOT
from sql_runner import split_batches

pytestmark = pytest.mark.db      # every test in this file needs a built database

BATCHES = split_batches((REPO_ROOT / "sql" / "31_load_assertions.sql").read_text())


def check(n):
    return next(batch for batch in BATCHES if f"-- CHECK {n}:" in batch)


EXPORT = "airbnb_2030-03-01.csv"


@pytest.fixture
def cur(local_db):
    cursor = local_db.cursor()
    yield cursor
    cursor.close()


@pytest.fixture
def listing(cur):
    """A new listing of a new property, and a guest: (listing_id, guest_id)."""
    key = f"test-{uuid.uuid4().hex[:8]}"
    cur.execute("INSERT INTO PROPERTY (property_key, property_name) VALUES (?, ?)", key, key)
    cur.execute("INSERT INTO LISTING (listing_title, listing_status, listed_from, property_id) "
                "SELECT ?, 'active', '2030-01-01', property_id FROM PROPERTY WHERE property_key = ?",
                key, key)
    cur.execute("SELECT MAX(listing_id) FROM LISTING")
    listing_id = cur.fetchone()[0]
    cur.execute("INSERT INTO GUEST (display_name) OUTPUT INSERTED.guest_id VALUES ('Test guest')")
    return listing_id, cur.fetchone()[0]


@pytest.fixture
def add_booking(cur, listing):
    """add_booking(in_export, cancelled, ...) -> a new real booking's confirmation code.

    status      the export's Booking status (None: an older export without one)
    counts      the export's (Adults, Children, Infants), as text
    cancelled_on  the date of the booking's 'cancelled' event
    corrected   whether it has a check-out correction (an early departure)
    """
    listing_id, guest_id = listing

    def add(in_export, cancelled, status=None, counts=(None, None, None),
            cancelled_on="2030-01-15", corrected=False):
        code = f"T{uuid.uuid4().hex[:9].upper()}"
        cur.execute("INSERT INTO BOOKING (confirmation_code, guest_id, listing_id, booked_on, "
                    "check_in, check_out, nightly_rate, cleaning_fee, source, booking_data_source) "
                    "OUTPUT INSERTED.booking_id "
                    "VALUES (?, ?, ?, '2030-01-01', '2030-02-01', '2030-02-03', 100, 50, "
                    "'airbnb', 'real')", code, guest_id, listing_id)
        booking_id = cur.fetchone()[0]
        if in_export:
            cur.execute("INSERT INTO STG_AIRBNB_EARNINGS (stg_source_file, stg_file_kind, "
                        "stg_type, stg_confirmation_code, stg_booking_status, "
                        "stg_adults, stg_children, stg_infants) "
                        "VALUES (?, 'paid', 'Reservation', ?, ?, ?, ?, ?)",
                        EXPORT, code, status, *counts)
        if cancelled:
            cur.execute("INSERT INTO BOOKING_HISTORY (booking_id, action_type, action_date, reason) "
                        "VALUES (?, 'cancelled', ?, 'test')", booking_id, cancelled_on)
        if corrected:
            cur.execute("INSERT INTO BOOKING_CORRECTION (confirmation_code, field, corrected_value, "
                        "reason, source) VALUES (?, 'check_out', '2030-02-02', 'test', 'manual')",
                        code)
        return code

    return add


@pytest.fixture
def calendar_since(cur, listing):
    """calendar_since(day): the listing's first calendar snapshot was fetched that day."""
    listing_id, _ = listing

    def add(day):
        cur.execute("INSERT INTO ICAL_SNAPSHOT (listing_id, fetched_at, blob_url, content_hash) "
                    "VALUES (?, ?, 'https://example.com/test.ics', REPLICATE('a', 64))",
                    listing_id, day)

    return add


def flagged(cur, n, codes):
    """The given codes among those check n returns (its first column)."""
    cur.execute(check(n))
    return {row[0] for row in cur.fetchall()} & set(codes)


# ---------------------------------------------------------------- check 3

def test_a_booking_in_the_export_passes(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False)
    assert flagged(cur, 3, [code]) == set()


def test_a_cancelled_booking_missing_from_the_export_passes(cur, add_booking):
    # cancelled after it was loaded: Airbnb leaves it out of later exports
    code = add_booking(in_export=False, cancelled=True)
    assert flagged(cur, 3, [code]) == set()


def test_a_cancelled_booking_still_in_the_export_passes(cur, add_booking):
    # cancelled after the export was taken
    code = add_booking(in_export=True, cancelled=True)
    assert flagged(cur, 3, [code]) == set()


def test_a_booking_missing_from_the_export_without_a_cancellation_fails(cur, add_booking):
    kept = add_booking(in_export=True, cancelled=False)
    missing = add_booking(in_export=False, cancelled=False)
    assert flagged(cur, 3, [kept, missing]) == {missing}


# ---------------------------------------------------------------- check 6

def test_a_cancellation_the_calendar_caught_passes(cur, add_booking, calendar_since):
    calendar_since("2030-01-01")
    code = add_booking(in_export=True, cancelled=True, status="Cancelled by guest")
    assert flagged(cur, 6, [code]) == set()


def test_an_early_departure_the_calendar_caught_passes(cur, add_booking, calendar_since):
    # the guest cancelled the remaining nights: a check-out correction, no 'cancelled' event
    calendar_since("2030-01-01")
    code = add_booking(in_export=True, cancelled=False, status="Cancelled by guest",
                       corrected=True)
    assert flagged(cur, 6, [code]) == set()


def test_a_cancellation_the_calendar_missed_fails(cur, add_booking, calendar_since):
    calendar_since("2030-01-01")
    caught = add_booking(in_export=True, cancelled=True, status="Cancelled by host")
    missed = add_booking(in_export=True, cancelled=False, status="Cancelled by guest")
    assert flagged(cur, 6, [caught, missed]) == {missed}


def test_a_stay_that_ended_before_the_calendar_began_is_not_checked(cur, add_booking,
                                                                     calendar_since):
    calendar_since("2030-02-10")        # after the stay's check-out on 3 February
    code = add_booking(in_export=True, cancelled=False, status="Cancelled by guest")
    assert flagged(cur, 6, [code]) == set()


def test_a_listing_without_any_calendar_is_not_checked(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False, status="Cancelled by guest")
    assert flagged(cur, 6, [code]) == set()


# ---------------------------------------------------------------- check 7

def test_a_live_booking_cancelled_before_the_export_fails(cur, add_booking):
    # the calendar recorded a cancellation on 15 January; the March export says it stayed
    code = add_booking(in_export=True, cancelled=True, status="Past guest")
    assert flagged(cur, 7, [code]) == {code}


def test_a_booking_cancelled_after_the_export_was_taken_passes(cur, add_booking):
    code = add_booking(in_export=True, cancelled=True, status="Confirmed",
                       cancelled_on="2030-03-02")
    assert flagged(cur, 7, [code]) == set()


def test_a_live_booking_without_a_cancellation_passes(cur, add_booking):
    codes = [add_booking(in_export=True, cancelled=False, status=status)
             for status in ("Confirmed", "Currently hosting", "Past guest")]
    assert flagged(cur, 7, codes) == set()


# ---------------------------------------------------------------- check 8

def test_known_statuses_pass_and_an_unknown_one_fails(cur, add_booking):
    for status in ("Confirmed", "Currently hosting", "Past guest",
                   "Cancelled by guest", "Cancelled by host", "Pending review"):
        add_booking(in_export=True, cancelled=False, status=status)
    cur.execute(check(8))
    found = {row[0] for row in cur.fetchall()}
    assert "Pending review" in found
    assert not found & {"Confirmed", "Currently hosting", "Past guest",
                        "Cancelled by guest", "Cancelled by host"}


# ---------------------------------------------------------------- check 9

def test_guest_counts_that_match_the_export_pass(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False, counts=("2", "1", "0"))
    cur.execute("UPDATE BOOKING SET adults = 2, children = 1, infants = 0, number_of_guests = 3 "
                "WHERE confirmation_code = ?", code)
    assert flagged(cur, 9, [code]) == set()


def test_guest_counts_missing_from_a_booking_fail(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False, counts=("2", "1", "0"))
    assert flagged(cur, 9, [code]) == {code}


def test_a_guest_count_that_is_not_a_number_fails(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False, counts=("two", "0", "0"))
    assert flagged(cur, 9, [code]) == {code}
