"""One-time login codes on the Django helper's User (popoto.utils.django.user).

The code must be random, stored only as a salted hash, expiring, limited in
attempts, single use, and with no hardcoded bypass. These tests also cover the
auth backend's login-code path, with Django stubbed when it is not installed.
"""

import sys
import time
import types
from datetime import datetime
from unittest import mock

import pytest

from popoto.fields.datetime_field import DatetimeField
from popoto.fields.field import Field
from popoto.fields.shortcuts import AutoKeyField, BooleanField, KeyField
from popoto.redis_db import get_REDIS_DB, run_lua
from popoto.utils.django import user as user_module
from popoto.utils.django.user import (
    LOGIN_CODE_LENGTH,
    LOGIN_CODE_MAX_ATTEMPTS,
    User,
    _VERIFY_LOGIN_CODE_LUA,
)


class LoginCodeUser(User):
    # Subclassing a concrete popoto Model drops inherited fields, so the ones
    # these tests use are declared again (User itself has no email field).
    id = AutoKeyField()
    username = KeyField(unique=True)
    email = Field(default="")
    is_active = BooleanField(default=True)
    last_login = DatetimeField(null=True)


@pytest.fixture
def make_user():
    created = []

    def _make(username, email, is_active=True):
        u = LoginCodeUser(username=username, email=email, is_active=is_active)
        u.save()
        created.append(u)
        return u

    yield _make
    r = get_REDIS_DB()
    for u in created:
        r.delete(u.login_code_key)
        u.delete()


def _pin(*values):
    """Patch secrets.randbelow so issued codes are known in advance."""
    return mock.patch.object(user_module.secrets, "randbelow", side_effect=list(values))


def test_test_users_are_distinct(make_user):
    a = make_user("lc_a", "a@test.invalid")
    b = make_user("lc_b", "b@test.invalid")
    assert a.id != b.id
    assert a.login_code_key != b.login_code_key
    assert a.login_code_key.startswith("$LoginCode:")


def test_issued_code_verifies_once(make_user):
    u = make_user("lc_once", "once@test.invalid")
    code = u.issue_login_code()
    assert u.verify_login_code(code) is True
    assert u.verify_login_code(code) is False


def test_code_length_and_leading_zeros(make_user):
    u = make_user("lc_zero", "zero@test.invalid")
    with _pin(42):
        code = u.issue_login_code()
    assert code == "42".zfill(LOGIN_CODE_LENGTH)
    assert len(code) == LOGIN_CODE_LENGTH and code.isdigit()
    assert u.verify_login_code("42") is False
    assert u.verify_login_code(code) is True


def test_reissue_replaces_earlier_code(make_user):
    u = make_user("lc_re", "re@test.invalid")
    with _pin(111111, 222222):
        first = u.issue_login_code()
        second = u.issue_login_code()
    assert first != second
    assert u.verify_login_code(first) is False
    assert u.verify_login_code(second) is True


def test_attempt_limit_boundary(make_user):
    u = make_user("lc_lim", "lim@test.invalid")
    with _pin(123456):
        code = u.issue_login_code()
    for _ in range(LOGIN_CODE_MAX_ATTEMPTS - 1):
        assert u.verify_login_code("000000") is False
    # The last allowed attempt still lets the right code through.
    assert u.verify_login_code(code) is True


def test_attempt_limit_locks_out(make_user):
    u = make_user("lc_lock", "lock@test.invalid")
    with _pin(123456):
        code = u.issue_login_code()
    for _ in range(LOGIN_CODE_MAX_ATTEMPTS):
        assert u.verify_login_code("000000") is False
    assert u.verify_login_code(code) is False
    assert get_REDIS_DB().exists(u.login_code_key) == 0


def test_expired_code_fails(make_user):
    u = make_user("lc_exp", "exp@test.invalid")
    code = u.issue_login_code()
    r = get_REDIS_DB()
    r.pexpire(u.login_code_key, 1)
    time.sleep(0.02)
    assert r.exists(u.login_code_key) == 0
    assert u.verify_login_code(code) is False


