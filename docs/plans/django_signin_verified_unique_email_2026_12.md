# Plan: Django helper sign-in — unique email, verified-only passwords (2026-12)

Findings (weekly security review, 2026-12-31), one fix:

- `security:tomcounsell/popoto:code:prehijack-unverified-password:src/popoto/utils/django/auth_backend.py`
- `security:tomcounsell/popoto:code:email-not-unique:src/popoto/utils/django/auth_backend.py`

Stakes: an account-takeover path in a published sign-in helper; a mistake
either leaves the takeover open or locks real users out, and a release
cannot be recalled from downstream installs.

## Problem (observed in the code, 2026-12-31; proven by the review's throwaway test)

`PopotoAuthBackend.authenticate(request, email, login_code, password)`:

```python
users = User.query.filter(email=email)
user = users[0]
...
if any([login_code and user.verify_login_code(login_code),
        password and user.check_password(password)]):
```

1. **Takeover by registering first.** A stranger registers the victim's
   address with a password. The victim later signs in by login code (which
   proves the mailbox) and uses the account. The stranger's password still
   opens it: the password branch never looks at `is_email_verified`, and a
   code sign-in neither marks the email verified nor drops the password set
   before verification.
2. **Email does not identify one account.** Nothing makes email unique, and
   the backend takes `users[0]`. With two records on one address, which one
   signs in depends on Redis order; a code mailed to the victim can land them
   in the stranger's record.
3. Side defects on the same lines, fixed because the fix walks through them:
   - `any([...])` builds the list eagerly, so passing both credentials
     consumes the login code even when it is the password that matters, and
     runs the password check even when the code already matched.
   - `check_password` on a user with no password (`_password == ""`) raises
     from passlib instead of returning False (a 500 at sign-in). After this
     fix, clearing a pre-verification password makes that state common, so
     it must return False.

Exposure as shipped is narrow. `auth_backend.py` does `from .user import
User` and queries that class; there is no setting or hook pointing the
backend at an app's model, and the base `User` has no `email` field, so the
shipped backend's `filter(email=...)` raises. A project that merely
subclasses `User` does not reach the backend at all. Only a project that
**copies the backend, or patches `auth_backend.User`** (as the existing
tests do) to a model with an email field is exposed. The cause is fixed at
the source anyway. No fixed version is on PyPI; the mitigation until a
release is in the CHANGELOG entry (below).

4. **Verification outside the backend (critique round 1).** Nothing in popoto
   sets `is_email_verified`; apps set it from their own confirmation-link
   flow. If only the backend's code branch dropped a pre-verification
   password, a stranger's password would survive a link confirmation, and
   the new "verified → password allowed" rule would then accept it. So the
   verify-and-drop step must be one method apps call from every
   verification route.

5. **Sessions a stranger already holds (critique round 2).** `User` defines no
   `get_session_auth_hash`, so Django verifies nothing about a session and
   `get_user()` checks only `is_active`. A stranger who was logged in right
   after signup (apps often call `login()` without `authenticate()`), or who
   signed in by password on 1.11.0, keeps that session after the owner
   verifies. Dropping the password does not end it.

6. **Django's own `login()` path (critique round 3).** Django >= 4.1's
   `get_user` calls `get_session_auth_fallback_hash()` whenever a stored hash
   fails to match, so adding only `get_session_auth_hash()` turns a stale
   session into an `AttributeError` (a 500) instead of a flush. Separately,
   `login()` calls `user._meta.pk.value_to_string(user)`, and popoto's
   `ModelOptions` has no `pk` (only `Model.pk`, `models/base.py:810`), so the
   missing session hash is at most part of why `login()` crashes.

## What will be built

One commit on the task branch: `src/popoto/utils/django/auth_backend.py`,
`src/popoto/utils/django/user.py`, `tests/test_django_login_code.py` (or a
sibling `tests/test_django_signin.py`), `CHANGELOG.md` under `[Unreleased]`.

### `auth_backend.py` — `authenticate`

