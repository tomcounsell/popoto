"""Sign-in rules of the Django helper (popoto.utils.django).

A stranger who registers someone else's address with a password must not be
able to use that password once the owner proves the mailbox, and an address
must identify one account. So: the backend signs in only when exactly one
record has the email; a password works only once the email is verified;
``User.mark_email_verified()`` (called by the first login-code sign-in, and by
an app's own confirmation flow) drops any password set before verification;
and the session hash changes with it, so Django ends earlier sessions.

Session tests run against real Django when it is installed and skip
otherwise.
"""

import importlib
import sys
from unittest import mock

import pytest

from popoto.exceptions import ModelException
from popoto.fields.datetime_field import DatetimeField
from popoto.fields.field import Field
from popoto.fields.shortcuts import (
    AutoKeyField,
    BooleanField,
    KeyField,
    UniqueKeyField,
)
from popoto.redis_db import get_REDIS_DB
from popoto.utils.django.user import User
from tests.django_support import BACKEND_PATH, django_available, install_django


class SigninUser(User):
    # Subclassing a concrete popoto Model drops inherited fields, so every
    # field these tests use is declared again. email is a plain Field here so
    # two records can share an address, as on a model that forgot uniqueness.
    id = AutoKeyField()
    username = KeyField(unique=True)
    email = Field(default="")
    _password = Field(default="")
    is_active = BooleanField(default=True)
    is_email_verified = BooleanField(default=False)
    last_login = DatetimeField(null=True)


class UniqueEmailUser(User):
    id = AutoKeyField()
    username = KeyField(unique=True)
    email = UniqueKeyField()
    _password = Field(default="")
    is_active = BooleanField(default=True)
    is_email_verified = BooleanField(default=False)
    last_login = DatetimeField(null=True)


class NoVerifiedFlagUser(User):
    # A subclass that forgot to re-declare is_email_verified.
    id = AutoKeyField()
    username = KeyField(unique=True)
    email = Field(default="")
    _password = Field(default="")
    is_active = BooleanField(default=True)
    last_login = DatetimeField(null=True)


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    """Hash at a low cost in tests; the cost itself is test_django_password_hash's."""
    from popoto.utils.django import user as user_module

    monkeypatch.setattr(user_module, "PASSWORD_HASH_ITERATIONS", 1000)


@pytest.fixture
def make_user():
    created = []

    def _make(username, email, password=None, verified=False, model=SigninUser, **kw):
        u = model(username=username, email=email, **kw)
        if verified and "is_email_verified" in model._meta.fields:
            u.is_email_verified = True
        if password is not None:
            u.password = password
        u.save()
        created.append(u)
        return u

    yield _make
    r = get_REDIS_DB()
    for u in created:
        r.delete(u.login_code_key)
        u.delete()


@pytest.fixture
def backend(monkeypatch):
    install_django(monkeypatch)
    monkeypatch.delitem(sys.modules, "popoto.utils.django.auth_backend", raising=False)
    # import_module, not `from ... import`: the package attribute keeps the
    # module an earlier test removed from sys.modules, and Django's
    # load_backend reads sys.modules.
    auth_backend = importlib.import_module("popoto.utils.django.auth_backend")

    monkeypatch.setattr(auth_backend, "User", SigninUser)
    yield auth_backend
    monkeypatch.delitem(sys.modules, "popoto.utils.django.auth_backend", raising=False)


def _reload(u):
    return type(u).query.get(id=u.id)


def _signin(backend, **kw):
    return backend.PopotoAuthBackend().authenticate(None, **kw)


# 1
def test_pre_registered_password_dies_when_owner_proves_mailbox(make_user, backend):
    victim_email = "owner@test.invalid"
    planted = make_user("sg_takeover", victim_email, password="strangers-pw")
    # The stranger cannot use the password while the address is unproven.
    assert _signin(backend, email=victim_email, password="strangers-pw") is None
    # The owner signs in with a code mailed to them.
    code = planted.issue_login_code()
    got = _signin(backend, email=victim_email, login_code=code)
    assert got is not None and got.id == planted.id
    stored = _reload(planted)
    assert stored.is_email_verified is True
    assert stored._password == ""
    # The stranger's password no longer opens the now-verified account.
    assert _signin(backend, email=victim_email, password="strangers-pw") is None


# 2
def test_verified_user_signs_in_by_password(make_user, backend):
    u = make_user("sg_pw", "pw@test.invalid", password="right", verified=True)
    got = _signin(backend, email="pw@test.invalid", password="right")
    assert got is not None and got.id == u.id
    assert _reload(u).last_login is not None
    assert _signin(backend, email="pw@test.invalid", password="wrong") is None


