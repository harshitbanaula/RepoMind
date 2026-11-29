"""LangGraph orchestration for ask and pull request review workflows."""

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.agents.nodes import (
    AgentContext,
    agent,
    critic,
    finalize,
    retriever,
    router,
)
from app.agents.events import dispatch_agent_event
from app.agents.state import AgentState


MAX_CRITIC_RETRIES = 1


async def _count_retry(state: AgentState) -> dict[str, int]:
    return {"retries": state.get("retries", 0) + 1}


async def _approval_gate(state: AgentState) -> dict[str, Any]:
    """Pause review mode and accept an approval decision or edited comments."""
    payload = {
        "kind": "review_approval",
        "thread_id": state["thread_id"],
        "summary": state.get("draft", ""),
        "review_comments": state.get("review_comments", []),
        "low_confidence": state.get("low_confidence", False),
    }
    await dispatch_agent_event({"event": "interrupt", "data": payload})
    decision = interrupt(payload)
    if not isinstance(decision, dict):
        decision = {"approved": bool(decision)}

    return {
        "review_approved": bool(decision.get("approved", False)),
        "review_comments": decision.get(
            "edited_comments", state.get("review_comments", [])
        ),
    }


def _after_critic(state: AgentState) -> str:
    should_retry = (
        not state.get("critic_passed", False)
        and state.get("retries", 0) < MAX_CRITIC_RETRIES
    )
    if should_retry:
        return "retry"
    if state.get("mode") == "review":
        return "approval"
    return "finalize"


def build_graph(checkpointer: Any | None = None):
    """Compile and return the shared graph, optionally with durable persistence."""
    builder = StateGraph(AgentState, context_schema=AgentContext)

    builder.add_node("router", router)
    builder.add_node("retriever", retriever)
    builder.add_node("agent", agent)
    builder.add_node("critic", critic)
    builder.add_node("retry", _count_retry)
    builder.add_node("approval", _approval_gate)
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "router")
    builder.add_edge("router", "retriever")
    builder.add_edge("retriever", "agent")
    builder.add_edge("agent", "critic")
    builder.add_conditional_edges(
        "critic",
        _after_critic,
        {
            "retry": "retry",
            "approval": "approval",
            "finalize": "finalize",
        },
    )
    builder.add_edge("retry", "agent")
    builder.add_edge("approval", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)
