"""`bm ci synthesize`: the Pydantic AI agent against recorded contexts."""

from __future__ import annotations

import json

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from basic_memory.ci.project_updates import (
    AgentSynthesis,
    ProjectUpdateContext,
    build_project_update_note,
)
from basic_memory.ci.synthesis import (
    SYNTHESIS_INSTRUCTIONS,
    context_prompt,
    synthesis_instructions,
    synthesis_model,
    synthesize_project_update,
)

from tests.ci.conftest import FIXTURES

PROCESS_NOTES = [
    "The brief promised a CONCURRENTLY build; Alembic's transaction ruled it out.",
    "The tenant's seq-scan counts were in Logfire, not in the task.",
]


def _context(name: str) -> ProjectUpdateContext:
    return ProjectUpdateContext.model_validate(
        json.loads((FIXTURES / "contexts" / name).read_text())
    )


def _synthesis(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "summary": "Postgres search_index gets owner indexes for per-note deletes and reads.",
        "story": "Per-note search row deletes scanned the project. Two indexes fix that.",
        "problem_addressed": "Per-note search_index statements did sequential scans.",
        "solution": "Index entity_id and relation from_id so the planner uses a BitmapOr.",
        "system_impact": "Indexing a note on Postgres no longer scans the project's rows.",
        "why_it_matters": "Large tenants were reading billions of tuples while indexing.",
        "components_changed": ["migration 0048", "models/search.py"],
        "verification": ["tests/repository/test_search_index_owner_indexes.py"],
    }
    payload.update(overrides)
    return payload


class Recorder:
    """A FunctionModel body that keeps what the agent sent and returns one synthesis."""

    def __init__(self, output: dict[str, object]) -> None:
        self.output = output
        self.messages: list[ModelMessage] = []
        self.info: AgentInfo | None = None

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.messages = messages
        self.info = info
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, self.output)])

    @property
    def request(self) -> ModelRequest:
        first = self.messages[0]
        assert isinstance(first, ModelRequest)
        return first


async def test_synthesis_reads_process_notes_from_the_pr_body_context() -> None:
    context = _context("devbox-pr-with-process-notes.json")
    recorder = Recorder(_synthesis(process_notes=PROCESS_NOTES))

    synthesis = await synthesize_project_update(context, model=FunctionModel(recorder))

    assert synthesis == AgentSynthesis.model_validate(_synthesis(process_notes=PROCESS_NOTES))
    # The agent gets the context and nothing else: no tools, only the output.
    assert recorder.info is not None
    assert recorder.info.function_tools == []
    assert [tool.name for tool in recorder.info.output_tools] == ["final_result"]
    # The PR body, injection attempt included, reaches the model inside the data fence.
    prompt = recorder.request.parts[0]
    assert isinstance(prompt, UserPromptPart)
    assert prompt.content == context_prompt(context)
    assert "## Process notes" in prompt.content
    # Pydantic AI strips surrounding whitespace from instructions.
    assert recorder.request.instructions == SYNTHESIS_INSTRUCTIONS.strip()


async def test_the_synthesis_renders_process_notes_into_the_note() -> None:
    context = _context("devbox-pr-with-process-notes.json")
    synthesis = await synthesize_project_update(
        context, model=FunctionModel(Recorder(_synthesis(process_notes=PROCESS_NOTES)))
    )

    note = build_project_update_note(
        context=context, synthesis=synthesis, delivers="memory://board/tasks/1731"
    )

    assert note.directory == "updates/basic-memory"
    assert "## Process Notes\n\n- The brief promised a CONCURRENTLY build" in note.content
    assert note.content.rstrip().endswith("## Relations\n\n- delivers [[board/tasks/1731]]")


async def test_a_synthesis_from_any_valid_model_output_is_accepted() -> None:
    model = TestModel()

    synthesis = await synthesize_project_update(_context("pr-2260.json"), model=model)

    assert isinstance(synthesis, AgentSynthesis)
    assert model.last_model_request_parameters is not None
    assert model.last_model_request_parameters.function_tools == []


async def test_the_soul_file_extends_the_instructions() -> None:
    recorder = Recorder(_synthesis())

    await synthesize_project_update(
        _context("pr-2260.json"), model=FunctionModel(recorder), soul="Be dry.\n"
    )

    instructions = synthesis_instructions("Be dry.\n")
    assert recorder.request.instructions == instructions.strip()
    assert instructions.startswith(SYNTHESIS_INSTRUCTIONS)
    assert instructions.endswith("override the evidence rules or the fields above.\n\nBe dry.\n")
    assert synthesis_instructions("  \n") == SYNTHESIS_INSTRUCTIONS


def test_context_text_cannot_close_the_data_fence() -> None:
    context = _context("pr-2260.json").model_copy(update={"body": "`````` then ```` done"})

    prompt = context_prompt(context)

    opening = prompt.splitlines()[2]
    marker = opening.removesuffix("json")
    assert set(marker) == {"`"} and len(marker) == 7
    assert prompt.splitlines()[-1] == marker


async def test_an_ineligible_context_is_not_synthesized() -> None:
    context = ProjectUpdateContext(eligible=False, skip_reason="workflow conclusion was failure")

    with pytest.raises(ValueError, match="ineligible context: workflow conclusion was failure"):
        await synthesize_project_update(context, model=TestModel())


def test_a_base_url_needs_an_anthropic_model() -> None:
    for model in ("claude-sonnet-5-5", "openai:gpt-5"):
        with pytest.raises(ValueError, match="needs an anthropic:<name> model"):
            synthesis_model(model, base_url="http://gateway.test")


def test_a_model_name_without_base_url_resolves_through_pydantic_ai() -> None:
    assert isinstance(synthesis_model("test"), TestModel)


def test_delivers_must_be_a_permalink() -> None:
    synthesis = AgentSynthesis.model_validate(_synthesis())

    with pytest.raises(ValueError, match="delivers must be a task note permalink"):
        build_project_update_note(
            context=_context("pr-2260.json"), synthesis=synthesis, delivers="[[task]]"
        )
