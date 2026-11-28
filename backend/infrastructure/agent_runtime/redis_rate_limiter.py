"""Shared admission using Redis's clock and atomic sliding-window/lease checks."""
import hashlib
import math
import re
from uuid import uuid4

from redis.exceptions import RedisError

from backend.domain.errors import ApplicationError
from backend.infrastructure.agent_runtime.rate_limiter import RateLimitExceeded


class RateLimiterUnavailable(ApplicationError):
    def __init__(self):
        super().__init__(code="AGENT_ADMISSION_UNAVAILABLE", status_code=503,
                         message="Agent admission is temporarily unavailable. Please try again.",
                         processing_mode="agent", retryable=True)


_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return math.max(1, tonumber(oldest[2]) + 60000 - now)
end
if ARGV[3] == '1' and redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
  return 1000
end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('PEXPIRE', KEYS[1], 60000)
if ARGV[3] == '1' then
  redis.call('ZADD', KEYS[2], now + tonumber(ARGV[5]), ARGV[4])
  local last = redis.call('ZRANGE', KEYS[2], -1, -1, 'WITHSCORES')
  redis.call('PEXPIRE', KEYS[2], math.max(1, tonumber(last[2]) - now))
end
return 0
"""


class _RedisLease:
    def __init__(self, client, key, identity, concurrent):
        self.client, self.key, self.identity = client, key, identity
        self.concurrent = concurrent

    def release(self):
        if self.concurrent:
            try:
                self.client.zrem(self.key, self.identity)
            except RedisError:
                # Admission already succeeded. Expiry recovers this lease; a
                # cleanup outage must never replace a result or business error.
                pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.release()


class RedisRateLimiter:
    # RuntimePolicy's frozen upper bound is 3600 seconds, including overrides.
    # A small margin covers scheduling between admission and execution cleanup.
    def __init__(self, client, *, lease_seconds=3605, namespace="fitlife"):
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("LEASE_TTL_MUST_BE_POSITIVE")
        if not isinstance(namespace, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", namespace):
            raise ValueError("INVALID_LIMITER_NAMESPACE")
        self.client, self.lease_seconds = client, lease_seconds
        self.prefix = f"{namespace}:rate_limit:"

    def acquire(self, user_id, policy, *, concurrent=True):
        identity = hashlib.sha256(("user:" + str(user_id) if user_id else "anonymous:").encode()).hexdigest()
        bucket = f"{self.prefix}{identity}"
        request_id = uuid4().hex
        requests = policy.requests_per_minute
        active = policy.concurrent_runs
        if not user_id:
            requests = min(requests, policy.anonymous_requests_per_minute)
            active = min(active, policy.anonymous_concurrent_runs)
        try:
            retry_ms = self.client.eval(_ACQUIRE, 2, bucket + ":requests", bucket + ":leases",
                                        requests, active, int(concurrent), request_id,
                                        math.ceil(self.lease_seconds * 1000))
        except RedisError:
            raise RateLimiterUnavailable() from None
        if retry_ms:
            raise RateLimitExceeded(int(retry_ms))
        return _RedisLease(self.client, bucket + ":leases", request_id, concurrent)
