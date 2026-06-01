"""Tool routing — runs a ReAct loop with the user's MCP tools + built-ins."""

from __future__ import annotations

import json

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.prebuilt import create_react_agent

from ... import audit
from ...models.registry import Role, chat_for
from ...tools.builtin_tools import builtin_tools_for
from ...tools.mcp_loader import load_user_mcp_tools
from ..state import JaiState

log = structlog.get_logger()

# ReAct loop budget. The Shoutout-style "this month vs last month across
# 3 tables" question needs ~6 db_query_table calls + a describe_schema +
# a list_projects. Each tool round-trip is 2 graph steps, so the default
# 25 is tight. 60 leaves comfortable headroom without risking runaways.
_RECURSION_LIMIT = 60


SYSTEM = (
    "You are JAI's tool-using executor. You have access to the user's "
    "connected integrations (Gmail, Calendar, etc.) plus built-in tools to "
    "read/write the user's own tasks, notes, memory, AND to query the "
    "user's connected external Supabase projects (Shoutout, etc.). "
    "Call the right tools to complete the user's request. When done, "
    "respond with a concise, plain-English summary of what you did and the "
    "result. Be specific about counts, IDs, and what's still pending.\n\n"
    "For questions about a CONNECTED Supabase project (the user said a name "
    "like 'shoutout' or 'my production db' or 'orders from X'):\n"
    "  1. db_list_projects → confirm the slug.\n"
    "  2. db_list_tables(slug) → the COMPLETE list of table names. Read it "
    "     fully; the table you need is in here even if the name differs "
    "     from the user's wording (e.g. 'donations' may be "
    "     'donation_messages', 'deposits' may be 'sponsor_deposits'). "
    "     NEVER conclude a table is 'missing' without checking this list.\n"
    "  3. db_describe_schema(slug, table='<name>') for EACH relevant table "
    "     to get its real column names (e.g. the amount column might be "
    "     'amount' or 'amount_cents').\n"
    "  4. db_aggregate(...) for COUNTS and TOTALS. This is the reliable "
    "     way to get stats — do NOT use db_query_table with 'amount.sum()' "
    "     (Supabase disables server-side SUM, it will error). For "
    "     month-over-month, pass the full date span with "
    "     group_by_month=True to get BOTH months in one call:\n"
    "       db_aggregate(slug, table, sum_column='amount', "
    "       date_column='created_at', since='<first of last month>', "
    "       until='<first of next month>', group_by_month=True)\n"
    "  5. For 'ignore X / only paid' style filters, add them to `filters` "
    "     (e.g. {'type':'eq.reload','fortis_transaction_id':'not.is.null'} "
    "     for real paid deposits vs free credits).\n"
    "NEVER report data as 'missing' or 'unavailable' just because a query "
    "shape failed — switch to db_aggregate, fix the column name from the "
    "schema, and retry. Only say something is missing if db_list_tables "
    "genuinely doesn't contain a relevant table.\n"
    "Final answer: report the actual numbers (counts AND dollar totals), "
    "comparing the periods the user asked for. Amounts in *_cents columns "
    "are cents — divide by 100 for dollars. Skip preambles like 'I ran a "
    "query…'."
)


