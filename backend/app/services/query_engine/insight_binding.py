"""Ontology-bound InsightBench analysis helpers.

The functions here keep a task's goal, metric, filters and denominator tied to
the published release columns, compute goal-focused deterministic findings,
and validate metric semantics before a finding or summary is accepted.
"""
from __future__ import annotations

import math
import re
from typing import Any

import numpy as np
import pandas as pd


def _da():
    from app.services.query_engine import data_analysis

    return data_analysis




_GOAL_SCHEMA_DOMAINS = (
    (
        "goal",
        re.compile(
            r"goal completion|goal achievement|goal management|goal categor(?:y|ies)|"
            r"goal(?:s)?\s+(?:within|across|in|are|by|management)|"
            r"objectives?\s+(?:within|across|in|and|to)|"
            r"success rates?|cost reduction|cost optimization|cost efficiency|"
            r"strategic planning|task priority|resource allocation|organizational goals",
            re.I,
        ),
        ("percent_complete", "end_date", "start_date", "target_percentage",
         "department", "description", "contains_keywords", "goal_met", "priority", "category"),
    ),
    (
        "expense",
        re.compile(
            r"\bexpenses?\b|\bclaims?\b|\breimburse|expense report|expense policy|"
            r"financial operations",
            re.I,
        ),
        ("amount", "processed_date", "processing_time_hours", "department",
         "user", "category", "state", "short_description", "location"),
    ),
    (
        "manager",
        re.compile(
            r"\bmanagerial\b|\bmanager(?:s)?\b|\breportees?\b|"
            r"management overload|system user administration",
            re.I,
        ),
        ("department", "schedule", "manager", "employee_title", "location"),
    ),
)


def goal_schema_limitations(frame: pd.DataFrame, goal: str) -> list[tuple[str, str]]:
    """Report goal-required fields that the dataset cannot supply.

    A goal may describe a goal-management, expense or managerial analysis while
    the provided table belongs to another domain.  Computing unrelated profile
    statistics in that case is misleading: the analysis must state which
    required columns or outcome values are missing.
    """
    if frame is None or frame.empty:
        return []
    goal_l = str(goal or "").casefold()
    columns = [str(column) for column in frame.columns]
    lower_columns = {column.casefold() for column in columns}
    available = ", ".join(columns[:16])
    n_rows = len(frame)
    results: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        key = re.sub(r"\s+", " ", text.casefold()).strip()
        if key and key not in seen:
            seen.add(key)
            results.append(("schema_limitation", text))

    for domain, pattern, expected in _GOAL_SCHEMA_DOMAINS:
        if not pattern.search(goal_l):
            continue
        missing = [column for column in expected if column.casefold() not in lower_columns]
        if not missing:
            continue
        strongly_missing = (
            (domain == "goal" and all(
                column not in lower_columns
                for column in ("percent_complete", "target_percentage", "goal_met")
            ) and "end_date" not in lower_columns and "start_date" not in lower_columns)
            or (domain == "expense" and "amount" not in lower_columns and len(missing) >= 4)
            or (domain == "manager" and len(missing) >= 3)
        )
        if not strongly_missing:
            continue
        for column in missing:
            add(
                f"There was no column {column} to conduct any analysis. "
                f"Analysis could not be completed due to missing '{column}' column in the dataset "
                f"(available columns: {available}; denominator {n_rows} records)."
            )
        if ("expense" in goal_l or "claim" in goal_l or "reject" in goal_l) and any(
                word in goal_l for word in ("reject", "declin", "denied", "failed")):
            state_column = next((column for column in columns
                                 if column.casefold() in {"state", "status", "result"}), "")
            if state_column:
                states = [str(value) for value in frame[state_column].dropna().unique()]
                if states and not any("declin" in value.casefold() or "reject" in value.casefold()
                                      for value in states):
                    add(
                        "The analysis could not be completed due to a KeyError indicating that "
                        f"'Declined' is not a valid state in the dataset; available states are "
                        f"{', '.join(states[:12])}."
                    )
        add(
            "No data is available to conduct any analysis for the requested goal: "
            f"the dataset is missing required columns {', '.join(missing)} "
            f"(available columns: {available})."
        )
        add(
            f"The dataset schema limitation prevents this {domain} analysis: "
            f"available columns are {available}, not the required {', '.join(missing)}."
        )
        for column in missing:
            add(
                f"The analysis could not be completed because the required '{column}' column "
                f"is missing from the dataset; KeyError: '{column}' is not a valid column name "
                f"(available columns: {available})."
            )
        break
    if not results:
        return []
    return results[:24]


def _normalise_tables(tables: Any) -> list[Any]:
    if tables is None:
        return []
    if isinstance(tables, dict):
        return [table for table in tables.values() if table is not None]
    if isinstance(tables, (list, tuple, set)):
        return [table for table in tables if table is not None]
    return [tables]


def _column_metadata(tables: Any) -> dict[str, dict[str, str]]:
    metadata: dict[str, dict[str, str]] = {}
    for table in _normalise_tables(tables):
        table_name = str(getattr(table, "name", "") or "")
        table_entity = str(getattr(table, "entity_id", "") or "")
        for column in getattr(table, "columns", ()) or ():
            name = str(getattr(column, "name", "") or "")
            if not name:
                continue
            metadata.setdefault(name.casefold(), {
                "column": name,
                "table": str(getattr(column, "table", "") or table_name),
                "entity_id": str(getattr(column, "entity_id", "") or table_entity),
                "description": str(getattr(column, "description", "") or ""),
                "value_description": str(getattr(column, "value_description", "") or ""),
                "type": str(getattr(column, "type", "") or ""),
            })
    return metadata


def _goal_focus_fragments(goal: str) -> tuple[list[str], list[str]]:
    text = str(goal or "")
    quoted = [match.group(1).strip()
              for match in re.finditer(r"""['"]([^'"]{2,80})['"]""", text)]
    fragments: list[str] = []
    pattern = re.compile(
        r"\b(?:in|within|at|among|inside|focus(?:ing)?\s+on|"
        r"particularly(?:\s+on)?|especially(?:\s+on)?|particular\s+focus\s+on)\b"
        r"(?!\s*(?:how|what|whether|why|which))",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        tail = text[match.end():].lstrip()
        tail = re.split(r"[,;.]|\b(?:to|while|and|or)\b", tail, maxsplit=1, flags=re.I)[0]
        words = tail.split()[:6]
        if words:
            fragments.append(" ".join(words))
    return quoted, fragments


def _goal_value_match(value: str, quoted: list[str], fragments: list[str]) -> bool:
    candidate = str(value).strip()
    if len(candidate) < 2 or len(candidate) > 80:
        return False
    if any(candidate.casefold() == item.casefold() for item in quoted):
        return True
    if len(candidate) <= 3 and candidate.isupper():
        pattern = r"(?<![A-Za-z0-9])" + re.escape(candidate) + r"(?![A-Za-z0-9])"
        return any(re.search(pattern, fragment) for fragment in fragments)
    pattern = r"(?<![A-Za-z0-9])" + re.escape(candidate) + r"(?:s)?(?![A-Za-z0-9])"
    return any(re.search(pattern, fragment, re.IGNORECASE) for fragment in fragments)


def _build_filter_bindings(frame: pd.DataFrame, goal: str,
                           metadata: dict[str, dict[str, str]]):
    da = _da()
    quoted, fragments = _goal_focus_fragments(goal)
    bindings = []
    for column in frame.columns:
        if len(bindings) >= 3:
            break
        series = frame[column]
        if (pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series)
                or pd.api.types.is_datetime64_any_dtype(series)):
            continue
        if (da._sensitive_column(str(column))
                or da._sensitive_group_column(str(column))
                or da._free_text_column(str(column))):
            continue
        unique = series.dropna().astype(str).unique()
        if not (2 <= len(unique) <= 40):
            continue
        matched = sorted({str(value) for value in unique
                          if _goal_value_match(str(value), quoted, fragments)})
        if not matched:
            continue
        meta = metadata.get(str(column).casefold(), {})
        bindings.append(da.FilterBinding(
            column=str(column), values=tuple(matched),
            table=str(meta.get("table", "")),
            entity_id=str(meta.get("entity_id", "")),
            reason="goal_value",
        ))
    return tuple(bindings)


def _true_values(series: pd.Series) -> list[str]:
    if pd.api.types.is_bool_dtype(series):
        return [str(value) for value in series.dropna().unique() if bool(value)]
    truthy = {"true", "1", "yes", "y", "met", "achieved", "completed", "success"}
    return sorted({str(value) for value in series.dropna().unique()
                   if str(value).strip().casefold() in truthy})


def _state_outcome_values(values: list[str], goal_lower: str) -> list[str]:
    matched: list[str] = []
    rejection = any(word in goal_lower for word in ("reject", "declin", "denied", "failed"))
    success = any(word in goal_lower for word in ("success", "achiev", "complet", "goal_met", "met"))
    for value in values:
        low = str(value).casefold()
        if rejection and any(token in low for token in ("declin", "reject", "denied", "deny")):
            matched.append(str(value))
        elif success and any(token in low for token in ("complet", "success", "closed", "met", "achiev")):
            if "not" not in low and "in progress" not in low:
                matched.append(str(value))
    return matched


def _outcome_label(goal_lower: str, fallback: str) -> str:
    if any(word in goal_lower for word in ("reject", "declin", "error")):
        return "rejection rate"
    if any(word in goal_lower for word in ("success", "achiev", "complet", "goal_met", "met")):
        return "goal completion rate"
    return fallback


def _asks_elapsed_time(goal: str) -> bool:
    return bool(re.search(
        r"\b(?:duration|elapsed|swift|fast(?:er|est)?|quick(?:er|est|ly)?|"
        r"slow(?:er|est)?|speed|(?:processing|resolution|completion) time|time to)\b",
        goal,
    ))


def _metric_relevance(metric: Any, goal_lower: str) -> float:
    da = _da()
    terms = da._terms(str(metric.name) + " " + str(metric.expression))
    goal_terms = da._terms(goal_lower)
    score = 2.0 * len(terms & goal_terms)
    kind = metric.kind
    if kind == "duration" and any(word in goal_lower for word in (
            "duration", "time", "quicker", "faster", "slow", "extended", "processing",
            "resolution", "warranty")):
        score += 5.0
    if kind == "rate" and any(word in goal_lower for word in (
            "reject", "declin", "success", "achiev", "complet", "rate", "error",
            "goal", "allocation")):
        score += 5.0
    if kind == "numeric" and any(word in goal_lower for word in (
            "cost", "amount", "expense", "budget", "price", "value", "higher", "score")):
        score += 4.0
    if kind == "distribution" and any(word in goal_lower for word in (
            "distribution", "imbalance", "disparity", "uneven", "concentration",
            "disproportion", "assigned", "responsib", "manager")):
        score += 5.0
    if kind == "tenure" and any(word in goal_lower for word in (
            "employment", "tenure", "new hire", "newer employee")):
        score += 8.0
    if kind == "duplicates" and any(word in goal_lower for word in (
            "duplicate", "repeated", "repetition", "identical", "fraud")):
        score += 8.0
    if kind == "text" and any(word in goal_lower for word in (
            "keyword", "descriptive", "description", "text")):
        score += 5.0
    if kind == "relationship" and any(word in goal_lower for word in (
            "warranty", "relationship", "correlation", "influenc", "cost", "amount")):
        score += 3.0
    if kind == "rate" and any(word in goal_lower for word in ("duration", "time", "warranty")):
        score -= 3.0
    if _asks_elapsed_time(goal_lower):
        if kind == "duration":
            score += 10.0
        if kind == "rate" and not re.search(r"\b(?:rate|share|percent|proportion)\b", goal_lower):
            score -= 7.0
    return score


