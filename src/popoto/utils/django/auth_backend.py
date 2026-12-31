"""
Django Authentication Backend for Popoto User Models.

This module bridges Popoto's Redis-backed User model with Django's authentication
framework, enabling Django projects to use Redis as their user store while maintaining
full compatibility with Django's auth ecosystem (login views, decorators, middleware).

Design Philosophy:
    Django's authentication system is backend-agnostic by design, requiring only that
    backends implement `authenticate()` and `get_user()`. This module leverages that
    abstraction to swap out the traditional database-backed User model for Popoto's
    Redis-persisted User, gaining Redis's performance benefits for session-heavy
    applications without sacrificing Django's battle-tested auth patterns.

Integration:
    Add to your Django settings.py:
        AUTHENTICATION_BACKENDS = ['popoto.utils.django.auth_backend.PopotoAuthBackend']

    Then use Django's standard auth functions:
        from django.contrib.auth import authenticate, login
        user = authenticate(request, email='user@example.com', password='secret')
        if user:
            login(request, user)

Trade-offs:
    - Supports dual authentication: traditional passwords AND one-time login codes
    - No Django ORM integration means no built-in admin, permissions, or groups
    - Users are queried by email (not username) to support modern auth patterns
    - Password sign-in needs a verified email. Apps verify an address only
      through ``User.mark_email_verified()`` (it also drops any password set
      before the address was proven); the first login-code sign-in calls it.
    - The backend queries ``popoto.utils.django.user.User``. An app that copies
      or patches it onto its own model should declare ``email =
      UniqueKeyField()`` there, so two records cannot share an address.
"""

from datetime import datetime
from django.contrib.auth.backends import BaseBackend
from .user import User


class PopotoAuthBackend(BaseBackend):
    """
    Custom Django authentication backend that authenticates against Popoto's Redis User model.

    This backend enables Django applications to authenticate users stored in Redis rather
    than a traditional SQL database. It supports two authentication methods:

    1. Password authentication: PBKDF2-SHA256 password verification, for users
       whose email is verified
    2. Login code authentication: one-time codes from User.issue_login_code()
       (random, expiring, attempt-limited) for passwordless login

    The dual authentication approach accommodates both traditional web apps (password-based)
    and mobile/API scenarios where magic links or SMS codes provide better UX.

    Attributes:
        None - stateless backend; all state lives in Redis

    Example:
        # In settings.py
        AUTHENTICATION_BACKENDS = ['popoto.utils.django.auth_backend.PopotoAuthBackend']

        # In your view
        user = authenticate(request, email='user@example.com', password='secret')
        # OR, passwordless: send the user an issued code, then
        code = user.issue_login_code()  # send this by email or SMS
        user = authenticate(request, email='user@example.com', login_code=code)
    """

    def authenticate(self, request, email=None, login_code=None, password=None):
        """
        Authenticate a user by email with either password or login code.

        This method follows Django's authentication contract while adding flexibility
        for passwordless authentication flows. It queries Redis for the user by email,
        validates credentials, and updates the last_login timestamp on success.

        The method accepts both `password` and `login_code` to support:
        - Traditional password-based login for web applications
        - Passwordless login via one-time codes (User.issue_login_code())

        Rules:
            - The email must match exactly one record; none, or several, signs
              no one in.
            - A login code, when given, decides alone (the password is not
              checked). Its first success verifies the email through
              ``user.mark_email_verified()``, which drops any password set
              before verification.
            - A password is accepted only once the email is verified.

        Args:
            request: Django HttpRequest object (required by Django's auth contract,
                     but not used in this implementation)
            email: User's email address used as the lookup key
            login_code: Optional one-time code from User.issue_login_code();
                        consumed on success
            password: Optional password for traditional authentication

        Returns:
            User: The authenticated Popoto User instance if credentials are valid
                  and the user is active
            None: If user not found, inactive, or credentials invalid

        Side Effects:
            Updates user.last_login timestamp on successful authentication.
            A password sign-in against an older, weaker hash saves the
            password rehashed at the current cost (User.check_password).
        """
        if not email:
            return None
        users = list(User.query.filter(email=email))
        # Exactly one record or no one: with two records on one address,
        # signing in either could put its owner in the other's account.
        if len(users) != 1:
            return None
        user = users[0]
        if not user.is_active:
            return None
        if login_code:
            if not user.verify_login_code(login_code):
                return None
            # The code proves the mailbox; a password set before that may be
            # a stranger's, and mark_email_verified() drops it.
            user.mark_email_verified()
        elif password:
            if not user.has_verified_email or not user.check_password(password):
                return None
        else:
            return None
        user.last_login = datetime.now()
        user.save()
        return user

    def get_user(self, user_id):
        """
        Retrieve a user by their unique ID for session restoration.

        Django calls this method on every request (via AuthenticationMiddleware) to
        restore the authenticated user from the session. The user_id is stored in the
        session after successful login and used here to fetch the full User object.

        This method enforces the is_active check, meaning a user can be deactivated
        (e.g., account suspended) and will be immediately logged out on their next
        request, even with a valid session.

        Args:
            user_id: The unique identifier for the user (stored in session as
                     request.session[SESSION_KEY])

        Returns:
            User: The active Popoto User instance if found and active
            None: If user not found or user.is_active is False

        Note:
            This is called on EVERY authenticated request, so it benefits significantly
            from Redis's low-latency reads compared to SQL databases.
        """
        users: list = User.query.filter(id=user_id)
        if len(users) == 0:
            return None
        elif users[0].is_active:
            return users[0]
        return None
