"""Password hashing on the Django helper's User (popoto.utils.django.user).

New hashes use PBKDF2-HMAC-SHA256 at OWASP's current cost in Django's own
format; older hashes (passlib's from earlier popoto releases, or weaker
Django-format ones) still verify and are rehashed on a successful check.
"""

import os
import subprocess
import sys
import types

import pytest

from popoto.fields.datetime_field import DatetimeField
from popoto.fields.field import Field
from popoto.fields.shortcuts import AutoKeyField, BooleanField, KeyField
from popoto.utils.django import user as user_module
from popoto.utils.django.user import PASSWORD_HASH_ITERATIONS, User

PASSWORD = "correct horse"

# Generated once, offline, by passlib 1.7.4 (`pbkdf2_sha256.hash(...)`), the
# hasher earlier popoto releases used.
PASSLIB_HASH = (
    "$pbkdf2-sha256$29000$HFD1rS1My.DkDRT3LWxBUA$"
    "gAhOMJPKSQysEty4iECnR0SReLezgC/gKJIEfoGY5kg"
)
PASSLIB_NON_ASCII_HASH = (  # of "pässwörd"
    "$pbkdf2-sha256$29000$5x329gu5IMwpiXuHQpOIvQ$"
    "g0j64/w3uubHGd2rLvYvIYt0FZx9d2wpyT7z2LrtB6k"
)
# Generated once by Django 6.1.4's PBKDF2PasswordHasher.encode(...).
DJANGO_WEAK_HASH = (
    "pbkdf2_sha256$20000$waX6YlmoUzFxvEtm8UqeA3$"
    "sFKyrQ9U8sSlaQHVBl5mDX0kh5sTqmdwxRm5zCf5mjQ="
)
DJANGO_STRONG_HASH = (
    "pbkdf2_sha256$700000$Mk4lzJcS9tO6B0Zh0SxZXy$"
    "Zx6eiCoOADvnz4URgEmM/XkSCWphRovWmQOKr8Ecfgc="
)


class PasswordUser(User):
    # Subclassing a concrete popoto Model drops inherited fields, so the ones
    # these tests persist are declared again, _password included: without it
    # the hash would live on the instance only and never reach Redis.
    id = AutoKeyField()
    username = KeyField(unique=True)
    _password = Field(default="")
    email = Field(default="")
    is_active = BooleanField(default=True)
    last_login = DatetimeField(null=True)


@pytest.fixture
def fast(monkeypatch):
    """Cheap iterations, so tests that hash many times stay fast."""
    monkeypatch.setattr(user_module, "PASSWORD_HASH_ITERATIONS", 1000)
    return 1000


@pytest.fixture
def make_user():
    created = []

    def _make(username, stored_hash, email=""):
        u = PasswordUser(username=username, email=email)
        u._password = stored_hash
        u.save()
        created.append(u)
        return u

    yield _make
    for u in created:
        u.delete()


def _reload(u):
    return PasswordUser.query.get(username=u.username)


def test_default_cost_is_owasp():
    assert PASSWORD_HASH_ITERATIONS >= 600_000
    u = PasswordUser(username="ph_cost")
    u.password = PASSWORD
    algorithm, iterations, salt, encoded = u.password.split("$")
    assert algorithm == "pbkdf2_sha256"
    assert int(iterations) == PASSWORD_HASH_ITERATIONS
    assert len(salt) == 22
    assert u.check_password(PASSWORD) is True


def test_round_trip_and_unique_salts(fast):
    a = PasswordUser(username="ph_a")
    b = PasswordUser(username="ph_b")
    a.password = PASSWORD
    b.password = PASSWORD
    assert a.password != b.password
    assert PASSWORD not in a.password
    assert a.check_password(PASSWORD) is True
    assert a.check_password("wrong") is False


def test_non_ascii_password(fast):
    u = PasswordUser(username="ph_utf8")
    u.password = "pässwörd 🔑"
    assert u.check_password("pässwörd 🔑") is True
    assert u.check_password("passwOrd 🔑") is False


def test_django_hash_with_more_iterations_verifies_and_is_kept():
    u = PasswordUser(username="ph_dj_strong")
    u._password = DJANGO_STRONG_HASH
    assert u.check_password(PASSWORD) is True
    assert u.password == DJANGO_STRONG_HASH


def test_passlib_hash_verifies_and_is_upgraded_in_memory():
    u = PasswordUser(username="ph_legacy_mem")
    u._password = PASSLIB_HASH
    assert u.check_password("wrong") is False
    assert u.password == PASSLIB_HASH
    assert u.check_password(PASSWORD) is True
    assert u.password.startswith(f"pbkdf2_sha256${PASSWORD_HASH_ITERATIONS}$")
    assert u.check_password(PASSWORD) is True


def test_passlib_non_ascii_hash_verifies(fast):
    u = PasswordUser(username="ph_legacy_utf8")
    u._password = PASSLIB_NON_ASCII_HASH
    assert u.check_password("pässwörd") is True


