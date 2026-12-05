"""Shared accept/decline gate for tools that change the user's data in another service.

The tool calls `request_approval` right before it acts. LangGraph pauses the run with an
interrupt, the chat shows the question and details, and the run resumes with the user's answer.
On resume LangGraph runs the tool again from the top, so anything before the call must be safe
to repeat (reads only).
"""
from __future__ import annotations

from langgraph.types import interrupt


def request_approval(question: str, details: dict, *, action: str) -> bool:
    """Pause the run until the user accepts or declines. Decline resumes with False."""
    answer = interrupt({
        "question": question,
        "interrupt_type": "accept_decline",
        "action_required": action,
        "data": details,
    })
    return answer is not False and answer not in ("reject", "decline")
