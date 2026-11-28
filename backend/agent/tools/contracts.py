from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')


class SkillSearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=500, description="Method keywords.", examples=["training plan"])
    limit: int = Field(default=8, ge=1, le=8, strict=True, description="Maximum matches.", examples=[8])


class ResourceReadArgs(ToolArgs):
    resource_id: str = Field(min_length=1, max_length=160, description="Exact discovered resource ID.", examples=["skill:training-plan"])


class QueryArgs(ToolArgs):
    domain: Literal['profile', 'training', 'diet'] = Field(description="Record domain; requires its grant.", examples=['training'])
    fields: list[str] = Field(min_length=1, max_length=20, description="Domain field names.", examples=[["exercise", "sets"]])
    start_date: date | None = Field(default=None, description="Inclusive ISO date; required outside profile.", examples=["2026-11-01"])
    end_date: date | None = Field(default=None, description="Inclusive ISO date; range at most ninety days.", examples=["2026-11-07"])

    @model_validator(mode='after')
    def bounded_dates(self):
        if self.domain != 'profile':
            if self.start_date is None or self.end_date is None:
                raise ValueError('DATE_RANGE_REQUIRED')
            if not 0 <= (self.end_date - self.start_date).days <= 89:
                raise ValueError('DATE_RANGE_TOO_LARGE')
        return self


class KnowledgeSearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=1000, description="Local guidance question.", examples=['recovery'])
    scope: Literal['training', 'nutrition', 'general'] = Field(default='general', description="Knowledge topic.", examples=['training'])
    top_k: int = Field(default=3, ge=1, le=5, strict=True, description="Maximum evidence blocks.", examples=[3])


class CatalogFoodSearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=120, description="Food name keywords.", examples=['egg'])
    limit: int = Field(default=8, ge=1, le=15, strict=True, description="Maximum catalog matches.", examples=[8])


class CatalogExerciseSearchArgs(ToolArgs):
    query: str = Field(default='', max_length=120, description="Exercise name keywords.", examples=['push-up'])
    muscle_group: str | None = Field(default=None, max_length=60, description="Target muscle filter.", examples=['chest'])
    equipment: str | None = Field(default=None, max_length=40, description="Available equipment filter.", examples=["bodyweight"])
    exercise_type: Literal['strength', 'cardio', 'any'] = Field(default='any', description="Movement category.", examples=['strength'])
    limit: int = Field(default=8, ge=1, le=15, strict=True, description="Maximum catalog matches.", examples=[8])


class ProgressQueryArgs(ToolArgs):
    aspect: Literal['body_trend', 'exercise_progress', 'plan_adherence', 'training_context'] = Field(description="Progress summary to read.", examples=['exercise_progress'])
    days: int = Field(default=30, ge=7, le=365, strict=True, description="Lookback window in days.", examples=[30])


class TrainingExercise(ToolArgs):
    name: str = Field(description='Reviewed exercise name.', examples=['push-up'], min_length=1, max_length=80, pattern=r'^[^<>\[\]\r\n]+$')
    sets: int = Field(ge=1, le=10, strict=True, description="Proposed work sets.", examples=[3])
    reps: int = Field(ge=1, le=100, strict=True, description="Repetitions per set.", examples=[10])
    rest_seconds: int = Field(ge=0, le=600, strict=True, description="Rest between sets, seconds.", examples=[60])


class CalculateArgs(ToolArgs):
    operation: Literal['validate_training', 'workout_analysis', 'meal_analysis'] = Field(description="validate_training needs exercises only; workout_analysis needs input_ref; meal_analysis needs input_ref and targets_ref.", examples=['workout_analysis'])
    input_ref: str | None = Field(default=None, max_length=100, description="Returned observation call_id; required for analysis.", examples=["workouts"])
    targets_ref: str | None = Field(default=None, max_length=100, description="Returned target observation call_id; required for meals.", examples=['targets'])
    exercises: list[TrainingExercise] = Field(default_factory=list, max_length=12, description="Proposed movements; only for validate_training.", examples=[[{'name': 'push-up', 'sets': 3, 'reps': 10, 'rest_seconds': 60}]])

    @model_validator(mode='after')
    def required_inputs(self):
        if self.operation == 'validate_training':
            if not self.exercises or self.input_ref is not None or self.targets_ref is not None:
                raise ValueError('SUGGESTION_INPUT_REQUIRED')
        elif not self.input_ref or self.exercises:
            raise ValueError('OBSERVATION_REQUIRED')
        if self.operation == 'meal_analysis' and not self.targets_ref:
            raise ValueError('TARGETS_REFERENCE_REQUIRED')
        return self
