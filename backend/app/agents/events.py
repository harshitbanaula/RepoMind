"""Helpers for optional LangGraph/LangChain streaming events."""

from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event


async def dispatch_agent_event(payload: dict[str, Any]) -> None:
    """Dispatch to active streams, and quietly skip when called standalone."""
    try:
        await adispatch_custom_event("repomind_event", payload)
    except RuntimeError as exc:
        # LangChain requires a parent run for custom events. Node helpers are
        # also called directly in unit tests and other non-streaming contexts.
        if "without a parent" not in str(exc).lower():
            raise
