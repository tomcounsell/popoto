# Django helper: password hashing at current cost, rehash on sign-in (Dec 2026)

Finding: `security:tomcounsell/popoto:code:pbkdf2-low-rounds:src/popoto/utils/django/user.py`.

## Problem (observed, 2026-12-31, in `src/popoto/utils/django/user.py`)

- `User.password` setter hashes with `passlib.hash.pbkdf2_sha256.hash()` at
  passlib's default 29,000 rounds. OWASP's current figure for PBKDF2-SHA256
  is 600,000. A leaked user hash is about 20x cheaper to brute-force than
  it should be.
- The docstrings claim this "matches Django's default hasher". It does not:
  Django 6.1.4's `PBKDF2PasswordHasher.iterations` is 1,500,000 (observed via
  `uvx --with django`), and the format differs too.
- Old hashes are never upgraded: `check_password` only verifies.
- `passlib` is imported lazily but is declared nowhere in `pyproject.toml`
  (not a dependency, not an extra), so a fresh install of popoto raises
  `ModuleNotFoundError` on the first password set. passlib itself has had
  no release since 2020.
- `check_password` on a user with no password (`_password == ""`) raises
  instead of returning False (low finding in the same security review,
  same function; grouped here).

## What will be built

All in `src/popoto/utils/django/user.py`, standard library only (`hashlib`,
`hmac`, `secrets`, `base64`). passlib is no longer used.

1. **Constant** `PASSWORD_HASH_ITERATIONS = 600_000`, pinned at module level
   beside the login-code constants (per the CLAUDE.md rule on magic numbers;
   not a kwarg). Comment names the source: OWASP Password Storage Cheat
   Sheet, PBKDF2-HMAC-SHA256.
2. **New hashes in Django's own format**:
   `pbkdf2_sha256$<iterations>$<salt>$<base64(dk)>`, `dk =
   hashlib.pbkdf2_hmac("sha256", password_utf8, salt_ascii, iterations)`,
   32-byte key, standard base64, salt 22 chars from
   `[a-zA-Z0-9]` via `secrets` (Django's `get_random_string` alphabet and
   length). This is exactly what `django.contrib.auth.hashers.PBKDF2PasswordHasher`
   produces and verifies, so a project migrating users into Django's ORM
   can copy the hash as is. This makes the docstring's Django claim true for
   the format.
3. **Verification of both formats** in a private `_verify(raw, encoded)
   -> (ok: bool, needs_rehash: bool)`:
   - Django format (`pbkdf2_sha256$...`): recompute with the stored
     iterations and salt, compare with `hmac.compare_digest`.
     `needs_rehash` when stored iterations < `PASSWORD_HASH_ITERATIONS`.
     A hash with more iterations (e.g. 1,500,000 from Django) verifies and
     is not downgraded.
   - Legacy passlib format (`$pbkdf2-sha256$<rounds>$<ab64 salt>$<ab64 dk>`):
     ab64 is base64 with `.` for `+` and no padding; the decoded salt bytes
     are the raw salt. Recompute, compare with `hmac.compare_digest`
     against the decoded key (its length sets `dklen`). Always
     `needs_rehash`.
   - Empty, `None`, malformed, or any other scheme: `(False, False)`, no
     exception. Iterations parsed as int; non-int or < 1 is malformed.
4. **`check_password(raw)`**: `None` raw returns False. On a match with
   `needs_rehash`, set `self.password = raw` (new hash) and, if the
   instance is persisted (`self._redis_key is not None`), save only that
   field (`self.save(update_fields=["_password"])`), as Django's
   `check_password` does via its setter. The builder confirms
   `update_fields` accepts the private field name with a test; if it
   cannot, fall back to a plain `self.save()` and say so in the delivery.
   An unsaved instance is upgraded in memory only (no save creates a
   record as a side effect).
