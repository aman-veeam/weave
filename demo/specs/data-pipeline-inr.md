# Accept INR orders in the nightly load

## Background

The nightly warehouse load (RW-WEAVE-PROD-TEST/data-pipeline) rejects every order whose currency is INR. The allowed
currencies are the hardcoded set `Settings.currencies` in `pipeline/config.py`, which today is USD, EUR and GBP.
`parse_row` in `pipeline/transform.py` upper-cases the currency and rejects anything outside that set with
"unsupported currency '<value as typed>'". Indian customers' orders therefore end up in quarantine and are missing
from the warehouse.

## Requirements

1. INR must be added to `Settings.currencies` in `pipeline/config.py`, so INR orders are accepted like USD, EUR and
   GBP. The set stays hardcoded.
2. The currency check stays case-insensitive for every currency code: "inr" is accepted and stored as "INR".
3. Surrounding spaces must be removed from the currency value before the check, and the stored value is the bare
   upper-case code: " inr " is stored as "INR".
4. A currency outside the allowed set (for example JPY, "Rs" or "₹") is still rejected with the existing reason
   "unsupported currency '<value as typed>'". The message keeps the value exactly as it appeared in the row.
5. The amount rule does not change: `amount_cents` is the amount times 100, for INR the same as for any other
   currency. There is no conversion between currencies.
6. USD, EUR and GBP orders behave exactly as today, and all existing tests keep passing.

## Acceptance criteria

- Given a row with currency "INR" and amount "1499.50", when the transform runs, then the order is kept with
  currency "INR" and `amount_cents` 149950.
- Given a row with currency "inr", when the transform runs, then the order is kept with currency "INR".
- Given a row with currency " inr ", when the transform runs, then the order is kept with currency "INR".
- Given a row with currency "JPY", when the transform runs, then it is rejected with the reason
  "unsupported currency 'JPY'".
- Given a row with currency "Rs", when the transform runs, then it is rejected with the reason
  "unsupported currency 'Rs'".
- Given the existing fixture `tests/fixtures/orders/2026-12-01.csv`, when the existing tests run, then they all pass
  unchanged.

## Out of scope

- Converting amounts between currencies.
- Reprocessing orders that are already in quarantine.
- Making the currency list configurable through environment variables.

## Notes for testing

New tests go in `tests/test_transform.py` and can build rows directly; the shared fixture CSV does not need to
change.
