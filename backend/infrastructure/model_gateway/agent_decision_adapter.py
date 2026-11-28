"""Use the existing structured gateway, including its local JSON fallback."""
import json
from copy import copy
from backend.agent.decision import DecisionEnvelope
from backend.application.ports.agent_decision_gateway import AgentDecisionResult
from backend.application.ports.model_call_context import model_output_limit, ModelProtocolFallbackRequired
from .native_decisions import NativeToolsUnsupported, NativeContinuation, native_messages, unsupported_capability
from backend.agent.decision import ToolCall


class StructuredDecisionAdapter:
    def __init__(self, gateway, *, protocol_mode='auto'):
        if protocol_mode not in {'auto', 'native_tools', 'json'}:
            raise ValueError('INVALID_AGENT_PROTOCOL_MODE')
        self.protocol_mode = protocol_mode
        self._native_disabled = False
        self._continuations = {}
        # Dynamic argument maps are locally validated. Do not require a provider
        # to accept that open JSON map as its native strict response schema, and
        # never mutate the shared saved connection to switch generation modes.
        configure = getattr(gateway, 'for_structured_decisions', None)
        self.gateway = configure() if callable(configure) else (copy(gateway) if hasattr(gateway, 'structured_mode') else gateway)
        if hasattr(self.gateway, 'structured_mode'):
            self.gateway.structured_mode = 'json'
        self.model = gateway.model
        self.provider = getattr(gateway, 'provider', None)

    def _provider_state_for(self, request, *, gateway=None):
        state = {}
        for item in request.messages:
            if item.get('source') == 'agent_action' and not item.get('restored'):
                action = json.loads(item['content'])
                saved = self._continuations.get(action.get('call_id'))
                if saved and saved[0] == action and saved[1].matches(gateway or self.gateway, saved[1].protocol):
                    state[action['call_id']] = saved[1]
        return state

    def estimate_continuation_tokens(self, request, token_estimator):
        """Return only additional ingress cost; opaque text stays inside transport."""
        if self.protocol_mode == 'json' or self._native_disabled:
            return 0
        candidates = getattr(self.gateway, 'continuation_gateways', None)
        gateways = candidates() if callable(candidates) else (self.gateway,)
        all_states = {key: value for gateway in gateways
                      for key, value in self._provider_state_for(request, gateway=gateway).items()}
        costs = []
        for gateway in gateways:
            cost = self._continuation_cost(self._provider_state_for(request, gateway=gateway), token_estimator)
            if callable(candidates):
                from .native_decisions import scope_native_messages
                baseline = native_messages(request.messages)
                scoped, _ = scope_native_messages(gateway, baseline, all_states)
                cost += max(0, token_estimator(json.dumps(scoped, ensure_ascii=False))
                               - token_estimator(json.dumps(baseline, ensure_ascii=False)))
            costs.append(cost)
        return max(costs, default=0)

    def _continuation_cost(self, states, token_estimator):
        cost = 0
        for call_id, state in states.items():
            if state.protocol == 'chat_completions':
                extra = {}
                if state.reasoning_content is not None:
                    extra['reasoning_content'] = state.reasoning_content
                if state.assistant_content is not None:
                    extra['content'] = state.assistant_content
                if extra:
                    cost += token_estimator(json.dumps(extra, ensure_ascii=False))
            else:
                from .native_decisions import wire_name
                action = self._continuations[call_id][0]
                baseline = [{'type': 'function_call', 'call_id': call_id,
                    'name': wire_name(action['tool']),
                    'arguments': json.dumps(action['arguments'], ensure_ascii=False, sort_keys=True)}]
                cost += max(0, token_estimator(json.dumps(state.output_items, ensure_ascii=False))
                            - token_estimator(json.dumps(baseline, ensure_ascii=False)))
        return cost

    def decide(self, request):
        token = model_output_limit.set(request.max_output_tokens)
        try:
            native = getattr(self.gateway, 'decide_messages', None)
            if self.protocol_mode != 'json' and not self._native_disabled and callable(native):
                messages = native_messages(request.messages)
                provider_state = self._provider_state_for(request)
                candidates = getattr(self.gateway, 'continuation_gateways', None)
                if callable(candidates):
                    provider_state = {key: value for gateway in candidates()
                                      for key, value in self._provider_state_for(request, gateway=gateway).items()}
                if request.status_bar is not None:
                    messages.append({'role': 'user', 'content': json.dumps(
                        {'status_bar': dict(request.status_bar)}, ensure_ascii=False, sort_keys=True)})
                try:
                    result = native(instructions=request.instructions, messages=messages,
                        tools=request.tool_descriptions, response_model=DecisionEnvelope,
                        **({'provider_state': provider_state} if provider_state else {}))
                except Exception as error:
                    if self.protocol_mode != 'auto' or not unsupported_capability(error):
                        raise
                    self._native_disabled = True
                    if not isinstance(error, NativeToolsUnsupported):
                        # A real HTTP attempt already happened. Runtime owns the
                        # retry, including its budget, attempt ledger and span.
                        raise ModelProtocolFallbackRequired('Native tools unsupported; retry using JSON') from error
                else:
                    envelope = DecisionEnvelope.model_validate(result.output.model_dump())
                    continuation = getattr(result, 'provider_continuation', None)
                    if isinstance(envelope.decision, ToolCall) and isinstance(continuation, NativeContinuation):
                        self._continuations[envelope.decision.call_id] = (envelope.decision.model_dump(), continuation)
                    return AgentDecisionResult(envelope.decision, result.model, result.usage,
                        provider=getattr(result, 'provider', None), fallback_used=getattr(result, 'fallback_used', False))
            elif self.protocol_mode == 'native_tools':
                raise NativeToolsUnsupported('Native decisions are unavailable')
            messages = list(request.messages)
            if request.status_bar is not None:
                messages.append({'role': 'user', 'source': 'status_bar', 'content': json.dumps(
                    {'status_bar': dict(request.status_bar)}, ensure_ascii=False, sort_keys=True)})
            result = self.gateway.parse_structured(
                instructions=request.instructions,
                input_text=json.dumps({'tools': request.tool_descriptions,
                                       'messages': messages}, ensure_ascii=False),
                response_model=DecisionEnvelope,
            )
            envelope = DecisionEnvelope.model_validate(result.output.model_dump())
            return AgentDecisionResult(envelope.decision, result.model, result.usage,
                provider=getattr(result, 'provider', None), fallback_used=getattr(result, 'fallback_used', False))
        finally:
            model_output_limit.reset(token)
