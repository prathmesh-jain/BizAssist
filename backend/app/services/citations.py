"""Citations for answers built from the organization's documents, and a check that they hold up.

rag_retrieve tags every passage it returns ([#a3f91c]) and the model cites those tags in its answer.
After the answer is complete, check_answer() verifies, without another model call:
- every tag points to a passage that was actually retrieved in this turn;
- the answer cites at least one passage (unless it says the documents don't contain the answer);
- every figure in the answer appears in a cited passage, directly or in other units (lakh to crore,
  thousands, millions); or is the result of a calculation the answer shows, e.g. "22.1 (512.3 − 490.2)",
  whose inputs are cited figures; or is the sum, difference, ratio or % change of two figures the answer
  itself states and cites ("318.6 against 276.4, up 42.2 or 15.3%").
Derived figures are only tried from figures the answer states, never from every pair in the cited
passages: a table has so many pairs that almost any wrong figure would match one of them.
The result is shown with the answer and flags it when the check fails.
"""
from __future__ import annotations

import ast
import json
import operator
import re
from typing import Any

CITE = re.compile(r"\[#([0-9a-f]{6})\]")
# A figure: digits with optional thousands separators and decimals, not part of a word, code or date.
_FIGURE = re.compile(r"(?<![\w#./-])(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\w/-]|\.\d)")
_NOT_FOUND = re.compile(
    r"(couldn[’']?t|could not|can[’']?t|cannot|didn[’']?t|did not|unable to) find|not (?:mentioned|found|"
    r"included|covered|available) in (?:your|the) (?:documents?|files?|reports?)|"
    r"(?:documents?|files?) (?:don[’']?t|do not) (?:say|mention|include|contain|cover)",
    re.IGNORECASE,
)
_DOCUMENT_QUESTION = re.compile(
    r"\b(documents?|docs?|reports?|files?|pdfs?|polic(?:y|ies)|contracts?|agreements?|according to|uploaded|"
    r"handbook|manual|statement)\b",
    re.IGNORECASE,
)
# Unit changes between figures: hundreds (lakh to crore), thousands, lakhs, millions, crores.
_SCALES = [1.0] + [f for k in (2, 3, 5, 6, 7) for f in (10.0 ** k, 10.0 ** -k)]
_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def passages_from_tool(content: Any) -> list[dict]:
    """The citable passages in a rag_retrieve result (a dict, or its JSON text)."""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return []
    if not isinstance(content, dict):
        return []
    out = []
    for p in content.get("passages") or []:
        tag = CITE.fullmatch(str((p or {}).get("cite") or ""))
        if tag:
            out.append({"id": tag.group(1), "filename": p.get("file") or "", "pages": p.get("pages") or "",
                        "section": p.get("section") or "", "text": p.get("text") or ""})
    return out


def _figures(text: str) -> list[tuple[str, float]]:
    found = []
    for m in _FIGURE.finditer(text):
        raw = m.group(1)
        try:
            found.append((raw, float(raw.replace(",", ""))))
        except ValueError:
            continue
    return found


def _needs_checking(raw: str, value: float) -> bool:
    """Skip what is almost never a document figure: small counts, dates, quarters, years."""
    if "." in raw or "," in raw:
        return True
    if value <= 31:
        return False
    return not (1900 <= value <= 2100)


def _close(answer_value: float, raw: str, candidate: float) -> bool:
    """Equal once the candidate is rounded to the precision the answer shows."""
    decimals = len(raw.split(".", 1)[1]) if "." in raw else 0
    tolerance = 0.5 * 10 ** -decimals + 1e-9
    return any(abs(answer_value - candidate * scale) <= tolerance for scale in _SCALES)


def _evaluate(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_evaluate(node.left), _evaluate(node.right))
    raise ValueError("not plain arithmetic")


_TOKEN = re.compile(r"\s*(?:(\d[\d,]*(?:\.\d+)?)|([-+−–×*/÷])|(\()|(\)))")


def _arithmetic_runs(text: str) -> list[list[str]]:
    """Runs of tokens that read as arithmetic. A run breaks wherever two values meet without an
    operator, as in "22.1 (512.3 − 490.2)", where the bracket explains 22.1 rather than multiplies it."""
    runs: list[list[str]] = []
    run: list[str] = []
    prev = None  # "value" (a number or ")") or "open" (an operator or "(")
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            if run:
                runs.append(run)
            run, prev = [], None
            pos += 1
            continue
        number, op, open_, close = m.groups()
        kind = "value" if (number or close) else "open"
        starts_value = bool(number or open_)
        if prev == "value" and starts_value:  # juxtaposed values: a new run starts here
            runs.append(run)
            run = []
        if op and prev != "value":  # an operator needs a value before it
            if run:
                runs.append(run)
            run, prev = [], None
            pos = m.end()
            continue
        run.append((number or op or open_ or close).replace(",", ""))
        prev = kind
        pos = m.end()
    if run:
        runs.append(run)
    return runs


