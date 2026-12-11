# QA Summary

## Scope

Review of the Python HTTP API, SQLite booking behavior, static UI, accessibility, and key end-to-end flows. This report summarizes the checks run for the current learning-demo version; it is not a claim of exhaustive production certification.

## Results

- Python test suite: **10 passed**. Coverage includes health and JSON errors, event visibility, booking rejection for past/cancelled events, concurrent last-seat booking, role authorization, duplicate active bookings, 24-hour cancellation and seat restoration, idempotent check-in, and login throttling.
- Playwright browser flow: **14/14 checks passed** in a fresh browser context. Covers login dialog open/close, booking dialog, empty search, host event creation, admin approval, booking, and stored XSS rendered as text.
- Axe: **0 violations** on Explore, booking dialog, Host, and Admin views.
- Browser console and page errors: **0** in the completed run.
- Health endpoint: `GET /api/health` returns HTTP 200.

## Protections verified

- Partial unique index allows only one active booking per user and event; duplicate attempts return HTTP 409.
- Seat decrement, cancellation cutoff, booking status change, and seat restoration use database transactions.
- API failures use a consistent JSON error shape. Login attempts are rate limited. Request logging is enabled.
- UI includes retry and empty states and polls current seat counts.
- SQL inputs are parameterized; rendered user-provided markup is escaped.

## Limits

- Payments are simulated and do not charge cards.
- The app uses Python's standard-library HTTP server and is intended for local learning and development. Review deployment hardening before exposing it publicly.
- Lighthouse, route-by-route network captures, and full visual regression are not included in this focused retest.
