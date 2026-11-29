from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langgraph.checkpoint.memory import InMemorySaver

from app.agents import nodes
from app.agents.checkpointer import _psycopg_dsn, postgres_checkpointer
from app.agents.graph import build_graph
from app.agents.nodes import CriticOutput, ReviewComment, ReviewDraft, finalize
from app.agents.runner import AgentRunner
from app.core.config import get_settings


class FakeScenario:
    def __init__(self, answers=None, critiques=None, review=None):
        self.answers = list(answers or ["Grounded answer a.py:1-3"])
        self.critiques = list(critiques or [CriticOutput(
            passed=True, critique="Looks grounded", low_confidence=False
        )])
        self.review = review or ReviewDraft(
            summary="Found a possible bug.",
            comments=[ReviewComment(path="a.py", line=2, body="Handle the empty result.")],
        )
        self.answer_calls = 0
        self.critic_calls = 0


class FakeStructuredModel:
    def __init__(self, schema, scenario):
        self.schema = schema
        self.scenario = scenario

    async def ainvoke(self, _messages):
        if self.schema is CriticOutput:
            self.scenario.critic_calls += 1
            if self.scenario.critiques:
                return self.scenario.critiques.pop(0)
            return CriticOutput(passed=True, critique="Looks good", low_confidence=False)
        if self.schema is ReviewDraft:
            return self.scenario.review
        raise AssertionError(f"Unexpected structured schema: {self.schema}")


class FakeLLM:
    def __init__(self, scenario):
        self.scenario = scenario

    def bind_tools(self, _tools):
        return self

    def with_structured_output(self, schema, **_kwargs):
        return FakeStructuredModel(schema, self.scenario)

    async def astream(self, _messages):
        index = min(self.scenario.answer_calls, len(self.scenario.answers) - 1)
        self.scenario.answer_calls += 1
        answer = self.scenario.answers[index]
        for part in answer.split(" "):
            yield AIMessageChunk(content=part + " ")

    async def ainvoke(self, _messages):
        return AIMessage(content="Review evidence supports one finding.")


class FakeMCPTool:
    def __init__(self, name):
        self.name = name

    async def ainvoke(self, _args):
        if self.name == "get_diff":
            return {
                "ok": True,
                "diff": (
                    "diff --git a/a.py b/a.py\n"
                    "--- a/a.py\n"
                    "+++ b/a.py\n"
                    "@@ -1,1 +1,2 @@\n"
                    " def a():\n"
                    "+    return None\n"
                ),
            }
        return {"ok": True, "count": 1, "hits": []}


@pytest.fixture
def agent_runtime(monkeypatch):
    saver = InMemorySaver()
    scenario = FakeScenario()

    @asynccontextmanager
    async def checkpointer_factory():
        yield saver

    async def load_mcp_tool(server, name):
        assert server in {"github", "repo_search"}
        return FakeMCPTool(name)

    async def fake_search(_user_id, _repo_id, _query, top_k=8):
        return [
            {
                "path": "a.py",
                "start_line": 1,
                "end_line": 3,
                "kind": "function",
                "text": "def a(): return 1",
            }
        ][:top_k]

    monkeypatch.setattr(nodes, "_llm", lambda **_kwargs: FakeLLM(scenario))
    monkeypatch.setattr(nodes, "_load_mcp_tool", load_mcp_tool)
    monkeypatch.setattr(nodes, "hybrid_search", fake_search)
    runner = AgentRunner(
        checkpointer_factory=checkpointer_factory,
        graph_factory=build_graph,
    )
    return runner, scenario


@pytest.mark.asyncio
async def test_run_ask_retries_critic_once(agent_runtime):
    runner, scenario = agent_runtime
    scenario.answers = [
        "Unsupported first draft a.py:99-100",
        "The function returns 1. a.py:1-3",
    ]
    scenario.critiques = [
        CriticOutput(passed=False, critique="Use a grounded citation", low_confidence=True),
        CriticOutput(passed=True, critique="Grounded", low_confidence=False),
    ]

    result = await runner.run_ask(
        user_id=7,
        repo_id=9,
        question="What does a do?",
        thread_id="ask-retry",
    )

    assert result["retries"] == 1
    assert result["final"] == "The function returns 1. a.py:1-3"
    assert scenario.answer_calls == 2
    assert scenario.critic_calls == 2


@pytest.mark.asyncio
async def test_review_interrupts_and_resumes_with_human_edits(agent_runtime):
    runner, _scenario = agent_runtime
    review = await runner.run_review(
        user_id=7,
        repo_id=9,
        pr_owner="owner",
        pr_repo="repo",
        pr_number=12,
        github_token="phase4-test-token",
        thread_id="review-resume",
    )

    assert review["interrupted"] is True
    assert review["thread_id"] == "review-resume"
    assert review["pending_state"]["pr_diff"].startswith("diff --git")
    assert "github_token" not in review["pending_state"]
    assert review["pending_state"]["__interrupt__"]

    resumed = await runner.resume_review(
        thread_id="review-resume",
        approved=True,
        edited_comments=[
            {"path": "a.py", "line": 2, "body": "Edited human-approved finding."},
            {"path": "a.py", "line": 99, "body": "Invalid location."},
        ],
    )

    assert resumed["interrupted"] is False
    assert resumed["state"]["review_approved"] is True
    assert resumed["state"]["review_comments"] == [
        {"path": "a.py", "line": 2, "body": "Edited human-approved finding."}
    ]


