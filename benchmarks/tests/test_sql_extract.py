"""Regression tests for the fixed SQL extractor."""
from __future__ import annotations

import json
from pathlib import Path

from benchmarks.runner.sql_extract import extract_sql

FIXTURES = Path(__file__).parent / "fixtures" / "bird_extract_cases.json"


def _load():
    return json.loads(FIXTURES.read_text(encoding="utf-8"))


def test_finish_marker_and_fences():
    sql, err = extract_sql("FINISH:\n```sql\nSELECT * FROM t;\n```")
    assert err is None
    assert sql == "SELECT * FROM t"


def test_explanation_before_and_after_statement():
    text = (
        "Here is the answer.\nFINISH: SELECT a, b FROM t WHERE x = 'y';\n\n"
        "This query returns the requested rows."
    )
    sql, err = extract_sql(text)
    assert err is None
    assert sql == "SELECT a, b FROM t WHERE x = 'y'"


def test_semicolon_inside_string_is_not_a_terminator():
    sql, err = extract_sql("FINISH: SELECT 'a;b' AS v FROM t;")
    assert err is None
    assert sql == "SELECT 'a;b' AS v FROM t"


def test_line_comment_with_semicolon():
    sql, err = extract_sql("FINISH: SELECT 1 -- trailing; comment\nFROM t;")
    assert err is None
    assert sql == "SELECT 1 -- trailing; comment\nFROM t"


def test_block_comment_with_semicolon():
    sql, err = extract_sql("FINISH: SELECT /* a; b */ 1 FROM t;")
    assert err is None
    assert sql == "SELECT /* a; b */ 1 FROM t"


def test_backtick_and_bracket_and_double_quotes():
    sql, err = extract_sql('FINISH: SELECT `weird;name`, [other;col], "third;col" FROM t;')
    assert err is None
    assert sql == 'SELECT `weird;name`, [other;col], "third;col" FROM t'


def test_doubled_quote_escape():
    sql, err = extract_sql("FINISH: SELECT 'it''s;fine' FROM t;")
    assert err is None
    assert sql == "SELECT 'it''s;fine' FROM t"


def test_with_cte():
    text = "FINISH: WITH x AS (SELECT 1) SELECT * FROM x;"
    sql, err = extract_sql(text)
    assert err is None
    assert sql == "WITH x AS (SELECT 1) SELECT * FROM x"


def test_rejects_multiple_statements():
    sql, err = extract_sql("FINISH: SELECT 1; SELECT 2;")
    assert sql is None
    assert err == "multiple_statements"


def test_rejects_explain():
    sql, err = extract_sql("FINISH: EXPLAIN QUERY PLAN SELECT 1;")
    assert sql is None
    assert err == "explain_not_supported"


def test_rejects_no_statement():
    sql, err = extract_sql("FINISH: the answer is forty-two")
    assert sql is None
    assert err == "no_read_statement"


def test_historical_normal_rows_match_pred_sql():
    data = _load()
    assert len(data["normal"]) >= 3
    for case in data["normal"]:
        sql, err = extract_sql(case["final_text"])
        assert err is None, case["case_id"]
        assert sql == case["pred_sql"].strip(), case["case_id"]


def test_historical_explanation_after_sql_recovers_statement():
    data = _load()
    known = data["explanation_after_sql"]
    assert len(known) == 10
    for case in known:
        sql, err = extract_sql(case["final_text"])
        assert err is None, case["case_id"]
        assert sql == case["recovered_sql"].strip(), case["case_id"]
        # The old extractor leaked trailing explanation into pred_sql.
        assert sql != case["pred_sql"].strip(), case["case_id"]


def test_historical_recoverable_rows_are_marked():
    data = _load()
    recoverable = {case["case_id"] for case in data["explanation_after_sql"] if case["recovers_to_correct"]}
    assert recoverable == {
        "bird-1032-european_football_2",
        "bird-1102-european_football_2",
        "bird-1105-european_football_2",
        "bird-687-codebase_community",
    }
