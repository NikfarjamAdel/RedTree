-- 31_load_assertions.sql
--
-- Checks that a load is complete and correct. Each query returns no rows
-- when the data is right; any rows fail the load. Run immediately after
-- loading (load_airbnb.py does): checks 1, 3 and 4 read the staging table,
-- which is replaced on every load.


-- CHECK 1: Loaded payouts must reconcile against the source export.
--
-- PAYOUT.net_amount is computed as gross_amount - platform_fee, where
-- gross was derived at load time as (Amount + Service fee). So net_amount
-- must come back to the CSV's Amount exactly. Any row here means the
-- derivation is wrong or the wrong staging row was matched.
--
-- Amount is used rather than the export's own Gross earnings column,
-- which is not consistently defined across exports.
--
-- Note: only meaningful while staging still holds the export these
-- bookings came from. Staging is truncated on each load, so run this
-- immediately after loading, not weeks later.

SELECT b.confirmation_code, p.net_amount, s.stg_amount
FROM PAYOUT p
JOIN BOOKING b ON b.booking_id = p.booking_id
JOIN STG_AIRBNB_EARNINGS s ON s.stg_confirmation_code = b.confirmation_code
WHERE b.booking_data_source = 'real'
AND p.net_amount <> TRY_CAST(s.stg_amount AS DECIMAL(10,2));

GO
-- CHECK 2: Every listing named in the export must exist in LISTING.
--
-- The transform joins staging to LISTING on airbnb_name. An unmatched
-- name is silently dropped by that inner join, so a new or renamed
-- listing produces a successful load that inserted nothing.
--
-- A violation means either a genuinely new listing (add it to the
-- config) or a rename on Airbnb's side (update airbnb_name in the config).
-- Either way it is a decision, not something to auto-create. Then run
-- setup_property.py.
SELECT DISTINCT stg.stg_listing
FROM STG_AIRBNB_EARNINGS stg
WHERE stg.stg_type = 'Reservation'
  AND NOT EXISTS (SELECT 1 FROM LISTING l WHERE l.airbnb_name = stg.stg_listing);
GO

-- CHECK 3: Every real booking missing from the export must be cancelled.
--
-- Each export lists every reservation to date (paid and upcoming) except,
-- as far as seen, cancelled ones that paid out nothing: Airbnb leaves those
-- out. (A cancelled one that paid out stays in, labelled 'Cancelled...' from
-- December 2026: see CHECK 6.) A booking can be cancelled after it was
-- loaded (53_apply_ical_changes.sql records it from the calendar), so it
-- stays in BOOKING but is absent from later exports. Any other real
-- booking absent from the export has gone missing for a reason worth a look.
--
-- This was once a count (staged reservations = real bookings), which every
-- cancellation of an already-loaded booking broke. The other direction, a
-- staged reservation that produced no booking, is CHECK 4.
SELECT b.confirmation_code, b.check_in, b.check_out
FROM BOOKING b
WHERE b.booking_data_source = 'real'
  AND NOT EXISTS (SELECT 1 FROM STG_AIRBNB_EARNINGS s
                  WHERE s.stg_type = 'Reservation'
                    AND s.stg_confirmation_code = b.confirmation_code)
  AND NOT EXISTS (SELECT 1 FROM BOOKING_HISTORY h
                  WHERE h.booking_id = b.booking_id AND h.action_type = 'cancelled');
GO


-- CHECK 4: Every staged reservation must have become a booking.
--
-- A row here means a reservation was dropped, most likely because its
-- Listing name in the CSV doesn't match any LISTING.airbnb_name.
SELECT s.stg_confirmation_code, s.stg_listing
FROM STG_AIRBNB_EARNINGS s
WHERE s.stg_type = 'Reservation'
  AND NOT EXISTS (SELECT 1 FROM BOOKING b
                  WHERE b.confirmation_code = s.stg_confirmation_code);

GO

-- CHECK 5: Every real booking's stay nights match its current dates
-- exactly; a cancelled booking has none.
SELECT b.confirmation_code, b.check_in, b.check_out, COUNT(s.night_date) AS nights
FROM BOOKING b
LEFT JOIN STAY_NIGHT s ON s.booking_id = b.booking_id
WHERE b.booking_data_source = 'real'
GROUP BY b.booking_id, b.confirmation_code, b.check_in, b.check_out
HAVING COUNT(s.night_date) <>
       CASE WHEN EXISTS (SELECT 1 FROM BOOKING_HISTORY h
                         WHERE h.booking_id = b.booking_id AND h.action_type = 'cancelled')
            THEN 0
            ELSE DATEDIFF(DAY, b.check_in, b.check_out) END;
GO




