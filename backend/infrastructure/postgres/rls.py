"""Tenant policies for the current schema; no privileged GUC bypass."""
DIRECT_OWNER_TABLES = tuple("""
    user_profile_versions overall_goal_versions daily_target_versions daily_logs
    catalog_favorites catalog_usage record_drafts meals
    training_sessions idempotency_keys task_budgets task_budget_operations
    entry_item_commits coach_conversations coach_turns coach_messages
    plan_adjustment_sessions plans plan_heads plan_drafts
    plan_activation_receipts profile_safety_versions body_measurements user_training_context
    plan_cycles plan_days weekly_automation_runs user_preferences
    model_connections agent_runs user_health_memories plan_task_receipts
""".split())

CHILD_OWNER_EXPRESSIONS = {
    'entry_interaction_commands': 'EXISTS (SELECT 1 FROM record_drafts p WHERE p.id = draft_id)',
    'meal_items': 'EXISTS (SELECT 1 FROM meals p WHERE p.id = meal_id)',
    'strength_exercises': 'EXISTS (SELECT 1 FROM training_sessions p WHERE p.id = session_id)',
    'strength_sets': 'EXISTS (SELECT 1 FROM strength_exercises p WHERE p.id = strength_exercise_id)',
    'cardio_items': 'EXISTS (SELECT 1 FROM training_sessions p WHERE p.id = session_id)',
    'agent_run_events': 'EXISTS (SELECT 1 FROM agent_runs p WHERE p.id = run_id)',
    'agent_checkpoints': 'EXISTS (SELECT 1 FROM agent_runs p WHERE p.id = run_id)',
    **{t: f'EXISTS (SELECT 1 FROM plan_adjustment_sessions p WHERE p.task_id = {t}.task_id)' for t in ('plan_task_permissions', 'plan_repair_rounds', 'plan_candidate_submissions')},
}
PUBLIC_READ_TABLES = tuple("""food_catalog exercise_catalog catalog_aliases catalog_imports catalog_search rag_index_releases rag_chunks rag_active_pointer schema_migrations""".split())

def migration_statements() -> tuple[str, ...]:
    statements = ["""DO $role$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='fitlife_app') THEN
            CREATE ROLE fitlife_app NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='fitlife_app' AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication))
           OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname='fitlife_app')) THEN
            RAISE EXCEPTION 'Unsafe fitlife_app role';
        END IF;
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO fitlife_app', current_schema());
    END $role$""", "ALTER TABLE agent_runs ADD COLUMN anonymous_owner TEXT DEFAULT NULLIF(current_setting('app.rls_anonymous_id', true), '')"]
    for table in (*DIRECT_OWNER_TABLES, *CHILD_OWNER_EXPRESSIONS):
        expression = CHILD_OWNER_EXPRESSIONS.get(table, "user_id = NULLIF(current_setting('app.rls_user_id', true), '')")
        if table == 'agent_runs':
            expression = "(" + expression + ") OR (user_id IS NULL AND NULLIF(current_setting('app.rls_user_id', true), '') IS NULL AND anonymous_owner = NULLIF(current_setting('app.rls_anonymous_id', true), ''))"
        # Parent policy applies recursively, including anonymous run capabilities.
        statements.extend((f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY', f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY', f'CREATE POLICY tenant_owner ON {table} USING ({expression}) WITH CHECK ({expression})', f'GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO fitlife_app'))
    statements.extend(('ALTER TABLE plan_import_state ENABLE ROW LEVEL SECURITY', 'ALTER TABLE plan_import_state FORCE ROW LEVEL SECURITY', 'CREATE POLICY maintenance_receipt_read ON plan_import_state FOR SELECT USING (true)', 'GRANT SELECT ON plan_import_state TO fitlife_app'))
    statements.extend(f'GRANT SELECT ON {t} TO fitlife_app' for t in PUBLIC_READ_TABLES)
    statements.extend(('GRANT SELECT, INSERT, UPDATE, DELETE ON users TO fitlife_app', 'GRANT SELECT, INSERT, UPDATE ON data_migrations TO fitlife_app', 'GRANT INSERT, UPDATE, DELETE ON food_catalog, exercise_catalog, catalog_aliases, catalog_search TO fitlife_app', "DO $seq$ BEGIN EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO fitlife_app', current_schema()); END $seq$"))
    return tuple(statements)