1. No email (None / empty) → `None`, no query.
2. Look up by email and require **exactly one** match: zero or more than one
   → `None`. An ambiguous address signs no one in. (Fail closed: with
   duplicates the victim may be locked out until the duplicate is removed,
   but never placed in another person's record.)
3. Inactive → `None` (unchanged).
4. Credentials checked in order, short-circuiting, not via an eager list:
   - **login code** given: `verify_login_code(code)`. On success, if the
     email was not yet verified, call `user.mark_email_verified()` (below):
     any password set before the mailbox was proven may be a stranger's. A
     password set *after* verification is kept on later code sign-ins.
   - otherwise **password** given: accepted only when the user's email is
     verified **and** `check_password` passes. Unverified → `None`.
   - Both given: the code path decides; `check_password` is never called.
5. On success: `last_login = now`, one `save()` (carrying the verification
   and password change with it), return the user.
6. A model that does not declare `is_email_verified` is treated as
   unverified: password sign-in refused, code sign-in works and does not try
   to persist an undeclared field. (Reason: subclassing a concrete popoto
   Model drops inherited fields, so a subclass that forgot to re-declare it
   must fail closed, not open.) The builder confirms how to test "declared"
   against `_meta` in this codebase rather than `hasattr`, since class
   attributes are Field objects.

Docstrings in the module and class updated to say: password sign-in needs a
verified email; the first code sign-in verifies it and drops an earlier
password; an app's own confirmation-link flow must call
`mark_email_verified()` rather than set the flag; and the backend queries
`popoto.utils.django.user.User` only, so an app that copies or patches the
backend to its own model should declare `email = UniqueKeyField()` there.

### `user.py`

- New `mark_email_verified()`: sets `is_email_verified = True` and clears
  `_password` (`""`) **only when the email was not already verified**
  (calling it on a verified user is a no-op, so a password set after
  verification is never dropped), then `save()`s. The one place the
  verify-and-drop rule lives; `authenticate()` calls it, apps call it from
  their link-confirmation flow. Its docstring says setting
  `is_email_verified = True` directly skips the drop and reopens the
  takeover. (Because it saves, the backend's code branch calls it and then
  sets `last_login` and saves again; two writes on a first sign-in only.)
  The builder handles a model without `_password` declared (skip the clear)
  consistently with rule 6.
- `check_password` returns False when no password hash is stored (empty),
  without calling passlib.
- New `get_session_auth_hash()`, as Django's `AbstractBaseUser` does it:
  `django.utils.crypto.salted_hmac(key_salt, f"{_password}|{is_email_verified}",
  algorithm="sha256").hexdigest()`, with a module-pinned `key_salt`
  (`"popoto.utils.django.user.User.get_session_auth_hash"`). Django is
  imported inside the method so `user.py` still imports without Django.
  Effect: `mark_email_verified()` changes both inputs on a first
  verification, so a session started before it no longer matches; a
  password change ends other sessions too.
- New `get_session_auth_fallback_hash()`, as `AbstractBaseUser` does it: a
  generator yielding `salted_hmac(key_salt, <same value>, secret=s,
  algorithm="sha256").hexdigest()` for each `s` in
  `settings.SECRET_KEY_FALLBACKS`. Both methods share one private helper for
  the hashed value, so they cannot drift. Docstring says so, and that a
  model without these fields declared hashes the empty values (no session
  invalidation), consistent with rule 6.
- `mark_email_verified()`'s docstring also says: call it before asking the
  user for a password on the confirmation page, and the call ends the
  account's earlier sessions (through the hash above), so the app should
  `login()` the user again afterwards if it wants them signed in.
- Module docstring: replace the stale "This model does NOT integrate with
  Django's authentication backend" with a pointer to `PopotoAuthBackend`
  and the verification rules.
- Model and docstrings: document that an app model used with the backend
  should declare `email = UniqueKeyField()` so duplicates cannot be saved,
  and must re-declare `is_email_verified` and `_password` when subclassing.
  **The base `User` model's fields are not changed** (adding a key field
  changes the stored key layout of a published model).

### `CHANGELOG.md` (`[Unreleased]`, Security)

- What changed, and who is exposed: only apps that copy the backend or patch
  `auth_backend.User` to a model with an email field (the shipped backend
  queries the base `User`, which has none).
- **Breaking, broadly:** nothing in popoto ever set `is_email_verified`, so
  unless the app set it in its own confirmation flow, existing user records
  are unverified, and **every such user loses password sign-in on upgrade**.
  Users the app had already marked verified keep password sign-in (but
  their sessions are re-checked from now on, see below). The way back: the user signs in once
  by login code (which verifies and keeps any password they set afterwards),
  or the app calls `mark_email_verified()` for addresses it has already
  proven through its own flow. Setting the flag directly, or bulk-marking
  addresses the app has not proven, would let a pre-verification stranger's
  password through; the entry says so. **Either way back drops the user's
  existing password** (it was set before verification): they set a new one
  afterwards. No upgrade path keeps an unverified user's password.
- **Normal signup changes:** a user who registers with email and password and
  then clicks the confirmation link loses that password, because the link
  proves the mailbox, not who chose the password. Apps should ask for the
  password on the confirmation page, after calling `mark_email_verified()`.
- **Sessions:** `User` now has `get_session_auth_hash()` and
  `get_session_auth_fallback_hash()`, so a session whose stored hash no
  longer matches (password or verification changed) is flushed rather than
  kept. On upgrade, every existing session is invalid once and users sign in
  again. **Whether Django's own `login()` works with the popoto `User` is
  stated from the build's real round trip** (below): if it still fails on
  `_meta.pk`, the entry says so plainly and that the session protection
  covers only sessions the app writes itself with the same hash.
- Apps' confirmation-link flows must call `mark_email_verified()`.
- Mitigation for 1.11.0 or earlier until a release: in the copied or patched
  backend, refuse password sign-in for unverified emails, drop the password
  when the email is first verified by any route and end that account's
  other sessions, refuse an email with more than one record, and declare
  email `UniqueKeyField` on the model.