async def tool_router(state: JaiState) -> dict:
    user_id = state["user_id"]
    text = state.get("input_text", "")

    mcp_tools = await load_user_mcp_tools(user_id)
    tools = builtin_tools_for(user_id) + mcp_tools

    if not tools:
        msg = (
            "I'd use a tool here, but you don't have any external integrations "
            "connected yet. Built-in tools (tasks/notes/memory) are limited — "
            "want to add a Gmail/Calendar/Linear connection in Settings?"
        )
        return {"final_text": msg, "messages": [AIMessage(content=msg)], "role_used": "tool_router"}

    # Inject today's date so the agent can resolve "this month",
    # "last month", "last 7 days" into concrete ISO bounds for filters.
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = SYSTEM + f"\n\nToday's date is {today} (UTC). Use it to resolve relative date ranges."

    llm = chat_for(Role.ORCHESTRATOR, temperature=0.2, streaming=False)
    agent = create_react_agent(llm, tools, prompt=prompt)

    # Pass a short conversation window so the agent has the same context
    # the responder does — "do that again for last week", "same but for
    # the other project" etc. need the prior turns to make sense.
    window = [m for m in (state.get("messages") or [])[-8:]]
    if not window or getattr(window[-1], "type", None) != "human":
        window = window + [HumanMessage(content=text)]

    tool_calls_used: list[str] = []
    tool_outputs: list[tuple[str, str]] = []  # (tool_name, content)
    error: str | None = None
    result_messages: list = []
    try:
        result = await agent.ainvoke(
            {"messages": window},
            config={"recursion_limit": _RECURSION_LIMIT},
        )
        result_messages = result.get("messages", []) or []
        for m in result_messages:
            for tc in getattr(m, "tool_calls", None) or []:
                name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
                if name:
                    tool_calls_used.append(name)
            # Capture ToolMessage outputs so we can synthesize a reply
            # ourselves if the model ends on an empty assistant turn.
            if getattr(m, "type", None) == "tool":
                tname = getattr(m, "name", None) or "tool"
                tcontent = m.content if isinstance(m.content, str) else str(m.content)
                if tcontent:
                    tool_outputs.append((tname, tcontent))
        final = _last_ai_text(result_messages)
    except Exception as e:
        log.exception("tool_router.failed", error=str(e))
        final = f"Tool execution failed: {e}. Want me to try a different approach?"
        error = str(e)

    # GUARD: Gemini Flash (and other tool-calling models) sometimes return
    # a final assistant message with empty content after the last tool
    # call — which surfaced to the user as "(no response)". If we have
    # tool outputs but no text, synthesize a real answer from them.
    if not final and tool_outputs:
        log.warning(
            "tool_router.empty_final_synthesizing",
            tools=tool_calls_used,
            n_outputs=len(tool_outputs),
        )
        final = await _synthesize_from_tools(text, tool_outputs)

    if not final:
        final = (
            "I ran the tools but didn't get a usable result back. "
            "Want me to try a slightly different angle?"
        )

    log.info(
        "tool_router.done",
        tools=tool_calls_used,
        n_messages=len(result_messages),
        final_chars=len(final),
        had_error=bool(error),
    )

    await audit.write(
        user_id=user_id,
        actor="agent:tool_router",
        action="tool.run",
        target=",".join(tool_calls_used)[:512] or None,
        payload={"intent": text[:200], "tools_used": tool_calls_used},
        ok=error is None,
        error=error,
    )

    return {
        "final_text": final,
        "messages": [AIMessage(content=final)],
        "role_used": "tool_router",
    }


def _last_ai_text(messages: list) -> str:
    """Return the last assistant message with non-empty string content.

    create_react_agent's terminal message can be an empty AIMessage (the
    model signalled "done" with no text). Walk backwards to find the last
    AIMessage that actually carries content.
    """
    for m in reversed(messages or []):
        if getattr(m, "type", None) != "ai":
            continue
        content = m.content
        if isinstance(content, str) and content.strip():
            return content.strip()
        # Some providers return content as a list of parts.
        if isinstance(content, list):
            parts = [p.get("text", "") if isinstance(p, dict) else str(p) for p in content]
            joined = "".join(parts).strip()
            if joined:
                return joined
    return ""


async def _synthesize_from_tools(question: str, tool_outputs: list[tuple[str, str]]) -> str:
    """Turn raw tool outputs into a plain-English answer.

    Fallback for when the ReAct model collected data but didn't write a
    final summary. Uses the RESPOND voice so the tone matches the rest of
    the chat.
    """
    blocks: list[str] = []
    for name, content in tool_outputs[-12:]:
        snippet = content if len(content) <= 1500 else content[:1500] + "…"
        blocks.append(f"[{name}]\n{snippet}")
    data = "\n\n".join(blocks)
    try:
        llm = chat_for(Role.RESPOND, temperature=0.3, streaming=False)
        res = await llm.ainvoke([
            SystemMessage(content=(
                "You are JAI. The tools below already ran and returned data. "
                "Answer the user's question directly and concisely using ONLY "
                "this data. Report concrete numbers. If a value is missing, "
                "say so briefly. No preamble about running tools."
            )),
            HumanMessage(content=f"User asked: {question}\n\nTool results:\n{data}"),
        ])
        out = res.content if isinstance(res.content, str) else str(res.content)
        if out and out.strip():
            return out.strip()
    except Exception as e:
        log.warning("tool_router.synth_failed", error=str(e)[:200])
    # Last resort: dump the most relevant raw output so the user at least
    # sees the data instead of "(no response)".
    try:
        return "Here's what the tools returned:\n\n```\n" + json.dumps(
            [{"tool": n, "result": c[:800]} for n, c in tool_outputs[-4:]],
            indent=2,
        ) + "\n```"
    except Exception:
        return tool_outputs[-1][1][:1500]
