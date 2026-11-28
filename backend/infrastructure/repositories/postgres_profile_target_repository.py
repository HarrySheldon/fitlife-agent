from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from backend.application.ports.profile_target_repository import (
    ConstraintSnapshot,
    GoalVersion,
    GoalVersionInput,
    ProfileTargetSetup,
    ProfileTargetRepositoryError,
    ProfileVersion,
    ProfileVersionInput,
    SafetyVersion,
    SafetyVersionInput,
    TargetConfirmationState,
    TargetVersion,
    TargetVersionInput,
)
from backend.domain.profile_targets import SAFETY_CONDITION_CODES
from backend.infrastructure.postgres.database import PostgresDatabase
from backend.infrastructure.postgres.errors import DatabaseIntegrityError


Clock = Callable[[], datetime]
IdFactory = Callable[[], str]
_TARGET_CONFIRM_OPERATION = "profile_target_confirm"
_VERSION_ORDER_BY = """
    CASE
        WHEN effective_from ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
        THEN substr(effective_from, 1, 19) || '.000000Z'
        ELSE effective_from
    END DESC,
    CASE
        WHEN created_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
        THEN substr(created_at, 1, 19) || '.000000Z'
        ELSE created_at
    END DESC,
    id DESC
"""


class PostgresProfileTargetRepository:
    def __init__(
        self,
        database: PostgresDatabase,
        *,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
    ) -> None:
        self.database = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    def get_setup(self, user_id: str) -> ProfileTargetSetup:
        with self.database.connection() as connection:
            connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                profile_row = connection.execute(
                    f"""
                    SELECT * FROM user_profile_versions
                    WHERE user_id = ?
                    ORDER BY {_VERSION_ORDER_BY}
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
                goal_row = connection.execute(
                    f"""
                    SELECT * FROM overall_goal_versions
                    WHERE user_id = ?
                    ORDER BY {_VERSION_ORDER_BY}
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
                target_row = connection.execute(
                    f"""
                    SELECT * FROM daily_target_versions
                    WHERE user_id = ?
                    ORDER BY {_VERSION_ORDER_BY}
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
            finally:
                connection.rollback()
        return ProfileTargetSetup(
            profile=_profile_from_row(profile_row) if profile_row else None,
            goal=_goal_from_row(goal_row) if goal_row else None,
            target=_target_from_row(target_row) if target_row else None,
        )

    def get_latest_profile(self, user_id: str) -> ProfileVersion | None:
        with self.database.connection() as connection:
            row = _latest_profile_row(connection, user_id)
        return _profile_from_row(row) if row is not None else None

    def get_profile_version(
        self, user_id: str, version_id: str
    ) -> ProfileVersion | None:
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM user_profile_versions
                WHERE user_id = ? AND id = ?
                """,
                (user_id, version_id),
            ).fetchone()
        return _profile_from_row(row) if row is not None else None

    def append_profile(
        self,
        user_id: str,
        profile: ProfileVersionInput,
    ) -> ProfileVersion:
        profile_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"profile_version:{user_id}",),
                )
                if _profile_at_effective_from(
                    connection, user_id, profile.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "PROFILE_EFFECTIVE_FROM_CONFLICT"
                    )
                _insert_profile(connection, profile_id, user_id, profile, created_at)
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "user_profile_versions"):
                raise ProfileTargetRepositoryError(
                    "PROFILE_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return ProfileVersion(
            **profile.__dict__,
            id=profile_id,
            user_id=user_id,
            created_at=created_at,
        )

    def append_profile_if_changed(
        self,
        user_id: str,
        profile: ProfileVersionInput,
    ) -> ProfileVersion:
        profile_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"profile_version:{user_id}",),
                )
                current_row = _latest_profile_row(connection, user_id)
                if current_row is not None:
                    current = _profile_from_row(current_row)
                    if _same_profile_content(current, profile):
                        return current
                if _profile_at_effective_from(
                    connection, user_id, profile.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "PROFILE_EFFECTIVE_FROM_CONFLICT"
                    )
                _insert_profile(connection, profile_id, user_id, profile, created_at)
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "user_profile_versions"):
                raise ProfileTargetRepositoryError(
                    "PROFILE_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return ProfileVersion(
            **profile.__dict__,
            id=profile_id,
            user_id=user_id,
            created_at=created_at,
        )

    def get_latest_goal(self, user_id: str) -> GoalVersion | None:
        with self.database.connection() as connection:
            row = _latest_goal_row(connection, user_id)
        return _goal_from_row(row) if row is not None else None

    def get_goal_version(
        self, user_id: str, version_id: str
    ) -> GoalVersion | None:
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM overall_goal_versions
                WHERE user_id = ? AND id = ?
                """,
                (user_id, version_id),
            ).fetchone()
        return _goal_from_row(row) if row is not None else None

    def append_goal(self, user_id: str, goal: GoalVersionInput) -> GoalVersion:
        goal_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"goal_version:{user_id}",),
                )
                if _goal_at_effective_from(
                    connection, user_id, goal.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "GOAL_EFFECTIVE_FROM_CONFLICT"
                    )
                _insert_goal(connection, goal_id, user_id, goal, created_at)
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "overall_goal_versions"):
                raise ProfileTargetRepositoryError(
                    "GOAL_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return GoalVersion(
            **goal.__dict__,
            id=goal_id,
            user_id=user_id,
            created_at=created_at,
        )

    def append_goal_if_changed(
        self,
        user_id: str,
        goal: GoalVersionInput,
    ) -> GoalVersion:
        goal_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"goal_version:{user_id}",),
                )
                current_row = _latest_goal_row(connection, user_id)
                if current_row is not None:
                    current = _goal_from_row(current_row)
                    if (
                        current.goal == goal.goal
                        and current.target_weight_kg == goal.target_weight_kg
                    ):
                        return current
                if _goal_at_effective_from(
                    connection, user_id, goal.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "GOAL_EFFECTIVE_FROM_CONFLICT"
                    )
                _insert_goal(connection, goal_id, user_id, goal, created_at)
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "overall_goal_versions"):
                raise ProfileTargetRepositoryError(
                    "GOAL_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return GoalVersion(
            **goal.__dict__,
            id=goal_id,
            user_id=user_id,
            created_at=created_at,
        )

    def get_latest_target(self, user_id: str) -> TargetVersion | None:
        targets = self.list_targets(user_id, limit=1)
        return targets[0] if targets else None

    def get_latest_safety(self, user_id: str) -> SafetyVersion | None:
        with self.database.connection() as connection:
            row = _latest_safety_row(connection, user_id)
        return None if row is None else _safety_from_row(row)

    def append_safety_if_changed(
        self, user_id: str, safety: SafetyVersionInput
    ) -> SafetyVersion:
        """Record the restrictions, unless the last version already says this.

        Content comparison, not timestamp comparison: a profile save that leaves
        the allergy list alone must not spend a version, or the history becomes a
        log of form submissions rather than a log of decisions.
        """
        values = tuple(safety.allergies_or_restrictions)
        safety_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        with self.database.transaction() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                (f"safety_version:{user_id}",),
            )
            from backend.infrastructure.repositories.postgres_health_memory_repository import PostgresHealthMemoryRepository
            PostgresHealthMemoryRepository(self.database).sync_profile_with(
                connection, user_id, {'allergies_or_restrictions': list(values)})
            current_row = _latest_safety_row(connection, user_id)
            if current_row is not None:
                current = _safety_from_row(current_row)
                if current.allergies_or_restrictions == values:
                    return current
            connection.execute(
                """
                INSERT INTO profile_safety_versions (
                    id, user_id, allergies_or_restrictions_json, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (safety_id, user_id, json.dumps(list(values), ensure_ascii=False),
                 created_at),
            )
        return SafetyVersion(allergies_or_restrictions=values, id=safety_id,
                             user_id=user_id, created_at=created_at)

    def constraint_snapshot(self, user_id: str) -> ConstraintSnapshot:
        with self.database.connection() as connection:
            return self.constraint_snapshot_with(connection, user_id)

    def constraint_snapshot_with(self, connection, user_id: str) -> ConstraintSnapshot:
        """Hard constraints and where each came from, read on a given connection.

        The connection is a parameter because a confirmation must read this
        *inside* its own transaction: a snapshot taken on a second connection can
        describe a profile the transaction is about to write against.

        ``versions`` is the honest half of the answer, and it has three states,
        each of which the confirmation treats differently:

        * a row id -- this store owns the value, so the check is reproducible;
        * ``None`` -- the value exists somewhere this store cannot name. Today that
          is the allergy list before a ``profile_safety_versions`` row has been
          written (an account that has not been migrated or has not saved its
          profile since), and the safety conditions when there is no profile
          version at all. Confirmation refuses on both;
        * absent -- nothing owns the value, so it can only come from the task's
          own clarification. There is no external authority to reproduce, and the
          task row is already the record.

        The last state is why ``available_equipment``, ``session_minutes`` and
        ``forbidden_exercises`` are not listed: they have no file field anywhere in
        this deployment, so inventing a "version" for them would be inventing an
        authority.
        """
        profile_row = _latest_profile_row(connection, user_id)
        goal_row = _latest_goal_row(connection, user_id)
        target_row = _latest_target_row(connection, user_id)
        safety_row = _latest_safety_row(connection, user_id)

        constraints: dict[str, object] = {}
        versions: dict[str, str | None] = {}
        if goal_row is not None:
            constraints["goal"] = goal_row["goal"]
            versions["goal"] = goal_row["id"]
        if profile_row is not None:
            constraints["weight_kg"] = profile_row["weight_kg"]
            # The declared safety conditions share the profile row's version: the
            # row that states the weight also states the pregnancy, so one id names
            # both. They gate nutrition rather than training, which is why the
            # validation refuses a *diet* change instead of refusing everything.
            constraints["safety_conditions"] = list(
                json.loads(profile_row["safety_conditions_json"]))
            versions["weight_kg"] = profile_row["id"]
            versions["safety_conditions"] = profile_row["id"]
        else:
            versions["safety_conditions"] = None
        if target_row is not None:
            constraints["daily_calorie_target"] = target_row["calories"]
            constraints["daily_protein_target"] = target_row["protein"]
            versions["daily_calorie_target"] = target_row["id"]
            versions["daily_protein_target"] = target_row["id"]
        if safety_row is not None:
            constraints["allergies_or_restrictions"] = list(
                json.loads(safety_row["allergies_or_restrictions_json"]))
            versions["allergies_or_restrictions"] = safety_row["id"]
        else:
            versions["allergies_or_restrictions"] = None
        from backend.domain.health_memory import HealthMemoryCard
        memory_rows = connection.execute(
            "SELECT * FROM user_health_memories WHERE user_id = ? ORDER BY created_at, id", (user_id,),
        ).fetchall()
        memories = [HealthMemoryCard.model_validate(dict(row)) for row in memory_rows]
        constraints['health_memories'] = [card.model_dump(mode='json') for card in memories if card.effective(self._clock())]
        import hashlib
        versions['health_memories'] = hashlib.sha256(json.dumps(constraints['health_memories'], sort_keys=True).encode()).hexdigest()
        return ConstraintSnapshot(constraints=constraints, versions=versions)

    def append_target(
        self,
        user_id: str,
        target: TargetVersionInput,
    ) -> TargetVersion:
        target_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                if _target_at_effective_from(
                    connection, user_id, target.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "TARGET_EFFECTIVE_FROM_CONFLICT"
                    )
                _insert_target(connection, target_id, user_id, target, created_at)
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "daily_target_versions"):
                raise ProfileTargetRepositoryError(
                    "TARGET_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return _target_version(target_id, user_id, target, created_at)

    def list_targets(
        self,
        user_id: str,
        *,
        limit: int | None = None,
    ) -> tuple[TargetVersion, ...]:
        sql = f"""
            SELECT * FROM daily_target_versions
            WHERE user_id = ?
            ORDER BY {_VERSION_ORDER_BY}
        """
        parameters: tuple[object, ...] = (user_id,)
        if limit is not None:
            sql += " LIMIT ?"
            parameters += (limit,)
        with self.database.connection() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return tuple(_target_from_row(row) for row in rows)

    def bootstrap(
        self,
        user_id: str,
        profile: ProfileVersionInput,
        goal: GoalVersionInput,
    ) -> ProfileTargetSetup:
        profile_id = self._id_factory()
        goal_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        with self.database.transaction() as connection:
            _insert_profile(connection, profile_id, user_id, profile, created_at)
            _insert_goal(connection, goal_id, user_id, goal, created_at)
        return ProfileTargetSetup(
            profile=ProfileVersion(
                **profile.__dict__,
                id=profile_id,
                user_id=user_id,
                created_at=created_at,
            ),
            goal=GoalVersion(
                **goal.__dict__,
                id=goal_id,
                user_id=user_id,
                created_at=created_at,
            ),
            target=None,
        )

    def confirm_target_once(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        target: TargetVersionInput,
    ) -> TargetVersion:
        return self.confirm_target(
            user_id,
            idempotency_key,
            request_fingerprint,
            target,
        ).target

    def confirm_target(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        target: TargetVersionInput,
    ) -> TargetConfirmationState:
        target_id = self._id_factory()
        created_at = _utc_timestamp(self._clock())
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"target_confirm:{user_id}",),
                )
                existing = connection.execute(
                    """
                    SELECT response_json FROM idempotency_keys
                    WHERE user_id = ? AND operation = ? AND idempotency_key = ?
                    """,
                    (user_id, _TARGET_CONFIRM_OPERATION, idempotency_key),
                ).fetchone()
                if existing is not None:
                    return _replay_confirmation(
                        existing["response_json"], request_fingerprint
                    )

                latest_profile = _latest_profile_row(connection, user_id)
                latest_goal = _latest_goal_row(connection, user_id)
                if (
                    target.profile_version_id is None
                    or target.overall_goal_version_id is None
                    or latest_profile is None
                    or latest_goal is None
                    or latest_profile["id"] != target.profile_version_id
                    or latest_goal["id"] != target.overall_goal_version_id
                ):
                    raise ProfileTargetRepositoryError("TARGET_PREVIEW_STALE")
                if _target_at_effective_from(
                    connection, user_id, target.effective_from
                ) is not None:
                    raise ProfileTargetRepositoryError(
                        "TARGET_EFFECTIVE_FROM_CONFLICT"
                    )

                _insert_target(connection, target_id, user_id, target, created_at)
                confirmed = _target_version(target_id, user_id, target, created_at)
                response = {
                    "request_fingerprint": request_fingerprint,
                    "response": asdict(confirmed),
                    "projection_completed": False,
                }
                connection.execute(
                    """
                    INSERT INTO idempotency_keys (
                        user_id, operation, idempotency_key, response_json, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        _TARGET_CONFIRM_OPERATION,
                        idempotency_key,
                        json.dumps(response, sort_keys=True, separators=(",", ":")),
                        created_at,
                    ),
                )
        except DatabaseIntegrityError as error:
            if _effective_from_conflict(error, "daily_target_versions"):
                raise ProfileTargetRepositoryError(
                    "TARGET_EFFECTIVE_FROM_CONFLICT"
                ) from None
            raise
        return TargetConfirmationState(
            target=confirmed,
            replayed=False,
            projection_completed=False,
        )

    def get_confirmation(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TargetConfirmationState | None:
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT response_json FROM idempotency_keys
                WHERE user_id = ? AND operation = ? AND idempotency_key = ?
                """,
                (user_id, _TARGET_CONFIRM_OPERATION, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        return _replay_confirmation(row["response_json"], request_fingerprint)

    def mark_projection_complete(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TargetConfirmationState:
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT response_json FROM idempotency_keys
                WHERE user_id = ? AND operation = ? AND idempotency_key = ?
                """,
                (user_id, _TARGET_CONFIRM_OPERATION, idempotency_key),
            ).fetchone()
            if row is None:
                raise ProfileTargetRepositoryError("IDEMPOTENCY_RESULT_NOT_FOUND")
            state = _replay_confirmation(row["response_json"], request_fingerprint)
            if state.projection_completed:
                return state
            stored = json.loads(row["response_json"])
            stored["projection_completed"] = True
            connection.execute(
                """
                UPDATE idempotency_keys SET response_json = ?
                WHERE user_id = ? AND operation = ? AND idempotency_key = ?
                """,
                (
                    json.dumps(stored, sort_keys=True, separators=(",", ":")),
                    user_id,
                    _TARGET_CONFIRM_OPERATION,
                    idempotency_key,
                ),
            )
        return TargetConfirmationState(
            target=state.target,
            replayed=True,
            projection_completed=True,
        )

    def delete_user_data(self, user_id: str) -> None:
        with self.database.transaction() as connection:
            for statement in (
                "DELETE FROM task_budget_operations WHERE user_id = ?",
                "DELETE FROM task_budgets WHERE user_id = ?",
                "DELETE FROM data_migrations WHERE user_id = ?",
                "DELETE FROM meals WHERE user_id = ?",
                "DELETE FROM training_sessions WHERE user_id = ?",
                "DELETE FROM catalog_favorites WHERE user_id = ?",
                "DELETE FROM catalog_usage WHERE user_id = ?",
                "DELETE FROM record_drafts WHERE user_id = ?",
                "DELETE FROM daily_logs WHERE user_id = ?",
                "DELETE FROM idempotency_keys WHERE user_id = ?",
                "DELETE FROM daily_target_versions WHERE user_id = ?",
                "DELETE FROM user_profile_versions WHERE user_id = ?",
                "DELETE FROM overall_goal_versions WHERE user_id = ?",
                "DELETE FROM body_measurements WHERE user_id = ?",
                "DELETE FROM user_training_context WHERE user_id = ?",
                "DELETE FROM plan_days WHERE user_id = ?",
                "DELETE FROM plan_cycles WHERE user_id = ?",
                "DELETE FROM weekly_automation_runs WHERE user_id = ?",
                # The allergy list is health data and belongs to the account, so it
                # leaves with it. A versioned table is still user data: history is
                # kept for the owner's sake, not after the owner is gone.
                "DELETE FROM profile_safety_versions WHERE user_id = ?",
            ):
                connection.execute(statement, (user_id,))
            connection.execute(
                """
                DELETE FROM catalog_search
                WHERE (
                    catalog_kind = 'food'
                    AND catalog_id IN (
                        SELECT id FROM food_catalog WHERE owner_user_id = ?
                    )
                ) OR (
                    catalog_kind = 'exercise'
                    AND catalog_id IN (
                        SELECT id FROM exercise_catalog WHERE owner_user_id = ?
                    )
                )
                """,
                (user_id, user_id),
            )
            connection.execute(
                "DELETE FROM food_catalog WHERE owner_user_id = ?",
                (user_id,),
            )
            connection.execute('DELETE FROM entry_item_commits WHERE user_id = ?', (user_id,))
            connection.execute(
                "DELETE FROM exercise_catalog WHERE owner_user_id = ?",
                (user_id,),
            )


def _profile_from_row(row) -> ProfileVersion:
    return ProfileVersion(
        id=row["id"],
        user_id=row["user_id"],
        age=row["age"],
        height_cm=row["height_cm"],
        weight_kg=row["weight_kg"],
        energy_parameter=row["energy_parameter"],
        activity_level=row["activity_level"],
        auto_target_disabled=bool(row["auto_target_disabled"]),
        safety_conditions=_normalized_safety_conditions(
            json.loads(row["safety_conditions_json"])
        ),
        effective_from=row["effective_from"],
        created_at=row["created_at"],
    )


def _goal_from_row(row) -> GoalVersion:
    return GoalVersion(
        id=row["id"],
        user_id=row["user_id"],
        goal=row["goal"],
        target_weight_kg=row["target_weight_kg"],
        effective_from=row["effective_from"],
        created_at=row["created_at"],
    )


def _insert_profile(
    connection,
    profile_id: str,
    user_id: str,
    profile: ProfileVersionInput,
    created_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO user_profile_versions (
            id, user_id, age, height_cm, weight_kg, energy_parameter,
            activity_level, auto_target_disabled,
            safety_conditions_json, effective_from, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            profile_id,
            user_id,
            profile.age,
            profile.height_cm,
            profile.weight_kg,
            profile.energy_parameter,
            profile.activity_level,
            int(profile.auto_target_disabled),
            json.dumps(profile.safety_conditions),
            profile.effective_from,
            created_at,
        ),
    )


def _insert_goal(
    connection,
    goal_id: str,
    user_id: str,
    goal: GoalVersionInput,
    created_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO overall_goal_versions (
            id, user_id, goal, target_weight_kg, effective_from, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (goal_id, user_id, goal.goal, goal.target_weight_kg, goal.effective_from, created_at),
    )


def _insert_target(
    connection,
    target_id: str,
    user_id: str,
    target: TargetVersionInput,
    created_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO daily_target_versions (
            id, user_id, profile_version_id, overall_goal_version_id,
            calories, carbs, protein, fat, source, formula_version,
            rationale_json, effective_from, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            target_id,
            user_id,
            target.profile_version_id,
            target.overall_goal_version_id,
            target.calories,
            target.carbs,
            target.protein,
            target.fat,
            target.source,
            target.formula_version,
            json.dumps(target.rationale, sort_keys=True, separators=(",", ":")),
            target.effective_from,
            created_at,
        ),
    )


def _target_version(
    target_id: str,
    user_id: str,
    target: TargetVersionInput,
    created_at: str,
) -> TargetVersion:
    return TargetVersion(
        **target.__dict__,
        id=target_id,
        user_id=user_id,
        created_at=created_at,
    )


def _target_from_row(row) -> TargetVersion:
    return TargetVersion(
        id=row["id"],
        user_id=row["user_id"],
        profile_version_id=row["profile_version_id"],
        overall_goal_version_id=row["overall_goal_version_id"],
        calories=row["calories"],
        carbs=row["carbs"],
        protein=row["protein"],
        fat=row["fat"],
        source=row["source"],
        formula_version=row["formula_version"],
        rationale=json.loads(row["rationale_json"]),
        effective_from=row["effective_from"],
        created_at=row["created_at"],
    )


def _replay_confirmation(
    response_json: str,
    request_fingerprint: str,
) -> TargetConfirmationState:
    stored = json.loads(response_json)
    if stored.get("request_fingerprint") != request_fingerprint:
        raise ProfileTargetRepositoryError("IDEMPOTENCY_KEY_REUSED")
    response = stored["response"]
    return TargetConfirmationState(
        target=TargetVersion(**response),
        replayed=True,
        projection_completed=bool(stored.get("projection_completed", False)),
    )


def _latest_profile_row(connection, user_id: str):
    return connection.execute(
        f"""
        SELECT * FROM user_profile_versions
        WHERE user_id = ?
        ORDER BY {_VERSION_ORDER_BY}
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()


def _latest_goal_row(connection, user_id: str):
    return connection.execute(
        f"""
        SELECT * FROM overall_goal_versions
        WHERE user_id = ?
        ORDER BY {_VERSION_ORDER_BY}
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()


def _latest_target_row(connection, user_id: str):
    return connection.execute(
        f"""
        SELECT * FROM daily_target_versions
        WHERE user_id = ?
        ORDER BY {_VERSION_ORDER_BY}
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()


def _latest_safety_row(connection, user_id: str):
    return connection.execute(
        """
        SELECT * FROM profile_safety_versions
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()


def _safety_from_row(row) -> SafetyVersion:
    return SafetyVersion(
        allergies_or_restrictions=tuple(json.loads(row["allergies_or_restrictions_json"])),
        id=row["id"],
        user_id=row["user_id"],
        created_at=row["created_at"],
    )


def _profile_at_effective_from(connection, user_id: str, effective_from: str):
    return connection.execute(
        """
        SELECT * FROM user_profile_versions
        WHERE user_id = ? AND effective_from = ?
        """,
        (user_id, effective_from),
    ).fetchone()


def _goal_at_effective_from(connection, user_id: str, effective_from: str):
    return connection.execute(
        """
        SELECT * FROM overall_goal_versions
        WHERE user_id = ? AND effective_from = ?
        """,
        (user_id, effective_from),
    ).fetchone()


def _target_at_effective_from(connection, user_id: str, effective_from: str):
    return connection.execute(
        """
        SELECT * FROM daily_target_versions
        WHERE user_id = ? AND effective_from = ?
        """,
        (user_id, effective_from),
    ).fetchone()


def _effective_from_conflict(error: DatabaseIntegrityError, table: str) -> bool:
    if error.sqlstate != "23505":
        return False
    constraint = error.constraint_name or ""
    if error.table_name == table:
        return "effective_from" in constraint or "effective_from" in str(error)
    return f"{table}_user_id_effective_from" in constraint or "effective_from" in str(error)


def _normalized_safety_conditions(values: list[object]) -> tuple[str, ...]:
    normalized: list[str] = []
    for value in values:
        condition = (
            value
            if value in SAFETY_CONDITION_CODES
            else "medical_condition_affecting_nutrition"
        )
        if condition not in normalized:
            normalized.append(condition)
    return tuple(normalized)


def _same_profile_content(
    current: ProfileVersion,
    update: ProfileVersionInput,
) -> bool:
    return all(
        getattr(current, field) == getattr(update, field)
        for field in (
            "age",
            "height_cm",
            "weight_kg",
            "energy_parameter",
            "activity_level",
            "auto_target_disabled",
            "safety_conditions",
        )
    )


def _utc_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
