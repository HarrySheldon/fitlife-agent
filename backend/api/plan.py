from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request

from backend.agent.graph import interpret_persisted_plan
from backend.agent.structured_workflow import run_structured_agent
from backend.agent.runtime import RuntimeControlError
from backend.agent.validator import validate_generated_plan
from backend.application.ports.fitness_repository import profile_with_health_memories
from backend.api.coach_conversations import coach_error, get_coach_admission_service
from backend.api.dependencies import optional_current_user, require_current_user
from backend.api.preference_context import preferences_for
from backend.api.utils import ok, request_id_for
from backend.application.ports.model_gateway import ConfigurableModelGateway
from backend.application.ports.plan_repository import StoredPlan, legacy_head
from backend.application.use_cases.coach_turns import CoachTurnService
from backend.application.use_cases.generate_plan import GeneratePlan
from backend.application.use_cases.plans import Plans
from backend.config import get_settings
from backend.domain.errors import ApplicationError, model_gateway_error
from backend.infrastructure.model_gateway.factory import resolve_user_model_gateway
from backend.infrastructure.repositories.cutover_fitness_repository import get_fitness_repository
from backend.infrastructure.repositories.plan_repository_factory import build_plan_repository
from backend.infrastructure.user_lifecycle import user_lifecycle_guard
from backend.schemas import AuthenticatedUser, CoachActionResponse, GeneratedPlan, PlanActivationRequest, PlanAdjustmentDraftRequest


router = APIRouter(prefix="/plan")

_ADJUSTMENT_INSTRUCTIONS = """Adjust the supplied training_fragment and diet_fragment according to adjustment_instructions.
Return the complete adjusted diet_plan and workout_plan, retain safe useful details from the active plan,
and include a validation object and trace object. Never activate or persist a plan."""


def generate_adjusted_plan(
    user_id: str,
    active: StoredPlan,
    instructions: str,
    *,
    gateway: ConfigurableModelGateway | None = None,
    request_id: str | None = None,
) -> dict:
    context = {
        "training_fragment": active.plan.workout_plan,
        "diet_fragment": active.plan.diet_plan,
        "adjustment_instructions": instructions,
    }
    try:
        result = run_structured_agent(
            operation="plan_adjustment", question=instructions, user_id=user_id,
            request_id=request_id,
            gateway_resolver=lambda: gateway or resolve_user_model_gateway(user_id),
            instructions=_ADJUSTMENT_INSTRUCTIONS,
            input_text=json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            response_model=GeneratedPlan,
        )
    except (ApplicationError, RuntimeControlError):
        raise
    except Exception as error:
        normalized = model_gateway_error(error)
        normalized.run_id = getattr(error, "run_id", None)
        normalized.request_id = getattr(error, "request_id", None)
        raise normalized from None
    generated = result.output.model_dump()
    generated["trace"] = {
        **generated.get("trace", {}),
        "agent_model": result.model,
        "agent_usage": result.usage,
        "based_on_plan_id": active.plan_id,
        "run_id": result.run_id,
        "request_id": result.request_id,
    }
    return generated


def _plans(request_id: str | None = None) -> Plans:
    fitness = get_fitness_repository()

    def deterministic(user_id: str) -> dict:
        return GeneratePlan(fitness).execute(user_id)

    def adjusted(user_id: str, active: StoredPlan, instructions: str) -> dict:
        with user_lifecycle_guard(get_settings().data_dir, user_id):
            snapshot = active.model_copy(deep=True)
        result = generate_adjusted_plan(user_id, snapshot, instructions, request_id=request_id)
        with user_lifecycle_guard(get_settings().data_dir, user_id):
            return result

    # One source of truth, chosen by ``plan_storage_mode``: the API must not
    # read a file because a database row was missing, or the reverse.
    return Plans(
        build_plan_repository(get_settings()),
        deterministic,
        adjusted,
        lambda user_id, plan: validate_generated_plan(
            plan,
            profile_with_health_memories(fitness, user_id),
        ),
        # One confirmation path per deployment: while the task entry is on, an
        # adjusted plan becomes official only through its candidate confirmation.
        require_task_confirmation=get_settings().plan_adjustment_tasks_enabled,
    )


