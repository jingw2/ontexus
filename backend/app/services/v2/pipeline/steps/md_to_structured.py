"""Markdown → 结构化 JSON 提取 Step"""
from __future__ import annotations
import json
import re
import logging
import hashlib
from app.services.v2.pipeline.base import PipelineStep, PipelineContext

logger = logging.getLogger(__name__)


# Keep the prompt below the provider context limit while retaining enough
# overlap for a fact split over two paragraphs to occur in one segment.  The
# returned offsets are offsets into the converted document, so citations can
# point back to the exact extracted text instead of an arbitrary prompt slice.
LLM_CHUNK_CHARS = 3600
LLM_CHUNK_OVERLAP = 400


def _text_segments(text: str, *, max_chars: int = LLM_CHUNK_CHARS,
                   overlap: int = LLM_CHUNK_OVERLAP) -> list[dict[str, object]]:
    """Split text at a nearby line boundary and keep stable source offsets."""
    if not text:
        return []
    if max_chars <= 0 or len(text) <= max_chars:
        return [{"text": text, "start": 0, "end": len(text)}]
    overlap = max(0, min(overlap, max_chars - 1))
    segments: list[dict[str, object]] = []
    start = 0
    while start < len(text):
        hard_end = min(len(text), start + max_chars)
        end = hard_end
        if hard_end < len(text):
            boundary = text.rfind("\n", start + max_chars // 2, hard_end)
            if boundary > start:
                end = boundary + 1
        if end <= start:
            end = hard_end
        segments.append({"text": text[start:end], "start": start, "end": end})
        if end >= len(text):
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return segments


def _get_first_model(model_id: str | None = None):
    """返回 DB 中可用的 LLM 模型配置"""
    try:
        from app.services.model_config_selector import select_llm_model_config
        return select_llm_model_config(
            model_id=model_id,
            purpose_tags=("结构化提取", "结构化抽取", "LLM结构化", "llm_structurize"),
            allow_vlm=False,
        )
    except Exception:
        return None


def _call_with_model(model_config, messages: list[dict]) -> str | None:
    """使用用户配置的模型调用 LLM"""
    if not model_config:
        return None
    try:
        from app.services.llm_service import _call_llm
        from app.services.model_config_selector import llm_call_kwargs
        call_kwargs = llm_call_kwargs(model_config)
        if not call_kwargs:
            return None
        return _call_llm(
            **call_kwargs,
            messages=messages,
        )
    except Exception as e:
        logger.info(f"LLM call failed: {e}")
        return None


class MarkdownToStructuredStep(PipelineStep):
    """
    从 Markdown 文本提取结构化字段。

    spec 选项:
      target_schema: dict  — 提取字段定义 {field_name: "description"}（缺省则自动推断）
      model_id: str        — 使用的 LLM 模型 ID
      prompt_template: str — 自定义提示词

    input:  row 含 "markdown_text" 字段
    output: 增加结构化字段 + extraction_method 字段
    """

    EXTRACT_PROMPT = """请从以下文档中提取下列字段。只返回 JSON。

字段列表:
{schema}

文档:
{text}

输出格式 (仅 JSON, 不要解释):
{{"field1": "value1", "field2": "value2"}}"""

    AUTO_SCHEMA_PROMPT = """请分析以下文档, 提取对该文档类型最有用的结构化记录。
每条记录应对应文档中的一行、一条规则、一个章节、一个条目或一个事件。
字段名用英文 snake_case, 值只包含文档中实际存在的内容。

文档:
{text}

输出格式 (仅 JSON, 不要解释):
{{"records": [{{"record_id": "stable_id", "row_type": "table_row|rule|section|item", "field1": "extracted_value1"}}]}}"""

    @staticmethod
    def _coverage(total: int = 0) -> dict:
        return {
            "unit": "converted_markdown_segment",
            "total": total,
            "processed": 0,
            "failed": 0,
            "failed_ranges": [],
            "complete": total == 0,
        }

    @staticmethod
    def _failed_range(row: dict, segment_index: int, segment: dict, reason: str) -> dict:
        return {
            "source_file": row.get("source_file") or row.get("filename") or "document",
            "segment": segment_index,
            "source_char_start": int(segment["start"]),
            "source_char_end": int(segment["end"]),
            "source_coordinate_space": "converted_markdown_chars",
            "reason": reason,
        }

    def run(self, ctx: PipelineContext, data: list[dict]) -> list[dict]:
        spec = ctx.spec.get("md_to_structured", {})
        target_schema = spec.get("target_schema", {})
        model_id = spec.get("model_id", "")

        model_config = _get_first_model(model_id)

        # 无 target_schema 时自动推断或规则提取
        if not target_schema:
            if not spec.get("auto_extract") and not spec.get("rule_based"):
                ctx.meta["md_to_structured"] = {
                    "method": "passthrough", "processed": len(data), "success": len(data)
                }
                return data
            sample_md = next((r.get("markdown_text", "") for r in data if r.get("markdown_text")), "")
            if sample_md and model_config and spec.get("auto_extract"):
                # 尝试 LLM 自动提取
                result = self._auto_extract_with_llm(data, model_config)
                if result:
                    ctx.meta["md_to_structured"] = {
                        "method": "llm_auto", "processed": len(data), "success": len(result),
                        "coverage": getattr(self, "_last_auto_coverage", self._coverage()),
                    }
                    if spec.get("llm_enrich") and model_config:
                        result = self._llm_enrich_rows(result, model_config, spec)
                        ctx.meta["md_to_structured"]["method"] = "llm_auto+enrich"
                    return result
            # 规则提取（确定性）
            result = self._rule_based_extract(data, ctx)
            # 方案三：规则提取后可选 LLM 语义增强
            if spec.get("llm_enrich") and model_config:
                result = self._llm_enrich_rows(result, model_config, spec)
                ctx.meta["md_to_structured"]["method"] = "rule_based+enrich"
            return result

        # 有 target_schema 时 LLM 按字段提取
        result, success = [], 0
        row_coverages = []
        for row in data:
            md_text = row.get("markdown_text", "")
            if not md_text:
                result.append(row)
                continue
            try:
                self._current_source_file = row.get("source_file") or row.get("filename") or "document"
                extracted = self._extract(md_text, target_schema, model_config)
                row = dict(row)
                row.update(extracted)
                row["extraction_method"] = "llm_schema"
                coverage = dict(getattr(self, "_last_extract_coverage", self._coverage()))
                row["extraction_coverage"] = coverage
                row["structured_extraction_ok"] = bool(coverage["complete"])
                row_coverages.append(coverage)
                if coverage["complete"]:
                    success += 1
            except Exception as e:
                logger.warning(f"MarkdownToStructured failed: {e}")
                row = dict(row)
                row["structured_extraction_ok"] = False
                # Keep provider responses, URLs, local paths, and other
                # exception details out of persisted processing artifacts.
                # The full exception remains available in the server log.
                row["structured_extraction_error"] = type(e).__name__
                failed = self._coverage(1)
                failed["processed"] = 0
                failed["failed"] = 1
                failed["failed_ranges"] = [{
                    "source_file": row.get("source_file") or row.get("filename") or "document",
                    "segment": 1,
                    "source_char_start": 0,
                    "source_char_end": len(md_text),
                    "source_coordinate_space": "converted_markdown_chars",
                    "reason": "extract_exception",
                }]
                failed["complete"] = False
                row["extraction_coverage"] = failed
                row_coverages.append(failed)
            result.append(row)

        aggregate = self._coverage(sum(item["total"] for item in row_coverages))
        aggregate["processed"] = sum(item["processed"] for item in row_coverages)
        aggregate["failed"] = sum(item["failed"] for item in row_coverages)
        aggregate["failed_ranges"] = [r for item in row_coverages for r in item["failed_ranges"]]
        aggregate["complete"] = aggregate["failed"] == 0
        ctx.meta["md_to_structured"] = {
            "method": "llm_schema",
            "processed": len(data),
            "success": success,
            "schema_fields": list(target_schema.keys()),
            "coverage": aggregate,
        }
        return result

    # ── LLM 自动提取（无 target_schema 时）─────────────────────────────────

    def _auto_extract_with_llm(self, data: list[dict], model_config) -> list[dict] | None:
        """按有重叠的原文片段请求 LLM，并合并重复事件。"""
        result = []
        aggregate = self._coverage()
        for row in data:
            md = row.get("markdown_text", "")
            if not md:
                result.append(row)
                continue
            segments = _text_segments(str(md))
            aggregate["total"] += len(segments)
            row_results: list[dict] = []
            seen: dict[str, list[int]] = {}
            row_failures: list[dict] = []
            for segment_index, segment in enumerate(segments, start=1):
                segment_text = str(segment["text"])
                resp = _call_with_model(model_config, [
                    {"role": "system", "content": "You are a structured data extraction expert. Return valid JSON only."},
                    {"role": "user", "content": self.AUTO_SCHEMA_PROMPT.format(text=segment_text)},
                ])
                if resp is None:
                    row_failures.append(self._failed_range(row, segment_index, segment, "model_call_failed"))
                    continue
                try:
                    text = resp.strip()
                    if "```" in text:
                        text = re.search(r'```(?:json)?\s*([\s\S]+?)```', text)
                        text = text.group(1).strip() if text else resp
                    extracted = json.loads(text)
                    if isinstance(extracted, dict) and isinstance(extracted.get("records"), list):
                        records = extracted["records"]
                    else:
                        records = extracted if isinstance(extracted, list) else [extracted]
                    aggregate["processed"] += 1
                    for idx, item in enumerate(records):
                        if not isinstance(item, dict):
                            continue
                        # The model may see the same event in the overlap. Use
                        # its stable id when present, otherwise the normalized
                        # record itself, so an overlap emits one event.
                        normalized_item = {key: value for key, value in item.items() if key != "record_id"}
                        normalized = json.dumps(normalized_item, ensure_ascii=False, sort_keys=True, default=str)
                        key = hashlib.sha256(normalized.encode()).hexdigest()
                        duplicate_index = None
                        for prior_index in seen.get(key, []):
                            prior = row_results[prior_index]
                            # Only an overlapping prompt window can create a
                            # duplicate event. Identical facts in separate
                            # non-overlapping sections remain separate records.
                            if (int(segment["start"]) < prior["source_char_end"] and
                                    int(segment["end"]) > prior["source_char_start"]):
                                duplicate_index = prior_index
                                break
                        if duplicate_index is not None:
                            prior = row_results[duplicate_index]
                            prior["source_char_start"] = min(prior["source_char_start"], int(segment["start"]))
                            prior["source_char_end"] = max(prior["source_char_end"], int(segment["end"]))
                            continue
                        out = dict(row)
                        out.update({str(k): str(v) for k, v in item.items()})
                        default_id = f"{row.get('filename') or row.get('source_file') or 'doc'}:llm:{segment_index}:{idx + 1}"
                        record_id = str(out.get("record_id") or default_id)
                        if any(str(existing.get("record_id")) == record_id for existing in row_results):
                            record_id = f"{record_id}:segment-{segment_index}"
                        out["record_id"] = record_id
                        out["extraction_method"] = "llm_auto"
                        out["source_char_start"] = int(segment["start"])
                        out["source_char_end"] = int(segment["end"])
                        out["source_segment"] = segment_index
                        out["source_segment_count"] = len(segments)
                        out["source_coordinate_space"] = "converted_markdown_chars"
                        seen.setdefault(key, []).append(len(row_results))
                        row_results.append(out)
                    continue
                except Exception:
                    # Keep a source row so a malformed model response is
                    # visible to the completeness report instead of silently
                    # turning a long document into zero records.
                    row_failures.append(self._failed_range(row, segment_index, segment, "invalid_json"))
                    continue
            aggregate["failed"] += len(row_failures)
            aggregate["failed_ranges"].extend(row_failures)
            if row_results:
                if row_failures:
                    row_coverage = self._coverage(len(segments))
                    row_coverage["processed"] = len(segments) - len(row_failures)
                    row_coverage["failed"] = len(row_failures)
                    row_coverage["failed_ranges"] = row_failures
                    row_coverage["complete"] = False
                    for output in row_results:
                        output["extraction_coverage"] = row_coverage
                result.extend(row_results)
            else:
                fallback = dict(row)
                fallback["extraction_method"] = "llm_auto_parse_error"
                fallback["source_char_start"] = 0
                fallback["source_char_end"] = len(md)
                fallback["source_segment_count"] = len(segments)
                fallback["extraction_coverage"] = {
                    "unit": "converted_markdown_segment",
                    "total": len(segments),
                    "processed": len(segments) - len(row_failures),
                    "failed": len(row_failures),
                    "failed_ranges": row_failures,
                    "complete": not row_failures,
                }
                result.append(fallback)
        aggregate["complete"] = aggregate["failed"] == 0
        self._last_auto_coverage = aggregate
        return result

    # ── LLM 字段提取（有 target_schema 时）─────────────────────────────────

    def _extract(self, md_text: str, schema: dict, model_config) -> dict:
        return self._extract_fields(md_text, schema, model_config)

    def _extract_fields(self, md_text: str, schema: dict, model_config) -> dict:
        """LLM 按 target_schema 提取字段"""
        schema_str = "\n".join(f"- {k}: {v}" for k, v in schema.items())
        merged: dict = {}
        segments = _text_segments(str(md_text))
        coverage = self._coverage(len(segments))
        for segment_index, segment in enumerate(segments, start=1):
            resp = _call_with_model(model_config, [
                {"role": "system", "content": "You are a structured data extraction assistant. Return valid JSON only."},
                {"role": "user", "content": self.EXTRACT_PROMPT.format(schema=schema_str, text=segment["text"])},
            ])
            if resp is None:
                coverage["failed"] += 1
                coverage["failed_ranges"].append(
                    self._failed_range({"filename": getattr(self, "_current_source_file", "document")}, segment_index, segment, "model_call_failed")
                )
                continue
            try:
                text = resp.strip()
                if "```" in text:
                    m = re.search(r'```(?:json)?\s*([\s\S]+?)```', text)
                    text = m.group(1).strip() if m else text
                extracted = json.loads(text)
                if isinstance(extracted, dict):
                    coverage["processed"] += 1
                    for key, value in extracted.items():
                        if key in schema and value not in (None, ""):
                            merged[key] = value
            except Exception:
                coverage["failed"] += 1
                coverage["failed_ranges"].append(
                    self._failed_range({"filename": getattr(self, "_current_source_file", "document")}, segment_index, segment, "invalid_json")
                )
                continue
        coverage["complete"] = coverage["failed"] == 0
        self._last_extract_coverage = coverage
        return {key: merged.get(key, "") for key in schema}

    # ── 规则回退 ────────────────────────────────────────────────────────────

    def _rule_based_extract(self, data: list[dict], ctx: PipelineContext) -> list[dict]:
        """无 LLM 时用正则提取结构化信息 (PRD: 规则/实体/数值检测)"""
        result = []
        skipped_rows = []
        for row in data:
            md = row.get("markdown_text", "")
            if not md:
                skipped_rows.append({
                    "source_file": row.get("source_file") or row.get("filename") or "document",
                    "reason": "missing_markdown_text",
                })
                result.append(row)
                continue

            base = dict(row)
            base.pop("content", None)
            source_file = base.get("source_file") or base.get("filename") or "document"
            doc_summary = md[:200].replace("\n", " ").strip()
            section_titles = re.findall(r'^#{1,6}\s+(.+)$', md, re.MULTILINE)
            common = {
                "source_file": source_file,
                "section_count": len(section_titles),
                "sections": ", ".join(section_titles[:6]),
                "doc_summary": doc_summary,
                "extraction_method": "rule_based",
                "source_text_length": len(md),
                "source_coordinate_space": "converted_markdown_chars",
            }
            start_index = len(result)

            # ① IF-THEN 规则提取 (含 PDF 常见的逗号形式: IF <条件>, <动作>)
            rules = re.findall(
                r'IF\s+(.+?)\s+THEN\s+(.+?)(?=\n|$)',
                md, re.IGNORECASE | re.MULTILINE
            )
            for line in md.splitlines():
                m = re.match(r'^\s*IF\s+([^,，]+?)[,，]\s*(.+)$', line, re.IGNORECASE)
                if m and not re.search(r'\bTHEN\b', line, re.IGNORECASE):
                    rules.append((m.group(1), m.group(2)))
            for idx, (condition, action) in enumerate(rules, start=1):
                out = dict(base)
                out.update(common)
                out.update({
                    "record_id": f"{source_file}:rule:{idx}",
                    "row_type": "rule",
                    "rule_index": idx,
                    "rule_count": len(rules),
                    "condition": condition.strip(),
                    "action": action.strip(),
                })
                result.append(out)

            # ② Markdown 表格拆成结构化行
            table_rows = self._extract_table_records(md, str(source_file))
            for item in table_rows:
                out = dict(base)
                out.update(common)
                out.update(item)
                result.append(out)

            # ②b 定义行提取: Name (qualifier): description
            def_rows = self._extract_definition_records(md, str(source_file))
            for item in def_rows:
                out = dict(base)
                out.update(common)
                out.update(item)
                result.append(out)

            # ③ Markdown/PPTX/DOCX 章节拆行。表格/规则之外仍保留章节语义。
            # Keep every section. A fixed cap here can hide a fact in a late
            # section while the run metadata still claims complete coverage.
            section_rows = self._extract_section_records(md, str(source_file))
            for item in section_rows:
                out = dict(base)
                out.update(common)
                out.update(item)
                result.append(out)

            # ④ 中文企业/组织名提取
            # 按行提取企业名/数值 — 只看该记录自己的文本, 避免文档级字段把每条
            # 记录都连到全部公司 (跨数据集 Link 推断依赖该字段的精确性)
            for out in result[start_index:]:
                self._enrich_record(out)

            if not rules and not table_rows and not def_rows and not section_rows:
                out = dict(base)
                out.update(common)
                out.update({
                    "record_id": f"{source_file}:document:1",
                    "row_type": "document",
                    "rule_count": 0,
                    "document_text": md,
                })
                self._enrich_record(out, extra_text=md)
                result.append(out)

        ctx.meta["md_to_structured"] = {
            "method": "rule_based",
            "processed": len(data),
            "success": len(result),
            "emitted_records": len(result),
            "coverage": {
                "unit": "document",
                "total": len(data),
                "processed": len(data) - len(skipped_rows),
                "failed": 0,
                "skipped": len(skipped_rows),
                "failed_ranges": [],
                "skipped_rows": skipped_rows,
                "complete": not skipped_rows,
            },
        }
        return result

    _RECORD_META_KEYS = {"doc_summary", "sections", "source_file", "filename", "record_id",
                         "row_type", "extraction_method", "storage_uri", "markdown_text",
                         "source_dataset_id", "extraction_strategy"}

    def _enrich_record(self, out: dict, extra_text: str = "") -> None:
        """从记录自身文本提取企业名/数值阈值, 写入 organizations/thresholds 字段"""
        own_text = " ".join(
            str(v) for k, v in out.items()
            if isinstance(v, str) and v and k not in self._RECORD_META_KEYS
        ) + " " + extra_text
        org_names = re.findall(
            r'[一-龥]{2,10}(?:公司|集团|科技|物流|铝业|五金|包装|原材料)', own_text)
        thresholds = re.findall(r'(\d[\d,\.]+)\s*(?:万元?|吨|件|小时|天|%|个月|季度)', own_text)
        if org_names:
            out["organizations"] = ", ".join(list(dict.fromkeys(org_names))[:8])
        if thresholds:
            out["thresholds"] = ", ".join(thresholds[:6])

    def _split_table_cells(self, line: str) -> list[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]

    def _is_table_separator(self, cells: list[str]) -> bool:
        return bool(cells) and all(re.match(r"^:?-{3,}:?$", cell.strip()) for cell in cells)

    def _extract_table_records(self, md: str, source_file: str) -> list[dict]:
        records: list[dict] = []
        lines = md.splitlines()
        current_section = ""
        table_idx = 0
        i = 0
        while i < len(lines):
            heading = re.match(r"^(#{1,6})\s+(.+)$", lines[i])
            if heading:
                current_section = heading.group(2).strip()
                i += 1
                continue
            if lines[i].lstrip().startswith("|") and i + 1 < len(lines):
                header = self._split_table_cells(lines[i])
                separator = self._split_table_cells(lines[i + 1])
                if self._is_table_separator(separator):
                    table_idx += 1
                    i += 2
                    row_idx = 0
                    while i < len(lines) and lines[i].lstrip().startswith("|"):
                        cells = self._split_table_cells(lines[i])
                        if len(cells) == len(header):
                            row_idx += 1
                            out = {
                                "record_id": f"{source_file}:table:{table_idx}:row:{row_idx}",
                                "row_type": "table_row",
                                "table_index": table_idx,
                                "table_row_index": row_idx,
                                "section_title": current_section,
                            }
                            for col_idx, col in enumerate(header):
                                key = col or f"col_{col_idx + 1}"
                                out[key] = cells[col_idx]
                            records.append(out)
                        i += 1
                    continue
            i += 1
        return records

    def _extract_definition_records(self, md: str, source_file: str, limit: int | None = None) -> list[dict]:
        """提取定义行: Name (qualifier): description (PDF/纯文本中常见的实体定义形态)"""
        records: list[dict] = []
        for line in md.splitlines():
            m = re.match(
                r'^([A-Za-z一-龥][\w一-龥 /\-]{0,40}?)\s*[(（]([^)）]{1,40})[)）]\s*[:：]\s*(.+)$',
                line.strip()
            )
            if not m:
                continue
            name, qualifier, desc = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            # 排除步骤行 (Step 1: ...) 与纯数字限定语
            if re.match(r'^(step|阶段|步骤)\s*\d*$', name, re.IGNORECASE):
                continue
            records.append({
                "record_id": f"{source_file}:definition:{len(records) + 1}",
                "row_type": "definition",
                "name": name,
                "qualifier": qualifier,
                "definition": desc,
            })
            if limit is not None and len(records) >= limit:
                break
        return records

    def _extract_section_records(self, md: str, source_file: str, limit: int | None = None) -> list[dict]:
        records: list[dict] = []
        matches = list(re.finditer(r"^(#{1,6})\s+(.+)$", md, flags=re.MULTILINE))
        if not matches:
            # PDF 转出的纯文本没有 # 标题, 尝试用编号标题 (1. Title) 作为章节边界
            # group(2) 为标题, 与 markdown 标题正则保持一致
            matches = [
                m for m in re.finditer(r"^\s*(\d+[\.、)])\s+(\S[^\n]{0,60}?)\s*$", md, flags=re.MULTILINE)
                if not re.match(r"^\s*\d+[\.、)]\s+(IF|Step)\b", m.group(0), re.IGNORECASE)
            ]
        if not matches:
            text = md.strip()
            text_start = md.find(text) if text else 0
            return [{
                "record_id": f"{source_file}:section:1",
                "row_type": "section",
                "section_index": 1,
                "section_title": PathLikeTitle(source_file),
                "section_text": text,
                "source_char_start": max(0, text_start),
                "source_char_end": max(0, text_start) + len(text),
                "source_text_length": len(md),
                "source_coordinate_space": "converted_markdown_chars",
            }] if text else []
        selected_matches = matches if limit is None else matches[:limit]
        for idx, match in enumerate(selected_matches, start=1):
            start = match.end()
            end = matches[idx].start() if idx < len(matches) else len(md)
            raw_text = md[start:end]
            text = raw_text.strip()
            if not text:
                continue
            leading = len(raw_text) - len(raw_text.lstrip())
            trailing = len(raw_text.rstrip())
            records.append({
                "record_id": f"{source_file}:section:{idx}",
                "row_type": "section",
                "section_index": idx,
                "section_title": match.group(2).strip(),
                "section_text": text,
                "source_char_start": start + leading,
                "source_char_end": start + trailing,
                "source_text_length": len(md),
                "source_coordinate_space": "converted_markdown_chars",
            })
        return records


    # ── LLM 语义增强（方案三）────────────────────────────────────────────────

    ENRICH_PROMPT = """你是语义分析专家。以下是从文档中规则提取的结构化记录列表。
请为每条记录补充语义字段，不要修改或删除已有字段的值。

需补充的字段：
{fields_desc}

记录列表（JSON）：
{records_json}

返回相同数量的记录，每条记录包含原有字段和新补充的字段。
格式（仅JSON，不要其他文字）：{{"records": [...]}}"""

    _DEFAULT_ENRICH_FIELDS = {
        "summary": "该记录的核心信息摘要（中文，30字以内）",
        "entity_type": "最贴近的实体类型（KPI指标/业务规则/状态描述/流程步骤/数据记录/其他，单选）",
        "importance": "重要程度（high/medium/low，单选）",
    }

    def _llm_enrich_rows(self, rows: list[dict], model_config, spec: dict) -> list[dict]:
        """规则提取后的 LLM 语义增强：只加新字段，不改原有字段，不改行数。"""
        if not rows:
            return rows

        enrich_fields: dict = spec.get("enrich_fields") or self._DEFAULT_ENRICH_FIELDS
        if isinstance(enrich_fields, list):
            enrich_fields = {f: self._DEFAULT_ENRICH_FIELDS.get(f, f) for f in enrich_fields}

        fields_desc = "\n".join(f"- {k}: {v}" for k, v in enrich_fields.items())
        SKIP = {"markdown_text", "content", "storage_uri"}
        BATCH = 20

        result = list(rows)
        for batch_start in range(0, len(rows), BATCH):
            batch = rows[batch_start: batch_start + BATCH]
            slim_batch = [
                {k: v for k, v in row.items() if k not in SKIP and v not in (None, "")}
                for row in batch
            ]
            try:
                raw = _call_with_model(model_config, [
                    {"role": "system", "content": "你是结构化语义分析专家，输出JSON。"},
                    {"role": "user", "content": self.ENRICH_PROMPT.format(
                        fields_desc=fields_desc,
                        records_json=json.dumps(slim_batch, ensure_ascii=False),
                    )},
                ])
                if not raw:
                    continue
                text = raw.strip()
                if "```" in text:
                    m = re.search(r'```(?:json)?\s*([\s\S]+?)```', text)
                    text = m.group(1).strip() if m else text
                parsed = json.loads(text)
                enriched = parsed.get("records", []) if isinstance(parsed, dict) else parsed
                if not isinstance(enriched, list) or len(enriched) != len(batch):
                    logger.warning(f"LLM enrich returned {len(enriched) if isinstance(enriched,list) else '?'} rows, expected {len(batch)}, skipping batch")
                    continue
                for i, (orig, extra) in enumerate(zip(batch, enriched)):
                    merged = dict(orig)
                    for k, v in (extra or {}).items():
                        if k not in orig:          # 只加新字段，不覆盖原有字段
                            merged[k] = v
                    merged["extraction_method"] = merged.get("extraction_method", "") + "+llm_enrich"
                    result[batch_start + i] = merged
            except Exception as e:
                logger.warning(f"LLM enrich batch failed (non-fatal): {e}")

        return result


def PathLikeTitle(value: str) -> str:
    return str(value).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
