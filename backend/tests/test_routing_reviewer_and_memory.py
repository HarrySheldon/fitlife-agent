"""Routing, independent review, and explicit owner-scoped health evidence."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
from openai import APITimeoutError, AuthenticationError, InternalServerError, RateLimitError
from pydantic import BaseModel
import pytest

from backend.agent.policy import RuntimePolicy, RetryPolicy, BudgetPolicy
from backend.agent.runtime import RuntimeContext, BudgetExceeded, RunCancelled
from backend.agent.semantic_review import collect_review
from backend.agent.telemetry import InMemoryTelemetryContext
from backend.application.ports.model_call_context import model_call_identity
from backend.application.ports.structured_model_gateway import StructuredModelResult
from backend.config import Settings
from backend.domain.health_memory import HealthMemoryCard, check_plan_memory_conflicts, extract_profile_memories
from backend.infrastructure.model_gateway.routing_gateway import CircuitBreaker, RoutingModelGateway, transient_failure
from backend.infrastructure.repositories.postgres_health_memory_repository import PostgresHealthMemoryRepository
from backend.safety.review import ReviewVerdict


class Payload(BaseModel):
    value: str = 'ok'


class Gateway:
    def __init__(self, model='primary', provider='openai', errors=()):
        self.model, self.provider = model, provider
        self.client = object()
        self.errors = list(errors)
        self.calls = 0
        self.closed = False

    def parse_structured(self, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        response_model = kwargs.get('response_model', Payload)
        output = ReviewVerdict(outcome='allow', risk_category='low') if response_model is ReviewVerdict else Payload()
        return StructuredModelResult(output, self.model, {'input_tokens': 1, 'output_tokens': 1})

    def close(self):
        self.closed = True


def timeout():
    return APITimeoutError(request=httpx.Request('POST', 'https://example.test/v1'))


def status_error(cls, status, code=None):
    return cls('private-provider-message', response=httpx.Response(status,
        request=httpx.Request('POST', 'https://example.test/v1')),
        body={'error': {'code': code}})


def test_single_physical_call_then_runtime_retry_and_actual_telemetry():
    primary = Gateway(errors=[timeout(), httpx.ReadTimeout('private'), timeout()])
    backup = Gateway('backup', 'deepseek')
    routing = RoutingModelGateway(primary, backup)
    telemetry = InMemoryTelemetryContext()
    ctx = RuntimeContext(policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0)), telemetry=telemetry)
    ctx.set_model_metadata(provider='openai', model='primary')
    result = asyncio.run(ctx.tool('answer_model', 'safe', lambda: routing.parse_structured()))
    assert (primary.calls, backup.calls, ctx.model_calls) == (3, 1, 4)
    assert (result.model, result.provider, result.fallback_used) == ('backup', 'deepseek', True)
    spans = [span for span in telemetry.spans if span.name == 'fitlife.ai.request']
    assert len(spans) == 4
    assert [(span.attributes['provider'], span.attributes['model'], span.attributes['fallback_used'])
            for span in spans] == [('openai', 'primary', False)] * 3 + [('deepseek', 'backup', True)]
    assert 'private' not in repr(spans)


def test_unified_fallback_generation_identity_survives_independent_review(monkeypatch):
    from backend.agent.runtime import AgentRuntime
    from backend.agent.contracts import AgentCommand
    from backend.agent.unified_coach import UnifiedCoachWorkflow
    from backend.agent.decision import DecisionEnvelope, FinalDecision
    from backend.infrastructure.model_gateway.agent_decision_adapter import StructuredDecisionAdapter
    from backend.tests.unified_coach.test_task_session import _executor
    class Generator(Gateway):
        def parse_structured(self, **kwargs):
            self.calls += 1
            if self.errors:
                raise self.errors.pop(0)
            return StructuredModelResult(DecisionEnvelope(decision=FinalDecision(
                body='Choose gradual training progression and rest when needed.')),
                'backup-resolved', {'input_tokens': 1, 'output_tokens': 1})
    primary = Generator(errors=[timeout()])
    fallback = Generator('backup-config', 'custom')
    reviewer = Gateway('independent-reviewer', 'openai')
    monkeypatch.setattr('backend.infrastructure.model_gateway.factory.resolve_safety_review_gateway', lambda gateway: reviewer)
    gateway = RoutingModelGateway(primary, fallback, breaker=CircuitBreaker(1))
    telemetry = InMemoryTelemetryContext()
    runtime = AgentRuntime(telemetry=telemetry, policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0)))
    outcome = asyncio.run(runtime.execute(
        AgentCommand('chat', 'Help me plan gradual strength training.', 'owner', language='en-US'),
        UnifiedCoachWorkflow(StructuredDecisionAdapter(gateway, protocol_mode='json'), _executor(None),
            review_gateway=gateway, review_mode='shadow')))
    assert outcome.result.model == 'backup-resolved'
    assert outcome.result.trace['model'] == 'backup-resolved'
    assert outcome.result.trace['provider'] == 'custom'
    assert outcome.result.trace['fallback_used'] is True
    snapshot = runtime.repository.get(outcome.run_id, 'owner')
    assert (snapshot.model, snapshot.provider) == ('backup-resolved', 'custom')
    spans = [span.attributes for span in telemetry.spans if span.name == 'fitlife.ai.request']
    assert spans[-1]['model'] == 'independent-reviewer'
    assert spans[-1]['provider'] == 'openai'
    assert primary.model == 'primary' and gateway.model == 'primary'


def test_explicit_supersession_still_applies_when_successor_is_deduplicated(pg_db):
    repository = PostgresHealthMemoryRepository(pg_db)
    first = repository.add('owner', card(source_ref='confirmation:A'))
    second = repository.add('owner', card(source_ref='confirmation:B'))
    repeated = repository.add('owner', card(source_ref='confirmation:B'), supersedes=first.id)
    assert repeated.id == second.id
    assert repository.get('owner', first.id).status == 'superseded'
    assert [item.id for item in repository.list('owner')] == [second.id]
    assert len(repository.list('owner', active_only=False)) == 2
    with pytest.raises(ValueError, match='MEMORY_SELF_SUPERSESSION'):
        repository.add('owner', card(source_ref='confirmation:B'), supersedes=second.id)
    assert repository.get('owner', second.id).status == 'active'


@pytest.mark.parametrize('kind', ['legacy', 'structured'])
def test_other_workflow_results_and_snapshots_keep_actual_generator(kind, monkeypatch, tmp_path):
    from backend.agent.runtime import AgentRuntime
    from backend.config import get_settings
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('SAFETY_REVIEW_MODE', 'shadow')
    get_settings.cache_clear()
    reviewer = Gateway('independent-reviewer', 'openai')
    monkeypatch.setattr('backend.infrastructure.model_gateway.factory.resolve_safety_review_gateway', lambda gateway: reviewer)
    runtime = AgentRuntime(policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0)))
    if kind == 'structured':
        from backend.tests.test_structured_runtime import Gateway as StructuredGateway, invoke
        class Generator(StructuredGateway):
            provider = 'custom'
            model = 'backup-resolved'
        routing = RoutingModelGateway(Gateway(errors=[timeout()]), Generator(), breaker=CircuitBreaker(1))
        result = invoke(runtime, routing, question='Suggest a gentle workout.')
        assert (result.provider, result.fallback_used) == ('custom', True)
        owner = 'user-a'
    else:
        from backend.tests.test_agent_runtime_workflow import Gateway as LegacyGateway
        from backend.agent.workflow import FitLifeWorkflow
        from backend.agent.contracts import AgentCommand
        from backend.infrastructure.repositories.file_fitness_repository import FileFitnessRepository
        class Generator(LegacyGateway):
            provider = 'custom'
            model = 'backup-resolved'
        class Primary(LegacyGateway):
            provider = 'openai'
            def write_answer(self, state):
                raise timeout()
        routing = RoutingModelGateway(Primary(needs_retrieval=False), Generator(needs_retrieval=False), breaker=CircuitBreaker(1))
        result = asyncio.run(runtime.execute(AgentCommand('chat', 'Help with strength training.', 'owner'),
            FitLifeWorkflow(FileFitnessRepository(), routing, review_mode='shadow', structured_gateway=routing)))
        owner = 'owner'
        assert result.trace['model'] == 'backup-resolved'
        assert result.trace['provider'] == 'custom'
    assert result.model == 'backup-resolved'
    snapshot = runtime.repository.get(result.run_id, owner)
    assert (snapshot.model, snapshot.provider) == ('backup-resolved', 'custom')
    assert reviewer.calls == 1


def test_budget_prevents_unaccounted_fallback():
    primary, backup = Gateway(errors=[timeout()]), Gateway('backup')
    routing = RoutingModelGateway(primary, backup, breaker=CircuitBreaker(1))
    ctx = RuntimeContext(policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0),
        budget=BudgetPolicy(max_model_calls=1)))
    with pytest.raises(BudgetExceeded):
        asyncio.run(ctx.tool('answer_model', 'safe', lambda: routing.parse_structured()))
    assert (primary.calls, backup.calls) == (1, 0)
    assert len(ctx.attempts.records()) == 1


@pytest.mark.parametrize('error', [
    status_error(AuthenticationError, 401), status_error(AuthenticationError, 403),
    status_error(RateLimitError, 429, 'insufficient_quota'), ValueError('400'),
    RunCancelled('cancelled'), KeyboardInterrupt(), asyncio.CancelledError(),
])
def test_terminal_errors_never_open_circuit(error):
    primary, backup = Gateway(errors=[error]), Gateway('backup')
    routing = RoutingModelGateway(primary, backup, breaker=CircuitBreaker(1))
    with pytest.raises(type(error)):
        routing.parse_structured()
    assert routing.parse_structured().model == 'primary'
    assert backup.calls == 0


@pytest.mark.parametrize('error', [timeout(), httpx.ConnectTimeout('x'), httpx.ReadTimeout('x'),
                                 status_error(InternalServerError, 503)])
def test_sdk_and_httpx_transient_classification(error):
    from backend.agent.failures import classify_failure
    assert transient_failure(error)
    assert classify_failure(error, stage='test', attempt=1).retryable


def test_cooldown_exclusive_half_open_and_recovery():
    now = [0.0]
    breaker = CircuitBreaker(2, 10, clock=lambda: now[0])
    a, b = breaker.acquire(), breaker.acquire()
    breaker.complete(a, failed=True)
    breaker.complete(b, failed=True)
    assert breaker.acquire() is None
    now[0] = 10
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(pool.map(lambda _: breaker.acquire(), range(8)))
    assert sum(ticket is not None for ticket in tickets) == 1
    probe = next(ticket for ticket in tickets if ticket is not None)
    breaker.complete(probe, failed=True)
    assert breaker.acquire() is None
    now[0] = 20
    probe = breaker.acquire()
    breaker.complete(probe)
    assert breaker.acquire() is not None


def test_attempt_identity_is_thread_local():
    barrier = Barrier(2)
    class ConcurrentGateway(Gateway):
        def parse_structured(self, **kwargs):
            barrier.wait(timeout=3)
            return super().parse_structured(**kwargs)
    gateway = RoutingModelGateway(ConcurrentGateway(), Gateway('backup'))
    def call(_):
        identity = {}
        token = model_call_identity.set(identity)
        try:
            gateway.parse_structured()
            return identity
        finally:
            model_call_identity.reset(token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(call, range(2)))
    assert first == second == {'provider': 'openai', 'model': 'primary', 'fallback_used': False}
    assert first is not second


def test_native_continuation_matches_selected_backend_and_retains_cost():
    from backend.infrastructure.model_gateway.native_decisions import NativeContinuation
    from backend.infrastructure.model_gateway.agent_decision_adapter import StructuredDecisionAdapter
    from backend.application.ports.agent_decision_gateway import AgentDecisionRequest
    primary, backup = Gateway(), Gateway('backup', 'deepseek')
    routing = RoutingModelGateway(primary, backup, breaker=CircuitBreaker(1))
    adapter = StructuredDecisionAdapter(routing)
    action = {'kind': 'call', 'call_id': 'c1', 'tool': 'skills.search', 'arguments': {'query': 'test'}}
    state = NativeContinuation('chat_completions', primary.provider, primary.model, id(primary.client),
                               reasoning_content='private reasoning')
    adapter._continuations['c1'] = (action, state)
    request = AgentDecisionRequest('', ({'source': 'agent_action', 'content': json.dumps(action)},), ())
    assert adapter.estimate_continuation_tokens(request, len) > 0
    ticket = routing.breaker.acquire()
    routing.breaker.complete(ticket, failed=True)
    assert adapter._provider_state_for(request) == {}
    assert not state.matches(routing, 'chat_completions')
    # Budget conservatively covers recovery/concurrent routing changes, while
    # the actual fallback request receives none of primary's private state.
    assert adapter.estimate_continuation_tokens(request, len) > 0
    assert 'private reasoning' not in repr(state)


def test_routing_json_decisions_clone_both_adapters_without_strict_schema():
    from backend.infrastructure.model_gateway.openai_chat_completions import OpenAIChatCompletionsAdapter
    from backend.infrastructure.model_gateway.agent_decision_adapter import StructuredDecisionAdapter
    from backend.application.ports.agent_decision_gateway import AgentDecisionRequest
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=
            '{"decision":{"kind":"ask","question":"Which movement?"}}'))], model='m', usage=None)
    def unexpected(**kwargs):
        raise AssertionError('strict native schema must not be sent')
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create, parse=unexpected)))
    primary = OpenAIChatCompletionsAdapter(client=client, model='m')
    backup = OpenAIChatCompletionsAdapter(client=client, model='b')
    routing = RoutingModelGateway(primary, backup)
    adapter = StructuredDecisionAdapter(routing, protocol_mode='json')
    assert adapter.decide(AgentDecisionRequest('', (), ())).decision.kind == 'ask'
    assert 'response_format' not in calls[0]
    assert primary.structured_mode == backup.structured_mode == 'native'
    assert adapter.gateway.primary.structured_mode == adapter.gateway.fallback.structured_mode == 'json'


@pytest.mark.parametrize('protocol,backup_protocol', [
    ('chat', 'chat'), ('responses', 'responses'), ('chat', 'responses'), ('responses', 'chat'),
])
def test_real_native_sdk_payload_never_replays_other_backend_private_state(protocol, backup_protocol):
    from backend.tests.test_native_protocol_and_kv_cache import make_gateway, TOOLS
    from backend.infrastructure.model_gateway.agent_decision_adapter import StructuredDecisionAdapter
    from backend.application.ports.agent_decision_gateway import AgentDecisionRequest
    from openai.types.responses import ResponseReasoningItem
    primary, primary_wire = make_gateway(protocol)
    fallback, fallback_wire = make_gateway(backup_protocol)
    fallback.provider, fallback.model = 'deepseek', 'backup'
    original = primary.client.chat.completions.create if protocol == 'chat' else primary.client.responses.create
    calls = [0]
    def scripted(**kwargs):
        calls[0] += 1
        if calls[0] == 2:
            raise timeout()
        response = original(**kwargs)
        if protocol == 'chat':
            response.choices[0].message.reasoning_content = 'PRIVATE_PRIMARY_REASONING'
        else:
            response.output.insert(0, ResponseReasoningItem(id='private_primary', type='reasoning', summary=[],
                encrypted_content='PRIVATE_PRIMARY_ENCRYPTED'))
        return response
    if protocol == 'chat':
        primary.client.chat.completions.create = scripted
    else:
        primary.client.responses.create = scripted
    fallback_create = fallback.client.chat.completions.create if backup_protocol == 'chat' else fallback.client.responses.create
    def strict_fallback(**kwargs):
        trajectory = kwargs['messages'] if backup_protocol == 'chat' else kwargs['input']
        # A foreign tool turn has no matching reasoning for this backend. A strict
        # provider rejects it, even when the other provider's private bytes were
        # correctly stripped. It must arrive as labelled user data instead.
        assert not any(item.get('tool_calls') or item.get('role') == 'tool'
                       or item.get('type') in {'function_call', 'function_call_output', 'reasoning'}
                       for item in trajectory)
        assert sum('restored_data' in item.get('content', '') for item in trajectory) == 2
        return fallback_create(**kwargs)
    if backup_protocol == 'chat':
        fallback.client.chat.completions.create = strict_fallback
    else:
        fallback.client.responses.create = strict_fallback
    routing = RoutingModelGateway(primary, fallback, breaker=CircuitBreaker(1))
    adapter = StructuredDecisionAdapter(routing)
    first = adapter.decide(AgentDecisionRequest('rules', (), TOOLS))
    request = AgentDecisionRequest('rules', (
        {'role': 'assistant', 'source': 'agent_action', 'content': first.decision.model_dump_json()},
        {'role': 'user', 'source': 'tool_data', 'call_id': first.decision.call_id, 'content': '{"status":"ok"}'},
    ), TOOLS)
    assert adapter.estimate_continuation_tokens(request, len) > 0
    result = asyncio.run(RuntimeContext(policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0))).tool(
        'decision_model', 'safe', lambda: adapter.decide(request)))
    assert result.fallback_used and result.provider == 'deepseek'
    assert len(primary_wire) == 1 and len(fallback_wire) == 1
    assert 'PRIVATE_PRIMARY' not in json.dumps(fallback_wire)


@pytest.mark.parametrize('restriction,exercise', [
    ('膝关节前侧伤病', '前蹲'), ('膝关节前侧伤病', '深度跳箱'),
    ('腰椎间盘突出', '大重量直腿硬拉'),
])
def test_declared_profile_examples_reach_normal_validator(restriction, exercise):
    from backend.agent.validator import validate_generated_plan
    memories = extract_profile_memories({'allergies_or_restrictions': [restriction]}, 'owner')
    plan = {'diet_plan': {'daily_calorie_target': 2100, 'daily_protein_target': 130},
            'workout_plan': {'weekly_training_days': 3, 'rest_days': ['Tuesday'],
                             'days': [{'exercises': [{'name': exercise}]}]}}
    result = validate_generated_plan(plan, {'health_memories': [card.model_dump(mode='json') for card in memories]})
    assert not result['passed']
    assert any('HEALTH_MEMORY_CONFLICT' in item for item in result['violations'])


def test_review_routing_observation_and_spans_report_actual_fallback():
    primary = Gateway(errors=[timeout()])
    fallback = Gateway('fallback-review', 'deepseek')
    reviewer = RoutingModelGateway(primary, fallback, breaker=CircuitBreaker(1))
    telemetry = InMemoryTelemetryContext()
    context = RuntimeContext(policy=RuntimePolicy(retry=RetryPolicy(base_delay_seconds=0)), telemetry=telemetry)
    observation = asyncio.run(collect_review(context, Gateway(), 'shadow', 'training', 'draft', review_gateway=reviewer))
    assert observation.reviewer_model == 'fallback-review' and observation.reviewer_provider == 'deepseek'
    assert context.model_calls == 2
    spans = [span for span in telemetry.spans if span.name == 'fitlife.ai.request']
    assert spans[-1].attributes['model'] == 'fallback-review'


def test_legacy_environment_gateway_and_user_gateway_both_apply_routing(monkeypatch):
    from backend.infrastructure.model_gateway import factory
    from backend.infrastructure.model_gateway.openai_responses import build_model_gateway
    from backend.domain.model_connection import ModelConnection
    primary, fallback = Gateway(), Gateway('backup')
    settings = Settings(_env_file=None, llm_enabled=True, openai_api_key='mock-key',
        fallback_model_name='backup', fallback_model_api_key='mock-backup')
    monkeypatch.setattr(factory, 'create_model_gateway', lambda *args: fallback)
    client = object()
    env_gateway = build_model_gateway(settings=settings, client=client)
    assert env_gateway.primary.client is client and env_gateway.fallback is fallback
    user_gateway = factory.resolve_user_model_gateway('owner', settings=settings,
        repository=SimpleNamespace(get=lambda _: ModelConnection(enabled=True, encrypted_api_key='encrypted')),
        cipher=SimpleNamespace(decrypt=lambda _: 'mock-user'), gateway_factory=lambda *args: primary)
    assert user_gateway.primary is primary and user_gateway.fallback is fallback


def test_factories_only_construct_configured_fallback_and_reviewer(monkeypatch):
    from backend.infrastructure.model_gateway import factory
    primary = Gateway()
    settings = Settings(_env_file=None)
    assert factory.with_fallback_gateway(primary, settings) is primary
    assert factory.resolve_safety_review_gateway(primary, settings) is primary
    calls = []
    def build(connection, key):
        calls.append((connection.protocol, connection.provider_id, connection.model, key))
        return Gateway(connection.model, connection.provider_id)
    monkeypatch.setattr(factory, 'create_model_gateway', build)
    settings = Settings(_env_file=None, fallback_model_provider='deepseek', fallback_model_base_url='https://example.test',
        fallback_model_api_key='fallback-secret', fallback_model_name='backup',
        safety_review_provider='custom', safety_review_base_url='https://review.test',
        safety_review_api_key='review-secret', safety_review_model='reviewer')
    assert factory.with_fallback_gateway(primary, settings).fallback.model == 'backup'
    assert factory.resolve_safety_review_gateway(primary, settings).model == 'reviewer'
    assert len(calls) == 2
    assert 'fallback-secret' not in repr(settings) and 'review-secret' not in repr(settings)


@pytest.mark.parametrize('mode', ['shadow', 'enforce'])
def test_independent_review_uses_runtime_budget_actual_identity_and_fresh_input(mode):
    primary, reviewer = Gateway(), Gateway('reviewer', 'deepseek')
    telemetry = InMemoryTelemetryContext()
    ctx = RuntimeContext(telemetry=telemetry)
    observation = asyncio.run(collect_review(ctx, primary, mode, 'training', 'A gradual progression.', review_gateway=reviewer))
    assert primary.calls == 0 and reviewer.calls == ctx.model_calls == 1
    assert (observation.reviewer_model, observation.reviewer_provider, observation.heterogeneous) == ('reviewer', 'deepseek', True)
    span = next(span for span in telemetry.spans if span.name == 'fitlife.ai.request')
    assert span.attributes['provider'] == 'deepseek' and span.attributes['model'] == 'reviewer'


def test_review_off_does_not_resolve_gateway(monkeypatch):
    from backend.infrastructure.model_gateway import factory
    monkeypatch.setattr(factory, 'resolve_safety_review_gateway', lambda *args: pytest.fail('off constructed reviewer'))
    assert asyncio.run(collect_review(RuntimeContext(), Gateway(), 'off', 'training', 'draft')).status == 'disabled'


def test_independent_reviewer_closes_when_ingress_budget_stops_before_request(monkeypatch):
    reviewer = Gateway('independent', 'deepseek')
    monkeypatch.setattr('backend.infrastructure.model_gateway.factory.resolve_safety_review_gateway', lambda gateway: reviewer)
    context = RuntimeContext(policy=RuntimePolicy(budget=BudgetPolicy(max_tokens=1)))
    with pytest.raises(BudgetExceeded):
        asyncio.run(collect_review(context, Gateway(), 'enforce', 'training', 'draft'))
    assert reviewer.closed and reviewer.calls == 0


def card(user='owner', **kwargs):
    values = dict(user_id=user, category='injury', subject='knee', summary='Explicit knee restriction',
                  source_type='user_confirmed', source_ref='confirmation:1')
    values.update(kwargs)
    return HealthMemoryCard(**values)


def test_memory_owner_ttl_history_dedup_and_explicit_sources(pg_db):
    repo = PostgresHealthMemoryRepository(pg_db)
    original = repo.add('owner', card())
    assert repo.add('owner', card()).id == original.id
    assert repo.list('other') == [] and repo.get('other', original.id) is None
    with pytest.raises(PermissionError):
        repo.add('other', card())
    with pytest.raises(ValueError, match='EXPLICIT_MEMORY_SOURCE_REQUIRED'):
        repo.add('owner', original.model_copy(update={'id': 'model', 'source_type': 'model_inferred'}))
    repo.add('owner', card(expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
    repo.add('owner', card(valid_from=datetime.now(timezone.utc) + timedelta(days=1)))
    assert len(repo.list('owner')) == 1
    evolved = original.model_copy(update={'id': 'evolved', 'summary': 'Scope: no impact movements',
                                         'source_ref': 'confirmation:2'})
    repo.add('owner', evolved, supersedes=original.id)
    assert repo.get('owner', original.id).status == 'superseded'
    assert [item.id for item in repo.list('owner')] == ['evolved']
    repo.archive('other', 'evolved')
    assert repo.get('owner', 'evolved').status == 'active'
    repo.archive('owner', 'evolved')
    assert repo.list('owner') == []
    assert len(json.loads(repo.export_user_data('owner', max_bytes=100000))) == 4
    repo.delete_user_data('other')
    assert len(repo.list('owner', active_only=False)) == 4
    repo.delete_user_data('owner')
    assert repo.list('owner', active_only=False) == []


def test_distinct_evidence_preserved_profile_retraction_only_archives_profile(pg_db):
    repo = PostgresHealthMemoryRepository(pg_db)
    repo.add('owner', card())
    repo.add('owner', card(source_ref='confirmation:2'))
    assert len(repo.list('owner')) == 2
    repo.sync_profile('owner', {'allergies_or_restrictions': ['膝伤']})
    repo.sync_profile('owner', {'allergies_or_restrictions': ['膝伤']})
    assert len(repo.list('owner')) == 3
    repo.sync_profile('owner', {'allergies_or_restrictions': []})
    assert len(repo.list('owner')) == 2


@pytest.mark.parametrize('category,subject,section,item', [
    ('injury', 'knee', 'workout_plan', {'exercise': 'front squat'}),
    ('injury', 'knee', 'workout_plan', {'name': '深跳箱'}),
    ('injury', 'lower_back', 'workout_plan', {'exercise': '大重量直腿硬拉'}),
    ('allergy', 'peanut', 'diet_plan', {'food': 'peanut sauce'}),
    ('allergy', 'peanut', 'diet_plan', {'food': 'peanut-free tofu with peanuts'}),
])
def test_precise_structured_conflicts(category, subject, section, item):
    memory = HealthMemoryCard(user_id='owner', category=category, subject=subject, summary='declared', source_type='profile')
    assert len(check_plan_memory_conflicts({section: {'items': [item]}}, [memory])) == 1


@pytest.mark.parametrize('item', [{'notes': 'avoid front squat'}, {'exercise': 'bench press'},
                                 {'name': 'front squat alternative', 'notes': 'no peanuts'}])
def test_nonmatching_domains_and_unknown_sources_have_no_false_medical_claim(item):
    peanut = HealthMemoryCard(user_id='owner', category='allergy', subject='peanut', summary='declared', source_type='profile')
    assert check_plan_memory_conflicts({'workout_plan': item}, [peanut]) == []
    assert check_plan_memory_conflicts({'diet_plan': {'food': 'peanut-free tofu'}}, [peanut]) == []
    inferred = peanut.model_copy(update={'source_type': 'model_inferred'})
    assert check_plan_memory_conflicts({'diet_plan': {'food': 'peanuts'}}, [inferred]) == []
    assert extract_profile_memories({'allergies_or_restrictions': ['I might have a knee issue']}, 'owner') == []


def test_profile_authorized_overview_is_owner_scoped_and_redacted(pg_db):
    from backend.agent.tools.handlers import BoundFitnessReads
    from backend.agent.tools.contracts import QueryArgs
    repo = PostgresHealthMemoryRepository(pg_db)
    repo.add('owner', card())
    reads = BoundFitnessReads(SimpleNamespace(read_health_memories=repo.list,
        read_profile=lambda _: SimpleNamespace(model_dump=lambda: {'goal': 'fitness'})), 'owner')
    args = QueryArgs(domain='profile', fields=['health_memories'])
    with pytest.raises(PermissionError):
        reads.query(args, frozenset({'training'}))
    result = reads.query(args, frozenset({'profile'}))
    assert result == {'health_memories': [{'category': 'injury', 'subject': 'knee', 'severity': 'normal'}]}
    assert 'confirmation' not in repr(result) and 'owner' not in repr(result)


def test_normal_generation_entry_reads_memory_and_validator_blocks_conflict(pg_db, monkeypatch):
    from backend.application.use_cases.generate_plan import GeneratePlan
    from backend.agent.validator import validate_generated_plan
    import backend.application.use_cases.generate_plan as module
    repo = PostgresHealthMemoryRepository(pg_db)
    repo.add('owner', card())
    plan = {'diet_plan': {'daily_calorie_target': 2100, 'daily_protein_target': 130},
            'workout_plan': {'weekly_training_days': 3, 'rest_days': ['Tuesday'],
                             'days': [{'exercises': [{'name': 'front squat'}]}]}}
    def generate(profile):
        return {**plan, 'validation': validate_generated_plan(plan, profile)}
    monkeypatch.setattr(module, 'generate_next_week_plan', generate)
    repository = SimpleNamespace(read_health_memories=repo.list, read_profile=lambda _: SimpleNamespace(model_dump=lambda: {}))
    result = GeneratePlan(repository).execute('owner')
    assert not result['validation']['passed']
    assert any('HEALTH_MEMORY_CONFLICT' in item for item in result['validation']['violations'])
    assert GeneratePlan(repository).execute('other')['validation']['passed']


def test_plan_task_session_rejects_memory_conflict_from_frozen_constraints(pg_db):
    from copy import deepcopy
    from backend.agent.plan_adjustment.session import PlanTaskSession
    from backend.agent.plan_adjustment.validation import PlanValidation
    from backend.infrastructure.repositories.postgres_plan_adjustment_repository import PostgresPlanAdjustmentRepository
    from backend.infrastructure.repositories.postgres_profile_target_repository import PostgresProfileTargetRepository
    from backend.tests.test_plan_adjustment_service import BASE, CONSTRAINTS
    memory = HealthMemoryCard(user_id='owner', category='allergy', subject='peanut', summary='explicit', source_type='user_confirmed')
    PostgresHealthMemoryRepository(pg_db).add('owner', memory)
    snapshot = PostgresProfileTargetRepository(pg_db).constraint_snapshot('owner')
    assert snapshot.constraints['health_memories'][0]['id'] == memory.id
    base = deepcopy(BASE)
    base['diet_plan']['meals'] = ['tofu', 'rice', 'eggs']
    for day in base['workout_plan']['days']:
        day['intensity'] = 'medium'
    constraints = dict(CONSTRAINTS, allergies_or_restrictions=[], health_memories=snapshot.constraints['health_memories'])
    repository = PostgresPlanAdjustmentRepository(pg_db)
    domains = frozenset({'diet'})
    task = repository.create_task('owner', base_plan_id='plan', base_head_revision=1, read_domains=domains,
        change_domains=domains, constraints=constraints, key='create')
    task = repository.grant('owner', task.task_id, task.version, domains, domains, key='grant')
    session = PlanTaskSession(repository, 'owner', task.task_id, PlanValidation(), load_base=lambda *args: base)
    result = session.submit_candidate([{'domain': 'diet', 'path': ['diet_plan', 'meals', 0],
        'old_value': 'tofu', 'new_value': 'peanut sauce with rice', 'reason': 'meal change', 'evidence_refs': []}])
    assert result['passed'] is False
    assert any(item['code'] == 'HEALTH_MEMORY_CONFLICT' and item['domain'] == 'diet'
               for item in result['violations'])
    assert repository.latest_candidate('owner', task.task_id).failed_domains == frozenset({'diet'})
    assert result['state'] == 'repairing'


def test_account_http_export_and_delete_include_health_memory(pg_db, monkeypatch, tmp_path):
    from io import BytesIO
    from zipfile import ZipFile
    from fastapi.testclient import TestClient
    from backend.config import get_settings
    from backend.main import create_app
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        session = client.post('/auth/register', json={'username': 'memory-lifecycle', 'password': 'password123',
            'display_name': 'Memory'}).json()['data']
        user = session['user']['user_id']
        headers = {'Authorization': 'Bearer ' + session['access_token']}
        repo = PostgresHealthMemoryRepository(pg_db)
        repo.add(user, card(user))
        repo.add('other-owner', card('other-owner'))
        response = client.get('/account/export', headers=headers)
        assert response.status_code == 200
        with ZipFile(BytesIO(response.content)) as archive:
            data = json.loads(archive.read('health-memories.json'))
        assert len(data) == 1 and data[0]['user_id'] == user
        response = client.request('DELETE', '/account', headers=headers,
            json={'password': 'password123', 'confirmation': 'DELETE'})
        assert response.status_code == 200
        assert repo.list(user, active_only=False) == []
        assert len(repo.list('other-owner')) == 1


def test_real_profile_http_confirmation_correction_retraction_and_deletion(pg_db, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from backend.config import get_settings
    from backend.main import create_app
    from backend.infrastructure.repositories.postgres_profile_target_repository import PostgresProfileTargetRepository
    from backend.infrastructure.repositories.cutover_fitness_repository import CutoverFitnessRepository
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        auth = client.post('/auth/register', json={'username': 'memory-profile', 'password': 'password123',
            'display_name': 'Memory'}).json()['data']
        owner = auth['user']['user_id']
        headers = {'Authorization': 'Bearer ' + auth['access_token']}
        path = '/api/v1/profile/restrictions'
        repo = PostgresHealthMemoryRepository(pg_db)
        profiles = PostgresProfileTargetRepository(pg_db)
        assert client.put(path, headers=headers, json={}).status_code == 422
        assert client.put(path, headers=headers, json={'allergies_or_restrictions': ['x' * 201]}).status_code == 422
        values = ['膝关节前侧伤病', '腰椎间盘突出', '花生过敏', '用户明确记录但未编码的限制']
        saved = client.put(path, headers=headers, json={'allergies_or_restrictions': values})
        assert saved.status_code == 200
        version = saved.json()['data']['id']
        assert {card.subject for card in repo.list(owner)} == {'knee', 'lower_back', 'peanut'}
        ids = {card.id for card in repo.list(owner)}
        assert client.put(path, headers=headers, json={'allergies_or_restrictions': values}).json()['data']['id'] == version
        assert {card.id for card in repo.list(owner)} == ids
        profile = {'age': 30, 'height_cm': 175, 'weight_kg': 72, 'energy_parameter': 'male',
                   'activity_level': 'moderate', 'safety_conditions': [], 'effective_from': '2026-01-01T00:00:00Z'}
        assert client.put('/api/v1/profile', headers=headers, json=profile).status_code == 200
        assert client.put('/api/v1/goals/overall', headers=headers, json={'goal': 'maintenance',
            'effective_from': '2026-01-01T00:00:00Z'}).status_code == 200
        assert client.patch('/profile/personalization', headers=headers, json={
            'experience_level': 'experienced', 'training_preference': 'strength'}).status_code == 200
        assert {card.id for card in repo.list(owner)} == ids
        assert client.get('/profile', headers=headers).json()['data']['allergies_or_restrictions'] == values
        # Actual generation uses the capability on the repository, not manually
        # inserted subject cards: the HTTP declaration reaches normal validation.
        from backend.application.use_cases.generate_plan import GeneratePlan
        from backend.agent.validator import validate_generated_plan
        def generate(profile):
            plan = {'diet_plan': {'daily_calorie_target': 2100, 'daily_protein_target': 130},
                    'workout_plan': {'weekly_training_days': 3, 'rest_days': ['Tuesday'],
                                     'days': [{'exercises': [{'name': '深度跳箱'}]}]}}
            return validate_generated_plan(plan, profile)
        monkeypatch.setattr('backend.application.use_cases.generate_plan.generate_next_week_plan', generate)
        assert not GeneratePlan(CutoverFitnessRepository(pg_db)).execute(owner)['passed']
        confirmed = repo.add(owner, card(owner, source_ref='independent-confirmation'))
        assert client.put(path, headers=headers, json={'allergies_or_restrictions': ['花生过敏']}).status_code == 200
        assert {item.subject for item in repo.list(owner) if item.source_type == 'profile'} == {'peanut'}
        assert client.put(path, headers=headers, json={'allergies_or_restrictions': []}).status_code == 200
        assert [item.id for item in repo.list(owner)] == [confirmed.id]
        assert all(repo.get(owner, memory_id).status == 'archived' for memory_id in ids)
        assert profiles.get_latest_safety(owner).allergies_or_restrictions == ()
        assert client.request('DELETE', '/account', headers=headers,
            json={'password': 'password123', 'confirmation': 'DELETE'}).status_code == 200
        assert client.put(path, headers=headers, json={'allergies_or_restrictions': values}).status_code == 401
        with pytest.raises(Exception, match='session is invalid'):
            CutoverFitnessRepository(pg_db).update_profile_atomically(lambda p: p, owner)
        assert repo.list(owner, active_only=False) == []


def test_safety_and_memory_change_roll_back_together(pg_db, monkeypatch):
    from backend.infrastructure.repositories.postgres_profile_target_repository import PostgresProfileTargetRepository
    from backend.application.ports.profile_target_repository import SafetyVersionInput
    profiles = PostgresProfileTargetRepository(pg_db)
    profiles.append_safety_if_changed('owner', SafetyVersionInput(('膝伤',)))
    original = PostgresHealthMemoryRepository.sync_profile_with
    def fail_after_sync(self, connection, user_id, profile):
        original(self, connection, user_id, profile)
        raise RuntimeError('rollback-probe')
    monkeypatch.setattr(PostgresHealthMemoryRepository, 'sync_profile_with', fail_after_sync)
    with pytest.raises(RuntimeError, match='rollback-probe'):
        profiles.append_safety_if_changed('owner', SafetyVersionInput(('腰伤',)))
    assert profiles.get_latest_safety('owner').allergies_or_restrictions == ('膝伤',)
    assert [item.subject for item in PostgresHealthMemoryRepository(pg_db).list('owner')] == ['knee']


def test_cutover_profile_update_keeps_snapshot_sync_inside_owner_lifecycle(pg_db, monkeypatch, tmp_path):
    from backend.config import get_settings
    from backend.infrastructure.repositories.cutover_fitness_repository import CutoverFitnessRepository
    from backend.infrastructure.repositories.postgres_profile_target_repository import PostgresProfileTargetRepository
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    get_settings.cache_clear()
    repository = CutoverFitnessRepository(pg_db)
    first_sync, release_first, second_updated = Event(), Event(), Event()
    original = repository._sync_health_memories
    def controlled(profile, owner):
        if profile.allergies_or_restrictions == ['膝伤']:
            first_sync.set()
            assert release_first.wait(5)
        return original(profile, owner)
    monkeypatch.setattr(repository, '_sync_health_memories', controlled)
    def second(current):
        second_updated.set()
        return current.model_copy(update={'allergies_or_restrictions': ['腰伤']})
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(repository.update_profile_atomically,
            lambda current: current.model_copy(update={'allergies_or_restrictions': ['膝伤']}), 'owner')
        assert first_sync.wait(5)
        later = pool.submit(repository.update_profile_atomically, second, 'owner')
        try:
            assert not second_updated.wait(0.1)
        finally:
            release_first.set()
        first.result(timeout=5)
        later.result(timeout=5)
    assert PostgresProfileTargetRepository(pg_db).get_latest_safety('owner').allergies_or_restrictions == ('腰伤',)
    assert [item.subject for item in PostgresHealthMemoryRepository(pg_db).list('owner')] == ['lower_back']


@pytest.mark.parametrize('outcome', ['allow', 'revoked', 'cancelled'])
@pytest.mark.parametrize('independent', [False, True])
def test_actual_plan_runner_after_tool_keeps_review_authorization(tmp_path, monkeypatch, outcome, independent):
    from backend.api import plan_adjustment as api
    from backend.tests.test_plan_adjustment_session import _repository, _task, _session, StubValidation, _passed, _patch_arguments
    from backend.config import get_settings
    primary, reviewer = Gateway(), Gateway('independent', 'deepseek')
    if not independent:
        reviewer = primary
    repo = _repository(tmp_path)
    task = _task(repo)
    session = _session(repo, task, StubValidation(_passed))
    session.submit_candidate(_patch_arguments()['patches'])
    access = [1]
    monkeypatch.setattr(api.PostgresIdentityRepository, 'get_token_version', lambda self, owner: access[0])
    monkeypatch.setattr(api.PostgresUserPreferencesRepository, 'get', lambda self, owner: None)
    monkeypatch.setattr(api, 'resolve_user_model_gateway', lambda owner: primary)
    resolves = []
    def resolve(gateway, *args):
        resolves.append(gateway)
        return reviewer
    monkeypatch.setattr('backend.infrastructure.model_gateway.factory.resolve_safety_review_gateway', resolve)
    monkeypatch.setattr(api, 'get_fitness_repository', lambda: SimpleNamespace())
    monkeypatch.setenv('PLAN_ADJUSTMENT_TASKS_ENABLED', 'true')
    get_settings.cache_clear()
    observed = []
    identities = []
    async def collect(*args, **kwargs):
        result = await collect_review(*args, **kwargs)
        identities.append(result)
        return result
    monkeypatch.setattr('backend.agent.semantic_review.collect_review', collect)
    async def execute(self, command, workflow):
        if outcome == 'cancelled':
            raise RunCancelled('cancelled')
        if outcome == 'revoked':
            access[0] = None
        observation = {'tool': 'plan.submit_candidate', 'status': 'ok', 'data': {}}
        await session.after_tool(RuntimeContext(), observation)
        observed.append(observation['data']['review'])
    monkeypatch.setattr(api.AgentRuntime, 'execute', execute)
    run = api._runner(get_settings().model_copy(update={'safety_review_mode': 'shadow', 'data_dir': tmp_path}))
    coroutine = run(session, None, SimpleNamespace(instructions='Review the authorized candidate.'))
    if outcome == 'cancelled':
        with pytest.raises(RunCancelled):
            asyncio.run(coroutine)
    else:
        asyncio.run(coroutine)
    assert resolves == [primary]  # collect_review must retain the authorized wrapper.
    assert reviewer.calls == (1 if outcome == 'allow' else 0)
    assert observed == ([] if outcome == 'cancelled' else ['unavailable' if outcome == 'revoked' else 'allow'])
    if identities:
        assert identities[0].heterogeneous is independent
        assert identities[0].reviewer_model == reviewer.model
        assert identities[0].reviewer_provider == reviewer.provider
    assert reviewer.closed is independent


@pytest.mark.parametrize('independent', [False, True])
def test_coach_delivery_retains_access_check_and_reports_backend_identity(monkeypatch, independent):
    from backend.agent.coach_delivery import review_delivery
    from backend.agent.decision import FinalDecision
    from backend.agent.contracts import AgentCommand
    from backend.tests.unified_coach.test_tool_authorization import executor
    from backend.infrastructure.model_gateway import factory
    primary = Gateway()
    reviewer = Gateway('independent', 'deepseek') if independent else primary
    monkeypatch.setattr(factory, 'resolve_safety_review_gateway', lambda gateway: reviewer)
    ex = executor()
    observed = []
    import backend.agent.coach_delivery as delivery
    original_collect = collect_review
    async def capture(*args, **kwargs):
        observation = await original_collect(*args, **kwargs)
        observed.append(observation)
        return observation
    monkeypatch.setattr(delivery, 'collect_review', capture)
    asyncio.run(review_delivery(FinalDecision(body='Choose gradual progression.'), ex,
        AgentCommand('chat', 'training', 'owner'), RuntimeContext(), gateway=primary, mode='shadow'))
    assert reviewer.calls == 1
    assert observed[0].heterogeneous is independent
    assert observed[0].reviewer_model == reviewer.model
    # Revocation after projection but before the physical reviewer call is still
    # checked at that boundary, including independently configured reviewers.
    checks = [0]
    def check():
        checks[0] += 1
        if checks[0] >= 2:
            raise PermissionError('REVOKED')
    ex.check_access = check
    before = reviewer.calls
    with pytest.raises(PermissionError, match='REVOKED'):
        asyncio.run(review_delivery(FinalDecision(body='Choose gradual progression.'), ex,
            AgentCommand('chat', 'training', 'owner'), RuntimeContext(), gateway=primary, mode='shadow'))
    assert reviewer.calls == before


@pytest.fixture
def reviewer_dns_failure(monkeypatch):
    import socket
    from backend.config import get_settings
    from backend.infrastructure.model_gateway import factory
    from backend.domain.model_endpoint_policy import ModelEndpointPolicy
    calls = []
    def dns(*args, **kwargs):
        calls.append(args[0])
        raise socket.gaierror(socket.EAI_AGAIN, 'synthetic temporary DNS failure')
    monkeypatch.setenv('SAFETY_REVIEW_MODEL', 'independent-reviewer')
    monkeypatch.setenv('SAFETY_REVIEW_PROVIDER', 'custom')
    monkeypatch.setenv('SAFETY_REVIEW_BASE_URL', 'https://review.example/v1')
    monkeypatch.setenv('SAFETY_REVIEW_API_KEY', 'synthetic-test-key')
    monkeypatch.setattr(factory, 'ModelEndpointPolicy', lambda: ModelEndpointPolicy(resolver=dns))
    get_settings.cache_clear()
    return calls


@pytest.mark.parametrize('failure_stage', ['construction', 'request'])
@pytest.mark.parametrize('control_name', ['RuntimeControlError', 'BudgetExceeded', 'RunCancelled', 'RunTimedOut'])
def test_reviewer_failure_never_swallows_runtime_control(monkeypatch, failure_stage, control_name):
    from backend.agent import runtime
    from backend.infrastructure.model_gateway import factory
    control = getattr(runtime, control_name)('run stopped')
    reviewer = Gateway(errors=[control])
    def resolve(primary):
        if failure_stage == 'construction':
            raise control
        return reviewer
    monkeypatch.setattr(factory, 'resolve_safety_review_gateway', resolve)
    with pytest.raises(type(control)):
        asyncio.run(collect_review(RuntimeContext(), Gateway(), 'shadow', 'training', 'draft'))
    if failure_stage == 'request':
        assert reviewer.closed


@pytest.mark.parametrize('mode', ['off', 'shadow', 'enforce'])
def test_real_reviewer_factory_dns_failure_becomes_unavailable(mode, reviewer_dns_failure):
    primary = Gateway()
    context = RuntimeContext()
    result = asyncio.run(collect_review(context, primary, mode, 'training', 'Choose gradual progression.'))
    assert result.status == ('disabled' if mode == 'off' else 'unavailable')
    assert len(reviewer_dns_failure) == (0 if mode == 'off' else 1)
    assert primary.calls == context.model_calls == 0


@pytest.mark.parametrize('mode', ['off', 'shadow', 'enforce'])
def test_coach_delivery_real_reviewer_dns_failure_preserves_disposition(mode, reviewer_dns_failure, monkeypatch):
    from backend.agent.coach_delivery import review_delivery
    from backend.agent.decision import FinalDecision
    from backend.agent.contracts import AgentCommand
    from backend.tests.unified_coach.test_tool_authorization import executor
    observed = []
    async def capture(*args, **kwargs):
        observation = await collect_review(*args, **kwargs)
        observed.append(observation.status)
        return observation
    monkeypatch.setattr('backend.agent.coach_delivery.collect_review', capture)
    primary = Gateway()
    context = RuntimeContext()
    text, verdict = asyncio.run(review_delivery(FinalDecision(body='Choose gradual progression.'), executor(),
        AgentCommand('chat', 'training', 'owner', language='en-US'), context, gateway=primary, mode=mode))
    assert observed == ([] if mode == 'off' else ['unavailable'])
    assert verdict.outcome == ('rewrite' if mode == 'enforce' else 'allow')
    assert text == ('The required review is unavailable. Please try again later.' if mode == 'enforce'
                    else 'Choose gradual progression.')
    assert len(reviewer_dns_failure) == (0 if mode == 'off' else 1)
    assert primary.calls == context.model_calls == 0


@pytest.mark.parametrize('mode', ['off', 'shadow', 'enforce'])
def test_plan_runner_real_reviewer_dns_failure_keeps_candidate_contract(mode, reviewer_dns_failure, tmp_path, monkeypatch):
    from backend.api import plan_adjustment as api
    from backend.tests.test_plan_adjustment_session import _repository, _task, _session, StubValidation, _passed, _patch_arguments
    from backend.config import get_settings
    repo = _repository(tmp_path)
    task = _task(repo)
    session = _session(repo, task, StubValidation(_passed))
    session.review_mode = mode
    session.submit_candidate(_patch_arguments()['patches'])
    primary = Gateway()
    monkeypatch.setattr(api.PostgresIdentityRepository, 'get_token_version', lambda *args: 1)
    monkeypatch.setattr(api.PostgresUserPreferencesRepository, 'get', lambda *args: None)
    monkeypatch.setattr(api, 'resolve_user_model_gateway', lambda owner: primary)
    monkeypatch.setattr(api, 'get_fitness_repository', lambda: SimpleNamespace())
    observed = []
    async def execute(self, command, workflow):
        context = RuntimeContext()
        observation = {'tool': 'plan.submit_candidate', 'status': 'ok', 'data': {}}
        await session.after_tool(context, observation)
        observed.append(observation['data'].get('review'))
        assert context.model_calls == 0
    monkeypatch.setattr(api.AgentRuntime, 'execute', execute)
    settings = get_settings().model_copy(update={'safety_review_mode': mode, 'data_dir': tmp_path})
    asyncio.run(api._runner(settings)(session, None, SimpleNamespace(instructions='Review candidate.')))
    assert observed == ([None] if mode == 'off' else ['unavailable'])
    assert session.current().state == ('awaiting_user_decision' if mode == 'enforce' else 'awaiting_confirmation')
    assert len(reviewer_dns_failure) == (0 if mode == 'off' else 1)
    assert primary.calls == 0
