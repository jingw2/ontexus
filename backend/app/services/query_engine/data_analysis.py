"""Deterministic tabular analysis for the InsightBench-style fast path.

The analyzer reads rows that were already published into entity_instances for
one entity, computes goal-aware quantitative findings with pandas, and ranks
them without any model call. Stages of the benchmark interaction replay the
computed findings; optional prose synthesis happens in the fast-path solver.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import weakref
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.services.query_engine.insight_binding import (
    analyze_followup_state,
    build_analysis_binding,
    generate_goal_bound_findings,
    goal_schema_limitations,
    metric_consistency_issues,
    validate_binding_semantics,
)

GOAL_SYNONYMS = {
    "rejection": ["declined", "reject", "rejected"], "rejections": ["declined", "reject", "rejected"],
    "reject": ["declined"], "delays": ["duration", "hours", "processing"],
    "delay": ["duration", "hours", "processing"], "processing": ["duration", "hours", "days"],
    "trends": ["trend", "increase", "decrease", "growth"], "increasing": ["increase", "trend", "growth"],
    "imbalance": ["imbalanced", "disparity", "gap", "concentrated", "share"],
    "discrepancy": ["imbalanced", "gap", "difference", "ratio"],
    "distribution": ["distribution", "share", "counts"], "assigned": ["assigned_to", "assignment_group", "load", "count"],
    "workload": ["load", "count", "assigned_to"], "caller": ["caller_id"], "callers": ["caller_id"],
    "incidents": ["incident"], "expenses": ["expense", "amount"], "expense": ["expense", "amount"],
    "amount": ["amount"], "high": ["high-value", "top", "p90"],
    "assignments": ["assigned_to", "assignment_group", "assigned"], "assignment": ["assigned_to", "assignment_group"],
    "agents": ["assigned_to", "assignment_group"], "agent": ["assigned_to", "assignment_group"],
    "leave": ["schedule", "availability", "absence"], "leaves": ["schedule", "availability", "absence"],
    "warranty": ["warranty_expiration", "purchased_on", "warranty_period"],
    "repeated": ["duplicate", "duplicated", "identical", "repetition"],
    "duplicates": ["duplicate", "repeated", "identical"], "duplicate": ["repeated", "identical"],
    "managerial": ["manager", "reportee", "responsibility"], "responsibilities": ["manager", "reportee"],
    "reportees": ["manager", "subordinate"],
    "categorical": ["category"], "categories": ["category"],
    "departmental": ["department"], "departments": ["department"],
}
DISTRIBUTION_GOAL_TERMS = frozenset({
    "distribution", "distributions", "imbalance", "imbalances", "imbalanced",
    "disparity", "disparities",
})

FAMILY_PRIOR = {
    "rate": 5, "trend_group": 5, "duration_group": 5, "correlation": 4,
    "duration_correlation": 6, "duration_uniform": 5, "uniformity": 4,
    "entity_mix": 8, "text_association": 8, "text_keywords": 4, "high_value_duration": 7,
    "distribution": 3, "numeric_group": 3, "group_trend": 3,
    "numeric_corr": 2, "duration_value": 3, "numeric_uniform": 2,
    "top_entity": 2, "duration": 2, "trend": 0, "time": 0,
    "cross_tab": 3, "rare_category": 2, "missing_pattern": 1, "concentration": 2,
    "cardinality": 1, "duplicates": 4,
    "overview": -5, "missing": -4, "numeric": 1,
}
FAMILY_CAP = {"trend": 1, "time": 1, "trend_group": 4, "distribution": 3,
              "rate": 3, "duration_group": 3, "group_trend": 2, "uniformity": 2,
              "correlation": 2, "duration_correlation": 2, "entity_mix": 4,
              "cross_tab": 3, "rare_category": 3, "missing_pattern": 3,
              "concentration": 3, "cardinality": 3, "duplicates": 3,
              "text_association": 3}

_GENERIC_MATCH_WORDS = {"high", "low"}
STOP_WORDS = {"the", "and", "for", "with", "that", "this", "from", "into", "their", "have", "been",
              "about", "across", "ensure", "identify", "analyze", "address", "focusing", "particularly",
              "versus", "versu", "hour", "hours", "record", "records", "month", "months",
              "median", "mean", "value", "values"}
TEXT_STOP = {"the", "and", "for", "with", "that", "this", "from", "into", "your", "have", "has",
             "are", "was", "were", "will", "can", "not", "but", "all", "any", "one", "new",
             "issue", "issues", "problem", "error", "request", "please", "user", "users",
             "need", "needs", "due", "using", "about", "after", "before", "when", "there", "their"}

_TEXT_PII_PATTERNS = (
    r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b",
    r"(?i)\b(?:https?://|www\.)\S+",
    r"(?<!\w)(?:\+?\d[\d\s().-]{6,}\d)(?!\w)",
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
)


def _fmt(value: Any) -> str:
    try:
        number = float(value)
    except Exception:
        return str(value)
    if not np.isfinite(number):
        return str(value)
    if abs(number) >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if abs(number) >= 10_000:
        return f"{number:,.0f}"
    if abs(number) >= 100:
        return f"{number:.0f}"
    if abs(number) >= 10:
        return f"{number:.1f}"
    return f"{number:.2f}"


def _sensitive_column(name: str) -> bool:
    """Identify direct identifiers or contact fields that are never labels."""
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return bool(re.search(
        r"(?:^|_)(?:email|phone|mobile|ssn|social_security|password|token|secret|"
        r"user_id|customer_id|employee_id|account_id|person_id|"
        r"address|postal_code|zip_code)(?:$|_)", low
    ))


def _analysis_excluded_column(name: str) -> bool:
    """Drop raw record identifiers and contact fields, keep group dimensions.

    Columns such as ``caller_id``, ``assigned_to``, or ``closed_by`` are
    operational group labels that authorized analyses are asked to compare.
    The unrestricted-read gate and typed output still govern their exposure;
    removing them silently made whole classes of operational questions
    unanswerable.
    """
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    tokens = set(low.split("_"))
    return (_sensitive_column(name)
            or low in {"id", "name", "source_id", "username"}
            or low.endswith("_name")
            or bool(tokens & {"email", "phone", "address"}))


def _sensitive_group_column(name: str) -> bool:
    """Return whether a grouping column's values are direct person labels.

    These columns remain available for aggregate comparisons, but their raw
    values must never be copied into a finding or prompt.  A column name is
    retained as a semantic dimension so a caller can still see what was
    compared.
    """
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    direct = {
        "user", "username", "caller", "caller_id", "assigned_to", "employee",
        "employee_id", "owner", "manager", "closed_by", "sys_updated_by",
        "approver", "reviewer", "assignee",
    }
    prefixes = (
        "user_", "caller_", "assigned_to_", "employee_", "owner_", "manager_",
        "approver_", "reviewer_", "assignee_",
    )
    return low in direct or low.startswith(prefixes) or low.endswith("_by")


def _free_text_column(name: str) -> bool:
    """Identify prose fields that must not become categorical dimensions."""
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return low in {
        "description", "short_description", "summary", "title", "message", "text",
        "notes", "note", "comment", "comments", "details",
    } or low.endswith(("_description", "_summary", "_message", "_text", "_notes", "_comments"))


def _schedule_column(name: str) -> bool:
    low = str(name).casefold().rsplit(".", 1)[-1]
    return "schedule" in low or low in {"leave", "leaves", "pto", "availability"}


def _identifier_column(name: str) -> bool:
    """Drop high-cardinality record identifiers from group dimensions."""
    if _sensitive_group_column(name):
        return False
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return (low in {"number", "asset_tag", "serial_number", "serial", "sys_id",
                    "goal_id", "display_name", "tag", "sku"}
            or low.endswith(("_id", "_tag", "_number")))


def _text_tokens(value: Any) -> list[str]:
    """Extract non-PII issue terms from prose without retaining raw values."""
    scrubbed = str(value)
    for pattern in _TEXT_PII_PATTERNS:
        scrubbed = re.sub(pattern, " ", scrubbed)
    # Alphabetic words keep device concepts such as "Printer546" -> "printer"
    # while digit-only identifiers and scrubbed PII never enter the terms.
    tokens = re.findall(r"[a-z]{3,}", scrubbed.casefold())
    return [token for token in tokens if token not in TEXT_STOP]


def _duration_endpoint(name: str) -> str | None:
    """Classify only explicit workflow start/end timestamps for durations."""
    raw = str(name).casefold().rsplit(".", 1)[-1]
    low = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    end_markers = (
        "closed", "resolved", "processed", "completed", "finished", "ended",
        "end_date", "expiration", "expiry", "due_date", "completed_at",
    )
    start_markers = (
        "opened", "created", "started", "submitted", "received", "requested", "began",
        "start_date", "purchased", "purchase_date", "opened_at",
    )
    if any(marker in low for marker in end_markers):
        return "end"
    if any(marker in low for marker in start_markers):
        return "start"
    return None


def _display_group_value(column: str, value: Any, role: str | None = None) -> str:
    """Render a group label without exposing a person or account value.

    ``role`` describes the comparison position, so redaction does not turn a
    high-versus-low statement into two identical labels.
    """
    if _sensitive_group_column(column):
        labels = {
            "highest": "the highest-volume group",
            "lowest": "the lowest-volume group",
            "dominant": "the dominant group",
            "highest_rate": "the highest-rate group",
            "lowest_rate": "the lowest-rate group",
            "higher_mean": "the higher-mean group",
            "lower_mean": "the lower-mean group",
            "highest_total": "the highest-total group",
            "longest": "the longest-duration group",
            "shortest": "the shortest-duration group",
            "widest_range": "the widest-range group",
            "steepest": "the steepest-trend group",
            "association": "the group with the strongest association",
        }
        return labels.get(role or "", "an operational group")
    return f"'{value}'"


_NUMERIC_COLUMN_TOKENS = (
    "amount", "cost", "price", "value", "budget", "spend", "score", "percent",
    "complete", "target", "hours", "days", "count", "total", "ratio", "rate",
    "estimated", "affected", "satisfaction",
)


def _coerce_numeric_strings(frame: pd.DataFrame) -> pd.DataFrame:
    """Recover numeric dtypes from ontology rows published from CSV text."""
    result = frame.copy()
    for column in result.columns:
        low = str(column).casefold().rsplit(".", 1)[-1]
        if not any(token in low for token in _NUMERIC_COLUMN_TOKENS):
            continue
        series = result[column]
        if (pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series)
                or pd.api.types.is_datetime64_any_dtype(series)):
            continue
        nonnull = series.notna()
        if not int(nonnull.sum()):
            continue
        texts = series[nonnull].astype(str)
        if texts.str.match(r"^\s*0[0-9]").any():
            continue
        cleaned = texts.str.replace(",", "", regex=False).str.replace("$", "", regex=False)
        cleaned = cleaned.str.rstrip("%")
        converted_nonnull = pd.to_numeric(cleaned, errors="coerce")
        if int(converted_nonnull.notna().sum()) < max(1, int(0.95 * int(nonnull.sum()))):
            continue
        converted = pd.to_numeric(
            series.astype(str).str.replace(",", "", regex=False)
            .str.replace("$", "", regex=False).str.rstrip("%"),
            errors="coerce",
        )
        result[column] = converted
    return result


def _safe_analysis_frame(frame: pd.DataFrame) -> pd.DataFrame:
    excluded = [column for column in frame.columns if _analysis_excluded_column(column)]
    safe = frame.drop(columns=excluded, errors="ignore")
    return _coerce_numeric_strings(safe)


def _parse_dates(series: pd.Series) -> pd.Series | None:
    nonnull = series.notna()
    if nonnull.sum() < 5:
        return None
    import warnings

    for kwargs in ({"format": "mixed"}, {}):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                parsed = pd.to_datetime(series, errors="coerce", **kwargs)
        except Exception:
            continue
        if parsed.notna().sum() >= max(5, 0.5 * nonnull.sum()):
            return parsed
    return None


class _Findings:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self._seen: set[str] = set()

    def add(self, family: str, text: str) -> None:
        key = re.sub(r"\s+", " ", text.lower()).strip()
        if key in self._seen:
            return
        self._seen.add(key)
        self.items.append((family, text))


def generate_findings(df: pd.DataFrame, goal: str) -> list[tuple[str, str]]:
    findings = _Findings()
    n = len(df)
    cats: list[str] = []
    nums: list[str] = []
    dates: list[str] = []
    df = df.copy()
    for column in df.columns:
        if _schedule_column(str(column)):
            continue
        series = df[column]
        if pd.api.types.is_datetime64_any_dtype(series):
            dates.append(column)
            continue
        if pd.api.types.is_bool_dtype(series):
            # Boolean columns are categorical proportions. Treating them as
            # numeric makes pandas quantile() subtract bool values on some
            # versions and raises before any finding can be produced.
            cats.append(column)
            continue
        # Operational identifiers can be stored as integers.  Treat them as
        # categorical group dimensions (when bounded), never as amounts whose
        # mean/p90/max/total would expose or misinterpret the identifier.
        if _sensitive_group_column(column):
            if 2 <= series.nunique(dropna=True) <= 30:
                cats.append(column)
            continue
        if _free_text_column(column) or _identifier_column(column):
            continue
        if pd.api.types.is_numeric_dtype(series) and series.nunique(dropna=True) > 1:
            nums.append(column)
            continue
        if any(key in column.lower() for key in ("date", "_at", "_on", "time")):
            parsed = _parse_dates(series)
            if parsed is not None and parsed.nunique() >= 5:
                df[column] = parsed
                dates.append(column)
                continue
        if 2 <= series.nunique(dropna=True) <= 30:
            cats.append(column)
    findings.add("overview", f"The dataset contains {n} records and {len(df.columns)} fields.")
    exact_duplicates = int(df.duplicated().sum()) if n else 0
    if exact_duplicates:
        findings.add("duplicates", f"There are {exact_duplicates} fully duplicated rows among {n} records, "
                     "indicating repeated identical records.")
    identity_columns = [column for column in ("user", "caller_id", "assigned_to", "employee", "owner")
                        if column in df.columns]
    amount_columns = [column for column in nums
                      if any(token in column.lower() for token in ("amount", "cost", "price", "value"))]
    for identity in identity_columns[:2]:
        for amount in amount_columns[:2]:
            grouped = df.groupby([identity, amount], dropna=False).size().sort_values(ascending=False)
            if grouped.empty:
                continue
            top_count = int(grouped.iloc[0])
            if top_count < 2 or (n and top_count / n < 0.02):
                continue
            top_key = grouped.index[0]
            identity_value, amount_value = (top_key if isinstance(top_key, tuple)
                                            else (top_key, ""))
            identity_label = _display_group_value(identity, identity_value, "dominant")
            detail = (f"Repeated identical records: {identity} {identity_label} with "
                      f"{amount}={_fmt(amount_value)} appears {top_count} times "
                      f"({100 * top_count / max(n, 1):.1f}% of {n} records), indicating duplicate submissions.")
            findings.add("duplicates", detail)
            break
    for column in df.columns:
        missing = int(df[column].isna().sum())
        if n and missing / n >= 0.1:
            findings.add("missing", f"{column} is missing in {missing} of {n} records ({100 * missing / n:.1f}%).")
    for column in cats:
        counts = df[column].dropna().value_counts()
        total = int(counts.sum())
        if total == 0 or len(counts) < 2:
            continue
        top, low = counts.index[0], counts.index[-1]
        high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
        ratio = high_n / max(low_n, 1)
        if ratio <= 1.15:
            counts_text = ", ".join(f"{int(value)}" for value in counts)
            findings.add("distribution", f"Records are evenly distributed across {column}: "
                         + counts_text
                         + f" (about {total // len(counts)} each; max/min {ratio:.2f}x).")
        else:
            findings.add("distribution", f"{column} is imbalanced: {_display_group_value(column, top, 'highest')} has {high_n} of {total} records "
                         f"({100 * high_n / total:.1f}%), while {_display_group_value(column, low, 'lowest')} has {low_n} ({ratio:.1f}x difference).")
        if len(counts) >= 3:
            values_text = ", ".join(f"{int(value)}" for value in counts)
            findings.add("distribution", f"{column} spans {len(counts)} values: "
                         + values_text + ".")
            shares = counts.astype(float) / max(total, 1)
            concentration = float((shares ** 2).sum())
            findings.add("concentration", f"The category concentration index for {column} is "
                         f"{concentration:.3f}; the largest category represents "
                         f"{shares.iloc[0] * 100:.1f}% of observed values.")
        rare = counts[counts <= max(2, total * 0.05)]
        if len(rare) and len(counts) >= 4:
            findings.add("rare_category", f"{column} has {len(rare)} rare categories, each representing at most "
                         f"{max(2, total * 0.05) / max(total, 1) * 100:.1f}% of {total} records.")
    # Cross-tab concentration is useful for low-dimensional administrative
    # data. It stays aggregate and uses only columns already classified as
    # non-sensitive categories.
    for first_index, first in enumerate(cats[:12]):
        for second in cats[first_index + 1:12]:
            if df[first].nunique(dropna=True) > 20 or df[second].nunique(dropna=True) > 20:
                continue
            pair = df[[first, second]].dropna()
            if len(pair) < 20:
                continue
            table = pd.crosstab(pair[first], pair[second])
            if table.empty:
                continue
            row_index, column_index = table.stack().idxmax()
            top_count = int(table.loc[row_index, column_index])
            share = top_count / max(len(pair), 1)
            if share >= 0.10:
                findings.add("cross_tab", f"The most common {first}/{second} combination accounts for "
                             f"{top_count} of {len(pair)} records ({share * 100:.1f}%).")
            row_totals = table.sum(axis=1)
            concentrated = []
            for row_label, row in table.iterrows():
                total = int(row_totals.loc[row_label])
                if total < 10:
                    continue
                column_label = row.idxmax()
                row_share = float(row.loc[column_label]) / total
                if row_share >= 0.8:
                    concentrated.append((row_label, column_label, int(row.loc[column_label]), total))
            if concentrated:
                label, value, count, total = concentrated[0]
                group_label = _display_group_value(first, label, "dominant")
                value_label = _display_group_value(second, value, "dominant")
                findings.add("cross_tab", f"Within {group_label} of {first}, {second}={value_label} accounts for "
                             f"{count} of {total} records ({count / total * 100:.1f}%), indicating concentration.")
    for column in df.columns:
        missing = int(df[column].isna().sum())
        if 0 < missing < max(1, n * 0.10):
            findings.add("missing_pattern", f"{column} has limited missingness in {missing} of {n} records "
                         f"({missing / max(n, 1) * 100:.1f}%).")
    if n and len(df.columns) and not any(df[column].isna().any() for column in df.columns):
        findings.add("missing_pattern", "No missing values were observed across the analyzed fields.")
    for column in df.columns:
        distinct = int(df[column].nunique(dropna=True))
        if n >= 20 and distinct >= max(20, int(n * 0.5)):
            findings.add("cardinality", f"{column} has high cardinality: {distinct} distinct values across "
                         f"{n} records, so category-level comparisons may be sparse.")
    for outcome in cats:
        values = df[outcome].dropna().unique()
        if len(values) < 2:
            continue
        is_status = any(key in outcome.lower() for key in ("state", "status", "priority", "type", "result", "flag"))
        if not is_status or len(values) > 8:
            continue
        for group in cats:
            if group == outcome:
                continue
            group_counts = df[group].value_counts()
            if len(group_counts) < 2:
                continue
            big = group_counts[group_counts >= 5].index
            if len(big) < 2:
                continue
            subset = df[df[group].isin(big)]
            table = pd.crosstab(subset[group], subset[outcome])
            for value in table.columns:
                totals = table.sum(axis=1)
                rates = (table[value] / totals * 100).sort_values(ascending=False)
                if len(rates) < 2:
                    continue
                hi, hi_v = rates.index[0], float(rates.iloc[0])
                lo, lo_v = rates.index[-1], float(rates.iloc[-1])
                if hi_v - lo_v >= 5.0:
                    outcome_label = _display_group_value(outcome, value, "dominant")
                    findings.add("rate", f"{outcome}={outcome_label} rate varies by {group}: {_display_group_value(group, hi, 'highest_rate')} is {hi_v:.1f}% "
                                 f"({int(table.loc[hi, value])}/{int(totals.loc[hi])}) versus {_display_group_value(group, lo, 'lowest_rate')} at "
                                 f"{lo_v:.1f}% ({int(table.loc[lo, value])}/{int(totals.loc[lo])}).")
        if is_status:
            for group in cats:
                if group == outcome:
                    continue
                table = pd.crosstab(df[group], df[outcome])
                small = table[(table.sum(axis=1) >= 3)]
                if len(small) < 4:
                    continue
                volumes = small.sum(axis=1).astype(float)
                for value in small.columns:
                    if small[value].sum() < 3:
                        continue
                    rates = small[value].astype(float) / volumes
                    if volumes.std() == 0 or rates.std() == 0:
                        continue
                    corr = float(np.corrcoef(volumes, rates)[0, 1])
                    outcome_label = _display_group_value(outcome, value, "dominant")
                    if abs(corr) < 0.25:
                        findings.add("correlation", f"Across {len(small)} {group} groups there is no clear correlation "
                                     f"between {group} volume and the {outcome}={outcome_label} rate (r={corr:.2f}).")
                    else:
                        direction = "positive" if corr > 0 else "negative"
                        findings.add("correlation", f"{group} volume has a {direction} correlation with "
                                     f"{outcome}={outcome_label} rate (r={corr:.2f}): larger groups report "
                                     f"{'higher' if corr > 0 else 'lower'} shares.")
    for column in nums:
        series = pd.to_numeric(df[column], errors="coerce").dropna()
        if len(series) < 5:
            continue
        findings.add("numeric", f"{column}: mean {_fmt(series.mean())}, median {_fmt(series.median())}, "
                     f"p90 {_fmt(series.quantile(.9))}, max {_fmt(series.max())}, total {_fmt(series.sum())}.")
        for group in cats:
            stats = df[[group, column]].dropna().groupby(group)[column].agg(["mean", "median", "count"])
            stats = stats[stats["count"] >= 5]
            if len(stats) < 2:
                continue
            high_i, low_i = stats["mean"].idxmax(), stats["mean"].idxmin()
            ratio = stats.loc[high_i, "mean"] / max(stats.loc[low_i, "mean"], 1e-9)
            if ratio >= 1.2:
                findings.add("numeric_group", f"{column} varies by {group}: {_display_group_value(group, high_i, 'higher_mean')} averages "
                             f"{_fmt(stats.loc[high_i, 'mean'])} versus {_display_group_value(group, low_i, 'lower_mean')} {_fmt(stats.loc[low_i, 'mean'])} "
                             f"({ratio:.1f}x).")
                totals = df.groupby(group)[column].sum()
                findings.add("numeric_group", f"{group} {_display_group_value(group, totals.idxmax(), 'highest_total')} has the highest total {column} "
                             f"({_fmt(totals.max())}).")
    for column in dates:
        series = df[column].dropna()
        if len(series) < 5:
            continue
        findings.add("time", f"{column} ranges from {series.min()} to {series.max()}.")
        period = series.dt.to_period("M").value_counts().sort_index()
        if len(period) >= 2:
            findings.add("trend", f"Monthly volume in {column} changed from {int(period.iloc[0])} in "
                         f"{period.index[0]} to {int(period.iloc[-1])} in {period.index[-1]} "
                         f"({100 * (period.iloc[-1] - period.iloc[0]) / max(period.iloc[0], 1):+.1f}%).")
            findings.add("trend", f"{column} monthly counts: "
                         + ", ".join(f"{k}={int(v)}" for k, v in period.items()) + ".")
    duration_pairs = [
        (start, end) for start in dates for end in dates
        if start != end
        and _duration_endpoint(start) == "start"
        and _duration_endpoint(end) == "end"
    ]
    for a, b in duration_pairs:
            durations = (df[b] - df[a]).dt.total_seconds() / 3600.0
            durations = durations[durations.notna() & (durations >= 0)]
            if len(durations) < 5:
                continue
            findings.add("duration", f"Processing duration between {a} and {b}: median "
                         f"{_fmt(durations.median())} hours, mean {_fmt(durations.mean())} hours, max "
                         f"{_fmt(durations.max())} hours (n={len(durations)}).")
            tmp = df.loc[durations.index].assign(_dur=durations)
            for group in cats:
                grouped = tmp[[group, "_dur"]].groupby(group)["_dur"].agg(["median", "mean", "count"])
                grouped = grouped[grouped["count"] >= 3]
                if len(grouped) < 2:
                    continue
                high_i, low_i = grouped["median"].idxmax(), grouped["median"].idxmin()
                low_median = float(grouped.loc[low_i, "median"])
                high_median = float(grouped.loc[high_i, "median"])
                if low_median > 0 and high_median / low_median >= 1.3:
                    findings.add("duration_group", f"Processing duration between {a} and {b} differs by {group}: "
                                 f"{_display_group_value(group, high_i, 'longest')} median {_fmt(grouped.loc[high_i, 'median'])} hours "
                                 f"({int(grouped.loc[high_i, 'count'])} records) versus {_display_group_value(group, low_i, 'shortest')} "
                                 f"{_fmt(grouped.loc[low_i, 'median'])} hours ({int(grouped.loc[low_i, 'count'])} records), "
                                 f"ratio {high_median / low_median:.1f}x.")
                if float(grouped["mean"].min()) <= 0:
                    continue
                spread = grouped["mean"].max() / grouped["mean"].min()
                if spread < 1.2:
                    findings.add("uniformity", f"Time to resolution between {a} and {b} is roughly uniform across "
                                 f"{group}: group means range from {_fmt(grouped['mean'].min())} to "
                                 f"{_fmt(grouped['mean'].max())} hours ({spread:.2f}x).")
                    findings.add("uniformity", f"Agents/groups manage resolution fairly evenly across {group}: means "
                                 f"between {_fmt(grouped['mean'].min())} and {_fmt(grouped['mean'].max())} hours.")
            if len(tmp) >= 20:
                for group in cats:
                    grouped = tmp.groupby(group)["_dur"].agg(["count", "mean"])
                    grouped = grouped[grouped["count"] >= 5]
                    if len(grouped) < 6:
                        continue
                    if grouped["count"].std() == 0 or grouped["mean"].std() == 0:
                        continue
                    corr = float(np.corrcoef(grouped["count"].astype(float), grouped["mean"].astype(float))[0, 1])
                    if abs(corr) < 0.25:
                        findings.add("duration_correlation", f"There is no clear correlation between {group} volume "
                                     f"and time to resolution (TTR) between {a} and {b} (r={corr:.2f}).")
                    else:
                        findings.add("duration_correlation", f"{group} volume shows a "
                                     f"{'positive' if corr > 0 else 'negative'} correlation with time to resolution "
                                     f"(r={corr:.2f}).")
            if dates:
                primary = dates[0]
                per_month = tmp.assign(_m=tmp[primary].dt.to_period("M")).dropna(subset=["_m"]).groupby("_m")["_dur"].median()
                if len(per_month) >= 3 and per_month.max() > 0:
                    minimum = float(per_month.min())
                    maximum = float(per_month.max())
                    if minimum > 0:
                        ratio = maximum / minimum
                        if ratio < 1.5:
                            findings.add("duration_uniform", f"Time to resolution ({a} to {b}) is uniform over time: "
                                         f"monthly medians range between {_fmt(minimum)} and "
                                         f"{_fmt(maximum)} hours.")
                        else:
                            findings.add("duration_uniform", f"Time to resolution ({a} to {b}) varies over time: monthly "
                                         f"medians range from {_fmt(minimum)} to {_fmt(maximum)} hours.")
                    else:
                        findings.add("duration_uniform", f"Time to resolution ({a} to {b}) has monthly medians ranging "
                                     f"from {_fmt(minimum)} to {_fmt(maximum)} hours.")
            if nums:
                amount = nums[0]
                tmp2 = df.assign(_dur=durations).dropna(subset=[amount, "_dur"])
                if len(tmp2) >= 10:
                    median = tmp2[amount].median()
                    high = tmp2[tmp2[amount] > median]
                    low = tmp2[tmp2[amount] <= median]
                    if len(high) >= 3 and len(low) >= 3:
                        findings.add("duration_value", f"High-value records (above median {amount}) have median "
                                     f"processing duration {_fmt(high['_dur'].median())} hours between {a} and {b} "
                                     f"versus {_fmt(low['_dur'].median())} hours for lower-value records.")
                    high_threshold = tmp2[amount].quantile(0.75)
                    high_subset = tmp2[tmp2[amount] >= high_threshold]
                    if len(high_subset) >= 10:
                        for group in cats:
                            if high_subset[group].nunique() > 15 or high_subset[group].nunique() < 2:
                                continue
                            stats = high_subset.groupby(group)["_dur"].agg(["median", "mean", "min", "max", "count"])
                            stats = stats[stats["count"] >= 3]
                            if len(stats) < 2:
                                continue
                            high_group = stats["median"].idxmax()
                            low_group = stats["median"].idxmin()
                            low_median = float(stats.loc[low_group, "median"])
                            high_median = float(stats.loc[high_group, "median"])
                            if low_median > 0 and high_median / low_median >= 1.2:
                                findings.add("high_value_duration", f"Processing times between {a} and {b} for "
                                             f"high-value records (top quartile {amount}) vary significantly by {group}: "
                                             f"{_display_group_value(group, high_group, 'longest')} median {_fmt(stats.loc[high_group, 'median'])} hours versus "
                                             f"{_display_group_value(group, low_group, 'shortest')} {_fmt(stats.loc[low_group, 'median'])} hours "
                                             f"({high_median / low_median:.1f}x).")
                            ranges = (stats["max"] - stats["min"]).sort_values(ascending=False)
                            if len(ranges) and ranges.iloc[0] > 0:
                                widest = ranges.index[0]
                                findings.add("high_value_duration", f"For high-value records, {group} {_display_group_value(group, widest, 'widest_range')} shows the "
                                             f"widest processing time range between {a} and {b}: "
                                             f"{_fmt(stats.loc[widest, 'min'])} to {_fmt(stats.loc[widest, 'max'])} hours "
                                             f"(median {_fmt(stats.loc[widest, 'median'])} hours).")
    primary_date = None
    for candidate in ("opened_at", "created_at", "sys_created_on", "date"):
        if candidate in dates:
            primary_date = candidate
            break
    if primary_date is None and dates:
        primary_date = dates[0]
    if primary_date is not None and len(df) >= 10:
        date_series = df[primary_date].dropna()
        if len(date_series) >= 10:
            months = date_series.dt.to_period("M")
            month_index = {period: index for index, period in enumerate(sorted(months.unique()))}
            for group in [g for g in cats if 2 <= df[g].nunique(dropna=True) <= 15]:
                subset = df.assign(_m=date_series.dt.to_period("M")).dropna(subset=[group, "_m"])
                if subset.empty:
                    continue
                table = pd.crosstab(subset[group], subset["_m"])
                slopes = []
                for label, row in table.iterrows():
                    xs = np.array([month_index[m] for m in row.index], dtype=float)
                    ys = row.values.astype(float)
                    if len(xs) >= 3 and xs.std() > 0:
                        slopes.append((float(np.polyfit(xs, ys, 1)[0]), label, int(ys[0]), int(ys[-1])))
                if not slopes:
                    continue
                slopes.sort(reverse=True)
                slope, label, first_v, last_v = slopes[0]
                if slope > 0.3 and last_v > first_v:
                    findings.add("trend_group", f"In {primary_date}, {group} {_display_group_value(group, label, 'steepest')} shows an increasing trend: "
                                 f"counts moved from {first_v} to {last_v} across months (slope {slope:.2f}/month).")
                else:
                    findings.add("trend_group", f"No significant increasing trend is seen in {primary_date} counts "
                                 f"across {group}: largest monthly slope is {slope:.2f} for {_display_group_value(group, label, 'steepest')}.")
    for identity in identity_columns[:3]:
        if identity not in df.columns:
            continue
        counts = df[identity].dropna().value_counts()
        if not (3 <= len(counts) <= 200):
            continue
        high_n, low_n = int(counts.iloc[0]), int(counts.iloc[-1])
        if high_n < 2 or high_n / max(low_n, 1) < 1.5:
            continue
        high_label = _display_group_value(identity, counts.index[0], "highest")
        findings.add("distribution", f"The number of records varies across {identity} groups: "
                     f"{high_label} has {high_n} of {n} records ({100 * high_n / max(n, 1):.1f}%) "
                     f"versus {low_n} in the lowest-volume group ({high_n / max(low_n, 1):.1f}x difference).")
    for top_col in [c for c in ("caller_id", "assigned_to", "user", "department")
                    if c in df.columns and df[c].nunique() <= 50]:
        counts = df[top_col].value_counts()
        if counts.empty:
            continue
        top_entity = counts.idxmax()
        top_n = int(counts.iloc[0])
        share = 100 * top_n / max(len(df), 1)
        if share >= 15:
            label = _display_group_value(top_col, top_entity, "highest")
            findings.add("top_entity", f"{top_col} {label} has the highest count: {top_n} records "
                         f"({share:.1f}% of all).")
        subset = df[df[top_col] == top_entity]
        for other in cats:
            if other == top_col:
                continue
            mix = subset[other].dropna().value_counts()
            if len(mix) < 2:
                continue
            dominant = mix.index[0]
            pct = 100 * int(mix.iloc[0]) / max(int(mix.sum()), 1)
            if pct >= 35:
                owner = _display_group_value(top_col, top_entity, "highest")
                dominant = _display_group_value(other, dominant, "dominant")
                findings.add("entity_mix", f"Records for {top_col} {owner} are predominantly in {other} "
                             f"{dominant} ({int(mix.iloc[0])}/{int(mix.sum())}, {pct:.1f}%).")
    for text_col in [c for c in df.columns if _free_text_column(c) and not _schedule_column(str(c))]:
        values = df[text_col].dropna().astype(str)
        if len(values) < 10:
            continue
        words: Counter = Counter()
        for value in values:
            words.update(set(_text_tokens(value)))
        if values.nunique() <= 1:
            findings.add("text_low_variety", f"{text_col} is identical across all {len(values)} records, "
                         "so the descriptions contain no specific issue keywords, device names, or identifiers.")
        top_words = [(w, c) for w, c in words.most_common(12) if c >= 3 and c / max(len(values), 1) >= 0.01]
        if top_words:
            findings.add("text_keywords", f"Frequent terms in {text_col}: "
                         + ", ".join(f"'{w}' ({c})" for w, c in top_words[:6]) + ".")
        for group in cats[:6]:
            if df[group].nunique() > 15:
                continue
            associations = []
            for label, subset in df.groupby(group):
                counts: Counter = Counter()
                for value in subset[text_col].dropna().astype(str):
                    counts.update(set(_text_tokens(value)))
                for word, count in counts.items():
                    total_group = len(subset)
                    share = count / max(total_group, 1)
                    if count >= 3 and share >= 0.15:
                        associations.append((share * count, label, word, count, total_group))
            if associations:
                associations.sort(reverse=True)
                _, label, word, count, total_group = associations[0]
                findings.add("text_association", f"{text_col} for {group} {_display_group_value(group, label, 'association')} frequently mentions '{word}' "
                             f"({count} of {total_group} records).")
    if len(nums) >= 2:
        for i, a in enumerate(nums[:4]):
            for b in nums[i + 1:4]:
                pair = df[[a, b]].apply(pd.to_numeric, errors="coerce").dropna()
                if len(pair) < 10 or pair[a].std() == 0 or pair[b].std() == 0:
                    continue
                corr = float(np.corrcoef(pair[a], pair[b])[0, 1])
                if abs(corr) >= 0.5:
                    findings.add("numeric_corr", f"{a} and {b} are {'positively' if corr > 0 else 'negatively'} "
                                 f"correlated (r={corr:.2f}).")
    for column in nums:
        for group in cats:
            stats = df[[group, column]].dropna().groupby(group)[column].agg(["mean", "count"])
            stats = stats[stats["count"] >= 5]
            if len(stats) >= 2:
                ratio = stats["mean"].max() / max(stats["mean"].min(), 1e-9)
                if ratio < 1.1:
                    findings.add("numeric_uniform", f"{column} is roughly uniform across {group}: means range "
                                 f"{_fmt(stats['mean'].min())} to {_fmt(stats['mean'].max())}.")
    return findings.items


def _stem(word: str) -> str:
    word = word.lower()
    if len(word) <= 3:
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("es") and len(word) > 4 and word[-3] in "sxz":
        word = word[:-2]
    elif word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        word = word[:-1]
    for suffix in ("ation", "ition", "tion", "ion", "ment", "ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[:-len(suffix)]
            break
    if word.endswith("e") and len(word) > 4:
        word = word[:-1]
    return word


_SCORING_GENERIC_WORDS = {
    "higher", "lower", "lowest", "highest", "average", "averages", "mean",
    "median", "ratio", "share", "count", "counts", "number", "numbers",
    "value", "values", "full", "dataset", "record", "records", "scope",
    "denominator", "valid", "total", "group", "groups", "based", "overall",
}


def _raw_stems(text: str) -> set[str]:
    return {
        _stem(word) for word in re.findall(r"[a-z]+", str(text).casefold())
        if len(word) >= 4 and word not in STOP_WORDS and word not in _GENERIC_MATCH_WORDS
    }


def rank_findings(items: list[tuple[str, str]], goal: str, limit: int = 12) -> list[str]:
    raw_terms = re.findall(r"[a-z]+", goal.lower())
    stems: set[str] = set()
    for word in raw_terms:
        if len(word) < 4 or word in STOP_WORDS:
            continue
        stems.add(_stem(word))
        for synonym in GOAL_SYNONYMS.get(word, []) + GOAL_SYNONYMS.get(_stem(word), []):
            stems.add(_stem(synonym))
    joined = " ".join(stems)
    wants_increase = "increas" in joined or "trend" in joined
    goal_words = set(raw_terms)
    scored = []
    for index, (family, text) in enumerate(items):
        words = {_stem(w) for w in re.findall(r"[a-z]+", text.lower())}
        hits = len(words & stems)
        low = text.lower()
        bonus = FAMILY_PRIOR.get(family, 0)
        if wants_increase and ("shows an increasing trend" in low or
                               ("increasing trend" in low and not low.startswith("no significant"))):
            bonus += 25
        if "no clear correlation" in low or "evenly distributed" in low or "uniform" in low:
            bonus += 3
        if family == "entity_mix":
            if "category" in low:
                bonus += 12
            elif "assignment_group" in low:
                bonus += 10
        if family == "text_association" and "category" in low:
            bonus += 8
        if (goal_words & DISTRIBUTION_GOAL_TERMS
                and family == "distribution"):
            bonus += 16
        scored.append((-(hits * 10 + bonus), index, family, text))
    scored.sort()
    used_indices: set[int] = set()
    per_family: dict[str, int] = defaultdict(int)
    required_families = ("rate", "duplicates", "trend_group", "duration_group", "duration_correlation",
                         "duration_uniform", "entity_mix", "text_association", "distribution", "text_low_variety")
    by_family: dict[str, list[tuple[float, int, str]]] = defaultdict(list)
    for score, index, family, text in scored:
        by_family[family].append((score, index, text))
    if scored and limit > 0:
        _score, index, family, _text = scored[0]
        used_indices.add(index)
        per_family[family] += 1
    for family in required_families:
        if len(used_indices) >= limit:
            break
        candidates = by_family.get(family) or []
        take = 3 if family == "distribution" else 1
        for score, index, text in candidates[:take]:
            if index in used_indices:
                continue
            if len(used_indices) >= limit:
                break
            used_indices.add(index)
            per_family[family] += 1
            if len(used_indices) >= limit:
                break
        if len(used_indices) >= limit:
            break
    for _score, index, family, text in scored:
        if len(used_indices) >= limit:
            break
        if index in used_indices:
            continue
        cap = FAMILY_CAP.get(family, 3)
        if per_family[family] >= cap:
            continue
        used_indices.add(index)
        per_family[family] += 1
    return [text for _score, index, _family, text in scored if index in used_indices]


@dataclass(frozen=True)
class FilterBinding:
    """One goal-bound row filter anchored to an ontology column."""

    column: str
    values: tuple[str, ...]
    table: str = ""
    entity_id: str = ""
    reason: str = "goal_value"

    def describe(self) -> str:
        values = ", ".join("'" + str(value).replace("'", "")[:60] + "'" for value in self.values)
        return f"{self.column} in ({values})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "column": self.column,
            "values": list(self.values),
            "table": self.table,
            "entity_id": self.entity_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DenominatorBinding:
    """The denominator used by a metric, bound to its release columns."""

    name: str
    kind: str = "records"
    column: str = ""
    filters: tuple[FilterBinding, ...] = ()
    table: str = ""
    entity_id: str = ""

    def describe(self) -> str:
        scope = " after filters" if self.filters else ""
        column = f" on {self.column}" if self.column else ""
        return f"{self.kind} denominator{column}{scope}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "column": self.column,
            "filters": [item.as_dict() for item in self.filters],
            "table": self.table,
            "entity_id": self.entity_id,
        }


@dataclass(frozen=True)
class MetricBinding:
    """A metric computation bound to the goal, filters and denominator."""

    name: str
    kind: str
    column: str = ""
    expression: str = ""
    outcome_values: tuple[str, ...] = ()
    filters: tuple[FilterBinding, ...] = ()
    denominator: DenominatorBinding | None = None
    start_column: str = ""
    end_column: str = ""
    unit: str = ""
    table: str = ""
    entity_id: str = ""
    description: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "column": self.column,
            "expression": self.expression,
            "outcome_values": list(self.outcome_values),
            "filters": [item.as_dict() for item in self.filters],
            "denominator": self.denominator.as_dict() if self.denominator else None,
            "start_column": self.start_column,
            "end_column": self.end_column,
            "unit": self.unit,
            "table": self.table,
            "entity_id": self.entity_id,
            "description": self.description,
        }


@dataclass(frozen=True)
class AnalysisBinding:
    """Goal, metric, filter and denominator bindings for one ontology release."""

    release_id: str
    goal: str
    goal_terms: tuple[str, ...]
    tables: tuple[str, ...]
    metrics: tuple[MetricBinding, ...]
    filters: tuple[FilterBinding, ...]
    denominators: tuple[DenominatorBinding, ...]

    @property
    def primary_metric(self) -> MetricBinding | None:
        return self.metrics[0] if self.metrics else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "goal": self.goal,
            "goal_terms": list(self.goal_terms),
            "tables": list(self.tables),
            "metrics": [item.as_dict() for item in self.metrics],
            "filters": [item.as_dict() for item in self.filters],
            "denominators": [item.as_dict() for item in self.denominators],
        }


@dataclass
class AnalysisState:
    goal: str
    columns: tuple[str, ...]
    n_rows: int
    ranked: list[str]
    questions: tuple[str, ...]
    summary: str
    binding: AnalysisBinding | None = None
    frame: pd.DataFrame | None = None


def _terms(value: str) -> set[str]:
    """Return stable content terms used for deterministic question matching."""
    terms: set[str] = set()
    for word in re.findall(r"[a-z]+", value.lower()):
        if (len(word) < 4 or word in STOP_WORDS or word in TEXT_STOP
                or word in _GENERIC_MATCH_WORDS):
            continue
        terms.add(_stem(word))
        for synonym in list(GOAL_SYNONYMS.get(word, ())) + list(GOAL_SYNONYMS.get(_stem(word), ())):
            terms.add(_stem(synonym))
    return terms


def _same_finding(left: str, right: str) -> bool:
    return re.sub(r"\s+", " ", str(left).casefold()).strip() == re.sub(
        r"\s+", " ", str(right).casefold()).strip()


def choose_finding_index(state: AnalysisState, question: str,
                         used_findings: list[str] | tuple[str, ...] = (),
                         fallback_index: int | None = None) -> int | None:
    """Choose an unused finding using the question and goal as the signal.

    The input contains the prior findings explicitly, so repeated requests are
    idempotent and do not depend on a process-local cursor.  The rank order is
    the stable tie breaker and therefore remains reproducible across workers.
    """
    blocked = {str(item) for item in used_findings if item}
    available = [
        (index, finding) for index, finding in enumerate(state.ranked)
        if not any(_same_finding(finding, prior) for prior in blocked)
    ]
    if not available:
        # Exhausting the computed findings must fall back to the governed
        # runtime. Reusing an earlier finding would inflate quality with fake
        # repetition across the branch-depth budget.
        return None
    if fallback_index is not None and not used_findings and available:
        return available[int(fallback_index) % len(available)][0]
    question_terms = _terms(question)
    goal_terms = _terms(state.goal)
    best = available[0]
    best_score = float("-inf")
    for index, finding in available:
        finding_terms = _terms(finding)
        score = 5.0 * len(finding_terms & question_terms)
        score += 2.0 * len(finding_terms & goal_terms)
        # Prefer a concrete quantitative finding to generic metadata when the
        # question does not contain a useful lexical cue.
        low = finding.casefold()
        if any(token in low for token in ("%", "median", "mean", "rate", "correlation", "trend")):
            score += 0.25
        score -= index * 0.001
        if score > best_score:
            best_score, best = score, (index, finding)
    return best[0]


def followup_questions(state: AnalysisState, *, question: str = "",
                       finding_index: int = 0,
                       used_questions: list[str] | tuple[str, ...] = ()) -> tuple[str, ...]:
    """Build follow-ups tied to the bound metric, dimension and finding."""
    if not state.ranked:
        return ()
    finding = state.ranked[finding_index % len(state.ranked)]
    binding = state.binding
    metric = binding.primary_metric if binding is not None else None
    if binding is not None and binding.metrics:
        metric_choices = []
        seen_metric_keys: set[tuple[str, str]] = set()
        for candidate_metric in binding.metrics:
            key = (candidate_metric.kind, candidate_metric.name)
            if key in seen_metric_keys:
                continue
            seen_metric_keys.add(key)
            metric_choices.append(candidate_metric)
        offset = max(0, len(list(used_questions or ())) - 1) % len(metric_choices)
        metric = metric_choices[offset]
    if metric is not None:
        filter_columns = {item.column for item in binding.filters}
        finding_words = set(re.findall(r"[a-z0-9_]+", finding.casefold()))
        frame = getattr(state, "frame", None)
        frame_columns = (tuple(str(column) for column in frame.columns)
                         if frame is not None else tuple(state.columns))
        dimensions = []
        for column in frame_columns:
            if (not column or column in filter_columns
                    or column in {metric.column, metric.start_column, metric.end_column}
                    or _free_text_column(column) or _sensitive_column(column)):
                continue
            if frame is not None:
                series = frame[column]
                if pd.api.types.is_numeric_dtype(series) or pd.api.types.is_datetime64_any_dtype(series):
                    continue
                if not (2 <= series.nunique(dropna=True) <= 50):
                    continue
            dimensions.append(column)
        preferred = [
            column for column in dimensions
            if column.casefold().rsplit(".", 1)[-1] in {
                "state", "priority", "category", "department", "type", "quarter",
                "manager", "model_category", "assignment_group", "assigned_to",
            }
        ]
        scored = sorted(
            preferred,
            key=lambda column: (
                1 if column.casefold() in finding_words else 0,
                1 if column.casefold().rsplit(".", 1)[-1] in finding_words else 0,
            ),
            reverse=True,
        )
        preferred_all = scored or dimensions or ["groups"]
        offset = len(list(used_questions or ())) % max(1, len(preferred_all))
        dimension = (metric.column if metric.kind == "distribution" and metric.column in dimensions
                     else preferred_all[offset])
        other_dimension = preferred_all[(offset + 1) % len(preferred_all)]
        if other_dimension == dimension:
            other_dimension = preferred_all[0]
        scope = ("within " + "; ".join(item.describe() for item in binding.filters)
                 if binding.filters else "across the dataset")
        numeric_metric = next(
            (item for item in binding.metrics
             if item.kind == "numeric" and item.column in state.columns), None)
        if numeric_metric is not None and metric.kind in {"duration", "relationship"}:
            second = (f"How does {metric.name} vary across {numeric_metric.column} brackets "
                      f"{scope}?")
        else:
            second = f"How has {metric.name} changed over time {scope}?"
        if metric.kind == "distribution":
            third = (f"Which description keywords or subgroups characterize the largest "
                     f"group in {metric.name} {scope}?")
        elif any(word in str(state.goal).casefold() for word in (
                "data quality", "missing", "limitation", "denominator risk")):
            third = (f"What data-quality limitation or denominator risk could affect this "
                     f"finding: {finding}")
        else:
            third = (f"Which {other_dimension} groups contribute most to {metric.name} "
                     f"{scope}?")
        candidates = (
            f"How does {metric.name} vary across {dimension} {scope}?",
            second,
            third,
        )
    else:
        dimensions = [column for column in state.columns if column]
        dimensions = dimensions[:4] or ["groups"]
        candidates = (
            f"Which {dimensions[0]} groups contribute most to this finding: {finding}",
            f"How does this finding change over time or across periods: {finding}",
            f"What data-quality limitation could affect this finding: {finding}",
        )
    used = {re.sub(r"\s+", " ", str(item).casefold()).strip() for item in used_questions if item}
    result = [item for item in candidates
              if re.sub(r"\s+", " ", item.casefold()).strip() not in used]
    return tuple(result or candidates)


def choose_followup_index(questions: list[str] | tuple[str, ...], *, goal: str = "",
                          previous_question: str = "", finding: str = "") -> int:
    """Select a follow-up by overlap with the goal and current evidence."""
    if not questions:
        return 0
    target = _terms(f"{goal} {finding}")
    previous = _terms(previous_question)
    scores: list[tuple[float, int]] = []
    goal_lower = str(goal or "").casefold()
    asks_quality = any(word in goal_lower for word in (
        "data quality", "missing", "limitation", "denominator risk"))
    for index, candidate in enumerate(questions):
        terms = _terms(candidate)
        score = 4.0 * len(terms & target) - 1.5 * len(terms & previous)
        candidate_lower = str(candidate).casefold()
        if not asks_quality and any(marker in candidate_lower for marker in (
                "data-quality", "data quality", "limitation", "denominator risk")):
            score -= 6.0
        score -= index * 0.001
        scores.append((score, index))
    return max(scores)[1]


def history_evidence(state: AnalysisState, history: Any) -> list[dict[str, str]]:
    """Keep only historical claims that exactly match computed findings."""
    if not isinstance(history, (list, tuple)):
        return []
    allowed = [str(finding) for finding in state.ranked]
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    previous: dict[str, str] = {}
    for item in history:
        if not isinstance(item, dict):
            continue
        insight = str(item.get("insight") or "").strip()
        question = str(item.get("question") or "").strip()
        matched = next((finding for finding in allowed if _same_finding(finding, insight)), None)
        if matched is None and question and insight and previous:
            computed = analyze_followup_state(
                state, question, previous_insight=previous["insight"],
                previous_question=previous["question"],
            )
            if computed is not None and _same_finding(computed[0], insight):
                matched = computed[0]
        if matched is None:
            continue
        previous = {
            "question": question,
            "answer": str(item.get("answer") or "").strip(),
            "insight": matched,
            "justification": str(item.get("justification") or "").strip(),
        }
        if matched not in seen:
            seen.add(matched)
            result.append(previous)
    return result


_SUMMARY_UNIT_ALIASES = {
    "percent": "%", "percentage": "%", "pct": "%",
    "record": "record", "records": "record", "row": "row", "rows": "row",
    "entry": "entry", "entries": "entry", "count": "count", "counts": "count",
    "value": "value", "values": "value", "item": "item", "items": "item",
    "hour": "hour", "hours": "hour", "hr": "hour", "hrs": "hour",
    "minute": "minute", "minutes": "minute", "min": "minute", "mins": "minute",
    "day": "day", "days": "day", "week": "week", "weeks": "week",
    "month": "month", "months": "month", "dollar": "dollar", "dollars": "dollar",
    "usd": "dollar", "person": "person", "people": "person", "user": "user",
    "users": "user",
}
_SUMMARY_UNIT_PATTERN = re.compile(
    r"\s*(percent(?:age)?|pct|records?|rows?|entries?|counts?|values?|items?|"
    r"hours?|hrs?|minutes?|mins?|days?|weeks?|months?|dollars?|usd|people|users?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _SummaryClaim:
    value: float
    unit: str | None
    start: int
    end: int


def _summary_claim_unit(text: str, end: int, token: str) -> str | None:
    if token.endswith("%"):
        return "%"
    match = _SUMMARY_UNIT_PATTERN.match(text[end:])
    if match is None:
        return None
    raw = match.group(1).casefold()
    return _SUMMARY_UNIT_ALIASES.get(raw)


def _summary_claims(value: str) -> list[_SummaryClaim]:
    """Extract numbers with bounded units for safe arithmetic grounding."""
    text = str(value)
    claims: list[_SummaryClaim] = []
    for match in re.finditer(r"(?<![A-Za-z0-9_])-?\d[\d,]*(?:\.\d+)?%?", str(value)):
        token = match.group(0)
        line_prefix = text[:match.start()].rsplit("\n", 1)[-1]
        after = str(value)[match.end():match.end() + 1]
        if not token.endswith("%") \
                and token in {"1", "2", "3"} \
                and not line_prefix.strip() \
                and after in {".", ")", ":"}:
            continue
        try:
            number = float(token.rstrip("%").replace(",", ""))
        except ValueError:
            continue
        claims.append(_SummaryClaim(
            number, _summary_claim_unit(text, match.end(), token),
            match.start(), match.end(),
        ))

    # A unit at the end of a short numeric list applies to its preceding
    # operands ("111 and 85 records"), but never crosses an already-unitized
    # operand ("2 values: 111 and 85 records").
    for index in range(len(claims) - 1, -1, -1):
        current = claims[index]
        if current.unit is None or current.unit == "%":
            continue
        previous = index - 1
        while previous >= 0 and claims[previous].unit is None:
            between = text[claims[previous].end:current.start]
            if not re.fullmatch(
                    r"[\s,;:]*and[\s,;:]*|[\s,;:]+|[\s]+to[\s]+",
                    between, re.IGNORECASE):
                break
            prior = claims[previous]
            claims[previous] = _SummaryClaim(
                prior.value, current.unit, prior.start, prior.end,
            )
            current = claims[previous]
            previous -= 1

    # In an explicit numerator/denominator phrase, the numerator inherits the
    # denominator's unit, making "266 of 500 records" comparable to a summary
    # that reports "266 records" without permitting mixed-unit arithmetic.
    for index, left in enumerate(claims):
        if left.unit is not None or index + 1 >= len(claims):
            continue
        right = claims[index + 1]
        connector = text[left.end:right.start]
        if right.unit is not None and re.fullmatch(
                r"\s*(?:of|out\s+of|/|over)\s*", connector, re.IGNORECASE):
            claims[index] = _SummaryClaim(left.value, right.unit, left.start, left.end)
    return claims


def _derived_summary_claims(text: str) -> list[_SummaryClaim]:
    """Return arithmetic supported by compatible adjacent operands only."""
    claims = _summary_claims(text)
    derived: list[_SummaryClaim] = []
    for left, right in zip(claims, claims[1:]):
        connector = str(text)[left.end:right.start]
        paired = bool(re.fullmatch(
            r"\s*(?:and|,|;|&)\s*", connector, re.IGNORECASE,
        ))
        explicit_ratio = bool(re.fullmatch(
            r"\s*(?:of|out\s+of|/|over)\s*", connector, re.IGNORECASE,
        ))
        same_unit = left.unit is not None and left.unit == right.unit
        if paired and same_unit:
            for number in (left.value + right.value, abs(left.value - right.value)):
                if math.isfinite(number) and abs(number) < 1e12:
                    derived.append(_SummaryClaim(number, left.unit, left.start, right.end))
            if left.unit != "%":
                if right.value:
                    derived.append(_SummaryClaim(
                        left.value / right.value * 100.0, "%", left.start, right.end,
                    ))
                if left.value:
                    derived.append(_SummaryClaim(
                        right.value / left.value * 100.0, "%", left.start, right.end,
                    ))
        if explicit_ratio and (left.unit is None or right.unit is None or same_unit):
            if right.value:
                derived.append(_SummaryClaim(
                    left.value / right.value * 100.0, "%", left.start, right.end,
                ))
    return derived


def _summary_claims_overlap(candidate: list[_SummaryClaim],
                            evidence: list[_SummaryClaim]) -> bool:
    return any(
        (left.unit == right.unit
         or (left.unit is None and right.unit != "%"))
        and abs(left.value - right.value) <= max(0.05, abs(right.value) * 0.01)
        for left in candidate
        for right in evidence
    )


_PERCENT_RANGE = re.compile(
    r"\brang(?:e[sd]?|ing)\s+from\s+[^%;.!?<>]{0,100}?(\d+(?:\.\d+)?)\s*%"
    r"[^%;.!?<>]{0,100}?\bto\s+[^%;.!?<>]{0,100}?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
_NAMED_PERCENT = re.compile(
    r"""['"]([^'"]+)['"][^'"%;.!?<>]{0,100}?(\d+(?:\.\d+)?)\s*%""",
)


