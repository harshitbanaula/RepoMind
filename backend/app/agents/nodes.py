"""LangGraph nodes for grounded ask and pull request review workflows."""

import json
import re
import shlex
from typing import Any, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langchain_groq import ChatGroq
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field

from app.agents.state import AgentMode, AgentState
from app.agents.events import dispatch_agent_event
from app.core.config import get_settings
from app.rag.retriever import hybrid_search


class AgentContext(TypedDict, total=False):
    """Ephemeral invocation context; values here are not checkpointed."""

    github_token: str


class RouteOutput(BaseModel):
    mode: AgentMode


class CriticOutput(BaseModel):
    passed: bool
    critique: str
    low_confidence: bool


class ReviewComment(BaseModel):
    path: str
    line: int
    body: str


class ReviewDraft(BaseModel):
    summary: str = ""
    comments: list[ReviewComment] = Field(default_factory=list)


def _llm(*, temperature: float = 0.0, streaming: bool = False) -> ChatGroq:
    settings = get_settings()
    if not settings.groq_api_key:
        raise RuntimeError("GROQ_API_KEY is required to run the agent")
    return ChatGroq(
        model=settings.groq_model,
        api_key=settings.groq_api_key,
        temperature=temperature,
        streaming=streaming,
    )


def _mcp_client(server: str) -> MultiServerMCPClient:
    settings = get_settings()
    command = (
        settings.mcp_repo_search_server_cmd
        if server == "repo_search"
        else settings.mcp_github_server_cmd
    )
    parts = shlex.split(command)
    if not parts:
        raise RuntimeError(f"MCP command is empty for server {server}")
    return MultiServerMCPClient(
        {
            server: {
                "command": parts[0],
                "args": parts[1:],
                "transport": "stdio",
            }
        }
    )


async def _load_mcp_tool(server: str, name: str) -> BaseTool:
    client = _mcp_client(server)
    tools = await client.get_tools()
    for candidate in tools:
        if candidate.name == name:
            return candidate
    raise RuntimeError(f"MCP tool {name!r} not found on {server!r}")


async def _fetch_diff(state: AgentState, github_token: str) -> str:
    tool_get_diff = await _load_mcp_tool("github", "get_diff")
    result = await tool_get_diff.ainvoke(
        {
            "owner": state["pr_owner"],
            "repo": state["pr_repo"],
            "pr_number": state["pr_number"],
            "token": github_token,
        }
    )
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(result, dict) or not result.get("ok"):
        detail = (
            result.get("detail", "unknown MCP response")
            if isinstance(result, dict)
            else str(result)
        )
        raise RuntimeError(f"GitHub get_diff failed: {detail}")
    return str(result.get("diff", ""))


