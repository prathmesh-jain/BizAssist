"""Answers from documents cite their passages, and a check flags answers whose citations or
figures don't hold up, without another model call."""
import json

import pytest

from app.services.citations import check_answer, passages_from_tool, stored_sources

pytestmark = pytest.mark.no_db

PNL = {
    "id": "a3f91c", "filename": "annual_report.pdf", "pages": "p. 3", "section": "Quarterly P&L",
    "text": "Particulars | Q1 | Q2 | Q3 | Q4 | FY\nRevenue | 398.4 | 441.7 | 512.3 | 490.2 | 1,842.6\n"
            "Net profit | 19.8 | 35.0 | 59.9 | 49.2 | 163.9",
}
LOAN = {"id": "0b77e2", "filename": "annual_report.pdf", "pages": "p. 4", "section": "Borrowings",
        "text": "Term loan from HDFC Bank: outstanding Rs 182.5 lakh, interest 9.35% per annum."}
PASSAGES = {p["id"]: p for p in (PNL, LOAN)}


def check(answer, question="What was Q3 net profit in FY 2025-26?"):
    return check_answer(answer, PASSAGES, question=question, searched=True)


@pytest.mark.parametrize("answer", [
    "Q3 net profit was Rs 59.9 lakh [#a3f91c].",
    "Revenue was Rs 1,842.6 lakh (about Rs 18.43 crore) [#a3f91c].",  # unit change, rounded
    "Revenue fell by Rs 22.1 lakh (512.3 − 490.2), or 4.3% ((512.3 − 490.2) / 512.3) [#a3f91c].",
    "H1 net profit was 54.8 (19.8 + 35.0) [#a3f91c].",
    "The HDFC loan has Rs 182.5 lakh outstanding at 9.35% [#0b77e2], and Q3 profit was 59.9 [#a3f91c].",
    "In FY 2025-26 Q3 was the best of the 4 quarters with net profit of 59.9 [#a3f91c].",  # dates and counts aren't figures
    # A change between two figures the answer states and cites, without the working shown.
    "Q3 revenue was 512.3 against 441.7 in Q2, up 70.6 or about 16.0% [#a3f91c].",
    "Revenue was 490.2 in Q4 and 512.3 in Q3: Q4 was 4.3% lower [#a3f91c].",
])
def test_cited_and_supported_answers_pass(answer):
    result = check(answer)
    assert result["status"] == "verified", result["problems"]


def test_sources_are_numbered_in_order_of_first_citation():
    result = check("Loan: 182.5 [#0b77e2]. Profit: 59.9 [#a3f91c]. Again 9.35% [#0b77e2].")
    assert [(s["n"], s["id"]) for s in result["sources"]] == [(1, "0b77e2"), (2, "a3f91c")]


@pytest.mark.parametrize("answer, problem", [
    ("Q3 net profit was Rs 60.1 lakh [#a3f91c].", "Not found in the cited passages: 60.1."),
    # A change between figures the answer doesn't state, with no working shown.
    ("Revenue fell by 22.1, or 4.3% [#a3f91c].", "Not found in the cited passages: 22.1, 4.3."),
    ("Q3 revenue was 512.3 against 441.7 in Q2, up 75.6 [#a3f91c].", "Not found in the cited passages: 75.6."),
    ("Revenue fell by 25.1 (512.3 − 490.2) [#a3f91c].", "Not found in the cited passages: 25.1."),  # wrong arithmetic
    ("H1 net profit was 55.3 (19.8 + 35.5) [#a3f91c].", "Not found in the cited passages: 55.3, 35.5."),
    ("The loan rate is 9.35% [#a3f91c].", "Not found in the cited passages: 9.35."),  # wrong passage cited
    ("Q3 net profit was Rs 59.9 lakh.", "No citations to your documents."),
    ("Q3 net profit was Rs 59.9 lakh [#ffffff].", "Cites passages that weren't found in this search."),
])
def test_unsupported_answers_are_flagged(answer, problem):
    result = check(answer)
    assert result["status"] == "unverified"
    assert problem in result["problems"]


def test_saying_the_documents_dont_have_it_is_not_a_failure():
    for answer in ("I couldn't find this in your documents.", "Your documents don't mention a refund policy."):
        assert check(answer)["status"] == "not_found"


def test_document_questions_answered_without_searching_are_flagged():
    flagged = check_answer("Refunds take 30 days.", {}, question="What does our refund policy say?", searched=False)
    assert flagged["status"] == "unverified"
    assert check_answer("Hi there!", {}, question="hello", searched=False) is None
    # A spreadsheet or calendar answer isn't a document answer.
    assert check_answer("Total is 4,200.", {}, question="total in my expense file?", searched=False,
                        other_tools_used=True) is None


def test_passages_come_from_rag_retrieve_results():
    content = json.dumps({"ok": True, "passages": [
        {"cite": "[#a3f91c]", "file": "annual_report.pdf", "pages": "p. 3", "section": "P&L", "text": "Revenue | 1"},
        {"cite": "bad", "file": "x", "text": "ignored"},
    ]})
    assert passages_from_tool(content) == [
        {"id": "a3f91c", "filename": "annual_report.pdf", "pages": "p. 3", "section": "P&L", "text": "Revenue | 1"},
    ]
    assert passages_from_tool("not json") == [] and passages_from_tool({"ok": False}) == []


def test_stored_sources_keep_what_the_browser_shows():
    stored = stored_sources(check("Profit 59.9 [#a3f91c]."))
    assert stored["status"] == "verified"
    assert stored["sources"][0] | {"text": ""} == {"n": 1, "id": "a3f91c", "filename": "annual_report.pdf",
                                                  "pages": "p. 3", "section": "Quarterly P&L", "text": ""}


def test_answers_not_about_documents_store_nothing():
    assert stored_sources(None) is None
    assert stored_sources(check_answer("Hi!", {}, question="hello", searched=False)) is None


def test_customer_channels_strip_citation_tags():
    from app.channels.formatting import _CITATION

    assert _CITATION.sub("", "Price is Rs 500 [#a3f91c]. See [Source: list.pdf]") == "Price is Rs 500. See"