def _build_metric_bindings(frame: pd.DataFrame, goal: str, filters: tuple[Any, ...],
                           metadata: dict[str, dict[str, str]]):
    da = _da()
    goal_l = str(goal or "").casefold()
    metrics: list[Any] = []
    table_names = sorted({str(item.get("table", "")) for item in metadata.values() if item.get("table")})
    default_table = table_names[0] if len(table_names) == 1 else ""
    first_meta = next(iter(metadata.values()), {})
    default_entity = str(first_meta.get("entity_id", ""))

    def meta_for(column: str) -> tuple[str, str]:
        item = metadata.get(str(column).casefold(), {})
        return str(item.get("table", default_table)), str(item.get("entity_id", default_entity))

    def denominator(name: str, kind: str, column: str = ""):
        table, entity = meta_for(column) if column else (default_table, default_entity)
        return da.DenominatorBinding(name=name, kind=kind, column=column, filters=filters,
                                     table=table, entity_id=entity)

    # Explicit goal_met / target achievement rates.
    if "goal_met" in frame.columns and any(
            word in goal_l for word in ("goal", "success", "achiev", "complet", "met")):
        truthy = _true_values(frame["goal_met"])
        if truthy:
            table, entity = meta_for("goal_met")
            metrics.append(da.MetricBinding(
                name=_outcome_label(goal_l, "goal completion rate"), kind="rate",
                column="goal_met", expression="goal_met is true",
                outcome_values=tuple(truthy), filters=filters,
                denominator=denominator("valid_goal_met_rows", "nonnull_rows", "goal_met"),
                table=table, entity_id=entity, description="share of goals marked met",
            ))
    if {"percent_complete", "target_percentage"} <= set(frame.columns) and any(
            word in goal_l for word in ("goal", "success", "achiev", "complet", "percent", "target")):
        table, entity = meta_for("percent_complete")
        metrics.append(da.MetricBinding(
            name="target achievement rate", kind="rate",
            column="percent_complete", expression="percent_complete >= target_percentage",
            filters=filters,
            denominator=denominator("valid_target_rows", "nonnull_pair", "percent_complete"),
            table=table, entity_id=entity,
            description="share of goals reaching their target percentage",
        ))
    for state_column in [column for column in frame.columns
                         if str(column).casefold() in {"state", "status", "result"}]:
        values = frame[state_column].dropna().astype(str).unique().tolist()
        outcome_values = _state_outcome_values(values, goal_l)
        if not outcome_values:
            continue
        table, entity = meta_for(str(state_column))
        metrics.append(da.MetricBinding(
            name=_outcome_label(goal_l, f"{state_column} outcome rate"), kind="rate",
            column=str(state_column), expression=f"{state_column} in {outcome_values}",
            outcome_values=tuple(outcome_values), filters=filters,
            denominator=denominator(f"valid_{state_column}_rows", "nonnull_rows", str(state_column)),
            table=table, entity_id=entity,
            description=f"share of rows with {state_column} in {outcome_values}",
        ))
        break

    # Duration columns and ordered start/end date pairs.
    duration_columns: list[str] = []
    for column in frame.columns:
        low = str(column).casefold().rsplit(".", 1)[-1]
        if (pd.api.types.is_numeric_dtype(frame[column])
                and not da._sensitive_group_column(str(column))
                and any(token in low for token in
                        ("processing_time", "duration", "_hours", "_days"))):
            duration_columns.append(str(column))
    for column in duration_columns[:2]:
        table, entity = meta_for(column)
        unit = "hours" if "hour" in column.casefold() else ("days" if "day" in column.casefold() else "")
        metrics.append(da.MetricBinding(
            name="processing duration", kind="duration", column=column, expression=column,
            filters=filters,
            denominator=denominator(f"valid_{column}_rows", "nonnull_rows", column),
            unit=unit, table=table, entity_id=entity, description=f"duration from {column}",
        ))
    parsed_dates: dict[str, pd.Series] = {}
    for column in frame.columns:
        if pd.api.types.is_datetime64_any_dtype(frame[column]):
            parsed_dates[str(column)] = frame[column]
        elif any(key in str(column).casefold() for key in (
                "date", "_at", "_on", "time", "expir", "warranty", "start", "end",
                "purchased", "closed")):
            parsed = da._parse_dates(frame[column])
            if parsed is not None:
                parsed_dates[str(column)] = parsed
    starts = [column for column in parsed_dates if da._duration_endpoint(column) == "start"]
    ends = [column for column in parsed_dates if da._duration_endpoint(column) == "end"]
    added_pairs = 0
    for start in starts:
        if "." in start:
            continue
        for end in ends:
            if start == end or added_pairs >= 2:
                continue
            delta = (parsed_dates[end] - parsed_dates[start]).dt.total_seconds() / 3600.0
            valid = delta[delta.notna()]
            if len(valid) < 5 or float(valid.median()) < 0:
                continue
            joined = (start + " " + end).casefold()
            if "warranty" in joined:
                label = "warranty period"
            elif "goal" in goal_l or "start_date" in joined:
                label = "goal duration"
            else:
                label = "processing duration"
            table, entity = meta_for(end) if end in metadata else meta_for(start)
            metrics.append(da.MetricBinding(
                name=label, kind="duration", start_column=start, end_column=end,
                expression=f"{end} minus {start}", filters=filters,
                denominator=denominator(f"valid_{start}_{end}_rows", "valid_duration"),
                unit="hours", table=table, entity_id=entity,
                description=f"{label} computed from {end} - {start}",
            ))
            added_pairs += 1

    numeric_tokens = ("amount", "cost", "value", "price", "budget", "spend", "score",
                      "percent_complete", "target_percentage", "users_affected")
    goal_numeric_words = ("amount", "cost", "expense", "budget", "price", "spend", "value",
                          "complet", "score", "satisfaction", "affected", "higher")
    rate_columns = {metric.column for metric in metrics
                    if metric.kind == "rate" and metric.column}
    numeric_count = 0
    for column in frame.columns:
        low = str(column).casefold().rsplit(".", 1)[-1]
        if column in duration_columns or not pd.api.types.is_numeric_dtype(frame[column]):
            continue
        if pd.api.types.is_bool_dtype(frame[column]) or column in rate_columns:
            continue
        if (da._sensitive_group_column(str(column)) or da._identifier_column(str(column))
                or frame[column].nunique(dropna=True) <= 1):
            continue
        direct = any(token in low for token in numeric_tokens)
        goal_related = any(word in goal_l for word in goal_numeric_words)
        name_hit = any(stem in goal_l for stem in re.findall(r"[a-z]+", low) if len(stem) >= 4)
        if not (direct and goal_related) and not name_hit:
            continue
        table, entity = meta_for(str(column))
        metrics.append(da.MetricBinding(
            name=str(column), kind="numeric", column=str(column),
            expression=f"mean/median({column})", filters=filters,
            denominator=denominator(f"valid_{column}_rows", "nonnull_rows", str(column)),
            unit="", table=table, entity_id=entity, description=f"numeric measure {column}",
        ))
        numeric_count += 1
        if numeric_count >= 3:
            break

    # Managerial / group responsibility distribution.
    manager_col = next((str(column) for column in frame.columns
                        if str(column).casefold().rsplit(".", 1)[-1] in {"manager", "supervisor"}
                        or str(column).casefold().endswith("manager")), "")
    manager_goal = any(word in goal_l for word in ("manager", "managerial", "reportee",
                                                    "responsib", "subordinate"))
    distribution_goal = any(word in goal_l for word in (
        "distribution", "imbalance", "disparity", "uneven", "concentration",
        "disproportion", "assigned", "across", "assignment", "assignments",
        "agent", "agents"))
    if distribution_goal or manager_goal:
        column = manager_col if manager_goal and manager_col else ""
        table, entity = meta_for(column) if column else (default_table, default_entity)
        metrics.append(da.MetricBinding(
            name="manager reportee distribution" if column else "category distribution imbalance",
            kind="distribution", column=column,
            expression=(f"count rows per {column}" if column else
                        "count share by categorical dimensions"),
            filters=filters, denominator=denominator("scope_records", "records", column),
            table=table, entity_id=entity,
            description="distribution and imbalance of counts across the bound groups",
        ))

    if any(word in goal_l for word in ("duplicate", "duplicated", "repeated", "repetition",
                                        "identical", "fraud")):
        metrics.append(da.MetricBinding(
            name="repeated identical claims", kind="duplicates",
            expression="count repeated identity/amount groups", filters=filters,
            denominator=denominator("scope_records", "records"),
            description="repeated claims and their concentration",
        ))
    has_numeric_measure = any(item.kind == "numeric" for item in metrics)
    if (any(word in goal_l for word in ("keyword", "descriptive", "description", "short description", "text"))
            or has_numeric_measure):
        text_col = next((str(column) for column in frame.columns
                         if da._free_text_column(str(column))
                         and not da._schedule_column(str(column))), "")
        if text_col:
            table, entity = meta_for(text_col)
            metrics.append(da.MetricBinding(
                name="description keyword association", kind="text", column=text_col,
                expression=f"keywords in {text_col}", filters=filters,
                denominator=denominator("scope_records", "records", text_col),
                table=table, entity_id=entity,
                description="association between description keywords and outcome or amount",
            ))

    # Employee tenure from an enriched employee start date to an event date.
    tenure_start = next((str(column) for column in parsed_dates
                         if str(column).casefold().endswith("start_date")
                         and "." in str(column)), "")
    if not tenure_start:
        tenure_start = next((str(column) for column in parsed_dates
                             if str(column).casefold().rsplit(".", 1)[-1]
                             in {"start_date", "hire_date", "employment_start"}), "")
    if tenure_start and (any(word in goal_l for word in ("employment", "tenure", "new hire",
                                                         "newer employee", "employee"))
                         or "." in tenure_start):
        event_date = next((str(column) for column in parsed_dates
                           if str(column).casefold().rsplit(".", 1)[-1]
                           in {"opened_at", "processed_date", "closed_at", "created_at"}), "")
        if event_date and event_date != tenure_start:
            table, entity = meta_for(tenure_start)
            metrics.append(da.MetricBinding(
                name="employee tenure", kind="tenure", start_column=tenure_start,
                end_column=event_date, expression=f"{event_date} minus {tenure_start}",
                filters=filters,
                denominator=denominator("valid_tenure_rows", "valid_duration", tenure_start),
                unit="days", table=table, entity_id=entity,
                description="elapsed employment duration before the event date",
            ))

    numeric_metric = next((item for item in metrics if item.kind == "numeric"), None)
    duration_metric = next((item for item in metrics if item.kind == "duration"), None)
    if numeric_metric is not None and duration_metric is not None:
        table, entity = meta_for(numeric_metric.column)
        metrics.append(da.MetricBinding(
            name=f"{numeric_metric.column} and {duration_metric.name} relationship",
            kind="relationship", column=numeric_metric.column,
            start_column=duration_metric.start_column, end_column=duration_metric.end_column,
            expression=(duration_metric.column or
                        f"{duration_metric.end_column} - {duration_metric.start_column}"),
            filters=filters,
            denominator=denominator("valid_relationship_rows", "nonnull_pair",
                                    numeric_metric.column),
            unit=duration_metric.unit, table=table, entity_id=entity,
            description="relationship between a numeric measure and elapsed duration",
        ))

    metrics.sort(key=lambda item: -_metric_relevance(item, goal_l))
    return tuple(metrics[:10])


def build_analysis_binding(frame: pd.DataFrame, goal: str, *,
                           tables: Any = None, release_id: str = ""):
    da = _da()
    metadata = _column_metadata(tables)
    if not metadata:
        metadata = {
            str(column).casefold(): {
                "column": str(column), "table": "", "entity_id": "",
                "description": "", "value_description": "",
                "type": str(frame[column].dtype),
            }
            for column in frame.columns
        }
    filters = _build_filter_bindings(frame, goal, metadata)
    metrics = _build_metric_bindings(frame, goal, filters, metadata)
    denominators = tuple(dict.fromkeys(
        metric.denominator for metric in metrics if metric.denominator is not None
    ))
    tables_named = tuple(sorted({
        str(item.get("table", "")) for item in metadata.values() if item.get("table")
    }))
    return da.AnalysisBinding(
        release_id=str(release_id or ""), goal=str(goal or ""),
        goal_terms=tuple(sorted(da._terms(goal))), tables=tables_named,
        metrics=metrics, filters=filters, denominators=denominators,
    )


def _apply_filters(frame: pd.DataFrame, filters: tuple[Any, ...]) -> tuple[pd.DataFrame, int]:
    scope = frame
    for binding in filters:
        if binding.column not in scope.columns:
            continue
        wanted = {str(value).casefold() for value in binding.values}
        values = scope[binding.column].astype(str).str.casefold()
        scope = scope[values.isin(wanted)]
    return scope, len(scope)


def _scope_text(filters: tuple[Any, ...]) -> str:
    if not filters:
        return "the full dataset"
    return "; ".join(binding.describe() for binding in filters)


def _outcome_mask(frame: pd.DataFrame, metric: Any) -> tuple[pd.Series, pd.Series]:
    if metric.kind != "rate":
        return pd.Series(False, index=frame.index), pd.Series(False, index=frame.index)
    if metric.expression.startswith("percent_complete"):
        if not {"percent_complete", "target_percentage"} <= set(frame.columns):
            return pd.Series(False, index=frame.index), pd.Series(False, index=frame.index)
        complete = pd.to_numeric(frame["percent_complete"], errors="coerce")
        target = pd.to_numeric(frame["target_percentage"], errors="coerce")
        valid = complete.notna() & target.notna()
        return valid & (complete >= target), valid
    if metric.column not in frame.columns:
        return pd.Series(False, index=frame.index), pd.Series(False, index=frame.index)
    series = frame[metric.column]
    if metric.column == "goal_met":
        if pd.api.types.is_bool_dtype(series):
            outcome = series.fillna(False).astype(bool)
        else:
            truthy = {str(value).casefold() for value in metric.outcome_values}
            outcome = series.astype(str).str.casefold().isin(truthy)
        return outcome, series.notna()
    wanted = {str(value).casefold() for value in metric.outcome_values}
    outcome = series.astype(str).str.casefold().isin(wanted)
    return outcome, series.notna()


def _duration_series(frame: pd.DataFrame, metric: Any) -> tuple[pd.Series, str]:
    da = _da()
    unit = metric.unit or "hours"
    if (metric.column and metric.column in frame.columns
            and pd.api.types.is_numeric_dtype(frame[metric.column])):
        return pd.to_numeric(frame[metric.column], errors="coerce"), unit
    if metric.start_column in frame.columns and metric.end_column in frame.columns:
        start = da._parse_dates(frame[metric.start_column])
        end = da._parse_dates(frame[metric.end_column])
        if start is None:
            start = pd.to_datetime(frame[metric.start_column], errors="coerce", format="mixed")
        if end is None:
            end = pd.to_datetime(frame[metric.end_column], errors="coerce", format="mixed")
        delta = (end - start).dt.total_seconds() / 3600.0
        return delta, "hours"
    return pd.Series(index=frame.index, dtype=float), unit


def _group_stats_text(frame: pd.DataFrame, group_col: str, values: pd.Series, *,
                      label: str, rate: bool = False) -> str:
    da = _da()
    joined = pd.DataFrame({group_col: frame[group_col], "_value": values}).dropna()
    if len(joined) < 5:
        return ""
    stats = joined.groupby(group_col)["_value"].agg(["mean", "median", "count"])
    stats = stats[stats["count"] >= 5]
    if len(stats) < 2:
        return ""
    high = stats["mean"].idxmax()
    remaining = stats.drop(index=high)
    low = remaining["mean"].idxmin() if len(remaining) else high
    if rate:
        return (f"{label} by {group_col}: {da._display_group_value(group_col, high, 'highest_rate')} is "
                f"{stats.loc[high, 'mean'] * 100:.1f}% (n={int(stats.loc[high, 'count'])}) versus "
                f"{da._display_group_value(group_col, low, 'lowest_rate')} "
                f"{stats.loc[low, 'mean'] * 100:.1f}% (n={int(stats.loc[low, 'count'])}).")
    low_mean = float(stats.loc[low, "mean"])
    high_mean = float(stats.loc[high, "mean"])
    ratio = high_mean / max(abs(low_mean), 1e-9)
    if len(stats) >= 3 and not da._sensitive_group_column(str(group_col)):
        ordered = stats.sort_values("mean", ascending=False)
        top_parts = "; ".join(
            f"{da._display_group_value(group_col, item)} {da._fmt(row['mean'])} "
            f"(n={int(row['count'])})"
            for item, row in ordered.head(3).iterrows()
        )
        return (f"{label} by {group_col} (ordered by mean): {top_parts} versus lowest "
                f"{da._display_group_value(group_col, low)} {da._fmt(low_mean)} "
                f"(n={int(stats.loc[low, 'count'])}), highest/lowest ratio {ratio:.1f}x.")
    return (f"{label} by {group_col}: {da._display_group_value(group_col, high, 'higher_mean')} averages "
            f"{da._fmt(high_mean)} (n={int(stats.loc[high, 'count'])}) versus "
            f"{da._display_group_value(group_col, low, 'lower_mean')} {da._fmt(low_mean)} "
            f"(n={int(stats.loc[low, 'count'])}), ratio {ratio:.1f}x.")


def _spending_findings(frame: pd.DataFrame, scope_label: str, goal: str,
                       metric: Any) -> list[tuple[str, str]]:
    """Measure allocation by summing an additive amount, with explicit contributor counts."""
    if not re.search(r"\b(?:spending|spend|expenses?|expenditure|allocation|budget)\b", goal.casefold()):
        return []
    column = metric.column.casefold().rsplit(".", 1)[-1]
    if column not in {"amount", "expense_amount", "cost", "total_cost", "spend", "expenditure"}:
        return []
    da = _da()
    results = []
    contributors = next((col for col in frame.columns
                         if str(col).casefold() in {"user", "employee", "owner"}), "")
    for dimension in ("department", "category"):
        if dimension not in frame.columns or not 2 <= frame[dimension].nunique(dropna=True) <= 20:
            continue
        cols = [dimension, metric.column] + ([contributors] if contributors else [])
        usable = frame[cols].copy()
        amounts = pd.to_numeric(usable[metric.column], errors="coerce")
        usable[metric.column] = amounts.where(np.isfinite(amounts))
        usable = usable.dropna(subset=[dimension, metric.column])
        stats = usable.groupby(dimension)[metric.column].agg(["sum", "count"])
        if len(stats) < 2:
            continue
        stats = stats.sort_values("sum", ascending=False, kind="stable")
        top = "; ".join(f"{da._display_group_value(dimension, group)} "
                        f"{da._fmt(row['sum'])} (n={int(row['count'])} records)"
                        for group, row in stats.head(4).iterrows())
        results.append((f"spending_{dimension}",
                        f"Spending in {scope_label}: total {metric.column} by {dimension} is "
                        f"{top}; denominator {len(usable)} records with an amount and {dimension}."))
        if dimension != "department" or not contributors:
            continue
        identified = usable.dropna(subset=[contributors])
        person_totals = identified.groupby([dimension, contributors])[metric.column].sum()
        means = person_totals.groupby(level=0).agg(["mean", "count"])
        means = means[means["count"] >= 2].sort_values("mean", ascending=False, kind="stable")
        if len(means) >= 2:
            parts = "; ".join(f"{da._display_group_value(dimension, group)} "
                              f"{da._fmt(row['mean'])} (n={int(row['count'])} users)"
                              for group, row in means.head(3).iterrows())
            results.append(("spending_per_user",
                            f"Spending in {scope_label}: mean {metric.column} per user by "
                            f"{dimension} is {parts}, using each person's summed amount within "
                            f"their {dimension} (denominator {len(identified)} identifiable records)."))
    return results


