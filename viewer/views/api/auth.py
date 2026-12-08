"""The one authentication and scope check shared by every JSON API surface.

Bearer tokens are checked first and skip CSRF verification, because browsers never attach an ``Authorization`` header
automatically. Tokens must be active and grant the scope the request needs: ``read`` for GET/HEAD/OPTIONS, ``write``
for other methods, ``remote`` for the remote operations API.

When no bearer token is sent, a Django session login is accepted (sessions are not limited by token scopes), with
Django CSRF validation enforced on unsafe HTTP methods (POST, PUT, DELETE, ...).

A request without credentials is anonymous. A request with a bad token is anonymous on the legacy surfaces (that's
how they always behaved) and an error on ``/api/v1/``, so a client with a broken token finds out instead of silently
getting only public data.
"""

import logging
from dataclasses import dataclass
from typing import Literal

from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.middleware.csrf import CsrfViewMiddleware

from viewer.utils.requests import (
    TOKEN_ABSENT,
    TOKEN_INVALID,
    TOKEN_MISSING_SCOPE,
    TOKEN_VALID,
    check_bearer_token,
    scope_for_method,
)
from viewer.views.api.errors import ApiError, ApiSurface

logger = logging.getLogger(__name__)


def _csrf_protected_dummy_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse()


class _CSRFCheck(CsrfViewMiddleware):
    """Run Django's CSRF checks without rendering its HTML 403 error view."""

    def __init__(self) -> None:
        super().__init__(lambda req: HttpResponse())
        self.reject_reason: str | None = None

    def _reject(self, request: HttpRequest, reason: str) -> HttpResponseForbidden:
        self.reject_reason = reason
        return HttpResponseForbidden(reason)


def enforce_csrf(request: HttpRequest) -> None:
    """Enforce Django's CSRF check on a request, raising ``ApiError(403, 'csrf_failed')`` on failure.

    Safe HTTP methods (GET, HEAD, OPTIONS, TRACE) and Django test Client requests with CSRF checks
    disabled pass through ``CsrfViewMiddleware.process_view()`` automatically.
    """
    check = _CSRFCheck()
    if "CSRF_COOKIE" not in request.META:
        check.process_request(request)
    response = check.process_view(request, _csrf_protected_dummy_view, (), {})
    if response is not None:
        reason = check.reject_reason or "CSRF verification failed."
        logger.warning("Forbidden (%s): %s", reason, request.path)
        raise ApiError.forbidden(f"CSRF Failed: {reason}", code="csrf_failed")


@dataclass
class ApiContext:
    """Who is calling and through which surface, attached to the request as ``request.api``."""

    surface: ApiSurface
    user: User | None
    scope: str
    auth_method: Literal["session", "token", "anonymous"] = "anonymous"

    @property
    def authenticated(self) -> bool:
        return self.user is not None

    @property
    def is_v1(self) -> bool:
        return self.surface == ApiSurface.V1


def authenticate_api_request(request: HttpRequest, surface: ApiSurface, scope: str | None = None) -> ApiContext:
    """Resolve the caller of an API request and attach the result as ``request.api``.

    Bearer tokens are checked first (skipping CSRF). When no bearer token is sent and a Django session
    is authenticated, CSRF validation is enforced on unsafe methods before trusting the session.
    Raises ApiError (on ``/api/v1/`` only) when a bearer token was sent but is invalid or lacks the scope.
    """
    needed_scope = scope or scope_for_method(request)
    user: User | None = None
    auth_method: Literal["session", "token", "anonymous"] = "anonymous"

    state, token_user = check_bearer_token(request, needed_scope)
    if state == TOKEN_VALID:
        user = token_user
        auth_method = "token"
    elif state == TOKEN_ABSENT:
        if request.user.is_authenticated:
            enforce_csrf(request)
            user = request.user  # type: ignore[assignment]
            auth_method = "session"
    elif surface == ApiSurface.V1 and state == TOKEN_INVALID:
        raise ApiError.invalid_token()
    elif surface == ApiSurface.V1 and state == TOKEN_MISSING_SCOPE:
        raise ApiError.insufficient_scope(needed_scope)

    context = ApiContext(surface=surface, user=user, scope=needed_scope, auth_method=auth_method)
    request.api = context  # type: ignore[attr-defined]
    return context


def get_api_context(request: HttpRequest) -> ApiContext:
    context = getattr(request, "api", None)
    if context is None:
        raise RuntimeError("authenticate_api_request() was not called for this request")
    return context


def require_user(request: HttpRequest) -> User:
    """The authenticated caller, or a 401 error."""
    user = get_api_context(request).user
    if user is None:
        raise ApiError.not_authenticated()
    return user
