"""Optional shared deterministic-result cache. No request path enables it implicitly.

All mutations and inspection run in one Redis script, including index pruning.
The index is bounded by capacity and expires with the entries it describes.
"""
import hashlib
import json
import math
import re
from dataclasses import asdict

from redis.exceptions import RedisError

from backend.domain.task_dependencies import DependencyKey


class TaskCacheUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Task result cache is temporarily unavailable")


_SCRIPT = """
local index = KEYS[1]
local now_parts = redis.call('TIME')
local now = now_parts[1] * 1000000 + now_parts[2]
for _, key in ipairs(redis.call('ZRANGE', index, 0, -1)) do
  if redis.call('EXISTS', key) == 0 then redis.call('ZREM', index, key) end
end
local op = ARGV[1]
if op == 'put' then
  redis.call('SET', ARGV[2], ARGV[3], 'PX', ARGV[4])
  local latest = redis.call('ZRANGE', index, -1, -1, 'WITHSCORES')
  if #latest > 0 then now = math.max(now, tonumber(latest[2]) + 1) end
  redis.call('ZADD', index, now, ARGV[2])
  while redis.call('ZCARD', index) > tonumber(ARGV[5]) do
    local oldest = redis.call('ZRANGE', index, 0, 0)[1]
    redis.call('DEL', oldest)
    redis.call('ZREM', index, oldest)
  end
  redis.call('PEXPIRE', index, math.max(redis.call('PTTL', index), tonumber(ARGV[4])))
  return 1
elseif op == 'get' then return redis.call('GET', ARGV[2])
elseif op == 'invalidate' then
  redis.call('ZREM', index, ARGV[2])
  return redis.call('DEL', ARGV[2])
elseif op == 'len' then return redis.call('ZCARD', index)
else
  local removed = 0
  for _, key in ipairs(redis.call('ZRANGE', index, 0, -1)) do
    if op == 'clear' or string.sub(key, 1, string.len(ARGV[2])) == ARGV[2] then
      removed = removed + redis.call('DEL', key)
      redis.call('ZREM', index, key)
    end
  end
  return removed
end
"""


def _portable(value):
    # Reject lossy coercions (tuples, non-string object keys, NaN, custom objects).
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _portable(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _portable(item)
        return
    raise ValueError("CACHE_VALUE_MUST_BE_PORTABLE_JSON")


class RedisTaskResultCache:
    def __init__(self, client, *, max_entries=128, ttl_seconds=300, namespace="fitlife"):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("CACHE_MAX_ENTRIES_MUST_BE_POSITIVE")
        if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("CACHE_TTL_MUST_BE_POSITIVE")
        if not isinstance(namespace, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", namespace):
            raise ValueError("INVALID_CACHE_NAMESPACE")
        self.client = client
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.prefix = f"{namespace}:task_cache:"
        self.index = f"{namespace}:task_cache_index"

    def _key(self, key):
        if not isinstance(key, DependencyKey):
            raise ValueError("CACHE_KEY_MUST_BE_A_DEPENDENCY_KEY")
        if not key.reusable:
            raise ValueError("UNVERSIONED_KEY_MUST_NOT_BE_CACHED")
        encoded = json.dumps(asdict(key), sort_keys=True, separators=(",", ":")).encode()
        return f"{self.prefix}{key.scope}:{hashlib.sha256(encoded).hexdigest()}"

    def _call(self, operation, *args):
        try:
            return self.client.eval(_SCRIPT, 1, self.index, operation, *args)
        except RedisError:
            raise TaskCacheUnavailable() from None

    def get(self, key, *, authorize):
        authorize()
        value = self._call("get", self._key(key))
        return json.loads(value) if value is not None else None

    def put(self, key, value):
        redis_key = self._key(key)
        if value is None:
            raise ValueError("CACHE_MUST_NOT_STORE_A_MISS")
        _portable(value)
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        self._call("put", redis_key, encoded, max(1, math.ceil(self.ttl_seconds * 1000)), self.max_entries)

    def remember(self, key, producer, *, authorize):
        authorize()
        self._key(key)
        value = producer()
        if value is not None:
            self.put(key, value)
        return value

    def invalidate_scope(self, scope):
        # Reuse the domain validator, never interpret caller strings as glob patterns.
        DependencyKey(scope, "scope", "1", "1", "1", "1")
        return self._call("scope", f"{self.prefix}{scope}:")

    def invalidate(self, key):
        return bool(self._call("invalidate", self._key(key)))

    def clear(self):
        self._call("clear", "")

    def __len__(self):
        return self._call("len")

    def __contains__(self, key):
        return self._call("get", self._key(key)) is not None
