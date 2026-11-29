"""Public execution interface for the LangGraph ask and review workflows."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Literal, TypedDict
from uuid import uuid4

from langgraph.types import Command

from app.agents.checkpointer import postgres_checkpointer
from app.agents.graph import build_graph
from app.agents.state import AgentState


class AgentEvent(TypedDict):
    event: Literal["step", "token", "final", "interrupt", "error"]
    data: dict[str, Any]


CheckpointerFactory = Callable[
    [], AbstractAsyncContextManager[Any]
]
GraphFactory = Callable[[Any], Any]


class AgentRunner:
    """Run graph workflows with a PostgreSQL checkpoint per thread."""

    def __init__(
        self,
        *,
        checkpointer_factory: CheckpointerFactory | None = None,
        graph_factory: GraphFactory | None = None,
    ) -> None:
        self._checkpointer_factory = checkpointer_factory or postgres_checkpointer
        self._graph_factory = graph_factory or build_graph

    @asynccontextmanager
    async def _graph(self) -> AsyncIterator[Any]:
        async with self._checkpointer_factory() as checkpointer:
            yield self._graph_factory(checkpointer)

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        if not thread_id or len(thread_id) > 255:
            raise ValueError("thread_id must contain 1 to 255 characters")
        return {"configurable": {"thread_id": thread_id}}

    async def run_ask(
        self,
        *,
        user_id: int,
        repo_id: int,
        question: str,
        top_k: int = 8,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute Ask mode and return its finalized graph state."""
        selected_thread_id = thread_id or str(uuid4())
        state: AgentState = {
            "user_id": user_id,
            "repo_id": repo_id,
            "thread_id": selected_thread_id,
            "mode": "ask",
            "input": question,
            "top_k": top_k,
            "messages": [],
            "retries": 0,
        }
        async with self._graph() as graph:
            return await graph.ainvoke(
                state,
                config=self._config(selected_thread_id),
                context={},
            )

    async def run_review(
        self,
        *,
        user_id: int,
        repo_id: int,
        pr_owner: str,
        pr_repo: str,
        pr_number: int,
        github_token: str | None,
        request: str = "Review this pull request for actionable bugs.",
        thread_id: str | None = None,
        top_k: int = 8,
    ) -> dict[str, Any]:
        """Run Review mode until the graph pauses for human approval.

        The GitHub token is supplied as ephemeral graph context and is never
        written into graph state or a checkpoint.
        """
        selected_thread_id = thread_id or str(uuid4())
        state: AgentState = {
            "user_id": user_id,
            "repo_id": repo_id,
            "thread_id": selected_thread_id,
            "mode": "review",
            "input": request,
            "top_k": top_k,
            "messages": [],
            "retries": 0,
            "pr_owner": pr_owner,
            "pr_repo": pr_repo,
            "pr_number": pr_number,
        }
        context = {"github_token": github_token} if github_token else {}
        async with self._graph() as graph:
            result = await graph.ainvoke(
                state,
                config=self._config(selected_thread_id),
                context=context,
            )
        interrupts = result.get("__interrupt__", ())
        return {
            "thread_id": selected_thread_id,
            "interrupted": bool(interrupts),
            "interrupts": interrupts,
            "pending_state": result,
        }

    async def resume_review(
        self,
        *,
        thread_id: str,
        approved: bool,
        edited_comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Resume an interrupted review with the human's decision."""
        decision: dict[str, Any] = {"approved": approved}
        if edited_comments is not None:
            decision["edited_comments"] = edited_comments
        async with self._graph() as graph:
            result = await graph.ainvoke(
                Command(resume=decision),
                config=self._config(thread_id),
                context={},
            )
        return {
            "thread_id": thread_id,
            "interrupted": bool(result.get("__interrupt__", ())),
            "state": result,
        }

    async def astream_events(
        self,
        state: AgentState,
        *,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Yield typed workflow events from LangChain's v2 event stream."""
        thread_id = state["thread_id"]
        try:
            async with self._graph() as graph:
                async for event in graph.astream_events(
                    state,
                    config=self._config(thread_id),
                    version="v2",
                    kwargs={"context": context or {}},
                ):
                    if (
                        event.get("event") == "on_custom_event"
                        and event.get("name") == "repomind_event"
                    ):
                        payload = event.get("data", {})
                        kind = payload.get("event")
                        data = payload.get("data", {})
                        if kind in ("step", "token", "final", "interrupt"):
                            yield {"event": kind, "data": data}
        except Exception as exc:  # noqa: BLE001
            yield {"event": "error", "data": {"message": str(exc)}}


_default_runner = AgentRunner()


async def run_ask(**kwargs: Any) -> dict[str, Any]:
    return await _default_runner.run_ask(**kwargs)


async def run_review(**kwargs: Any) -> dict[str, Any]:
    return await _default_runner.run_review(**kwargs)


async def resume_review(**kwargs: Any) -> dict[str, Any]:
    return await _default_runner.resume_review(**kwargs)


async def astream_events(
    state: AgentState, *, context: dict[str, Any] | None = None
) -> AsyncIterator[AgentEvent]:
    async for event in _default_runner.astream_events(state, context=context):
        yield event