## Out of scope (named in the delivery)

- Adding `email`/`name` to the base `User` (published model, key layout).
- Case-normalising email (a case variant is a distinct record; with this fix
  an unverified one cannot be entered by password).
- Rate limiting password attempts; the pending-code-after-reactivation and
  user-enumeration timing lows from the same review.
- Password hashing cost (task 93ff3e3a1823 owns it; it also edits
  `check_password`, so whichever lands second rebases a one-line overlap).
- Adding `pk` to popoto's `ModelOptions` so Django's `login()` works (core
  model metadata, its own change), if the round trip shows it is still
  needed; the delivery names it.
- Releasing to PyPI (the release skill, Tom's call).

## Tests (Redis DB 15 via the plugin; Django stubbed as the existing fixture does; passlib stubbed with a fake `passlib.hash.pbkdf2_sha256` via `monkeypatch.setitem(sys.modules, ...)` since passlib is not a dependency here)

The test model re-declares every field it uses (`id`, `username`, `email`,
`_password`, `is_active`, `is_email_verified`, `last_login`); the builder
first confirms `_password` persists on the subclass, and a `UniqueKeyField`
email variant for the uniqueness test.

1. **Takeover closed:** stranger saves user with victim's email + password
   (unverified) → password sign-in `None`; victim code sign-in succeeds →
   record now verified, password empty (reloaded from Redis, not the
   in-memory object); stranger's password → `None`.
2. **Verified password works:** verified user with password → password
   sign-in succeeds, `last_login` set.
3. **Password set after verification survives a later code sign-in.**
4. **Unverified, correct password, no code** → `None`; nothing saved
   (`last_login` still null).
5. **Duplicate email:** two records (plain `Field` email) with the same
   address, each issued a code → code and password sign-in both `None` for
   either owner's credentials; neither record's `last_login` changes; both
   `$LoginCode` keys still exist (the lookup refused before
   `verify_login_code` ran).
6. **Unique email model:** with `email = UniqueKeyField()` the second save on
   the same address is rejected and the single owner signs in.
7. **No email / empty email / unknown email** → `None`.
8. **Both credentials:** with a spy on `check_password`: valid code + wrong
   password → signs in by code and `check_password` is never called; wrong
   code + correct verified password → `None` (code path decides, no silent
   fall-through) and `check_password` is never called.
9. **Inactive** verified user with correct password → `None`.
10. **Model without `is_email_verified`:** password sign-in refused; code
    sign-in works and raises nothing.
11. **`check_password` on empty hash** → False, no exception.
12. **`mark_email_verified()` directly** (the link-confirmation route):
    unverified user with a stranger's password → after the call, reloaded
    from Redis, `is_email_verified` is True and `_password` is empty, and
    that password no longer signs in; calling it again on a verified user
    with a password set after verification keeps that password.
13. **Session hash, real Django.** The builder installs Django (and passlib)
    into the dev venv for this run; the tests `pytest.importorskip("django")`
    so the suite still runs where it is absent, and the existing stub stays
    for the login-code tests. Under `settings.configure(SECRET_KEY=...,
    SECRET_KEY_FALLBACKS=[...])` with the real `salted_hmac`: the hash before
    `mark_email_verified()` differs from after; a password change changes
    it; no change keeps it equal; `get_session_auth_fallback_hash()` yields
    one value per fallback key. Through `django.contrib.auth.get_user` on a
    hand-built session (`SESSION_KEY`, `BACKEND_SESSION_KEY`,
    `HASH_SESSION_KEY`, the popoto backend): a session from before
    verification is flushed and returns `AnonymousUser` with no exception;
    one from after is kept; one signed with a fallback key is accepted and
    its stored hash rotated to the current key.
14. **Round trip:** one real `authenticate -> login -> get_user` with a
    session middleware request. If `login()` fails on `_meta.pk`, the test
    asserts that failure is the known one (`xfail(strict=True)` with the
    reason), so the gap is recorded and flips when fixed; the CHANGELOG and
    delivery state it.
15. Existing login-code tests stay green (updated only where they assumed a
    password branch).

Suites: the two Django test files, then the full `pytest`, `ruff check src/`,
`black --check src/ tests/`, `scripts/mypy_ratchet.py` (environment stated, including the
Django and passlib versions installed for the run). CI does not install
Django, so tests 13-14 skip there; the delivery says so.

## Landing

This touches `src/`, so it does not go to main by direct push
(`CLAUDE.md`, `guard-main-push.yml`; the project lands fixes by pull
request). The earlier login-code commit 84366f99 reached main with no pull
request and is not a precedent. This lands on the task branch, pushed as a
`fix/django-signin-verified-email` branch, and reaches main only through the
project's pull-request merge on green CI. No governance is added (a bug fix
with tests; no new check, gate or hook).