def _percent_ranges_are_supported(summary: str, evidence: list[dict[str, str]]) -> bool:
    """A stated range needs both extrema from a single measured series."""
    for match in _PERCENT_RANGE.finditer(summary):
        claimed = sorted(map(float, match.groups()))
        boundary = r"[;.!?](?=\s|$)|</?insight>"
        prefix = re.split(boundary, summary[:match.start()])[-1]
        suffix = re.split(boundary + r"|,(?=\s|$)", summary[match.end():], maxsplit=1)[0]
        scope = f"{prefix} {match.group()} {suffix}".casefold()
        supported = False
        for item in evidence:
            finding = str(item.get("insight") or "")
            bounds = [sorted(map(float, pair)) for pair in _PERCENT_RANGE.findall(finding)]
            if not bounds:
                named: dict[str, set[float]] = {}
                for label, percent in _NAMED_PERCENT.findall(finding):
                    named.setdefault(label.casefold(), set()).add(float(percent))
                if any(len(values) > 1 for values in named.values()):
                    series = [values for label, values in named.items()
                              if re.search(rf"(?<!\w){re.escape(label)}(?!\w)", scope)]
                else:
                    series = [[claim.value for claim in _summary_claims(finding) if claim.unit == "%"]]
                bounds.extend([min(values), max(values)] for values in series if len(values) >= 2)
            if any(all(math.isclose(a, b, rel_tol=0.01, abs_tol=0.05)
                       for a, b in zip(claimed, pair)) for pair in bounds):
                supported = True
                break
        if not supported:
            return False
    return True


