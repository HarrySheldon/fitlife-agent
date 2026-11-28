"""One physical request per invocation; Runtime owns retries and their budget."""
from __future__ import annotations

from threading import Lock
from time import monotonic

import httpx
from openai import APIConnectionError, APITimeoutError

from backend.application.ports.model_call_context import model_call_identity


def transient_failure(error: Exception) -> bool:
    # A closed transport during cancellation is not a reason to route another call.
    from backend.application.ports.model_call_context import current_abort
    abort = current_abort.get()
    if abort is not None and abort.aborted:
        return False
    code = str(getattr(error, 'code', '') or '').lower()
    body = getattr(error, 'body', None)
    if isinstance(body, dict):
        detail = body.get('error', body)
        if isinstance(detail, dict):
            code = str(detail.get('code', code) or '').lower()
    if any(marker in code for marker in ('quota', 'billing', 'safety', 'content_filter')):
        return False
    status = getattr(error, 'status_code', None)
    if status is not None:
        return (status in {408, 429} or (status == 409 and code in {'conflict', 'recoverable_conflict'})
                or (500 <= status <= 599 and status not in {501, 505}))
    return isinstance(error, (APIConnectionError, APITimeoutError, httpx.NetworkError,
                              httpx.TimeoutException, ConnectionError, TimeoutError))


class CircuitBreaker:
    def __init__(self, failures=3, cooldown_seconds=30.0, *, clock=monotonic):
        if not 1 <= failures <= 20 or cooldown_seconds <= 0:
            raise ValueError('Invalid circuit breaker configuration')
        self.threshold = failures
        self.cooldown = cooldown_seconds
        self.clock = clock
        self._lock = Lock()
        self._failures = 0
        self._opened_at = None
        self._probing = False
        self._generation = 0

    def acquire(self):
        """Return a generation ticket, or None while open/another probe runs."""
        with self._lock:
            if self._opened_at is None:
                return self._generation
            if self._probing or self.clock() - self._opened_at < self.cooldown:
                return None
            self._probing = True
            return self._generation

    def complete(self, ticket, *, failed=False):
        with self._lock:
            if ticket != self._generation:
                return
            if failed:
                self._failures += 1
                if self._probing or self._failures >= self.threshold:
                    self._opened_at = self.clock()
                    self._probing = False
                    self._generation += 1
            else:
                recovering = self._opened_at is not None
                self._failures = 0
                self._opened_at = None
                self._probing = False
                if recovering:
                    self._generation += 1

    def abandon(self, ticket):
        # Non-transient failures must release a half-open reservation, without
        # treating an authentication error as a successful recovery.
        with self._lock:
            if ticket == self._generation:
                self._probing = False

    def eligible(self):
        """Non-reserving view used to cost private continuation inputs."""
        with self._lock:
            return self._opened_at is None or (
                not self._probing and self.clock() - self._opened_at >= self.cooldown)


class RoutingModelGateway:
    def __init__(self, primary, fallback, *, breaker=None):
        self.primary = primary
        self.fallback = fallback
        self.breaker = breaker or CircuitBreaker()
        self.model = primary.model
        self.provider = getattr(primary, 'provider', None)

    def continuation_gateway(self):
        return self.primary if self.breaker.eligible() else self.fallback

    def continuation_gateways(self):
        """Budget for a concurrent breaker change before Runtime enters HTTP."""
        return self.primary, self.fallback

    def for_structured_decisions(self):
        from copy import copy
        def local(gateway):
            cloned = copy(gateway)
            if hasattr(cloned, 'structured_mode'):
                cloned.structured_mode = 'json'
            return cloned
        return RoutingModelGateway(local(self.primary), local(self.fallback), breaker=self.breaker)

    def _call(self, method, *args, **kwargs):
        ticket = self.breaker.acquire()
        gateway = self.primary if ticket is not None else self.fallback
        identity = model_call_identity.get()
        if identity is not None:
            identity.update(provider=getattr(gateway, 'provider', None),
                            model=gateway.model, fallback_used=ticket is None)
        try:
            if method == 'decide_messages' and not callable(getattr(gateway, method, None)):
                from .native_decisions import NativeToolsUnsupported
                raise NativeToolsUnsupported('Native decisions are unavailable')
            if method == 'decide_messages' and kwargs.get('provider_state'):
                from .native_decisions import scope_native_messages
                kwargs = dict(kwargs)
                kwargs['messages'], kwargs['provider_state'] = scope_native_messages(
                    gateway, kwargs['messages'], kwargs['provider_state'])
            result = getattr(gateway, method)(*args, **kwargs)
        except BaseException as error:
            if ticket is not None:
                if isinstance(error, Exception) and transient_failure(error):
                    self.breaker.complete(ticket, failed=True)
                else:
                    self.breaker.abandon(ticket)
            raise
        if ticket is not None:
            self.breaker.complete(ticket)
        from backend.application.ports.structured_model_gateway import StructuredModelResult
        if isinstance(result, StructuredModelResult):
            from dataclasses import replace
            result = replace(result, provider=getattr(gateway, 'provider', None), fallback_used=ticket is None)
            if identity is not None:
                identity['model'] = result.model
        return result

    def plan_route(self, *args, **kwargs):
        return self._call('plan_route', *args, **kwargs)

    def write_answer(self, *args, **kwargs):
        return self._call('write_answer', *args, **kwargs)

    def parse_structured(self, *args, **kwargs):
        return self._call('parse_structured', *args, **kwargs)

    def decide_messages(self, *args, **kwargs):
        return self._call('decide_messages', *args, **kwargs)

    def probe_generation(self):
        return self._call('probe_generation')

    def probe_structured(self):
        return self._call('probe_structured')

    def probe_tool_call(self):
        return self._call('probe_tool_call')

    def list_models(self):
        return self._call('list_models')

    def close(self):
        try:
            close = getattr(self.primary, 'close', None)
            if close:
                close()
        finally:
            close = getattr(self.fallback, 'close', None)
            if close:
                close()
