from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path
from uuid import uuid4

from backend.application.ports.coach_conversation_repository import (
    CoachConversationExportPort,
)
from backend.application.ports.identity_repository import IdentityRepository
from backend.application.ports.profile_target_repository import ProfileTargetRepository
from backend.domain.errors import ApplicationError, account_delete_failed_error
from backend.infrastructure.postgres.errors import DatabaseError
from backend.infrastructure.user_lifecycle import user_lifecycle_guard
from backend.schemas import AuthenticatedPrincipal


USER_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


class DeleteAccount:
    def __init__(
        self,
        data_dir: Path,
        identities: IdentityRepository,
        profile_targets: ProfileTargetRepository | None = None,
        *,
        coach_conversations: CoachConversationExportPort | None = None,
        plans=None,
        plan_tasks=None,
        user_preferences=None,
        model_connections=None,
        health_memories=None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.identities = identities
        self.profile_targets = profile_targets
        self.coach_conversations = coach_conversations
        # The plan store, when plans live somewhere the quarantine above does not
        # reach. A file-backed store is already inside the quarantined directory;
        # a SQLite one is not, and deleting an account that left its plan history
        # behind would be a deletion that did not delete.
        self.plans = plans
        # The adjustment tasks, rounds, candidates and receipts. Separate from the
        # plans because they are separate rows: deleting the history but keeping
        # the tasks would leave a record of what the user was trying to change,
        # which is exactly the kind of residue a deletion must not leave.
        self.plan_tasks = plan_tasks
        self.user_preferences = user_preferences
        self.model_connections = model_connections
        self.health_memories = health_memories

    def execute(
        self,
        principal: AuthenticatedPrincipal,
        *,
        password: str,
        confirmation: str,
    ) -> None:
        if confirmation != "DELETE":
            raise ApplicationError(
                code="ACCOUNT_DELETE_CONFIRMATION_INVALID",
                message='Enter "DELETE" to confirm account deletion.',
                status_code=422,
            )

        user_id = principal.user.user_id
        if USER_ID_PATTERN.fullmatch(user_id) is None:
            raise account_delete_failed_error()
        try:
            with user_lifecycle_guard(self.data_dir, user_id) as lifecycle:
                result = self.identities.confirm_and_delete_account(
                    user_id,
                    principal.token_version,
                    password,
                    lambda: self._cleanup_storage(user_id),
                )
                if result == "deleted":
                    lifecycle.mark_deleted()
        except (OSError, ValueError, DatabaseError):
            raise account_delete_failed_error() from None
        if result == "token_invalid":
            raise ApplicationError(
                code="AUTH_TOKEN_INVALID",
                message="The session is invalid or has expired.",
                status_code=401,
            )
        if result == "current_password_invalid":
            raise ApplicationError(
                code="ACCOUNT_CURRENT_PASSWORD_INVALID",
                message="The current password is incorrect.",
                status_code=400,
            )
        if result != "deleted":
            raise account_delete_failed_error()

    def _cleanup_storage(self, user_id: str) -> None:
        users_root = self.data_dir / "users"
        user_root = users_root / user_id
        try:
            if (
                users_root.is_symlink()
                or user_root.is_symlink()
                or (_entry_exists(users_root) and _entry_is_link_or_reparse(users_root))
                or (_entry_exists(user_root) and _entry_is_link_or_reparse(user_root))
            ):
                raise ValueError("Account storage cannot be a symbolic link")
            resolved_users_root = users_root.resolve(strict=False)
            resolved_user_root = user_root.resolve(strict=False)
            if (
                resolved_user_root.parent != resolved_users_root
                or resolved_user_root.name != user_id
            ):
                raise ValueError("Account storage escaped its boundary")
            quarantines = list(
                users_root.glob(f".delete-{user_id}-*.quarantine")
            )
            staged_quarantine: Path | None = None
            if _entry_exists(user_root):
                quarantine = users_root / f".delete-{user_id}-{uuid4().hex}.quarantine"
                try:
                    os.replace(user_root, quarantine)
                except FileNotFoundError:
                    if _entry_exists(user_root):
                        raise
                else:
                    quarantines.append(quarantine)
                    staged_quarantine = quarantine

            for quarantine in quarantines:
                _validate_quarantine(quarantine, resolved_users_root)

            try:
                if self.profile_targets is not None:
                    self.profile_targets.delete_user_data(user_id)
                if self.coach_conversations is not None:
                    self.coach_conversations.delete_user_data(user_id)
                if self.plans is not None:
                    self.plans.delete_user_data(user_id)
                if self.plan_tasks is not None:
                    self.plan_tasks.delete_user_data(user_id)
                if self.user_preferences is not None:
                    self.user_preferences.delete_user_data(user_id)
                if self.model_connections is not None:
                    self.model_connections.delete_user_data(user_id)
                if self.health_memories is not None:
                    self.health_memories.delete_user_data(user_id)
            except (OSError, ValueError, DatabaseError):
                if staged_quarantine is not None:
                    _restore_quarantine(
                        staged_quarantine,
                        user_root,
                        resolved_users_root,
                    )
                raise

            for quarantine in quarantines:
                _cleanup_quarantine(quarantine, resolved_users_root)
        except (OSError, ValueError, DatabaseError):
            raise account_delete_failed_error() from None


def _entry_is_link_or_reparse(path: Path) -> bool:
    entry = os.lstat(path)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attributes = getattr(entry, "st_file_attributes", 0)
    return stat.S_ISLNK(entry.st_mode) or bool(attributes & reparse_flag)


def _unlink_reparse_entry(path: Path) -> None:
    entry = os.lstat(path)
    if stat.S_ISDIR(entry.st_mode):
        os.rmdir(path)
    else:
        path.unlink()


def _entry_exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _validate_quarantine(quarantine: Path, resolved_users_root: Path) -> None:
    if _entry_is_link_or_reparse(quarantine):
        _unlink_reparse_entry(quarantine)
        raise ValueError("Quarantined account storage is an untrusted link")
    resolved_quarantine = quarantine.resolve(strict=True)
    if resolved_quarantine.parent != resolved_users_root:
        raise ValueError("Quarantined account storage escaped its boundary")


def _restore_quarantine(
    quarantine: Path,
    user_root: Path,
    resolved_users_root: Path,
) -> None:
    _validate_quarantine(quarantine, resolved_users_root)
    if _entry_exists(user_root):
        raise OSError("Account storage was recreated before rollback")
    os.replace(quarantine, user_root)


def _cleanup_quarantine(quarantine: Path, resolved_users_root: Path) -> None:
    _validate_quarantine(quarantine, resolved_users_root)
    try:
        shutil.rmtree(quarantine, onexc=_retry_readonly_removal)
    except FileNotFoundError:
        if _entry_exists(quarantine):
            raise OSError("Quarantine cleanup did not remove the account root") from None
    if _entry_exists(quarantine):
        raise OSError("Quarantine cleanup did not remove the account root")


def _retry_readonly_removal(function, path: str, error: BaseException) -> None:
    entry = os.lstat(path)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attributes = getattr(entry, "st_file_attributes", 0)
    if (
        stat.S_ISLNK(entry.st_mode)
        or bool(attributes & reparse_flag)
        or entry.st_mode & stat.S_IWRITE
    ):
        raise error
    os.chmod(path, entry.st_mode | stat.S_IWRITE, follow_symlinks=False)
    function(path)
