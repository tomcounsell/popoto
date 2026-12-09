# Plan: a real one-time login code for the Django helper (2026-12)

Finding: `security:tomcounsell/popoto:code:B324:src/popoto/utils/django/user.py`
(weekly security review, 2026-12-09).

## Problem (observed in the code, 2026-12-09)

`popoto.utils.django.user.User.four_digit_login_code` is the login code that
`PopotoAuthBackend.authenticate(email=..., login_code=...)` accepts:

- Any email ending `@example.com` gets the constant `"1234"`
  (`TEST_ACCOUNT_DOMAIN` / `TEST_ACCOUNT_LOGIN_CODE`).
- Every other code is the last 4 decimal digits of
  `md5(f"{id}{email}{last_login}")`, built only from values about the user. No
  secret goes in, it never expires, and nothing counts attempts. Anyone who
  knows or can guess those inputs can compute it, and otherwise it falls to
  at most 10,000 guesses.

Exposure as shipped is narrower than that. The base `User` has no `email`
field (it is commented out), so the property raises `AttributeError` and
`User.query.filter(email=...)` in the backend raises `QueryException`. I
reproduced both on DB 15. Only a project that forked the backend and its user
model with an `email` field gets the weak code. Either way, the cause is
fixed at the source.

## What will be built

One commit on the task branch, `src/popoto/utils/django/` plus tests and the
changelog:

1. `user.py`
   - Delete `TEST_ACCOUNT_DOMAIN`, `TEST_ACCOUNT_LOGIN_CODE` and the
     `four_digit_login_code` property, including the md5. There is no test
     bypass, not even behind a setting: a test gets the real code from
     `issue_login_code()`'s return value, so it needs none.
   - Replace `LOGIN_CODE_LENGTH = 4` with pinned constants (the CLAUDE.md rule
     on magic numbers: in-repo, not constructor kwargs):
     `LOGIN_CODE_LENGTH = 6`, `LOGIN_CODE_TTL_SECONDS = 600`,
     `LOGIN_CODE_MAX_ATTEMPTS = 5`.
   - The code is stored under `f"$LoginCode:{type(self).__name__}:{self.id}"`,
     in the project's `$`-prefixed internal namespace (`$NR:`, `$CF:`,
     `$CSQ:`). That way index rebuilds that scan instance-shaped keys never
     treat it as a candidate instance.
   - Both methods are one Lua script each, run through
     `popoto.redis_db.run_lua(get_REDIS_DB(), ...)`. Each check-and-change
     then happens in one atomic step on the server. The client comes from
     `get_REDIS_DB()`, never an imported `POPOTO_REDIS_DB` (CLAUDE.md).
   - The hash is computed server-side with `redis.sha1hex(salt .. code)`
     (available in Redis and Valkey Lua). Python imports no `hashlib`, so
     nothing re-raises B324.
     - The salted hash only keeps the plain code out of Redis.
     - The real protection is the code's randomness, its 10-minute TTL and
       the 5-attempt limit. A 10^6 space capped at 5 guesses per issued
       code is what makes it safe, not the hash.
   - `issue_login_code(self) -> str`:
     - Python generates the code with `secrets.randbelow(10**LOGIN_CODE_LENGTH)`,
       zero-padded, and the salt with `secrets.token_hex(16)`.
     - The issue script runs `DEL key`, then
       `HSET key salt <salt> hash sha1hex(salt..code) attempts 0`, then
       `EXPIRE key LOGIN_CODE_TTL_SECONDS`.
     - Returns the plain code, for the caller to send.
     - Issuing again replaces any earlier code, so only one code is live per
       user.
   - `verify_login_code(self, code) -> bool`:
     - A non-string or empty code returns False before any Redis call.
     - Otherwise the verify script runs these steps in order:
       1. If the key is missing (never issued, expired, or already used),
          return 0 and write nothing. No TTL-less key can be created.
       2. `n = HINCRBY key attempts 1`.
       3. If `n > max`, `DEL` and return 0.
       4. If `sha1hex(salt .. candidate) == hash`, `DEL` and return 1.
       5. Otherwise, `DEL` if `n >= max`, and return 0.
     - Being atomic, two concurrent correct verifications cannot both
       succeed, and no step can delete a code issued in between.
     - Comparing hashes in Lua with `==` is not a timing concern: the
       attacker does not know the salt, and is capped at 5 tries.
   - Docstrings: the module docstring and the old property's usage example
     show the new issue/verify flow. The "Security Considerations" text that
     said the code is not secure goes.