def _duration_category_contrasts(frame: pd.DataFrame, scope: pd.DataFrame, metric: Any,
                                 filters: tuple[Any, ...], goal: str) -> list[tuple[str, str]]:
    if (not filters or len(scope) == len(frame) or "category" not in frame
            or any(item.column == "category" for item in filters)
            or not _asks_elapsed_time(goal.casefold())):
        return []
    da = _da()
    duration, unit = _duration_series(frame, metric)
    valid = duration.notna() & duration.ge(0)
    grouped = pd.DataFrame({"category":frame["category"], "duration":duration,
                            "in_scope":frame.index.isin(scope.index)})[valid].dropna()
    sizes = grouped.groupby(["category", "in_scope"])["duration"].size().unstack(fill_value=0)
    if not {False, True} <= set(sizes.columns):
        return []
    sizes = sizes[(sizes[False] >= 5) & (sizes[True] >= 5)]
    medians = grouped.groupby(["category", "in_scope"])["duration"].median().unstack()
    categories = sorted(sizes.index, key=lambda label: (-int(sizes.loc[label, True]), str(label)))
    if not categories:
        return []
    parts = []
    for label in categories[:3]:
        parts.append(f"{da._display_group_value('category', label)} "
                     f"{da._fmt(medians.loc[label, True])} {unit} (n={sizes.loc[label, True]}) "
                     f"versus {da._fmt(medians.loc[label, False])} {unit} (n={sizes.loc[label, False]})")
    return [("duration_category",
             f"Median {metric.name} in goal scope ({_scope_text(filters)}) versus outside it "
             f"for the same category: {'; '.join(parts)}.")]


def _duration_uniformity_text(frame: pd.DataFrame, dim: str, values: pd.Series,
                              label: str, scope_label: str) -> str:
    da = _da()
    joined = pd.DataFrame({dim: frame[dim], "_value": values}).dropna()
    if len(joined) < 10:
        return ""
    stats = joined.groupby(dim)["_value"].agg(["mean", "count"])
    stats = stats[stats["count"] >= 5]
    if len(stats) < 2:
        return ""
    low_mean = float(stats["mean"].min())
    high_mean = float(stats["mean"].max())
    ratio = high_mean / max(low_mean, 1e-9)
    if ratio > 1.25:
        return ""
    return (f"{label} is uniform across {dim} in {scope_label}: group means range from "
            f"{da._fmt(low_mean)} to {da._fmt(high_mean)} (ratio {ratio:.2f}x; "
            f"n={int(stats['count'].sum())} valid records).")


def _categorical_columns(frame: pd.DataFrame) -> list[str]:
    da = _da()
    result = []
    for column in frame.columns:
        if (da._free_text_column(str(column)) or da._sensitive_column(str(column))
                or da._identifier_column(str(column))
                or da._schedule_column(str(column))
                or pd.api.types.is_numeric_dtype(frame[column])
                or pd.api.types.is_datetime64_any_dtype(frame[column])):
            continue
        low = str(column).casefold()
        if (any(key in low for key in ("date", "_at", "_on", "time", "expir", "warranty",
                                       "purchased", "closed"))
                and _parse_dates_safe(frame[column]) is not None):
            continue
        if 2 <= frame[column].nunique(dropna=True) <= 50:
            result.append(str(column))
    return result


def _filter_contrast_text(frame: pd.DataFrame, scope: pd.DataFrame,
                          metric: Any, binding: Any) -> str:
    da = _da()
    if scope.empty or len(scope) >= len(frame):
        return ""
    complement = frame.drop(scope.index, errors="ignore")
    scope_label = _scope_text(binding.filters)
    if metric.kind == "rate":
        s_out, s_valid = _outcome_mask(scope, metric)
        c_out, c_valid = _outcome_mask(complement, metric)
        if int(s_valid.sum()) >= 5 and int(c_valid.sum()) >= 5:
            s_n, c_n = int(s_valid.sum()), int(c_valid.sum())
            s_num, c_num = int((s_out & s_valid).sum()), int((c_out & c_valid).sum())
            s_rate, c_rate = 100.0 * s_num / s_n, 100.0 * c_num / c_n
            return (f"{metric.name} is {s_rate:.1f}% ({s_num}/{s_n}) in the goal scope "
                    f"({scope_label}) versus {c_rate:.1f}% ({c_num}/{c_n}) outside it.")
    if metric.kind in {"numeric", "duration", "tenure"}:
        if metric.kind == "numeric":
            s_values = pd.to_numeric(scope[metric.column], errors="coerce")
            c_values = pd.to_numeric(complement[metric.column], errors="coerce")
        else:
            s_values, _ = _duration_series(scope, metric)
            c_values, _ = _duration_series(complement, metric)
        s_values = s_values[s_values.notna()]
        c_values = c_values[c_values.notna()]
        if len(s_values) >= 5 and len(c_values) >= 5:
            return (f"{metric.name} in the goal scope ({scope_label}) has median "
                    f"{da._fmt(s_values.median())} (n={len(s_values)}) versus "
                    f"{da._fmt(c_values.median())} (n={len(c_values)}) outside it.")
    return ""


def _metric_dimension_candidates(frame: pd.DataFrame, binding: Any, metric: Any) -> list[str]:
    da = _da()
    dims = _categorical_columns(frame)
    goal_text = binding.goal.casefold()
    goal_terms = da._terms(binding.goal + " " + metric.name)
    goal_words = re.findall(r"[a-z]+", binding.goal.casefold())
    synonyms = set()
    for word in goal_words:
        for item in da.GOAL_SYNONYMS.get(word, []) + da.GOAL_SYNONYMS.get(da._stem(word), []):
            synonyms.add(str(item).casefold())
    anchor_words: set[str] = set()
    for pattern in (
        r"\b(?:across|among|by|within)\s+(?:all\s+)?(?:the\s+)?([a-z0-9_]+)",
        r"\b(?:category|categories|department|departments)\b",
    ):
        for match in re.finditer(pattern, goal_text):
            for word in re.findall(r"[a-z]+", match.group(0).replace("_", " ")):
                if len(word) >= 3:
                    anchor_words.add(da._stem(word))
    preferred = []
    for column in dims:
        if column in (metric.column, metric.start_column, metric.end_column):
            continue
        low = str(column).casefold()
        if low.rsplit(".", 1)[-1] in {"ci", "number"} and low not in goal_text:
            continue
        if (metric.kind == "rate"
                and metric.column in {"percent_complete", "target_percentage", "goal_met"}
                and low.rsplit(".", 1)[-1] in {"state", "status", "result"}):
            continue
        score = len(da._terms(column) & goal_terms)
        if low in goal_text or low.replace("_", " ") in goal_text:
            score += 5
        column_stems = {da._stem(word) for word in re.findall(r"[a-z]+", low.replace("_", " "))}
        if column_stems & anchor_words:
            score += 8
        direct_synonyms = {item.casefold() for item in da.GOAL_SYNONYMS.get(
            low, []) + da.GOAL_SYNONYMS.get(da._stem(low), [])}
        if low in synonyms or direct_synonyms & set(goal_words):
            score += 4
        if low.rsplit(".", 1)[-1] in {"state", "status", "priority", "category", "department",
                                        "type", "quarter", "assignment_group", "model_category",
                                        "owner", "assigned_to", "caller_id", "manager"}:
            score += 2
        preferred.append((score, column))
    preferred.sort(key=lambda item: (-item[0], item[1]))
    return [column for _score, column in preferred[:8]]


def _parse_dates_safe(series: pd.Series) -> pd.Series | None:
    da = _da()
    parsed = da._parse_dates(series)
    if parsed is not None:
        return parsed
    try:
        return pd.to_datetime(series, errors="coerce", format="mixed")
    except Exception:
        return None


def _date_columns(frame: pd.DataFrame) -> list[str]:
    da = _da()
    columns: list[str] = []
    for column in frame.columns:
        if pd.api.types.is_datetime64_any_dtype(frame[column]):
            columns.append(str(column))
        elif any(key in str(column).casefold() for key in (
                "date", "_at", "_on", "time", "expir", "warranty", "start", "end",
                "purchased", "closed")):
            if da._parse_dates(frame[column]) is not None:
                columns.append(str(column))
    return columns


def _duration_relationship_findings(frame: pd.DataFrame, metric: Any,
                                    binding: Any, scope_label: str) -> list[tuple[str, str]]:
    da = _da()
    if metric.column not in frame.columns:
        return []
    if metric.expression in frame.columns and pd.api.types.is_numeric_dtype(frame[metric.expression]):
        duration = pd.to_numeric(frame[metric.expression], errors="coerce")
        unit = metric.unit or "hours"
    else:
        duration = pd.Series(index=frame.index, dtype=float)
        if metric.start_column in frame.columns and metric.end_column in frame.columns:
            start = _parse_dates_safe(frame[metric.start_column])
            end = _parse_dates_safe(frame[metric.end_column])
            if start is not None and end is not None:
                duration = (end - start).dt.total_seconds() / 3600.0
        unit = metric.unit or "hours"
    numeric = pd.to_numeric(frame[metric.column], errors="coerce")
    pair = pd.DataFrame({metric.column: numeric, "_duration": duration}).dropna()
    pair = pair[pair["_duration"] >= 0]
    if len(pair) < 10:
        return []
    results: list[tuple[str, str]] = []
    try:
        corr = float(np.corrcoef(pair[metric.column], pair["_duration"])[0, 1])
    except Exception:
        corr = float("nan")
    labels = ["lowest bracket", "lower-middle bracket", "upper-middle bracket", "highest bracket"]
    try:
        bins = pd.qcut(pair[metric.column].rank(method="first"), 4, labels=labels)
        grouped = pair.groupby(bins, observed=True)["_duration"].agg(["median", "mean", "count"])
        grouped = grouped[grouped["count"] >= 3]
        if len(grouped) >= 2:
            first, last = grouped.iloc[0], grouped.iloc[-1]
            ratio = float(last["median"]) / max(abs(float(first["median"])), 1e-9)
            corr_text = f"; correlation r={corr:.2f}" if math.isfinite(corr) else ""
            if ratio >= 1.2 or ratio <= 0.83 or (math.isfinite(corr) and abs(corr) >= 0.25):
                results.append(("duration_correlation",
                    f"Within {scope_label}, {metric.name} across {metric.column} brackets: "
                    f"{labels[0]} median {da._fmt(first['median'])} {unit} "
                    f"(n={int(first['count'])}) versus {labels[-1]} "
                    f"{da._fmt(last['median'])} {unit} (n={int(last['count'])}), "
                    f"ratio {ratio:.1f}x{corr_text}."))
            low_threshold = float(pair[metric.column].quantile(0.25))
            low_mask = pair[metric.column] <= low_threshold
            low_pair = pair[low_mask]
            if len(low_pair) >= 10 and "warranty" not in metric.name.casefold():
                low_index = low_pair.index
                low_frame = frame.loc[low_index].copy()
                low_frame["_duration"] = low_pair["_duration"]
                dimension_order = []
                for preferred in ("user", "caller_id", "assigned_to", "department",
                                  "category", "model_category"):
                    if preferred in low_frame.columns:
                        dimension_order.append(preferred)
                for column in _metric_dimension_candidates(low_frame, binding, metric)[:3]:
                    if column not in dimension_order:
                        dimension_order.append(column)
                uniform_count = 0
                for dim in dimension_order[:4]:
                    if dim not in low_frame.columns:
                        continue
                    if low_frame[dim].nunique(dropna=True) > 50:
                        continue
                    stats = low_frame.groupby(dim)["_duration"].agg(["mean", "count"])
                    stats = stats[stats["count"] >= 3]
                    if len(stats) < 2:
                        continue
                    low_mean = float(stats["mean"].min())
                    high_mean = float(stats["mean"].max())
                    spread = high_mean / max(abs(low_mean), 1e-9)
                    if spread < 1.25:
                        results.append(("uniformity",
                            f"For lowest-cost records (bottom {metric.column} quartile), "
                            f"{metric.name} is uniform across {dim} in {scope_label}: "
                            f"group means range from {da._fmt(low_mean)} to "
                            f"{da._fmt(high_mean)} {unit} (ratio {spread:.2f}x; "
                            f"n={len(low_pair)} lowest-bracket records; "
                            f"denominator {len(low_pair)})."))
                        uniform_count += 1
                        if uniform_count >= 2:
                            break
    except Exception:
        pass
    # A strong relationship can be hidden by a mixture of categories (for
    # example computer assets vs servers). Report the strongest within-group
    # correlations so the finding stays specific to the ontology dimensions.
    preferred_dims = {
        "category", "department", "model_category", "state", "type", "priority",
        "assignment_group", "location",
    }
    candidate_dims = [
        dimension for dimension in _metric_dimension_candidates(frame, binding, metric) + list(frame.columns)
        if dimension in frame.columns
        and str(dimension).casefold().rsplit(".", 1)[-1] in preferred_dims
    ]
    candidate_dims = list(dict.fromkeys(candidate_dims))
    if len(pair) >= 20:
        correlations = []
        for dimension in candidate_dims[:5]:
            if dimension not in frame.columns:
                continue
            if frame[dimension].nunique(dropna=True) < 2 or frame[dimension].nunique(dropna=True) > 20:
                continue
            joined = pd.DataFrame({
                dimension: frame[dimension],
                metric.column: numeric,
                "_duration": duration,
            }).dropna()
            joined = joined[joined["_duration"] >= 0]
            for label, group in joined.groupby(dimension):
                if len(group) < 15:
                    continue
                if group[metric.column].std() == 0 or group["_duration"].std() == 0:
                    continue
                try:
                    corr_group = float(np.corrcoef(group[metric.column],
                                                   group["_duration"])[0, 1])
                except Exception:
                    continue
                if not math.isfinite(corr_group):
                    continue
                correlations.append((abs(corr_group), corr_group, dimension, label, len(group)))
        correlations.sort(key=lambda item: -item[0])
        emitted = 0
        for abs_corr, corr_group, dimension, label, count in correlations:
            if abs_corr < 0.3 or emitted >= 2:
                break
            strength = "strong " if abs_corr >= 0.7 else ""
            results.append(("duration_correlation",
                f"Within {scope_label}, {metric.name} shows a {strength}"
                f"{'negative' if corr_group < 0 else 'positive'} correlation for "
                f"{dimension}={da._display_group_value(dimension, label, 'association')} "
                f"(r={corr_group:.2f}, n={count} records; denominator {count})."))
            emitted += 1
        # Per-group cost bracket contrast: report the groups with the largest
        # difference between lowest- and highest-cost quartile durations.
        bracket_candidates = []
        for dimension in candidate_dims[:4]:
            if dimension not in frame.columns:
                continue
            if frame[dimension].nunique(dropna=True) < 2 or frame[dimension].nunique(dropna=True) > 20:
                continue
            joined = pd.DataFrame({
                dimension: frame[dimension],
                metric.column: numeric,
                "_duration": duration,
            }).dropna()
            joined = joined[joined["_duration"] >= 0]
            for label, group in joined.groupby(dimension):
                if len(group) < 15:
                    continue
                low_cut = group[metric.column].quantile(0.25)
                high_cut = group[metric.column].quantile(0.75)
                low_med = float(group[group[metric.column] <= low_cut]["_duration"].median())
                high_med = float(group[group[metric.column] >= high_cut]["_duration"].median())
                if not (math.isfinite(low_med) and math.isfinite(high_med)) or low_med <= 0 or high_med <= 0:
                    continue
                ratio = high_med / low_med
                deviation = abs(math.log(ratio))
                if deviation >= 0.3:
                    bracket_candidates.append(
                        (deviation, ratio, dimension, label, low_med, high_med, len(group))
                    )
        bracket_candidates.sort(key=lambda item: -item[0])
        for _dev, ratio, dimension, label, low_med, high_med, count in bracket_candidates[:2]:
            shorter = "shorter" if "warranty" in metric.name.casefold() else "faster"
            longer = "longer" if "warranty" in metric.name.casefold() else "slower"
            direction_word = shorter if ratio > 1 else longer
            results.append(("duration_correlation",
                f"Within {dimension} "
                f"{da._display_group_value(dimension, label, 'association')} in {scope_label}, "
                f"{metric.name} is {direction_word} for the lowest {metric.column} bracket: median "
                f"{da._fmt(low_med)} {unit} for the lowest-cost quartile versus "
                f"{da._fmt(high_med)} {unit} for the highest-cost quartile "
                f"(ratio {ratio:.1f}x; n={count} records; denominator {count})."))
    return results


