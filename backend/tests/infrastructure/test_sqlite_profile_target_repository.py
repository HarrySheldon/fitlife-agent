from __future__ import annotations

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from backend.application.ports.profile_target_repository import (
    GoalVersionInput,
    ProfileTargetRepositoryError,
    ProfileVersionInput,
    SafetyVersionInput,
    TargetVersionInput,
)
from backend.infrastructure.postgres.database import PostgresDatabase
from backend.infrastructure.postgres.errors import DatabaseIntegrityError
from backend.infrastructure.repositories.postgres_profile_target_repository import (
    PostgresProfileTargetRepository,
)
from backend.tests.conftest import TEST_DATABASE_URL


def _database(_tmp_path=None) -> PostgresDatabase:
    return PostgresDatabase(TEST_DATABASE_URL)


class _SnapshotProbeConnection:
    def __init__(self, connection, database) -> None:
        self._connection = connection
        self._database = database

    def execute(self, statement, parameters=None):
        cursor = self._connection.execute(statement, parameters)
        callback = self._database.after_profile_read
        if callback is not None and "FROM user_profile_versions" in statement:
            self._database.after_profile_read = None
            callback()
        return cursor

    def __getattr__(self, name):
        return getattr(self._connection, name)


class _SnapshotProbeDatabase(PostgresDatabase):
    def __init__(self, dsn: str, *, schema: str | None = None) -> None:
        super().__init__(dsn, schema=schema)
        self.after_profile_read = None

    @contextmanager
    def connection(self):
        with super().connection() as connection:
            yield _SnapshotProbeConnection(connection, self)


def _profile(
    effective_from: str,
    *,
    weight_kg: float = 70,
    safety_conditions: tuple[str, ...] = (),
) -> ProfileVersionInput:
    return ProfileVersionInput(
        age=30,
        height_cm=175,
        weight_kg=weight_kg,
        energy_parameter="male",
        activity_level="moderate",
        auto_target_disabled=False,
        safety_conditions=safety_conditions,
        effective_from=effective_from,
    )


def test_repository_appends_profile_versions_and_reads_latest_by_effective_from(tmp_path):
    repository = PostgresProfileTargetRepository(
        _database(tmp_path),
        clock=lambda: datetime(2026, 7, 22, 8, 0, tzinfo=timezone.utc),
    )

    latest = repository.append_profile("user-a", _profile("2026-07-02", weight_kg=69))
    earlier = repository.append_profile("user-a", _profile("2026-07-01"))

    assert repository.get_latest_profile("user-a") == latest
    assert earlier.id != latest.id
    assert earlier.created_at == "2026-07-22T08:00:00Z"


def test_repository_orders_mixed_precision_effective_timestamps_chronologically(
    tmp_path,
):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    latest = repository.append_profile(
        "user-a",
        _profile("2026-07-22T08:00:00.000100Z", weight_kg=69),
    )
    repository.append_profile(
        "user-a",
        _profile("2026-07-22T08:00:00.000001Z"),
    )

    assert repository.get_latest_profile("user-a") == latest


def test_repository_normalizes_legacy_free_text_safety_conditions(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.append_profile(
        "user-a",
        _profile(
            "2026-07-01",
            safety_conditions=("diabetes", "pregnancy", "another condition"),
        ),
    )

    loaded = repository.get_latest_profile("user-a")

    assert loaded.safety_conditions == (
        "medical_condition_affecting_nutrition",
        "pregnancy",
    )


def test_append_profile_if_changed_is_atomic_under_concurrent_identical_updates(tmp_path):
    database = _database(tmp_path)

    def append(index):
        return PostgresProfileTargetRepository(database).append_profile_if_changed(
            "user-a",
            _profile(f"2026-07-22T08:00:0{index}Z"),
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(append, range(4)))

    assert results == [results[0]] * 4
    with database.connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS count FROM user_profile_versions WHERE user_id = ?",
            ("user-a",),
        ).fetchone()["count"]
    assert count == 1


