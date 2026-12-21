import ast
import difflib
import json
import logging
from collections import Counter
from typing import Any, Optional

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from app.agents.state import AgentState
from app.agents.tool_policy import restrict, restrict_ids

logger = logging.getLogger(__name__)


class ListDocumentsInput(BaseModel):
    filename: str | None = Field(
        default=None,
        description="Optional filename or partial filename to fuzzy-match against available documents.",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=10,
        description="Maximum number of matching documents to return.",
    )


def _state_ids(state: AgentState) -> tuple[str, str | None]:
    return state.get("user_id", ""), state.get("chat_id")


def _latest_user_message(state: AgentState) -> str:
    for message in reversed(state.get("messages") or []):
        if getattr(message, "type", "") == "human":
            return str(getattr(message, "content", "") or "").strip()
    return ""


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(part for part in parts if part).strip()
    return str(content or "").strip()


def build_execution_tool_query(state: AgentState) -> str:
    """Build a search query for executor tool selection."""
    execution_query = str(state.get("execution_query") or "").strip()
    if execution_query:
        return execution_query

    planned_parts: list[str] = []
    execution_brief = str(state.get("execution_brief") or "").strip()
    execution_plan = str(state.get("execution_plan") or "").strip()
    if execution_brief:
        planned_parts.append(f"Execution brief:\n{execution_brief}")
    if execution_plan:
        planned_parts.append(f"Execution plan:\n{execution_plan}")
    if planned_parts:
        return "\n\n".join(planned_parts)

    parts: list[str] = []

    summary = str(state.get("message_summary") or "").strip()
    if summary:
        parts.append(f"Summary:\n{summary}")

    recent_messages = state.get("messages") or []
    recent_context: list[str] = []
    for message in reversed(recent_messages):
        if isinstance(message, ToolMessage):
            continue
        role = None
        if isinstance(message, HumanMessage):
            role = "User"
        elif isinstance(message, AIMessage):
            role = "Assistant"
        elif isinstance(message, SystemMessage):
            continue
        elif getattr(message, "type", "") == "human":
            role = "User"
        elif getattr(message, "type", "") == "ai":
            role = "Assistant"
        else:
            continue

        text = _message_text(getattr(message, "content", ""))
        if not text:
            continue

        recent_context.append(f"{role}: {text}")
        if len(recent_context) >= 6:
            break

    if recent_context:
        parts.append("Recent conversation:\n" + "\n".join(reversed(recent_context)))

    return "\n\n".join(part for part in parts if part).strip()


def _infer_search_category(query: str, matches: list[dict[str, Any]]) -> str:
    integrations = [str(match.get("integration") or "").strip() for match in matches if match.get("integration")]
    if integrations:
        return Counter(integrations).most_common(1)[0][0]

    normalized = query.lower()
    if any(token in normalized for token in ("sheet", "spreadsheet", "tab", "row", "column", "cell")):
        return "google_sheets"
    if any(token in normalized for token in ("document", "invoice", "pdf", "contract", "file")):
        return "rag"
    if any(token in normalized for token in ("attachment", "upload", "uploaded")):
        return "attachments"
    return "general"


def _tool_search_interrupt_question(category: str, query: str) -> str:
    if category == "google_sheets":
        return (
            "I keep searching spreadsheet tools but still need a clearer instruction. "
            "Tell me exactly what you want to do in the spreadsheet."
        )
    if category == "rag":
        return (
            "I keep searching document tools but still need a clearer instruction. "
            "Tell me which document, file, or business question you want me to focus on."
        )
    if category == "attachments":
        return (
            "I keep searching attachment tools but still need a clearer instruction. "
            "Tell me which uploaded file to inspect and what you want from it."
        )
    return (
        "I keep searching for the right tools but still need a clearer instruction. "
        "Please describe exactly what you want me to do."
    )


