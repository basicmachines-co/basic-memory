"""Offline checks for the hosted retrieval experiment."""

import json
from pathlib import Path

import pytest

from basic_memory.repository.search_index_row import snippet_length_columns
from semantic.miracl_load import repository
from semantic.miracl_passages import LANGUAGES
from semantic.miracl_run import candidate_projection, quality, topics


def test_balanced_sampling(tmp_path: Path) -> None:
    for lang in LANGUAGES:
        data = {str(i): [f"question {i}", [f"{lang}/{i}"]] for i in range(10)}
        (tmp_path / f"{lang}.json").write_text(json.dumps(data))
    sample = topics(tmp_path, 3)
    assert len({t.key for t in sample}) == 15
    assert [t.key.split("-")[0] for t in sample] == list(LANGUAGES) * 3
    assert sample == topics(tmp_path, 3)


def test_multiple_relevant_passages() -> None:
    assert quality([], ["a"]) == dict(recall=0, mrr=0, ndcg=0)
    result = quality(["b", "a"], ["a", "c"])
    assert result["recall"] == result["mrr"] == 0.5
    assert result["ndcg"] == pytest.approx(0.3868528)
    assert quality(["a", "c"], ["a", "c"])["ndcg"] == 1


def test_only_display_columns_move_to_preview() -> None:
    length = snippet_length_columns("search_index")
    vector = f"SELECT project_id, id, title, permalink, file_path, type, metadata, {length} FROM search_index"
    fts = (
        f"SELECT search_index.project_id, search_index.id, search_index.title, "
        f"search_index.permalink, search_index.file_path, search_index.type, search_index.metadata, {length}, "
        "length(search_index.title) AS score FROM search_index ORDER BY score DESC"
    )
    for sql in (vector, fts):
        assert candidate_projection(sql, 0) == sql
        assert "NULL AS title" not in candidate_projection(sql, 1)
        narrow = candidate_projection(sql, 2)
        for column in ("title", "permalink", "file_path", "metadata", "content_snippet_length"):
            assert f"NULL AS {column}" in narrow
    assert candidate_projection(fts, 2).endswith(
        "length(search_index.title) AS score FROM search_index ORDER BY score DESC"
    )
    preview = "SELECT type, id, substr(content_snippet,1,100) FROM search_index"
    assert "metadata, title, permalink, file_path, substr(" in candidate_projection(preview, 2)


def test_dedicated_database_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BM_BENCH_URL", "postgresql://bench_owner@localhost/other")
    with pytest.raises(ValueError, match="dedicated"):
        repository(tmp_path)


def test_summary_requires_complete_pairs(tmp_path: Path) -> None:
    from semantic.miracl_summary import NAMES, summarize

    log = tmp_path / "bench.log"
    lines = []
    for rep in (0, 1):
        for mode in range(len(NAMES)):
            sample = dict(
                key="zh-1",
                ms=100,
                bytes=50,
                recall=1,
                mrr=1,
                ndcg=1,
                vectors=list(range(mode, 100 + mode)),
                ids=[1],
            )
            server = dict(db_ms=25, hits=12, reads=5, temp_writes=0, calls=3)
            lines.append(
                "BATCH "
                + json.dumps(dict(rep=rep, mode=mode, wall=0.1, server=server, cases=[sample]))
            )
        lines.append(f"MATCH {rep} 0 1 1")
    log.write_text("\n".join(lines))
    rows = summarize(log, 1, 1)
    assert rows[0]["qps"] == 10
    assert rows[4]["overlap"] == 0.96
    log.write_text("\n".join(lines[:-1]))
    with pytest.raises(ValueError, match="Missing paired"):
        summarize(log, 1, 1)


def test_candidate_overlap_and_hybrid_change_are_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from semantic import miracl_quality
    from semantic.miracl_summary import NAMES

    def known(root: Path, count: int) -> dict[str, tuple[set[int], int, float]]:
        assert root == tmp_path and count == 1
        return {lang + "-1": (set(range(100)), 2, 0.51) for lang in LANGUAGES}

    monkeypatch.setattr(miracl_quality, "exact", known)
    log = tmp_path / "sample.log"
    records = []
    for mode in range(len(NAMES)):
        cases = [
            dict(
                key=lang + "-1",
                vectors=list(range(mode, 100 + mode)),
                ids=[3] if mode == 4 else [1],
                hits=1,
                recall=1,
                mrr=1,
                ndcg=1,
                bytes=123,
            )
            for lang in LANGUAGES
        ]
        records.append("BATCH " + json.dumps(dict(mode=mode, rep=0, threshold=0.55, cases=cases)))
    log.write_text("\n".join(records))
    results = miracl_quality.compare(tmp_path, [log], 1)
    assert results[-1]["above_floor"] == 0
    assert results[-1]["exact_top10"] == 5
    assert results[-1]["hybrid_changed"] == 5
    assert results[-2]["hybrid_changed"] == 0
    assert results[-2]["vector_overlap"] == 0.97
