"""Typed state shared by the ask and pull request review graphs."""

from typing import Annotated, Any, Literal, Required, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
AgentMode = Literal["ask", "review"]


class AgentState(TypedDict, total=False):
    """Graph inputs and outputs shared across both workflows.

    User and repository identifiers are supplied by the trusted application
    layer. Credentials are deliberately excluded from graph state.
    """

    # Required workflow identity and input.
    user_id: Required[int]
    repo_id: Required[int]
    thread_id: Required[str]
    mode: Required[AgentMode]
    input: Required[str]

    # Shared conversation and retrieved repository context.
    messages: Annotated[list[AnyMessage], add_messages]
    context: list[dict[str, Any]]
    top_k: int

    # Draft, critique, and final answer/review output.
    draft: str
    critique: str
    critic_passed: bool
    retries: int
    final: str
    review_comments: list[dict[str, Any]]
    review_approved: bool
    low_confidence: bool

    # Review inputs and deterministic diff data. Credentials are runtime context,
    # never graph state, so they are not persisted by the checkpointer.
    pr_owner: str
    pr_repo: str
    pr_number: int
    pr_diff: str
    changed_files: list[str]
    added_lines: list[dict[str, Any]]