def get_core_tools(state: AgentState) -> list:
    """Build the core tools that remain available across execution turns."""
    user_id, _ = _state_ids(state)
    organization_id = state.get("organization_id", "")

    @tool("request_clarification")
    async def request_clarification(
        question: str,
        field: str | None = None,
        options: list[str] | None = None,
        interrupt_type: str = "text_input",
        reason: str = "",
    ) -> dict:
        """Ask the user for missing information and return their answer."""
        answer = interrupt(
            {
                "question": question,
                "field": field,
                "options": options or [],
                "interrupt_type": interrupt_type or "text_input",
                "reason": reason,
            }
        )
        return {"ok": True, "user_response": answer}

    @tool("rag_retrieve")
    async def rag_retrieve(query: str, k: int = 5, filename: Optional[str] = None) -> dict:
        """Search the organization's indexed business documents and return citable passages.
        Use this for any question about what the documents say. Optionally filter by a specific filename.
        Each passage has a `cite` tag such as [#a3f91c]: put the tag right after every statement or figure
        taken from that passage.
        """
        from app.db.base import session_scope
        from app.services.rag_service import retrieve_passages
        from app.services.user_settings_service import UserSettingsError

        try:
            async with session_scope() as session:
                passages = await retrieve_passages(
                    query=query,
                    organization_id=organization_id,
                    user_id=user_id,
                    session=session,
                    k=int(k or 5),
                    filename=filename,
                )
        except UserSettingsError as exc:
            return {"ok": False, "error": str(exc)}
        if not passages:
            return {"ok": True, "query": query, "passages": [],
                    "note": "Nothing relevant was found in the documents."}
        return {
            "ok": True,
            "query": query,
            "passages": [
                {"cite": f"[#{p['id']}]", "file": p["filename"], "pages": p["pages"], "section": p["section"],
                 "text": p["text"]}
                for p in passages
            ],
        }

    return [request_clarification, rag_retrieve]


def get_clarification_tools(state: AgentState) -> list:
    return [tool for tool in get_core_tools(state) if tool.name == "request_clarification"]


def get_rag_tools(state: AgentState) -> list:
    return [tool for tool in get_core_tools(state) if tool.name == "rag_retrieve"]


def get_document_listing_tools(state: AgentState) -> list:
    user_id, chat_id = _state_ids(state)
    organization_id = state.get("organization_id", "")

    @tool("list_documents", args_schema=ListDocumentsInput)
    async def list_documents(filename: str | None = None, limit: int = 5) -> dict:
        """List available documents from chat uploads and indexed knowledge-base documents.

        Optionally provide a filename or partial filename to return the closest matching documents.
        Results include the document source so you know whether a file is a chat upload or an indexed document.
        If you later need to read an indexed knowledge-base document, route that task to the planner.
        """
        from app.db.base import session_scope
        from app.services.rag_service import list_organization_documents
        from app.tools.chat_attachments_tools import list_chat_attachments_metadata

        max_results = max(1, min(int(limit or 5), 10))
        search_value = (filename or "").strip().lower()

        chat_documents = await list_chat_attachments_metadata(user_id=user_id, chat_id=chat_id)
        async with session_scope() as session:
            indexed_documents = await list_organization_documents(organization_id, session)

        combined: list[dict[str, Any]] = []
        for document in chat_documents:
            combined.append(
                {
                    "id": str(document.get("id") or ""),
                    "filename": str(document.get("filename") or ""),
                    "source": "chat_upload",
                    "source_label": "Chat Upload",
                    "content_type": document.get("content_type"),
                    "size": document.get("size"),
                }
            )
        for document in indexed_documents:
            combined.append(
                {
                    "id": str(document.get("id") or ""),
                    "filename": str(document.get("filename") or ""),
                    "source": "indexed_document",
                    "source_label": "Indexed Document",
                    "created_at": document.get("created_at"),
                }
            )

        if search_value:
            scored: list[tuple[float, dict[str, Any]]] = []
            for document in combined:
                doc_name = str(document.get("filename") or "").strip()
                if not doc_name:
                    continue
                lowered_name = doc_name.lower()
                ratio = difflib.SequenceMatcher(None, search_value, lowered_name).ratio()
                if search_value in lowered_name:
                    ratio += 0.4
                scored.append((ratio, document))
            scored.sort(key=lambda item: (item[0], item[1].get("filename", "")), reverse=True)
            documents = [document for score, document in scored if score > 0][:max_results]
        else:
            documents = combined[:max_results]

        return {
            "ok": True,
            "query": filename or "",
            "documents": documents,
        }

    return [list_documents]


def get_chat_control_tools(state: AgentState) -> list:
    @tool("delegate_to_planner")
    def delegate_to_planner(execution_brief: str) -> dict:
        """Hand off the current request to the planner with a concise execution brief."""
        return {
            "ok": True,
            "chat_route": "planner",
            "execution_brief": execution_brief.strip(),
        }

    return [delegate_to_planner]