@pytest.mark.asyncio
async def test_postgres_review_resumes_with_new_runner_without_checkpointing_token(
    monkeypatch,
):
    if not get_settings().database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL integration test requires a PostgreSQL DATABASE_URL")

    scenario = FakeScenario()

    async def load_mcp_tool(server, name):
        assert server in {"github", "repo_search"}
        return FakeMCPTool(name)

    async def fake_search(_user_id, _repo_id, _query, top_k=8):
        return [
            {
                "path": "a.py",
                "start_line": 1,
                "end_line": 3,
                "kind": "function",
                "text": "def a(): return 1",
            }
        ][:top_k]

    monkeypatch.setattr(nodes, "_llm", lambda **_kwargs: FakeLLM(scenario))
    monkeypatch.setattr(nodes, "_load_mcp_tool", load_mcp_tool)
    monkeypatch.setattr(nodes, "hybrid_search", fake_search)

    thread_id = f"postgres-review-{uuid4()}"
    github_token = f"phase4-checkpoint-token-{uuid4()}"
    first_runner = AgentRunner(
        checkpointer_factory=postgres_checkpointer,
        graph_factory=build_graph,
    )
    try:
        paused = await first_runner.run_review(
            user_id=7,
            repo_id=9,
            pr_owner="owner",
            pr_repo="repo",
            pr_number=12,
            github_token=github_token,
            thread_id=thread_id,
        )

        assert paused["interrupted"] is True
        assert paused["thread_id"] == thread_id

        second_runner = AgentRunner(
            checkpointer_factory=postgres_checkpointer,
            graph_factory=build_graph,
        )
        resumed = await second_runner.resume_review(
            thread_id=thread_id,
            approved=True,
        )

        assert resumed["interrupted"] is False
        assert resumed["state"]["review_approved"] is True

        async with postgres_checkpointer() as saver:
            checkpoint = await saver.aget_tuple(
                {"configurable": {"thread_id": thread_id}}
            )
        assert checkpoint is not None
        saved_checkpoint = repr(checkpoint)
        assert github_token not in saved_checkpoint
        assert "github_token" not in saved_checkpoint
    finally:
        async with postgres_checkpointer() as saver:
            await saver.adelete_thread(thread_id)


@pytest.mark.asyncio
async def test_finalize_drops_fake_citations_and_review_lines():
    result = await finalize(
        {
            "user_id": 7,
            "repo_id": 9,
            "thread_id": "validate",
            "mode": "review",
            "input": "review it",
            "draft": "Grounded at a.py:1-3; fake at ghost.py:90-99.",
            "context": [{"path": "a.py", "start_line": 1, "end_line": 3}],
            "added_lines": [{"path": "a.py", "line": 2}],
            "review_comments": [
                {"path": "a.py", "line": 2, "body": "Valid finding."},
                {"path": "a.py", "line": 3, "body": "Not an added line."},
            ],
        }
    )

    assert result["final"] == "Grounded at a.py:1-3; fake at ."
    assert result["low_confidence"] is True
    assert result["review_comments"] == [
        {"path": "a.py", "line": 2, "body": "Valid finding."}
    ]


@pytest.mark.asyncio
async def test_ask_event_stream_has_phase_two_contract(agent_runtime):
    runner, _scenario = agent_runtime
    state = {
        "user_id": 7,
        "repo_id": 9,
        "thread_id": "ask-stream",
        "mode": "ask",
        "input": "What does a do?",
        "top_k": 8,
        "messages": [],
        "retries": 0,
    }

    events = [event async for event in runner.astream_events(state)]

    assert [event["event"] for event in events] == [
        "step",
        "step",
        "token",
        "token",
        "token",
        "final",
    ]
    assert events[0]["data"]["name"] == "retrieving"
    assert events[1]["data"] == {"name": "retrieved", "count": 1}
    assert events[-1]["data"]["answer"].endswith("a.py:1-3")


def test_checkpoint_dsn_converts_asyncpg_driver():
    dsn = _psycopg_dsn("postgresql+asyncpg://user:secret@db:5432/repomind")

    assert dsn == "postgresql://user:secret@db:5432/repomind"


def test_checkpoint_dsn_converts_asyncpg_ssl_parameter():
    dsn = _psycopg_dsn(
        "postgresql+asyncpg://user:secret@db:5432/repomind?ssl=require"
    )

    assert dsn == "postgresql://user:secret@db:5432/repomind?sslmode=require"


def test_checkpoint_dsn_rejects_non_postgres():
    with pytest.raises(ValueError, match="requires a PostgreSQL"):
        _psycopg_dsn("sqlite+aiosqlite:///./test.db")