def summary_is_grounded(summary: str, evidence: list[dict[str, str]], goal: str = "") -> bool:
    """Require generated prose to retain a measurable link to evidence.

    Translated summaries may change words, so a shared rounded number is a
    useful grounding signal. A summary with invented numeric claims is
    rejected before it can replace the deterministic fallback.
    """
    normalized = summary.casefold()
    if metric_consistency_issues(summary, evidence) or not _percent_ranges_are_supported(summary, evidence):
        return False
    candidate_terms = _terms(summary)
    candidate_numbers = _summary_claims(summary)
    allowed_numbers: list[_SummaryClaim] = []
    # Derived values are valid only within the single finding that supplies
    # their operands; combining unrelated findings can create unsupported
    # totals (for example hours plus employee counts).
    for item in evidence:
        insight_text = str(item.get("insight", ""))
        item_numbers = _summary_claims(insight_text)
        allowed_numbers.extend(item_numbers + _derived_summary_claims(insight_text))
    if candidate_numbers and any(not _summary_claims_overlap([value], allowed_numbers)
                                for value in candidate_numbers):
        return False
    strong_matches = 0
    numeric_matches = 0
    for item in evidence:
        insight = str(item.get("insight", ""))
        if insight and insight.casefold() in normalized:
            strong_matches += 1
            continue
        insight_numbers = _summary_claims(insight)
        item_allowed = insight_numbers + _derived_summary_claims(insight)
        insight_terms = _terms(insight)
        if len(candidate_terms & insight_terms) >= 2:
            if not candidate_numbers or not insight_numbers or _summary_claims_overlap(candidate_numbers, item_allowed):
                strong_matches += 1
                continue
        if insight_numbers and _summary_claims_overlap(candidate_numbers, item_allowed):
            numeric_matches += 1
    # A summary is expected to cover the three most important observed
    # findings.  Requiring several distinct evidence matches prevents a single
    # shared percentage from allowing Flash to introduce an otherwise
    # unsupported trend or recommendation. Numeric overlap alone does not
    # count as coverage because several findings can legitimately share a
    # denominator or rounded value. One-item summaries remain valid for
    # callers that only have one grounded finding.
    required = max(1, min(3, len(evidence)))
    return strong_matches >= required or (required == 1 and numeric_matches >= 1)