def test_issued_code_has_ttl_and_keeps_it(make_user):
    u = make_user("lc_ttl", "ttl@test.invalid")
    with _pin(123456):
        u.issue_login_code()
    r = get_REDIS_DB()
    assert 0 < r.ttl(u.login_code_key) <= user_module.LOGIN_CODE_TTL_SECONDS
    assert u.verify_login_code("000000") is False
    assert r.ttl(u.login_code_key) > 0


def test_never_issued_fails_and_writes_nothing(make_user):
    u = make_user("lc_none", "none@test.invalid")
    assert u.verify_login_code("123456") is False
    assert get_REDIS_DB().exists(u.login_code_key) == 0


@pytest.mark.parametrize("bad", [None, "", 123456])
def test_non_string_or_empty_code_fails(make_user, bad):
    u = make_user("lc_bad", "bad@test.invalid")
    with _pin(123456):
        u.issue_login_code()
    assert u.verify_login_code(bad) is False
    attempts = get_REDIS_DB().hget(u.login_code_key, "attempts")
    assert int(attempts) == 0


def test_example_com_1234_is_not_a_bypass(make_user):
    u = make_user("lc_ex", "someone@example.com")
    assert u.verify_login_code("1234") is False
    with _pin(555555):
        u.issue_login_code()
    assert u.verify_login_code("1234") is False


def test_plain_code_not_stored(make_user):
    u = make_user("lc_store", "store@test.invalid")
    with _pin(987654):
        code = u.issue_login_code()
    stored = get_REDIS_DB().hgetall(u.login_code_key)
    values = [v.decode() if isinstance(v, bytes) else str(v) for v in stored.values()]
    assert all(code not in v for v in values)


def test_old_code_and_bypass_are_gone():
    assert not hasattr(User, "four_digit_login_code")
    assert not hasattr(user_module, "TEST_ACCOUNT_DOMAIN")
    assert not hasattr(user_module, "TEST_ACCOUNT_LOGIN_CODE")


def test_other_users_code_does_not_verify(make_user):
    a = make_user("lc_xa", "xa@test.invalid")
    b = make_user("lc_xb", "xb@test.invalid")
    with _pin(111111, 222222):
        code_a = a.issue_login_code()
        code_b = b.issue_login_code()
    assert b.verify_login_code(code_a) is False
    assert a.verify_login_code(code_b) is False
    assert a.verify_login_code(code_a) is True


def test_single_use_under_race(make_user):
    u = make_user("lc_race", "race@test.invalid")
    code = u.issue_login_code()
    pipe = get_REDIS_DB().pipeline(transaction=False)
    for _ in range(2):
        run_lua(
            pipe,
            _VERIFY_LOGIN_CODE_LUA,
            1,
            u.login_code_key,
            code,
            LOGIN_CODE_MAX_ATTEMPTS,
        )
    assert [int(x) for x in pipe.execute()] == [1, 0]


def test_consumed_elsewhere_fails(make_user):
    u = make_user("lc_gone", "gone@test.invalid")
    code = u.issue_login_code()
    get_REDIS_DB().delete(u.login_code_key)
    assert u.verify_login_code(code) is False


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

    monkeypatch.setattr(auth_backend, "User", LoginCodeUser)
    yield auth_backend.PopotoAuthBackend()
    monkeypatch.delitem(sys.modules, "popoto.utils.django.auth_backend", raising=False)


def test_backend_accepts_issued_code(make_user, backend):
    u = make_user("lc_be", "be@test.invalid")
    code = u.issue_login_code()
    got = backend.authenticate(None, email="be@test.invalid", login_code=code)
    assert got is not None and got.id == u.id
    assert isinstance(got.last_login, datetime)
    assert backend.authenticate(None, email="be@test.invalid", login_code=code) is None


def test_backend_rejects_wrong_code(make_user, backend):
    u = make_user("lc_bw", "bw@test.invalid")
    with _pin(123456):
        u.issue_login_code()
    assert (
        backend.authenticate(None, email="bw@test.invalid", login_code="000000") is None
    )


def test_backend_rejects_inactive_user(make_user, backend):
    u = make_user("lc_bi", "bi@test.invalid", is_active=False)
    code = u.issue_login_code()
    assert backend.authenticate(None, email="bi@test.invalid", login_code=code) is None


def test_backend_rejects_example_com_1234(make_user, backend):
    make_user("lc_bx", "x@example.com")
    assert backend.authenticate(None, email="x@example.com", login_code="1234") is None