2. `auth_backend.py`: `login_code and user.verify_login_code(login_code)` in
   place of the equality with the property. Docstrings change "four-digit" to
   "one-time" in the module, class and `authenticate()` docstrings.
3. `CHANGELOG.md` under `[Unreleased]`, `### Security`:
   - `four_digit_login_code` and the `@example.com`/`1234` bypass are removed,
     replaced by `issue_login_code()`/`verify_login_code()` (random,
     6-digit, 10-minute, 5 attempts, single use).
   - A breaking change for anyone calling the property.

## Out of scope (named in the delivery, not fixed)

- The base `User` has no `email` or `name` field, yet the backend,
  `serialized` and `__str__` use them. Making the helper work out of the box
  means adding fields to a published model, which is a product change.
- Rate-limiting how often codes are *issued* is the calling app's job (it
  owns the send channel). Each issue still gets a fresh random code with its
  own 5 attempts.
- No version bump and no release. Releases are cut separately.

## Tests (`tests/test_django_login_code.py`)

- The test model is a `User` subclass. Popoto subclassing of a concrete Model
  drops inherited fields (critique, observed on DB 15: only
  `_auto_key`/`email` survive, and `id` is the shared class attribute). So
  the subclass re-declares `id = AutoKeyField()`,
  `username = KeyField(unique=True)`, `email = Field()`,
  `is_active = BooleanField(default=True)` and
  `last_login = DatetimeField(null=True)`. Cleanup is model-scoped, plus the
  `$LoginCode:` keys the test created.
- A sanity test asserts two test users have distinct `id`s and distinct
  login-code keys, so cases 11 and 12 cannot pass vacuously.
- When Django is absent, `django.contrib.auth.backends.BaseBackend` is stubbed
  with `monkeypatch.setitem(sys.modules, ...)` for `django`,
  `django.contrib`, `django.contrib.auth` and
  `django.contrib.auth.backends`. `auth_backend` is imported inside that
  fixture, and its `sys.modules` entry is removed afterwards with
  monkeypatch, so the stub does not leak into the rest of the suite. It is absent from every extra, and the `.venv` has none.
  The password path is untested because passlib is not installed either.

Cases:

1. Issued code verifies once, then fails (single use).
2. The code is `LOGIN_CODE_LENGTH` digits. Leading zeros are kept: patch
   `secrets.randbelow` to return 42 → `"000042"`.
3. Two issues give different codes (patch randbelow to two values). The first
   code stops working after the second is issued.
4. A wrong code 5 times, then the right code → False. The 4th wrong guess
   still lets the right code through (the boundary).
5. Expired: set the key's TTL to 1 ms (or `PEXPIRE` it) → False.
6. Never issued → False, and no key is left behind (`EXISTS` is 0, so there
   is no TTL-less leftover). After a verify on an issued code, the key's TTL
   is still positive.
7. `None`, `""` and an int → False.
8. An `@example.com` user with `"1234"` → False. A user can't log in with a
   code they were never sent.
9. The plain code never appears in the stored hash.
10. `four_digit_login_code`, `TEST_ACCOUNT_DOMAIN` and
    `TEST_ACCOUNT_LOGIN_CODE` are gone (`hasattr` False).
11. Backend: with the module's `User` monkeypatched to the test subclass,
    `authenticate(email=..., login_code=<issued>)` returns the user and sets
    `last_login`. A wrong code returns None. An inactive user returns None
    even with the right code.
12. Another user's code does not verify for this user.
13. Single use under a race: run the verify script twice on one issued code
    through one pipeline (`run_lua` on a pipeline). The results are
    exactly `[1, 0]`.
14. A key `DEL`ed between issue and verify (simulating consumption
    elsewhere) → False.

Suites:

- The full `pytest` (DB 15).
- `ruff check src/`, `black --check src/ tests/`.
- `scripts/mypy_ratchet.py`, on the venv as-is. Its environment mismatch is
  stated, not chased.

## Stakes

This is authentication code in a published library: a wrong verify path lets
someone log in as another user. It is behind an optional helper that does not
run as shipped, and one commit reverts it.

Loops: critique 2, review 1 (authentication).

## Tech debt

None added.