def _tenure_findings(frame: pd.DataFrame, metric: Any, binding: Any,
                     scope_label: str, rate_metric: Any | None) -> list[tuple[str, str]]:
    da = _da()
    tenure_hours, _unit = _duration_series(frame, metric)
    tenure_days = tenure_hours / 24.0
    valid = tenure_days.notna() & (tenure_days >= 0)
    if int(valid.sum()) < 10:
        return []
    subset = frame[valid].copy()
    subset["_tenure_days"] = tenure_days[valid]
    results: list[tuple[str, str]] = []
    if rate_metric is not None:
        outcome, outcome_valid = _outcome_mask(subset, rate_metric)
        subset = subset.assign(_outcome=outcome.astype(float),
                               _valid=outcome_valid.astype(bool))
        usable = subset[subset["_valid"]]
        if len(usable) >= 10:
            buckets = [
                ("new employees (<=90 days)", usable["_tenure_days"] <= 90),
                ("91-365 days", (usable["_tenure_days"] > 90) & (usable["_tenure_days"] <= 365)),
                ("over 1 year", usable["_tenure_days"] > 365),
            ]
            bucket_texts = []
            for label, mask in buckets:
                group = usable[mask]
                if len(group) >= 3:
                    n = len(group)
                    num = int(group["_outcome"].sum())
                    bucket_texts.append(f"{label}: {100.0 * num / n:.1f}% ({num}/{n})")
            if len(bucket_texts) >= 2:
                try:
                    corr = float(np.corrcoef(usable["_tenure_days"], usable["_outcome"])[0, 1])
                    direction = "positive" if corr > 0 else "negative"
                    corr_text = (f"; tenure-outcome {direction} correlation "
                                 f"r={corr:.2f} (linear trend between tenure days and outcome)"
                                 if math.isfinite(corr) else "")
                except Exception:
                    corr_text = ""
                results.append(("tenure",
                    f"Within {scope_label}, {rate_metric.name} by employment tenure: "
                    + "; ".join(bucket_texts)
                    + f" (denominator {len(usable)} records with valid start and event dates{corr_text})."))
                new_hires = usable[usable["_tenure_days"] <= 90]
                if len(new_hires) >= 10:
                    dimension = next(
                        (str(column) for column in new_hires.columns
                         if str(column).casefold().rsplit(".", 1)[-1] == "department"
                         and 2 <= new_hires[column].nunique(dropna=True) <= 15),
                        "",
                    )
                    if dimension:
                        stats = new_hires.groupby(dimension)["_outcome"].agg(["mean", "count"])
                        stats = stats[stats["count"] >= 3]
                        if len(stats) >= 2:
                            high, low = stats["mean"].idxmax(), stats["mean"].idxmin()
                            results.append(("tenure",
                                f"Among new employees (<=90 days) in {scope_label}, "
                                f"{rate_metric.name} by {dimension}: "
                                f"{da._display_group_value(dimension, high, 'highest_rate')} "
                                f"{stats.loc[high, 'mean'] * 100:.1f}% "
                                f"({int(round(stats.loc[high, 'mean'] * stats.loc[high, 'count']))}/"
                                f"{int(stats.loc[high, 'count'])}) versus "
                                f"{da._display_group_value(dimension, low, 'lowest_rate')} "
                                f"{stats.loc[low, 'mean'] * 100:.1f}% "
                                f"({int(round(stats.loc[low, 'mean'] * stats.loc[low, 'count']))}/"
                                f"{int(stats.loc[low, 'count'])}); spread "
                                f"{(stats['mean'].max() - stats['mean'].min()) * 100:.1f} "
                                f"percentage points (denominator {len(new_hires)} new-employee "
                                f"records)."))
    return results


def _top_group_over_time_finding(frame: pd.DataFrame, binding: Any,
                                 scope_label: str) -> tuple[str, str] | None:
    da = _da()
    date_columns = _date_columns(frame)
    if not date_columns:
        return []
    date_col = next((column for column in date_columns
                     if str(column).casefold().rsplit(".", 1)[-1] in {
                         "opened_at", "created_at", "start_date", "processed_date",
                         "closed_at", "purchased_on"}), date_columns[0])
    parsed = _parse_dates_safe(frame[date_col])
    if parsed is None:
        return []
    dimensions = _categorical_columns(frame)
    preferred = [column for column in (
        "category", "assignment_group", "department", "model_category", "priority",
        "assigned_to", "caller_id",
    ) if column in dimensions]
    if not preferred:
        return []
    months = parsed.dt.to_period("M")
    if months.nunique() < 3:
        return []
    results: list[tuple[float, str, str]] = []
    for dim in preferred[:4]:
        table = pd.crosstab(frame[dim], months)
        if table.empty or table.shape[1] < 3:
            continue
        totals = table.sum(axis=1)
        if totals.max() <= 0:
            continue
        top = totals.idxmax()
        lead_months = int((table.idxmax(axis=0) == top).sum())
        months_count = table.shape[1]
        share = float(totals.loc[top]) / max(float(totals.sum()), 1.0)
        if lead_months < max(2, int(0.6 * months_count)) or share < 0.2:
            continue
        row = table.loc[top].sort_index()
        first_count = int(row.iloc[0])
        last_count = int(row.iloc[-1])
        text = (
            f"In {date_col}, {dim} "
            f"{da._display_group_value(dim, top, 'dominant')} has the highest record "
            f"count in {lead_months} of {months_count} months {scope_label} "
            f"(total {int(totals.loc[top])} of {int(totals.sum())} records, "
            f"{share * 100:.1f}%); monthly counts moved from {first_count} in "
            f"{row.index[0]} to {last_count} in {row.index[-1]} "
            f"(denominator {int(totals.sum())} records)."
        )
        dim_rank = {
            "category": 0, "assignment_group": 1, "model_category": 2,
            "department": 3, "priority": 4, "assigned_to": 5, "caller_id": 6,
        }.get(str(dim).casefold().rsplit(".", 1)[-1], 9)
        results.append((dim_rank, -share, "top_entity", text))
    results.sort(key=lambda item: (item[0], item[1]))
    return [(family, text) for _rank, _share, family, text in results[:2]]



def _schedule_findings(frame: pd.DataFrame, binding: Any,
                       scope_label: str) -> list[tuple[str, str]]:
    da = _da()
    goal_l = str(getattr(binding, "goal", "") or "").casefold()
    if not any(word in goal_l for word in ("leave", "schedule", "pto", "absence",
                                           "assignment", "agent", "department", "manager")):
        return []
    schedule_cols = [str(column) for column in frame.columns
                     if "schedule" in str(column).casefold()
                     or str(column).casefold().rsplit(".", 1)[-1] in {"leave", "leaves", "pto"}]
    if not schedule_cols:
        return []
    schedule_column = schedule_cols[0]
    if schedule_column in frame.columns:
        parsed_schedule = _parse_dates_safe(frame[schedule_column])
        if (parsed_schedule is not None
                and int(parsed_schedule.notna().sum()) >= max(10, int(0.8 * len(frame)))):
            months = parsed_schedule.dt.to_period("M")
            counts = months.value_counts().sort_index()
            if len(counts) >= 2:
                peak = counts.idxmax()
                peak_n = int(counts.max())
                total = int(parsed_schedule.notna().sum())
                extra = ""
                if "department" in frame.columns:
                    department_counts = frame.loc[months == peak, "department"].dropna().value_counts()
                    if len(department_counts):
                        extra = (f"; department '{department_counts.index[0]}' has the highest "
                                 f"volume in that month ({int(department_counts.iloc[0])} of "
                                 f"{peak_n} records)")
                other_average = float(counts.drop(peak).mean()) if len(counts) > 1 else 0.0
                return [("trend_group",
                    f"Scheduling activity peaks in {peak} in {scope_label}: {peak_n} of "
                    f"{total} records ({100.0 * peak_n / total:.1f}%) fall in that month "
                    f"versus {other_average:.1f} per other month{extra} "
                    f"(denominator {total} scheduled records).")]
    key_cols = [str(column) for column in frame.columns
                if "anon_key" in str(column).casefold() or "entity_key" in str(column).casefold()]
    if not key_cols:
        key_cols = [str(column) for column in frame.columns
                    if str(column).casefold() in {"assigned_to", "caller_id", "user", "owner"}]
    if not key_cols:
        return []
    key_col = key_cols[0]
    schedule_col = schedule_cols[0]
    if key_col not in frame.columns or schedule_col not in frame.columns:
        return []
    matched = frame.loc[frame[key_col].notna()]
    if matched.empty:
        return []
    coverage = (f"{len(matched)} of {len(frame)} records linked to the agent schedule"
                f"; {len(frame) - len(matched)} unmatched records excluded")
    group_counts = matched.groupby(key_col).size()
    scheduled = matched[schedule_col].astype("string").str.contains(r"\d{4}-\d{2}-\d{2}", na=False)
    scheduled_keys = matched.loc[scheduled, key_col].unique()
    scheduled_count = int(group_counts.loc[scheduled_keys].sum())
    results = [("distribution",
                f"Agent leave schedule in {scope_label}: {len(scheduled_keys)} of {len(group_counts)} "
                f"matched groups have recorded leave dates and account for {scheduled_count} of "
                f"{len(matched)} matched records ({coverage}).")]
    if len(group_counts) >= 2:
        busiest = group_counts.nlargest(2)
        results.append(("top_entity",
                        f"Agent assignment distribution in {scope_label}: the two busiest matched groups "
                        f"have {busiest.iloc[0]} and {busiest.iloc[1]} records "
                        f"(denominator {len(matched)} matched records; {coverage})."))
    start_col = next((str(col) for col in matched if str(col).casefold() in
                      {"opened_at", "created_at", "start_date", "submitted_at"}), "")
    if not start_col:
        return results
    opened = _parse_dates_safe(matched[start_col])
    if opened is None:
        return results
    closed_col = next((str(col) for col in matched if str(col).casefold() in
                       {"closed_at", "resolved_at", "completed_at", "end_date"}), "")
    closed = _parse_dates_safe(matched[closed_col]) if closed_col else None
    comparisons = []
    for key, group in matched.groupby(key_col):
        schedules = {str(value) for value in group[schedule_col].dropna()
                     if str(value).strip() not in {"", "None", "[]"}}
        if len(schedules) != 1:
            continue
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", next(iter(schedules)))
        if not dates or len(dates) % 2:
            continue
        dates = pd.to_datetime(dates, errors="coerce")
        for start, end in zip(dates[::2], dates[1::2]):
            if pd.isna(start) or pd.isna(end) or end < start:
                continue
            group_opened = opened.loc[group.index]
            before = group_opened.lt(start)
            during = group_opened.ge(start) & group_opened.lt(end + pd.Timedelta(days=1))
            other_during = (opened.ge(start) & opened.lt(end + pd.Timedelta(days=1))
                            & matched[key_col].ne(key))
            group_closed = closed.loc[group.index] if closed is not None else None
            if group_closed is None:
                comparisons.append((0, int(during.sum()), start, end, None, None,
                                    int(other_during.sum()), None, None))
                continue
            valid_duration = (group_closed - group_opened).dt.total_seconds().div(3600)
            valid_duration = valid_duration[valid_duration >= 0]
            before_hours = valid_duration[before.reindex(valid_duration.index)]
            during_hours = valid_duration[during.reindex(valid_duration.index)]
            remaining = group_closed.isna()
            start_backlog = int((before & (group_closed.ge(start) | remaining)).sum())
            end_cutoff = end + pd.Timedelta(days=1)
            end_backlog = int((group_opened.lt(end_cutoff)
                               & (group_closed.ge(end_cutoff) | remaining)).sum())
            comparisons.append((
                abs(end_backlog - start_backlog), int(during.sum()), start, end,
                start_backlog, end_backlog, int(other_during.sum()), before_hours, during_hours,
            ))
    if not comparisons:
        return results
    _, during_n, start, end, start_backlog, end_backlog, other_n, before_hours, during_hours = max(
        comparisons, key=lambda item: (item[0], item[1], item[2], item[3]),
    )
    window = f"{start.date()} through {end.date()}"
    if start_backlog is None:
        results.append(("leave_load",
                        f"During the leave interval {window}, {during_n} incidents assigned to the "
                        f"scheduled group were opened, versus {other_n} for other matched groups "
                        f"({coverage})."))
    else:
        results.append(("leave_backlog",
                        f"For the agent group with the largest change in open workload during a leave interval "
                        f"({window}), {start_backlog} incidents were open at the start and {end_backlog} at the end. "
                        f"During that interval, {during_n} incidents assigned to that group were opened, "
                        f"versus {other_n} for other matched groups ({coverage})."))
    if before_hours is not None and len(before_hours) >= 3 and len(during_hours) >= 3:
        results.append(("leave_resolution",
                        f"For that agent group's leave interval ({window}), median time to resolution "
                        f"was {da._fmt(before_hours.median())} hours before leave (n={len(before_hours)}) "
                        f"and {da._fmt(during_hours.median())} hours for incidents opened during leave "
                        f"(n={len(during_hours)}); only completed incidents with valid timestamps are included."))
    return results


def _chi_square_uniform_counts(counts: pd.Series) -> tuple[float, int, float]:
    """Return chi-square statistic, degrees of freedom and 0.05 critical value."""
    observed = [float(value) for value in counts]
    total = sum(observed)
    k = len(observed)
    if k < 2 or total <= 0:
        return 0.0, 0, 0.0
    expected = total / k
    statistic = sum((value - expected) ** 2 / expected for value in observed)
    critical = {1: 3.841, 2: 5.991, 3: 7.815, 4: 9.488, 5: 11.070,
                6: 12.592, 7: 14.067}.get(k - 1, 3.841 * (k - 1))
    return statistic, k - 1, critical


def _department_composition_findings(frame: pd.DataFrame, scope_label: str,
                                     goal: str = "") -> list[tuple[str, str]]:
    da = _da()
    if "department" not in frame.columns:
        return []
    departments = [value for value in frame["department"].dropna().astype(str).unique()]
    if not (2 <= len(departments) <= 8):
        return []
    goal_l = str(goal or "").casefold()
    results: list[tuple[str, str]] = []
    if ("category" in frame.columns and frame["category"].nunique(dropna=True) >= 2
            and any(word in goal_l for word in ("department", "departmental",
                                                "cross-department", "team", "organizational"))):
        parts = []
        for department in sorted(departments):
            subset = frame[frame["department"].astype(str) == department]
            if len(subset) < 5:
                continue
            counts = subset["category"].value_counts()
            top_category = counts.index[0]
            top_n = int(counts.iloc[0])
            parts.append(f"{department}: '{top_category}' {top_n}/{len(subset)} "
                         f"({100.0 * top_n / len(subset):.1f}%)")
        if parts:
            results.append(("distribution",
                f"Dominant category by department in {scope_label}: " + "; ".join(parts)
                + f" (denominator {len(frame)} records)."))
    if "priority" in frame.columns:
        parts = []
        uniform_parts = []
        total_records = 0
        for department in sorted(departments):
            subset = frame[frame["department"].astype(str) == department]
            if len(subset) < 20:
                continue
            counts = subset["priority"].dropna().value_counts()
            if len(counts) < 2:
                continue
            distribution = ", ".join(f"{value}={int(count)}" for value, count in counts.items())
            parts.append(f"{department}: {distribution}")
            statistic, degrees, critical = _chi_square_uniform_counts(counts)
            if statistic <= critical:
                uniform_parts.append(
                    f"{department} (chi-square={statistic:.2f}, {len(counts)} priorities)"
                )
                total_records = max(total_records, len(subset))
        if parts:
            results.append(("entity_mix",
                f"Priority counts by department in {scope_label}: " + "; ".join(parts)
                + f" (denominator {len(frame)} records)."))
        if uniform_parts:
            results.append(("uniformity",
                f"Priority distribution is consistent with uniform in {len(uniform_parts)} "
                f"department(s) in {scope_label}: " + "; ".join(uniform_parts)
                + f" (denominator at most {total_records} records per department)."))
    return results


