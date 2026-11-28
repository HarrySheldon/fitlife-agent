from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.application.ports.model_call_context import current_abort
from backend.infrastructure.model_gateway.async_coach_gateway import AsyncCoachTransport

from backend.application.ports.credential_cipher import CredentialCipher
from backend.application.ports.model_connection_repository import ModelConnectionRepository
from backend.application.ports.model_gateway import ConfigurableModelGateway
from backend.config import Settings, get_settings
from backend.domain.errors import ai_disabled_error, ai_not_configured_error, credential_store_unavailable_error
from backend.domain.model_connection import ModelConnection
from backend.domain.model_endpoint_policy import ModelEndpointPolicy
from backend.domain.model_provider import DEFAULT_PROVIDERS
from backend.infrastructure.model_gateway.openai_chat_completions import OpenAIChatCompletionsAdapter
from backend.infrastructure.model_gateway.openai_responses import OpenAIResponsesAdapter
from backend.infrastructure.model_gateway.protocol_registry import adapter_for
from backend.infrastructure.settings.fernet_cipher import FernetCredentialCipher
from backend.infrastructure.postgres.database import PostgresDatabase
from backend.infrastructure.settings.postgres_model_connection_repository import (
    PostgresModelConnectionRepository,
)


ModelGatewayFactory = Callable[[ModelConnection, str], ConfigurableModelGateway]


class EndpointPolicyTransport(httpx.BaseTransport):
    def __init__(self, policy: ModelEndpointPolicy) -> None:
        self.policy = policy
        self.transport = httpx.HTTPTransport(retries=0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.policy.validate_request_url(str(request.url))
        return self.transport.handle_request(request)

    def close(self) -> None:
        self.transport.close()


def create_model_gateway(
    connection: ModelConnection,
    api_key: str,
    *,
    client: Any | None = None,
    endpoint_policy: ModelEndpointPolicy | None = None,
) -> ConfigurableModelGateway:
    policy = endpoint_policy or ModelEndpointPolicy()
    adapter = adapter_for(connection.protocol)
    base_url = (DEFAULT_PROVIDERS.resolve("openai", connection.protocol).default_base_url
                if connection.provider == "openai" else None)
    if connection.base_url or connection.provider == "custom":
        if not connection.base_url:
            from backend.domain.errors import invalid_model_endpoint_error

            raise invalid_model_endpoint_error()
        base_url = policy.validate_base_url(connection.base_url)

    if client is None:
        from openai import OpenAI

        http_client = httpx.Client(
            transport=AsyncCoachTransport(policy) if current_abort.get() is not None else EndpointPolicyTransport(policy),
            follow_redirects=False,
            timeout=httpx.Timeout(30.0, connect=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
        kwargs: dict[str, Any] = {"api_key": api_key, "http_client": http_client, "max_retries": 0}
        if base_url:
            kwargs["base_url"] = base_url
        try:
            client = OpenAI(**kwargs)
        except Exception:
            http_client.close()
            raise

    # Only the actual official endpoint uses its native schema API. Compatible
    # services use schema-guided text with local validation for probes AND business.
    host = urlsplit(base_url or "").hostname
    adapter_options = {"structured_mode": "native" if connection.provider == "openai" and host == "api.openai.com" else "json"}
    if connection.protocol == "chat_completions":
        adapter_options["max_tokens_field"] = "max_tokens" if host == "api.deepseek.com" else "max_completion_tokens"
    gateway = adapter(client=client, model=connection.model, **adapter_options)
    gateway.provider = connection.provider_id or connection.provider
    return gateway


def resolve_user_model_gateway(
    user_id: str,
    *,
    repository: ModelConnectionRepository | None = None,
    cipher: CredentialCipher | None = None,
    settings: Settings | None = None,
    gateway_factory: ModelGatewayFactory | None = None,
) -> ConfigurableModelGateway:
    settings = settings or get_settings()
    repository = repository or PostgresModelConnectionRepository(
        PostgresDatabase(settings.database_url, schema=settings.database_schema, enforce_rls=settings.database_enforce_rls),
        settings.data_dir,
    )
    connection = repository.get(user_id)
    if connection is None:
        raise ai_not_configured_error()
    if not connection.enabled:
        raise ai_disabled_error()
    if not connection.encrypted_api_key:
        raise ai_not_configured_error()

    cipher = cipher or _settings_cipher(settings)
    if cipher is None:
        raise credential_store_unavailable_error(processing_mode="agent")
    try:
        api_key = cipher.decrypt(connection.encrypted_api_key)
    except Exception:
        raise credential_store_unavailable_error(processing_mode="agent") from None

    factory = gateway_factory or create_model_gateway
    return with_fallback_gateway(factory(connection, api_key), settings)


def _configured_gateway(settings, prefix):
    provider = getattr(settings, prefix + '_provider', None) or 'openai'
    model = getattr(settings, prefix + ('_name' if prefix == 'fallback_model' else '_model'))
    protocol = getattr(settings, prefix + '_protocol')
    base_url = getattr(settings, prefix + '_base_url')
    if not base_url and provider in {preset.id for preset in DEFAULT_PROVIDERS.list()}:
        base_url = DEFAULT_PROVIDERS.resolve(provider, protocol).default_base_url
    connection = ModelConnection(
        provider='openai' if provider == 'openai' else 'custom', provider_id=provider,
        protocol=protocol, base_url=base_url, model=model, enabled=True,
    )
    return create_model_gateway(connection, getattr(settings, prefix + '_api_key'))


def with_fallback_gateway(primary_gateway, settings=None):
    settings = settings or get_settings()
    if not (getattr(settings, 'fallback_model_name', None)
            and getattr(settings, 'fallback_model_api_key', None)):
        return primary_gateway
    from .routing_gateway import RoutingModelGateway, CircuitBreaker
    return RoutingModelGateway(primary_gateway, _configured_gateway(settings, 'fallback_model'),
        breaker=CircuitBreaker(settings.model_circuit_breaker_failures,
                               settings.model_circuit_breaker_cooldown_seconds))


def resolve_safety_review_gateway(primary_gateway, settings=None):
    settings = settings or get_settings()
    if not (getattr(settings, 'safety_review_model', None)
            and getattr(settings, 'safety_review_api_key', None)):
        return primary_gateway
    return _configured_gateway(settings, 'safety_review')


def _settings_cipher(settings: Settings) -> FernetCredentialCipher | None:
    if not settings.settings_encryption_key:
        return None
    try:
        return FernetCredentialCipher(settings.settings_encryption_key)
    except ValueError:
        return None
