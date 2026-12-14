# Unlock accounts automatically after a cooldown

## Background

The auth service (RW-WEAVE-PROD-TEST/auth-service) locks an account for good after `AUTH_MAX_LOGIN_ATTEMPTS` failed
sign-ins. In `UserStore.authenticate` in `app/users.py` the user's `locked` flag is set to True and nothing ever clears
it, so a user who mistyped a password five times stays locked out until the process restarts. Support has to restart
the service to help them.

## Requirements

1. A locked account must unlock by itself after a cooldown. The cooldown is read from a new setting
   `lockout_seconds` in `Settings` (`app/config.py`), from the environment variable `AUTH_LOCKOUT_SECONDS`, default
   `900` (15 minutes).
2. `User` in `app/users.py` must record when it was locked, so `UserStore.authenticate` can tell whether the cooldown
   has passed.
3. While the cooldown is running, `authenticate` returns None for that email even with the correct password, exactly
   as it does today for a locked account.
4. When the cooldown has passed, the next sign-in with the correct password succeeds, and `failed_logins` and the
   locked state are reset.
5. When the cooldown has passed, a sign-in with a wrong password counts as the first failed attempt of a new series
   and does not lock the account again at once.
6. `AUTH_LOCKOUT_SECONDS=0` keeps today's behaviour: a locked account stays locked until the process restarts.
7. `UserStore` gets the cooldown through its constructor, like `max_attempts`, and `app/main.py` passes the setting in.
8. The refresh path in `/token` keeps revoking the session of a locked user. That behaviour does not change.

## Acceptance criteria

- Given 5 wrong passwords for alice@example.com, when the sixth attempt uses the correct password inside the cooldown,
  then `authenticate` returns None.
- Given the same account, when the cooldown has passed and the correct password is used, then `authenticate` returns
  the user and `failed_logins` is 0.
- Given a cooldown that has passed, when a wrong password is used, then the account is not locked and `failed_logins`
  is 1.
- Given `lockout_seconds` of 0, when the account is locked, then it stays locked however much time passes.
- Given the existing tests, when they run, then they all pass unchanged.

## Out of scope

- Per-IP rate limiting.
- Notifying the user by email.
- Persisting lock state across restarts (the store is in memory).

## Notes for testing

Tests must not sleep. Pass a clock function or patch `time.time` in `tests/`.