def select_summary_evidence(state: AnalysisState, evidence: list[dict[str, str]],
                            limit: int = 3) -> list[dict[str, str]]:
    """Select goal-relevant findings while preferring distinct dimensions.

    Branches can produce several valid findings about the same column.  A
    summary that repeats that one view is less useful than a summary covering
    different measured dimensions.  Selection is lexical and deterministic,
    and it only receives already-computed evidence from the published rows.
    """
    if not isinstance(evidence, list) or not evidence:
        return []
    bounded_limit = max(1, int(limit or 3))
    if len(evidence) <= bounded_limit:
        return list(evidence)
    goal_terms = _terms(state.goal)
    goal_raw_terms = _raw_stems(state.goal)
    goal_words = set(re.findall(r"[a-z]+", state.goal.casefold()))
    wants_distribution = bool(goal_words & DISTRIBUTION_GOAL_TERMS)
    profile_terms = {"cardinality", "distinct", "duplicate", "duplicates"}
    dimensions = tuple(str(column) for column in state.columns if column)
    candidates: list[tuple[int, dict[str, str], set[str], set[str]]] = []
    for position, item in enumerate(evidence):
        if not isinstance(item, dict):
            continue
        insight = str(item.get("insight") or "").strip()
        if not insight:
            continue
        # Expand synonyms on the goal side only.  Expanding every finding as
        # well lets incidental words such as ``high`` contribute several
        # synonymous matches and can outrank a finding about the requested
        # metric.
        terms = {_stem(word) for word in re.findall(r"[a-z]+", insight.lower())}
        matched_dimensions = {
            column.casefold() for column in dimensions
            if column.casefold() in insight.casefold()
        }
        candidates.append((position, item, terms, matched_dimensions))
    if len(candidates) <= bounded_limit:
        return [item for _position, item, _terms_set, _dims in candidates]

    selected: list[dict[str, str]] = []
    selected_dimensions: list[set[str]] = []
    covered_terms: set[str] = set()
    selected_terms: list[set[str]] = []
    remaining = list(candidates)
    while remaining and len(selected) < bounded_limit:
        best = None
        best_score = (False, float("-inf"))
        for position, item, terms, item_dimensions in remaining:
            matched_goal_terms = terms & goal_terms
            score = 4.0 * len(matched_goal_terms)
            # Preserve the exact wording of the goal as a tie breaker.  Goal
            # synonyms remain useful, while a direct metric match wins over
            # an incidental profile statistic that shares an expanded term.
            score += 1.0 * len(terms & goal_raw_terms)
            score += min(2.0, len(re.findall(r"\d+(?:\.\d+)?%?", item["insight"]))) * 0.25
            if goal_terms and not matched_goal_terms:
                score -= 6.0
            if selected_terms:
                # Repeating the goal vocabulary can hide a different measured
                # aspect that only uses one or two of the requested terms.
                score += 4.0 * len(matched_goal_terms - covered_terms)
                score -= 6.0 * len(matched_goal_terms & covered_terms)
                # Group labels and numeric values can differ while the
                # substantive comparison stays the same.
                similarity = max((len(terms & previous) / len(terms | previous)
                                  for previous in selected_terms if terms or previous), default=0.0)
                if similarity >= 0.85:
                    score -= 5.0 * len(matched_goal_terms & covered_terms)
            if item_dimensions and not any(item_dimensions <= previous for previous in selected_dimensions):
                score += 4.0
            if wants_distribution:
                low = item["insight"].casefold()
                if ("evenly distributed" in low or " imbalanced" in low
                        or " distribution" in low
                        or re.search(r"\bspans\s+\d+\s+values\b", low)):
                    # Distribution goals need the computed balance result. A
                    # dimension match alone can otherwise favor an unrelated
                    # trend or duration finding that happens to name a field.
                    score += 8.0
            score -= position * 0.001
            # Field profiles only lead the summary when the goal calls for them.
            incidental_profile = bool(terms & profile_terms) and not bool(goal_raw_terms & profile_terms)
            priority = (not incidental_profile, score)
            if priority > best_score:
                best_score = priority
                best = (position, item, terms, item_dimensions)
        if best is None:
            break
        position, item, terms, item_dimensions = best
        selected.append(item)
        selected_dimensions.append(item_dimensions)
        covered_terms.update(terms)
        selected_terms.append(terms)
        remaining.remove(best)
    return selected


