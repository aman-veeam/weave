# Reject zero-amount orders unless they are cancelled or refunded

## Background

The nightly load (RW-WEAVE-PROD-TEST/data-pipeline) accepts orders with an amount of 0.00. `parse_row` in
`pipeline/transform.py` only rejects negative amounts ("negative amount"). Orders with a zero amount that are still
`placed`, `paid` or `shipped` are almost always export bugs, and they distort revenue reports in the warehouse.

## Requirements

1. `parse_row` must reject a row whose amount is exactly zero when its status is `placed`, `paid` or `shipped`. The
   rejection reason is "zero amount".
2. A zero amount stays valid when the status is `cancelled` or `refunded`.
3. The status is compared after the existing lower-casing, so "PAID" with amount "0" is rejected too.
4. The amounts "0", "0.0" and "0.00" are all zero. An amount of "0.004" rounds to zero cents but is not zero, so it is
   not rejected by this rule.
5. The check runs after the amount is parsed and after the negative check, so a row with a bad amount still gets "bad
   amount" and a negative amount still gets "negative amount".
6. Rejected rows go to quarantine and count toward `max_reject_ratio` exactly like other rejects. Nothing else about
   `transform` changes.
7. All existing tests keep passing, including the ones that use `tests/fixtures/orders/2026-12-01.csv`.

## Acceptance criteria

- Given a row with status "paid" and amount "0.00", when the transform runs, then it is rejected with the reason
  "zero amount".
- Given a row with status "PAID" and amount "0", when the transform runs, then it is rejected with "zero amount".
- Given a row with status "cancelled" and amount "0.00", when the transform runs, then the order is kept with
  `amount_cents` 0.
- Given a row with status "refunded" and amount "0", when the transform runs, then the order is kept.
- Given a row with status "paid" and amount "0.004", when the transform runs, then it is not rejected by this rule.
- Given a row with status "paid" and amount "-1", when the transform runs, then the reason is still "negative amount".

## Out of scope

- Changing which statuses are valid.
- Reprocessing orders already in quarantine.
- A configurable list of statuses.

## Notes for testing

New tests go in `tests/test_transform.py` and build rows directly.
