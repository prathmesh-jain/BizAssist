"""Sheet changes pause for the user's approval; reads and refused roles never ask."""
from contextlib import asynccontextmanager

import pytest

pytestmark = pytest.mark.no_db


@pytest.fixture
def sheets(monkeypatch):
    from app.services import google_sheets_service
    from app.tools import google_sheets_tools

    calls: list[tuple[str, str]] = []
    asked: list[tuple[str, dict]] = []
    answers: list[bool] = []

    @asynccontextmanager
    async def fake_session():
        yield None

    async def fake_request(user_id, organization_id, session, method, url, **kwargs):
        calls.append((method, url))
        return {"values": [["a"]]} if method == "GET" else {"done": True}

    async def fake_metadata(**kwargs):
        return {"properties": {"title": "Accounts 2026"}, "sheets": [{"properties": {"title": "Expenses", "sheetId": 7}}]}

    def fake_approval(question, details):
        asked.append((question, details))
        return answers.pop(0) if answers else True

    monkeypatch.setattr(google_sheets_tools, "session_scope", fake_session)
    monkeypatch.setattr(google_sheets_tools, "get_spreadsheet_metadata", fake_metadata)
    monkeypatch.setattr(google_sheets_tools, "request_approval", fake_approval)
    monkeypatch.setattr(google_sheets_service, "_sheets_request", fake_request)

    def tool(name, role="member"):
        tools = google_sheets_tools.get_sheets_tools(user_id="u", organization_id="o", role=role)
        return next(t for t in tools if t.name == name)

    return tool, calls, asked, answers


APPEND = {"spreadsheet_id": "sid", "range_a1": "Expenses!A:C", "values": [["2026-01-01", "Rent", 1200]]}


async def test_write_runs_only_after_approval(sheets):
    tool, calls, asked, _ = sheets
    result = await tool("sheets_append_values").ainvoke(APPEND)
    assert result["ok"] is True
    assert [m for m, _ in calls] == ["POST"]
    question, details = asked[0]
    assert question == "Add 1 row(s) to Expenses!A:C?"
    assert details == {"spreadsheet": "Accounts 2026", "range": "Expenses!A:C", "rows": ["2026-01-01 | Rent | 1200"]}


async def test_declined_write_changes_nothing(sheets):
    tool, calls, asked, answers = sheets
    answers.append(False)
    result = await tool("sheets_clear_values").ainvoke({"spreadsheet_id": "sid", "range_a1": "Expenses!A2:C9"})
    assert result["ok"] is False and result["cancelled"] is True
    assert calls == []
    assert "deleted" in asked[0][0]


async def test_destructive_changes_say_so(sheets):
    tool, _, asked, answers = sheets
    answers.extend([False, False])
    await tool("sheets_delete_tab").ainvoke({"spreadsheet_id": "sid", "sheet_name": "Expenses"})
    await tool("sheets_delete_dimension").ainvoke(
        {"spreadsheet_id": "sid", "sheet_name": "Expenses", "dimension": "ROWS", "start_index": 1, "end_index": 3}
    )
    assert "permanently removed" in asked[0][0]
    assert asked[1][1]["delete"] == "rows 2–3"


async def test_reads_and_refused_roles_never_ask(sheets):
    tool, _, asked, _ = sheets
    read = await tool("sheets_read_range").ainvoke({"spreadsheet_id": "sid", "range_a1": "Expenses!A1"})
    assert read["ok"] is True
    blocked = await tool("sheets_append_values", role="viewer").ainvoke(APPEND)
    assert "role (viewer)" in blocked["error"]
    assert asked == []


async def test_invalid_change_fails_before_asking(sheets):
    tool, _, asked, _ = sheets
    result = await tool("sheets_insert_dimension").ainvoke(
        {"spreadsheet_id": "sid", "sheet_name": "Expenses", "dimension": "CELLS", "start_index": 0, "end_index": 1}
    )
    assert result["ok"] is False and "dimension" in result["error"]
    assert asked == []


def test_approval_interrupts_with_sheet_action(monkeypatch):
    from app.tools import approval

    seen = {}
    monkeypatch.setattr(approval, "interrupt", lambda payload: seen.update(payload) or "reject")
    from app.tools.google_sheets_tools import request_approval

    assert request_approval("Delete it?", {"tab": "X"}) is False
    assert seen["interrupt_type"] == "accept_decline" and seen["action_required"] == "approve_sheet_change"


async def test_read_table_returns_tabs_headers_and_rows_in_one_call(sheets, monkeypatch):
    from app.services import google_sheets_service

    tool, calls, asked, _ = sheets
    urls: list[str] = []

    async def fake_request(user_id, organization_id, session, method, url, **kwargs):
        urls.append(url)
        return {"values": [["Date", "Item", "Amount"], ["2026-01-01", "Rent", "1200"], ["2026-01-02", "Tea", "40"], ["x"]]}

    monkeypatch.setattr(google_sheets_service, "_sheets_request", fake_request)
    result = await tool("sheets_read_table").ainvoke({"spreadsheet_id": "sid", "max_rows": 2})
    assert result["ok"] is True and not asked
    assert result["tabs"] == ["Expenses"] and result["sheet_name"] == "Expenses"
    assert result["headers"] == ["Date", "Item", "Amount"]
    assert result["rows"] == [["2026-01-01", "Rent", "1200"], ["2026-01-02", "Tea", "40"]]
    assert result["truncated"] is True
    assert len(urls) == 1 and "Expenses" in urls[0]


async def test_read_table_falls_back_to_first_tab(sheets):
    tool, _, _, _ = sheets
    result = await tool("sheets_read_table").ainvoke({"spreadsheet_id": "sid", "sheet_name": "Nope"})
    assert result["sheet_name"] == "Expenses" and "Nope" in result["note"]
    assert result["truncated"] is False