def _questions(df: pd.DataFrame, goal: str, *, binding: AnalysisBinding | None = None) -> tuple[str, ...]:
    columns = [str(c) for c in df.columns]
    categorical = [str(c) for c in df.columns
                   if not _free_text_column(c) and 2 <= df[c].nunique(dropna=True) <= 15]
    dimensions = ", ".join(categorical[:4]) or ", ".join(columns[:4]) or "the dataset"
    if binding is not None and binding.primary_metric is not None:
        metric = binding.primary_metric
        scope = ("within " + "; ".join(item.describe() for item in binding.filters)
                 if binding.filters else "across the dataset")
        return (
            f"What are the most important quantitative findings for {metric.name} "
            f"{scope} related to the goal: {goal[:100]}?",
            f"How does {metric.name} vary across the key dimensions ({dimensions}) {scope}?",
            f"Which groups, periods, or data-quality limitations affect {metric.name} "
            f"and its denominator {scope}?",
        )
    return (
        f"What are the most important quantitative trends related to the goal: {goal[:120]}?",
        f"How do the key metrics vary across {dimensions}?",
        f"What imbalances, anomalies, or top contributors exist across {dimensions}?",
    )


_METRIC_LABEL_WORDS = {
    "goal", "completion", "target", "achievement", "rejection", "rate", "rates",
    "processing", "duration", "warranty", "period", "relationship", "records",
    "record", "full", "dataset", "scope", "denominator", "valid", "value", "mean",
    "median", "average", "averages", "higher", "lower", "highest", "lowest",
    "across", "within", "share", "total", "percentage", "points", "ratio",
}


