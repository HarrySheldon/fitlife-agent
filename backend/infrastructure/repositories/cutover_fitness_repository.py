from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext

import pandas as pd

from backend.config import get_settings
from backend.infrastructure.migration.legacy_csv import MIGRATION_VERSION
from backend.infrastructure.postgres.database import PostgresDatabase
from backend.infrastructure.postgres.errors import DatabaseOperationalError
from backend.infrastructure.postgres.runtime import get_database
from backend.infrastructure.repositories.file_fitness_repository import FileFitnessRepository
from backend.infrastructure.repositories.postgres_fitness_repository import PostgresFitnessRepository
from backend.schemas import MealRecord, UserProfile, WorkoutRecord


class CutoverFitnessRepository:
    def __init__(
        self,
        database: PostgresDatabase,
        *,
        file_repository: FileFitnessRepository | None = None,
        postgres_repository: PostgresFitnessRepository | None = None,
        sqlite_repository: PostgresFitnessRepository | None = None,
    ) -> None:
        self.database = database
        self.file = file_repository or FileFitnessRepository()
        self.postgres = postgres_repository or sqlite_repository or PostgresFitnessRepository(database)

    def is_cutover(self, user_id: str | None) -> bool:
        if user_id is None:
            return False
        try:
            with self.database.connection() as connection:
                row = connection.execute(
                    """
                    SELECT status FROM data_migrations
                    WHERE migration_key = ? AND user_id = ?
                    """,
                    (f"{MIGRATION_VERSION}:{user_id}", user_id),
                ).fetchone()
        except DatabaseOperationalError as error:
            message = str(error).casefold()
            if error.sqlstate not in {"42P01", "42703"} and "does not exist" not in message:
                raise
            return False
        return row is not None and row["status"] == "completed"

    def _records(self, user_id: str | None):
        return self.postgres if self.is_cutover(user_id) else self.file

    def read_profile(self, user_id: str | None = None) -> UserProfile:
        return self.file.read_profile(user_id)

    def read_health_memories(self, user_id):
        from backend.infrastructure.repositories.postgres_health_memory_repository import PostgresHealthMemoryRepository
        return PostgresHealthMemoryRepository(self.database).list(user_id)

    def write_profile(self, profile: UserProfile, user_id: str | None = None) -> None:
        from backend.infrastructure.user_lifecycle import user_lifecycle_guard
        with user_lifecycle_guard(get_settings().data_dir, user_id) if user_id else nullcontext():
            self.file.write_profile(profile, user_id)
            self._sync_health_memories(profile, user_id)

    def update_profile_atomically(
        self, update: Callable[[UserProfile], UserProfile], user_id: str | None = None
    ) -> UserProfile:
        from backend.infrastructure.user_lifecycle import user_lifecycle_guard
        with user_lifecycle_guard(get_settings().data_dir, user_id) if user_id else nullcontext():
            profile = self.file.update_profile_atomically(update, user_id)
            self._sync_health_memories(profile, user_id)
            return profile

    def _sync_health_memories(self, profile, user_id):
        if user_id:
            from backend.application.ports.profile_target_repository import SafetyVersionInput
            from backend.infrastructure.repositories.postgres_profile_target_repository import PostgresProfileTargetRepository
            PostgresProfileTargetRepository(self.database).append_safety_if_changed(
                user_id, SafetyVersionInput(tuple(profile.allergies_or_restrictions)))

    def read_meals(self, user_id: str | None = None) -> pd.DataFrame:
        return self._records(user_id).read_meals(user_id)

    def read_workouts(self, user_id: str | None = None) -> pd.DataFrame:
        return self._records(user_id).read_workouts(user_id)

    def append_meal(self, record: MealRecord, user_id: str | None = None) -> None:
        self._records(user_id).append_meal(record, user_id)

    def append_workout(self, record: WorkoutRecord, user_id: str | None = None) -> None:
        self._records(user_id).append_workout(record, user_id)


def get_fitness_repository() -> CutoverFitnessRepository:
    database = get_database()
    return CutoverFitnessRepository(
        database,
        postgres_repository=PostgresFitnessRepository(
            database,
            data_dir=get_settings().data_dir,
        ),
    )