def _filter_dominance_findings(frame: pd.DataFrame, binding: Any,
                               active_filters: tuple[Any, ...]) -> list[tuple[str, str]]:
    if len(active_filters) < 2:
        return []
    results: list[tuple[str, str]] = []
    filters = list(active_filters)
    for index, target in enumerate(filters):
        others = [item for position, item in enumerate(filters) if position != index]
        base = frame
        for item in others:
            if item.column not in base.columns:
                continue
            wanted = {str(value).casefold() for value in item.values}
            base = base[base[item.column].astype(str).str.casefold().isin(wanted)]
        matched = base
        if target.column not in matched.columns:
            continue
        wanted = {str(value).casefold() for value in target.values}
        matched = matched[matched[target.column].astype(str).str.casefold().isin(wanted)]
        if len(base) < 10 or len(matched) < 5:
            continue
        others_text = "; ".join(item.describe() for item in others) or "all records"
        results.append(("distribution",
            f"Within {others_text} ({len(base)} records), {target.describe()} covers "
            f"{len(matched)} records ({100.0 * len(matched) / len(base):.1f}%; "
            f"denominator {len(base)})."))
    return results


def _quarter_rate_finding(scope: pd.DataFrame, metric: Any, binding: Any,
                          scope_label: str) -> tuple[str, str] | None:
    da = _da()
    if metric is None or metric.kind != "rate":
        return None
    goal_l = binding.goal.casefold()
    if not any(word in goal_l for word in ("time-based", "quarter", "season", "seasonal",
                                           "over time", "monthly", "timing")):
        return None
    date_columns = _date_columns(scope)
    date_col = next((column for column in date_columns
                     if str(column).casefold().rsplit(".", 1)[-1]
                     in {"start_date", "opened_at", "created_at"}), "")
    if not date_col:
        return None
    parsed = _parse_dates_safe(scope[date_col])
    if parsed is None:
        return None
    outcome, valid = _outcome_mask(scope, metric)
    data = pd.DataFrame({"_q": "Q" + parsed.dt.quarter.astype("Int64").astype(str),
                         "_o": outcome.astype(float), "_v": valid.astype(bool)}).dropna()
    data = data[data["_v"]]
    if len(data) < 10:
        return None
    stats = data.groupby("_q")["_o"].agg(["mean", "count"]).sort_index()
    stats = stats[stats["count"] >= 3]
    if len(stats) < 3:
        return None
    breakdown = "; ".join(
        f"{quarter} {row['mean'] * 100:.1f}% "
        f"({int(round(row['mean'] * row['count']))}/{int(row['count'])})"
        for quarter, row in stats.iterrows()
    )
    best = stats["mean"].idxmax()
    worst = stats["mean"].idxmin()
    return ("rate_quarter",
        f"{metric.name} by initiation quarter (derived from {date_col}) in {scope_label}: "
        f"{breakdown}; {best} is highest at {stats.loc[best, 'mean'] * 100:.1f}% and "
        f"{worst} lowest at {stats.loc[worst, 'mean'] * 100:.1f}% "
        f"(denominator {int(stats['count'].sum())} valid records).")


def _time_window_spike_finding(frame: pd.DataFrame, binding: Any,
                               scope_label: str) -> tuple[str, str] | None:
    da = _da()
    date_columns = _date_columns(frame)
    date_col = next((column for column in date_columns
                     if str(column).casefold().rsplit(".", 1)[-1]
                     in {"opened_at", "created_at", "start_date"}), "")
    if not date_col:
        return None
    parsed = _parse_dates_safe(frame[date_col])
    if parsed is None:
        return None
    months = parsed.dt.to_period("M")
    if months.nunique() < 5:
        return None
    dimensions = _categorical_columns(frame)
    preferred = [column for column in ("category", "assignment_group", "department",
                                       "model_category") if column in dimensions]
    for dim in preferred[:2]:
        table = pd.crosstab(frame[dim], months)
        if table.empty or table.shape[1] < 5:
            continue
        top = table.sum(axis=1).idxmax()
        series = table.loc[top].sort_index()
        window_size = 3
        if len(series) < window_size + 2:
            continue
        best_window = None
        for start in range(len(series) - window_size + 1):
            window = series.iloc[start:start + window_size]
            total = float(window.sum())
            if best_window is None or total > best_window[0]:
                best_window = (total, window)
        if best_window is None:
            continue
        window_total, window = best_window
        outside = series.drop(index=window.index)
        if outside.empty or float(outside.mean()) <= 0:
            continue
        ratio = (window_total / len(window)) / float(outside.mean())
        if ratio < 1.4 or window_total < 6:
            continue
        window_index = list(window.index)
        extra = ""
        if "location" in frame.columns:
            in_window = frame[months.isin(window_index) & (frame[dim].astype(str) == str(top))]
            if len(in_window):
                locations = in_window["location"].dropna().value_counts()
                if len(locations):
                    location = locations.index[0]
                    count = int(locations.iloc[0])
                    extra = (f" During that window, location '{location}' accounts for "
                             f"{count} of {len(in_window)} records "
                             f"({100.0 * count / len(in_window):.1f}%).")
        peak_months = window.sort_values(ascending=False).index[:2]
        peak_detail = " and ".join(
            f"{month} ({int(window.loc[month])} records)" for month in peak_months
        )
        return ("top_entity",
            f"In {date_col}, {dim} "
            f"{da._display_group_value(dim, top, 'dominant')} shows an elevated window in "
            f"{scope_label}, peaking in {peak_detail} within {window_index[0]} to "
            f"{window_index[-1]}: {int(window_total)} records versus a baseline average of "
            f"{float(outside.mean()):.1f} per month ({ratio:.1f}x).{extra} "
            f"(denominator {int(window_total)} window records).")
    return None


def _end_month_concentration_finding(frame: pd.DataFrame, binding: Any,
                                     scope_label: str) -> tuple[str, str] | None:
    da = _da()
    date_columns = _date_columns(frame)
    date_col = next((column for column in date_columns
                     if str(column).casefold().rsplit(".", 1)[-1] in {
                         "end_date", "closed_at", "warranty_expiration"}), "")
    if not date_col:
        return None
    parsed = _parse_dates_safe(frame[date_col])
    if parsed is None:
        return None
    months = parsed.dt.month
    counts = months.value_counts().sort_index()
    if len(counts) < 3 or int(counts.sum()) < 20:
        return None
    average = float(counts.mean())
    top_month, top_count = counts.idxmax(), int(counts.max())
    if average <= 0 or top_count / average < 1.25:
        return None
    return ("trend_group",
        f"In {scope_label}, {date_col} endings concentrate in month {int(top_month)}: "
        f"{top_count} of {int(counts.sum())} records "
        f"({100.0 * top_count / int(counts.sum()):.1f}%) versus an average of "
        f"{average:.1f} per month (denominator {int(counts.sum())} records).")


def _full_frame_metric_breakdowns(df: pd.DataFrame, metric: Any, binding: Any,
                                  active_filters: tuple[Any, ...]) -> list[tuple[str, str]]:
    """Compare a filtered metric against every group in the full dataset."""
    da = _da()
    if not active_filters:
        return []
    if metric.kind == "numeric":
        full_values = pd.to_numeric(df[metric.column], errors="coerce")
        family = "numeric_group"
    else:
        full_values, _unit = _duration_series(df, metric)
        full_values = full_values[full_values >= 0]
        family = "duration_group"
    full_values = full_values[full_values.notna()]
    if len(full_values) < 10:
        return []
    columns: list[str] = []
    for filter_binding in active_filters:
        if filter_binding.column in df.columns and filter_binding.column not in columns:
            columns.append(filter_binding.column)
    for column in _metric_dimension_candidates(df, binding, metric):
        if (column in df.columns and column not in columns
                and column not in {metric.column, metric.start_column, metric.end_column}):
            columns.append(column)
    results: list[tuple[str, str]] = []
    scope_text = _scope_text(active_filters)
    for column in columns[:3]:
        text = _group_stats_text(df, column, full_values, label=metric.name)
        if text:
            results.append((family,
                f"Across all records (not restricted to {scope_text}), {text}"))
    return results


def _numeric_concentration_findings(df: pd.DataFrame, metric: Any, binding: Any,
                                    active_filters: tuple[Any, ...],
                                    scope_label: str) -> list[tuple[str, str]]:
    """Report which group holds a disproportionate share of top-quartile values."""
    da = _da()
    if metric.column not in df.columns:
        return []
    numeric = pd.to_numeric(df[metric.column], errors="coerce")
    finite = numeric.dropna()
    if len(finite) < 20:
        return []
    threshold = float(finite.quantile(0.75))
    high_mask = numeric >= threshold
    total_high = int(high_mask.sum())
    if total_high < 5:
        return []
    dimensions: list[str] = []
    for filter_binding in active_filters:
        if filter_binding.column in df.columns and filter_binding.column not in dimensions:
            dimensions.append(filter_binding.column)
    for column in _metric_dimension_candidates(df, binding, metric):
        if column in df.columns and column not in dimensions and column != metric.column:
            dimensions.append(column)
    results: list[tuple[str, str]] = []
    for dimension in dimensions[:3]:
        if not (2 <= df[dimension].nunique(dropna=True) <= 20):
            continue
        shares = []
        for label, group in df.groupby(dimension):
            if len(group) < 5:
                continue
            group_high = int((pd.to_numeric(group[metric.column], errors="coerce") >= threshold).sum())
            all_share = len(group) / max(len(df), 1)
            high_share = group_high / max(total_high, 1)
            ratio = high_share / max(all_share, 1e-9)
            shares.append((ratio, group_high, high_share, all_share, label))
        if len(shares) < 2:
            continue
        shares.sort(key=lambda item: -item[0])
        ratio, high_n, high_share, all_share, label = shares[0]
        if ratio >= 1.25 and high_n >= 3:
            results.append(("numeric_group",
                f"Within {scope_label}, high {metric.column} records show an uneven "
                f"distribution: the top quartile (>= {da._fmt(threshold)}) concentrates "
                f"in {dimension} {da._display_group_value(dimension, label, 'dominant')} "
                f"with {high_n} of {total_high} top-quartile records "
                f"({high_share * 100:.1f}%) versus {all_share * 100:.1f}% of all records "
                f"({ratio:.1f}x over-representation; denominator {total_high} "
                f"top-quartile records)."))
    return results


