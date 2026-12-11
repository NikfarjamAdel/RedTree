"""read_export: which export columns reach staging. Made-up rows only."""
import pytest
from load_airbnb import COLUMNS, IGNORED, read_export

# The November 2026 earnings export's header: no status or guest counts
OLD_HEADER = [
    "Date", "Arriving by date", "Type", "Confirmation Code", "Booking date",
    "Start date", "End date", "Nights", "Guest", "Listing", "Details",
    "Reference code", "Currency", "Amount", "Paid out", "Service fee",
    "Fast pay fee", "Cleaning fee", "Gross earnings", "Airbnb remitted tax",
    "Earnings year",
]

# The December 2026 format, Contact included (as when it isn't unticked)
NEW_HEADER = [
    "Date", "Arriving by date", "Type", "Confirmation Code", "Booking status",
    "Booking date", "Start date", "End date", "Nights", "Guest", "Contact",
    "Adults", "Children", "Infants", "Listing", "Details", "Reference code",
    "Currency", "Amount", "Paid out", "Service fee", "Fast pay fee",
    "Cleaning fee", "Gross earnings", "Airbnb remitted tax", "Earnings year",
]


def csv_bytes(header, row):
    assert len(header) == len(row)
    return (",".join(header) + "\n" + ",".join(row) + "\n").encode()


def reservation(header, **values):
    """One row for the header: empty except the values given (by column)."""
    return [values.get(column, "") for column in header]


def test_new_format_maps_status_and_guest_counts():
    row = reservation(NEW_HEADER, **{"Type": "Reservation", "Confirmation Code": "HMTEST0001",
                                     "Booking status": "Cancelled by guest", "Adults": "2",
                                     "Children": "1", "Infants": "0"})
    df = read_export(csv_bytes(NEW_HEADER, row), "airbnb_2026-12-11.csv")
    first = df.iloc[0]
    assert first["stg_booking_status"] == "Cancelled by guest"
    assert (first["stg_adults"], first["stg_children"], first["stg_infants"]) == ("2", "1", "0")


def test_contact_never_reaches_staging():
    row = reservation(NEW_HEADER, **{"Type": "Reservation", "Contact": "+61 400 000 000"})
    df = read_export(csv_bytes(NEW_HEADER, row), "airbnb_upcoming_2026-12-11.csv")
    assert "Contact" not in df.columns
    assert not df.isin(["+61 400 000 000"]).any().any()


def test_old_format_still_loads():
    row = reservation(OLD_HEADER, **{"Type": "Reservation", "Confirmation Code": "HMTEST0002"})
    df = read_export(csv_bytes(OLD_HEADER, row), "airbnb_2026-11-02.csv")
    assert df.iloc[0]["stg_confirmation_code"] == "HMTEST0002"
    assert "stg_booking_status" not in df.columns      # stays NULL in staging


def test_every_kept_column_is_a_staging_name():
    df = read_export(csv_bytes(NEW_HEADER, reservation(NEW_HEADER)), "airbnb_2026-12-11.csv")
    assert set(df.columns) == set(COLUMNS.values())


@pytest.mark.parametrize("column", ["Payout status", "Guest email"])
def test_unknown_column_stops_the_load(column):
    header = OLD_HEADER + [column]
    with pytest.raises(ValueError, match=f"airbnb_2027-01-05.csv: unknown column.*{column}"):
        read_export(csv_bytes(header, reservation(header)), "airbnb_2027-01-05.csv")


def test_ignored_and_loaded_columns_do_not_overlap():
    assert not IGNORED & set(COLUMNS)