5. **Backend**: no code change needed. `PopotoAuthBackend.authenticate`
   calls `check_password` and then saves on success, so a password sign-in
   upgrades the stored hash. Its docstring's "Side Effects" gains one line.
6. **Docs**: rewrite the module docstring's "Secure Password Storage" point
   and the setter/getter/`check_password` docstrings (cost, format, rehash,
   no passlib). `CHANGELOG.md` `[Unreleased]` → `### Security` entry:
   hashes now 600,000 rounds in Django's format, old passlib hashes are
   upgraded on the next successful password sign-in, passlib no longer
   needed. Not breaking: every existing stored hash still verifies.

## Out of scope (named, not grouped)

- No limit on password attempts, and the known/unknown-email timing gap in
  the backend: separate findings with their own design (they touch the
  backend's lookup, not hashing).
- Registration-takeover and duplicate-email findings: the `now` fix from
  the same review, a different change to the sign-in lookup.
- `get_session_auth_hash` missing (Django's `login()` crashes): functional
  bug, its own task. When it is built it should derive from `_password`.
- Unusable passwords (`set_unusable_password`), Argon2/bcrypt, a
  configurable hasher, or importing Django's hashers: no job needs them;
  the stdlib route keeps the helper dependency-free and Django-compatible.
- Forcing a mass rehash of stored users: impossible without the raw
  password; upgrade-on-sign-in is the standard path.

## Tests (new file `tests/test_django_password_hash.py`)

Reuse the `LoginCodeUser`-style subclass pattern from
`tests/test_django_login_code.py` (made-up usernames only). To keep the
suite fast, tests that hash many times monkeypatch
`user_module.PASSWORD_HASH_ITERATIONS` to a small number, except the one
that asserts the real default.

1. Default cost: `PASSWORD_HASH_ITERATIONS >= 600_000`, and a freshly set
   password's stored hash starts `pbkdf2_sha256$600000$` (real cost, one
   hash).
2. Round trip: right password True, wrong password False, salts differ
   between two users with the same password (hashes differ).
3. Django interop: a hardcoded hash produced by Django 6.1's
   `make_password` (generated once by the builder with `uvx --with django`,
   iterations 1,500,000 or a smaller explicit value to keep it fast)
   verifies, and is **not** rehashed (more iterations than ours). And,
   during build only, our output verified by Django's
   `check_password` (recorded in the delivery, not a suite dependency).
4. Legacy passlib: a hardcoded `$pbkdf2-sha256$29000$...` hash produced
   once by passlib 1.7.4 (`uvx --with passlib`) verifies for the right
   password, fails for a wrong one, and after a successful check the
   stored value is the new Django format at the current iterations.
5. Rehash persisted: a saved user with a legacy hash, `check_password`
   succeeds, reloading from Redis shows the new-format hash; a second
   check does not change it again.
6. Weaker Django-format hash (iterations below ours) is upgraded; failed
   check never rewrites the hash (legacy or weak, wrong password: stored
   value unchanged).
7. Unsaved instance: legacy hash, successful check upgrades in memory and
   creates no Redis record.
8. Edge inputs return False without raising: empty stored hash, `None`
   raw password, unknown scheme (`md5$...`), malformed (`pbkdf2_sha256$abc$x$y`,
   too few `$` parts, bad base64).
9. Non-ASCII password round trip (UTF-8 encoding).
10. Backend: `PopotoAuthBackend.authenticate(password=...)` with a legacy
    hash returns the user and leaves the stored hash upgraded (Django
    stubbed as in the login-code tests).
11. No passlib: the module source no longer imports passlib (asserted by
    running a check with `passlib` blocked in `sys.modules`).

Existing `tests/test_django_login_code.py` must stay green. Gates:
`pytest` on DB 15 (full suite), `ruff check src/`, `black --check src/ tests/`,
`scripts/mypy_ratchet.py` (no rise).

## Landing

Task branch, merged by the kernel as a squash commit on green CI, as the
login-code fix (84366f99) landed. No release in this task.