def _parse_diff(diff: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Return changed paths and added new-side line numbers from a unified diff."""
    changed_files: list[str] = []
    added_lines: list[dict[str, Any]] = []
    current_path: str | None = None
    new_line = 0
    in_hunk = False
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for line in diff.splitlines():
        if line.startswith("+++ "):
            candidate = line[4:].strip()
            current_path = candidate[2:] if candidate.startswith("b/") else candidate
            if current_path != "/dev/null" and current_path not in changed_files:
                changed_files.append(current_path)
            in_hunk = False
            continue

        hunk = hunk_re.match(line)
        if hunk:
            new_line = int(hunk.group(1))
            in_hunk = True
            continue

        if not in_hunk or current_path is None or line.startswith("\\"):
            continue
        if line.startswith("+"):
            added_lines.append({"path": current_path, "line": new_line})
            new_line += 1
        elif line.startswith("-"):
            continue
        else:
            new_line += 1

    return changed_files, added_lines


async def router(state: AgentState) -> dict[str, Any]:
    """Resolve ask/review mode, avoiding a model call when already specified."""
    mode = state.get("mode")
    if mode in ("ask", "review"):
        return {"mode": mode}

    result = await _llm().with_structured_output(RouteOutput).ainvoke(
        [
            SystemMessage(
                "Route the request to 'review' only when it asks to review a GitHub "
                "pull request. Otherwise route it to 'ask'."
            ),
            HumanMessage(state.get("input", "")),
        ]
    )
    return {"mode": result.mode}


async def retriever(
    state: AgentState, runtime: Runtime[AgentContext]
) -> dict[str, Any]:
    """Fetch review diff when needed and reuse the existing hybrid retriever."""
    query = state.get("input", "")
    await dispatch_agent_event(
        {"event": "step", "data": {"name": "retrieving", "query": query}}
    )
    pr_diff = state.get("pr_diff", "")
    changed_files = state.get("changed_files", [])
    added_lines = state.get("added_lines", [])

    if state.get("mode") == "review":
        if not pr_diff:
            context = runtime.context or {}
            github_token = context.get("github_token")
            if not github_token:
                raise ValueError("review retrieval requires a GitHub token in runtime context")
            pr_diff = await _fetch_diff(state, github_token)
        parsed_files, parsed_added_lines = _parse_diff(pr_diff)
        changed_files = parsed_files
        added_lines = parsed_added_lines
        if changed_files:
            query = f"{query}\nChanged files: {' '.join(changed_files)}"

    chunks = await hybrid_search(
        state["user_id"],
        state["repo_id"],
        query,
        top_k=int(state.get("top_k", 8)),
    )
    await dispatch_agent_event(
        {"event": "step", "data": {"name": "retrieved", "count": len(chunks)}}
    )
    result: dict[str, Any] = {"context": chunks}
    if state.get("mode") == "review":
        result.update(
            pr_diff=pr_diff,
            changed_files=changed_files,
            added_lines=added_lines,
        )
    return result


async def _scoped_search_tool(state: AgentState) -> BaseTool:
    """Hide user and repository IDs from the model-facing MCP tool schema."""
    mcp_search = await _load_mcp_tool("repo_search", "search_code")
    repo_id = state["repo_id"]
    user_id = state["user_id"]

    @tool("search_code")
    async def search_code(query: str, top_k: int = 8) -> str:
        """Search this user's indexed repository for relevant code."""
        result = await mcp_search.ainvoke(
            {
                "repo_id": repo_id,
                "user_id": user_id,
                "query": query,
                "top_k": top_k,
            }
        )
        if not isinstance(result, str):
            return json.dumps(result, ensure_ascii=False, default=str)
        return result

    return search_code


def _messages_for_agent(state: AgentState) -> tuple[list[Any], list[Any]]:
    mode = state["mode"]
    if mode == "review":
        system = (
            "You are a careful pull request reviewer. Use repository search tools when useful. "
            "Report only concrete, actionable bugs supported by the diff and retrieved context. "
            "Do not invent file paths or line numbers."
        )
        user_content = (
            f"Pull request request: {state['input']}\n\n"
            f"Unified diff:\n{state.get('pr_diff', '')}\n\n"
            f"Retrieved context:\n{json.dumps(state.get('context', []), ensure_ascii=False)}"
        )
        if state.get("critique"):
            user_content += (
                f"\n\nCritic feedback to address: {state['critique']}\n"
                f"Previous draft: {state.get('draft', '')}"
            )
    else:
        system = (
            "You are RepoMind. Answer only from the retrieved repository context. "
            "Cite each factual claim using path:start-end citations from that context. "
            "Say plainly when the context is insufficient."
        )
        user_content = (
            f"Question: {state['input']}\n\n"
            f"Retrieved context:\n{json.dumps(state.get('context', []), ensure_ascii=False)}"
        )
        if state.get("critique"):
            user_content += (
                f"\n\nRevise the previous answer using this critic feedback: "
                f"{state['critique']}\nPrevious draft: {state.get('draft', '')}"
            )

    prior = list(state.get("messages", []))
    current_input = HumanMessage(user_content)
    return [SystemMessage(system), *prior, current_input], [current_input]


async def agent(state: AgentState) -> dict[str, Any]:
    """Generate a grounded draft, using a scoped MCP search tool when needed."""
    search_tool = await _scoped_search_tool(state)
    messages, new_messages = _messages_for_agent(state)
    stream_tokens = state["mode"] == "ask"
    model = _llm(streaming=stream_tokens).bind_tools([search_tool])
    tools = {search_tool.name: search_tool}

    # Bound tool turns prevent a malformed model response from looping forever.
    for _ in range(6):
        if stream_tokens:
            response = None
            async for chunk in model.astream(messages):
                if response is None:
                    response = chunk
                else:
                    response = response + chunk
                if isinstance(chunk.content, str) and chunk.content:
                    await dispatch_agent_event(
                        {"event": "token", "data": {"text": chunk.content}}
                    )
            if response is None:
                raise RuntimeError("Groq returned an empty stream")
        else:
            response = await model.ainvoke(messages)
        messages.append(response)
        new_messages.append(response)
        calls = response.tool_calls or []
        if not calls:
            break
        for call in calls:
            selected = tools.get(call.get("name", ""))
            if selected is None:
                output: Any = {"error": "unknown_tool"}
            else:
                output = await selected.ainvoke(call.get("args", {}))
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False, default=str)
            messages.append(
                ToolMessage(content=output, tool_call_id=call["id"], name=call["name"])
            )
            new_messages.append(messages[-1])
    else:
        raise RuntimeError("agent exceeded its MCP tool-call limit")

    content = response.content
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    result: dict[str, Any] = {"draft": content, "messages": new_messages}

    if state["mode"] == "review":
        structured = await _llm().with_structured_output(ReviewDraft).ainvoke(
            [
                SystemMessage(
                    "Turn the review analysis into a concise summary and actionable inline "
                    "comments. Each comment must have path, new-side line, and body. Return "
                    "only findings supported by the supplied diff/context."
                ),
                HumanMessage(
                    f"Analysis:\n{content}\n\nDiff:\n{state.get('pr_diff', '')}\n\n"
                    f"Added lines:\n{json.dumps(state.get('added_lines', []))}"
                ),
            ]
        )
        result["draft"] = structured.summary
        result["review_comments"] = [comment.model_dump() for comment in structured.comments]
    return result


