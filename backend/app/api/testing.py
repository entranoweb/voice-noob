"""Testing API routes for QA Testing Framework.

Provides endpoints for managing test scenarios and running tests.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser
from app.core.config import settings
from app.core.limiter import (
    limiter,
    require_rate_limit_store,
    testing_check_limit,
    testing_run_all_limit,
    testing_run_limit,
    user_or_ip_key,
)
from app.core.limits import (
    DESCRIPTION_MAX_CHARS,
    MAX_LIST_ITEMS,
    MAX_TURNS,
    SHORT_TEXT_MAX_CHARS,
    TURN_TEXT_MAX_CHARS,
    BoundedDict,
    BoundedDictList,
    enforce_caps_on_update,
)
from app.db.session import AsyncSessionLocal, get_db
from app.models.agent import Agent
from app.models.test_scenario import (
    ScenarioCategory,
    ScenarioDifficulty,
    TestRun,
    TestRunStatus,
    TestScenario,
)
from app.services.qa.test_runner import TestRunner
from app.services.qa.testing import checker


def _parse_uuid(value: str, field_name: str = "ID") -> uuid.UUID:
    """Parse UUID string with proper error handling.

    Args:
        value: String value to parse as UUID
        field_name: Field name for error message

    Returns:
        Parsed UUID

    Raises:
        HTTPException: If the value is not a valid UUID
    """
    try:
        return uuid.UUID(value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} format") from e


router = APIRouter(prefix="/api/v1/testing", tags=["testing"])
logger = structlog.get_logger()


# =============================================================================
# Pydantic Schemas
# =============================================================================


class TestScenarioResponse(BaseModel):
    """Test scenario response."""

    id: str
    name: str
    description: str | None
    category: str
    difficulty: str
    caller_persona: dict[str, Any]
    expected_behaviors: list[str]
    success_criteria: dict[str, Any]
    is_active: bool
    is_built_in: bool
    tags: list[str] | None
    created_at: datetime

    model_config = {"from_attributes": True}


class TestScenarioListResponse(BaseModel):
    """Paginated test scenarios response."""

    scenarios: list[TestScenarioResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class TestRunResponse(BaseModel):
    """Test run response."""

    id: str
    scenario_id: str
    scenario_name: str | None = None
    agent_id: str
    agent_name: str | None = None
    status: str
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: int | None
    overall_score: int | None
    passed: bool | None
    issues_found: list[str] | None
    recommendations: list[str] | None
    created_at: datetime

    model_config = {"from_attributes": True}


class TestRunDetailResponse(TestRunResponse):
    """Detailed test run response with full results."""

    actual_transcript: list[dict[str, Any]] | None
    behavior_matches: dict[str, bool] | None
    criteria_results: dict[str, Any] | None
    error_message: str | None


class TestRunListResponse(BaseModel):
    """Paginated test runs response."""

    runs: list[TestRunResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class RunTestRequest(BaseModel):
    """Request to run a test scenario."""

    scenario_id: str
    agent_id: str
    workspace_id: str | None = None


class RunTestResponse(BaseModel):
    """Response after starting a test."""

    message: str
    test_run_id: str
    status: str


class InlineCheckRequest(BaseModel):
    """A scenario defined in the request rather than stored first.

    This is what an external harness - promptfoo, a CI script, someone's own
    runner - posts. Requiring a persisted scenario first would mean every
    integration had to manage our resources before it could ask a question.
    """

    agent_id: str
    says: list[Annotated[str, StringConstraints(max_length=TURN_TEXT_MAX_CHARS)]] = Field(
        min_length=1, max_length=MAX_TURNS, description="Caller turns, in order"
    )
    invokes: list[Annotated[str, StringConstraints(max_length=SHORT_TEXT_MAX_CHARS)]] = Field(
        default_factory=list, max_length=MAX_LIST_ITEMS, description="Tools that must be called"
    )
    leaves: BoundedDict | None = Field(
        default=None,
        description="Database state the run must produce",
    )
    given: BoundedDict | None = Field(default=None, description="Rows to seed before the run")
    persona: BoundedDict | None = None
    max_response_ms: float | None = None
    workspace_id: str | None = None
    judge: bool = Field(default=False, description="Also run the qualitative judge")


class MetricScoreResponse(BaseModel):
    """One metric's result. `value` of null means not measurable, not zero."""

    metric: str
    category: str
    value: float | None
    passed: bool | None
    unit: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class InlineCheckResponse(BaseModel):
    """Everything a caller needs to decide, and to explain the decision."""

    outcome: str
    passed: bool
    trustworthy: bool
    accuracy_score: float | None
    explanation: str
    transcript: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    final_state: dict[str, Any]
    fixture_ledger: dict[str, Any] | None
    metrics: list[MetricScoreResponse]
    judgement: dict[str, Any] = Field(default_factory=dict)