def _finding_signature(text: str) -> tuple[Any, ...]:
    """Signature for near-duplicate findings that differ only by metric label."""
    numbers = tuple(sorted(re.findall(r"\d+(?:\.\d+)?%?", str(text))))
    if not numbers:
        return ("text", re.sub(r"\s+", " ", str(text).casefold()).strip())
    dimension_match = re.search(
        r"\bby\s+([A-Za-z0-9_. -]+?)(?:\s+in\s|\s+for\s+[a-z]|[;:,.])",
        str(text),
    )
    dimension = (dimension_match.group(1).strip().casefold()
                 if dimension_match else "")
    core_tokens = tuple(sorted(
        token for token in set(re.findall(r"[a-z_]{3,}", str(text).casefold()))
        if token not in _METRIC_LABEL_WORDS and token not in STOP_WORDS
    ))
    return ("numbers", dimension, numbers, core_tokens)


def build_analysis(df: pd.DataFrame, goal: str, *, tables: Any = None,
                   release_id: str = "") -> AnalysisState:
    safe = _safe_analysis_frame(df)
    binding = build_analysis_binding(safe, goal, tables=tables, release_id=release_id)
    limitations = goal_schema_limitations(safe, goal)
    if limitations:
        limitation_texts = [text for _family, text in limitations]
        for fill in (
            "The dataset cannot support the requested analysis because the required "
            "columns or outcome values are missing; no quantitative findings are reported.",
            "Analysis could not be performed due to missing columns or outcome values in the dataset.",
        ):
            if len(limitation_texts) >= 12:
                break
            if fill not in limitation_texts:
                limitation_texts.append(fill)
        ranked_limitations = limitation_texts[:12]
        return AnalysisState(
            goal=goal,
            columns=tuple(str(column) for column in safe.columns),
            n_rows=len(df),
            ranked=ranked_limitations,
            questions=_questions(safe, goal, binding=binding),
            summary="\n".join(f"{index + 1}. {text}"
                               for index, text in enumerate(ranked_limitations[:3])),
            binding=binding,
            frame=safe,
        )
    bound_items = generate_goal_bound_findings(safe, binding)
    base_items = generate_findings(safe, goal)
    items = bound_items + base_items
    ranked = rank_findings(items, goal, limit=12)
    if bound_items:
        base_ranked = rank_findings(base_items, goal, limit=12)
        goal_terms = _terms(goal) - _SCORING_GENERIC_WORDS
        family_bonus = {
            "rate": 4.0, "duration_group": 3.0, "numeric_group": 3.0,
            "rate_quarter": 3.0, "duration_correlation": 3.0,
            "tenure": 7.0, "duplicates": 6.0,
            "distribution": 2.5, "trend_group": 2.0, "top_entity": 2.0,
            "uniformity": 2.0, "correlation": 2.0, "text_association": 1.5,
            "entity_mix": 1.0, "leave_intervals": 5.0, "leave_load": 5.0,
            "category_distribution": 15.0,
            "spending_department": 28.0, "spending_category": 28.0,
            "spending_per_user": 25.0, "duration_category": 25.0,
            "leave_resolution": 24.0, "leave_backlog": 24.0,
        }
        scored_bound = []
        seen_bound: set[str] = set()
        for position, (family, finding) in enumerate(bound_items):
            if not finding or finding in seen_bound:
                continue
            seen_bound.add(finding)
            hits = len(_raw_stems(finding) & goal_terms)
            bonus = family_bonus.get(str(family), 1.0)
            finding_l = finding.casefold()
            goal_l = goal.casefold()
            if (any(word in goal_l for word in ("factor", "categorical", "influence",
                                                "impact", "driver", "affect"))
                    and "consistent with uniform" in finding_l):
                bonus += 25.0
            if (goal_terms & {_stem(word) for word in DISTRIBUTION_GOAL_TERMS}
                    and any(phrase in finding_l for phrase in (
                        "evenly distributed", "is imbalanced", " shows an uneven distribution"))):
                bonus += 8.0
            if ("dominant category by department" in finding_l
                    and any(word in goal_l for word in ("department", "departmental",
                                                        "performance", "team"))):
                bonus += 18.0
            if (str(family) == "rate"
                    and finding_l.startswith("across all records (not restricted")):
                bonus += 10.0
            if (str(family) == "rate"
                    and "by priority in the full dataset" in finding_l):
                bonus += 12.0
            if (str(family) == "text_association"
                    and "varies across" in finding_l and "keywords" in finding_l
                    and "expense" in goal_l):
                bonus += 10.0
            scored_bound.append((-(hits * 10.0 + bonus), position, str(family), finding))
        scored_bound.sort()
        diverse: list[str] = []
        used_bound: set[str] = set()
        seen_signatures: set[tuple[Any, ...]] = set()
        family_counts: dict[str, int] = {}

        def take(_score: float, _position: int, family: str, finding: str) -> bool:
            signature = _finding_signature(finding)
            if finding in used_bound or signature in seen_signatures:
                return False
            diverse.append(finding)
            used_bound.add(finding)
            seen_signatures.add(signature)
            family_counts[family] = family_counts.get(family, 0) + 1
            return True

        # Order families by their best goal-relevance score instead of a fixed
        # list, so rare goal-specific families (tenure, duplicates) are not
        # crowded out by common profile families.
        best_family_score: dict[str, float] = {}
        for score, _position, family, _finding in scored_bound:
            if family not in best_family_score:
                best_family_score[family] = score
        for family in sorted(best_family_score, key=lambda item: best_family_score[item])[:7]:
            if len(diverse) >= 10:
                break
            for score, position, candidate_family, finding in scored_bound:
                if candidate_family != family:
                    continue
                if take(score, position, candidate_family, finding):
                    break
        family_caps = {
            "rate": 4, "rate_quarter": 2, "duration_group": 2, "numeric_group": 3,
            "duration_correlation": 2, "distribution": 2, "trend_group": 2,
            "top_entity": 2, "text_association": 2, "uniformity": 2,
            "correlation": 1, "tenure": 2, "duplicates": 2,
        }
        for score, position, family, finding in scored_bound:
            if len(diverse) >= 10:
                break
            if finding in used_bound:
                continue
            if family_counts.get(family, 0) >= family_caps.get(family, 1):
                continue
            take(score, position, family, finding)
        merged: list[str] = []
        merged_signatures: set[tuple[Any, ...]] = set()
        for finding in diverse + base_ranked + ranked + [text for _, text in items]:
            if not finding or finding in merged:
                continue
            signature = _finding_signature(finding)
            if signature in merged_signatures:
                continue
            merged_signatures.add(signature)
            merged.append(finding)
            if len(merged) >= 12:
                break
        ranked = merged[:12]
    if not ranked:
        ranked = [text for _, text in items[:12]]
    summary = "\n".join(f"{i + 1}. {text}" for i, text in enumerate(ranked[:3]))
    return AnalysisState(
        goal=goal,
        columns=tuple(str(c) for c in safe.columns),
        n_rows=len(df),
        ranked=ranked,
        questions=_questions(safe, goal, binding=binding),
        summary=summary,
        binding=binding,
        frame=safe,
    )