def test_unsaved_user_upgrade_creates_no_record(fast):
    u = PasswordUser(username="ph_unsaved")
    u._password = PASSLIB_HASH
    assert u.check_password(PASSWORD) is True
    assert PasswordUser.query.get(username="ph_unsaved") is None


def test_saved_passlib_hash_is_rehashed_and_saved(fast, make_user):
    u = make_user("ph_legacy_saved", PASSLIB_HASH)
    assert u.check_password(PASSWORD) is True
    stored = _reload(u).password
    assert stored.startswith(f"pbkdf2_sha256${fast}$")
    # A second check does not rehash again.
    fresh = _reload(u)
    assert fresh.check_password(PASSWORD) is True
    assert _reload(u).password == stored


def test_saved_weak_django_hash_is_rehashed(fast, monkeypatch, make_user):
    monkeypatch.setattr(user_module, "PASSWORD_HASH_ITERATIONS", 30000)
    u = make_user("ph_dj_weak", DJANGO_WEAK_HASH)
    assert u.check_password(PASSWORD) is True
    assert _reload(u).password.startswith("pbkdf2_sha256$30000$")


@pytest.mark.parametrize("stored", [PASSLIB_HASH, DJANGO_WEAK_HASH])
def test_failed_check_never_rewrites(fast, make_user, stored):
    u = make_user("ph_fail", stored)
    assert u.check_password("wrong") is False
    assert u.password == stored
    assert _reload(u).password == stored


@pytest.mark.parametrize(
    "stored",
    [
        "",
        None,
        "md5$salt$abc",
        "pbkdf2_sha256$abc$salt$aGFzaA==",
        "pbkdf2_sha256$0$salt$aGFzaA==",
        "pbkdf2_sha256$-5$salt$aGFzaA==",
        "pbkdf2_sha256$1000$salt",
        "pbkdf2_sha256$1000$salt$not base64!",
        "pbkdf2_sha256$1000$sält$aGFzaA==",
        "pbkdf2_sha256$1000$salt$",
        "$pbkdf2-sha256$29000$salt",
        "$pbkdf2-sha256$x$c2FsdA$aGFzaA",
    ],
)
def test_bad_stored_hash_is_false_not_error(stored):
    u = PasswordUser(username="ph_bad")
    u._password = stored
    assert u.check_password(PASSWORD) is False


@pytest.mark.parametrize("raw", [None, b"bytes", 123])
def test_non_str_candidate_is_false(fast, raw):
    u = PasswordUser(username="ph_raw")
    u.password = PASSWORD
    assert u.check_password(raw) is False


@pytest.mark.parametrize("raw", [None, b"bytes", 123])
def test_setter_rejects_non_str(raw):
    u = PasswordUser(username="ph_set")
    with pytest.raises(TypeError):
        u.password = raw


def test_no_passlib_needed():
    code = (
        "import sys; sys.modules['passlib'] = None; "
        "sys.modules['passlib.hash'] = None\n"
        "from popoto.utils.django import user as m\n"
        "m.PASSWORD_HASH_ITERATIONS = 1000\n"
        "u = m.User.__new__(m.User); u._password = ''\n"
        "m.User.password.fset(u, 'pw')\n"
        "assert m.User.check_password(u, 'pw')\n"
    )
    # Bound to the test database before import: a bare import binds DB 0.
    env = {**os.environ, "REDIS_URL": "redis://localhost:6379/15"}
    env_code = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert env_code.returncode == 0, env_code.stderr


@pytest.fixture
def backend(monkeypatch):
    try:
        import django.contrib.auth.backends  # noqa: F401
    except ImportError:
        mods = {}
        for name in (
            "django",
            "django.contrib",
            "django.contrib.auth",
            "django.contrib.auth.backends",
        ):
            mods[name] = types.ModuleType(name)
        mods["django.contrib.auth.backends"].BaseBackend = type("BaseBackend", (), {})
        for name, mod in mods.items():
            monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "popoto.utils.django.auth_backend", raising=False)
    from popoto.utils.django import auth_backend

    monkeypatch.setattr(auth_backend, "User", PasswordUser)
    yield auth_backend.PopotoAuthBackend()
    monkeypatch.delitem(sys.modules, "popoto.utils.django.auth_backend", raising=False)


def test_backend_password_sign_in_upgrades_hash(fast, make_user, backend):
    u = make_user("ph_backend", PASSLIB_HASH, email="ph_backend@test.invalid")
    assert backend.authenticate(None, email=u.email, password="wrong") is None
    assert _reload(u).password == PASSLIB_HASH
    signed_in = backend.authenticate(None, email=u.email, password=PASSWORD)
    assert signed_in is not None and signed_in.id == u.id
    stored = _reload(u)
    assert stored.password.startswith(f"pbkdf2_sha256${fast}$")
    assert stored.last_login is not None


def test_backend_user_without_password_is_refused(make_user, backend):
    u = make_user("ph_nopw", "", email="ph_nopw@test.invalid")
    assert backend.authenticate(None, email=u.email, password=PASSWORD) is None