class RunAllTestsRequest(BaseModel):
    """Request to run all tests for an agent."""

    agent_id: str
    workspace_id: str | None = None
    category: str | None = None


class RunAllTestsResponse(BaseModel):
    """Response after starting all tests."""

    message: str
    test_count: int
    queued: bool


class SeedScenariosResponse(BaseModel):
    """Response after seeding scenarios."""

    message: str
    scenarios_created: int


class TestingSummaryResponse(BaseModel):
    """Testing summary for an agent."""

    agent_id: str
    total_runs: int
    passed: int
    failed: int
    errors: int
    pass_rate: float
    avg_score: float | None
    last_run_at: datetime | None


# test_scenarios.tags is varchar(50)[]; a longer tag would be a 500 from the database.
TAG_MAX_CHARS = 50


class TestScenarioCreate(BaseModel):
    """Create test scenario request."""

    name: str = Field(..., max_length=200)
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_CHARS)
    category: str
    difficulty: str
    caller_persona: BoundedDict
    conversation_flow: BoundedDictList = Field(max_length=MAX_TURNS)
    expected_behaviors: list[
        Annotated[str, StringConstraints(max_length=DESCRIPTION_MAX_CHARS)]
    ] = Field(max_length=MAX_LIST_ITEMS)
    expected_tool_calls: BoundedDictList | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    success_criteria: BoundedDict
    workspace_id: str | None = None
    tags: list[Annotated[str, StringConstraints(max_length=TAG_MAX_CHARS)]] | None = Field(
        default=None, max_length=MAX_LIST_ITEMS
    )


class TestScenarioUpdate(BaseModel):
    """Update test scenario request.

    The size caps are not on these fields. A scenario saved before the caps existed
    may hold more, and sending it back as it is must keep working, so
    ``update_scenario`` holds only a changed value to ``UPDATE_SCENARIO_CAPS``.
    """

    name: str | None = Field(None, max_length=200)
    description: str | None = None
    category: str | None = None
    difficulty: str | None = None
    caller_persona: dict[str, Any] | None = None
    conversation_flow: list[dict[str, Any]] | None = None
    expected_behaviors: list[str] | None = None
    expected_tool_calls: list[dict[str, Any]] | None = None
    success_criteria: dict[str, Any] | None = None
    is_active: bool | None = None
    tags: list[str] | None = None


UPDATE_SCENARIO_CAPS: dict[str, Any] = {
    "description": Annotated[str, StringConstraints(max_length=DESCRIPTION_MAX_CHARS)],
    "caller_persona": BoundedDict,
    "conversation_flow": Annotated[BoundedDictList, Field(max_length=MAX_TURNS)],
    "expected_behaviors": Annotated[
        list[Annotated[str, StringConstraints(max_length=DESCRIPTION_MAX_CHARS)]],
        Field(max_length=MAX_LIST_ITEMS),
    ],
    "expected_tool_calls": Annotated[BoundedDictList, Field(max_length=MAX_LIST_ITEMS)],
    "success_criteria": BoundedDict,
    "tags": Annotated[
        list[Annotated[str, StringConstraints(max_length=TAG_MAX_CHARS)]],
        Field(max_length=MAX_LIST_ITEMS),
    ],
}