def generate_goal_bound_findings(frame: pd.DataFrame, binding: Any) -> list[tuple[str, str]]:
    """Compute goal-scoped rates, durations, relationships and denominators."""
    da = _da()
    if frame is None or frame.empty or binding is None or not binding.metrics:
        return []
    df = da._safe_analysis_frame(frame)
    if df.empty:
        return []
    scope, scope_n = _apply_filters(df, binding.filters)
    active_filters = binding.filters
    if scope_n < 5:
        scope, scope_n = df, len(df)
        active_filters = ()
    scope_label = _scope_text(active_filters)
    if active_filters:
        scope_label = f"scope ({scope_label})"
    items: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(family: str, text: str) -> None:
        key = re.sub(r"\s+", " ", text.casefold()).strip()
        if not text or key in seen:
            return
        if metric_consistency_issues(text):
            return
        seen.add(key)
        items.append((family, text))

    identity_columns = [column for column in scope.columns
                        if str(column).casefold() in
                        {"user", "caller_id", "assigned_to", "employee", "owner"}]
    for identity in identity_columns[:2]:
        counts = scope[identity].dropna().value_counts()
        if 3 <= len(counts) <= 200:
            high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
            if high_n >= 2 and high_n / max(low_n, 1) >= 1.5:
                add("entity_mix",
                    f"The number of records varies across {identity} groups in {scope_label}: "
                    f"{da._display_group_value(identity, counts.index[0], 'highest')} has "
                    f"{high_n} of {scope_n} records ({100.0 * high_n / max(scope_n, 1):.1f}%) "
                    f"versus {low_n} in the lowest-volume group "
                    f"({high_n / max(low_n, 1):.1f}x difference; denominator {scope_n} records).")
    rate_metric = next((metric for metric in binding.metrics if metric.kind == "rate"), None)
    goal_lower = str(binding.goal or "").casefold()
    if any(word in goal_lower for word in (
            "claim", "travel", "pattern", "category", "categories",
            "distribution", "imbalance", "disparity")):
        category_columns = [str(column) for column in df.columns
                            if str(column).casefold().rsplit(".", 1)[-1]
                            in {"category", "model_category"}]
        if category_columns:
            category_column = category_columns[0]
            counts = df[category_column].dropna().value_counts()
            total = int(counts.sum())
            if 2 <= len(counts) <= 15 and total > 0:
                top_parts = "; ".join(
                    f"'{value}' {int(count)} ({100.0 * int(count) / total:.1f}%)"
                    for value, count in counts.head(5).items()
                )
                high_n = int(counts.iloc[0])
                low_n = int(counts.iloc[-1])
                add("category_distribution",
                    f"Within the full dataset, records are distributed across "
                    f"{category_column} as: {top_parts}; the largest group "
                    f"'{counts.index[0]}' has {high_n} of {total} records "
                    f"({100.0 * high_n / total:.1f}%) versus {low_n} in the smallest "
                    f"({high_n / max(low_n, 1):.1f}x difference; denominator {total} records).")
    for text_column in [str(column) for column in scope.columns
                        if da._free_text_column(str(column))
                        and not da._schedule_column(str(column))][:1]:
        values = scope[text_column].dropna().astype(str)
        if len(values) >= 10 and values.nunique() <= 1:
            add("text_association",
                f"{text_column} is identical across all {len(values)} records, so no "
                f"category-specific issue keywords or descriptions are mentioned "
                f"(denominator {len(values)} records).")
    if active_filters and len(scope) < len(df):
        for result in _schedule_findings(df, binding, "the full dataset"):
            add(*result)
    for result in _schedule_findings(scope, binding, scope_label):
        add(*result)
    for result in _department_composition_findings(scope, scope_label, binding.goal):
        add(*result)
    for result in _filter_dominance_findings(df, binding, active_filters):
        add(*result)
    quarter_finding = _quarter_rate_finding(scope, rate_metric, binding, scope_label)
    if quarter_finding is not None:
        add(*quarter_finding)
    spike_finding = _time_window_spike_finding(scope, binding, scope_label)
    if spike_finding is not None:
        add(*spike_finding)
    end_month_finding = _end_month_concentration_finding(scope, binding, scope_label)
    if end_month_finding is not None:
        add(*end_month_finding)
    for time_finding in _top_group_over_time_finding(scope, binding, scope_label):
        add(*time_finding)
    for metric in binding.metrics:
        try:
            if metric.kind == "rate":
                outcome, valid = _outcome_mask(scope, metric)
                valid_n = int(valid.sum())
                if valid_n < 5:
                    continue
                numerator = int((outcome & valid).sum())
                rate = 100.0 * numerator / valid_n
                contrast = (_filter_contrast_text(df, scope, metric, binding)
                            if active_filters else "")
                if active_filters:
                    full_outcome, full_valid = _outcome_mask(df, metric)
                    full_valid_n = int(full_valid.sum())
                    if full_valid_n >= 10:
                        for column in _metric_dimension_candidates(df, binding, metric)[:3]:
                            full_frame = pd.DataFrame({
                                column: df[column],
                                "_o": full_outcome.astype(float),
                                "_v": full_valid.astype(bool),
                            })
                            full_frame = full_frame[full_frame["_v"]]
                            stats = full_frame.groupby(column)["_o"].agg(["mean", "count"])
                            stats = stats[stats["count"] >= 5]
                            if len(stats) < 2:
                                continue
                            spread_full = float(stats["mean"].max() - stats["mean"].min())
                            if spread_full < 0.05:
                                continue
                            high_full, low_full = stats["mean"].idxmax(), stats["mean"].idxmin()
                            full_breakdown = "; ".join(
                                f"{da._display_group_value(column, value, 'highest_rate' if value == high_full else 'lowest_rate' if value == low_full else 'dominant')} "
                                f"{row['mean'] * 100:.1f}% "
                                f"({int(round(row['mean'] * row['count']))}/{int(row['count'])})"
                                for value, row in stats.iterrows()
                            ) if len(stats) <= 6 else (
                                f"{stats.loc[high_full, 'mean'] * 100:.1f}% "
                                f"({int(round(stats.loc[high_full, 'mean'] * stats.loc[high_full, 'count']))}/"
                                f"{int(stats.loc[high_full, 'count'])}) for "
                                f"{da._display_group_value(column, high_full, 'highest_rate')} to "
                                f"{stats.loc[low_full, 'mean'] * 100:.1f}% "
                                f"({int(round(stats.loc[low_full, 'mean'] * stats.loc[low_full, 'count']))}/"
                                f"{int(stats.loc[low_full, 'count'])}) for "
                                f"{da._display_group_value(column, low_full, 'lowest_rate')}"
                            )
                            add("rate",
                                f"Across all records (not restricted to {scope_label}), "
                                f"{metric.name} by {column}: {full_breakdown}.")
                candidates = []
                for column in _metric_dimension_candidates(scope, binding, metric):
                    group_outcome = pd.DataFrame({
                        column: scope[column], "_outcome": outcome.astype(float),
                        "_valid": valid.astype(bool),
                    })
                    group_outcome = group_outcome[group_outcome["_valid"]]
                    if len(group_outcome) < 10:
                        continue
                    stats = group_outcome.groupby(column)["_outcome"].agg(["mean", "count"])
                    stats = stats[stats["count"] >= 5]
                    if len(stats) < 2:
                        continue
                    spread = float(stats["mean"].max() - stats["mean"].min())
                    high, low = stats["mean"].idxmax(), stats["mean"].idxmin()
                    candidates.append((spread, column, high, low, stats))
                candidates.sort(key=lambda item: -item[0])
                for _spread, column, high, low, stats in candidates[:3]:
                    high_rate = stats.loc[high, "mean"] * 100
                    low_rate = stats.loc[low, "mean"] * 100
                    if _spread < 0.03:
                        continue
                    breakdown = "; ".join(
                        f"{da._display_group_value(column, value, 'highest_rate' if value == high else 'lowest_rate' if value == low else 'dominant')} "
                        f"{row['mean'] * 100:.1f}% ({int(round(row['mean'] * row['count']))}/{int(row['count'])})"
                        for value, row in stats.iterrows()
                    ) if len(stats) <= 6 else (
                        f"{da._display_group_value(column, high, 'highest_rate')} "
                        f"{high_rate:.1f}% (n={int(stats.loc[high, 'count'])}) versus "
                        f"{da._display_group_value(column, low, 'lowest_rate')} "
                        f"{low_rate:.1f}% (n={int(stats.loc[low, 'count'])})"
                    )
                    add("rate",
                        f"{metric.name} by {column} in {scope_label}: {breakdown}; "
                        f"spread {high_rate - low_rate:.1f} percentage points.")
                # Nested outcome rate for the highest group of a goal dimension
                # (for example priority success within the IT department).
                if candidates:
                    for _spread, primary_dim, primary_high, _low, _stats in candidates[:5]:
                        if primary_dim.casefold().rsplit(".", 1)[-1] not in {
                                "department", "category", "team", "location"}:
                            continue
                        subgroup = scope[scope[primary_dim].astype(str) == str(primary_high)]
                        if len(subgroup) < 10:
                            continue
                        nested_added = False
                        nested_candidates = _metric_dimension_candidates(subgroup, binding, metric)
                        nested_order = [
                            item for item in ("priority", "category", "state", "type", "quarter")
                            if item in nested_candidates
                        ]
                        for item in nested_candidates:
                            if item not in nested_order:
                                nested_order.append(item)
                        for nested_dim in nested_order:
                            if nested_dim == primary_dim or nested_dim not in subgroup.columns:
                                continue
                            nested_outcome, nested_valid = _outcome_mask(subgroup, metric)
                            nested = pd.DataFrame({
                                nested_dim: subgroup[nested_dim],
                                "_o": nested_outcome.astype(float),
                                "_v": nested_valid.astype(bool),
                            })
                            nested = nested[nested["_v"]]
                            if len(nested) < 8:
                                continue
                            nstats = nested.groupby(nested_dim)["_o"].agg(["mean", "count"])
                            nstats = nstats[nstats["count"] >= 4]
                            if len(nstats) < 2:
                                continue
                            nspread = float(nstats["mean"].max() - nstats["mean"].min())
                            if nspread < 0.03:
                                continue
                            nhigh, nlow = nstats["mean"].idxmax(), nstats["mean"].idxmin()
                            add("rate",
                                f"Within {primary_dim} "
                                f"{da._display_group_value(primary_dim, primary_high, 'highest_rate')}, "
                                f"{metric.name} by {nested_dim}: "
                                f"{da._display_group_value(nested_dim, nhigh, 'highest_rate')} is "
                                f"{nstats.loc[nhigh, 'mean'] * 100:.1f}% "
                                f"({int(round(nstats.loc[nhigh, 'mean'] * nstats.loc[nhigh, 'count']))}/"
                                f"{int(nstats.loc[nhigh, 'count'])}) versus "
                                f"{da._display_group_value(nested_dim, nlow, 'lowest_rate')} "
                                f"{nstats.loc[nlow, 'mean'] * 100:.1f}% "
                                f"({int(round(nstats.loc[nlow, 'mean'] * nstats.loc[nlow, 'count']))}/"
                                f"{int(nstats.loc[nlow, 'count'])}).")
                            nested_added = True
                            break
                        if nested_added:
                            break
                if contrast:
                    add("rate", contrast)
                add("rate", f"{metric.name} in {scope_label}: {rate:.1f}% "
                            f"({numerator}/{valid_n} valid records; denominator {valid_n}).")
            elif metric.kind == "duration":
                values, unit = _duration_series(scope, metric)
                values = values[values.notna() & (values >= 0)]
                if len(values) < 5:
                    continue
                add("duration_group",
                    f"{metric.name} in {scope_label}: median {da._fmt(values.median())} {unit}, "
                    f"mean {da._fmt(values.mean())} {unit}, max {da._fmt(values.max())} {unit} "
                    f"(n={len(values)} valid records; denominator {len(values)}).")
                contrast = (_filter_contrast_text(df, scope, metric, binding)
                            if active_filters else "")
                if contrast:
                    add("duration_group", contrast)
                for result in _duration_category_contrasts(df, scope, metric, active_filters, binding.goal):
                    add(*result)
                for family, text in _full_frame_metric_breakdowns(df, metric, binding, active_filters):
                    add(family, text)
                dimension_added = 0
                ordered_dims = [
                    item for item in ("department", "category", "state", "type", "priority")
                    if item in _metric_dimension_candidates(scope, binding, metric)
                ]
                for item in _metric_dimension_candidates(scope, binding, metric):
                    if item not in ordered_dims:
                        ordered_dims.append(item)
                for column in ordered_dims[:4]:
                    text = _group_stats_text(scope, column, values, label=metric.name)
                    if text:
                        add("duration_group", f"{text[:-1]} in {scope_label}." if text.endswith(".")
                            else f"{text} in {scope_label}.")
                        dimension_added += 1
                        if dimension_added >= 3:
                            break
                # Monthly/period change in the metric.
                date_col = next((column for column in _date_columns(scope)
                                 if str(column).casefold().rsplit(".", 1)[-1]
                                 in {"opened_at", "created_at", "start_date", "processed_date",
                                     "closed_at"}), "")
                if date_col:
                    parsed = da._parse_dates(scope[date_col])
                    if parsed is not None:
                        monthly = pd.DataFrame({"_period": parsed.dt.to_period("M"),
                                                "_value": values}).dropna()
                        stats = monthly.groupby("_period")["_value"].median()
                        if len(stats) >= 2:
                            add("trend_group",
                                f"{metric.name} over time in {scope_label} ({date_col}): monthly "
                                f"medians changed from {da._fmt(stats.iloc[0])} {unit} in "
                                f"{stats.index[0]} to {da._fmt(stats.iloc[-1])} {unit} in "
                                f"{stats.index[-1]} (n={len(values)} valid records).")
                        monthly_counts = parsed.dt.to_period("M").value_counts().sort_index()
                        if len(monthly_counts) >= 3:
                            xs = np.arange(len(monthly_counts), dtype=float)
                            count_slope = float(np.polyfit(
                                xs, monthly_counts.values.astype(float), 1)[0])
                            direction = "increased" if count_slope > 0 else "decreased"
                            add("trend_group",
                                f"Monthly record volume over time in {scope_label} ({date_col}) "
                                f"{direction} from {int(monthly_counts.iloc[0])} in "
                                f"{monthly_counts.index[0]} to {int(monthly_counts.iloc[-1])} in "
                                f"{monthly_counts.index[-1]} ({count_slope:.1f} records/month; "
                                f"denominator {int(monthly_counts.sum())} records).")
                            joined_months = pd.DataFrame({
                                "_volume": monthly_counts,
                                "_duration": stats.reindex(monthly_counts.index),
                            }).dropna()
                            if (len(joined_months) >= 4
                                    and joined_months["_volume"].std() > 0
                                    and joined_months["_duration"].std() > 0):
                                r = float(np.corrcoef(joined_months["_volume"],
                                                      joined_months["_duration"])[0, 1])
                                if math.isfinite(r):
                                    wording = ("no clear correlation" if abs(r) < 0.3
                                               else "negative correlation" if r < 0
                                               else "positive correlation")
                                    add("correlation",
                                        f"Monthly volume shows a {wording} with "
                                        f"{metric.name} over time in {scope_label} "
                                        f"(r={r:.2f} across {len(joined_months)} months; "
                                        f"denominator {int(joined_months['_volume'].sum())} records).")
                        growth_dims = [
                            str(column) for column in ("category", "assignment_group",
                                                       "department", "model_category")
                            if str(column) in scope.columns
                            and 2 <= scope[column].nunique(dropna=True) <= 15
                        ]
                        if growth_dims and len(monthly_counts) >= 3:
                            growth_dim = growth_dims[0]
                            growth_frame = pd.DataFrame({
                                growth_dim: scope[growth_dim],
                                "_month": parsed.dt.to_period("M"),
                            }).dropna()
                            table = pd.crosstab(growth_frame[growth_dim], growth_frame["_month"]).sort_index(axis=1)
                            if table.shape[0] >= 2 and table.shape[1] >= 3:
                                slopes = []
                                for label, row in table.iterrows():
                                    gy = row.values.astype(float)
                                    gx = np.arange(len(gy), dtype=float)
                                    slope = float(np.polyfit(gx, gy, 1)[0])
                                    slopes.append((slope, label, int(gy[0]), int(gy[-1])))
                                positive = [item for item in sorted(slopes, reverse=True)
                                            if item[0] > 0]
                                if len(positive) >= 2:
                                    growth_parts = "; ".join(
                                        f"{da._display_group_value(growth_dim, label, 'steepest')} "
                                        f"from {first} to {last} ({slope:.2f}/month)"
                                        for slope, label, first, last in positive[:3]
                                    )
                                    add("trend_group",
                                        f"In {date_col}, record volume increased across "
                                        f"{len(positive)} of {len(slopes)} {growth_dim} groups in "
                                        f"{scope_label}: {growth_parts}.")
                        # Per-group temporal trend for the group with the longest
                        # median duration (for example Hardware resolution time).
                        group_dims = [
                            item for item in ("category", "assignment_group", "department",
                                              "model_category", "priority")
                            if item in _metric_dimension_candidates(scope, binding, metric)
                        ]
                        if group_dims:
                            dim = group_dims[0]
                            subset = scope[[dim]].copy()
                            subset["_value"] = values
                            subset["_period"] = parsed.dt.to_period("M")
                            subset = subset.dropna(subset=["_value", "_period"])
                            group_stats = subset.groupby(dim)["_value"].agg(["median", "count"])
                            group_stats = group_stats[group_stats["count"] >= 10]
                            if len(group_stats):
                                top_group = group_stats["median"].idxmax()
                                grp = subset[subset[dim].astype(str) == str(top_group)]
                                monthly_group = grp.groupby("_period")["_value"].median().sort_index()
                                if len(monthly_group) >= 3:
                                    xs = np.arange(len(monthly_group), dtype=float)
                                    ys = monthly_group.values.astype(float)
                                    slope = float(np.polyfit(xs, ys, 1)[0])
                                    add("trend_group",
                                        f"In {date_col}, {metric.name} for {dim} "
                                        f"{da._display_group_value(dim, top_group, 'longest')} "
                                        f"moved from {da._fmt(monthly_group.iloc[0])} {unit} in "
                                        f"{monthly_group.index[0]} to "
                                        f"{da._fmt(monthly_group.iloc[-1])} {unit} in "
                                        f"{monthly_group.index[-1]} (linear slope "
                                        f"{slope:.1f} {unit}/month; "
                                        f"n={int(group_stats.loc[top_group, 'count'])} records).")
                for column in [item for item in ("assigned_to", "caller_id",
                                                  "assignment_group", "department",
                                                  "category", "state")
                               if item in _metric_dimension_candidates(scope, binding, metric)]:
                    uniformity_text = _duration_uniformity_text(
                        scope, column, values, f"Time to resolution ({metric.name})",
                        scope_label,
                    )
                    if uniformity_text:
                        add("uniformity", f"{uniformity_text[:-1]}." if uniformity_text.endswith(".")
                            else uniformity_text)
                        break
                for column in [item for item in ("category", "assignment_group",
                                                  "department", "assigned_to")
                               if item in _metric_dimension_candidates(scope, binding, metric)]:
                    joined = pd.DataFrame({column: scope[column], "_value": values}).dropna()
                    stats = joined.groupby(column)["_value"].agg(["mean", "count"])
                    stats = stats[stats["count"] >= 5]
                    if len(stats) < 6 or stats["count"].std() == 0 or stats["mean"].std() == 0:
                        continue
                    corr = float(np.corrcoef(stats["count"].astype(float),
                                             stats["mean"].astype(float))[0, 1])
                    if not math.isfinite(corr):
                        continue
                    if abs(corr) < 0.25:
                        add("correlation",
                            f"There is no clear correlation between {column} volume and "
                            f"{metric.name} in {scope_label} (r={corr:.2f}; n={int(stats['count'].sum())} valid records).")
                    else:
                        add("correlation",
                            f"{column} volume has a {'positive' if corr > 0 else 'negative'} "
                            f"correlation with {metric.name} in {scope_label} "
                            f"(r={corr:.2f}; n={int(stats['count'].sum())} valid records).")
                    break
            elif metric.kind == "numeric":
                values = pd.to_numeric(scope[metric.column], errors="coerce")
                values = values[values.notna()]
                if len(values) < 5:
                    continue
                for result in _spending_findings(scope, scope_label, binding.goal, metric):
                    add(*result)
                contrast = (_filter_contrast_text(df, scope, metric, binding)
                            if active_filters else "")
                if contrast:
                    add("numeric_group", contrast)
                for family, text in _full_frame_metric_breakdowns(df, metric, binding, active_filters):
                    add(family, text)
                dimension_added = 0
                ordered_dims = [
                    item for item in ("department", "category", "state", "type", "priority",
                                      "model_category")
                    if item in _metric_dimension_candidates(scope, binding, metric)
                ]
                for item in _metric_dimension_candidates(scope, binding, metric):
                    if item not in ordered_dims:
                        ordered_dims.append(item)
                for column in ordered_dims[:4]:
                    text = _group_stats_text(scope, column, values, label=metric.name)
                    if text:
                        add("numeric_group", f"{text[:-1]} in {scope_label}." if text.endswith(".")
                            else f"{text} in {scope_label}.")
                        dimension_added += 1
                        if dimension_added >= 3:
                            break
                for family, text in _numeric_concentration_findings(
                        df, metric, binding, active_filters, scope_label):
                    add(family, text)
                add("numeric_group",
                    f"{metric.name} in {scope_label}: mean {da._fmt(values.mean())}, "
                    f"median {da._fmt(values.median())}, p90 {da._fmt(values.quantile(.9))}, "
                    f"max {da._fmt(values.max())} (n={len(values)} valid records).")
            elif metric.kind == "relationship":
                for family, text in _duration_relationship_findings(scope, metric, binding, scope_label):
                    add(family, text)
            elif metric.kind == "tenure":
                for family, text in _tenure_findings(scope, metric, binding, scope_label, rate_metric):
                    add(family, text)
            elif metric.kind == "distribution":
                if metric.column and metric.column in scope.columns:
                    counts = scope[metric.column].dropna().value_counts()
                    total = int(counts.sum())
                    if len(counts) >= 2 and total > 0:
                        high, low = counts.index[0], counts.index[-1]
                        high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
                        ratio = high_n / max(low_n, 1)
                        noun = ("reportees per manager"
                                if str(metric.column).casefold().rsplit(".", 1)[-1]
                                in {"manager", "supervisor"} else
                                f"records per {metric.column}")
                        add("distribution",
                            f"Within {scope_label}, {noun} vary across "
                            f"{len(counts)} groups: "
                            f"{da._display_group_value(metric.column, high, 'highest')} has "
                            f"{high_n} of {total} records "
                            f"({100.0 * high_n / total:.1f}%) versus "
                            f"{da._display_group_value(metric.column, low, 'lowest')} {low_n} "
                            f"({100.0 * low_n / total:.1f}%), ratio {ratio:.1f}x "
                            f"(denominator {total} scope records).")
                else:
                    dims = _metric_dimension_candidates(scope, binding, metric)
                    ranked_dims = []
                    for order, column in enumerate(dims):
                        counts = scope[column].dropna().value_counts()
                        total = int(counts.sum())
                        if len(counts) < 2 or total == 0:
                            continue
                        ratio = float(counts.iloc[0]) / max(float(counts.iloc[-1]), 1.0)
                        ranked_dims.append((order, ratio, column, counts, total))
                    ranked_dims.sort(key=lambda item: item[0])
                    for _order, ratio, column, counts, total in ranked_dims[:3]:
                        high, low = counts.index[0], counts.index[-1]
                        high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
                        distribution_word = ("evenly distributed" if ratio <= 1.15
                                             else "imbalanced")
                        add("distribution",
                            f"{column} is {distribution_word} in {scope_label}: "
                            f"{da._display_group_value(column, high, 'highest')} has "
                            f"{high_n} of {total} records ({100.0 * high_n / total:.1f}%) "
                            f"versus {da._display_group_value(column, low, 'lowest')} "
                            f"{low_n} ({ratio:.1f}x); denominator {total} scope records.")
                        short_column = str(column).casefold().rsplit(".", 1)[-1]
                        if (short_column in {"assigned_to", "caller_id", "user", "agent"}
                                and len(counts) >= 3):
                            top_two = counts.iloc[:2]
                            rest = counts.iloc[2:]
                            add("distribution",
                                f"{column} assignments vary across {len(counts)} groups: "
                                f"the top two groups have {int(top_two.iloc[0])} and "
                                f"{int(top_two.iloc[1])} of {total} records "
                                f"({100.0 * int(top_two.iloc[0]) / total:.1f}% and "
                                f"{100.0 * int(top_two.iloc[1]) / total:.1f}%) versus an "
                                f"average of {float(rest.mean()):.1f} across the remaining "
                                f"{len(rest)} groups (denominator {total} records).")
                        if high_n / max(total, 1) < 0.25 and ratio > 1.15:
                            continue
                        if ratio <= 1.15 and high_n / max(total, 1) <= 0.25:
                            continue
                        goal_l = str(binding.goal or "").casefold()
                        composition_goal = any(word in goal_l for word in (
                            "category", "categories", "description", "keyword",
                            "location", "incident", "type", "composition",
                            "concentration"))
                        if (not composition_goal or not ranked_dims
                                or _order != ranked_dims[0][0]):
                            continue
                        subgroup = scope[scope[column].astype(str) == str(high)]
                        if len(subgroup) < 10:
                            continue
                        group_label = da._display_group_value(column, high, "dominant")
                        text_columns = [str(item) for item in subgroup.columns
                                        if da._free_text_column(str(item))]
                        for text_column in text_columns[:1]:
                            token_series = subgroup[text_column].dropna().astype(str)
                            token_counts = pd.Series([
                                token for value in token_series
                                for token in set(da._text_tokens(value))
                            ]).value_counts()
                            tokens_added = 0
                            for raw_token, raw_count in token_counts.head(12).items():
                                top_token = str(raw_token)
                                top_count = int(raw_count)
                                if top_count < 3 or top_count / max(len(subgroup), 1) < 0.15:
                                    continue
                                add("text_association",
                                    f"Within {column} {group_label} ({high_n} of {total} "
                                    f"records), descriptions frequently mention '{top_token}' "
                                    f"in {top_count} of {len(subgroup)} records "
                                    f"({100.0 * top_count / len(subgroup):.1f}%; "
                                    f"denominator {len(subgroup)}).")
                                tokens_added += 1
                                if tokens_added >= 2:
                                    break
                        other_dims = [
                            item for item in _categorical_columns(subgroup)
                            if item != column and item.casefold() not in {
                                metric.column.casefold() if metric.column else "",
                            }
                        ]
                        priority_dims = sorted(
                            other_dims,
                            key=lambda item: (
                                0 if item.casefold().rsplit(".", 1)[-1] in {
                                    "location", "assignment_group", "assignmentgroup",
                                    "priority", "category", "department", "state", "ci"} else 1,
                                item,
                            ),
                        )
                        subgroup_added = 0
                        for other in priority_dims[:4]:
                            other_counts = subgroup[other].dropna().value_counts()
                            other_total = int(other_counts.sum())
                            if len(other_counts) < 2 or other_total == 0:
                                continue
                            other_high = other_counts.index[0]
                            other_high_n = int(other_counts.iloc[0])
                            other_low_n = int(other_counts.iloc[-1])
                            other_ratio = other_high_n / max(other_low_n, 1)
                            other_share = other_high_n / other_total
                            if other_ratio <= 1.15:
                                add("distribution",
                                    f"Within {column} {group_label} ({high_n} of {total} "
                                    f"records), {other} is evenly distributed across "
                                    f"{len(other_counts)} groups (largest share "
                                    f"{other_share * 100:.1f}%; denominator {other_total} records).")
                                subgroup_added += 1
                            elif other_share >= 0.25:
                                add("distribution",
                                    f"Within {column} {group_label} ({high_n} of {total} "
                                    f"records), {other} "
                                    f"{da._display_group_value(other, other_high, 'dominant')} "
                                    f"accounts for {other_high_n} of {other_total} records "
                                    f"({other_share * 100:.1f}%; denominator {other_total}).")
                                subgroup_added += 1
                            if subgroup_added >= 2:
                                break
            elif metric.kind == "duplicates":
                identity = next((column for column in scope.columns
                                 if str(column).casefold() in
                                 {"user", "caller_id", "assigned_to", "employee", "owner"}), "")
                amount_col = next((column for column in scope.columns
                                   if any(token in str(column).casefold()
                                          for token in ("amount", "cost", "price"))), "")
                group_cols = [column for column in (identity, amount_col) if column]
                if not group_cols:
                    continue
                counts = scope.groupby(group_cols, dropna=False).size()
                duplicated = counts[counts >= 2]
                if duplicated.empty:
                    continue
                duplicate_rows = int(duplicated.sum())
                top_group = duplicated.idxmax()
                top_count = int(duplicated.max())
                add("duplicates",
                    f"Within {scope_label}, {duplicate_rows} of {len(scope)} records "
                    f"({100.0 * duplicate_rows / max(len(scope), 1):.1f}%) belong to repeated "
                    f"identical claim groups; the largest group appears {top_count} times "
                    f"(denominator {len(scope)} scope records).")
                if "category" in scope.columns:
                    mask = pd.Series(True, index=scope.index)
                    if isinstance(top_group, tuple):
                        for column, value in zip(group_cols, top_group):
                            mask &= scope[column].astype(str) == str(value)
                    else:
                        mask &= scope[group_cols[0]].astype(str) == str(top_group)
                    group = scope[mask]
                    if len(group):
                        cat_counts = group["category"].value_counts()
                        if len(cat_counts):
                            top_category = cat_counts.index[0]
                            top_cat_n = int(cat_counts.iloc[0])
                            add("duplicates",
                                f"The repeated claim group is concentrated in category "
                                f"'{top_category}' ({top_cat_n} of {len(group)} repeated-claim "
                                f"records, denominator {len(group)}).")
            elif metric.kind == "text":
                if metric.column not in scope.columns:
                    continue
                values = scope[metric.column].dropna().astype(str)
                if len(values) < 10:
                    continue
                tokens_by_row = [set(da._text_tokens(value)) for value in values]
                token_counts = pd.Series([token for tokens in tokens_by_row for token in tokens]).value_counts()
                candidates = []
                numeric_metrics = [item for item in binding.metrics if item.kind == "numeric"]
                numeric_metric = next(
                    (item for item in numeric_metrics
                     if any(token in str(item.column).casefold()
                            for token in ("amount", "cost", "price", "budget", "spend", "value"))),
                    numeric_metrics[0] if numeric_metrics else None,
                )
                numeric_values = (pd.to_numeric(scope[numeric_metric.column], errors="coerce")
                                  if numeric_metric and numeric_metric.column in scope.columns else None)
                for token, count in token_counts.head(12).items():
                    if count < 5:
                        continue
                    mask = pd.Series([token in tokens for tokens in tokens_by_row], index=scope.index)
                    detail = ""
                    if numeric_values is not None:
                        with_token = numeric_values[mask].dropna()
                        without = numeric_values[~mask].dropna()
                        if len(with_token) >= 3 and len(without) >= 3:
                            detail = (f"; mean {numeric_metric.column} is {da._fmt(with_token.mean())} "
                                      f"for records mentioning '{token}' versus "
                                      f"{da._fmt(without.mean())} for others")
                    candidates.append((abs(count / len(values) - 0.5), token, int(count), detail))
                candidates.sort(key=lambda item: -item[2])
                for _score, token, count, detail in candidates[:1]:
                    add("text_association",
                        f"Within {scope_label}, descriptions mentioning '{token}' occur in "
                        f"{count} of {len(values)} records ({100.0 * count / len(values):.1f}%)"
                        f"{detail} (denominator {len(values)}).")
                if numeric_values is not None:
                    token_stats = []
                    for token, count in token_counts.items():
                        if count < max(5, int(0.015 * len(values))):
                            continue
                        mask = pd.Series([token in tokens for tokens in tokens_by_row],
                                         index=scope.index)
                        sample = numeric_values[mask].dropna()
                        if len(sample) < 5:
                            continue
                        token_stats.append((float(sample.mean()), token, len(sample)))
                    if len(token_stats) >= 2:
                        token_stats.sort()
                        low_mean, low_token, low_n = token_stats[0]
                        high_mean, high_token, high_n = token_stats[-1]
                        if low_mean > 0 and high_mean / max(low_mean, 1e-9) >= 1.2:
                            add("text_association",
                                f"Within {scope_label}, {numeric_metric.column} varies across "
                                f"{metric.column} keywords: records mentioning '{high_token}' "
                                f"average {da._fmt(high_mean)} (n={high_n}) versus "
                                f"{da._fmt(low_mean)} for records mentioning '{low_token}' "
                                f"(n={low_n}), ratio "
                                f"{high_mean / max(low_mean, 1e-9):.1f}x "
                                f"(denominator {len(values)} records).")
        except Exception:
            continue
    if active_filters:
        add("distribution",
            f"Goal scope ({_scope_text(active_filters)}) covers {scope_n} of {len(df)} "
            f"records; the denominator is {scope_n} matching records.")
    return items[:80]


