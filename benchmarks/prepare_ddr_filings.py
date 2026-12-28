"""Add source-verbatim 10-K narrative paragraphs to a copy of the DDR SQLite database.

The original benchmark database is only read; a completed copy receives a
``filing_paragraphs`` table keyed by CIK so the benchmark publication and
governed ontology query path can retrieve narrative evidence.  No QA file is
read here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

MAX_CHUNK_CHARS = 1600
CHUNK_OVERLAP = 200
_SECTION = re.compile(r"^item\s+(\d+[a-z]?)\.\s+(.+)$", re.I)
_NORMALIZE = re.compile(r"\s+")


def _text(value: str) -> str:
    return _NORMALIZE.sub(" ", value.replace("\xa0", " ")).strip()


def _split_chunks(text: str) -> list[tuple[int, int, str]]:
    if len(text) <= MAX_CHUNK_CHARS:
        return [(0, len(text), text)]
    chunks: list[tuple[int, int, str]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + MAX_CHUNK_CHARS)
        if end < len(text):
            # Prefer a sentence or whitespace boundary near the limit.
            cut = max(text.rfind(". ", start + MAX_CHUNK_CHARS // 2, end),
                      text.rfind(" ", start + MAX_CHUNK_CHARS // 2, end))
            if cut > start:
                end = cut + 1
        snippet = text[start:end].strip()
        if snippet:
            chunks.append((start, end, snippet))
        if end >= len(text):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


def _extract_paragraphs(path: Path) -> list[dict[str, Any]]:
    soup = BeautifulSoup(path.read_text(errors="ignore"), "html.parser")
    paragraphs: list[dict[str, Any]] = []
    seen: set[str] = set()
    section = "filing"
    for div_index, div in enumerate(soup.find_all("div")):
        text = _text(div.get_text(" ", strip=True))
        if not text:
            continue
        match = _SECTION.match(text)
        if match and len(text) <= 160:
            section = f"item_{match.group(1).lower()}"
            continue
        if len(text) < 90 or len(text) > 9000 or text in seen:
            continue
        seen.add(text)
        paragraphs.append({
            "section": section,
            "source_div_index": div_index,
            "paragraph_index": len(paragraphs),
            "chunks": _split_chunks(text),
        })
    return paragraphs


def _source_metadata(connection: sqlite3.Connection, cik: str,
                     accession: str) -> dict[str, str]:
    row = connection.execute(
        "SELECT filing_date, report_date, form FROM filings "
        "WHERE cik = ? AND accession_number = ?",
        (cik, accession),
    ).fetchone()
    if row is None:
        raise ValueError(f"filing metadata missing for CIK {cik} accession {accession}")
    form = str(row[2] or "")
    if form.upper() != "10-K":
        raise ValueError(f"expected a 10-K filing, got {form} for {cik} {accession}")
    return {
        "filing_date": str(row[0] or ""),
        "report_date": str(row[1] or ""),
        "form": form,
    }


def prepare(source_db: Path, filings_dir: Path, output_db: Path,
            manifest_path: Path | None = None) -> dict[str, Any]:
    files = sorted(filings_dir.glob("*.html"))
    if not files:
        raise ValueError(f"no HTML filings found in {filings_dir}")
    output_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_db, output_db)
    source = sqlite3.connect(f"file:{source_db.resolve()}?mode=ro", uri=True)
    target = sqlite3.connect(output_db)
    total_rows = 0
    companies: list[dict[str, Any]] = []
    try:
        target.execute("DROP TABLE IF EXISTS filing_paragraphs")
        target.execute(
            "CREATE TABLE filing_paragraphs ("
            "id INTEGER PRIMARY KEY, cik TEXT NOT NULL, accession_number TEXT NOT NULL, "
            "filing_date TEXT, report_date TEXT, form TEXT, section TEXT, "
            "source_div_index INTEGER, paragraph_index INTEGER, chunk_index INTEGER, "
            "char_start INTEGER, char_end INTEGER, text TEXT NOT NULL, "
            "source_name TEXT NOT NULL, source_sha256 TEXT NOT NULL)"
        )
        for path in files:
            match = re.fullmatch(r"(\d+)_([0-9-]+)\.html", path.name)
            if not match:
                raise ValueError(f"unexpected filing filename: {path.name}")
            cik, accession = match.group(1), match.group(2)
            metadata = _source_metadata(source, cik, accession)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            paragraphs = _extract_paragraphs(path)
            rows = []
            for paragraph in paragraphs:
                for chunk_index, (start, end, snippet) in enumerate(paragraph["chunks"]):
                    rows.append((
                        cik, accession, metadata["filing_date"], metadata["report_date"],
                        metadata["form"], paragraph["section"], paragraph["source_div_index"],
                        paragraph["paragraph_index"], chunk_index, start, end, snippet,
                        path.name, digest,
                    ))
            target.executemany(
                "INSERT INTO filing_paragraphs (cik, accession_number, filing_date, "
                "report_date, form, section, source_div_index, paragraph_index, "
                "chunk_index, char_start, char_end, text, source_name, source_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            total_rows += len(rows)
            companies.append({
                "cik": cik, "accession_number": accession, "source_name": path.name,
                "source_sha256": digest, "paragraphs": len(paragraphs), "chunks": len(rows),
            })
        target.commit()
    finally:
        source.close()
        target.close()
    # Persist the exact completed database hash and provenance outside the DB too.
    output_hash = hashlib.sha256(output_db.read_bytes()).hexdigest()
    manifest = {
        "source_database": str(source_db),
        "source_database_sha256": hashlib.sha256(source_db.read_bytes()).hexdigest(),
        "output_database": str(output_db),
        "output_database_sha256": output_hash,
        "filings_dir": str(filings_dir),
        "table": "filing_paragraphs",
        "rows": total_rows,
        "companies": companies,
    }
    if manifest_path is not None:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.prepare_ddr_filings")
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--filings", type=Path, required=True)
    parser.add_argument("--output-db", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args(argv)
    result = prepare(args.source_db, args.filings, args.output_db, args.manifest)
    print(json.dumps({key: value for key, value in result.items() if key != "companies"},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