# 3
def test_password_set_after_verification_survives_code_signin(make_user, backend):
    u = make_user("sg_after", "after@test.invalid")
    _signin(backend, email="after@test.invalid", login_code=u.issue_login_code())
    u = _reload(u)
    u.password = "chosen-after"
    u.save()
    code = u.issue_login_code()
    assert _signin(backend, email="after@test.invalid", login_code=code) is not None
    assert _signin(backend, email="after@test.invalid", password="chosen-after")


# 4
def test_unverified_correct_password_refused_and_nothing_saved(make_user, backend):
    u = make_user("sg_unv", "unv@test.invalid", password="pw")
    assert _signin(backend, email="unv@test.invalid", password="pw") is None
    stored = _reload(u)
    assert stored.last_login is None
    assert stored._password != ""


# 5
def test_duplicate_email_signs_no_one_in(make_user, backend):
    a = make_user("sg_dup_a", "dup@test.invalid", password="a-pw", verified=True)
    b = make_user("sg_dup_b", "dup@test.invalid", password="b-pw", verified=True)
    code_a = a.issue_login_code()
    code_b = b.issue_login_code()
    for kw in (
        {"login_code": code_a},
        {"login_code": code_b},
        {"password": "a-pw"},
        {"password": "b-pw"},
    ):
        assert _signin(backend, email="dup@test.invalid", **kw) is None
    assert _reload(a).last_login is None and _reload(b).last_login is None
    # Refused at the lookup, before any code was tried.
    r = get_REDIS_DB()
    assert r.exists(a.login_code_key) == 1 and r.exists(b.login_code_key) == 1


# 6
def test_unique_email_model_rejects_second_record(make_user, backend, monkeypatch):
    monkeypatch.setattr(backend, "User", UniqueEmailUser)
    u = make_user("sg_uq_a", "uq@test.invalid", model=UniqueEmailUser)
    with pytest.raises(ModelException):
        UniqueEmailUser(username="sg_uq_b", email="uq@test.invalid").save()
    got = _signin(backend, email="uq@test.invalid", login_code=u.issue_login_code())
    assert got is not None and got.id == u.id


# 7
@pytest.mark.parametrize("email", [None, "", "nobody@test.invalid"])
def test_missing_or_unknown_email(make_user, backend, email):
    make_user("sg_none", "known@test.invalid", password="pw", verified=True)
    assert _signin(backend, email=email, password="pw") is None


def test_no_credential_signs_no_one_in(make_user, backend):
    make_user("sg_nocred", "nocred@test.invalid", password="pw", verified=True)
    assert _signin(backend, email="nocred@test.invalid") is None


# 8
def test_code_decides_when_both_given(make_user, backend):
    u = make_user("sg_both", "both@test.invalid", password="pw", verified=True)
    with mock.patch.object(SigninUser, "check_password", autospec=True) as spy:
        code = u.issue_login_code()
        got = _signin(
            backend, email="both@test.invalid", login_code=code, password="wrong"
        )
        assert got is not None and got.id == u.id
        assert (
            _signin(
                backend, email="both@test.invalid", login_code="000000", password="pw"
            )
            is None
        )
        spy.assert_not_called()


# 9
def test_inactive_verified_user_refused(make_user, backend):
    make_user(
        "sg_off", "off@test.invalid", password="pw", verified=True, is_active=False
    )
    assert _signin(backend, email="off@test.invalid", password="pw") is None


# 10
def test_model_without_verified_flag_fails_closed(make_user, backend, monkeypatch):
    monkeypatch.setattr(backend, "User", NoVerifiedFlagUser)
    u = make_user(
        "sg_noflag", "noflag@test.invalid", password="pw", model=NoVerifiedFlagUser
    )
    assert u.has_verified_email is False
    assert _signin(backend, email="noflag@test.invalid", password="pw") is None
    got = _signin(backend, email="noflag@test.invalid", login_code=u.issue_login_code())
    assert got is not None and got.id == u.id
    assert _reload(u)._password == ""


# 11
def test_check_password_without_stored_password(make_user):
    u = make_user("sg_empty", "empty@test.invalid")
    assert u._password == ""
    assert u.check_password("anything") is False
    assert u.check_password("") is False