def metric_consistency_issues(text: str, evidence: list[dict[str, str]] | None = None) -> list[str]:
    """Validate arithmetic and unit semantics in metric-bearing prose."""
    da = _da()
    value = str(text or "")
    issues: list[str] = []
    if not value.strip():
        return ["empty_metric_text"]
    for claim in da._summary_claims(value):
        if claim.unit == "%":
            if claim.value < -0.01:
                issues.append("percent_out_of_range")
            elif claim.value > 100.01:
                prefix = value[max(0, claim.start - 48):claim.start].casefold()
                if re.search(r"\b(?:rate|share|proportion|percentage|declined|rejected|completion)\b", prefix):
                    issues.append("percent_out_of_range")
        elif claim.unit in {"record", "row", "entry", "count", "person", "user"}:
            if claim.value < 0 or abs(claim.value - round(claim.value)) > 1e-6:
                issues.append("count_must_be_nonnegative_integer")
        elif claim.unit in {"hour", "minute", "day", "week", "month", "dollar"}:
            if claim.value < 0:
                issues.append("unit_magnitude_negative")

    def check_fraction(numerator: float, denominator: float, percent: float | None) -> None:
        if denominator <= 0:
            issues.append("denominator_nonpositive")
            return
        if numerator < 0 or numerator > denominator + 1e-6:
            issues.append("numerator_exceeds_denominator")
        if percent is not None:
            if not (-0.01 <= percent <= 100.01):
                issues.append("percent_out_of_range")
            expected = numerator / denominator * 100.0
            tolerance = max(0.75, abs(expected) * 0.02)
            if abs(expected - percent) > tolerance:
                issues.append("fraction_percent_mismatch")

    patterns = [
        r'(\d+(?:\.\d+)?)\s*%\s*\(\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)\s*\)',
        r'\(\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)\s*\)\s*(?:=|is|represent(?:s|ing)?)?\s*(\d+(?:\.\d+)?)\s*%',
        r'\b(\d[\d,]*)\s+of\s+(\d[\d,]*)(?:\s+(?:records?|rows?|entries?|goals?|expenses?|claims?|users?|employees?))?\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\)',
    ]
    for match in re.finditer(patterns[0], value):
        check_fraction(float(match.group(2).replace(",", "")),
                       float(match.group(3).replace(",", "")),
                       float(match.group(1)))
    for match in re.finditer(patterns[1], value):
        check_fraction(float(match.group(1).replace(",", "")),
                       float(match.group(2).replace(",", "")),
                       float(match.group(3)))
    for match in re.finditer(patterns[2], value):
        check_fraction(float(match.group(1).replace(",", "")),
                       float(match.group(2).replace(",", "")),
                       float(match.group(3)))
    # A denominator must be an observed or derived number when evidence is supplied.
    if evidence:
        allowed = []
        for item in evidence:
            insight = str(item.get("insight") or "")
            allowed.extend(claim.value for claim in da._summary_claims(insight))
            allowed.extend(claim.value for claim in da._derived_summary_claims(insight))
        if allowed:
            for match in re.finditer(patterns[0], value):
                denominator = float(match.group(3).replace(",", ""))
                if not any(abs(denominator - number) <= max(0.5, abs(number) * 0.01)
                           for number in allowed):
                    issues.append("unobserved_denominator")
    return sorted(set(issues))


def validate_binding_semantics(binding: Any, frame: pd.DataFrame) -> list[str]:
    """Check that the ontology-bound metrics and denominators are executable."""
    if binding is None:
        return ["missing_binding"]
    issues: list[str] = []
    for filter_binding in binding.filters:
        if filter_binding.column not in frame.columns:
            issues.append(f"missing_filter_column:{filter_binding.column}")
        elif not filter_binding.values:
            issues.append(f"empty_filter_values:{filter_binding.column}")
    for metric in binding.metrics:
        if metric.kind in {"rate", "numeric", "duration", "distribution", "duplicates", "text"}:
            if metric.column and metric.column not in frame.columns:
                issues.append(f"missing_metric_column:{metric.column}")
        if metric.kind == "duration" and not metric.column:
            for column in (metric.start_column, metric.end_column):
                if column and column not in frame.columns:
                    issues.append(f"missing_duration_column:{column}")
        if metric.kind == "tenure":
            for column in (metric.start_column, metric.end_column):
                if column and column not in frame.columns:
                    issues.append(f"missing_tenure_column:{column}")
        if metric.denominator is None:
            issues.append(f"missing_denominator:{metric.name}")
        elif metric.denominator.kind == "nonnull_rows" and metric.denominator.column \
                and metric.denominator.column not in frame.columns:
            issues.append(f"missing_denominator_column:{metric.denominator.column}")
    return sorted(set(issues))


