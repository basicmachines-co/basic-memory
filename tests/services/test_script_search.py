"""Guard the plain-text boundary and ordered matching on an empty FTS page."""

import pytest

from basic_memory.schemas.search import SearchQuery, SearchRetrievalMode
from basic_memory.services.script_search import matches_phrase, phrase_units


@pytest.mark.parametrize(
    "query",
    [
        SearchQuery(title="都市計画の公開資料一覧"),
        SearchQuery(text="都市計画の公開資料一覧", retrieval_mode=SearchRetrievalMode.HYBRID),
        SearchQuery(text="都市計画の公開資料一覧", retrieval_mode=SearchRetrievalMode.VECTOR),
        SearchQuery(text="都市計画の公開資料一覧", permalink="notes/plan"),
        SearchQuery(text="フルフィル"),
        SearchQuery(text="資料" * 17),
        SearchQuery(text="資料" * 65),
        SearchQuery(text="都市計画の第３回公開資料"),
        SearchQuery(text="都市計画の第Ⅲ回公開資料"),
        SearchQuery(text="都市計画の公開資料一覧*"),
        SearchQuery(text='"都市計画の公開資料一覧"'),
        SearchQuery(text="都市計画 AND 公開資料一覧"),
        SearchQuery(text="都市計画 公開資料一覧"),
        SearchQuery(text="都市計画/公開資料一覧"),
        SearchQuery(text="application configuration"),
    ],
)
def test_no_sentence_retry(query: SearchQuery) -> None:
    assert phrase_units(query) == ()


def test_gap_preserves_terms_and_sentence_boundaries() -> None:
    units = phrase_units(SearchQuery(text="福祉事業所の記録をAIで管理する仕組み"))
    assert matches_phrase(units, "福祉事業所の記録をAIで安全に管理する仕組み")
    assert not matches_phrase(units, "福祉事業所の記録をITで管理する仕組み")
    assert not matches_phrase(units, "福祉事業所の記録をAIで管理。別の作業をする仕組み")
    assert not matches_phrase(units, "福祉事業所の記録をAIで管理\nする仕組み")
    assert not matches_phrase(units, "福祉事業所の記録をAIで管理" + "例" * 17 + "する仕組み")
    assert not matches_phrase(units, "管理する仕組みと福祉事業所の記録をAIで")


@pytest.mark.parametrize(
    ("query", "candidate"),
    [
        ("系统默认不允许外部访问", "系统默认允许外部访问"),
        ("研究所の来年度予算計画", "研究所の年度予算計画"),
        ("根据计划未来开展培训", "根据计划未开展培训"),
        ("根据用户设置不显示通知", "根据用户设置显示通知"),
        ("根据来年计划调整预算", "根据年计划调整预算"),
        ("根据客户需求来做", "根据客户需求做"),
    ],
)
def test_no_arbitrary_deletion(query: str, candidate: str) -> None:
    units = phrase_units(SearchQuery(text=query))
    assert units
    assert not matches_phrase(units, candidate)
