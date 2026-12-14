# Sign out of every device with POST /logout-all

## Background

`POST /logout` in `app/main.py` ends only the session tied to the access token that was presented. A user who lost a
phone cannot end the sessions on their other devices. `SessionStore` in `app/sessions.py` can revoke one session by id
(`revoke`) but has no way to find every session of one user.

## Requirements

1. A new route `POST /logout-all` in `app/main.py` ends every active session of the signed-in user, including the
   session that made the request. It answers 204 with no body, like `/logout`.
2. It uses the same bearer-token check as `/logout` (`current_claims`): a missing, invalid or ended session answers 401.
3. `SessionStore` gets a method `revoke_all(sub)` that marks every session of that user as revoked and returns how
   many sessions it revoked. It takes the store lock, like `rotate` and `revoke`.
4. Sessions of other users are never touched.
5. After the call, every refresh token of the user's sessions is rejected by `/token` with 401 `invalid_grant`, and
   every earlier access token of the user is rejected with 401 "session ended".
6. The OIDC discovery document in `app/oidc.py` does not change.
7. `/logout` keeps ending only the current session.

## Acceptance criteria

- Given alice signed in on two devices (two sessions), when device one calls `/logout-all`, then it answers 204 and
  the refresh token and access token of device two are both rejected with 401.
- Given alice and bob both signed in, when alice calls `/logout-all`, then bob's session still works.
- Given no Authorization header, when `/logout-all` is called, then it answers 401.
- Given alice with one session, when she calls `/logout`, then only that session ends, as today.
- Given the existing tests, when they run, then they all pass unchanged.

## Out of scope

- Ending sessions from an admin account.
- Listing a user's sessions.
- Audit logging of sign-outs.

## Notes for testing

New tests go in `tests/test_api.py` and use the existing `client` fixture and the seeded test users.
