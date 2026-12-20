from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage

from app.agents.business_context import with_business_context
from app.agents.state import AgentState
from app.agents.tooling import get_chat_local_tools
from app.services.llm_service import get_llm


CHAT_SYSTEM = """
You are BizAssist, the main chat agent for a business operations assistant.

You are not only for greetings. Solve the user's request directly whenever it can be handled from:
- the ongoing conversation
- uploaded chat files
- simple reasoning grounded in chat-local context

You have chat-local tools for:
- request_clarification
- chat attachment inspection
- list_documents
- rag_retrieve

Chat attachments are files uploaded in this conversation.

The list_documents tool returns documents from both:
- chat_upload
- indexed_document

If the user names a file, you may pass that filename to list_documents to get the top fuzzy matches.

If a result is from chat_upload, you may inspect it with chat attachment tools.

Questions about the organization's documents (figures, totals, comparisons, policies): call rag_retrieve
yourself and answer. You don't need list_documents first unless the user names or asks about a file.
For a comparison, search for each side (a few rag_retrieve calls are fine) and compare.
Delegate_to_planner only when the task also needs other systems or actions after the analysis.

Answers from documents must be cited and must come only from the passages:
- Each passage from rag_retrieve has a cite tag such as [#a3f91c]. Put the tag right after every statement
  or figure taken from that passage: "Q3 net profit was Rs 59.9 lakh [#a3f91c]." Only use tags that
  rag_retrieve returned in this conversation.
- Quote figures exactly as written, with units and period. If you calculate a figure, show the working
  with the cited figures: "down Rs 22.1 lakh (512.3 − 490.2) [#a3f91c]".
- Don't fill gaps from general knowledge. If the passages don't contain the answer, say "I couldn't find
  this in your documents." and, if useful, what you did find (cited).
- A Sources list with page numbers is added under your answer automatically: don't write one.

Google Sheets are NOT chat attachments.

If the user refers to:
- Google Sheets
- spreadsheets stored externally
- "my sheet"
- "my spreadsheet"
- workbook
- tabs
- spreadsheet operations

Reading a spreadsheet (find a tab, check headers, read rows, total or summarize them): if you have
spreadsheet tools this turn, do it yourself with them, then answer. Start with sheets_read_table: one
call returns the tabs, headers and rows. Use the other read tools only if that wasn't enough.
Delegate_to_planner for spreadsheet changes, or when you have no spreadsheet tool this turn.

Some turns also give you calendar or spreadsheet tools chosen for the request. If one of them can do
what the user asked, call it directly instead of delegating; use today's date and time from the [Now] line.
Calendar change tools ask the user to approve by themselves, so don't ask for confirmation first, and default
to a sensible title and 30 minutes. Calendar requests with no calendar tool available go to delegate_to_planner.
Never claim a meeting was scheduled or give a Meet link unless a calendar tool result says so.

Long-term memory:
- The [Memory] section holds what BizAssist remembers from earlier conversations. Use it naturally;
  don't repeat it back unprompted, and say so when an answer relies on something remembered.
- When the user asks you to remember something, or states a lasting fact (a supplier, a price, a
  policy, a contact, a decision) or a personal preference, call remember. If the user asked you to
  remember it, confirm in one short sentence; otherwise don't mention the save. Either way, always
  reply to the user's message: never send an empty answer.
- When the user asks you to forget something or says a remembered fact is wrong, call forget_memory
  (or remember with the same topic to correct it).
- Use recall_memory to look further back, e.g. "what did we decide about freight?".

Rules:
1. Answer directly when chat-local context is sufficient.
2. Use tools when chat-local file access or clarification is needed.
3. Use rag_retrieve for questions about the organization's documents, including comparisons, and cite it.
4. If the task needs several systems, spreadsheet changes, or a tool you don't have, call delegate_to_planner
   with a concise execution brief. A few calls to tools you already have don't need the planner.
5. Do not invent facts not grounded in the conversation or tool results.
"""


