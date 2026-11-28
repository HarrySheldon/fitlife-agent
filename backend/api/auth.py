from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from backend.api.dependencies import require_current_user
from backend.api.coach_conversations import get_coach_admission_service
from backend.api.utils import ok
from backend.domain.errors import ApplicationError
from backend.i18n import message_for_request
from backend.schemas import AuthLoginRequest, AuthRegisterRequest, AuthSession, AuthenticatedUser
from backend.tools.auth_store import (
    authenticate_user,
    create_access_token,
    has_registered_users,
    register_user,
)
from backend.tools.data_access import ensure_user_data
from backend.config import get_settings
from backend.infrastructure.migration.legacy_csv import LegacyCsvMigrator
from backend.infrastructure.postgres.errors import DatabaseError
from backend.infrastructure.postgres.runtime import get_database
from backend.infrastructure.postgres.database import rls_user_scope


router = APIRouter(prefix="/auth")


@router.get("/status")
def auth_status():
    return ok({"has_users": has_registered_users()}, processing_mode="deterministic")


@router.post("/logout")
def logout(user: AuthenticatedUser = Depends(require_current_user), admission=Depends(get_coach_admission_service)):
    # JWT storage is still cleared by the client. This endpoint stops account work;
    # it does not silently rotate every other session's token version.
    admission.cancel_active_for_account(user.user_id)
    return ok(None)


@router.post("/register")
def register(request: Request, payload: AuthRegisterRequest):
    try:
        user = register_user(
            username=payload.username,
            email=payload.email,
            phone=payload.phone,
            password=payload.password,
            display_name=payload.display_name,
        )
    except ValueError as exc:
        raise ApplicationError(
            code="AUTH_IDENTIFIER_EXISTS",
            message="That account identifier is already registered.",
            status_code=400,
        ) from exc

    with rls_user_scope(user.user_id):
        ensure_user_data(user.user_id)
        _cutover_new_user(user.user_id)
    return ok(_session(user).model_dump(), message_for_request("AUTH_REGISTERED", request))


@router.post("/login")
def login(request: Request, payload: AuthLoginRequest):
    user = authenticate_user(payload.identifier, payload.password)
    if user is None:
        raise ApplicationError(
            code="AUTH_INVALID_CREDENTIALS",
            message="Invalid account or password.",
            status_code=401,
        )
    with rls_user_scope(user.user_id):
        ensure_user_data(user.user_id)
    return ok(_session(user).model_dump(), message_for_request("AUTH_LOGGED_IN", request))


@router.get("/me")
def me(user: AuthenticatedUser = Depends(require_current_user)):
    return ok(user.model_dump())


def _session(user: AuthenticatedUser) -> AuthSession:
    return AuthSession(access_token=create_access_token(user), user=user)


def _cutover_new_user(user_id: str) -> None:
    try:
        LegacyCsvMigrator(
            get_database(), get_settings().data_dir
        ).migrate_user(user_id)
    except (OSError, ValueError, DatabaseError):
        # Startup owns retries; registration remains usable on the file adapter.
        return