class AnalysisTooLarge(ValueError):
    """The published table is larger than the bounded deterministic path."""


def load_table_frame(db: Session, *, ontology_id: str, entity_id: str, max_rows: int = 100_000) -> pd.DataFrame:
    rows = db.execute(text(
        "SELECT row_data FROM entity_instances WHERE ontology_id = :o AND entity_id = :e "
        "AND deleted_at IS NULL ORDER BY id LIMIT :limit"
    ), {"o": ontology_id, "e": entity_id, "limit": max_rows + 1}).scalars().all()
    if len(rows) > max_rows:
        raise AnalysisTooLarge(f"entity {entity_id} exceeds the {max_rows}-row deterministic bound")
    records = []
    for row in rows:
        if isinstance(row, (str, bytes, bytearray)):
            try:
                row = json.loads(row)
            except (TypeError, ValueError):
                continue
        if isinstance(row, dict):
            records.append(row)
    return pd.DataFrame(records)


def _safe_lookup_column(name: str) -> bool:
    """Allow only non-sensitive exact keys for optional catalog joins."""
    low = str(name).casefold()
    if any(token in low for token in ("email", "phone", "mobile", "ssn", "password", "token", "secret")):
        return False
    return bool(re.search(r"(?:^|_)(?:id|key|code)$", low))


def _reliable_lookup_enrichment(frames: dict[str, pd.DataFrame], tables: dict[str, Any],
                                joins: tuple[Any, ...]) -> list[tuple[str, pd.DataFrame]]:
    """Return conservatively enriched frames for catalog-declared lookups.

    The relation edge supplies the direction and exact columns. We additionally
    require one unique lookup key and complete source coverage. Ambiguous or
    partial matches produce no enrichment, while independent source analysis
    remains available to the caller.
    """
    by_name = {str(name).casefold(): name for name in frames}
    candidates: list[tuple[str, pd.DataFrame]] = []
    for edge in joins:
        source_name = by_name.get(str(edge.source_table).casefold())
        target_name = by_name.get(str(edge.target_table).casefold())
        if source_name is None or target_name is None or source_name == target_name:
            continue
        source = frames[source_name]
        lookup = frames[target_name]
        source_col, target_col = str(edge.source_column), str(edge.target_column)
        if source_col not in source.columns or target_col not in lookup.columns:
            continue
        if not (_safe_lookup_column(source_col) and _safe_lookup_column(target_col)):
            continue
        target_key = lookup[target_col].dropna()
        source_key = source[source_col]
        if target_key.empty or target_key.nunique(dropna=False) != len(target_key):
            continue
        if source_key.empty or source_key.isna().any() or not source_key.isin(set(target_key)).all():
            continue
        safe_columns = [
            column for column in lookup.columns
            if column != target_col
            and not _sensitive_column(column)
            and not _sensitive_group_column(column)
            and not _analysis_excluded_column(column)
            and lookup[column].nunique(dropna=True) <= 30
        ]
        if not safe_columns:
            continue
        enriched = source.merge(
            lookup[[target_col, *safe_columns]],
            left_on=source_col,
            right_on=target_col,
            how="left",
            sort=False,
            validate="many_to_one",
            suffixes=("", f"_{target_name}"),
        )
        if len(enriched) != len(source):
            continue
        # Do not let the exact key or the lookup's raw identity leak into the
        # deterministic findings. Only aggregate attributes are retained.
        enriched = enriched.drop(columns=[source_col, target_col], errors="ignore")
        renamed = {
            (column if column not in source.columns else f"{column}_{target_name}"):
                f"{target_name}.{column}"
            for column in safe_columns
            if (column if column not in source.columns else f"{column}_{target_name}")
            in enriched.columns
        }
        enriched = enriched.rename(columns=renamed)
        candidates.append((f"{source_name}+{target_name}", enriched))
    return candidates


def _inferred_lookup_enrichment(frames: dict[str, pd.DataFrame],
                                joins: tuple[Any, ...] = ()) -> list[tuple[str, pd.DataFrame]]:
    """Enrich a small lookup using an exact, unique key and measured coverage.

    Only aggregate lookup columns are retained and the join keys are dropped.
    This covers CSV pairs such as expenses(user) -> sysuser(name) where the
    source publication has no declared foreign key.
    """
    declared_pairs = {
        (str(getattr(edge, "source_table", "")).casefold(),
         str(getattr(edge, "target_table", "")).casefold())
        for edge in joins
    }
    person_sources = {"user", "assigned_to", "caller_id", "closed_by", "owner",
                      "employee", "manager", "sys_updated_by", "requested_by",
                      "approved_by", "display_name"}
    lookup_keys = {"name", "user_name", "username", "sys_id"}
    candidates: list[tuple[str, pd.DataFrame]] = []
    for source_name, source in sorted(frames.items()):
        for lookup_name, lookup in sorted(frames.items()):
            if source_name == lookup_name or source_name.casefold() == lookup_name.casefold():
                continue
            if (source_name.casefold(), lookup_name.casefold()) in declared_pairs:
                continue
            if lookup.empty or len(lookup) > 2_000:
                continue
            key_columns = [
                str(column) for column in lookup.columns
                if str(column).casefold() in lookup_keys
                and lookup[column].notna().all()
                and lookup[column].nunique(dropna=False) == len(lookup)
            ]
            found = False
            has_schedule = any(_schedule_column(str(column)) for column in lookup.columns)
            source_columns = (sorted(source.columns, key=lambda col: str(col).casefold() not in
                                    {"assigned_to", "assignee", "owner"})
                              if has_schedule else source.columns)
            for target_col in key_columns:
                target_values = set(lookup[target_col].astype(str))
                for source_col in source_columns:
                    low = str(source_col).casefold()
                    if low == target_col.casefold():
                        continue
                    if _free_text_column(str(source_col)) or _sensitive_column(str(source_col)):
                        continue
                    values = set(source[source_col].astype(str))
                    covered = source[source_col].notna() & source[source_col].astype(str).isin(target_values)
                    if not values or len(values) > 5_000:
                        continue
                    if not covered.all() and (
                        not has_schedule or low not in {"assigned_to", "assignee", "owner"}
                        or float(covered.mean()) < 0.8 or len(values & target_values) < 2
                    ):
                        continue
                    semantic = (
                        low in person_sources
                        or low.endswith(("_by", "_to", "_id"))
                        or low in str(target_col).casefold()
                        or str(target_col).casefold() in low
                    )
                    if not semantic:
                        continue
                    safe_columns = [
                        str(column) for column in lookup.columns
                        if str(column) != target_col
                        and not _sensitive_column(str(column))
                        and not _sensitive_group_column(str(column))
                        and not _analysis_excluded_column(str(column))
                        and not _free_text_column(str(column))
                        and (
                            lookup[column].nunique(dropna=True) <= 30
                            or any(key in str(column).casefold() for key in (
                                "date", "_on", "_at", "expir", "warranty", "start", "end"))
                        )
                    ]
                    if not safe_columns:
                        continue
                    enriched = source.merge(
                        lookup[[target_col, *safe_columns]],
                        left_on=source_col, right_on=target_col, how="left", sort=False,
                        validate="many_to_one", suffixes=("", f"_{lookup_name}"),
                    )
                    if len(enriched) != len(source):
                        continue
                    key_values = source[source_col].astype(str)
                    anon_values = key_values.map(
                        lambda value: hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]
                    ).where(covered)
                    enriched = enriched.drop(columns=[source_col, target_col], errors="ignore")
                    enriched = enriched.rename(columns={
                        (column if column not in source.columns else f"{column}_{lookup_name}"):
                            f"{lookup_name}.{column}"
                        for column in safe_columns
                        if (column if column not in source.columns else f"{column}_{lookup_name}")
                        in enriched.columns
                    })
                    enriched[f"{lookup_name}.user_anon_key"] = anon_values.to_numpy()
                    candidates.append((f"{source_name}+{lookup_name}", enriched))
                    found = True
                    break
                if found:
                    break
    return candidates


