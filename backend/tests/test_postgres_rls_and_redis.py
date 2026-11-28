"""Real independent LOGIN proof. Redis integration lives in test_redis_backends."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest
from fastapi.testclient import TestClient

from backend.agent.contracts import AgentRunSnapshot
from backend.config import get_settings
from backend.infrastructure.postgres.bootstrap import provision_runtime_role
from backend.infrastructure.postgres.database import (
    PostgresDatabase, current_rls_user_id, rls_user_scope, rls_anonymous_scope,
    rls_system_scope, reset_database_pools,
)
from backend.infrastructure.postgres.errors import DatabaseError, DatabaseOperationalError
from backend.infrastructure.postgres.rls import DIRECT_OWNER_TABLES, CHILD_OWNER_EXPRESSIONS
from backend.infrastructure.agent_runtime.postgres_run_repository import PostgresRunRepository
from backend.infrastructure.agent_runtime.postgres_checkpoint_store import PostgresCheckpointStore


@pytest.fixture
def runtime(pg_db):
    # Never provision against a retained database, even under environment overrides.
    assert conninfo_to_dict(pg_db.dsn)['dbname'] == 'fitlife_test'
    name = 'rls_test_' + uuid4().hex[:16]
    info = conninfo_to_dict(pg_db.dsn)
    info.update(user=name, password=uuid4().hex)
    db = provision_runtime_role(pg_db, make_conninfo(**info))
    db.min_size = db.max_size = 1
    with db.connection() as c:
        proof = c.execute("SELECT session_user,current_user,rolcanlogin,rolsuper,rolbypassrls,rolcreaterole FROM pg_roles WHERE rolname=session_user").fetchone()
    with Path('.tmp/plan2-rls-tests.log').open('a', encoding='utf-8') as evidence:
        evidence.write('Independent LOGIN proof (session/current/login/super/bypass/createrole): '+repr(tuple(proof))+'\n')
    try:
        yield db
    finally:
        reset_database_pools()
        with pg_db.connection() as connection:
            connection.raw.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(name)))
            connection.raw.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(name)))


def _preferences(connection, owner):
    connection.execute("INSERT INTO user_preferences (user_id,language,unit_system,timezone,updated_at) VALUES (?, 'en-US','metric','UTC',NOW())", (owner,))


def test_independent_login_owner_boundaries(runtime, pg_db):
    with pg_db.connection() as c:
        _preferences(c, 'A'); _preferences(c, 'B')
    with rls_user_scope('A'), runtime.connection() as c:
        identity = c.execute('SELECT session_user,current_user').fetchone()
        assert identity[0] == identity[1] != 'fitlife'
        attrs = c.execute('SELECT rolsuper,rolbypassrls,rolcreaterole FROM pg_roles WHERE rolname=current_user').fetchone()
        assert not any(attrs)
        assert [r[0] for r in c.execute('SELECT user_id FROM user_preferences').fetchall()] == ['A']
        assert not c.execute("SELECT * FROM user_preferences WHERE user_id='B'").fetchall()
        assert c.execute("UPDATE user_preferences SET timezone='UTC' WHERE user_id='B'").rowcount == 0
        assert c.execute("DELETE FROM user_preferences WHERE user_id='B'").rowcount == 0
        c.execute("SELECT set_config('app.rls_bypass','on',true)")
        assert c.execute('SELECT COUNT(*) FROM user_preferences').fetchone()[0] == 1
    for statement in (
        "INSERT INTO user_preferences VALUES ('C','en-US','metric','UTC',NOW())",
        "UPDATE user_preferences SET user_id='B' WHERE user_id='A'",
    ):
        with pytest.raises(DatabaseError) as exc, rls_user_scope('A'), runtime.transaction() as c:
            c.execute(statement)
        assert exc.value.sqlstate == '42501'
    with runtime.connection() as c:
        c.execute("SELECT set_config('app.rls_bypass','on',true)")
        assert c.execute('SELECT COUNT(*) FROM user_preferences').fetchone()[0] == 0
    with pytest.raises(DatabaseOperationalError):
        PostgresDatabase(pg_db.dsn, enforce_rls=True).ping()
    with pytest.raises(DatabaseOperationalError), rls_system_scope(runtime):
        pass
    with rls_system_scope(pg_db), pg_db.connection() as c:
        assert c.execute('SELECT COUNT(*) FROM user_preferences').fetchone()[0] == 2


def test_policy_inventory_and_maintenance_receipt(runtime, pg_db):
    protected = set(DIRECT_OWNER_TABLES) | set(CHILD_OWNER_EXPRESSIONS)
    with pg_db.connection() as c:
        rows = c.execute("SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity,p.polqual IS NOT NULL,p.polwithcheck IS NOT NULL FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_policy p ON p.polrelid=c.oid WHERE n.nspname=current_schema()").fetchall()
        audited = {r[0]: tuple(r)[1:] for r in rows}
        assert protected <= audited.keys()
        assert all(audited[t] == (True, True, True, True) for t in protected)
        assert all('rls_bypass' not in str(r) for r in c.execute('SELECT * FROM pg_policies WHERE schemaname=current_schema()').fetchall())
        for t in DIRECT_OWNER_TABLES:
            assert c.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=? AND column_name='user_id'", (t,)).fetchone()
        c.execute("INSERT INTO plan_import_state VALUES (1,'synthetic',NOW(),0,0,0)")
    with runtime.connection() as c:
        assert c.execute('SELECT owner_count FROM plan_import_state').fetchone()[0] == 0
    with pytest.raises(DatabaseError) as exc, runtime.transaction() as c:
        c.execute('DELETE FROM plan_import_state')
    assert exc.value.sqlstate == '42501'


def test_pool_reset_success_failure_rollback_and_cancel(runtime, pg_db):
    with pg_db.connection() as c:
        _preferences(c, 'A'); _preferences(c, 'B')
    for owner in ('A', 'B', None, 'A', None):
        with rls_user_scope(owner), runtime.connection() as c:
            assert [r[0] for r in c.execute('SELECT user_id FROM user_preferences')] == ([] if owner is None else [owner])
            assert c.execute("SELECT NULLIF(current_setting('app.rls_user_id',true),'')").fetchone()[0] == owner
        assert current_rls_user_id.get() is None
    with pytest.raises(ValueError), runtime.user_transaction('A') as c:
        c.execute("UPDATE user_preferences SET timezone='Asia/Shanghai'")
        raise ValueError('rollback')
    with pytest.raises(asyncio.CancelledError), runtime.user_transaction('B') as c:
        raise asyncio.CancelledError()
    with runtime.user_transaction('A') as c:
        assert c.execute('SELECT timezone FROM user_preferences').fetchone()[0] == 'UTC'
    with runtime.connection() as c:
        assert tuple(c.execute("SELECT current_user=session_user, NULLIF(current_setting('app.rls_user_id',true),'') IS NULL").fetchone()) == (True, True)
        assert c.execute('SELECT count(*) FROM user_preferences').fetchone()[0] == 0


def test_run_children_and_guest_capabilities(runtime):
    repo = PostgresRunRepository(runtime)
    checkpoints = PostgresCheckpointStore(repo)
    for owner in ('A', 'B'):
        with rls_user_scope(owner):
            run = repo.create(AgentRunSnapshot(owner, 'request-'+owner, owner, 'chat', 'accepted'))
            repo.update(replace(run, status='running'), 'RUN_STARTED')
            checkpoints.save(owner, owner, 'test', {'completed': True})
    with rls_user_scope('A'), runtime.connection() as c:
        assert {r[0] for r in c.execute('SELECT run_id FROM agent_run_events')} == {'A'}
        assert {r[0] for r in c.execute('SELECT run_id FROM agent_checkpoints')} == {'A'}
    with rls_anonymous_scope('server-private-capability'):
        guest = repo.create(AgentRunSnapshot('guest', 'guest-request', None, 'chat', 'accepted'))
        assert repo.get('guest', None) == guest
        assert len(repo.events('guest', None)) == 1
        assert 'anonymous_owner' not in guest.__dataclass_fields__
        assert 'server-private-capability' not in repr(repo.events('guest', None))
    for scope in (rls_anonymous_scope('other-capability'), rls_user_scope('A'), rls_user_scope(None)):
        with scope, pytest.raises(KeyError):
            repo.get('guest', None)
    with runtime.connection() as c:
        assert c.execute('SELECT count(*) FROM agent_run_events').fetchone()[0] == 0


def test_real_http_account_and_guest_runtime(runtime, monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', runtime.dsn)
    monkeypatch.setenv('DATABASE_ENFORCE_RLS', 'true')
    monkeypatch.setenv('DATABASE_ADMIN_URL', '')
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('LLM_ENABLED', 'false')
    get_settings.cache_clear()
    from backend.tools.data_access import DEFAULT_PROFILE
    (tmp_path / 'user_profile.json').write_text(DEFAULT_PROFILE.model_dump_json(), encoding='utf-8')
    from backend.main import create_app
    from backend.agent import graph
    from backend.agent.planner import plan_route
    class FakeGateway:
        model = 'test-model'
        def plan_route(self, question):
            return plan_route(question)
        def write_answer(self, state):
            return 'Protein supports muscles.'
    monkeypatch.setattr(graph, 'build_model_gateway', lambda: FakeGateway())
    monkeypatch.setattr(graph, 'resolve_user_model_gateway', lambda user_id: FakeGateway())
    from backend.infrastructure.agent_runtime import factory
    factory._runtime = None
    with TestClient(create_app()) as client:
        sessions = []
        for name in ('alpha', 'beta'):
            response = client.post('/auth/register', json={'username':name,'password':'password123','display_name':name})
            assert response.status_code == 200, response.text
            sessions.append(response.json()['data'])
        a, b = sessions
        ah = {'Authorization': 'Bearer '+a['access_token']}
        bh = {'Authorization': 'Bearer '+b['access_token']}
        assert client.post('/auth/login',json={'identifier':'alpha','password':'password123'}).status_code == 200
        response = client.patch('/settings/preferences', headers=ah, json={'language':'zh-CN'})
        assert response.status_code == 200, response.text
        assert client.get('/settings/preferences', headers=bh).json()['data']['language'] == 'en-US'
        assert client.get('/health/ready').status_code == 200
        from backend.api.coach_conversations import get_coach_turn_service, get_coach_admission_service
        from backend.application.ports.coach_answer import CoachTurnAnswer
        from backend.application.use_cases.coach_turns import CoachTurnService
        from backend.infrastructure.repositories.postgres_coach_conversation_repository import PostgresCoachConversationRepository
        class Answer:
            def run(self, request):
                assert current_rls_user_id.get() == a['user']['user_id']
                return CoachTurnAnswer(answer_markdown='Steady.', model='fake')
        service = CoachTurnService(PostgresCoachConversationRepository(runtime), Answer(), lease_id='http-rls')
        client.app.dependency_overrides[get_coach_turn_service] = lambda: service
        client.app.dependency_overrides[get_coach_admission_service] = lambda: service
        try:
            base = '/api/v1/coach'
            response = client.post(base+'/conversations', headers=ah, json={'title':'RLS'})
            assert response.status_code == 200, response.text
            conversation = response.json()['data']['conversation_id']
            response = client.post(base+'/conversations/'+conversation+'/turns', headers={**ah,'Idempotency-Key':'rls'},json={'question':'Protein?', 'action':'chat', 'surface':'today'})
            assert response.status_code == 200, response.text
            turn = response.json()['data']['turn_id']
            service.wait(turn, timeout=10)
            response = client.get(base+'/turns/'+turn+'/stream', headers=ah)
            assert response.status_code == 200 and 'turn_done' in response.text
            assert client.get(base+'/turns/'+turn+'/stream', headers=bh).status_code == 404
        finally:
            service.close()
            client.app.dependency_overrides.clear()
        for headers in (ah, {}, {}):
            response = client.post('/chat', headers=headers, json={'question':'What is protein?'})
            assert response.status_code == 200, response.text
        with rls_user_scope(a['user']['user_id']), runtime.connection() as c:
            assert c.execute('SELECT count(*) FROM agent_runs').fetchone()[0] == 1
        with runtime.connection() as c:
            assert c.execute('SELECT count(*) FROM agent_runs').fetchone()[0] == 0
    assert current_rls_user_id.get() is None


def test_production_coach_executor_binds_owner(runtime):
    from backend.application.ports.coach_answer import CoachTurnAnswer
    from backend.application.use_cases.coach_turns import CoachTurnService
    from backend.infrastructure.repositories.postgres_coach_conversation_repository import PostgresCoachConversationRepository
    now = datetime.now(timezone.utc)
    repository = PostgresCoachConversationRepository(runtime)
    class Answer:
        def run(self, request):
            assert current_rls_user_id.get() == 'A'
            with runtime.connection() as c:
                assert c.execute('SELECT count(*) FROM coach_turns').fetchone()[0] == 1
            return CoachTurnAnswer(answer_markdown='Steady.', model='fake')
    service = CoachTurnService(repository, Answer(), clock=lambda:now, lease_id='test', executor=ThreadPoolExecutor(max_workers=1))
    try:
        with rls_user_scope('A'):
            repository.create_conversation('A',conversation_id='conv',title='Today',created_at=now)
            submission = service.submit('A','conv',idempotency_key='one',question='Protein?',action='chat',surface='today')
        service.wait(submission.turn.turn_id, timeout=10)
        assert service.executor.submit(current_rls_user_id.get).result(timeout=5) is None
        with rls_user_scope('A'):
            assert repository.get_turn('A',submission.turn.turn_id).status == 'succeeded'
        with rls_user_scope('B'):
            with pytest.raises(KeyError):
                repository.get_turn('A',submission.turn.turn_id)
    finally:
        service.close()


def test_meal_child_health_and_receipt_owners(runtime, pg_db):
    with pg_db.connection() as c:
        for owner in ('A', 'B'):
            c.execute("INSERT INTO meals (id,user_id,log_date,name,meal_type,position,entry_method) VALUES (?,?, '2026-01-01','Lunch','lunch',1,'form')", (owner, owner))
            c.execute("INSERT INTO meal_items (id,meal_id,food_name,amount,unit,basis_type,calories,carbs,protein,fat,source) VALUES (?,?,'Food',1,'g','per_100g',1,1,1,1,'legacy_import')", (owner, owner))
            c.execute("INSERT INTO user_health_memories(id,user_id,category,subject,summary,source_type) VALUES (?,?,'allergy','synthetic','synthetic','user')", (owner, owner))
            c.execute("INSERT INTO plan_task_receipts VALUES (?, 'test','key','not-a-parent-task','fp','{}',NOW())", (owner,))
    with rls_user_scope('A'), runtime.connection() as c:
        for table, column in (('meal_items','id'), ('user_health_memories','user_id'), ('plan_task_receipts','user_id')):
            assert [r[0] for r in c.execute(f'SELECT {column} FROM {table}')] == ['A']
    with pytest.raises(DatabaseError) as exc, rls_user_scope('A'), runtime.transaction() as c:
        c.execute("UPDATE meal_items SET meal_id='B' WHERE id='A'")
    assert exc.value.sqlstate == '42501'
    with runtime.connection() as c:
        for table in ('meal_items','user_health_memories','plan_task_receipts'):
            assert c.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


def test_reject_elevated_membership_table_owner_and_admin_set_role(runtime, pg_db):
    name = conninfo_to_dict(runtime.dsn)['user']
    with pg_db.connection() as c:
        c.raw.execute(sql.SQL('GRANT {} TO {}').format(sql.Identifier(conninfo_to_dict(pg_db.dsn)['user']),sql.Identifier(name)))
    try:
        with pytest.raises(DatabaseOperationalError):
            runtime.ping()
    finally:
        with pg_db.connection() as c:
            c.raw.execute(sql.SQL('REVOKE {} FROM {}').format(sql.Identifier(conninfo_to_dict(pg_db.dsn)['user']),sql.Identifier(name)))
    with pg_db.connection() as c:
        c.execute('CREATE TABLE rls_owned_probe (id integer)')
        c.raw.execute(sql.SQL('ALTER TABLE rls_owned_probe OWNER TO {}').format(sql.Identifier(name)))
    try:
        with pytest.raises(DatabaseOperationalError):
            runtime.ping()
    finally:
        with pg_db.connection() as c:
            c.execute('DROP TABLE rls_owned_probe')
    info = conninfo_to_dict(pg_db.dsn)
    info['options'] = '-c role=fitlife_app'
    with pytest.raises(DatabaseOperationalError):
        PostgresDatabase(make_conninfo(**info), enforce_rls=True).ping()
    assert runtime.ping()


def test_snapshot_keeps_isolation_and_scope(runtime):
    with rls_user_scope('A'), runtime.snapshot() as c:
        row = c.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only'),current_setting('app.rls_user_id')").fetchone()
        assert tuple(row) == ('repeatable read','on','A')


def test_all_remaining_child_policies_follow_real_parent(runtime, pg_db):
    with pg_db.connection() as c:
        for owner in ('A','B'):
            c.execute("INSERT INTO training_sessions(id,user_id,log_date,title,entry_method) VALUES (?,?,'2026-01-01','Test','form')",(owner,owner))
            c.execute("INSERT INTO strength_exercises(id,session_id,exercise_name,primary_muscle,position) VALUES (?,?,'Test','Test',1)",(owner,owner))
            c.execute("INSERT INTO strength_sets(id,strength_exercise_id,set_number,reps) VALUES (?,?,1,1)",(owner,owner))
            c.execute("INSERT INTO cardio_items(id,session_id,activity_name,duration_min,position) VALUES (?,?,'Test',1,1)",(owner,owner))
            c.execute("INSERT INTO record_drafts(id,user_id,kind,schema_version,payload_json,version,expires_at) VALUES (?,?,'smart_entry',1,'{}',1,NOW())",(owner,owner))
            c.execute("INSERT INTO entry_interaction_commands VALUES (?, 'key','fp','{}')",(owner,))
            c.execute("INSERT INTO plan_adjustment_sessions(task_id,user_id,version,state,base_plan_id,base_head_revision,constraint_digest,constraints_json,expires_at,created_at,updated_at) VALUES (?,?,1,'collecting','base',1,'digest','{}',NOW(),NOW(),NOW())",(owner,owner))
            c.execute("INSERT INTO plan_task_permissions VALUES (?,'diet',1,0)",(owner,))
            c.execute("INSERT INTO plan_repair_rounds VALUES (?,1,'round','op','[]','reserved',NOW())",(owner,))
            c.execute("INSERT INTO plan_candidate_submissions(task_id,round_index,candidate_id,bundle_digest,dependency_digest,verdict_json,passed,created_at) VALUES (?,0,'candidate','bundle','dependency','{}',1,NOW())",(owner,))
    for owner in ('A','B',None):
        with rls_user_scope(owner), runtime.connection() as c:
            for table,key in (('strength_exercises','id'),('strength_sets','id'),('cardio_items','id'),('entry_interaction_commands','draft_id'),('plan_task_permissions','task_id'),('plan_repair_rounds','task_id'),('plan_candidate_submissions','task_id')):
                assert [r[0] for r in c.execute(f'SELECT {key} FROM {table}')] == ([] if owner is None else [owner])
    for table,key in (('strength_exercises','session_id'),('strength_sets','strength_exercise_id'),('cardio_items','session_id'),('entry_interaction_commands','draft_id'),('plan_task_permissions','task_id'),('plan_repair_rounds','task_id'),('plan_candidate_submissions','task_id')):
        with pytest.raises(DatabaseError), rls_user_scope('A'), runtime.transaction() as c:
            c.execute(f"UPDATE {table} SET {key}='B'")


def test_imported_plan_runtime_can_read_global_maintenance_receipt(runtime, pg_db, tmp_path):
    from backend.infrastructure.repositories.plan_repository_factory import require_imported
    with pg_db.connection() as c:
        c.execute('INSERT INTO plan_import_state VALUES (1,?,NOW(),0,0,0)',(str(tmp_path),))
    settings = get_settings().model_copy(update={'data_dir':tmp_path})
    assert require_imported(settings,runtime)['owner_count'] == 0


def test_bypassrls_role_rejected_on_reused_pool(runtime, pg_db):
    name = conninfo_to_dict(runtime.dsn)['user']
    assert runtime.ping()
    with pg_db.connection() as c:
        c.raw.execute(sql.SQL('ALTER ROLE {} BYPASSRLS').format(sql.Identifier(name)))
    try:
        with pytest.raises(DatabaseOperationalError):
            runtime.ping()
    finally:
        with pg_db.connection() as c:
            c.raw.execute(sql.SQL('ALTER ROLE {} NOBYPASSRLS').format(sql.Identifier(name)))
    assert runtime.ping()


def test_runtime_readiness_never_runs_migrations(runtime, monkeypatch):
    from backend.infrastructure.postgres import runtime as runtime_module
    monkeypatch.setattr(runtime_module, 'RECORDS_MIGRATIONS', (type('PendingMigration', (), {'version':999})(),))
    monkeypatch.setattr(runtime_module, 'run_migrations', lambda *args: pytest.fail('runtime attempted DDL'))
    with pytest.raises(RuntimeError, match='explicit maintenance'):
        runtime_module.ensure_database_ready(runtime)


def test_pool_has_no_identity_or_role_residue(runtime):
    seen = []
    for owner in ('A','B',None):
        with rls_user_scope(owner), runtime.connection() as c:
            seen.append(c.execute('SELECT pg_backend_pid()').fetchone()[0])
        with runtime._pool().connection() as raw:
            row = raw.execute("SELECT NULLIF(current_setting('app.rls_user_id',true),''),NULLIF(current_setting('app.rls_anonymous_id',true),''),current_user=session_user").fetchone()
            assert row == (None, None, True)
    assert len(set(seen)) == 1


def test_low_privilege_runtime_isolated_schema(runtime, make_isolated_pg_db):
    admin = make_isolated_pg_db()
    scoped = PostgresDatabase(runtime.dsn, schema=admin.target_schema, enforce_rls=True, max_size=1)
    with scoped.user_transaction('A') as c:
        _preferences(c,'A')
        assert c.execute('SELECT current_schema()').fetchone()[0] == admin.target_schema
    with scoped.user_transaction('B') as c:
        assert c.execute('SELECT count(*) FROM user_preferences').fetchone()[0] == 0
    with scoped.user_transaction('A') as c:
        assert c.execute('SELECT user_id FROM user_preferences').fetchone()[0] == 'A'