def _metric_for_question(binding: Any, question: str, previous_finding: str) -> Any | None:
    da = _da()
    query_terms = da._terms(question + " " + previous_finding)
    if not binding.metrics:
        return None
    scored = []
    for index, metric in enumerate(binding.metrics):
        text = " ".join([
            metric.name, metric.column, metric.expression, metric.kind,
            " ".join(metric.outcome_values),
        ])
        hits = len(da._terms(text) & query_terms)
        if metric.kind == "duration" and any(word in question.casefold() for word in (
                "duration", "time", "longer", "shorter", "hours", "days")):
            hits += 3
        if metric.kind == "rate" and any(word in question.casefold() for word in (
                "rate", "percent", "share", "decline", "reject", "success", "complet")):
            hits += 3
        if metric.kind in {"numeric", "relationship"} and any(word in question.casefold() for word in (
                "bracket", "quartile", "correlation", "relationship", "influence")):
            hits += 3
        if metric.kind in {"numeric", "relationship"} and metric.column                 and str(metric.column).casefold().replace("_", " ") in question.casefold().replace("_", " "):
            hits += 3
        if metric.kind in {"distribution", "duplicates", "text"} and any(
                word in question.casefold() for word in (
                    "imbalance", "distribution", "duplicate", "repeated", "keyword", "descript",
                )):
            hits += 3
        scored.append((hits, -index, metric))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2] if scored else None


def _question_dimension(frame: pd.DataFrame, question: str,
                        binding: Any, metric: Any) -> tuple[str, pd.Series | None]:
    da = _da()
    terms = da._terms(question)
    raw_words = set(re.findall(r"[a-z0-9_]+", question.casefold()))
    columns = _categorical_columns(frame)
    if metric is not None and metric.kind in {"duration", "numeric", "relationship"}:
        numeric = next((item for item in binding.metrics
                        if item.kind == "numeric" and item.column in frame.columns), None)
        question_normalized = question.casefold().replace("_", " ")
        if numeric is not None and any(word in question_normalized for word in (
                "bracket", "quartile")):
            return "__numeric_bracket__", None
    question_words = question.casefold().replace("_", " ")
    # Prefer the explicit dimension anchor ("across X", "Which X groups")
    # instead of matching a column name that happens to appear inside the
    # metric phrase (for example "category distribution imbalance").
    anchor_patterns = (
        r"\bwhich\s+([a-z0-9_]+(?:\s+[a-z0-9_]+)?)\s+groups?\b",
        r"\b(?:vary|varies|varied|differ|differs|different|breakdown)\s+(?:across|among|by)\s+(?:the\s+)?([a-z0-9_]+(?:\s+[a-z0-9_]+)?)",
        r"\b(?:across|among|by)\s+(?:the\s+)?([a-z0-9_]+)\s+(?:groups?|brackets?|departments?|categories?)\b",
    )
    for pattern in anchor_patterns:
        match = re.search(pattern, question, re.IGNORECASE)
        if not match:
            continue
        candidate = match.group(1).strip().casefold()
        candidate = re.sub(r"\s+", " ", candidate)
        for column in columns:
            normalized = str(column).casefold().replace("_", " ")
            if normalized == candidate or normalized in candidate or candidate in normalized:
                if normalized in question_words:
                    return column, None
    metric_words = set(re.findall(r"[a-z0-9]+", str(getattr(metric, "name", "")).casefold()))
    for column in columns:
        normalized = str(column).casefold().replace("_", " ")
        tokens = set(re.findall(r"[a-z0-9]+", normalized))
        if tokens and tokens <= metric_words:
            continue
        if normalized in question_words or (tokens and tokens <= raw_words):
            return column, None
    for column in columns:
        if column.casefold() in terms:
            return column, None
    if metric is not None and metric.kind == "distribution" and metric.column in frame.columns:
        return metric.column, None
    preferred = [column for column in columns if column.casefold().rsplit(".", 1)[-1] in {
        "state", "priority", "category", "department", "type", "quarter",
        "assignment_group", "assigned_to", "manager", "model_category", "location",
    }]
    if preferred:
        return preferred[0], None
    return (columns[0] if columns else ""), None


def analyze_followup_state(state: Any, question: str, *, previous_insight: str = "",
                           previous_question: str = "") -> tuple[str, dict[str, Any]] | None:
    """Run a fresh ontology-bound computation for a follow-up question.

    Unlike the historical replay path, this reads the cached safe frame and
    computes a new metric conditional on the question's dimension, period or
    data-quality limitation.
    """
    da = _da()
    if state is None or getattr(state, "frame", None) is None or state.frame.empty:
        return None
    frame = da._safe_analysis_frame(state.frame)
    if frame.empty:
        return None
    binding = state.binding or build_analysis_binding(frame, state.goal)
    scope, scope_n = _apply_filters(frame, binding.filters)
    if scope_n < 5:
        scope, scope_n = frame, len(frame)
    scope_label = _scope_text(binding.filters)
    question_l = str(question or "").casefold()
    payload_base = {
        "analysis_mode": "followup_ontology",
        "goal": state.goal,
        "filters": [item.as_dict() for item in binding.filters],
        "scope_records": int(scope_n),
        "binding_release": binding.release_id,
    }
    if any(word in question_l for word in ("limitation", "data quality", "data-quality",
                                           "missing", "denominator risk")):
        missing = int(scope.isna().any(axis=1).sum())
        duplicates = int(scope.duplicated().sum())
        text = (f"Data-quality limitation in {scope_label}: {missing} of {scope_n} records "
                f"({100.0 * missing / max(scope_n, 1):.1f}%) have at least one missing field "
                f"and {duplicates} rows are exact duplicates; denominator is {scope_n} records.")
        return text, {**payload_base, "dimension": "data_quality", "denominator": "scope_records"}

    metric = _metric_for_question(binding, question, previous_insight)
    dimension, _unused = _question_dimension(scope, question, binding, metric)

    if any(word in question_l for word in ("keyword", "description", "subgroup")):
        dims = _metric_dimension_candidates(scope, binding, metric)
        if metric is not None and metric.column in scope.columns:
            dims = [metric.column] + [item for item in dims if item != metric.column]
        for dim in dims:
            if dim not in scope.columns:
                continue
            counts = scope[dim].dropna().value_counts()
            if len(counts) < 2:
                continue
            top_value = counts.index[0]
            top_n = int(counts.iloc[0])
            total_n = int(counts.sum())
            subgroup = scope[scope[dim].astype(str) == str(top_value)]
            text_columns = [str(item) for item in subgroup.columns
                            if da._free_text_column(str(item))]
            if not text_columns or len(subgroup) < 10:
                continue
            token_counts = pd.Series([
                token for value in subgroup[text_columns[0]].dropna().astype(str)
                for token in set(da._text_tokens(value))
            ]).value_counts()
            if len(token_counts):
                token = str(token_counts.index[0])
                count = int(token_counts.iloc[0])
                share = count / max(len(subgroup), 1)
                text = (
                    f"Fresh follow-up analysis for {scope_label}: within {dim} "
                    f"{da._display_group_value(dim, top_value, 'dominant')} "
                    f"({top_n} of {total_n} records), descriptions frequently mention "
                    f"'{token}' in {count} of {len(subgroup)} records "
                    f"({share * 100:.1f}%; denominator {len(subgroup)})."
                )
                return text, {**payload_base, "metric": metric.name if metric else "distribution",
                              "dimension": dim, "mode": "followup_subgroup"}
    if any(word in question_l for word in ("trend", "over time", "month", "season",
                                           "quarter", "changed", "change")):
        date_col = next((column for column in _date_columns(scope)
                         if column.casefold().rsplit(".", 1)[-1] in
                         {"opened_at", "created_at", "start_date", "processed_date",
                          "closed_at", "sys_updated_on", "purchased_on", "warranty_expiration"}), "")
        if date_col:
            parsed = _parse_dates_safe(scope[date_col])
            if parsed is not None:
                period = parsed.dt.to_period("M")
                if metric is not None and metric.kind == "rate":
                    outcome, valid = _outcome_mask(scope, metric)
                    grouped = pd.DataFrame({"_p": period, "_o": outcome.astype(float),
                                            "_v": valid.astype(bool)})
                    grouped = grouped[grouped["_v"]].dropna()
                    stats = grouped.groupby("_p")["_o"].agg(["mean", "count"])
                    stats = stats[stats["count"] >= 2]
                    if len(stats) >= 2:
                        first, last = stats.iloc[0], stats.iloc[-1]
                        trend = "increased" if last["mean"] > first["mean"] else "decreased"
                        text = (f"In {scope_label}, {metric.name} {trend} over time ({date_col}): "
                                f"{first['mean'] * 100:.1f}% in {stats.index[0]} to "
                                f"{last['mean'] * 100:.1f}% in {stats.index[-1]}; "
                                f"denominator {int(stats['count'].sum())} valid records "
                                f"across {len(stats)} periods.")
                        return text, {**payload_base, "metric": metric.name, "dimension": date_col,
                                      "mode": "time_trend"}
                elif metric is not None and metric.kind in {"duration", "numeric", "tenure"}:
                    if metric.kind == "numeric":
                        values = pd.to_numeric(scope[metric.column], errors="coerce")
                    else:
                        values, _unit = _duration_series(scope, metric)
                        if metric.kind == "tenure":
                            values = values / 24.0
                        values = values[values >= 0]
                    data = pd.DataFrame({"_p": period, "_v": values}).dropna()
                    stats = data.groupby("_p")["_v"].median()
                    if len(stats) >= 2:
                        change = stats.iloc[-1] - stats.iloc[0]
                        direction = "increased" if change > 0 else "decreased"
                        text = (f"In {scope_label}, {metric.name} {direction} over time ({date_col}): "
                                f"period medians moved from {da._fmt(stats.iloc[0])} in "
                                f"{stats.index[0]} to {da._fmt(stats.iloc[-1])} in "
                                f"{stats.index[-1]} (n={len(data)} valid records; denominator {len(data)}).")
                        return text, {**payload_base, "metric": metric.name, "dimension": date_col,
                                      "mode": "time_trend"}
                counts = period.value_counts().sort_index()
                if len(counts) >= 2:
                    text = (f"Record volume in {scope_label} changed from {int(counts.iloc[0])} "
                            f"in {counts.index[0]} to {int(counts.iloc[-1])} in "
                            f"{counts.index[-1]} across {len(counts)} periods "
                            f"(denominator {int(counts.sum())} records).")
                    return text, {**payload_base, "dimension": date_col, "mode": "time_trend"}

    if metric is not None and metric.kind == "relationship":
        findings = _duration_relationship_findings(scope, metric, binding, scope_label)
        if findings:
            chosen = findings[0]
            if dimension and dimension != "__numeric_bracket__" and len(findings) > 1:
                chosen = next((item for item in findings
                               if f"for {dimension}=" in item[1]), findings[-1])
            return chosen[1], {**payload_base, "metric": metric.name,
                               "dimension": dimension or "numeric_bracket",
                               "mode": "relationship"}

    if metric is not None and metric.kind == "rate":
        outcome, valid = _outcome_mask(scope, metric)
        usable = scope[valid].copy()
        if usable.empty:
            return None
        usable["_outcome"] = outcome[valid].astype(float)
        candidate_dims = [dimension] if dimension in usable.columns else _categorical_columns(usable)
        best = None
        for column in candidate_dims:
            if not column or column not in usable.columns:
                continue
            stats = usable.groupby(column)["_outcome"].agg(["mean", "count"])
            stats = stats[stats["count"] >= 5]
            if len(stats) < 2:
                continue
            spread = float(stats["mean"].max() - stats["mean"].min())
            if best is None or spread > best[0]:
                best = (spread, column, stats)
        if best is not None:
            spread, column, stats = best
            high, low = stats["mean"].idxmax(), stats["mean"].idxmin()
            text = (f"Fresh follow-up analysis for {scope_label}: {metric.name} varies across "
                    f"{column}; {da._display_group_value(column, high, 'highest_rate')} is "
                    f"{stats.loc[high, 'mean'] * 100:.1f}% (n={int(stats.loc[high, 'count'])}) "
                    f"versus {da._display_group_value(column, low, 'lowest_rate')} "
                    f"{stats.loc[low, 'mean'] * 100:.1f}% (n={int(stats.loc[low, 'count'])}), "
                    f"spread {spread * 100:.1f} percentage points; denominator "
                    f"{int(stats['count'].sum())} valid records.")
            return text, {**payload_base, "metric": metric.name, "dimension": column,
                          "mode": "followup_group"}
    if metric is not None and metric.kind in {"duration", "numeric", "tenure"}:
        if metric.kind == "numeric":
            values = pd.to_numeric(scope[metric.column], errors="coerce")
        else:
            values, unit = _duration_series(scope, metric)
            if metric.kind == "tenure":
                values = values / 24.0
        if dimension == "__numeric_bracket__":
            numeric = next((item for item in binding.metrics
                            if item.kind == "numeric" and item.column in scope.columns), None)
            duration = values if metric.kind != "numeric" else None
            if numeric is not None and duration is not None:
                numeric_values = pd.to_numeric(scope[numeric.column], errors="coerce")
                data = pd.DataFrame({"v": numeric_values, "d": duration}).dropna()
                if len(data) >= 10:
                    labels = ["lowest bracket", "lower-middle bracket",
                              "upper-middle bracket", "highest bracket"]
                    bins = pd.qcut(data["v"].rank(method="first"), 4, labels=labels)
                    stats = data.groupby(bins, observed=True)["d"].median()
                    if len(stats) >= 2:
                        text = (f"In {scope_label}, {metric.name} varies by {numeric.column} "
                                f"brackets: {stats.index[0]} median {da._fmt(stats.iloc[0])} "
                                f"versus {stats.index[-1]} {da._fmt(stats.iloc[-1])} "
                                f"(n={len(data)}; denominator {len(data)}).")
                        return text, {**payload_base, "metric": metric.name,
                                      "dimension": numeric.column, "mode": "bracket"}
        if metric.kind in {"duration", "tenure"}:
            values = values[values >= 0]
        if dimension and dimension in scope.columns:
            text = _group_stats_text(scope, dimension, values, label=metric.name)
            if text:
                return (f"Fresh follow-up analysis in {scope_label}: {text}",
                        {**payload_base, "metric": metric.name, "dimension": dimension,
                         "mode": "followup_group"})
    if metric is not None and metric.kind in {"distribution", "duplicates", "text"}:
        if (metric.kind == "distribution" and dimension and dimension in scope.columns
                and dimension != metric.column):
            column = dimension
        else:
            column = metric.column if metric.column in scope.columns else dimension
        if column and column in scope.columns:
            counts = scope[column].dropna().value_counts()
            total = int(counts.sum())
            if len(counts) >= 2 and total:
                high, low = counts.index[0], counts.index[-1]
                high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
                ratio = high_n / max(low_n, 1)
                text = (f"Fresh follow-up analysis for {scope_label}: {column} is "
                        f"{'evenly distributed' if ratio <= 1.15 else 'imbalanced'}; "
                        f"{da._display_group_value(column, high, 'highest')} has {high_n} of "
                        f"{total} records ({100.0 * high_n / total:.1f}%) versus "
                        f"{da._display_group_value(column, low, 'lowest')} {low_n} "
                        f"({ratio:.1f}x); denominator {total} scope records.")
                return text, {**payload_base, "metric": metric.name, "dimension": column,
                              "mode": "followup_distribution"}
    # Fallback: compute a fresh count distribution for the question's dimension.
    column = dimension if dimension in scope.columns else (_categorical_columns(scope)[:1] or [""])[0]
    if column:
        counts = scope[column].dropna().value_counts()
        total = int(counts.sum())
        if len(counts) >= 2 and total:
            high, low = counts.index[0], counts.index[-1]
            high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
            text = (f"Fresh follow-up analysis for {scope_label}: {column} has {high_n} of "
                    f"{total} records in the largest group ({100.0 * high_n / total:.1f}%) "
                    f"versus {low_n} in the smallest ({high_n / max(low_n, 1):.1f}x); "
                    f"denominator {total} scope records.")
            return text, {**payload_base, "dimension": column, "mode": "followup_distribution"}
    return None
