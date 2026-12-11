
-- 50_transform.sql
-- Staging -> operational tables. Idempotent on confirmation_code.
-- Run after 40_stage.sql and python/load_airbnb.py.

INSERT INTO GUEST (display_name)
SELECT DISTINCT s.stg_guest_name
FROM STG_AIRBNB_EARNINGS s
WHERE s.stg_type = 'Reservation'
  AND NOT EXISTS (SELECT 1 FROM GUEST g WHERE g.display_name = s.stg_guest_name);

WITH src AS (
    SELECT stg.stg_confirmation_code                                AS confirmation_code,
           stg.stg_guest_name                                       AS guest_name,
           stg.stg_listing                                          AS listing_name,
           TRY_CONVERT(DATETIME, stg.stg_booking_date, 101)         AS booked_on,
           TRY_CONVERT(DATE,     stg.stg_start_date,   101)         AS check_in,
           TRY_CONVERT(DATE,     stg.stg_end_date,     101)         AS check_out,
           TRY_CAST(stg.stg_amount       AS DECIMAL(10,2))          AS amount,
           TRY_CAST(stg.stg_service_fee  AS DECIMAL(10,2))          AS service_fee,
           TRY_CAST(stg.stg_cleaning_fee AS DECIMAL(10,2))          AS cleaning_fee
    FROM STG_AIRBNB_EARNINGS stg
    WHERE stg.stg_type = 'Reservation'
)
INSERT INTO BOOKING (confirmation_code, guest_id, listing_id, booked_on,
                     check_in, check_out, nightly_rate, cleaning_fee,
                     source, booking_data_source)
SELECT src.confirmation_code,
       g.guest_id,
       l.listing_id,
       src.booked_on,
       src.check_in,
       src.check_out,
       (src.amount + src.service_fee - src.cleaning_fee)
           / NULLIF(DATEDIFF(DAY, src.check_in, src.check_out), 0),
       src.cleaning_fee,
       'airbnb',
       'real'
FROM src
JOIN GUEST   g ON g.display_name  = src.guest_name
JOIN LISTING l ON l.airbnb_name = src.listing_name
WHERE NOT EXISTS (
        SELECT 1 FROM BOOKING b
        WHERE b.confirmation_code = src.confirmation_code
      );



WITH src AS (
  SELECT stg.stg_confirmation_code                        AS code,
         TRY_CONVERT(DATE, stg.stg_date, 101)             AS payout_date,
         TRY_CAST(stg.stg_amount      AS DECIMAL(10,2))   AS amount,
         TRY_CAST(stg.stg_service_fee AS DECIMAL(10,2))   AS platform_fee,
         stg.stg_currency                                 AS currency
  FROM STG_AIRBNB_EARNINGS stg
  WHERE stg.stg_type = 'Reservation'
  AND stg.stg_file_kind = 'paid'
)
INSERT INTO PAYOUT (booking_id, payout_date, gross_amount, platform_fee, currency)
SELECT b.booking_id, src.payout_date,
       src.amount + src.platform_fee, src.platform_fee, src.currency
FROM src
JOIN BOOKING b ON b.confirmation_code = src.code
WHERE NOT EXISTS (SELECT 1 FROM PAYOUT p WHERE p.booking_id = b.booking_id);

GO
-- STEP 3b: Booking history for real bookings.
--
-- The earnings export carries no dated status events, so these are
-- inferred: every loaded booking was confirmed when booked, and is
-- completed once its check-out date has passed (54_sync_bookings.sql).
-- Cancellations come only from the calendar (53_apply_ical_changes.sql),
-- which sees them the next day. Idempotent on (booking, action).
--
-- The export's Booking status (December 2026 on) is staged but never
-- changes data: it is a cross-check in 31_load_assertions.sql that the
-- calendar caught every cancellation. It can't be used directly: a guest
-- who leaves early cancels the remaining nights, so 'Cancelled by guest'
-- can mark a stay that happened, while a 'cancelled' event here means the
-- stay never did (54_sync_bookings.sql removes all its nights).

INSERT INTO BOOKING_HISTORY (booking_id, action_type, action_date, reason)
SELECT b.booking_id, 'confirmed', b.booked_on, 'Inferred from earnings export'
FROM BOOKING b
WHERE b.booking_data_source = 'real'
  AND NOT EXISTS (SELECT 1 FROM BOOKING_HISTORY h
                  WHERE h.booking_id = b.booking_id AND h.action_type = 'confirmed');


GO
-- STEP 3c: Guest counts, from exports from December 2026.
--
-- For new and existing bookings alike: each export lists every reservation
-- to date, so the first one with guest counts fills in the history, and a
-- later one updates a booking whose party changed. The newest export in
-- the load wins. Infants are stored but, as on Airbnb, not counted as guests.
-- NULLIF: an empty CSV value would otherwise cast to 0.

WITH staged AS (
    SELECT stg_confirmation_code                                AS code,
           TRY_CAST(NULLIF(stg_adults,   '') AS INT)            AS adults,
           TRY_CAST(NULLIF(stg_children, '') AS INT)            AS children,
           TRY_CAST(NULLIF(stg_infants,  '') AS INT)            AS infants,
           ROW_NUMBER() OVER (
               PARTITION BY stg_confirmation_code
               ORDER BY TRY_CONVERT(DATE, LEFT(RIGHT(stg_source_file, 14), 10)) DESC,
                        stg_id DESC)                            AS rn
    FROM STG_AIRBNB_EARNINGS
    WHERE stg_type = 'Reservation'
      AND NULLIF(stg_adults, '') IS NOT NULL
)
UPDATE b
SET adults           = s.adults,
    children         = s.children,
    infants          = s.infants,
    number_of_guests = s.adults + ISNULL(s.children, 0)
FROM BOOKING b
JOIN staged s ON s.code = b.confirmation_code AND s.rn = 1
WHERE b.booking_data_source = 'real'
  AND (   b.adults IS NULL
       OR b.adults <> s.adults
       OR ISNULL(b.children, -1) <> ISNULL(s.children, -1)
       OR ISNULL(b.infants,  -1) <> ISNULL(s.infants,  -1));