def get_registry_control_tools(state: AgentState) -> list:
    from app.agents.tool_registry import get_tool_registry

    registry = get_tool_registry()

    @tool("search_available_tools")
    async def search_available_tools(query: str, limit: int = 5) -> dict:
        """Search for additional tools semantically when the current selection is insufficient."""
        active_tool_ids = state.get("active_tool_ids") or []
        from app.agents.tool_policy import is_allowed

        results = await registry.search(
            query,
            state,
            limit=max(1, min(int(limit or 5), 8)),
            exclude_ids=active_tool_ids,
        )
        results = [r for r in results if is_allowed(state, r.metadata.name)]
        matches = registry.describe([result.metadata.id for result in results])
        tool_ids = [result["id"] for result in matches]
        search_category = _infer_search_category(query, matches)

        same_category = state.get("last_tool_search_category") == search_category
        same_query = (state.get("last_tool_search_query") or "").strip().lower() == query.strip().lower()
        streak = int(state.get("consecutive_tool_searches") or 0)
        if same_category or same_query:
            streak += 1
        else:
            streak = 1

        if streak >= 3:
            user_response = interrupt(
                {
                    "question": _tool_search_interrupt_question(search_category, query),
                    "interrupt_type": "text_input",
                    "reason": "tool_search_needs_clarification",
                }
            )
            return {
                "ok": True,
                "query": query,
                "search_category": search_category,
                "selected_tool_ids": [],
                "matches": [],
                "needs_user_clarification": True,
                "user_response": user_response,
            }

        result = {
            "ok": True,
            "query": query,
            "search_category": search_category,
            "selected_tool_ids": tool_ids,
            "matches": matches,
        }
        logger.info(
            "search_available_tools query=%r active_tool_ids=%s selected_tool_ids=%s matches=%s",
            query,
            active_tool_ids,
            tool_ids,
            matches,
        )
        return result

    return [search_available_tools]


# Tools chat may use directly for single-step requests. Calendar changes pause for approval
# inside the tool. Spreadsheet writes (which also pause for approval) stay with the planner:
# they need headers and ranges first.
CHAT_FAST_TOOL_IDS = (
    "calendar_list_events", "calendar_find_free_slots", "calendar_create_event", "calendar_update_event",
    "calendar_delete_event", "sheets_read_table", "sheets_list_tabs", "sheets_read_range", "sheets_get_headers", "sheets_get_metadata",
)
CHAT_TOOL_LIMIT = 4
CHAT_TOOL_MIN_SCORE = 4.0  # at least one tag or tool-name match; a chance word isn't enough


def select_chat_tool_ids(state: AgentState) -> list[str]:
    """Pick tools for this turn from the user's message, before chat's first model call.

    Keyword-only on purpose: it costs no network time, and no match simply leaves chat with
    delegate_to_planner, whose executor still has semantic search. A message that matches
    nothing falls back to the previous one, so "and on Friday?" keeps its context.
    """
    from app.agents.tool_registry import get_tool_registry

    from app.agents.tool_policy import restrict_ids

    candidates = list(CHAT_FAST_TOOL_IDS)
    if not state.get("user_timezone"):
        candidates.append("calendar_now")  # otherwise local time is already in the prompt
    candidates = restrict_ids(state, candidates)

    registry = get_tool_registry()
    human_messages = [
        str(getattr(m, "content", "") or "") for m in state.get("messages") or [] if getattr(m, "type", "") == "human"
    ]
    for text in reversed(human_messages[-2:]):
        selected = registry.keyword_search(text, tool_ids=candidates, limit=CHAT_TOOL_LIMIT, min_score=CHAT_TOOL_MIN_SCORE)
        if selected:
            return _with_sheet_table_reader(selected, candidates)
    return []


def _with_sheet_table_reader(selected: list[str], candidates: list[str]) -> list[str]:
    """Any spreadsheet read also gets sheets_read_table, listed first, so one call answers it
    instead of three (list tabs, get headers, read rows)."""
    if "sheets_read_table" not in candidates or not any(t.startswith("sheets_") for t in selected):
        return selected
    rest = [t for t in selected if t != "sheets_read_table"]
    return ["sheets_read_table", *rest][:CHAT_TOOL_LIMIT]


