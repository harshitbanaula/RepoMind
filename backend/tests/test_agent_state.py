
from typing import get_args, get_type_hints

from langchain_core.messages import HumanMessage
from langgraph.graph.message import add_messages

from app.agents.state import AgentState


def test_required_state_fields():
    required = AgentState.__required_keys__

    assert "mode" in required
    assert "user_id" in required
    assert "repo_id" in required
    assert "thread_id" in required
    assert "input" in required


def test_workflow_specific_fields_are_optional():
    required = AgentState.__required_keys__

    assert "context" not in required
    assert "draft" not in required
    assert "critique" not in required
    assert "review_comments" not in required
    assert "low_confidence" not in required


def test_messages_use_add_messages_reducer():
    hints = get_type_hints(AgentState, include_extras=True)

    message_annotation = hints["messages"]
    annotation_args = get_args(message_annotation)

    assert add_messages in annotation_args


def test_add_messages_appends_new_messages():
    first = HumanMessage(content="First question")
    second = HumanMessage(content="Follow-up question")

    updated = add_messages([first], [second])

    assert len(updated) == 2
    assert updated[0].content == "First question"
    assert updated[1].content == "Follow-up question"


def test_state_does_not_contain_github_token():
    fields = AgentState.__annotations__

    assert not any("token" in field.lower() for field in fields)
