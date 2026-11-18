"""Check 3 in 31_load_assertions.sql: a real booking missing from the latest
export must have been cancelled. Airbnb leaves cancelled reservations out of
later exports, so a booking cancelled after it was loaded is expected to be
missing; any other missing booking fails the load.

These run the real check against the LOCAL database, inside a transaction
that is rolled back, and are skipped when it isn't reachable.
"""
import uuid

import pytest
from engine_setup import REPO_ROOT
from sql_runner import split_batches

pytestmark = pytest.mark.db      # every test in this file needs a built database

CHECK_3 = next(batch for batch in split_batches(
    (REPO_ROOT / "sql" / "31_load_assertions.sql").read_text()) if "CHECK 3:" in batch)


@pytest.fixture
def cur(local_db):
    cursor = local_db.cursor()
    yield cursor
    cursor.close()


@pytest.fixture
def add_booking(cur):
    """add_booking(in_export, cancelled) -> a new real booking's confirmation code."""
    key = f"test-{uuid.uuid4().hex[:8]}"
    cur.execute("INSERT INTO PROPERTY (property_key, property_name) VALUES (?, ?)", key, key)
    cur.execute("INSERT INTO LISTING (listing_title, listing_status, listed_from, property_id) "
                "SELECT ?, 'active', '2030-01-01', property_id FROM PROPERTY WHERE property_key = ?",
                key, key)
    cur.execute("SELECT MAX(listing_id) FROM LISTING")
    listing_id = cur.fetchone()[0]
    cur.execute("INSERT INTO GUEST (display_name) OUTPUT INSERTED.guest_id VALUES ('Test guest')")
    guest_id = cur.fetchone()[0]

    def add(in_export, cancelled):
        code = f"T{uuid.uuid4().hex[:9].upper()}"
        cur.execute("INSERT INTO BOOKING (confirmation_code, guest_id, listing_id, booked_on, "
                    "check_in, check_out, nightly_rate, cleaning_fee, source, booking_data_source) "
                    "OUTPUT INSERTED.booking_id "
                    "VALUES (?, ?, ?, '2030-01-01', '2030-02-01', '2030-02-03', 100, 50, "
                    "'airbnb', 'real')", code, guest_id, listing_id)
        booking_id = cur.fetchone()[0]
        if in_export:
            cur.execute("INSERT INTO STG_AIRBNB_EARNINGS (stg_source_file, stg_file_kind, "
                        "stg_type, stg_confirmation_code) "
                        "VALUES ('airbnb_2030-03-01.csv', 'paid', 'Reservation', ?)", code)
        if cancelled:
            cur.execute("INSERT INTO BOOKING_HISTORY (booking_id, action_type, action_date, reason) "
                        "VALUES (?, 'cancelled', '2030-01-15', 'test')", booking_id)
        return code

    return add


def flagged(cur, codes):
    cur.execute(CHECK_3)
    return {row[0] for row in cur.fetchall()} & set(codes)


def test_a_booking_in_the_export_passes(cur, add_booking):
    code = add_booking(in_export=True, cancelled=False)
    assert flagged(cur, [code]) == set()


def test_a_cancelled_booking_missing_from_the_export_passes(cur, add_booking):
    # cancelled after it was loaded: Airbnb leaves it out of later exports
    code = add_booking(in_export=False, cancelled=True)
    assert flagged(cur, [code]) == set()


def test_a_cancelled_booking_still_in_the_export_passes(cur, add_booking):
    # cancelled after the export was taken
    code = add_booking(in_export=True, cancelled=True)
    assert flagged(cur, [code]) == set()


def test_a_booking_missing_from_the_export_without_a_cancellation_fails(cur, add_booking):
    kept = add_booking(in_export=True, cancelled=False)
    missing = add_booking(in_export=False, cancelled=False)
    assert flagged(cur, [kept, missing]) == {missing}