def build_multi_analysis(frames: dict[str, pd.DataFrame], goal: str,
                         *, tables: dict[str, Any] | None = None,
                         joins: tuple[Any, ...] = (), release_id: str = "") -> AnalysisState | None:
    """Compute independent, source-labelled findings for multiple CSVs."""
    table_map = {str(name): table for name, table in (tables or {}).items()}
    enriched: list[tuple[str, pd.DataFrame]] = []
    if tables and joins:
        enriched = _reliable_lookup_enrichment(frames, tables, joins)
    existing_names = {name for name, _frame in enriched}
    for name, frame in _inferred_lookup_enrichment(frames, joins):
        if name not in existing_names:
            enriched.append((name, frame))
            existing_names.add(name)
    lookup_sources = {name.split("+", 1)[1] for name, _frame in enriched if "+" in name}
    max_rows = max((len(frame) for frame in frames.values()), default=0)
    independent: list[tuple[str, AnalysisState]] = []
    for source_name, frame in sorted(frames.items()):
        frame = _safe_analysis_frame(frame)
        if frame.empty or frame.shape[1] == 0:
            continue
        if (source_name in lookup_sources and len(frame) < max(100, 0.25 * max_rows)
                and source_name not in {
                    pair.split("+", 1)[0] for pair in existing_names if "+" in pair
                }):
            # A small lookup table enriches the main source; its own row
            # profile is not an independent dataset finding.
            continue
        source_tables = [table_map[source_name]] if source_name in table_map else None
        independent.append((source_name, build_analysis(frame, goal, tables=source_tables,
                                                        release_id=release_id)))
    if not independent:
        return None
    enriched_states: list[tuple[str, AnalysisState]] = []
    for source_name, frame in enriched:
        state = build_analysis(_safe_analysis_frame(frame), goal,
                               tables=list(table_map.values()) or None, release_id=release_id)
        enriched_states.append((source_name, state))
    # Enriched states contain the base source rows plus lookup attributes, so
    # prefer them over the same source's unenriched findings.
    groups: list[tuple[str, list[str]]] = [
        (source_name, list(state.ranked)) for source_name, state in enriched_states
    ] + [
        (source_name, list(state.ranked)) for source_name, state in independent
    ]
    # Each source was ranked against the goal independently. Interleave those
    # ranked lists, using goal overlap only as a same-depth tie breaker, so a
    # family cap in rank_findings cannot discard an entire source.
    goal_terms = _terms(goal)
    ranked = []
    seen_raw: set[str] = set()
    seen_findings: set[str] = set()
    max_depth = max((len(findings) for _source, findings in groups), default=0)
    for depth in range(max_depth):
        candidates = []
        for source_name, findings in groups:
            if depth >= len(findings):
                continue
            finding = findings[depth]
            normalized = re.sub(r"\s+", " ", finding.casefold()).strip()
            root_source = source_name.split("+", 1)[0]
            raw_key = (source_name, normalized)
            finding_key = (root_source, normalized)
            if raw_key in seen_raw or finding_key in seen_findings:
                continue
            score = len(_terms(finding) & goal_terms) * 5.0 - depth * 0.01
            candidates.append((score, source_name, finding, raw_key, finding_key))
        candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
        for _score, source_name, finding, raw_key, finding_key in candidates:
            if raw_key in seen_raw or finding_key in seen_findings:
                continue
            seen_raw.add(raw_key)
            seen_findings.add(finding_key)
            ranked.append(f"[{source_name}] {finding}")
            if len(ranked) >= 12:
                break
        if len(ranked) >= 12:
            break
    columns = tuple(sorted({str(column) for frame in frames.values()
                            for column in _safe_analysis_frame(frame).columns}))
    followup_state = enriched_states[0][1] if enriched_states else independent[0][1]
    if len(independent) == 1:
        questions = followup_state.questions
    else:
        names = [source_name for source_name, _state in independent]
        questions = (
            f"What are the most important quantitative findings in source {names[0]} for the goal: {goal[:100]}?",
            f"How do the key metrics vary across the available dimensions in source {names[1]} for the goal: {goal[:100]}?",
            f"Which distributions, time patterns, or anomalies should be compared across sources {', '.join(names)}?",
        )
    summary = "\n".join(f"{i + 1}. {finding}" for i, finding in enumerate(ranked[:3]))
    return AnalysisState(goal=goal, columns=columns, n_rows=sum(len(frame) for frame in frames.values()),
                         ranked=ranked, questions=questions, summary=summary,
                         binding=followup_state.binding, frame=followup_state.frame)


_ANALYSIS_CACHES: "weakref.WeakKeyDictionary[Any, dict[tuple[str, str, str, str, str], AnalysisState]]" = weakref.WeakKeyDictionary()
_ANALYSIS_LOCK = threading.Lock()


def _engine_key(db: Session) -> Any:
    bind = db.get_bind()
    return getattr(bind, "engine", bind)


def _instance_revision_token(db: Session, *, ontology_id: str, entity_id: str) -> str | None:
    """Return a content-independent token for the published instance rows.

    Entity instances carry a monotonic row revision. Count, revision sum, and
    an ordered digest of every row identity/revision pair together detect
    inserts, deletes, and updates without relying on a single MAX value.
    """
    statement = text(
        "SELECT COUNT(*) AS row_count, "
        "COALESCE(SUM(revision), 0) AS revision_sum, "
        "COALESCE(md5(string_agg(id || ':' || revision::text || ':' || "
        "COALESCE(updated_at::text, ''), ',' ORDER BY id)), "
        "md5('')) AS revision_digest "
        "FROM entity_instances "
        "WHERE ontology_id = :o AND entity_id = :e AND deleted_at IS NULL"
    )
    params = {"o": ontology_id, "e": entity_id}
    try:
        # Run the PostgreSQL probe inside a connection-level SAVEPOINT. A
        # missing legacy column otherwise aborts the outer transaction and
        # makes the uncached fallback query fail as well. The same guard is
        # useful for SQLite, whose DB-API transaction remains usable after a
        # missing-column/function error.
        connection_factory = getattr(db, "connection", None)
        connection = connection_factory() if callable(connection_factory) else None
        begin_nested = getattr(connection, "begin_nested", None)
        if callable(begin_nested):
            with begin_nested():
                row = db.execute(statement, params).mappings().one()
        else:
            row = db.execute(statement, params).mappings().one()
        return f"{int(row['row_count'])}:{int(row['revision_sum'])}:{row['revision_digest']}"
    except (OperationalError, ProgrammingError) as exc:
        message = str(exc).casefold()
        schema_markers = ("revision", "updated_at", "string_agg", "md5")
        missing_markers = (
            "column", "field", "function", "no such", "does not exist", "unknown",
            "unrecognized", "syntax",
        )
        if any(marker in message for marker in schema_markers) and any(
                marker in message for marker in missing_markers):
            # A legacy database without revision metadata, or a dialect that
            # lacks the PostgreSQL digest functions, must not produce a stale
            # cached analysis. The caller computes an uncached result instead.
            return None
        raise


def get_analysis_state(db: Session, *, ontology_id: str, release_id: str, table: Any,
                       goal: str) -> AnalysisState | None:
    # ``release_id`` is the immutable published revision. Include the table
    # identity as well, since one CSV source can publish multiple entities.
    entity_id = str(getattr(table, "entity_id", ""))
    revision_token = _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id)
    key = None
    cache = None
    if revision_token is not None:
        key = (ontology_id, release_id, entity_id, goal.strip(), revision_token)
        engine = _engine_key(db)
        with _ANALYSIS_LOCK:
            cache = _ANALYSIS_CACHES.get(engine)
            if cache is None:
                cache = {}
                _ANALYSIS_CACHES[engine] = cache
            existing = cache.get(key)
        if existing is not None:
            # A second token read closes the window between the first read and
            # returning a cached object. If the rows changed, fall back safely.
            if _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id) == revision_token:
                return existing
            return None
    try:
        df = load_table_frame(db, ontology_id=ontology_id, entity_id=table.entity_id)
    except AnalysisTooLarge:
        return None
    if df.empty:
        return None
    state = build_analysis(_safe_analysis_frame(df), goal, tables=[table], release_id=release_id)
    if revision_token is not None:
        if _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id) != revision_token:
            return None
        with _ANALYSIS_LOCK:
            if len(cache) > 256:
                cache.clear()
            cache[key] = state
    return state


def get_multi_analysis_state(db: Session, *, ontology_id: str, release_id: str,
                             tables: list[Any], goal: str,
                             joins: tuple[Any, ...] = ()) -> AnalysisState | None:
    """Load several published tables consistently and analyze each source."""
    ordered = sorted(tables, key=lambda table: str(getattr(table, "name", "")))
    if not ordered:
        return None
    entity_ids = tuple(str(getattr(table, "entity_id", "")) for table in ordered)
    before = [
        _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id)
        for entity_id in entity_ids
    ]
    track_revision = all(token is not None for token in before)
    revision_token = "|".join(before) if track_revision else ""
    key = None
    cache = None
    if track_revision:
        table_token = "|".join(f"{getattr(table, 'name', '')}:{getattr(table, 'entity_id', '')}"
                               for table in ordered)
        key = (ontology_id, release_id, table_token, goal.strip(), revision_token)
        engine = _engine_key(db)
        with _ANALYSIS_LOCK:
            cache = _ANALYSIS_CACHES.get(engine)
            if cache is None:
                cache = {}
                _ANALYSIS_CACHES[engine] = cache
            existing = cache.get(key)
        if existing is not None:
            after = [
                _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id)
                for entity_id in entity_ids
            ]
            return existing if after == before else None
    frames: dict[str, pd.DataFrame] = {}
    try:
        for table in ordered:
            frame = load_table_frame(db, ontology_id=ontology_id, entity_id=table.entity_id)
            if frame.empty:
                continue
            frames[str(getattr(table, "name", table.entity_id))] = frame
    except AnalysisTooLarge:
        return None
    if not frames:
        return None
    if track_revision:
        after = [
            _instance_revision_token(db, ontology_id=ontology_id, entity_id=entity_id)
            for entity_id in entity_ids
        ]
        if after != before:
            return None
    table_map = {str(getattr(table, "name", "")): table for table in ordered}
    state = build_multi_analysis(frames, goal, tables=table_map, joins=joins, release_id=release_id)
    if state is None:
        return None
    if track_revision:
        with _ANALYSIS_LOCK:
            if len(cache) > 256:
                cache.clear()
            cache[key] = state
    return state

__all__ = [
    "AnalysisBinding", "AnalysisState", "DenominatorBinding", "FilterBinding",
    "MetricBinding", "analyze_followup_state", "build_analysis",
    "build_analysis_binding", "build_multi_analysis", "followup_questions",
    "generate_findings", "generate_goal_bound_findings", "metric_consistency_issues",
    "select_summary_evidence", "summary_is_grounded", "validate_binding_semantics",
]
