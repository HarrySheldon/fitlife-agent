"""The published tool set: reviewed once, fixed for the process.

There is deliberately no ``register`` function. A tool becomes available by being
listed here and passing review, not by being installed at runtime, so nothing a
model says can widen the set.
"""
from backend.agent.tools.contracts import (
    SkillSearchArgs, ResourceReadArgs, QueryArgs, KnowledgeSearchArgs, CalculateArgs,
    CatalogFoodSearchArgs, CatalogExerciseSearchArgs, ProgressQueryArgs,
)
from backend.agent.plan_adjustment.tools import PLAN_TOOL_SPECS
from backend.agent.tools.handlers import (
    PROFILE_FIELDS, calculate, search_public_foods, search_public_exercises,
)
from backend.agent.tools.spec import ToolSpec


def _query_domains(args: QueryArgs) -> frozenset[str]:
    required = {args.domain}
    if args.domain == "profile":
        # A profile field belongs to the domain that owns it, so asking for a
        # diet target requires the diet grant even though the row is "profile".
        required = {PROFILE_FIELDS.get(field, "invalid") for field in args.fields}
    return frozenset(required)


def _calculate_domains(args: CalculateArgs) -> frozenset[str]:
    if args.operation == "validate_training":
        return frozenset()
    return frozenset({"training" if args.operation == "workout_analysis" else "diet"})


def _progress_domains(args: ProgressQueryArgs) -> frozenset[str]:
    if args.aspect == "body_trend":
        return frozenset({"profile"})
    if args.aspect == "training_context":
        return frozenset({"profile", "training"})
    return frozenset({"training"})


SPECS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            name="skills.search",
            description="Find published coaching methods.",
            when_to_use="choosing a method", when_not_to_use="reading personal records",
            examples=({'query': 'training plan'},),
            args_model=SkillSearchArgs,
            effect="public_read",
            handler=lambda args, ctx: ctx.catalog.search(args.query, args.limit),
            cacheable=True,
        ),
        ToolSpec(
            name="resources.read",
            description="Read one discovered, release-pinned Skill resource.",
            when_to_use="loading a selected method", when_not_to_use="reading arbitrary files",
            examples=({'resource_id': 'skill:training-plan'},),
            args_model=ResourceReadArgs,
            effect="public_read",
            handler=lambda args, ctx: ctx.catalog.read(args.resource_id),
        ),
        ToolSpec(
            name="fitness.query",
            description="Read authorized owner records in a bounded date range. Profile field health_memories returns active declared health restrictions without source notes; requires profile permission.",
            when_to_use="facts are needed", when_not_to_use="permission is absent",
            examples=({'domain': 'training', 'fields': ['exercise'], 'start_date': '2026-11-01', 'end_date': '2026-11-07'},),
            args_model=QueryArgs,
            effect="private_read",
            required_domains=_query_domains,
            handler=lambda args, ctx: ctx.reads.query(args, ctx.domains),
        ),
        ToolSpec(
            name="knowledge.search",
            description="Search local guidance with run-bound citations.",
            when_to_use="supporting advice", when_not_to_use="looking up personal facts",
            examples=({'query': 'recovery', 'scope': 'training'},),
            args_model=KnowledgeSearchArgs,
            effect="public_read",
            # Local knowledge only: health records never leave for a remote
            # embedding or search request.
            handler=lambda args, ctx: ctx.retriever(args.query, args.top_k, scope=args.scope),
        ),
        ToolSpec(
            name="fitness.calculate",
            description="Analyze returned evidence or validate proposed exercises.",
            when_to_use="approved calculations are needed", when_not_to_use="inventing measurements",
            examples=({'operation': 'workout_analysis', 'input_ref': 'workouts'},),
            args_model=CalculateArgs,
            effect="calculate",
            required_domains=_calculate_domains,
            handler=lambda args, ctx: calculate(args, ctx.evidence, ctx.language),
        ),
        ToolSpec(
            name="catalog.search_foods",
            description="Find public food nutrient entries.",
            when_to_use="choosing food alternatives", when_not_to_use="reading meal history",
            examples=({'query': 'egg'},),
            args_model=CatalogFoodSearchArgs,
            effect="public_read",
            handler=lambda args, _ctx: search_public_foods(args.query, args.limit),
            cacheable=True,
        ),
        ToolSpec(
            name="catalog.search_exercises",
            description="Find public exercises matching equipment and muscle group.",
            when_to_use="selecting movements", when_not_to_use="reading workout history",
            examples=({'query': 'push-up', 'equipment': 'bodyweight'},),
            args_model=CatalogExerciseSearchArgs,
            effect="public_read",
            handler=lambda args, _ctx: search_public_exercises(
                query=args.query,
                muscle_group=args.muscle_group,
                equipment=args.equipment,
                exercise_type=args.exercise_type,
                limit=args.limit,
            ),
            cacheable=True,
        ),
        ToolSpec(
            name="fitness.progress",
            description="Read authorized longitudinal progress summaries.",
            when_to_use="assessing trends or adherence", when_not_to_use="needing individual record fields",
            examples=({'aspect': 'exercise_progress', 'days': 30},),
            args_model=ProgressQueryArgs,
            effect="private_read",
            required_domains=_progress_domains,
            handler=lambda args, ctx: ctx.reads.query_progress(args, ctx.domains),
        ),
    )
}


# Task tools are published but not advertised by default: a plain advice chat
# holds no task, so it must not see a tool it could only be denied.
TASK_SPECS: dict[str, ToolSpec] = {**SPECS, **PLAN_TOOL_SPECS}

RECORDED_TOOL_NAMES = frozenset(TASK_SPECS)


def tool_descriptions(specs=None):
    """Describe exactly the tools the run can execute, never a larger set."""
    published = SPECS if specs is None else specs
    return tuple(published[name].describe() for name in sorted(published))