def _shown_calculations(text: str) -> list[tuple[float, list[float]]]:
    """(result, operands) for each calculation written out in the answer."""
    found = []
    for run in _arithmetic_runs(text):
        while run and run[-1] in "-+−–×*/÷(":
            run = run[:-1]
        while run and run[0] == "(" and run.count("(") > run.count(")"):
            run = run[1:]
        while run and run[-1] == ")" and run.count(")") > run.count("("):
            run = run[:-1]
        if not any(t in "-+−–×*/÷" for t in run if len(t) == 1):
            continue
        normal = " ".join(run).replace("−", "-").replace("–", "-").replace("×", "*").replace("÷", "/")
        try:
            value = _evaluate(ast.parse(normal, mode="eval"))
        except (SyntaxError, ValueError, ZeroDivisionError):
            continue
        found.append((value, [float(t) for t in run if t[0].isdigit()]))
    return found


def _direct(raw: str, value: float, sources: list[float]) -> bool:
    return any(_close(value, raw, s) for s in sources)


def check_answer(answer: str, passages: dict[str, dict], *, question: str = "", searched: bool,
                 other_tools_used: bool = False) -> dict | None:
    """Verification for one answer, or None when the answer isn't about the documents.

    `passages` are this turn's retrieved passages by id. Returns {"status": "verified" | "unverified" |
    "not_found", "problems": [...], "sources": [cited passages, numbered in order of first citation]}.
    """
    answer = answer or ""
    if not searched:
        if other_tools_used or not _DOCUMENT_QUESTION.search(question or ""):
            return None
        return {"status": "unverified", "problems": ["Answered without searching your documents."], "sources": []}

    tags = list(dict.fromkeys(CITE.findall(answer)))
    valid = [t for t in tags if t in passages]
    invalid = [t for t in tags if t not in passages]
    sources = [{"n": n, **passages[t]} for n, t in enumerate(valid, start=1)]
    body = CITE.sub(" ", answer)
    question_figures = {v for _, v in _figures(question or "")}
    figures = [(raw, v) for raw, v in _figures(body) if _needs_checking(raw, v) and v not in question_figures]

    if not valid and not figures and _NOT_FOUND.search(body):
        return {"status": "not_found", "problems": [], "sources": []}

    problems: list[str] = []
    if invalid:
        problems.append("Cites passages that weren't found in this search.")
    if not valid:
        problems.append("No citations to your documents.")
    cited_numbers = [v for p in sources for _, v in _figures(p["text"])]
    # A shown calculation counts only if every number going into it is a cited figure.
    results = [result for result, operands in _shown_calculations(body)
               if all(any(abs(o - c) < 1e-9 for c in cited_numbers) or o in question_figures for o in operands)]

    # Figures the answer states and the passages back: a change or share between two of them is fine.
    stated = list(dict.fromkeys(v for raw, v in _figures(body) if _direct(raw, v, cited_numbers)))
    for i, a in enumerate(stated):
        for b in stated[i + 1:]:
            results += [a + b, abs(a - b)]
            for x, y in ((a, b), (b, a)):
                if y:
                    results += [x / y, abs(x - y) / y]

    def supported(raw: str, value: float) -> bool:
        return _direct(raw, value, cited_numbers) or any(
            _close(value, raw, r) or _close(value, raw, r * 100) for r in results
        )

    unsupported = list(dict.fromkeys(raw for raw, v in figures if not supported(raw, v)))
    if unsupported and valid:
        shown = ", ".join(unsupported[:3]) + (" …" if len(unsupported) > 3 else "")
        problems.append(f"Not found in the cited passages: {shown}.")
    return {"status": "unverified" if problems else "verified", "problems": problems, "sources": sources}


SOURCE_TEXT_LIMIT = 2000


def stored_sources(verification: dict | None) -> dict | None:
    """What is saved with the message and sent to the browser: the check and the quoted passages.
    None for answers that aren't about the documents."""
    if not verification:
        return None
    return {
        "status": verification["status"],
        "problems": list(verification["problems"]),
        "sources": [
            {key: p.get(key, "") for key in ("n", "id", "filename", "pages", "section")}
            | {"text": str(p.get("text") or "")[:SOURCE_TEXT_LIMIT]}
            for p in verification["sources"]
        ],
    }
