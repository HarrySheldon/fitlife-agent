"""Official MCP transport over the reviewed, owner-bound tool executor.

Names and schemas stay registry-native. MCP metadata carries only a replay ID;
identity, task scope and runtime context are supplied by trusted application code.
"""
from __future__ import annotations

from copy import deepcopy
import json
import logging

from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolRequest, CallToolResult, ServerResult, TextContent, Tool, ToolAnnotations
from pydantic import ValidationError

from backend.agent.decision import ToolCall
from backend.agent.runtime import RuntimeControlError
from backend.agent.skills.catalog import SkillResourceError


class _MCPPrivacyFilter(logging.Filter):
    """The SDK's debug stream logging otherwise includes whole private requests."""
    def filter(self, record):
        # The v1 SDK client unfortunately uses the unqualified logger "client".
        # Leave unrelated libraries that happen to use it untouched.
        path = record.pathname.replace('\\', '/').casefold()
        if record.name == 'client' and not path.endswith('/mcp/client/session.py'):
            return True
        if record.name == 'root' and not path.endswith('/mcp/shared/session.py'):
            return True
        # This dependency logger may emit request reprs and exception messages.
        # Retain the event level but no unreviewed text, arguments or traceback.
        record.msg = 'MCP_TRANSPORT_EVENT'
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


def _protect_sdk_logs():
    for name in ('mcp.server.lowlevel.server', 'client', 'mcp.server.stdio',
                 'mcp.server.session', 'mcp.shared.session', 'mcp.shared.memory'):
        logger = logging.getLogger(name)
        if not any(isinstance(item, _MCPPrivacyFilter) for item in logger.filters):
            logger.addFilter(_MCPPrivacyFilter())
    # v1's shared receive loop calls logging.warning/debug/exception directly,
    # before any application handler can inspect malformed protocol messages.
    root = logging.getLogger()
    if not any(isinstance(item, _MCPPrivacyFilter) for item in root.filters):
        root.addFilter(_MCPPrivacyFilter())


def exported_tools(executor) -> tuple[Tool, ...]:
    return tuple(Tool(name=name, description=spec.describe()['description'],
        inputSchema=spec.describe()['parameters'],
        annotations=ToolAnnotations(readOnlyHint=spec.read_only, destructiveHint=False))
        for name, spec in sorted(executor.specs.items()))


def _result(observation) -> CallToolResult:
    # JSON conversion also makes date/tuple values portable over STDIO.
    payload = json.loads(json.dumps(observation, ensure_ascii=False, default=str))
    return CallToolResult(content=[TextContent(type='text', text=json.dumps(payload, ensure_ascii=False))],
                          structuredContent=payload, isError=payload.get('status') != 'ok')


def build_mcp_server(executor, context_provider) -> Server:
    """Build a server usable with server.run or run_stdio.

    context_provider is application-owned and must return this run's context.
    Transport arguments can never select an owner, task or runtime policy.
    """
    _protect_sdk_logs()
    server = Server('fitlife-tools')
    principal = executor.principal
    context = context_provider()
    # A request-local control exception must cross the SDK without the SDK's
    # generic exception-to-text conversion. In-process clients re-raise it.
    server.fitlife_control_error = None

    @server.list_tools()
    async def list_tools():
        try:
            executor.check_access()
            return list(exported_tools(executor))
        except Exception:
            return []

    # Pydantic validation belongs to ToolExecutor, including failed attempts.
    # SDK JSON-schema error text can otherwise echo private argument values.
    async def call_tool(name, arguments):
        call_id = None
        try:
            meta = server.request_context.meta
            call_id = getattr(meta, 'call_id', None) if meta else None
            call = ToolCall(call_id=call_id, tool=name, arguments=arguments)
            observation = await executor.execute(principal, call, context)
            if name not in executor.specs:
                observation = {**observation, 'tool': 'unregistered'}
            return _result(observation)
        except RuntimeControlError as error:
            server.fitlife_control_error = error
            return _result({'status': 'denied', 'code': error.code})
        except SkillResourceError as error:
            if str(error) == 'RESOURCE_VERSION_CHANGED':
                server.fitlife_control_error = error
            return _result({'status': 'denied', 'code': 'RESOURCE_UNAVAILABLE'})
        except ValidationError:
            return _result({'status': 'denied', 'code': 'INVALID_TOOL_ARGUMENTS'})
        except Exception:
            # Do not log or serialize exceptions, request data or trusted context.
            return _result({'status': 'denied', 'code': 'TOOL_REJECTED'})

    async def handle_call(request: CallToolRequest) -> ServerResult:
        # Register the typed protocol handler directly. The SDK call_tool
        # convenience decorator logs unknown names and echoes validation errors
        # before invoking application code; both can disclose untrusted input.
        return ServerResult(await call_tool(request.params.name, request.params.arguments or {}))

    server.request_handlers[CallToolRequest] = handle_call
    return server


async def run_stdio(executor, context_provider):
    """Serve the already authenticated executor over the official STDIO transport."""
    from mcp.server.stdio import stdio_server
    server = build_mcp_server(executor, context_provider)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


class FitLifeMCPToolClient:
    """Workflow adapter with the same reviewed state and evidence interface.

    Each call owns its SDK session, so no task-group lifetime leaks into the
    workflow and concurrent runs never exchange principal/context state.
    """
    def __init__(self, executor):
        self._executor = executor

    @property
    def principal(self): return self._executor.principal
    @property
    def specs(self): return self._executor.specs
    @property
    def observations(self): return self._executor.observations
    @property
    def knowledge_evidence(self): return self._executor.knowledge_evidence
    @property
    def attempts(self): return self._executor.attempts
    @property
    def executions(self): return self._executor.executions
    @property
    def denials(self): return self._executor.denials
    @property
    def cache_hits(self): return self._executor.cache_hits
    @property
    def session(self): return self._executor.session

    def check_access(self): return self._executor.check_access()
    def evidence(self, reference): return self._executor.evidence(reference)
    def export_tools(self): return exported_tools(self._executor)

    def tool_descriptions(self):
        return tuple({'name': tool.name, 'description': tool.description,
            'parameters': tool.inputSchema, 'read_only': tool.annotations.readOnlyHint}
            for tool in self.export_tools())

    async def prefetch(self, principal, resource_id, context):
        return await self.execute(principal, ToolCall(call_id=f'prefetch:{resource_id}',
            tool='resources.read', arguments={'resource_id': resource_id}), context)

    async def execute(self, principal, call, context):
        if principal != self.principal:
            raise PermissionError('OWNER_MISMATCH')
        server = build_mcp_server(self._executor, lambda: context)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(call.tool, call.arguments, meta={'call_id': call.call_id})
        error = server.fitlife_control_error
        if error is not None:
            raise error
        return deepcopy(result.structuredContent)