def get_chat_local_tools(state: AgentState) -> list:
    from app.agents.tool_registry import get_tool_registry
    from app.tools.chat_attachments_tools import get_chat_attachment_read_tools

    user_id, chat_id = _state_ids(state)
    tools = get_chat_control_tools(state)
    tools.extend(get_clarification_tools(state))
    tools.extend(get_rag_tools(state))
    tools.extend(get_document_listing_tools(state))
    tools.extend(get_chat_attachment_read_tools(user_id=user_id, chat_id=chat_id))
    tools.extend(get_memory_tools_for(state))
    tools.extend(get_tool_registry().load(state.get("chat_tool_ids") or [], state))
    return restrict(state, tools)


def get_memory_tools_for(state: AgentState) -> list:
    from app.tools.memory_tools import get_memory_tools

    user_id, chat_id = _state_ids(state)
    return get_memory_tools(
        organization_id=state.get("organization_id", ""), user_id=user_id, role=state.get("role"), chat_id=chat_id
    )


def get_planner_tools(state: AgentState) -> list:
    from app.tools.chat_attachments_tools import get_chat_attachment_read_tools

    user_id, chat_id = _state_ids(state)
    tools = get_clarification_tools(state)
    tools.extend(get_rag_tools(state))
    tools.extend(get_document_listing_tools(state))
    if not searched_tools_already(state, "planner"):
        tools.extend(get_registry_control_tools(state))
    tools.extend(get_chat_attachment_read_tools(user_id=user_id, chat_id=chat_id))
    tools.extend(t for t in get_memory_tools_for(state) if t.name == "recall_memory")
    return restrict(state, tools)


async def select_initial_tool_ids(state: AgentState) -> list[str]:
    from app.agents.tool_registry import get_tool_registry

    registry = get_tool_registry()
    execution_query = build_execution_tool_query(state)
    if not execution_query:
        return []

    results = await registry.search(execution_query, state, limit=6)
    return restrict_ids(state, [result.metadata.id for result in results])


async def build_tools_for_agent(state: AgentState) -> list:
    """Build only the currently relevant tools for the execution agent."""
    from app.agents.tool_registry import get_tool_registry

    registry = get_tool_registry()
    active_tool_ids = list(state.get("active_tool_ids") or await select_initial_tool_ids(state))
    tools = [] if searched_tools_already(state, "executor") else get_registry_control_tools(state)
    tools.extend(registry.load(active_tool_ids, state))

    loaded_names = {tool.name for tool in tools}
    for core_tool in get_core_tools(state):
        if core_tool.name not in loaded_names:
            tools.append(core_tool)
            loaded_names.add(core_tool.name)

    return restrict(state, tools)


def _parse_tool_message_content(content: Any) -> dict[str, Any] | None:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            return json.loads(content)
        except Exception:
            try:
                parsed = ast.literal_eval(content)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return None
    if isinstance(content, list):
        text_parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_parts.append(str(item.get("text", "")))
        if text_parts:
            try:
                return json.loads("".join(text_parts))
            except Exception:
                try:
                    parsed = ast.literal_eval("".join(text_parts))
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    return None
    return None


def _tool_call_args(state: AgentState) -> dict[str, dict]:
    """Arguments of the tool calls just executed, by tool_call_id."""
    for message in reversed(state.get("messages") or []):
        calls = getattr(message, "tool_calls", None)
        if calls:
            return {call.get("id"): call.get("args") or {} for call in calls}
    return {}


async def _log_activity(state: AgentState, tool_name: str, args: dict, payload: dict) -> None:
    """Remember successful actions (meeting booked, rows added…) as activity. Never raises."""
    from app.services.memory_service import describe_tool_activity, record_activity

    try:
        described = describe_tool_activity(tool_name, args, payload)
        if not described:
            return
        content, scope = described
        user_id, chat_id = _state_ids(state)
        await record_activity(
            organization_id=state.get("organization_id", ""), user_id=user_id,
            content=content, scope=scope, chat_id=chat_id,
        )
    except Exception:
        logger.warning("memory.activity.hook_failed tool=%s", tool_name, exc_info=True)


