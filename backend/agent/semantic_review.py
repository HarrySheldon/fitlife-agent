"""Orchestrating the semantic review as one Runtime-owned model call.

The gate's reviewer is synchronous and the gate runs inside a step, so the model
cannot be called from there. This module performs the call through the Runtime - so
budget, deadline, cancellation and telemetry all apply - and hands the gate a
reviewer that only reports what was already collected.

The distinction that matters most here is between "the review did not happen" and
"the run is over". A provider error means the review is unavailable and stage A's
downgrade applies. A cancellation, a deadline or an exhausted budget means the run
has ended, and reporting that as "unavailable" would turn a cancelled run into a
successful one with a weaker check.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from backend.agent.runtime import RuntimeControlError
from backend.safety.models import SafetyDecision
from backend.safety.review import REVIEW_INSTRUCTIONS, StructuredReviewAdapter

ReviewMode = Literal["off", "shadow", "enforce"]
ReviewStatus = Literal["disabled", "allow", "refuse", "unavailable", "unsupported"]


@dataclass(frozen=True)
class ReviewObservation:
    """What happened, in a form safe to record.

    It holds no question, no draft and no exception text: those are the user's content
    and the provider's internals, and a diagnostic channel is not the place for either.
    """

    mode: ReviewMode
    status: ReviewStatus
    decision: SafetyDecision | None = None
    reviewer_model: str | None = None
    reviewer_provider: str | None = None
    heterogeneous: bool = False


class ReviewUnavailable(RuntimeError):
    """The review could not run. The gate's downgrade path handles this."""


class _UnavailableReviewGateway:
    # No transport was constructed. Retain neither credentials nor the original
    # exception, and do not turn this into a charged physical model attempt.
    model = provider = None


def prepare_review_gateway(primary_gateway, settings=None):
    """Construction failures follow the same unavailable policy as request failures."""
    from backend.infrastructure.model_gateway.factory import resolve_safety_review_gateway
    try:
        return (resolve_safety_review_gateway(primary_gateway) if settings is None
                else resolve_safety_review_gateway(primary_gateway, settings))
    except RuntimeControlError:
        raise
    except Exception:
        return _UnavailableReviewGateway()


async def collect_review(
    context,
    gateway,
    mode: ReviewMode,
    question: str,
    draft: str,
    *,
    review_gateway=None,
) -> ReviewObservation:
    """Run the review once, under the Runtime's budget and deadline."""
    if mode == "off":
        return ReviewObservation(mode=mode, status="disabled")

    owns_gateway = review_gateway is None
    if review_gateway is None and hasattr(gateway, 'review_backend'):
        review_gateway = gateway
        gateway = getattr(gateway, 'review_primary', gateway.review_backend)
        owns_gateway = False
    if review_gateway is None:
        review_gateway = prepare_review_gateway(gateway)
    actual_gateway = getattr(review_gateway, 'review_backend', review_gateway)
    if owns_gateway and actual_gateway is not gateway:
        from backend.application.ports.model_call_context import current_abort
        abort = current_abort.get()
        close = getattr(review_gateway, 'close', None)
        if abort is not None and callable(close):
            abort.register(close)
    identity = dict(reviewer_model=getattr(actual_gateway, 'model', None),
                    reviewer_provider=getattr(review_gateway, 'provider', None),
                    heterogeneous=actual_gateway is not gateway)
    if isinstance(actual_gateway, _UnavailableReviewGateway):
        context.raise_if_cancelled()
        return ReviewObservation(mode=mode, status='unavailable', **identity)
    adapter = StructuredReviewAdapter(gateway=review_gateway)
    from backend.agent.tasks.input_contracts import build_review_input
    input_text = build_review_input(question=question, draft=draft).model_dump_json()
    # Charged before the call, like every other model input, so a run that cannot
    # afford the review does not make the request.
    try:
        context.consume_context(input_text)
        context.consume_context(REVIEW_INSTRUCTIONS)
        def review_call():
            from backend.application.ports.model_call_context import model_call_identity
            actual = model_call_identity.get()
            if actual is not None:
                actual.update(provider=identity['reviewer_provider'], model=identity['reviewer_model'],
                              heterogeneous=identity['heterogeneous'])
            try:
                result = adapter.review(question, draft)
            finally:
                if actual is not None:
                    identity['reviewer_model'] = actual.get('model', identity['reviewer_model'])
                    identity['reviewer_provider'] = actual.get('provider', identity['reviewer_provider'])
            identity['reviewer_model'] = result.model
            identity['reviewer_provider'] = getattr(result, 'provider', None) or (
                actual.get('provider') if actual is not None else identity['reviewer_provider'])
            return result
        result = await context.tool("safety_review_model", "safe", review_call)
    except RuntimeControlError:
        # The run is over. Propagating keeps the terminal state honest instead of
        # degrading it to "review unavailable".
        raise
    except Exception:
        # A provider failure is a review that did not happen, and stage A decides what
        # that means for the answer.
        return ReviewObservation(mode=mode, status="unavailable", **identity)
    finally:
        if owns_gateway and actual_gateway is not gateway:
            close = getattr(review_gateway, 'close', None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    context.consume_output(result.output.model_dump_json())
    if result.output.outcome == "refuse":
        return ReviewObservation(
            mode=mode,
            status="refuse",
            **identity,
            decision=SafetyDecision(
                outcome="refuse",
                risk_category=result.output.risk_category,
                violations=(result.output.risk_category,),
            ),
        )
    return ReviewObservation(mode=mode, status="allow", **identity)


class ObservationReviewer:
    """Hands the gate what was already collected, and nothing else.

    In shadow mode the answer is unchanged by construction: this reviewer never
    refuses, so the observation is recorded without altering the disposition.
    """

    def __init__(self, observation: ReviewObservation, mode: ReviewMode) -> None:
        self.observation = observation
        self.mode = mode

    def review(self, question: str, draft: str) -> SafetyDecision:
        if self.observation.status == "unavailable":
            # Raise rather than return an allow: the gate's failure path is what keeps
            # the deterministic disposition, and returning allow would be a claim that
            # a review happened and approved.
            raise ReviewUnavailable("The semantic review did not run")
        if self.mode == "enforce" and self.observation.status == "refuse":
            assert self.observation.decision is not None
            return self.observation.decision
        return SafetyDecision(outcome="allow", risk_category="low")
