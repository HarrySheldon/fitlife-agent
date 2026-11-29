"""Integration coverage uses real Redis DB15 and a fresh namespace per test."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import time
from uuid import uuid4

import pytest
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from redis.exceptions import ConnectionError as RedisConnectionError

from backend.config import Settings
from backend.configuration.models import RateLimitPolicy, RuntimePolicy
from backend.domain.task_dependencies import DependencyKey
from backend.infrastructure.agent_runtime import factory
from backend.infrastructure.agent_runtime.rate_limiter import ProcessRateLimiter, RateLimitExceeded
from backend.infrastructure.agent_runtime.redis_rate_limiter import RedisRateLimiter, RateLimiterUnavailable
from backend.infrastructure.agent_runtime.redis_task_cache import RedisTaskResultCache, TaskCacheUnavailable
from backend.infrastructure.agent_runtime.task_cache import TaskResultCache


@pytest.fixture
def shared():
    url = os.environ.get("FITLIFE_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set FITLIFE_TEST_REDIS_URL to the isolated Redis test database")
    first = Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    second = Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    assert first.connection_pool.connection_kwargs.get("db") == 15
    assert first.ping()
    namespace = "test_" + uuid4().hex
    yield first, second, namespace
    # Remove only the exact randomly generated namespace, never whole databases.
    for key in first.scan_iter(match=namespace + ":*"):
        first.delete(key)
    first.close()
    second.close()


def key(scope="owner:alice", **kwargs):
    return replace(DependencyKey(scope, "dish:1", "r1", "c1", "catalog1", "processor1"), **kwargs)


def cache_pair(shared, **kwargs):
    a, b, namespace = shared
    return (RedisTaskResultCache(a, namespace=namespace, **kwargs),
            RedisTaskResultCache(b, namespace=namespace, **kwargs))


def test_shared_cache_copies_and_all_dependency_versions(shared):
    a, b = cache_pair(shared)
    original = {"value": [1, True, None, "中文", 1.5]}
    a.put(key(), original)
    original["value"].append("mutated")
    result = b.get(key(), authorize=lambda: None)
    assert len(result["value"]) == 5
    result["value"].clear()
    assert a.get(key(), authorize=lambda: None)["value"]
    for field in ("resource_id", "resource_revision", "constraints_revision", "catalog_revision", "processor_revision"):
        assert b.get(key(**{field: "other"}), authorize=lambda: None) is None
    assert b.get(key("owner:bob"), authorize=lambda: None) is None
    assert a._key(key()).startswith(shared[2] + ":task_cache:owner:alice:")


def test_auth_and_invalid_keys_do_zero_io():
    class NoIO:
        def eval(self, *args):
            pytest.fail("authorization and validation must precede Redis IO")
    cache = RedisTaskResultCache(NoIO())
    def denied():
        raise PermissionError("denied")
    with pytest.raises(PermissionError):
        cache.get(key(), authorize=denied)
    with pytest.raises(PermissionError):
        cache.get(None, authorize=denied)
    for invalid in (None, "untyped", key(resource_revision="")):
        with pytest.raises(ValueError):
            cache.get(invalid, authorize=lambda: None)
        with pytest.raises(ValueError):
            cache.put(invalid, {})
    with pytest.raises(ValueError):
        cache.put(key(), None)


def test_ttl_capacity_indexes_and_scope_isolation(shared):
    a, b = cache_pair(shared, max_entries=2, ttl_seconds=.08)
    a.put(key(), {"a": 1})
    a.put(key("owner:bob"), {})
    a.put(key("task:alice.one"), {})
    assert len(b) == 2
    assert shared[0].zcard(a.index) == 2
    assert b.invalidate_scope("owner:bob") in (0, 1)
    assert key("task:alice.one") in b
    for scope in ("*", "owner:*", "owner:alice:", "owner:alice[*]"):
        with pytest.raises(ValueError):
            b.invalidate_scope(scope)
    assert b.invalidate_scope("owner:alice") == 0
    time.sleep(.1)
    assert b.get(key("task:alice.one"), authorize=lambda: None) is None
    assert len(a) == 0
    assert shared[0].zcard(a.index) == 0
    assert not list(shared[0].scan_iter(match=a.prefix + "*"))


def test_cache_remember_invalidate_clear_and_serialization(shared):
    a, b = cache_pair(shared)
    assert a.remember(key(), lambda: {"ok": []}, authorize=lambda: None) == {"ok": []}
    assert b.invalidate(key())
    assert not a.invalidate(key())
    assert a.remember(key(), lambda: None, authorize=lambda: None) is None
    for value in (object(), (1, 2), {1: "key"}, {"bad": float("nan")}, {"bad": {1}}):
        with pytest.raises(ValueError):
            a.put(key(), value)
    a.put(key(), {})
    a.put(key("owner:bob"), [])
    b.clear()
    assert len(a) == 0
    assert shared[0].exists(a.index) == 0


def test_cache_operations_are_atomic_across_clients(shared):
    a, b = cache_pair(shared, max_entries=8)
    def operation(index):
        cache = (a, b)[index % 2]
        k = key(resource_id=f"dish:{index}")
        cache.put(k, {"index": index})
        if index % 3 == 0:
            cache.invalidate_scope(k.scope)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(operation, range(64)))
    assert len(a) <= 8
    assert shared[0].zcard(a.index) == len(a)
    assert len(list(shared[0].scan_iter(match=a.prefix + "*"))) == len(a)


def test_real_lua_concurrent_admission_and_idempotent_release(shared):
    a, b, ns = shared
    limiters = [RedisRateLimiter(a, namespace=ns), RedisRateLimiter(b, namespace=ns)]
    policy = RateLimitPolicy(requests_per_minute=100, concurrent_runs=3)
    def attempt(index):
        try:
            return limiters[index % 2].acquire("alice", policy)
        except RateLimitExceeded:
            return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        leases = [lease for lease in pool.map(attempt, range(20)) if lease]
    assert len(leases) == 3
    leases[0].release()
    leases[0].release()
    new = limiters[1].acquire("alice", policy)
    with pytest.raises(RateLimitExceeded):
        limiters[0].acquire("alice", policy)
    for lease in leases + [new]:
        lease.release()


def test_window_uses_server_time_unique_ids_and_anonymous_isolation(shared):
    a, b, ns = shared
    first, second = RedisRateLimiter(a, namespace=ns), RedisRateLimiter(b, namespace=ns)
    policy = RateLimitPolicy(requests_per_minute=2, anonymous_requests_per_minute=1)
    first.acquire(None, policy).release()
    with pytest.raises(RateLimitExceeded):
        second.acquire("", policy)
    second.acquire("anonymous", policy).release()
    first.acquire("anonymous", policy).release()
    with pytest.raises(RateLimitExceeded) as failure:
        second.acquire("anonymous", policy)
    assert 59000 <= failure.value.retry_after_ms <= 60000
    # Move only this namespace's request scores beyond the real 60s window.
    seconds, micros = a.time()
    for index in a.scan_iter(match=ns + ":*:requests"):
        for member in a.zrange(index, 0, -1):
            a.zadd(index, {member: seconds * 1000 + micros / 1000 - 60001})
    second.acquire("anonymous", policy).release()
    # concurrent=False checks the request window while bypassing active leases.
    first.acquire("other", policy)
    first.acquire("other", policy, concurrent=False).release()


def test_lease_expiry_and_default_covers_frozen_runtime_bound(shared):
    a, b, ns = shared
    assert RedisRateLimiter(a).lease_seconds > RuntimePolicy.model_fields["deadline_seconds"].metadata[-1].le
    first = RedisRateLimiter(a, namespace=ns, lease_seconds=.06)
    second = RedisRateLimiter(b, namespace=ns, lease_seconds=.06)
    policy = RateLimitPolicy(concurrent_runs=1)
    old = first.acquire("alice", policy)
    with pytest.raises(RateLimitExceeded):
        second.acquire("alice", policy)
    time.sleep(.08)
    fresh = second.acquire("alice", policy)
    old.release()
    with pytest.raises(RateLimitExceeded):
        first.acquire("alice", policy)
    fresh.release()


def test_unavailable_runtime_and_real_http_boundary(shared):
    from backend.agent.contracts import AgentCommand
    from backend.agent.runtime import AgentRuntime
    from backend.main import create_app
    from fastapi.testclient import TestClient
    # A real closed loopback port, no mocked Redis server or fallback.
    client = Redis(host="127.0.0.1", port=16378, socket_connect_timeout=.05, socket_timeout=.05, retry=Retry(NoBackoff(), 0))
    runtime = AgentRuntime(limiter=RedisRateLimiter(client))
    class NeverWorkflow:
        async def execute(self, *args):
            pytest.fail("unavailable admission must not execute business work")
    with pytest.raises(RateLimiterUnavailable) as failure:
        asyncio.run(runtime.execute(AgentCommand("chat", "hello", "alice"), NeverWorkflow()))
    snapshot = asyncio.run(runtime.get_status(failure.value.run_id, "alice"))
    assert snapshot.public_error_code == "AGENT_ADMISSION_UNAVAILABLE"
    app = create_app()
    @app.get("/_test/redis-admission")
    def admission():
        RedisRateLimiter(client).acquire("alice", RateLimitPolicy())
    response = TestClient(app).get("/_test/redis-admission", headers={"accept-language": "zh-CN"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AGENT_ADMISSION_UNAVAILABLE"
    assert "16378" not in response.text
    assert "暂不可用" in response.json()["error"]["message"]
    with pytest.raises(TaskCacheUnavailable):
        RedisTaskResultCache(client).get(key(), authorize=lambda: None)
    client.close()


@pytest.mark.parametrize("business_failure", [False, True])
def test_release_outage_preserves_business_result_or_exception(shared, monkeypatch, business_failure):
    from backend.agent.contracts import AgentCommand, AgentResult
    from backend.agent.runtime import AgentRuntime
    a, _, ns = shared
    runtime = AgentRuntime(limiter=RedisRateLimiter(a, namespace=ns))
    class Workflow:
        async def execute(self, command, context):
            def unavailable(*args):
                raise RedisConnectionError("private credential must not escape")
            monkeypatch.setattr(a, "zrem", unavailable)
            if business_failure:
                raise ValueError("business failure")
            return AgentResult("ok", "knowledge_qa", {}, {}, (), "mock")
    if business_failure:
        with pytest.raises(ValueError, match="business failure"):
            asyncio.run(runtime.execute(AgentCommand("chat", "hello", "alice"), Workflow()))
    else:
        assert asyncio.run(runtime.execute(AgentCommand("chat", "hello", "alice"), Workflow())).status == "succeeded"


def test_backend_factories_and_runtime_settings_switch(shared, monkeypatch):
    a, b, ns = shared
    memory = Settings(_env_file=None, redis_url=None)
    def forbidden(*args):
        pytest.fail("memory backend must not construct a Redis client")
    with monkeypatch.context() as context:
        context.setattr(factory, "_redis_client", forbidden)
        assert isinstance(factory.create_rate_limiter(memory), ProcessRateLimiter)
        assert factory.create_task_result_cache(memory) is None
        assert isinstance(factory.create_task_result_cache(memory.model_copy(update={"task_cache_enabled": True})), TaskResultCache)
    redis_settings = memory.model_copy(update={"redis_url": os.environ["FITLIFE_TEST_REDIS_URL"], "rate_limiter_backend": "redis", "task_cache_backend": "redis"})
    assert factory.create_task_result_cache(redis_settings) is None
    assert isinstance(factory.create_task_result_cache(redis_settings.model_copy(update={"task_cache_enabled": True})), RedisTaskResultCache)
    selected = [memory]
    monkeypatch.setattr(factory, "get_settings", lambda: selected[0])
    previous = factory.get_agent_runtime()
    assert isinstance(previous.limiter, ProcessRateLimiter)
    for changes in ({"rate_limiter_backend": "redis", "redis_url": redis_settings.redis_url},
                    {"task_cache_backend": "redis"}, {"task_cache_enabled": True},
                    {"redis_url": "redis://127.0.0.1:16379/14"},
                    {"agent_runtime_policy": {"deadline_seconds": 20.0}}):
        selected[0] = selected[0].model_copy(update=changes)
        current = factory.get_agent_runtime()
        assert current is not previous
        previous = current
    # Two separately constructed real Runtime limiters share admission state.
    first = factory.create_rate_limiter(redis_settings)
    second = factory.create_rate_limiter(redis_settings)
    first.prefix = second.prefix = ns + ":factory:"
    policy = RateLimitPolicy(concurrent_runs=1)
    lease = first.acquire("alice", policy)
    with pytest.raises(RateLimitExceeded):
        second.acquire("alice", policy)
    lease.release()
    first.client.close()
    second.client.close()


def test_missing_or_malformed_selected_redis_configuration_is_controlled():
    for url in (None, "not-a-redis-url", "redis://localhost:bad"):
        settings = Settings(_env_file=None, redis_url=url, rate_limiter_backend="redis")
        with pytest.raises(RateLimiterUnavailable):
            factory.create_rate_limiter(settings)


def test_exact_scope_invalidation_never_crosses_private_boundaries(shared):
    a, b = cache_pair(shared)
    scopes = ("owner:alice", "owner:alice2", "task:alice.one", "task:alice.two", "task:bob.one", "public")
    for scope in scopes:
        a.put(key(scope), {"scope": scope})
    assert b.invalidate_scope("owner:alice") == 1
    for scope in scopes[1:]:
        assert a.get(key(scope), authorize=lambda: None) == {"scope": scope}
    assert a.invalidate_scope("task:alice.one") == 1
    assert key("task:bob.one") in b
    assert key("task:alice.two") in b


def test_fast_same_millisecond_requests_have_distinct_members(shared):
    a, b, ns = shared
    first, second = RedisRateLimiter(a, namespace=ns), RedisRateLimiter(b, namespace=ns)
    policy = RateLimitPolicy(requests_per_minute=100)
    for index in range(100):
        (first if index % 2 else second).acquire("alice", policy, concurrent=False).release()
    with pytest.raises(RateLimitExceeded):
        second.acquire("alice", policy, concurrent=False)
    request_keys = list(a.scan_iter(match=ns + ":*:requests"))
    assert len(request_keys) == 1
    assert a.zcard(request_keys[0]) == 100


def test_two_runtime_instances_share_redis_concurrency(shared):
    from backend.agent.contracts import AgentCommand, AgentResult
    from backend.agent.runtime import AgentRuntime
    from backend.configuration.resolver import ConfigurationResolver
    a, b, ns = shared
    first = AgentRuntime(limiter=RedisRateLimiter(a, namespace=ns),
                         resolver=ConfigurationResolver(environment={"rate_limit": {"concurrent_runs": 1}}))
    second = AgentRuntime(limiter=RedisRateLimiter(b, namespace=ns),
                          resolver=ConfigurationResolver(environment={"rate_limit": {"concurrent_runs": 1}}))
    async def scenario():
        entered, finish = asyncio.Event(), asyncio.Event()
        class Waiting:
            async def execute(self, command, context):
                entered.set()
                await finish.wait()
                return AgentResult("ok", "knowledge_qa", {}, {}, (), "mock")
        class Immediate:
            async def execute(self, command, context):
                return AgentResult("ok", "knowledge_qa", {}, {}, (), "mock")
        running = asyncio.create_task(first.execute(AgentCommand("chat", "hello", "alice"), Waiting()))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            with pytest.raises(RateLimitExceeded):
                await second.execute(AgentCommand("chat", "hello", "alice"), Immediate())
        finally:
            finish.set()
            await running
        assert (await second.execute(AgentCommand("chat", "hello", "alice"), Immediate())).status == "succeeded"
    asyncio.run(scenario())


def test_capacity_evicts_oldest_write_and_rewrite_refreshes_order(shared):
    a, b = cache_pair(shared, max_entries=2)
    a.put(key(), {"version": 1})
    b.put(key("owner:bob"), {})
    a.put(key(), {"version": 2})
    b.put(key("public"), {})
    assert key() in b
    assert key("public") in a
    assert key("owner:bob") not in a
    assert len(a) == 2


@pytest.fixture
def plan_runner_parts(monkeypatch):
    """Actual Plan composition and Runtime, with offline model HTTP transport."""
    from types import SimpleNamespace
    import httpx
    from backend.api import plan_adjustment as api
    from backend.agent.contracts import AgentResult
    from backend.tests.test_runtime_task_budget import Binding
    calls, contexts = [], []
    def transport(request):
        calls.append(request)
        return httpx.Response(200, json={"usage": {"total_tokens": 1}})
    client = httpx.Client(transport=httpx.MockTransport(transport))
    class Gateway:
        model = "offline"
        provider = "mock"
        def parse_structured(self, **kwargs):
            response = client.post("https://offline-model.example.test/structured")
            return SimpleNamespace(**response.json())
    gateway = Gateway()
    monkeypatch.setattr(api, "resolve_user_model_gateway", lambda owner: gateway)
    monkeypatch.setattr(api.PostgresIdentityRepository, "get_token_version", lambda self, owner: 1)
    monkeypatch.setattr(api.PostgresUserPreferencesRepository, "get", lambda self, owner: None)
    monkeypatch.setattr(api, "get_fitness_repository", lambda: SimpleNamespace())
    class Workflow:
        def __init__(self, *args, **kwargs):
            pass
        async def execute(self, command, context):
            contexts.append(context)
            await context.tool("write_answer_model", "safe", gateway.parse_structured)
            return AgentResult("ok", "knowledge_qa", {}, {}, (), "mock")
    monkeypatch.setattr(api, "UnifiedCoachWorkflow", Workflow)
    def task(name):
        snapshot = SimpleNamespace(task_id=name, version=1, read_domains={"training"})
        session = SimpleNamespace(owner="alice", current=lambda: snapshot)
        binding = Binding()
        binding.task_id = name
        return session, binding, SimpleNamespace(instructions="hello")
    yield api, task, calls, contexts
    client.close()


def test_actual_plan_runners_share_selected_redis_and_frozen_policy(shared, plan_runner_parts, monkeypatch):
    api, task, calls, contexts = plan_runner_parts
    original = api.create_rate_limiter
    def isolated(settings):
        limiter = original(settings)
        limiter.prefix = shared[2] + ":plan:"
        return limiter
    monkeypatch.setattr(api, "create_rate_limiter", isolated)
    settings = Settings(_env_file=None, rate_limiter_backend="redis",
                        redis_url=os.environ["FITLIFE_TEST_REDIS_URL"],
                        agent_runtime_policy={"deadline_seconds": 23.0,
                            "rate_limit": {"requests_per_minute": 2}})
    first, second = api._runner(settings), api._runner(settings)
    # Changes after composition do not mutate either runner's policy snapshot.
    settings.agent_runtime_policy["rate_limit"]["requests_per_minute"] = 100
    one, two, denied = task("one"), task("two"), task("denied")
    asyncio.run(first(*one))
    asyncio.run(second(*two))
    with pytest.raises(RateLimitExceeded):
        asyncio.run(first(*denied))
    assert len(calls) == 2
    assert all(context.policy.deadline_seconds == 23 for context in contexts)
    assert all(context.policy.rate_limit.requests_per_minute == 2 for context in contexts)
    assert contexts[0].task_budget_binding is one[1]
    assert contexts[1].task_budget_binding is two[1]
    assert len(one[1].reservations) == len(two[1].reservations) == 1
    assert one[1].reservations[0][0] != two[1].reservations[0][0]
    assert denied[1].reservations == []


def test_actual_plan_runner_outage_returns_503_without_model_http(plan_runner_parts):
    api, task, calls, contexts = plan_runner_parts
    settings = Settings(_env_file=None, rate_limiter_backend="redis", redis_url="redis://127.0.0.1:16378/15")
    run = api._runner(settings)
    with pytest.raises(RateLimiterUnavailable) as failure:
        asyncio.run(run(*task("unavailable")))
    assert failure.value.status_code == 503
    assert calls == contexts == []


def test_actual_plan_runner_default_memory_reuses_bucket_without_redis(plan_runner_parts, monkeypatch):
    api, task, calls, contexts = plan_runner_parts
    def forbidden(*args):
        pytest.fail("default Plan runner must not construct Redis clients")
    monkeypatch.setattr(factory, "_redis_client", forbidden)
    run = api._runner(Settings(_env_file=None, agent_runtime_policy={"rate_limit": {"requests_per_minute": 1}}))
    asyncio.run(run(*task("one")))
    with pytest.raises(RateLimitExceeded):
        asyncio.run(run(*task("two")))
    assert len(calls) == 1


@pytest.mark.parametrize("mode,has_native,expected_calls", [
    ("json", True, ["json"]),
    ("native_tools", False, []),
    ("auto", False, ["json"]),
    ("auto", True, ["native"]),
])
def test_actual_plan_runner_honors_selected_decision_protocol(
    plan_runner_parts, monkeypatch, mode, has_native, expected_calls,
):
    from backend.agent.contracts import AgentResult
    from backend.agent.decision import AskDecision, DecisionEnvelope
    from backend.application.ports.agent_decision_gateway import AgentDecisionRequest
    from backend.application.ports.structured_model_gateway import StructuredModelResult
    from backend.infrastructure.model_gateway.native_decisions import NativeToolsUnsupported

    api, task, _, _ = plan_runner_parts
    calls = []

    class Gateway:
        model = "offline"

        def result(self, protocol):
            calls.append(protocol)
            return StructuredModelResult(
                DecisionEnvelope(decision=AskDecision(question="Which equipment?")),
                self.model, {},
            )

        def parse_structured(self, **kwargs):
            return self.result("json")

    gateway = Gateway()
    if has_native:
        gateway.decide_messages = lambda **kwargs: gateway.result("native")
    monkeypatch.setattr(api, "resolve_user_model_gateway", lambda owner: gateway)

    class Workflow:
        def __init__(self, adapter, executor, **kwargs):
            self.adapter = adapter

        async def execute(self, command, context):
            result = await context.tool(
                "write_answer_model", "safe",
                lambda: self.adapter.decide(AgentDecisionRequest("rules", (), ())),
            )
            assert result.decision.kind == "ask"
            return AgentResult("ok", "knowledge_qa", {}, {}, (), "mock")

    monkeypatch.setattr(api, "UnifiedCoachWorkflow", Workflow)
    run = api._runner(Settings(_env_file=None, agent_protocol_mode=mode))
    if mode == "native_tools" and not has_native:
        with pytest.raises(NativeToolsUnsupported, match="Native decisions are unavailable"):
            asyncio.run(run(*task("protocol")))
    else:
        assert asyncio.run(run(*task("protocol"))).status == "succeeded"
    assert calls == expected_calls


def test_plan_service_cache_tracks_effective_admission_configuration(monkeypatch):
    from backend.api import plan_adjustment as api
    selected = [Settings(_env_file=None)]
    monkeypatch.setattr(api, "get_settings", lambda: selected[0])
    monkeypatch.setattr(api, "_build", lambda settings: object())
    previous = api.get_plan_adjustment_service()
    assert api.get_plan_adjustment_service() is previous
    for change in ({"rate_limiter_backend": "redis"}, {"redis_url": "redis://localhost:16379/15"},
                   {"agent_runtime_policy": {"rate_limit": {"requests_per_minute": 2}}}):
        selected[0] = selected[0].model_copy(update=change)
        current = api.get_plan_adjustment_service()
        assert current is not previous
        previous = current