async def common_tool_node(state: AgentState) -> dict:
    """Execute the latest AIMessage tool calls."""
    active_agent = state.get("active_agent") or "executor"
    if active_agent == "chat":
        tools = get_chat_local_tools(state)
    elif active_agent == "planner":
        tools = get_planner_tools(state)
    else:
        tools = await build_tools_for_agent(state)
    node = ToolNode(tools)
    result = await node.ainvoke(state)

    # The executor stores its selection, so nothing here needs to search again.
    active_tool_ids = list(state.get("active_tool_ids") or [])
    tool_calls_made = list(state.get("tool_calls_made") or [])
    result.setdefault("active_agent", active_agent)

    call_args = _tool_call_args(state)
    for message in result.get("messages") or []:
        if not isinstance(message, ToolMessage):
            continue

        if message.name and message.name not in tool_calls_made:
            tool_calls_made.append(message.name)

        payload = _parse_tool_message_content(message.content) or {}
        await _log_activity(state, message.name or "", call_args.get(message.tool_call_id, {}), payload)

        if message.name == "delegate_to_planner":
            execution_brief = str(payload.get("execution_brief") or "").strip()
            if not execution_brief:
                execution_brief = "Review the latest user request and plan the required operational steps."
            result["chat_route"] = "planner"
            result["execution_brief"] = execution_brief
            result["execution_plan"] = ""
            result["execution_steps"] = []
            result["execution_query"] = ""
            result["execution_completed"] = False
            result["planner_iterations"] = 0
            result["active_agent"] = "planner"
            result["active_tool_ids"] = []
            continue

        if message.name != "search_available_tools":
            continue

        search_category = str(payload.get("search_category") or "general")
        search_query = str(payload.get("query") or "").strip()

        if payload.get("needs_user_clarification"):
            result["last_tool_search_category"] = ""
            result["last_tool_search_query"] = ""
            result["consecutive_tool_searches"] = 0
            continue

        for tool_id in payload.get("selected_tool_ids") or []:
            if tool_id not in active_tool_ids:
                active_tool_ids.append(tool_id)

        same_category = state.get("last_tool_search_category") == search_category
        same_query = (state.get("last_tool_search_query") or "").strip().lower() == search_query.lower()
        previous_streak = int(state.get("consecutive_tool_searches") or 0)
        if same_category or same_query:
            consecutive_searches = previous_streak + 1
        else:
            consecutive_searches = 1

        result["last_tool_search_category"] = search_category
        result["last_tool_search_query"] = search_query
        result["consecutive_tool_searches"] = consecutive_searches

    called_search_tool = any(
        isinstance(message, ToolMessage) and message.name == "search_available_tools"
        for message in result.get("messages") or []
    )
    if not called_search_tool:
        result["last_tool_search_category"] = ""
        result["last_tool_search_query"] = ""
        result["consecutive_tool_searches"] = 0

    result["active_tool_ids"] = active_tool_ids
    result["tool_calls_made"] = tool_calls_made
    return result


def tag_agent_message(message, agent: str):
    """Mark an AI message with the agent that produced it (kept in checkpoints, never sent to the model)."""
    message.response_metadata = {**(getattr(message, "response_metadata", None) or {}), "agent": agent}
    return message


def agent_scratchpad(messages: list, agent: str) -> list:
    """The trailing tool rounds that `agent` itself made: its tool calls and their results, in order.

    Planner and executor share one message list. Each must see the results of its own calls (or it
    repeats them), and must not be sent the other's calls: tool names it wasn't given, and items its
    provider may reject. A tool result is kept only together with the call that produced it.
    """
    rounds: list = []
    pending_results: list = []
    for message in reversed(messages or []):
        if getattr(message, "type", "") == "tool":
            pending_results.append(message)
            continue
        is_own_call = (
            getattr(message, "type", "") == "ai"
            and getattr(message, "tool_calls", None)
            and (getattr(message, "response_metadata", None) or {}).get("agent") == agent
        )
        if not is_own_call:
            break
        rounds = [message, *reversed(pending_results), *rounds]
        pending_results = []
    return rounds


def searched_tools_already(state: AgentState, agent: str) -> bool:
    """Whether `agent` has a tool-search result this turn. One search is allowed per agent: repeated
    searches were the main cause of slow multi-step requests (each round is a full model call).
    Only completed searches count, so the tool step that runs the first search still has the tool."""
    return any(
        getattr(message, "type", "") == "tool" and getattr(message, "name", "") == "search_available_tools"
        for message in agent_scratchpad(state.get("messages") or [], agent)
    )


def last_message_has_tool_calls(state: AgentState) -> bool:
    messages = state.get("messages") or []
    if not messages:
        return False
    last = messages[-1]
    return bool(getattr(last, "tool_calls", None))