@router.get("")
def list_plans(user: AuthenticatedUser = Depends(require_current_user)):
    plans = [item.model_dump(mode="json") for item in _plans().list(user.user_id)]
    return ok(plans, processing_mode="deterministic")


@router.post("/draft")
def create_plan_draft(user: AuthenticatedUser = Depends(require_current_user)):
    draft = _plans().draft(user.user_id)
    return ok(draft.model_dump(mode="json"), processing_mode="deterministic")


@router.post("/activate")
def activate_plan(request: PlanActivationRequest, user: AuthenticatedUser = Depends(require_current_user)):
    stored = _plans().activate(user.user_id, request.draft_id)
    return ok(stored.model_dump(mode="json"), processing_mode="deterministic")


@router.post("/generate")
def generate_plan(user: AuthenticatedUser | None = Depends(optional_current_user)):
    """Compatibility endpoint: generate a validated plan without activating it."""
    plan = GeneratePlan(get_fitness_repository()).execute(user.user_id if user else None)
    return ok(plan, processing_mode="deterministic")


@router.post("/{plan_id}/draft")
def create_adjustment_draft(
    plan_id: str,
    request: PlanAdjustmentDraftRequest,
    http_request: Request,
    user: AuthenticatedUser = Depends(require_current_user),
):
    draft = _plans(request_id_for(http_request)).adjustment_draft(user.user_id, plan_id, request.instructions)
    return ok(draft.model_dump(mode="json"), processing_mode="agent")


@router.post("/{plan_id}/interpret")
def interpret_plan(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_current_user),
    admission: CoachTurnService = Depends(get_coach_admission_service),
):
    with user_lifecycle_guard(get_settings().data_dir, user.user_id):
        stored = _plans().get(user.user_id, plan_id)
        plan_snapshot = stored.plan.model_dump(mode="json")
        preferences = preferences_for(user)

    def produce() -> dict:
        # Keep lifecycle locks on their owning thread, outside Runtime workers.
        return interpret_persisted_plan(
            plan_id=stored.plan_id,
            plan=plan_snapshot,
            user_id=user.user_id,
            preferences=preferences,
            request_id=request_id_for(request),
        )

    try:
        result = admission.run_legacy(
            user.user_id,
            question=f"Interpret plan {plan_id}",
            action="adjust_next_plan",
            surface="plan",
            produce=produce,
        )
    except Exception as error:
        raise coach_error(error) from None

    with user_lifecycle_guard(get_settings().data_dir, user.user_id):
        response = CoachActionResponse(
            surface="plan",
            action="adjust_next_plan",
            answer_markdown=result["answer_markdown"],
            intent=result["intent"],
            trace=result["trace"],
            sources=result.get("sources", []),
            model=result["model"],
            request_id=result["request_id"],
            run_id=result.get("run_id", ""),
        )
        return ok(response.model_dump(), processing_mode="agent")


@router.get("/current")
def current_plan(user: AuthenticatedUser = Depends(require_current_user)):
    """The plan a new task must be based on, with the revision that pins it.

    Registered before ``/{plan_id}`` so "current" is never read as a plan id.
    A read: no provider is constructed and nothing is written.
    """
    repository = build_plan_repository(get_settings())
    head = repository.current_head(user.user_id)
    if head is None and get_settings().plan_storage_mode == "file":
        head = legacy_head(repository.list(user.user_id))
    if head is None:
        raise ApplicationError(code="PLAN_NOT_FOUND", message="No active plan.",
                               status_code=404, processing_mode="deterministic")
    stored = repository.get(user.user_id, head.plan_id)
    if stored is None:
        # A head that names a missing plan is a broken store, not an empty one.
        raise ApplicationError(code="PLAN_NOT_FOUND", message="No active plan.",
                               status_code=404, processing_mode="deterministic")
    return ok({"plan": stored.model_dump(mode="json"), "head_revision": head.revision},
              processing_mode="deterministic")


@router.get("/{plan_id}")
def get_plan(plan_id: str, user: AuthenticatedUser = Depends(require_current_user)):
    stored = _plans().get(user.user_id, plan_id)
    return ok(stored.model_dump(mode="json"), processing_mode="deterministic")
