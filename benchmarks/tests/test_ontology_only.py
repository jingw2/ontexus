from pathlib import Path
from benchmarks.runner.bridge import _context_raw_sources


def test_raw_sources_exposed_by_default(monkeypatch):
    monkeypatch.delenv("ONTEXUS_BENCH_ONTOLOGY_ONLY", raising=False)
    assert _context_raw_sources(Path("/tmp/a.db")) == ["/tmp/a.db"]
    assert _context_raw_sources([Path("/tmp/a.csv"), Path("/tmp/b.csv")]) == ["/tmp/a.csv", "/tmp/b.csv"]


def test_ontology_only_hides_raw_sources(monkeypatch):
    monkeypatch.setenv("ONTEXUS_BENCH_ONTOLOGY_ONLY", "1")
    assert _context_raw_sources(Path("/tmp/a.db")) == []
    assert _context_raw_sources([Path("/tmp/a.csv")]) == []