-- CHECK 6: Every cancellation in the export was already caught by the calendar.
--
-- Cancellations are recorded from the calendar only (53_apply_ical_changes.sql),
-- the day after they happen. The export's Booking status (December 2026 on)
-- never changes data; it is the safety net here. A reservation it marks
-- 'Cancelled...' must already show one of the calendar's two outcomes:
--   cancelled before arrival            -> a 'cancelled' event
--   remaining nights cancelled mid-stay -> a check-out correction (the only
--                                          way a guest can leave early)
-- A row here means the calendar missed it: e.g. booked and cancelled
-- between two daily fetches, or removed mid-stay rather than shortened.
-- Rarely, the export was taken after a cancellation the calendar hadn't
-- fetched yet: the next run's calendar catches it and this check clears.
-- Not checked: stays that ended before the listing's first calendar
-- snapshot (or with none at all), which the calendar could never have seen.
SELECT b.confirmation_code, b.check_in, b.check_out, s.stg_booking_status
FROM STG_AIRBNB_EARNINGS s
JOIN BOOKING b ON b.confirmation_code = s.stg_confirmation_code
WHERE s.stg_type = 'Reservation'
  AND s.stg_booking_status LIKE 'Cancelled%'
  AND b.check_out > (SELECT CAST(MIN(i.fetched_at) AS DATE)
                     FROM ICAL_SNAPSHOT i
                     WHERE i.listing_id = b.listing_id)
  AND NOT EXISTS (SELECT 1 FROM BOOKING_HISTORY h
                  WHERE h.booking_id = b.booking_id AND h.action_type = 'cancelled')
  AND NOT EXISTS (SELECT 1 FROM BOOKING_CORRECTION c
                  WHERE c.confirmation_code = b.confirmation_code AND c.field = 'check_out');
GO


-- CHECK 7: No booking the export shows as live was cancelled before it.
--
-- The reverse of CHECK 6: a 'cancelled' event dated before the export's
-- date, on a reservation the export still lists as Confirmed, Currently
-- hosting or Past guest, means the calendar inferred a cancellation that
-- didn't happen, and its nights were removed. (One way: the feed served a
-- valid but empty calendar, so every upcoming booking looked removed.)
-- A cancellation dated on or after the export's date is expected: it
-- happened after the export was taken. The export's date is in the file
-- name: airbnb_[upcoming_]YYYY-MM-DD.csv.
SELECT b.confirmation_code, b.check_in, b.check_out, s.stg_booking_status,
       h.action_date AS cancelled_on, s.stg_source_file
FROM STG_AIRBNB_EARNINGS s
JOIN BOOKING b ON b.confirmation_code = s.stg_confirmation_code
JOIN BOOKING_HISTORY h ON h.booking_id = b.booking_id AND h.action_type = 'cancelled'
WHERE s.stg_type = 'Reservation'
  AND s.stg_booking_status IN ('Confirmed', 'Currently hosting', 'Past guest')
  AND CAST(h.action_date AS DATE) < TRY_CONVERT(DATE, LEFT(RIGHT(s.stg_source_file, 14), 10));
GO


-- CHECK 8: Every Booking status is one these checks understand.
--
-- CHECKS 6 and 7 read 'Cancelled...' as cancelled and three values as live.
-- Any other value (a new one from Airbnb, or none on a reservation in a file
-- that has the column) stops the load until it is added to one side here.
-- Older exports have no such column: their status is NULL and not checked.
SELECT DISTINCT s.stg_booking_status
FROM STG_AIRBNB_EARNINGS s
WHERE s.stg_type = 'Reservation'
  AND s.stg_booking_status IS NOT NULL
  AND s.stg_booking_status NOT LIKE 'Cancelled%'
  AND s.stg_booking_status NOT IN ('Confirmed', 'Currently hosting', 'Past guest');
GO


-- CHECK 9: Every booking's guest counts match the latest staged export.
--
-- Like CHECK 1 for money: 50_transform.sql copies Adults, Children and
-- Infants from the newest export in the load. A row here means a booking
-- was missed or the copy is wrong, or the export holds a value that isn't
-- a whole number (which would otherwise be stored as NULL without notice).
WITH latest AS (
    SELECT stg_confirmation_code AS code,
           NULLIF(stg_adults,   '') AS adults,
           NULLIF(stg_children, '') AS children,
           NULLIF(stg_infants,  '') AS infants,
           ROW_NUMBER() OVER (
               PARTITION BY stg_confirmation_code
               ORDER BY TRY_CONVERT(DATE, LEFT(RIGHT(stg_source_file, 14), 10)) DESC,
                        stg_id DESC) AS rn
    FROM STG_AIRBNB_EARNINGS
    WHERE stg_type = 'Reservation'
      AND NULLIF(stg_adults, '') IS NOT NULL
)
SELECT b.confirmation_code,
       b.adults, b.children, b.infants,
       l.adults AS export_adults, l.children AS export_children, l.infants AS export_infants
FROM latest l
JOIN BOOKING b ON b.confirmation_code = l.code
WHERE l.rn = 1
  AND (   (l.adults   IS NOT NULL AND TRY_CAST(l.adults   AS INT) IS NULL)
       OR (l.children IS NOT NULL AND TRY_CAST(l.children AS INT) IS NULL)
       OR (l.infants  IS NOT NULL AND TRY_CAST(l.infants  AS INT) IS NULL)
       OR ISNULL(b.adults,   -1) <> ISNULL(TRY_CAST(l.adults   AS INT), -1)
       OR ISNULL(b.children, -1) <> ISNULL(TRY_CAST(l.children AS INT), -1)
       OR ISNULL(b.infants,  -1) <> ISNULL(TRY_CAST(l.infants  AS INT), -1));
GO