async def critic(state: AgentState) -> dict[str, Any]:
    """Evaluate grounding and review quality with a structured Groq response."""
    payload = {
        "mode": state["mode"],
        "input": state["input"],
        "draft": state.get("draft", ""),
        "context": state.get("context", []),
        "diff": state.get("pr_diff", "") if state["mode"] == "review" else "",
        "review_comments": state.get("review_comments", []),
    }
    result = await _llm().with_structured_output(
        CriticOutput, method="function_calling"
    ).ainvoke(
        [
            SystemMessage(
                "Evaluate whether the draft is useful and supported by the supplied evidence. "
                "For ask mode, require citations grounded in context. For review mode, require "
                "actionable findings tied to the diff. Set low_confidence when evidence is weak."
            ),
            HumanMessage(json.dumps(payload, ensure_ascii=False, default=str)),
        ]
    )
    return {
        "critique": result.critique,
        "critic_passed": result.passed,
        "low_confidence": result.low_confidence,
    }


_CITATION_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+):(?P<start>\d+)-(?P<end>\d+)"
)


def _as_line(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


async def finalize(state: AgentState) -> dict[str, Any]:
    """Apply deterministic citation and changed-line validation."""
    final = state.get("draft", "")
    valid_citations = {
        (
            str(chunk.get("path")),
            _as_line(chunk.get("start_line")),
            _as_line(chunk.get("end_line")),
        )
        for chunk in state.get("context", [])
        if chunk.get("path") is not None
    }
    dropped_citation = False

    def validate_citation(match: re.Match[str]) -> str:
        nonlocal dropped_citation
        citation = (
            match.group("path"),
            int(match.group("start")),
            int(match.group("end")),
        )
        if citation in valid_citations:
            return match.group(0)
        dropped_citation = True
        return ""

    final = _CITATION_RE.sub(validate_citation, final)
    valid_lines = {
        (str(item.get("path")), _as_line(item.get("line")))
        for item in state.get("added_lines", [])
        if item.get("path") is not None
    }
    review_comments = [
        comment
        for comment in state.get("review_comments", [])
        if (str(comment.get("path")), _as_line(comment.get("line"))) in valid_lines
        and str(comment.get("body", "")).strip()
    ]

    citations = [
        {
            "path": chunk["path"],
            "start_line": chunk["start_line"],
            "end_line": chunk["end_line"],
        }
        for chunk in state.get("context", [])
        if all(key in chunk for key in ("path", "start_line", "end_line"))
    ]
    await dispatch_agent_event(
        {"event": "final", "data": {"answer": final.strip(), "citations": citations}}
    )
    return {
        "final": final.strip(),
        "review_comments": review_comments,
        "low_confidence": state.get("low_confidence", False) or dropped_citation,
    }
