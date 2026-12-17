"""LangChain tools for the organization's Google Sheets.

Read tools run directly. Every tool that changes a spreadsheet pauses for explicit approval
(an accept/decline interrupt) showing what will change, and acts only after the user accepts.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from langchain_core.tools import tool

from app.authz import can
from app.db.base import session_scope

from app.services.google_sheets_service import (
    GoogleOAuthError,
    batch_update,
    append_values,
    clear_values,
    create_sheet_tab,
    get_default_spreadsheet_id,
    get_spreadsheet_metadata,
    delete_dimension,
    delete_sheet_tab,
    insert_dimension,
    read_values,
    rename_sheet_tab,
    resize_sheet_grid,
    update_values,
)
from app.tools.approval import request_approval as _request_approval


def _build_header_map(headers: list[str]) -> dict[str, dict[str, Any]]:
    m: dict[str, dict[str, Any]] = {}
    for idx, h in enumerate(headers or [], start=1):
        key = str(h or "").strip().lower()
        if not key:
            continue
        m[key] = {"index": idx, "header": str(h)}
    return m
async def _resolve_sheet_tab(*, sid: str, preferred_tab: str | None, call) -> str:
    """Return a sheet tab name that exists.

    If preferred_tab is provided and exists, return it; otherwise return the first tab.
    """
    pref = (preferred_tab or "").strip()
    try:
        meta = await call(get_spreadsheet_metadata, spreadsheet_id=sid)
        titles = [
            (s.get("properties") or {}).get("title")
            for s in (meta.get("sheets") or [])
            if isinstance(s, dict)
        ]
        titles = [t for t in titles if isinstance(t, str) and t.strip()]
    except Exception:
        titles = []

    if pref and pref in titles:
        return pref
    if titles:
        return titles[0]
    return pref or "Sheet1"


READ_TABLE_DEFAULT_ROWS = 200
READ_TABLE_MAX_ROWS = 1000


def _quote_tab(tab: str) -> str:
    """A1 notation tab reference; quoted so names with spaces or symbols work."""
    return "'" + tab.replace("'", "''") + "'"


def _tab_titles(meta: dict | None) -> list[str]:
    titles = [
        (s.get("properties") or {}).get("title")
        for s in ((meta or {}).get("sheets") or [])
        if isinstance(s, dict)
    ]
    return [t for t in titles if isinstance(t, str) and t.strip()]


# Service calls that change spreadsheet contents or structure.
_WRITE_OPERATIONS = {
    append_values,
    update_values,
    clear_values,
    batch_update,
    create_sheet_tab,
    rename_sheet_tab,
    delete_sheet_tab,
    resize_sheet_grid,
    insert_dimension,
    delete_dimension,
}


class SheetChangeDeclined(GoogleOAuthError):
    """The user declined the change in the approval step."""


_DECLINED = {
    "ok": False,
    "cancelled": True,
    "message": "The user declined, so nothing was changed. Tell them it was cancelled; do not ask again or retry.",
}


def _error(exc: GoogleOAuthError) -> dict:
    if isinstance(exc, SheetChangeDeclined):
        return dict(_DECLINED)
    return {"ok": False, "error": str(exc)}


def request_approval(question: str, details: dict) -> bool:
    return _request_approval(question, details, action="approve_sheet_change")


_PREVIEW_ROWS = 5
_PREVIEW_CELL_CHARS = 40


def _preview_rows(values: list[list[Any]] | None) -> list[str]:
    rows = [r if isinstance(r, list) else [r] for r in (values or [])]
    preview = []
    for row in rows[:_PREVIEW_ROWS]:
        cells = [str(c if c is not None else "")[:_PREVIEW_CELL_CHARS] for c in row]
        preview.append(" | ".join(cells))
    if len(rows) > _PREVIEW_ROWS:
        preview.append(f"… and {len(rows) - _PREVIEW_ROWS} more row(s)")
    return preview


def _column_letter(index: int) -> str:
    """0-based column index to A1 letters (0 -> A, 26 -> AA)."""
    letters = ""
    index += 1
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _span(dimension: str, start: int, end: int) -> str:
    """Human-readable rows/columns for a 0-based, end-exclusive range."""
    count = max(int(end) - int(start), 0)
    if str(dimension).upper() == "COLUMNS":
        first, last = _column_letter(int(start)), _column_letter(int(end) - 1)
        return f"column {first}" if count == 1 else f"columns {first}–{last}"
    return f"row {int(start) + 1}" if count == 1 else f"rows {int(start) + 1}–{int(end)}"


def _check_dimension(kwargs: dict) -> None:
    if str(kwargs.get("dimension", "")).upper() not in ("ROWS", "COLUMNS"):
        raise GoogleOAuthError("dimension must be 'ROWS' or 'COLUMNS'")
    if int(kwargs["end_index"]) <= int(kwargs["start_index"]):
        raise GoogleOAuthError("end_index must be greater than start_index")


# batchUpdate request types that replace existing cell data (all `delete*` requests count too).
_OVERWRITING_REQUESTS = frozenset({"updateCells", "repeatCell", "cutPaste", "copyPaste", "pasteData", "findReplace", "sortRange"})


def _describe_change(fn, kwargs: dict) -> tuple[str, dict]:
    """Question and details shown to the user before a write. Destructive changes say so."""
    tab = kwargs.get("sheet_title")
    if fn is append_values:
        rows = len(kwargs.get("values") or [])
        return (
            f"Add {rows} row(s) to {kwargs['range_a1']}?",
            {"range": kwargs["range_a1"], "rows": _preview_rows(kwargs.get("values"))},
        )
    if fn is update_values:
        return (
            f"Overwrite the cells in {kwargs['range_a1']}? Their current values will be replaced.",
            {"range": kwargs["range_a1"], "new_values": _preview_rows(kwargs.get("values"))},
        )
    if fn is clear_values:
        return (
            f"Clear everything in {kwargs['range_a1']}? The cell contents will be deleted.",
            {"range": kwargs["range_a1"]},
        )
    if fn is batch_update:
        requests = kwargs.get("requests") or []
        kinds = [next(iter(r), "unknown") if isinstance(r, dict) and r else "unknown" for r in requests]
        destructive = any(k.startswith("delete") or k in _OVERWRITING_REQUESTS for k in kinds)
        question = f"Apply {len(requests)} change(s) to the spreadsheet?"
        if destructive:
            question += " Some of them delete or overwrite existing data."
        return question, {"changes": [re.sub(r"(?<!^)(?=[A-Z])", " ", k).lower() for k in kinds]}
    if fn is create_sheet_tab:
        return f"Create a new tab “{kwargs['title']}”?", {"new_tab": kwargs["title"]}
    if fn is rename_sheet_tab:
        return (
            f"Rename the tab “{tab}” to “{kwargs['new_title']}”?",
            {"tab": tab, "new_name": kwargs["new_title"]},
        )
    if fn is delete_sheet_tab:
        return (
            f"Delete the tab “{tab}”? The whole tab and all its data will be permanently removed.",
            {"tab": tab},
        )
    if fn is resize_sheet_grid:
        rows, cols = kwargs.get("row_count"), kwargs.get("column_count")
        if rows is None and cols is None:
            raise GoogleOAuthError("resize_sheet_grid requires row_count and/or column_count")
        details = {"tab": tab, "total_rows": rows, "total_columns": cols}
        return (
            f"Resize the tab “{tab}”? Any data beyond the new size will be deleted.",
            {k: v for k, v in details.items() if v is not None},
        )
    if fn is insert_dimension:
        _check_dimension(kwargs)
        span = _span(kwargs["dimension"], kwargs["start_index"], kwargs["end_index"])
        return f"Insert new {span} in “{tab}”?", {"tab": tab, "insert": span}
    if fn is delete_dimension:
        _check_dimension(kwargs)
        span = _span(kwargs["dimension"], kwargs["start_index"], kwargs["end_index"])
        return (
            f"Delete {span} from “{tab}”? Their data will be permanently removed.",
            {"tab": tab, "delete": span},
        )
    return "Change the spreadsheet?", {}


def get_sheets_tools(*, user_id: str, organization_id: str, role: str | None, chat_id: str | None = None):
    """Factory returning organization-scoped LangChain tools for Google Sheets."""

    async def _call(fn, **kwargs):
        if fn in _WRITE_OPERATIONS:
            if not can(role, "integration.use_write"):
                # Surfaces to the model as a normal tool error ({"ok": False, ...}).
                raise GoogleOAuthError(
                    f"Your role ({role or 'none'}) can read spreadsheets but not modify them."
                )
            await _approve(fn, kwargs)
        # Each Sheets call gets its own short-lived session (token refreshes are persisted on exit).
        async with session_scope() as session:
            return await fn(user_id=user_id, organization_id=organization_id, session=session, **kwargs)

    async def _approve(fn, kwargs: dict) -> None:
        """Ask the user before a change; raise SheetChangeDeclined if they say no.

        The spreadsheet lookup doubles as a connection check, so the user is never asked to
        approve a change that would fail anyway (not connected, unknown spreadsheet).
        """
        question, details = _describe_change(fn, kwargs)
        async with session_scope() as session:
            meta = await get_spreadsheet_metadata(
                user_id=user_id, organization_id=organization_id, session=session,
                spreadsheet_id=kwargs["spreadsheet_id"],
            )
        title = ((meta or {}).get("properties") or {}).get("title")
        if title:
            details = {"spreadsheet": title, **details}
        if not request_approval(question, details):
            raise SheetChangeDeclined()

    async def _get_headers_for_tab(*, sid: str, tab: str) -> dict:
        result = await _call(read_values, spreadsheet_id=sid, range_a1=f"{tab}!A1:Z1")
        values = (result.get("values") or []) if isinstance(result, dict) else []
        headers: list[str] = []
        if values and isinstance(values, list) and values[0] and isinstance(values[0], list):
            headers = [str(h).strip() for h in values[0] if str(h).strip()]
        header_map = _build_header_map(headers)
        return {"headers": headers, "header_map": header_map}

    @tool("sheets_list_tabs")
    async def sheets_list_tabs(spreadsheet_id: str | None = None) -> dict:
        """List the sheet tabs (worksheets) inside a spreadsheet.

        When to use:
        - Use this before reading/writing if you are not sure which tab exists.
        - Use this to avoid guessing a tab name.

        Args:
            spreadsheet_id: Optional. The spreadsheet ID (the long ID from the Google Sheets URL).
                If omitted, the user's configured default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - spreadsheet_id: str (resolved)
            - tabs: list[str] (tab titles)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            meta = await _call(get_spreadsheet_metadata, spreadsheet_id=sid)
            titles = [
                (s.get("properties") or {}).get("title")
                for s in (meta.get("sheets") or [])
                if isinstance(s, dict)
            ]
            titles = [t for t in titles if isinstance(t, str) and t.strip()]
            return {"ok": True, "spreadsheet_id": sid, "tabs": titles}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_read_range")
    async def sheets_read_range(range_a1: str, spreadsheet_id: str | None = None) -> dict:
        """Read values from a spreadsheet range (A1 notation).

        This reads *values only* (not formatting).

        Args:
            range_a1: Required. A1 notation including the tab name.
                Examples:
                - "Expenses!A1:F50" (rectangular range)
                - "Sheet1!A:A" (entire column A)
                - "Sheet1!1:1" (entire row 1)
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (Google Sheets API value range response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(read_values, spreadsheet_id=sid, range_a1=range_a1)
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_get_headers")
    async def sheets_get_headers(sheet_name: str | None = None, spreadsheet_id: str | None = None) -> dict:
        """Fetch the header row (row 1) for a sheet tab and build a lookup map.

        Use this to *ground column selection* before you update/append data.

        Args:
            sheet_name: Optional. The tab title. If omitted or invalid, the first available tab is used.
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - sheet_name: str (resolved tab title)
            - headers: list[str]
            - header_map: dict[str, {index:int, header:str}]
              where key is the lowercased header text and index is 1-based column index.
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}

            tab = await _resolve_sheet_tab(sid=sid, preferred_tab=sheet_name, call=_call)
            parsed = await _get_headers_for_tab(sid=sid, tab=tab)
            return {"ok": True, "sheet_name": tab, "headers": parsed["headers"], "header_map": parsed["header_map"]}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_read_table")
    async def sheets_read_table(
        sheet_name: str | None = None,
        max_rows: int = READ_TABLE_DEFAULT_ROWS,
        spreadsheet_id: str | None = None,
    ) -> dict:
        """Read a whole sheet tab in ONE call: the tab list, the header row and the data rows.

        Use this first for any question about what is in the spreadsheet ("show my sales",
        "how many orders last week", "what columns are there"). It replaces calling
        sheets_list_tabs, sheets_get_headers and sheets_read_range one after another.

        Args:
            sheet_name: Optional. The tab title. If omitted or not found, the first tab is used.
            max_rows: Optional. Data rows to return below the header (default 200, max 1000).
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - spreadsheet_id: str
            - tabs: list[str] (all tab titles)
            - sheet_name: str (the tab that was read)
            - headers: list[str] (row 1)
            - rows: list[list] (data rows under the header)
            - truncated: bool (true when the tab may have more rows than were returned;
              read further with sheets_read_range)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            limit = max(1, min(int(max_rows or READ_TABLE_DEFAULT_ROWS), READ_TABLE_MAX_ROWS))
            meta = await _call(get_spreadsheet_metadata, spreadsheet_id=sid)
            tabs = _tab_titles(meta)
            wanted = (sheet_name or "").strip()
            tab = wanted if wanted in tabs else (tabs[0] if tabs else wanted or "Sheet1")
            # One extra row tells us whether the tab continues past the limit.
            result = await _call(read_values, spreadsheet_id=sid, range_a1=f"{_quote_tab(tab)}!1:{limit + 2}")
            values = (result.get("values") or []) if isinstance(result, dict) else []
            headers = [str(h).strip() for h in values[0]] if values else []
            body = values[1:]
            out = {
                "ok": True,
                "spreadsheet_id": sid,
                "tabs": tabs,
                "sheet_name": tab,
                "headers": headers,
                "rows": body[:limit],
                "truncated": len(body) > limit,
            }
            if wanted and wanted != tab:
                out["note"] = f"No tab named {wanted!r}; read {tab!r} instead."
            return out
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_get_metadata")
    async def sheets_get_metadata(spreadsheet_id: str | None = None) -> dict:
        """Get spreadsheet metadata (spreadsheet title + tabs + grid sizes).

        Args:
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - spreadsheet_id: str
            - title: str
            - sheets: list[str] (tab titles)
            - error: str (present only when ok=false)

        Notes:
            This is a *lightweight* metadata call (fields are restricted in the service).
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(get_spreadsheet_metadata, spreadsheet_id=sid)
            sheets = [s.get("properties", {}).get("title") for s in result.get("sheets", [])]
            return {
                "ok": True,
                "spreadsheet_id": result.get("spreadsheetId"),
                "title": (result.get("properties") or {}).get("title"),
                "sheets": [s for s in sheets if s],
            }
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_append_values")
    async def sheets_append_values(
        range_a1: str,
        values: list[list[Any]],
        spreadsheet_id: str | None = None,
        value_input_option: str = "USER_ENTERED",
    ) -> dict:
        """Append one or more rows to the end of a table/range.

        This uses the Sheets `values.append` endpoint and inserts new rows.

        Args:
            range_a1: Required. A1 notation including tab and columns.
                Best practice is to specify only columns (not a fixed row), e.g.:
                - "Expenses!A:F"
                - "Sheet1!A:D"
            values: Required. 2D array of rows. Each inner list is a row.
                Example: [["2026-01-01", "Vendor", 123.45]]
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.
            value_input_option: Optional. How input is interpreted by Sheets.
                Allowed values:
                - "USER_ENTERED" (default): parse numbers/dates/formulas as if typed
                - "RAW": store exactly as provided

        Returns:
            A dict with:
            - ok: bool
            - data: dict (Sheets API append response; includes updates.updatedRange)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}

            result = await _call(
                append_values,
                spreadsheet_id=sid,
                range_a1=range_a1,
                values=values,
                value_input_option=value_input_option,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_update_values")
    async def sheets_update_values(
        range_a1: str,
        values: list[list[Any]],
        spreadsheet_id: str | None = None,
        value_input_option: str = "USER_ENTERED",
    ) -> dict:
        """Overwrite values in an exact A1 range (in-place update).

        Use this when you know the exact cells to overwrite.

        Args:
            range_a1: Required. Exact range to overwrite.
                Examples:
                - "Expenses!A2:F2" (one row)
                - "Sheet1!B2:D10" (block)
            values: Required. 2D array sized to match the target range.
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.
            value_input_option: Optional. "USER_ENTERED" (default) or "RAW".

        Returns:
            A dict with:
            - ok: bool
            - data: dict (Sheets API update response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}

            result = await _call(
                update_values,
                spreadsheet_id=sid,
                range_a1=range_a1,
                values=values,
                value_input_option=value_input_option,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_clear_values")
    async def sheets_clear_values(range_a1: str, spreadsheet_id: str | None = None) -> dict:
        """Clear values in a specific A1 range (does not delete rows/columns).

        This removes cell contents but keeps the grid structure.

        Args:
            range_a1: Required. A1 range including tab name.
                Example: "Expenses!A2:F100".
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (Sheets API clear response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}

            result = await _call(
                clear_values,
                spreadsheet_id=sid,
                range_a1=range_a1,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_batch_update")
    async def sheets_batch_update(
        requests: list[dict[str, Any]],
        spreadsheet_id: str | None = None,
        include_spreadsheet_in_response: bool = False,
        response_include_grid_data: bool = False,
    ) -> dict:
        """Run an arbitrary Google Sheets `spreadsheets.batchUpdate` request.

        This is the most powerful tool. It can modify tabs, formatting, merges, dimensions,
        protections, etc.

        Args:
            requests: Required. A list of Google Sheets API BatchUpdate request objects.
                Each item must match one of the documented request types.
                Example (create a tab):
                [{"addSheet": {"properties": {"title": "NewTab"}}}]
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.
            include_spreadsheet_in_response: Optional. If true, include spreadsheet object in response.
            response_include_grid_data: Optional. If true, include grid data in response (can be large).

        Returns:
            A dict with:
            - ok: bool
            - data: dict (Sheets API batchUpdate response)
            - error: str (present only when ok=false)

        Notes:
            Prefer the specialized tools (create/rename/delete tab, insert/delete rows/cols, resize grid)
            when possible because they are simpler and less error-prone.
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(
                batch_update,
                spreadsheet_id=sid,
                requests=requests,
                include_spreadsheet_in_response=include_spreadsheet_in_response,
                response_include_grid_data=response_include_grid_data,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_create_tab")
    async def sheets_create_tab(title: str, spreadsheet_id: str | None = None) -> dict:
        """Create a new sheet tab (worksheet) in the spreadsheet.

        Args:
            title: Required. New tab name (must be unique within the spreadsheet).
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(create_sheet_tab, spreadsheet_id=sid, title=title)
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_rename_tab")
    async def sheets_rename_tab(sheet_name: str, new_title: str, spreadsheet_id: str | None = None) -> dict:
        """Rename an existing sheet tab.

        Args:
            sheet_name: Required. Existing tab title.
            new_title: Required. New tab title.
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(rename_sheet_tab, spreadsheet_id=sid, sheet_title=sheet_name, new_title=new_title)
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_delete_tab")
    async def sheets_delete_tab(sheet_name: str, spreadsheet_id: str | None = None) -> dict:
        """Delete a sheet tab.

        Warning: This deletes the entire worksheet and all its data.

        Args:
            sheet_name: Required. Tab title to delete.
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(delete_sheet_tab, spreadsheet_id=sid, sheet_title=sheet_name)
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_resize_grid")
    async def sheets_resize_grid(
        sheet_name: str,
        row_count: int | None = None,
        column_count: int | None = None,
        spreadsheet_id: str | None = None,
    ) -> dict:
        """Resize the grid size (row/column count) for a tab.

        This changes the *maximum* rows/columns available in that sheet.

        Args:
            sheet_name: Required. Tab title.
            row_count: Optional. New total row count (not an increment).
            column_count: Optional. New total column count (not an increment).
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)

        Notes:
            You must provide at least one of row_count or column_count.
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(
                resize_sheet_grid,
                spreadsheet_id=sid,
                sheet_title=sheet_name,
                row_count=row_count,
                column_count=column_count,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_insert_dimension")
    async def sheets_insert_dimension(
        sheet_name: str,
        dimension: str,
        start_index: int,
        end_index: int,
        inherit_from_before: bool = False,
        spreadsheet_id: str | None = None,
    ) -> dict:
        """Insert rows or columns into a sheet.

        Indexing details:
        - Uses 0-based indices.
        - The range is [start_index, end_index) (end is exclusive).
        - For example, to insert 1 row at row 2 (human row number 2), use start_index=1, end_index=2.

        Args:
            sheet_name: Required. Tab title.
            dimension: Required. Either "ROWS" or "COLUMNS".
            start_index: Required. 0-based start index (inclusive).
            end_index: Required. 0-based end index (exclusive).
            inherit_from_before: Optional. If true, new rows/cols inherit formatting from the previous row/col.
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(
                insert_dimension,
                spreadsheet_id=sid,
                sheet_title=sheet_name,
                dimension=dimension,
                start_index=start_index,
                end_index=end_index,
                inherit_from_before=inherit_from_before,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    @tool("sheets_delete_dimension")
    async def sheets_delete_dimension(
        sheet_name: str,
        dimension: str,
        start_index: int,
        end_index: int,
        spreadsheet_id: str | None = None,
    ) -> dict:
        """Delete rows or columns from a sheet.

        Indexing details:
        - Uses 0-based indices.
        - The range is [start_index, end_index) (end is exclusive).
        - Example: to delete the first row, start_index=0, end_index=1.

        Args:
            sheet_name: Required. Tab title.
            dimension: Required. Either "ROWS" or "COLUMNS".
            start_index: Required. 0-based start index (inclusive).
            end_index: Required. 0-based end index (exclusive).
            spreadsheet_id: Optional. Spreadsheet ID. If omitted, the default spreadsheet is used.

        Returns:
            A dict with:
            - ok: bool
            - data: dict (batchUpdate response)
            - error: str (present only when ok=false)
        """
        try:
            sid = spreadsheet_id or await _call(get_default_spreadsheet_id)
            if not sid:
                return {"ok": False, "error": "No default spreadsheet configured. Connect Google Sheets again."}
            result = await _call(
                delete_dimension,
                spreadsheet_id=sid,
                sheet_title=sheet_name,
                dimension=dimension,
                start_index=start_index,
                end_index=end_index,
            )
            return {"ok": True, "data": result}
        except GoogleOAuthError as e:
            return _error(e)

    return [
        sheets_read_table,
        sheets_list_tabs,
        sheets_read_range,
        sheets_get_headers,
        sheets_get_metadata,
        sheets_append_values,
        sheets_update_values,
        sheets_clear_values,
        sheets_batch_update,
        sheets_create_tab,
        sheets_rename_tab,
        sheets_delete_tab,
        sheets_resize_grid,
        sheets_insert_dimension,
        sheets_delete_dimension,
    ]
