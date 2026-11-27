"""Cross-lingual query translation at the read-tool boundary.

The corpus language decides the target; the translation itself is injected so
these tests never call a model.
"""
from app.services import ontology_tools


def _wire(monkeypatch, corpus_is_cjk: bool):
    monkeypatch.setattr(ontology_tools, "_corpus_is_cjk", lambda db, ontology_id: corpus_is_cjk)
    monkeypatch.setattr(
        ontology_tools, "_translate", lambda db, query, target: f"{query}->{target}"
    )


def test_chinese_query_over_english_corpus_translates_to_english(monkeypatch):
    _wire(monkeypatch, False)
    assert ontology_tools._search_query(None, "o-1", "嗅觉恢复") == "嗅觉恢复->English"


def test_english_query_over_english_corpus_is_unchanged(monkeypatch):
    _wire(monkeypatch, False)
    assert ontology_tools._search_query(None, "o-1", "olfactory recovery") == "olfactory recovery"


def test_english_query_over_chinese_corpus_translates_to_chinese(monkeypatch):
    _wire(monkeypatch, True)
    assert ontology_tools._search_query(None, "o-1", "olfactory recovery") == "olfactory recovery->Chinese"


def test_chinese_query_over_chinese_corpus_is_unchanged(monkeypatch):
    _wire(monkeypatch, True)
    assert ontology_tools._search_query(None, "o-1", "嗅觉恢复") == "嗅觉恢复"


def test_empty_query_is_unchanged(monkeypatch):
    _wire(monkeypatch, False)
    assert ontology_tools._search_query(None, "o-1", "") == ""
