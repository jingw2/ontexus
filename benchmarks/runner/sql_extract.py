"""Fixed SQL extractor for model answers.

Replaces the historical regex-only extractor with a SQLite-aware tokenizer that
respects single/double/backtick/bracket quoting and ``--`` / ``/* */`` comments
before deciding where a statement ends. It accepts exactly one read statement
(SELECT or WITH), strips the ``FINISH:`` marker, code fences, and surrounding
explanation, and returns ``(sql, error_reason)`` where ``error_reason`` is None
on success and a short machine-readable reason otherwise.

The output statement is returned without its trailing semicolon, matching the
historical ``pred_sql`` field so replay results stay comparable.
"""
from __future__ import annotations

import re
from typing import Optional

_READ_KEYWORDS = {"SELECT", "WITH"}
_FENCE_RE = re.compile(r"(?is)^\s*```(?:sql|sqlite)?\s*")


def _tokens(text: str):
    """Yield ``(kind, value, start)`` tokens. Kinds: word, str, comment, punct, ws."""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            j = i
            while j < n and text[j].isspace():
                j += 1
            yield ("ws", text[i:j], i)
            i = j
        elif text.startswith("--", i):
            j = text.find("\n", i)
            if j == -1:
                j = n
            yield ("comment", text[i:j], i)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j == -1:
                j = n
            else:
                j += 2
            yield ("comment", text[i:j], i)
            i = j
        elif ch in "'\"`":
            quote = ch
            j = i + 1
            while j < n:
                if text[j] == quote:
                    if j + 1 < n and text[j + 1] == quote:  # doubled quote escapes
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            yield ("str", text[i:j], i)
            i = j
        elif ch == "[":
            j = text.find("]", i + 1)
            if j == -1:
                j = n
            else:
                j += 1
            yield ("str", text[i:j], i)
            i = j
        elif ch.isalpha() or ch == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            yield ("word", text[i:j], i)
            i = j
        else:
            yield ("punct", ch, i)
            i += 1


def _stmt_end(tokens, start: int) -> Optional[int]:
    """Index of the depth-0 terminating semicolon after ``start``, or None."""
    depth = 0
    for j in range(start, len(tokens)):
        kind, val, _ = tokens[j]
        if kind == "punct":
            if val == "(":
                depth += 1
            elif val == ")":
                depth = max(0, depth - 1)
            elif val == ";" and depth == 0:
                return j
    return None


def _next_significant(tokens, i: int) -> Optional[int]:
    for j in range(i, len(tokens)):
        if tokens[j][0] not in ("ws", "comment"):
            return j
    return None


def extract_sql(text: str) -> tuple[Optional[str], Optional[str]]:
    """Return ``(sql, error_reason)`` for one read statement in ``text``."""
    if not text or not text.strip():
        return None, "empty_input"

    marker = re.search(r"(?is)\bFINISH\s*:\s*", text)
    body = text[marker.end():] if marker else text
    body = _FENCE_RE.sub("", body)
    body = re.sub(r"(?is)\s*```\s*$", "", body)

    toks = list(_tokens(body))
    first = None
    for ti, (kind, val, _) in enumerate(toks):
        if kind == "word" and val.upper() in _READ_KEYWORDS:
            first = ti
            break
    if first is None:
        return None, "no_read_statement"

    # Reject an EXPLAIN [QUERY PLAN] prefix immediately before the statement.
    words_before: list[str] = []
    ti = first - 1
    while ti >= 0:
        kind, val, _ = toks[ti]
        if kind == "word":
            words_before.append(val.upper())
            ti -= 1
        elif kind in ("ws", "comment"):
            ti -= 1
        else:
            break
    tail = " ".join(reversed(words_before))
    if tail and (tail == "EXPLAIN" or tail.startswith("EXPLAIN ")):
        return None, "explain_not_supported"

    end = _stmt_end(toks, first)
    terminated = end is not None
    if not terminated:
        end = len(toks) - 1

    # A second read statement counts only when it starts immediately after the
    # first statement's terminator; prose mentioning "with"/"select" is not SQL.
    if terminated:
        nxt = _next_significant(toks, end + 1)
        if nxt is not None and toks[nxt][0] == "word" and toks[nxt][1].upper() in _READ_KEYWORDS:
            return None, "multiple_statements"

    statement = body[toks[first][2]:toks[end][2] + len(toks[end][1])].strip()
    if "```" in statement:  # an unterminated statement cut at a closing fence
        statement = statement.split("```", 1)[0].strip()
    if statement.endswith(";"):
        statement = statement[:-1].rstrip()
    if not statement.strip():
        return None, "empty_statement"
    return statement.strip(), None