def test_changed_profile_rejects_duplicate_effective_from_with_stable_error(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.append_profile_if_changed(
        "user-a",
        _profile("2026-07-22T08:00:00Z"),
    )

    with pytest.raises(ProfileTargetRepositoryError) as captured:
        repository.append_profile_if_changed(
            "user-a",
            _profile("2026-07-22T08:00:00Z", weight_kg=71),
        )

    assert captured.value.code == "PROFILE_EFFECTIVE_FROM_CONFLICT"


def test_append_goal_if_changed_is_atomic_under_concurrent_identical_updates(tmp_path):
    database = _database(tmp_path)

    def append(index):
        return PostgresProfileTargetRepository(database).append_goal_if_changed(
            "user-a",
            GoalVersionInput(
                goal="maintenance",
                effective_from=f"2026-07-22T08:00:0{index}Z",
            ),
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(append, range(4)))

    assert results == [results[0]] * 4
    with database.connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS count FROM overall_goal_versions WHERE user_id = ?",
            ("user-a",),
        ).fetchone()["count"]
    assert count == 1


def test_changed_goal_rejects_duplicate_effective_from_with_stable_error(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.append_goal_if_changed(
        "user-a",
        GoalVersionInput(
            goal="maintenance",
            effective_from="2026-07-22T08:00:00Z",
        ),
    )

    with pytest.raises(ProfileTargetRepositoryError) as captured:
        repository.append_goal_if_changed(
            "user-a",
            GoalVersionInput(
                goal="fat_loss",
                effective_from="2026-07-22T08:00:00Z",
            ),
        )

    assert captured.value.code == "GOAL_EFFECTIVE_FROM_CONFLICT"


def test_setup_reads_latest_profile_and_goal_for_only_the_requested_user(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    profile_a = repository.append_profile("user-a", _profile("2026-07-01"))
    goal_a = repository.append_goal(
        "user-a", GoalVersionInput(goal="fat_loss", effective_from="2026-07-01")
    )
    repository.append_profile("user-b", _profile("2026-07-03", weight_kg=90))
    repository.append_goal(
        "user-b", GoalVersionInput(goal="muscle_gain", effective_from="2026-07-03")
    )

    setup = repository.get_setup("user-a")

    assert setup.profile == profile_a
    assert setup.goal == goal_a
    assert setup.target is None
    assert repository.get_latest_profile("missing-user") is None


def test_get_setup_reads_profile_goal_and_target_from_one_sqlite_snapshot(make_isolated_pg_db):
    isolated = make_isolated_pg_db()
    database = _SnapshotProbeDatabase(isolated.dsn, schema=isolated.target_schema)
    repository = PostgresProfileTargetRepository(database)
    original = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    original_target = repository.append_target(
        "user-a", _target(original.profile.id, original.goal.id, "2026-07-01")
    )
    writer = PostgresProfileTargetRepository(
        PostgresDatabase(isolated.dsn, schema=isolated.target_schema)
    )

    def append_new_setup() -> None:
        profile = writer.append_profile(
            "user-a", _profile("2026-07-03", weight_kg=68)
        )
        goal = writer.append_goal(
            "user-a",
            GoalVersionInput(goal="fat_loss", effective_from="2026-07-03"),
        )
        writer.append_target(
            "user-a", _target(profile.id, goal.id, "2026-07-03")
        )

    database.after_profile_read = append_new_setup

    setup = repository.get_setup("user-a")

    assert setup.profile == original.profile
    assert setup.goal == original.goal
    assert setup.target == original_target


def test_repository_appends_targets_and_lists_newest_effective_version_first(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    profile = repository.append_profile("user-a", _profile("2026-07-01"))
    goal = repository.append_goal(
        "user-a", GoalVersionInput(goal="maintenance", effective_from="2026-07-01")
    )
    first = repository.append_target(
        "user-a",
        TargetVersionInput(
            profile_version_id=profile.id,
            overall_goal_version_id=goal.id,
            calories=2200,
            carbs=280,
            protein=112,
            fat=70,
            source="deterministic_calculation",
            formula_version="mifflin_st_jeor_v1",
            rationale={"goal": "maintenance"},
            effective_from="2026-07-01",
        ),
    )
    latest = repository.append_target(
        "user-a",
        TargetVersionInput(
            profile_version_id=profile.id,
            overall_goal_version_id=goal.id,
            calories=2100,
            carbs=250,
            protein=120,
            fat=68,
            source="manual",
            formula_version=None,
            rationale={"confirmed_warnings": []},
            effective_from="2026-07-02",
        ),
    )

    assert repository.get_latest_target("user-a") == latest
    assert repository.list_targets("user-a") == (latest, first)
    assert repository.get_setup("user-a").target == latest


def test_target_rejects_duplicate_effective_from_with_stable_error(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    profile = repository.append_profile("user-a", _profile("2026-07-01"))
    goal = repository.append_goal(
        "user-a",
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    repository.append_target(
        "user-a",
        _target(profile.id, goal.id, "2026-07-02"),
    )

    with pytest.raises(ProfileTargetRepositoryError) as captured:
        repository.append_target(
            "user-a",
            _target(profile.id, goal.id, "2026-07-02"),
        )

    assert captured.value.code == "TARGET_EFFECTIVE_FROM_CONFLICT"


def test_target_cannot_reference_another_users_profile_or_goal(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    profile = repository.append_profile("user-a", _profile("2026-07-01"))
    goal = repository.append_goal(
        "user-a", GoalVersionInput(goal="maintenance", effective_from="2026-07-01")
    )

    with pytest.raises(DatabaseIntegrityError):
        repository.append_target(
            "user-b",
            TargetVersionInput(
                profile_version_id=profile.id,
                overall_goal_version_id=goal.id,
                calories=2000,
                carbs=250,
                protein=100,
                fat=67,
                source="manual",
                formula_version=None,
                rationale={},
                effective_from="2026-07-01",
            ),
        )

    assert repository.get_latest_target("user-a") is None
    assert repository.get_latest_target("user-b") is None


def test_bootstrap_creates_profile_and_goal_atomically(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))

    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-01"),
    )

    assert setup.profile == repository.get_latest_profile("user-a")
    assert setup.goal == repository.get_latest_goal("user-a")
    assert setup.target is None


def test_bootstrap_rolls_back_profile_when_goal_insert_is_invalid(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))

    with pytest.raises(DatabaseIntegrityError):
        repository.bootstrap(
            "user-a",
            _profile("2026-07-01"),
            GoalVersionInput(goal="unsupported", effective_from="2026-07-01"),
        )

    assert repository.get_latest_profile("user-a") is None
    assert repository.get_latest_goal("user-a") is None


def _target(profile_id: str, goal_id: str, effective_from: str = "2026-07-02"):
    return TargetVersionInput(
        profile_version_id=profile_id,
        overall_goal_version_id=goal_id,
        calories=2100,
        carbs=250,
        protein=120,
        fat=68,
        source="manual",
        formula_version=None,
        rationale={"confirmed_warnings": []},
        effective_from=effective_from,
    )


def test_confirm_target_once_replays_same_response_and_rejects_fingerprint_conflict(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    target = _target(setup.profile.id, setup.goal.id)

    first = repository.confirm_target_once("user-a", "key-1", "fingerprint-a", target)
    replay = repository.confirm_target_once("user-a", "key-1", "fingerprint-a", target)

    assert replay == first
    assert repository.list_targets("user-a") == (first,)
    with pytest.raises(ProfileTargetRepositoryError) as raised:
        repository.confirm_target_once("user-a", "key-1", "fingerprint-b", target)
    assert raised.value.code == "IDEMPOTENCY_KEY_REUSED"
    assert repository.list_targets("user-a") == (first,)


def test_confirm_target_once_is_atomic_under_concurrent_retries(tmp_path):
    database = _database(tmp_path)
    setup_repository = PostgresProfileTargetRepository(database)
    setup = setup_repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    target = _target(setup.profile.id, setup.goal.id)

    def confirm():
        return PostgresProfileTargetRepository(database).confirm_target_once(
            "user-a", "concurrent-key", "same-fingerprint", target
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: confirm(), range(4)))

    assert results == [results[0]] * 4
    assert setup_repository.list_targets("user-a") == (results[0],)


def test_confirm_target_replays_before_freshness_check_and_tracks_projection(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    target = _target(setup.profile.id, setup.goal.id)

    first = repository.confirm_target(
        "user-a", "key-1", "fingerprint-a", target
    )
    repository.append_profile(
        "user-a", _profile("2026-07-03", weight_kg=68)
    )
    replay = repository.confirm_target(
        "user-a", "key-1", "fingerprint-a", target
    )

    assert first.replayed is False
    assert first.projection_completed is False
    assert replay.target == first.target
    assert replay.replayed is True
    assert replay.projection_completed is False
    assert repository.get_profile_version("user-a", setup.profile.id) == setup.profile
    assert repository.get_goal_version("user-a", setup.goal.id) == setup.goal

    completed = repository.mark_projection_complete(
        "user-a", "key-1", "fingerprint-a"
    )
    final_replay = repository.confirm_target(
        "user-a", "key-1", "fingerprint-a", target
    )

    assert completed.projection_completed is True
    assert final_replay.replayed is True
    assert final_replay.projection_completed is True


def test_get_confirmation_returns_saved_state_and_validates_fingerprint(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    assert repository.get_confirmation("user-a", "missing", "fingerprint") is None
    created = repository.confirm_target(
        "user-a",
        "lookup-key",
        "lookup-fingerprint",
        _target(setup.profile.id, setup.goal.id),
    )

    pending = repository.get_confirmation(
        "user-a", "lookup-key", "lookup-fingerprint"
    )
    assert pending.target == created.target
    assert pending.replayed is True
    assert pending.projection_completed is False

    with pytest.raises(ProfileTargetRepositoryError) as raised:
        repository.get_confirmation(
            "user-a", "lookup-key", "changed-fingerprint"
        )
    assert raised.value.code == "IDEMPOTENCY_KEY_REUSED"


def test_confirm_target_rejects_new_stale_preview_inside_transaction(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    stale_target = _target(setup.profile.id, setup.goal.id)
    repository.append_goal(
        "user-a",
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-03"),
    )

    with pytest.raises(ProfileTargetRepositoryError) as raised:
        repository.confirm_target(
            "user-a", "new-key", "fingerprint", stale_target
        )

    assert raised.value.code == "TARGET_PREVIEW_STALE"
    assert repository.list_targets("user-a") == ()


def test_delete_user_data_removes_owned_rows_and_preserves_other_users(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup_a = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-01"),
    )
    setup_b = repository.bootstrap(
        "user-b",
        _profile("2026-07-01", weight_kg=80),
        GoalVersionInput(goal="muscle_gain", effective_from="2026-07-01"),
    )
    repository.confirm_target_once(
        "user-a", "delete-key-a", "fingerprint-a", _target(setup_a.profile.id, setup_a.goal.id)
    )
    target_b = repository.confirm_target_once(
        "user-b", "keep-key-b", "fingerprint-b", _target(setup_b.profile.id, setup_b.goal.id)
    )

    repository.delete_user_data("user-a")

    assert repository.get_setup("user-a").profile is None
    assert repository.get_setup("user-a").goal is None
    assert repository.get_setup("user-a").target is None
    assert repository.get_setup("user-b").profile == setup_b.profile
    assert repository.get_setup("user-b").goal == setup_b.goal
    assert repository.get_setup("user-b").target == target_b


def test_delete_user_data_removes_user_scoped_migration_ledger(tmp_path):
    database = _database(tmp_path)
    repository = PostgresProfileTargetRepository(database)
    with database.transaction() as connection:
        connection.executemany(
            """
            INSERT INTO data_migrations (
                migration_key, user_id, checksum, status
            ) VALUES (?, ?, ?, 'completed')
            """,
            (
                ("legacy_csv_v1:user-a", "user-a", "a" * 64),
                ("legacy_csv_v1:user-b", "user-b", "b" * 64),
                ("global", None, "c" * 64),
            ),
        )

    repository.delete_user_data("user-a")

    with database.connection() as connection:
        rows = connection.execute(
            "SELECT migration_key FROM data_migrations ORDER BY migration_key"
        ).fetchall()
    assert [row["migration_key"] for row in rows] == [
        "global",
        "legacy_csv_v1:user-b",
    ]


def test_delete_user_data_rolls_back_all_rows_when_cleanup_fails(make_isolated_pg_db):
    database = make_isolated_pg_db()
    repository = PostgresProfileTargetRepository(database)
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    target = repository.confirm_target_once(
        "user-a", "rollback-key", "rollback-fingerprint", _target(setup.profile.id, setup.goal.id)
    )
    with database.transaction() as connection:
        connection.execute(
            """
            CREATE OR REPLACE FUNCTION reject_target_cleanup_fn()
            RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'simulated cleanup failure' USING ERRCODE = 'check_violation';
            END;
            $$
            """
        )
        connection.execute(
            """
            CREATE TRIGGER reject_target_cleanup
            BEFORE DELETE ON daily_target_versions
            FOR EACH ROW EXECUTE FUNCTION reject_target_cleanup_fn()
            """
        )

    with pytest.raises(DatabaseIntegrityError):
        repository.delete_user_data("user-a")

    assert repository.get_setup("user-a").profile == setup.profile
    assert repository.get_setup("user-a").goal == setup.goal
    assert repository.get_setup("user-a").target == target
    assert repository.confirm_target_once(
        "user-a", "rollback-key", "rollback-fingerprint", _target(setup.profile.id, setup.goal.id)
    ) == target


def _seed_complete_user_graph(database, user_id: str, prefix: str, target_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO daily_logs (id, user_id, log_date, target_version_id)
            VALUES (?, ?, '2026-07-22', ?)
            """,
            (f"{prefix}-log", user_id, target_id),
        )
        connection.execute(
            """
            INSERT INTO food_catalog (
                id, owner_user_id, source, source_name, source_record_id, name,
                basis_type, basis_amount, unit, calories, carbs, protein, fat
            ) VALUES (?, ?, 'user_custom', 'test-foods', ?, 'Rice',
                      'per_100g', 100, 'g', 116, 25.9, 2.6, 0.3)
            """,
            (f"{prefix}-food", user_id, prefix),
        )
        for exercise_type in ("strength", "cardio"):
            connection.execute(
                """
                INSERT INTO exercise_catalog (
                    id, owner_user_id, source, source_name, source_record_id,
                    name, exercise_type, primary_muscle
                ) VALUES (?, ?, 'user_custom', 'test-exercises', ?, ?, ?, 'legs')
                """,
                (
                    f"{prefix}-{exercise_type}",
                    user_id,
                    f"{prefix}-{exercise_type}",
                    exercise_type.title(),
                    exercise_type,
                ),
            )
        connection.executemany(
            """
            INSERT INTO catalog_aliases (
                id, food_id, exercise_id, alias, normalized_alias, alias_kind
            ) VALUES (?, ?, ?, ?, ?, 'alias')
            """,
            (
                (f"{prefix}-food-alias", f"{prefix}-food", None, "rice", "rice"),
                (
                    f"{prefix}-strength-alias",
                    None,
                    f"{prefix}-strength",
                    "squat",
                    "squat",
                ),
                (
                    f"{prefix}-cardio-alias",
                    None,
                    f"{prefix}-cardio",
                    "run",
                    "run",
                ),
            ),
        )
        connection.executemany(
            """
            INSERT INTO catalog_search (
                catalog_kind, catalog_id, name, aliases, pinyin, source_tokens
            ) VALUES (?, ?, ?, ?, '', 'user custom')
            """,
            (
                ("food", f"{prefix}-food", "Rice", "rice"),
                ("exercise", f"{prefix}-strength", "Squat", "squat"),
                ("exercise", f"{prefix}-cardio", "Run", "run"),
            ),
        )
        connection.execute(
            """
            INSERT INTO catalog_favorites (id, user_id, food_id)
            VALUES (?, ?, ?)
            """,
            (f"{prefix}-favorite", user_id, f"{prefix}-food"),
        )
        connection.execute(
            """
            INSERT INTO catalog_usage (id, user_id, exercise_id)
            VALUES (?, ?, ?)
            """,
            (f"{prefix}-usage", user_id, f"{prefix}-strength"),
        )
        connection.execute(
            """
            INSERT INTO record_drafts (
                id, user_id, kind, schema_version, payload_json, expires_at
            ) VALUES (?, ?, 'meal', 1, '{}', '2026-08-22T00:00:00Z')
            """,
            (f"{prefix}-draft", user_id),
        )
        connection.execute(
            """
            INSERT INTO meals (
                id, user_id, log_date, name, meal_type, position, entry_method
            ) VALUES (?, ?, '2026-07-22', 'Lunch', 'lunch', 1, 'form')
            """,
            (f"{prefix}-meal", user_id),
        )
        connection.execute(
            """
            INSERT INTO meal_items (
                id, meal_id, catalog_food_id, food_name, amount, unit,
                basis_type, calories, carbs, protein, fat, source
            ) VALUES (?, ?, ?, 'Rice', 100, 'g', 'per_100g',
                      116, 25.9, 2.6, 0.3, 'user_custom')
            """,
            (f"{prefix}-meal-item", f"{prefix}-meal", f"{prefix}-food"),
        )
        connection.execute(
            """
            INSERT INTO training_sessions (
                id, user_id, log_date, title, entry_method
            ) VALUES (?, ?, '2026-07-22', 'Training', 'form')
            """,
            (f"{prefix}-session", user_id),
        )
        connection.execute(
            """
            INSERT INTO strength_exercises (
                id, session_id, catalog_exercise_id, exercise_name,
                primary_muscle, position
            ) VALUES (?, ?, ?, 'Squat', 'legs', 1)
            """,
            (
                f"{prefix}-strength-item",
                f"{prefix}-session",
                f"{prefix}-strength",
            ),
        )
        connection.execute(
            """
            INSERT INTO strength_sets (
                id, strength_exercise_id, set_number, reps, load_kg
            ) VALUES (?, ?, 1, 8, 80)
            """,
            (f"{prefix}-set", f"{prefix}-strength-item"),
        )
        connection.execute(
            """
            INSERT INTO cardio_items (
                id, session_id, catalog_exercise_id, activity_name,
                duration_min, position
            ) VALUES (?, ?, ?, 'Run', 20, 1)
            """,
            (f"{prefix}-cardio-item", f"{prefix}-session", f"{prefix}-cardio"),
        )


def _owned_graph_counts(database, user_id: str, prefix: str) -> dict[str, int]:
    user_tables = (
        "user_profile_versions",
        "overall_goal_versions",
        "daily_target_versions",
        "daily_logs",
        "catalog_favorites",
        "catalog_usage",
        "record_drafts",
        "meals",
        "training_sessions",
        "idempotency_keys",
    )
    id_tables = (
        "catalog_aliases",
        "meal_items",
        "strength_exercises",
        "strength_sets",
        "cardio_items",
    )
    with database.connection() as connection:
        counts = {
            table: connection.execute(
                f"SELECT COUNT(*) AS count FROM {table} WHERE user_id = ?",
                (user_id,),
            ).fetchone()["count"]
            for table in user_tables
        }
        counts.update(
            {
                table: connection.execute(
                    f"SELECT COUNT(*) AS count FROM {table} WHERE id LIKE ?",
                    (f"{prefix}-%",),
                ).fetchone()["count"]
                for table in id_tables
            }
        )
        counts["food_catalog"] = connection.execute(
            "SELECT COUNT(*) AS count FROM food_catalog WHERE owner_user_id = ?",
            (user_id,),
        ).fetchone()["count"]
        counts["exercise_catalog"] = connection.execute(
            "SELECT COUNT(*) AS count FROM exercise_catalog WHERE owner_user_id = ?",
            (user_id,),
        ).fetchone()["count"]
        counts["catalog_search"] = connection.execute(
            "SELECT COUNT(*) AS count FROM catalog_search WHERE catalog_id LIKE ?",
            (f"{prefix}-%",),
        ).fetchone()["count"]
    return counts


def test_delete_user_data_erases_complete_owned_graph_and_preserves_other_user(tmp_path):
    database = _database(tmp_path)
    repository = PostgresProfileTargetRepository(database)
    setup_a = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )
    setup_b = repository.bootstrap(
        "user-b",
        _profile("2026-07-01", weight_kg=80),
        GoalVersionInput(goal="muscle_gain", effective_from="2026-07-01"),
    )
    target_a = repository.confirm_target_once(
        "user-a", "complete-a", "fingerprint-a", _target(setup_a.profile.id, setup_a.goal.id)
    )
    target_b = repository.confirm_target_once(
        "user-b", "complete-b", "fingerprint-b", _target(setup_b.profile.id, setup_b.goal.id)
    )
    _seed_complete_user_graph(database, "user-a", "a", target_a.id)
    _seed_complete_user_graph(database, "user-b", "b", target_b.id)
    before_b = _owned_graph_counts(database, "user-b", "b")

    repository.delete_user_data("user-a")

    assert set(_owned_graph_counts(database, "user-a", "a").values()) == {0}
    assert _owned_graph_counts(database, "user-b", "b") == before_b


def test_catalog_search_deletion_uses_kind_when_food_and_exercise_ids_collide(tmp_path):
    database = _database(tmp_path)
    repository = PostgresProfileTargetRepository(database)
    with database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO food_catalog (
                id, owner_user_id, source, source_name, source_record_id, name,
                basis_type, basis_amount, unit, calories, carbs, protein, fat
            ) VALUES (
                'shared-id', 'user-a', 'user_custom', 'foods', 'a', 'Rice',
                'per_100g', 100, 'g', 116, 25.9, 2.6, 0.3
            )
            """
        )
        connection.execute(
            """
            INSERT INTO exercise_catalog (
                id, owner_user_id, source, source_name, source_record_id, name,
                exercise_type, primary_muscle
            ) VALUES (
                'shared-id', 'user-b', 'user_custom', 'exercises', 'b',
                'Squat', 'strength', 'legs'
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO catalog_search (
                catalog_kind, catalog_id, name, aliases, pinyin, source_tokens
            ) VALUES (?, 'shared-id', ?, '', '', 'user custom')
            """,
            (("food", "Rice"), ("exercise", "Squat")),
        )

    repository.delete_user_data("user-a")

    with database.connection() as connection:
        search_rows = connection.execute(
            """
            SELECT catalog_kind FROM catalog_search
            WHERE catalog_id = 'shared-id'
            """
        ).fetchall()
        food_count = connection.execute(
            "SELECT COUNT(*) AS count FROM food_catalog WHERE id = 'shared-id'"
        ).fetchone()["count"]
        exercise_count = connection.execute(
            "SELECT COUNT(*) AS count FROM exercise_catalog WHERE id = 'shared-id'"
        ).fetchone()["count"]

    assert [row["catalog_kind"] for row in search_rows] == ["exercise"]
    assert food_count == 0
    assert exercise_count == 1


def test_the_constraint_snapshot_names_the_rows_it_read(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-01"),
    )
    target = repository.append_target(
        "user-a", _target(setup.profile.id, setup.goal.id))

    snapshot = repository.constraint_snapshot("user-a")

    assert snapshot.versions["goal"] == setup.goal.id
    assert snapshot.versions["weight_kg"] == setup.profile.id
    assert snapshot.versions["daily_calorie_target"] == target.id
    assert snapshot.versions["daily_protein_target"] == target.id
    assert snapshot.constraints["goal"] == "fat_loss"
    assert snapshot.constraints["daily_calorie_target"] == 2100


def test_an_unmigrated_allergy_list_is_reported_as_unversioned(tmp_path):
    # Before any safety row exists the list still lives only in the profile file.
    # Reporting it as absent would read as "nothing owns it"; reporting a version
    # would read as "reproducible". It is neither, so it is present and None.
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )

    snapshot = repository.constraint_snapshot("user-a")
    empty = repository.constraint_snapshot("user-b")

    assert snapshot.versions["allergies_or_restrictions"] is None
    assert empty.versions["allergies_or_restrictions"] is None
    assert empty.constraints == {'health_memories': []}


def test_a_constraint_no_store_owns_is_absent_rather_than_unversioned(tmp_path):
    # Equipment, session length, forbidden exercises and action restrictions have
    # no file field anywhere: they can only come from the task's own
    # clarification, and the task row is already their record. Listing them as
    # unversioned would block confirmation over a check that has nothing to
    # reproduce.
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="maintenance", effective_from="2026-07-01"),
    )

    versions = repository.constraint_snapshot("user-a").versions

    for field in ("action_restrictions", "available_equipment", "session_minutes",
                  "forbidden_exercises"):
        assert field not in versions


def test_the_allergy_list_is_versioned_once_and_only_when_it_changes(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))

    first = repository.append_safety_if_changed(
        "user-a", SafetyVersionInput(allergies_or_restrictions=("花生",)))
    same = repository.append_safety_if_changed(
        "user-a", SafetyVersionInput(allergies_or_restrictions=("花生",)))
    changed = repository.append_safety_if_changed(
        "user-a", SafetyVersionInput(allergies_or_restrictions=("花生", "海鲜")))

    assert same.id == first.id
    assert changed.id != first.id
    latest = repository.get_latest_safety("user-a")
    assert latest.id == changed.id
    assert latest.allergies_or_restrictions == ("花生", "海鲜")
    assert repository.get_latest_safety("user-b") is None


def test_the_versioned_allergy_list_reaches_the_snapshot(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    safety = repository.append_safety_if_changed(
        "user-a", SafetyVersionInput(allergies_or_restrictions=("花生",)))

    snapshot = repository.constraint_snapshot("user-a")

    assert snapshot.versions["allergies_or_restrictions"] == safety.id
    assert snapshot.constraints["allergies_or_restrictions"] == ["花生"]


def test_the_snapshot_reads_on_the_connection_it_is_given(tmp_path):
    database = _database(tmp_path)
    repository = PostgresProfileTargetRepository(database)
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01"),
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-01"),
    )

    with database.transaction() as connection:
        inside = repository.constraint_snapshot_with(connection, "user-a")

    assert inside.versions["goal"] == setup.goal.id


def test_deleting_an_account_removes_the_allergy_versions(tmp_path):
    """A versioned table is still the user's data.

    The allergy list is health information. Keeping its history after the account
    is gone would mean the deletion removed the profile and left the one fact the
    profile was mostly there for.
    """
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    repository.append_safety_if_changed(
        "user-a", SafetyVersionInput(allergies_or_restrictions=("花生",)))
    repository.append_safety_if_changed(
        "user-b", SafetyVersionInput(allergies_or_restrictions=("海鲜",)))

    repository.delete_user_data("user-a")

    assert repository.get_latest_safety("user-a") is None
    assert repository.get_latest_safety("user-b") is not None


def test_the_declared_safety_conditions_reach_the_snapshot(tmp_path):
    """They share the profile row's version.

    The row that states the weight also states the pregnancy, so one id names
    both -- and a confirmation can say which version of them it approved against
    instead of discovering the fact only in the file.
    """
    repository = PostgresProfileTargetRepository(_database(tmp_path))
    setup = repository.bootstrap(
        "user-a",
        _profile("2026-07-01", safety_conditions=("pregnancy",)),
        GoalVersionInput(goal="fat_loss", effective_from="2026-07-01"),
    )

    snapshot = repository.constraint_snapshot("user-a")

    assert snapshot.constraints["safety_conditions"] == ["pregnancy"]
    assert snapshot.versions["safety_conditions"] == setup.profile.id


def test_an_account_without_a_profile_has_no_safety_version(tmp_path):
    repository = PostgresProfileTargetRepository(_database(tmp_path))

    snapshot = repository.constraint_snapshot("user-a")

    assert "safety_conditions" not in snapshot.constraints
    assert snapshot.versions["safety_conditions"] is None