# 12
def test_mark_email_verified_drops_pre_verification_password(make_user, backend):
    u = make_user("sg_link", "link@test.invalid", password="strangers-pw")
    u.mark_email_verified()  # as an app's confirmation-link view would
    stored = _reload(u)
    assert stored.is_email_verified is True
    assert stored._password == ""
    assert _signin(backend, email="link@test.invalid", password="strangers-pw") is None
    # Once verified, a later call keeps a password chosen after verification.
    stored.password = "owners-pw"
    stored.save()
    stored.mark_email_verified()
    assert _reload(u).check_password("owners-pw") is True


# 13: sessions, against real Django
needs_django = pytest.mark.skipif(
    not django_available(), reason="Django is not installed"
)


def _request_with_session(user, session_hash):
    from django.contrib.auth import (
        BACKEND_SESSION_KEY,
        HASH_SESSION_KEY,
        SESSION_KEY,
    )
    from django.contrib.sessions.backends.signed_cookies import SessionStore
    from django.test import RequestFactory

    request = RequestFactory().get("/")
    request.session = SessionStore()
    request.session[SESSION_KEY] = user.id
    request.session[BACKEND_SESSION_KEY] = BACKEND_PATH
    request.session[HASH_SESSION_KEY] = session_hash
    return request


@pytest.fixture
def django_get_user(backend, monkeypatch):
    """django.contrib.auth.get_user, with only the session-key parse bypassed.

    Django parses the stored user id with ``get_user_model()._meta.pk``, the
    app's AUTH_USER_MODEL; with no such Django model for popoto's User here,
    the id is passed through as stored. Hash verification is Django's own.
    """
    import django.contrib.auth as dj_auth
    from django.contrib.auth import SESSION_KEY

    monkeypatch.setattr(
        dj_auth, "_get_user_session_key", lambda request: request.session[SESSION_KEY]
    )
    return dj_auth.get_user


@needs_django
def test_session_hash_changes_with_verification_and_password(make_user, backend):
    u = make_user("sg_hash", "hash@test.invalid", password="pw")
    before = u.get_session_auth_hash()
    assert u.get_session_auth_hash() == before
    u.mark_email_verified()
    after = _reload(u).get_session_auth_hash()
    assert after != before
    v = _reload(u)
    v.password = "new"
    v.save()
    assert v.get_session_auth_hash() != after
    fallbacks = list(v.get_session_auth_fallback_hash())
    assert len(fallbacks) == 1 and fallbacks[0] != v.get_session_auth_hash()


@needs_django
def test_session_from_before_verification_is_flushed(make_user, django_get_user):
    from django.contrib.auth.models import AnonymousUser

    u = make_user("sg_sess_old", "sessold@test.invalid", password="strangers-pw")
    request = _request_with_session(u, u.get_session_auth_hash())
    assert django_get_user(request).id == u.id  # valid before verification
    u.mark_email_verified()
    request = _request_with_session(u, request.session["_auth_user_hash"])
    got = django_get_user(request)
    assert isinstance(got, AnonymousUser)
    assert "_auth_user_id" not in request.session


@needs_django
def test_session_from_after_verification_is_kept(make_user, django_get_user):
    u = make_user("sg_sess_new", "sessnew@test.invalid")
    u.mark_email_verified()
    u = _reload(u)
    got = django_get_user(_request_with_session(u, u.get_session_auth_hash()))
    assert got.id == u.id


@needs_django
def test_session_signed_with_fallback_key_is_rotated(make_user, django_get_user):
    from django.contrib.auth import HASH_SESSION_KEY

    u = make_user("sg_sess_fb", "sessfb@test.invalid", verified=True)
    old_hash = next(u.get_session_auth_fallback_hash())
    request = _request_with_session(u, old_hash)
    got = django_get_user(request)
    assert got.id == u.id
    assert request.session[HASH_SESSION_KEY] == u.get_session_auth_hash()


# 14: the full round trip through Django's own login()
@needs_django
@pytest.mark.xfail(
    strict=True,
    raises=AttributeError,
    reason="django.contrib.auth.login() needs user._meta.pk; popoto's "
    "ModelOptions has no pk, so login() cannot store the popoto User yet",
)
def test_django_authenticate_login_round_trip(make_user, backend):
    from django.contrib import auth as dj_auth
    from django.contrib.sessions.backends.signed_cookies import SessionStore
    from django.test import RequestFactory

    u = make_user("sg_rt", "rt@test.invalid")
    request = RequestFactory().get("/")
    request.session = SessionStore()
    user = dj_auth.authenticate(
        request, email="rt@test.invalid", login_code=u.issue_login_code()
    )
    assert user is not None and user.id == u.id
    dj_auth.login(request, user)
    assert dj_auth.get_user(request).id == u.id
