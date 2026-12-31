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

Exposure as shipped is narrow: the base `User` has no `email` field, so only
a project that subclasses or copies the model with one is reachable. The
cause is fixed at the source anyway. No fixed version is on PyPI; the
mitigation until a release is in the CHANGELOG entry (below).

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
     email was not yet verified: set `is_email_verified = True` and clear the
     stored password hash (`_password = ""`), because any password set before
     the mailbox was proven may be a stranger's. A password set *after*
     verification is kept on later code sign-ins.
   - otherwise **password** given: accepted only when the user's email is
     verified **and** `check_password` passes. Unverified → `None`.
   - Both given: the code path decides; the password is not consulted.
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
password; the email should be declared `UniqueKeyField` on the app's model.

### `user.py`

- `check_password` returns False when no password hash is stored (empty),
  without calling passlib.
- Model and docstrings: document that an app model used with the backend
  should declare `email = UniqueKeyField()` so duplicates cannot be saved,
  and must re-declare `is_email_verified` and `_password` when subclassing.
  **The base `User` model's fields are not changed** (adding a key field
  changes the stored key layout of a published model).

### `CHANGELOG.md` (`[Unreleased]`, Security)

What changed, that it is breaking for apps that let unverified users sign
in by password, and the mitigation for anyone on 1.11.0 or earlier until a
release: refuse password sign-in for unverified emails in the app, clear the
password on the first verified sign-in, and make email unique in the app's
user model.

## Out of scope (named in the delivery)

- Adding `email`/`name` to the base `User` (published model, key layout).
- Case-normalising email (a case variant is a distinct record; with this fix
  an unverified one cannot be entered by password).
- Rate limiting password attempts; the pending-code-after-reactivation and
  user-enumeration timing lows from the same review.
- Password hashing cost (task 93ff3e3a1823 owns it; it also edits
  `check_password`, so whichever lands second rebases a one-line overlap).
- `get_session_auth_hash` on Django 6 (separate, non-security defect).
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
   address → code and password sign-in both `None` for either owner's
   credentials; neither record's `last_login` changes.
6. **Unique email model:** with `email = UniqueKeyField()` the second save on
   the same address is rejected and the single owner signs in.
7. **No email / empty email / unknown email** → `None`.
8. **Both credentials:** valid code + wrong password → signs in by code;
   wrong code + correct verified password → `None` (code path decides, no
   silent fall-through); the code is not consumed when only a password is
   given.
9. **Inactive** verified user with correct password → `None`.
10. **Model without `is_email_verified`:** password sign-in refused; code
    sign-in works and raises nothing.
11. **`check_password` on empty hash** → False, no exception.
12. Existing login-code tests stay green (updated only where they assumed a
    password branch).

Suites: the two Django test files, then the full `pytest`, `ruff check src/`,
`black --check src/ tests/`, `scripts/mypy_ratchet.py` (environment stated).

## Landing

As the earlier login-code fix (84366f99) did: one commit on the task branch,
merged by the kernel on green CI. No plan-file governance is added (this is
a bug fix with tests; no new check, gate or hook).
