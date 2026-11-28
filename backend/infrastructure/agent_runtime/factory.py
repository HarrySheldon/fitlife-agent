"""One lazily assembled runtime per effective PostgreSQL deployment target."""
from threading import RLock
import time

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from backend.infrastructure.agent_runtime.rate_limiter import ProcessRateLimiter
from backend.infrastructure.agent_runtime.redis_rate_limiter import RedisRateLimiter, RateLimiterUnavailable
from backend.infrastructure.agent_runtime.redis_task_cache import RedisTaskResultCache
from backend.infrastructure.agent_runtime.task_cache import TaskResultCache

from backend.agent.runtime import AgentRuntime
from backend.config import get_settings
from backend.configuration.resolver import ConfigurationResolver
from backend.configuration.store import MemoryPolicyStore
from backend.infrastructure.agent_runtime.postgres_checkpoint_store import (
    PostgresCheckpointStore,
)
from backend.infrastructure.agent_runtime.postgres_run_repository import (
    PostgresRunRepository,
)
from backend.infrastructure.observability.otel import build_telemetry_context
from backend.infrastructure.postgres.database import PostgresDatabase

_runtime = None
_target_key = None
_lock = RLock()


def get_agent_runtime():
    global _runtime, _target_key
    settings = get_settings()
    key = (
        settings.redis_url,
        settings.rate_limiter_backend,
        settings.task_cache_backend,
        settings.task_cache_enabled,
        repr(settings.agent_runtime_policy),
        settings.database_url,
        settings.database_enforce_rls,
        settings.database_schema or "public",
        settings.telemetry_exporter,
        settings.otel_service_name,
        settings.otel_exporter_otlp_endpoint,
        settings.langfuse_host,
    )
    with _lock:
        if _runtime is None or key != _target_key:
            database = PostgresDatabase(
                settings.database_url,
                schema=settings.database_schema,
                enforce_rls=settings.database_enforce_rls,
            )
            repository = PostgresRunRepository(database)
            resolver = ConfigurationResolver(
                store=MemoryPolicyStore(),
                environment=settings.agent_runtime_policy,
            )
            telemetry = build_telemetry_context(settings)
            _runtime = AgentRuntime(
                repository=repository,
                checkpoint_store=PostgresCheckpointStore(repository),
                telemetry=telemetry,
                resolver=resolver,
                limiter=create_rate_limiter(settings),
            )
            _target_key = key
        return _runtime


class CurrentAgentRuntime:
    """Compatibility handle resolves current settings without another runtime."""

    def __getattr__(self, name):
        return getattr(get_agent_runtime(), name)


def _redis_client(settings):
    if not settings.redis_url:
        raise RateLimiterUnavailable()
    try:
        return Redis.from_url(settings.redis_url, socket_connect_timeout=1,
                              socket_timeout=1, decode_responses=False,
                              retry=Retry(NoBackoff(), 0))
    except (ValueError, TypeError):
        raise RateLimiterUnavailable() from None


def create_rate_limiter(settings):
    """Construct without IO; choosing Redis never falls back to local state."""
    if settings.rate_limiter_backend == "redis":
        return RedisRateLimiter(_redis_client(settings))
    return ProcessRateLimiter()


def create_task_result_cache(settings, *, max_entries=128, ttl_seconds=300):
    """Explicit composition seam; no existing business consumer uses this cache.

    Enabling the flag makes a backend available to future versioned consumers;
    it does not add caching to an unversioned request path.
    """
    if not settings.task_cache_enabled:
        return None
    if settings.task_cache_backend == "redis":
        return RedisTaskResultCache(_redis_client(settings), max_entries=max_entries,
                                    ttl_seconds=ttl_seconds)
    return TaskResultCache(max_entries=max_entries, ttl_seconds=ttl_seconds,
                           clock=time.monotonic)