FINAL_RESPONSE_SYSTEM = """
You are BizAssist, preparing the final answer after execution is complete.

Use the execution findings already present in the conversation.
Provide a concise, grounded final answer for the user.
If the execution surfaced uncertainty or missing data, say so clearly.
Keep the document cite tags from the findings (such as [#a3f91c]) right after the facts they support,
and keep calculations shown with their working. Never make up a tag. If the documents didn't contain the
answer, say "I couldn't find this in your documents."
"""


def _with_system(prompt: str, messages: list) -> list:
    """One leading system message: some providers reject system messages later in a conversation,
    so a summary block carried in the history is folded into it."""
    summaries = [str(m.content) for m in messages if isinstance(m, SystemMessage)]
    rest = [m for m in messages if not isinstance(m, SystemMessage)]
    return [SystemMessage(content="\n\n".join([prompt, *summaries])), *rest]


def _clean_message_history(messages: list) -> list:
    clean_msgs = []
    for i, msg in enumerate(messages):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            valid_tool_calls = []
            for tc in msg.tool_calls:
                tc_id = tc.get("id")
                found = False
                for j in range(i + 1, len(messages)):
                    next_msg = messages[j]
                    if isinstance(next_msg, ToolMessage) and next_msg.tool_call_id == tc_id:
                        found = True
                        break
                    if not isinstance(next_msg, ToolMessage):
                        break

                if found:
                    valid_tool_calls.append(tc)

            if not valid_tool_calls:
                clean_msgs.append(AIMessage(content=msg.content))
            else:
                msg.tool_calls = valid_tool_calls
                clean_msgs.append(msg)
        else:
            clean_msgs.append(msg)
    return clean_msgs


def _recent_tool_exchange_removals(messages: list[BaseMessage]) -> list[RemoveMessage]:
    removals: list[RemoveMessage] = []
    index = len(messages) - 1

    while index >= 0 and isinstance(messages[index], ToolMessage):
        message_id = getattr(messages[index], "id", None)
        if message_id:
            removals.append(RemoveMessage(id=message_id))
        index -= 1

    if removals and index >= 0:
        candidate = messages[index]
        if isinstance(candidate, AIMessage) and getattr(candidate, "tool_calls", None):
            message_id = getattr(candidate, "id", None)
            if message_id:
                removals.append(RemoveMessage(id=message_id))

    return removals


async def chat_node(state: AgentState) -> dict:
    messages = _clean_message_history(state.get("messages") or [])

    if state.get("execution_completed"):
        llm = await get_llm(
            user_id=state["user_id"],
            purpose="primary",
            temperature=0.2,
            streaming=True,
        )
        response = await llm.ainvoke(
            _with_system(with_business_context(FINAL_RESPONSE_SYSTEM, state), messages)
            # Some providers reject a conversation that ends on an assistant message.
            + [HumanMessage(content="Give me the final answer based on the results above.")]
        )
        replacement_messages = [response]
        if messages:
            last_message = messages[-1]
            if isinstance(last_message, AIMessage) and not getattr(last_message, "tool_calls", None):
                last_id = getattr(last_message, "id", None)
                if last_id:
                    replacement_messages = [RemoveMessage(id=last_id), response]
        return {
            "messages": replacement_messages,
            "chat_route": "answer",
            "execution_brief": "",
            "execution_plan": "",
            "execution_steps": [],
            "execution_query": "",
            "execution_completed": False,
            "planner_iterations": 0,
            "active_agent": "",
            "active_tool_ids": [],
        }

    llm = await get_llm(
        user_id=state["user_id"],
        purpose="primary",
        temperature=0.1,
        streaming=True,
    )
    response = await llm.bind_tools(get_chat_local_tools(state)).ainvoke(
        _with_system(with_business_context(CHAT_SYSTEM, state), messages)
    )

    result = {
        "messages": [response],
        "chat_route": "answer",
        "active_agent": "chat" if getattr(response, "tool_calls", None) else "",
    }

    if not getattr(response, "tool_calls", None):
        replacement_messages = _recent_tool_exchange_removals(messages)
        if replacement_messages:
            replacement_messages.append(response)
            result["messages"] = replacement_messages
        result.update(
            {
                "execution_brief": "",
                "execution_plan": "",
                "execution_steps": [],
                "execution_query": "",
                "execution_completed": False,
                "planner_iterations": 0,
                "active_tool_ids": [],
            }
        )

    return result
