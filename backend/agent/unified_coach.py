"""One bounded decision maker. Domain operations live behind deterministic tools."""
from copy import deepcopy
from dataclasses import replace
import json
from pydantic import ValidationError
from backend.agent.checkpoints import restore_workflow_checkpoint
from backend.agent.context_builder import build_context, serialized
from backend.agent.context_policy import ContextPolicyConfig, organize_rear
from backend.agent.coach_delivery import review_delivery, answer_contract
from backend.agent.contracts import AgentResult
from backend.agent.decision import AskDecision, ToolCall, DecisionEnvelope
from backend.agent.runtime import BudgetExceeded
from backend.agent.safety import check_input
from backend.agent.tools.registry import tool_descriptions
from backend.agent.skills.catalog import SkillResourceError
from backend.agent.task_session import AdviceSession
from backend.agent.workflow import verify_guard_steps
from backend.safety.context import sanitize_context
from backend.safety.gate import default_pack
from backend.domain.coach_answer import limits_for_or_default, output_token_limit


class UnifiedCoachWorkflow:
    def __init__(self, gateway, executor, *, review_gateway=None, review_mode='off', session=None,
                 context_policy=None, dependency_version_provider=None):
        self.gateway, self.executor = gateway, executor
        self.review_gateway, self.review_mode = review_gateway, review_mode
        # Plain advice is the default: no task, no rounds, no receipt.
        self.session = session or AdviceSession()
        # Reference is the default: it is the baseline the optimisation is
        # measured against, so a caller has to choose the other side explicitly.
        self.context_policy = context_policy or ContextPolicyConfig()
        self.dependency_version_provider = dependency_version_provider

    def _dependency_versions(self, domains) -> dict[str, str]:
        if self.dependency_version_provider is None:
            return {}
        return {
            str(domain): str(self.dependency_version_provider(domain))
            for domain in sorted(domains)
        }

    async def _prefetch(self, principal, plan, request, context):
        """Attach published resources the trusted action is known to need.

        A resource that cannot be read is not substituted: the run simply falls
        back to discovering it, which is what it did before this existed.
        """
        added = []
        for resource_id in plan.resource_ids:
            observation = await self.executor.prefetch(principal, resource_id, context)
            if observation.get('status') != 'ok':
                continue
            added.append({'role': 'user', 'source': 'prefetched_resource',
                          'content': serialized(observation), 'call_id': observation['call_id'],
                          'tool': observation['tool'], 'status': 'ok',
                          'source_version': observation.get('source_version'),
                          'required_domains': list(observation.get('required_domains') or [])})
        if not added:
            return request
        # Placed after the history and before the current request, so the stable
        # prefix, the question and the runtime frame keep their positions.
        cut = next((index for index in range(len(request.messages) - 1, -1, -1)
                    if request.messages[index].get('source') == 'current_request'),
                   len(request.messages))
        return replace(request, messages=(*request.messages[:cut], *added, *request.messages[cut:]))

    async def execute(self, command, context):
        # Select once per run; never let model data alter the transport boundary.
        from backend.config import get_settings
        from backend.agent.tools.mcp_bridge import FitLifeMCPToolClient
        if get_settings().agent_mcp_bridge_enabled and not isinstance(self.executor, FitLifeMCPToolClient):
            self.executor = FitLifeMCPToolClient(self.executor)
        await context.step('input_guard', lambda: check_input(command.question))
        principal = self.executor.principal
        if command.user_id != principal.owner_id:
            raise PermissionError('OWNER_MISMATCH')
        policy = self.context_policy
        plan = policy.plan_for(command)
        descriptions = (self.executor.tool_descriptions() if isinstance(self.executor, FitLifeMCPToolClient)
                        else tool_descriptions(self.executor.specs))
        request = build_context(principal, command, descriptions)
        if plan.resource_ids:
            request = await self._prefetch(principal, plan, request, context)
        before_run = getattr(self.session, 'before_run', None)
        if before_run is not None:
            await before_run(context)
        context.set_model_metadata(provider=getattr(self.gateway, 'provider', None), model=self.gateway.model)
        failures = protocol_failures = 0
        citation_repairs = 0
        read_access_request = []
        recorded_tool_calls: list[dict] = []
        start_decision_index = 1
        frozen_summaries = {}
        compaction_count = compaction_failures = 0
        as_of = next(json.loads(item['content'])['as_of'] for item in request.messages
                     if item.get('source') == 'runtime_state')

        raw_checkpoint = getattr(context, 'initial_checkpoint', None)
        if isinstance(raw_checkpoint, dict) and raw_checkpoint.get('schema_version') == 2:
            ckpt = restore_workflow_checkpoint(raw_checkpoint)
            if ckpt.principal_owner_id != principal.owner_id:
                raise PermissionError('CHECKPOINT_SCOPE_MISMATCH')
            if not set(ckpt.authorized_domains) <= set(principal.authorized_domains):
                raise PermissionError('CHECKPOINT_SCOPE_MISMATCH')
            if ckpt.policy_version != policy.version:
                raise PermissionError('CHECKPOINT_POLICY_MISMATCH')

            live_versions = self._dependency_versions(principal.authorized_domains)
            invalidated_domains = {
                domain
                for domain, saved_ver in ckpt.dependency_versions.items()
                if domain in live_versions and live_versions[domain] != saved_ver
            }
            # Only public discovery/catalog observations are eligible. Do not
            # restore stale summaries after any dependency invalidation.
            if not invalidated_domains and policy.organizes:
                eligible_ids = {entry.call_id for entry in ckpt.cached_tool_calls
                    if entry.tool in {'skills.search', 'catalog.search_foods', 'catalog.search_exercises'}
                    and entry.observation.get('status') == 'ok'}
                frozen_summaries.update({key: value for key, value in ckpt.frozen_summaries.items()
                                         if key in eligible_ids})
                compaction_count = ckpt.compaction_count
            for rev_idx, entry in enumerate(ckpt.cached_tool_calls, start=1):
                call = ToolCall(call_id=entry.call_id, tool=entry.tool, arguments=entry.arguments)
                if set(entry.required_domains) & invalidated_domains:
                    observation = await self.executor.execute(principal, call, context)
                    after_tool = getattr(self.session, 'after_tool', None)
                    if after_tool is not None:
                        await after_tool(context, observation)
                else:
                    observation = deepcopy(entry.observation)
                    self.executor.observations[entry.call_id] = deepcopy(observation)
                if not observation.get('public'):
                    payload, _ = await context.step('context_guard', lambda obs=observation: sanitize_context(
                        obs, default_pack(), scan_all=True))
                else:
                    payload = observation
                    await context.step('context_guard', lambda: None)
                request = replace(request, messages=(*request.messages,
                    {'role': 'assistant', 'content': call.model_dump_json(), 'source': 'agent_action', 'restored': True},
                    {'role': 'user', 'content': frozen_summaries.get(call.call_id, serialized(payload)),
                     'source': 'tool_data',
                     'restored': True,
                     **({'compacted': True} if call.call_id in frozen_summaries else {}),
                     'revision': rev_idx, 'call_id': call.call_id,
                     'tool': call.tool, 'status': observation.get('status', 'ok'),
                     'source_version': observation.get('source_version'),
                     'required_domains': list(observation.get('required_domains') or [])}))
                recorded_tool_calls.append({
                    'call_id': call.call_id,
                    'tool': call.tool,
                    'arguments': dict(call.arguments),
                    'observation': deepcopy(observation),
                    'required_domains': [d for d in (observation.get('required_domains') or []) if d in {'profile', 'training', 'diet'}],
                    'source_version': str(observation.get('source_version')) if observation.get('source_version') is not None else None,
                })
            start_decision_index = min(12, ckpt.step_index + 1)

        for decision_index in range(start_decision_index, 13):
            context.raise_if_cancelled()
            self.executor.check_access()
            frame = self.session.before_decision()
            if frame.phase != 'advice':
                request = replace(request, messages=(*request.messages, {
                    'role': 'user', 'source': 'task_state',
                    'content': serialized({'revision': frame.revision, 'phase': frame.phase,
                                           'state': dict(frame.state)})}))
            if policy.organizes and compaction_failures < 2:
                # Bounded organisation of the rear only: the bodies of older
                # observations give way, their identity does not.
                try:
                    organized = organize_rear(request.messages, max_chars=policy.max_chars,
                        high_watermark=policy.high_watermark, threshold_chars=policy.summary_threshold_chars,
                        existing_cache=frozen_summaries)
                except (ValueError, TypeError, RecursionError):
                    compaction_failures += 1
                else:
                    if organized != request.messages:
                        compaction_count += 1
                    request = replace(request, messages=organized)
                    compaction_failures = 0
            loaded_skills = tuple(sorted({item['data']['resource_id'] for item in self.executor.observations.values()
                if item['tool'] == 'resources.read' and item['status'] == 'ok'}))
            request = replace(request, status_bar={
                'decision_step': decision_index, 'max_steps': 12,
                'tool_calls_used': self.executor.attempts,
                'remaining_token_budget': max(0, context.policy.budget.max_tokens - context.tokens - context.output_tokens),
                'loaded_skills': loaded_skills, 'authorized_domains': tuple(sorted(principal.authorized_domains)),
                'compaction_count': compaction_count, 'as_of': as_of})
            context.consume_context(request.instructions + serialized(request.tool_descriptions) + serialized(request.messages)
                                    + serialized(dict(request.status_bar)))
            estimate_continuation = getattr(self.gateway, 'estimate_continuation_tokens', None)
            if callable(estimate_continuation):
                context.consume_context_tokens(estimate_continuation(request, context.token_estimator))
            # Input accounting has reserved the frame using the larger pre-input
            # remaining value; reporting the smaller remainder is conservative.
            request = replace(request, status_bar={**request.status_bar,
                'remaining_token_budget': max(0, context.policy.budget.max_tokens - context.tokens - context.output_tokens)})
            action = command.coach_action
            if not action and 'training' in self.executor.principal.authorized_domains:
                action = 'training_plan_advice'
            remaining = context.policy.budget.max_tokens - context.tokens - context.output_tokens
            if remaining <= 0:
                raise BudgetExceeded('Agent output budget exhausted')
            request = replace(request, max_output_tokens=min(remaining,
                output_token_limit(limits_for_or_default(action, command.answer_mode or 'brief'))))
            def progress():
                context.record('AGENT_PROGRESS', context, {
                    'decision_count': decision_index, 'protocol_failures': protocol_failures,
                    'context_chars': len(request.instructions + serialized(request.tool_descriptions) + serialized(request.messages)),
                    'loaded_skill_ids': sorted({item['data']['resource_id'] for item in self.executor.observations.values()
                        if item['tool'] == 'resources.read' and item['status'] == 'ok'}),
                })
            progress()
            status_snapshot = {'role': 'user', 'source': 'status_bar', 'content': serialized(
                {'status_bar': dict(request.status_bar)})}
            status_recorded = False
            try:
                def decide():
                    # Recheck after Runtime's worker queue, immediately before
                    # forwarding already-read private observations to a provider.
                    self.executor.check_access()
                    # A permission revoked while waiting must be caught before
                    # the trusted state this round was built on is used.
                    latest = self.session.before_decision()
                    if latest.revision != frame.revision or latest.phase != frame.phase:
                        raise PermissionError('TASK_STATE_CHANGED')
                    return self.gateway.decide(request)
                response = await context.tool('agent_decision_model', 'safe', decide)
                request = replace(request, messages=(*request.messages, status_snapshot))
                status_recorded = True
                decision = DecisionEnvelope.model_validate({'decision': response.decision}).decision
                context.consume_output(DecisionEnvelope(decision=decision).model_dump_json())
                # Observation only: a session never turns model text into a grant.
                self.session.after_decision(decision)
            except (ValidationError, ValueError) as error:
                if isinstance(error, SkillResourceError):
                    raise
                protocol_failures += 1
                progress()
                failures += 1
                if failures >= 2:
                    raise ValueError('AGENT_PROTOCOL_FAILED') from None
                if not status_recorded:
                    request = replace(request, messages=(*request.messages, status_snapshot))
                request = replace(request, messages=(*request.messages, {
                    'role': 'user', 'source': 'protocol_error', 'content': 'INVALID_DECISION_SCHEMA'}))
                continue
            if isinstance(decision, ToolCall):
                observation = await self.executor.execute(principal, decision, context)
                after_tool = getattr(self.session, 'after_tool', None)
                if after_tool is not None:
                    await after_tool(context, observation)
                permission_required = observation.get('code') == 'READ_PERMISSION_REQUIRED'
                failures = 0 if permission_required else failures + 1 if observation['status'] != 'ok' else 0
                if failures >= 2:
                    raise ValueError('AGENT_ACTION_FAILED')
                # Published Skills are workflow instructions of lower authority.
                # User records/knowledge are data, sanitized at each model ingress.
                payload = observation
                # The tool's declared effect decides whether its output must be
                # sanitized; the loop does not keep a list of tool names.
                if not observation.get('public'):
                    payload, _ = await context.step('context_guard', lambda: sanitize_context(
                        observation, default_pack(), scan_all=True))
                else:
                    await context.step('context_guard', lambda: None)
                request = replace(request, messages=(*request.messages,
                    {'role': 'assistant', 'content': decision.model_dump_json(), 'source': 'agent_action'},
                    {'role': 'user', 'content': serialized(payload), 'source': 'tool_data',
                     'revision': decision_index, 'call_id': decision.call_id,
                     'tool': decision.tool, 'status': observation.get('status', 'ok'),
                     'source_version': observation.get('source_version'),
                     'required_domains': list(observation.get('required_domains') or [])}))
                if permission_required:
                    read_access_request = observation['required_domains']
                    if command.language == 'zh-CN':
                        names = '、'.join({'profile':'基本目标档案','training':'训练','diet':'饮食'}[domain] for domain in read_access_request)
                        question = f'分析需要参考你的{names}记录。是否允许本次读取？请在输入框上方选择对应记录后发送；也可以只请求不读取记录的一般建议。'
                    else:
                        names = ' and '.join(read_access_request)
                        question = f'This analysis needs your {names} records. To allow this turn to read them, select the records above the input and send again, or ask for general advice without records.'
                    decision = AskDecision(question=question)
                else:
                    if observation.get('status') == 'ok':
                        recorded_tool_calls.append({
                            'call_id': decision.call_id,
                            'tool': decision.tool,
                            'arguments': dict(decision.arguments),
                            'observation': deepcopy(observation),
                            'required_domains': [d for d in (observation.get('required_domains') or []) if d in {'profile', 'training', 'diet'}],
                            'source_version': str(observation.get('source_version')) if observation.get('source_version') is not None else None,
                        })
                        if getattr(context, 'checkpoint_store', None) is not None and getattr(context, 'save_checkpoint', None) is not None:
                            context.save_checkpoint(
                                f'round_{decision_index}',
                                {
                                    'schema_version': 2,
                                    'stage': 'tool_round',
                                    'step_index': decision_index,
                                    'principal_owner_id': principal.owner_id,
                                    'authorized_domains': sorted(principal.authorized_domains),
                                    'policy_version': policy.version,
                                    'completed_steps': list(context.completed_steps),
                                    'dependency_versions': self._dependency_versions(principal.authorized_domains),
                                    'cached_tool_calls': deepcopy(recorded_tool_calls),
                                    'frozen_summaries': dict(frozen_summaries),
                                    'compaction_count': compaction_count,
                                },
                                step_index=decision_index,
                                checkpoint_kind='step',
                            )
                    continue
            await context.step('context_guard', lambda: None)
            try:
                answer, verdict = await context.step('safety_reviewer', lambda: review_delivery(
                    decision, self.executor, command, context, gateway=self.review_gateway, mode=self.review_mode))
            except ValueError as error:
                if str(error) != 'INVALID_KNOWLEDGE_CITATION':
                    raise
                citation_repairs += 1
                if citation_repairs > 1:
                    from backend.domain.errors import ApplicationError
                    raise ApplicationError(code='KNOWLEDGE_CITATION_INVALID', status_code=502,
                        processing_mode='agent', message=(
                            '无法验证回答引用，本次回答未发布。请补充问题后重试。' if command.language == 'zh-CN'
                            else 'The answer citations could not be verified. The answer was withheld; please clarify and try again.')) from None
                rejected_draft, _ = await context.step('context_guard', lambda: sanitize_context(
                    {'rejected_draft': {'trust': 'untrusted', 'decision': decision.model_dump()}},
                    default_pack(), scan_all=True))
                request = replace(request, messages=(*request.messages,
                    {'role': 'user', 'source': 'rejected_draft', 'content': serialized(rejected_draft)},
                    {'role': 'user', 'source': 'citation_error', 'content':
                     'INVALID_KNOWLEDGE_CITATION. Cite only evidence_id values returned by knowledge.search '
                     'and include their call_id in evidence_refs. Without evidence do not claim source support. '
                     'Correct the answer or ask a clarifying question. One correction is permitted.'}))
                continue
            verify_guard_steps(self, tuple(context.completed_steps))
            context.raise_if_cancelled()
            refs = getattr(decision, 'evidence_refs', [])
            sources = []
            for reference in refs:
                observation = self.executor.evidence(reference)
                if observation['tool'] == 'knowledge.search':
                    # A source name alone cannot be checked against an answer. Carry the
                    # evidence id, chunk id and release so a citation is locatable and a
                    # claim about it is falsifiable.
                    sources.extend(
                        {
                            'source': item.get('source', ''),
                            'heading': item.get('heading', ''),
                            'evidence_id': item.get('evidence_id'),
                            'chunk_id': item.get('chunk_id'),
                            'release_id': item.get('release_id'),
                        }
                        for item in observation['data']
                    )
            metadata = {
                'scope': 'in_scope', 'llm_used': True, 'llm_answer_used': True,
                'agent_mode': 'unified', 'answer_contract': answer_contract(decision, self.executor, command),
                'answer_language': command.language or 'en-US', 'answer_mode': command.answer_mode or 'brief',
                'decision_count': decision_index, 'tool_attempts': self.executor.attempts,
                'tool_executions': self.executor.executions, 'tool_denials': self.executor.denials,
                'cache_hits': self.executor.cache_hits, 'protocol_failures': protocol_failures,
                'tool_calls': list(context.completed_tools), 'safety_outcome': verdict.outcome,
                'review_mode': self.review_mode,
                'read_access_request': read_access_request,
                'context_policy_version': policy.version,
                'context_prefetched_resources': list(plan.resource_ids),
                'loaded_skill_ids': sorted({item['data']['resource_id'] for item in self.executor.observations.values()
                    if item['tool'] == 'resources.read' and item['status'] == 'ok'}),
            }
            result = AgentResult(answer, 'coach_advice', metadata, {}, tuple(sources), context.model or self.gateway.model)
            # The receipt is built by the session from persisted state, not by the
            # model, and is only present when a task actually produced one. An
            # answer the reviewer did not allow does not publish a candidate: the
            # task would otherwise look confirmable through text alone.
            receipt = self.session.before_delivery(decision) if verdict.outcome == 'allow' else {}
            return replace(result, task_receipt=dict(receipt)) if receipt else result
        raise BudgetExceeded('Agent decision budget exhausted')