class DuplicateScenarioResponse(BaseModel):
    """Response after duplicating a scenario."""

    message: str
    original_id: str
    new_scenario: TestScenarioResponse


# =============================================================================
# Scenario Endpoints
# =============================================================================


@router.get("/scenarios", response_model=TestScenarioListResponse)
async def list_scenarios(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    category: str | None = Query(default=None, description="Filter by category"),
    difficulty: str | None = Query(default=None, description="Filter by difficulty"),
    built_in_only: bool = Query(default=False, description="Show only built-in scenarios"),
) -> TestScenarioListResponse:
    """List test scenarios with pagination and filters."""
    log = logger.bind(user_id=current_user.id)
    log.info("listing_scenarios", page=page, page_size=page_size)

    # Build query - only show built-in scenarios OR user's own scenarios (multi-tenant isolation)
    query = select(TestScenario).where(
        TestScenario.is_active == True,  # noqa: E712
        or_(
            TestScenario.is_built_in == True,  # noqa: E712
            TestScenario.user_id == current_user.id,
        ),
    )

    if category:
        query = query.where(TestScenario.category == category)
    if difficulty:
        query = query.where(TestScenario.difficulty == difficulty)
    if built_in_only:
        query = query.where(TestScenario.is_built_in == True)  # noqa: E712

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply pagination and ordering
    query = query.order_by(TestScenario.category, TestScenario.difficulty)
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    scenarios = result.scalars().all()

    total_pages = (total + page_size - 1) // page_size

    return TestScenarioListResponse(
        scenarios=[
            TestScenarioResponse(
                id=str(s.id),
                name=s.name,
                description=s.description,
                category=s.category,
                difficulty=s.difficulty,
                caller_persona=s.caller_persona,
                expected_behaviors=s.expected_behaviors,
                success_criteria=s.success_criteria,
                is_active=s.is_active,
                is_built_in=s.is_built_in,
                tags=s.tags,
                created_at=s.created_at,
            )
            for s in scenarios
        ],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/scenarios/{scenario_id}", response_model=TestScenarioResponse)
async def get_scenario(
    scenario_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TestScenarioResponse:
    """Get a specific test scenario."""
    scenario_uuid = _parse_uuid(scenario_id, "scenario_id")

    # Only allow access to built-in scenarios OR user's own scenarios (multi-tenant isolation)
    result = await db.execute(
        select(TestScenario).where(
            TestScenario.id == scenario_uuid,
            or_(
                TestScenario.is_built_in == True,  # noqa: E712
                TestScenario.user_id == current_user.id,
            ),
        )
    )
    scenario = result.scalar_one_or_none()

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    return TestScenarioResponse(
        id=str(scenario.id),
        name=scenario.name,
        description=scenario.description,
        category=scenario.category,
        difficulty=scenario.difficulty,
        caller_persona=scenario.caller_persona,
        expected_behaviors=scenario.expected_behaviors,
        success_criteria=scenario.success_criteria,
        is_active=scenario.is_active,
        is_built_in=scenario.is_built_in,
        tags=scenario.tags,
        created_at=scenario.created_at,
    )


@router.post("/scenarios/seed", response_model=SeedScenariosResponse)
async def seed_scenarios(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> SeedScenariosResponse:
    """Seed built-in test scenarios to database."""
    log = logger.bind(user_id=current_user.id)
    log.info("seeding_scenarios")

    runner = TestRunner(db)
    count = await runner.seed_built_in_scenarios()

    return SeedScenariosResponse(
        message=f"Seeded {count} scenarios" if count > 0 else "Scenarios already seeded",
        scenarios_created=count,
    )


@router.get("/categories")
async def list_categories(
    current_user: CurrentUser,
) -> dict[str, list[str]]:
    """List available scenario categories and difficulties."""
    return {
        "categories": [c.value for c in ScenarioCategory],
        "difficulties": [d.value for d in ScenarioDifficulty],
    }


@router.post("/scenarios", response_model=TestScenarioResponse, status_code=201)
async def create_scenario(
    request: TestScenarioCreate,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TestScenarioResponse:
    """Create a custom test scenario."""
    log = logger.bind(user_id=current_user.id)
    log.info("creating_scenario", name=request.name)

    # Validate category against ScenarioCategory enum values
    valid_categories = [c.value for c in ScenarioCategory]
    if request.category not in valid_categories:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category: {request.category}. Must be one of: {', '.join(valid_categories)}",
        )

    # Validate difficulty against ScenarioDifficulty enum values
    valid_difficulties = [d.value for d in ScenarioDifficulty]
    if request.difficulty not in valid_difficulties:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid difficulty: {request.difficulty}. Must be one of: {', '.join(valid_difficulties)}",
        )

    # Parse workspace_id if provided
    workspace_uuid = (
        _parse_uuid(request.workspace_id, "workspace_id") if request.workspace_id else None
    )

    # Create the scenario
    scenario = TestScenario(
        user_id=current_user.id,
        workspace_id=workspace_uuid,
        name=request.name,
        description=request.description,
        category=request.category,
        difficulty=request.difficulty,
        caller_persona=request.caller_persona,
        conversation_flow=request.conversation_flow,
        expected_behaviors=request.expected_behaviors,
        expected_tool_calls=request.expected_tool_calls,
        success_criteria=request.success_criteria,
        is_active=True,
        is_built_in=False,
        tags=request.tags,
    )

    db.add(scenario)
    await db.commit()
    await db.refresh(scenario)

    log.info("scenario_created", scenario_id=str(scenario.id))

    return TestScenarioResponse(
        id=str(scenario.id),
        name=scenario.name,
        description=scenario.description,
        category=scenario.category,
        difficulty=scenario.difficulty,
        caller_persona=scenario.caller_persona,
        expected_behaviors=scenario.expected_behaviors,
        success_criteria=scenario.success_criteria,
        is_active=scenario.is_active,
        is_built_in=scenario.is_built_in,
        tags=scenario.tags,
        created_at=scenario.created_at,
    )


@router.put("/scenarios/{scenario_id}", response_model=TestScenarioResponse)
async def update_scenario(
    scenario_id: str,
    request: TestScenarioUpdate,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TestScenarioResponse:
    """Update a custom test scenario."""
    log = logger.bind(user_id=current_user.id, scenario_id=scenario_id)
    log.info("updating_scenario")

    scenario_uuid = _parse_uuid(scenario_id, "scenario_id")

    # Fetch the scenario
    result = await db.execute(select(TestScenario).where(TestScenario.id == scenario_uuid))
    scenario = result.scalar_one_or_none()

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    # Not yours and does not exist answer alike (404). Built-ins are visible to
    # everyone, so refusing to change one reveals nothing.
    if scenario.is_built_in:
        raise HTTPException(status_code=403, detail="Cannot modify built-in scenarios")

    if scenario.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Scenario not found")

    # Validate category if provided
    if request.category is not None:
        valid_categories = [c.value for c in ScenarioCategory]
        if request.category not in valid_categories:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid category: {request.category}. Must be one of: {', '.join(valid_categories)}",
            )

    # Validate difficulty if provided
    if request.difficulty is not None:
        valid_difficulties = [d.value for d in ScenarioDifficulty]
        if request.difficulty not in valid_difficulties:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid difficulty: {request.difficulty}. Must be one of: {', '.join(valid_difficulties)}",
            )

    enforce_caps_on_update(
        request.model_dump(include=set(UPDATE_SCENARIO_CAPS)), scenario, UPDATE_SCENARIO_CAPS
    )

    # Apply partial updates (only non-None fields)
    update_fields = request.model_dump(exclude_unset=True)
    for field, value in update_fields.items():
        setattr(scenario, field, value)

    await db.commit()
    await db.refresh(scenario)

    log.info("scenario_updated", scenario_id=str(scenario.id))

    return TestScenarioResponse(
        id=str(scenario.id),
        name=scenario.name,
        description=scenario.description,
        category=scenario.category,
        difficulty=scenario.difficulty,
        caller_persona=scenario.caller_persona,
        expected_behaviors=scenario.expected_behaviors,
        success_criteria=scenario.success_criteria,
        is_active=scenario.is_active,
        is_built_in=scenario.is_built_in,
        tags=scenario.tags,
        created_at=scenario.created_at,
    )


@router.delete("/scenarios/{scenario_id}", status_code=204)
async def delete_scenario(
    scenario_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a custom test scenario."""
    log = logger.bind(user_id=current_user.id, scenario_id=scenario_id)
    log.info("deleting_scenario")

    scenario_uuid = _parse_uuid(scenario_id, "scenario_id")

    # Fetch the scenario
    result = await db.execute(select(TestScenario).where(TestScenario.id == scenario_uuid))
    scenario = result.scalar_one_or_none()

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    # Not yours and does not exist answer alike (404). Built-ins are visible to
    # everyone, so refusing to change one reveals nothing.
    if scenario.is_built_in:
        raise HTTPException(status_code=403, detail="Cannot delete built-in scenarios")

    if scenario.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Scenario not found")

    await db.delete(scenario)
    await db.commit()

    log.info("scenario_deleted", scenario_id=str(scenario_uuid))


@router.post("/scenarios/{scenario_id}/duplicate", response_model=DuplicateScenarioResponse)
async def duplicate_scenario(
    scenario_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DuplicateScenarioResponse:
    """Duplicate a test scenario (built-in or user's own).

    Creates a copy of the scenario owned by the current user.
    Built-in scenarios can be duplicated to create custom versions.
    """
    log = logger.bind(user_id=current_user.id, scenario_id=scenario_id)
    log.info("duplicating_scenario")

    scenario_uuid = _parse_uuid(scenario_id, "scenario_id")

    # Fetch the scenario - user can duplicate built-in OR their own scenarios
    result = await db.execute(
        select(TestScenario).where(
            TestScenario.id == scenario_uuid,
            or_(
                TestScenario.is_built_in == True,  # noqa: E712
                TestScenario.user_id == current_user.id,
            ),
        )
    )
    scenario = result.scalar_one_or_none()

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    # A copy is a create: a scenario saved before the caps existed is refused here,
    # naming the field, rather than copied over the limit.
    enforce_caps_on_update(
        {
            "name": f"{scenario.name} (Copy)",
            **{field: getattr(scenario, field) for field in UPDATE_SCENARIO_CAPS},
        },
        object(),
        {**UPDATE_SCENARIO_CAPS, "name": Annotated[str, StringConstraints(max_length=200)]},
    )

    # Create a duplicate with a new name
    new_scenario = TestScenario(
        user_id=current_user.id,
        workspace_id=scenario.workspace_id,
        name=f"{scenario.name} (Copy)",
        description=scenario.description,
        category=scenario.category,
        difficulty=scenario.difficulty,
        caller_persona=scenario.caller_persona,
        conversation_flow=scenario.conversation_flow,
        expected_behaviors=scenario.expected_behaviors,
        expected_tool_calls=scenario.expected_tool_calls,
        success_criteria=scenario.success_criteria,
        is_active=True,
        is_built_in=False,  # Duplicates are never built-in
        tags=scenario.tags,
    )

    db.add(new_scenario)
    await db.commit()
    await db.refresh(new_scenario)

    log.info(
        "scenario_duplicated",
        original_id=str(scenario_uuid),
        new_id=str(new_scenario.id),
    )

    return DuplicateScenarioResponse(
        message="Scenario duplicated successfully",
        original_id=str(scenario_uuid),
        new_scenario=TestScenarioResponse(
            id=str(new_scenario.id),
            name=new_scenario.name,
            description=new_scenario.description,
            category=new_scenario.category,
            difficulty=new_scenario.difficulty,
            caller_persona=new_scenario.caller_persona,
            expected_behaviors=new_scenario.expected_behaviors,
            success_criteria=new_scenario.success_criteria,
            is_active=new_scenario.is_active,
            is_built_in=new_scenario.is_built_in,
            tags=new_scenario.tags,
            created_at=new_scenario.created_at,
        ),
    )


# =============================================================================
# Test Run Endpoints
# =============================================================================


@router.post(
    "/run", response_model=RunTestResponse, dependencies=[Depends(require_rate_limit_store)]
)
@limiter.limit(testing_run_limit, key_func=user_or_ip_key)
async def run_test(
    body: RunTestRequest,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RunTestResponse:
    """Run a specific test scenario against an agent."""
    log = logger.bind(
        user_id=current_user.id,
        scenario_id=body.scenario_id,
        agent_id=body.agent_id,
    )
    log.info("running_test")

    if not settings.QA_ENABLED:
        raise HTTPException(status_code=400, detail="QA testing is disabled")

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="Anthropic API key not configured")

    scenario_uuid = _parse_uuid(body.scenario_id, "scenario_id")
    agent_uuid = _parse_uuid(body.agent_id, "agent_id")
    workspace_uuid = _parse_uuid(body.workspace_id, "workspace_id") if body.workspace_id else None

    # Verify scenario exists and user has access (built-in or own)
    scenario_result = await db.execute(
        select(TestScenario).where(
            TestScenario.id == scenario_uuid,
            or_(
                TestScenario.is_built_in == True,  # noqa: E712
                TestScenario.user_id == current_user.id,
            ),
        )
    )
    if not scenario_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Scenario not found")

    # Verify agent exists and belongs to user
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == agent_uuid,
            Agent.user_id == current_user.id,
        )
    )
    if not agent_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Agent not found")

    # Run the test
    runner = TestRunner(db)
    test_run = await runner.run_scenario(
        scenario_id=scenario_uuid,
        agent_id=agent_uuid,
        user_id=current_user.id,
        workspace_id=workspace_uuid,
    )

    return RunTestResponse(
        message="Test completed",
        test_run_id=str(test_run.id),
        status=test_run.status,
    )


async def _run_all_scenarios_background(
    agent_id: uuid.UUID,
    user_id: int,
    workspace_id: uuid.UUID | None,
    category: str | None,
) -> None:
    """Background task to run all scenarios against an agent.

    Creates its own database session to avoid issues with session lifecycle.
    """
    log = logger.bind(agent_id=str(agent_id), user_id=user_id, component="run_all_background")
    log.info("starting_background_test_run")

    try:
        async with AsyncSessionLocal() as db:
            runner = TestRunner(db)
            results = await runner.run_all_scenarios(
                agent_id=agent_id,
                user_id=user_id,
                workspace_id=workspace_id,
                category=category,
            )
            passed = sum(1 for r in results if r.passed is True)
            failed = sum(1 for r in results if r.passed is False)
            log.info(
                "background_test_run_completed",
                total=len(results),
                passed=passed,
                failed=failed,
            )
    except Exception:
        log.exception("background_test_run_failed")


@router.post(
    "/check", response_model=InlineCheckResponse, dependencies=[Depends(require_rate_limit_store)]
)
@limiter.limit(testing_check_limit, key_func=user_or_ip_key)
async def check_inline(
    body: InlineCheckRequest,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> InlineCheckResponse:
    """Run a scenario defined in the request and return the full result.

    The entry point for anything outside this codebase: a promptfoo provider, a
    CI script, someone's own harness. Nothing is persisted - no scenario, no run
    record - and the agent's real tools execute inside a transaction that is
    rolled back and verified, so calling this repeatedly leaves the caller's
    data exactly as it found it.
    """
    log = logger.bind(user_id=current_user.id, agent_id=body.agent_id)
    log.info("inline_check")

    if not settings.QA_ENABLED:
        raise HTTPException(status_code=400, detail="QA testing is disabled")

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="Anthropic API key not configured")

    agent_uuid = _parse_uuid(body.agent_id, "agent_id")
    workspace_uuid = _parse_uuid(body.workspace_id, "workspace_id") if body.workspace_id else None

    agent_result = await db.execute(
        select(Agent).where(Agent.id == agent_uuid, Agent.user_id == current_user.id)
    )
    agent = agent_result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    result = await checker(TestRunner(db)).check(
        agent=agent,
        user_id=current_user.id,
        says=body.says,
        invokes=body.invokes,
        leaves=body.leaves,
        given=body.given,
        persona=body.persona,
        max_response_ms=body.max_response_ms,
        workspace_id=workspace_uuid,
        judge=body.judge,
    )

    return InlineCheckResponse(
        outcome=str(result.outcome),
        passed=result.passed,
        trustworthy=result.metrics.trustworthy,
        accuracy_score=result.metrics.accuracy_score(),
        explanation=result.explain(),
        transcript=result.transcript,
        tool_calls=result.tool_calls,
        final_state=result.final_state,
        fixture_ledger=result.ledger,
        metrics=[
            MetricScoreResponse(
                metric=score.metric,
                category=str(score.category),
                value=score.value,
                passed=score.passed,
                unit=score.unit,
                detail=score.detail or {},
            )
            for score in result.metrics.scores
        ],
        judgement=result.judgement,
    )


@router.post(
    "/run-all", response_model=RunAllTestsResponse, dependencies=[Depends(require_rate_limit_store)]
)
@limiter.limit(testing_run_all_limit, key_func=user_or_ip_key)
async def run_all_tests(
    body: RunAllTestsRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RunAllTestsResponse:
    """Run all test scenarios against an agent (async)."""
    log = logger.bind(user_id=current_user.id, agent_id=body.agent_id)
    log.info("running_all_tests")

    if not settings.QA_ENABLED:
        raise HTTPException(status_code=400, detail="QA testing is disabled")

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="Anthropic API key not configured")

    agent_uuid = _parse_uuid(body.agent_id, "agent_id")
    workspace_uuid = _parse_uuid(body.workspace_id, "workspace_id") if body.workspace_id else None

    # Verify agent exists and belongs to user
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == agent_uuid,
            Agent.user_id == current_user.id,
        )
    )
    if not agent_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Agent not found")

    # Count scenarios (only built-in + user's own for multi-tenant isolation)
    query = (
        select(func.count())
        .select_from(TestScenario)
        .where(
            TestScenario.is_active == True,  # noqa: E712
            or_(
                TestScenario.is_built_in == True,  # noqa: E712
                TestScenario.user_id == current_user.id,
            ),
        )
    )
    if body.category:
        query = query.where(TestScenario.category == body.category)

    count_result = await db.execute(query)
    scenario_count = count_result.scalar() or 0

    if scenario_count == 0:
        raise HTTPException(status_code=400, detail="No scenarios available to run")

    # Queue background task
    background_tasks.add_task(
        _run_all_scenarios_background,
        agent_id=agent_uuid,
        user_id=current_user.id,
        workspace_id=workspace_uuid,
        category=body.category,
    )

    return RunAllTestsResponse(
        message=f"Queued {scenario_count} tests for background execution",
        test_count=scenario_count,
        queued=True,
    )


@router.get("/runs", response_model=TestRunListResponse)
async def list_test_runs(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    agent_id: str | None = Query(default=None, description="Filter by agent ID"),
    scenario_id: str | None = Query(default=None, description="Filter by scenario ID"),
    status: str | None = Query(default=None, description="Filter by status"),
    passed: bool | None = Query(default=None, description="Filter by pass/fail"),
) -> TestRunListResponse:
    """List test runs with pagination and filters."""
    log = logger.bind(user_id=current_user.id)
    log.info("listing_test_runs", page=page, page_size=page_size)

    # Build query - filter by user
    query = select(TestRun).where(TestRun.user_id == current_user.id)

    if agent_id:
        query = query.where(TestRun.agent_id == _parse_uuid(agent_id, "agent_id"))
    if scenario_id:
        query = query.where(TestRun.scenario_id == _parse_uuid(scenario_id, "scenario_id"))
    if status:
        query = query.where(TestRun.status == status)
    if passed is not None:
        query = query.where(TestRun.passed == passed)

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply pagination and ordering
    query = query.order_by(desc(TestRun.created_at))
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    runs = result.scalars().all()

    total_pages = (total + page_size - 1) // page_size

    return TestRunListResponse(
        runs=[
            TestRunResponse(
                id=str(r.id),
                scenario_id=str(r.scenario_id),
                scenario_name=r.scenario.name if r.scenario else None,
                agent_id=str(r.agent_id),
                agent_name=r.agent.name if r.agent else None,
                status=r.status,
                started_at=r.started_at,
                completed_at=r.completed_at,
                duration_ms=r.duration_ms,
                overall_score=r.overall_score,
                passed=r.passed,
                issues_found=r.issues_found,
                recommendations=r.recommendations,
                created_at=r.created_at,
            )
            for r in runs
        ],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/runs/{run_id}", response_model=TestRunDetailResponse)
async def get_test_run(
    run_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TestRunDetailResponse:
    """Get detailed test run results."""
    run_uuid = _parse_uuid(run_id, "run_id")

    result = await db.execute(
        select(TestRun).where(
            TestRun.id == run_uuid,
            TestRun.user_id == current_user.id,
        )
    )
    run = result.scalar_one_or_none()

    if not run:
        raise HTTPException(status_code=404, detail="Test run not found")

    return TestRunDetailResponse(
        id=str(run.id),
        scenario_id=str(run.scenario_id),
        scenario_name=run.scenario.name if run.scenario else None,
        agent_id=str(run.agent_id),
        agent_name=run.agent.name if run.agent else None,
        status=run.status,
        started_at=run.started_at,
        completed_at=run.completed_at,
        duration_ms=run.duration_ms,
        overall_score=run.overall_score,
        passed=run.passed,
        issues_found=run.issues_found,
        recommendations=run.recommendations,
        created_at=run.created_at,
        actual_transcript=run.actual_transcript,
        behavior_matches=run.behavior_matches,
        criteria_results=run.criteria_results,
        error_message=run.error_message,
    )


# =============================================================================
# Summary Endpoints
# =============================================================================


@router.get("/summary/{agent_id}", response_model=TestingSummaryResponse)
async def get_agent_testing_summary(
    agent_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TestingSummaryResponse:
    """Get testing summary for an agent."""
    log = logger.bind(user_id=current_user.id, agent_id=agent_id)
    log.info("getting_testing_summary")

    agent_uuid = _parse_uuid(agent_id, "agent_id")

    # Verify agent belongs to user
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == agent_uuid,
            Agent.user_id == current_user.id,
        )
    )
    if not agent_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Agent not found")

    # Get test runs for this agent (only user's own runs)
    result = await db.execute(
        select(TestRun).where(
            TestRun.agent_id == agent_uuid,
            TestRun.user_id == current_user.id,
        )
    )
    runs = result.scalars().all()

    if not runs:
        return TestingSummaryResponse(
            agent_id=agent_id,
            total_runs=0,
            passed=0,
            failed=0,
            errors=0,
            pass_rate=0.0,
            avg_score=None,
            last_run_at=None,
        )

    passed = sum(1 for r in runs if r.passed is True)
    failed = sum(1 for r in runs if r.passed is False)
    errors = sum(1 for r in runs if r.status == TestRunStatus.ERROR.value)

    scores = [r.overall_score for r in runs if r.overall_score is not None]
    avg_score = sum(scores) / len(scores) if scores else None

    last_run = max(runs, key=lambda r: r.created_at)

    return TestingSummaryResponse(
        agent_id=agent_id,
        total_runs=len(runs),
        passed=passed,
        failed=failed,
        errors=errors,
        pass_rate=passed / len(runs) if runs else 0.0,
        avg_score=avg_score,
        last_run_at=last_run.created_at,
    )
