"""Wire conversions for the closed, single-action decision protocol."""
import json
from dataclasses import dataclass, field

from backend.agent.decision import FinalDecision, ToolCall


@dataclass(frozen=True, repr=False)
class NativeContinuation:
    """SDK-produced, run-local transport state. Never checkpoint or render it."""
    protocol: str
    provider: str
    model: str
    transport_id: int = 0
    output_items: tuple[dict, ...] = field(default=(), repr=False)
    reasoning_content: str | None = field(default=None, repr=False)
    assistant_content: str | None = field(default=None, repr=False)

    def matches(self, gateway, protocol):
        return ((self.protocol, self.provider, self.model) == (protocol, gateway.provider, gateway.model)
                and self.transport_id == id(gateway.client))


class NativeToolsUnsupported(NotImplementedError):
    """Explicit capability rejection; transport and authentication errors are not this."""


def unsupported_capability(error):
    if isinstance(error, NativeToolsUnsupported):
        return True
    if getattr(error, 'status_code', None) not in {400, 422}:
        return False
    body = getattr(error, 'body', None)
    if not isinstance(body, dict):
        return False
    detail = body.get('error', body)
    return (isinstance(detail, dict) and detail.get('param') in {'tools', 'tool_choice', 'parallel_tool_calls'}
            and detail.get('code') in {'unsupported_parameter', 'unsupported_feature', 'not_supported'})


def wire_name(name):
    # OpenAI function names cannot contain the dots used by our internal registry.
    return name.replace('.', '__')


def tool_definitions(tools):
    result = []
    for tool in sorted(tools, key=lambda item: item['name']):
        result.append({'name': wire_name(tool['name']),
                       'strict': False,
                       'description': tool.get('description', tool['name']),
                       'parameters': tool.get('parameters', tool.get('input_schema', {}))})
    if len({item['name'] for item in result}) != len(result):
        raise ValueError('AMBIGUOUS_NATIVE_TOOL_NAMES')
    return result


def native_messages(messages):
    result = []
    for item in messages:
        if item.get('source') == 'untrusted_history' and item.get('role') == 'assistant':
            # Prior runs do not persist provider reasoning. Replay their prose as
            # labelled untrusted dialogue data, never as an incomplete provider turn.
            result.append({'role': 'user', 'content': json.dumps({'untrusted_history': {
                'original_role': 'assistant', 'body': item['content']}}, ensure_ascii=False)})
            continue
        if item.get('restored') and item.get('source') in {'agent_action', 'tool_data'}:
            result.append({'role': 'user', 'content': json.dumps({
                'restored_data': {'source': item['source'], 'content': item['content']}}, ensure_ascii=False)})
            continue
        if item.get('source') == 'agent_action':
            action = json.loads(item['content'])
            if action.get('kind') == 'call':
                result.append({'role': 'assistant', 'content': None, 'tool_calls': [{
                    'id': action['call_id'], 'type': 'function', 'function': {
                        'name': wire_name(action['tool']),
                        'arguments': json.dumps(action['arguments'], ensure_ascii=False, sort_keys=True)}}]})
                continue
        if item.get('source') == 'tool_data':
            result.append({'role': 'tool', 'tool_call_id': item['call_id'], 'content': item['content']})
        else:
            result.append({'role': item['role'], 'content': item['content']})
    return result


def parse_decision(text, calls, tools, response_model):
    if calls:
        # The execution contract allows exactly one action per decision. Reject
        # batches rather than silently losing calls or executing unaudited work.
        if len(calls) != 1:
            raise ValueError('ONE_NATIVE_TOOL_CALL_REQUIRED')
        call_id, name, arguments = calls[0]
        names = {wire_name(tool['name']): tool['name'] for tool in tools}
        if name not in names:
            raise ValueError('UNKNOWN_NATIVE_TOOL')
        decision = ToolCall(call_id=call_id, tool=names[name], arguments=json.loads(arguments))
        return response_model.model_validate({'decision': decision})
    text = (text or '').strip()
    if not text:
        raise ValueError('EMPTY_NATIVE_DECISION')
    if text.startswith(('{', '```')):
        from backend.infrastructure.model_gateway.structured_json import parse_json_output
        return parse_json_output(text, response_model)
    return response_model.model_validate({'decision': FinalDecision(body=text)})
