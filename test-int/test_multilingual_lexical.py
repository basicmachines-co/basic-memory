"""Measure lexical recall through the search API. See fixtures/lexical/README.md."""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from httpx import AsyncClient
from pydantic import BaseModel, TypeAdapter

from basic_memory import db
from basic_memory.mcp.clients.search import ScopedSearchClient, SearchClient
from basic_memory.models.project import Project
from basic_memory.repository.script_ngrams import script_run_grams, script_runs
from basic_memory.schemas.search import SearchResult
from basic_memory.services.search_service import SearchService


class Lesson(BaseModel):
    title: str
    body: str
    query: str


class Collection(BaseModel):
    locale: str
    lessons: list[Lesson]
    negative: str


@dataclass(frozen=True)
class Case:
    locale: str
    kind: str
    text: str
    target: str | None


async def index_note(service: SearchService, path: str, title: str, body: str) -> None:
    async with db.scoped_session(service.session_maker) as session:
        entity = await service.entity_repository.create(
            session,
            {
                "title": title,
                "note_type": "note",
                "content_type": "text/markdown",
                "permalink": path.removesuffix(".md"),
                "file_path": path,
            },
        )
    await service.index_entity_data(entity, content=body)


async def seed(service: SearchService) -> list[Case]:
    source = Path(__file__).parent / "fixtures/lexical/lessons.json"
    collections = TypeAdapter(list[Collection]).validate_json(source.read_bytes())
    cases: list[Case] = []
    for group in collections:
        for number, lesson in enumerate(group.lessons, start=7):
            path = f"lessons/{group.locale.lower()}/{number}.md"
            await index_note(service, path, lesson.title, lesson.body)
            cases.append(Case(group.locale, "title", lesson.title, path))
            cases.append(Case(group.locale, "query", lesson.query, path))
        cases.append(Case(group.locale, "negative", group.negative, None))
    return cases


async def search(client: SearchClient, text: str, limit: int) -> list[SearchResult]:
    response = await client.search(
        {"text": text, "retrieval_mode": "fts", "entity_types": ["entity"]}, page_size=limit
    )
    return response.results


def bigrams(text: str) -> set[str]:
    return {gram for run in script_runs(text) if len(run) > 1 for gram in script_run_grams(run)}


async def overlap(client: SearchClient, text: str) -> list[tuple[float, str]]:
    """Benchmark-only retry. Score the route's returned text without consulting the fixture."""
    grams = bigrams(text)
    if not 6 <= len(grams) <= 32 or re.search(r'["*()0-9]|\b(?:AND|OR|NOT)\b', text):
        return []
    words = re.findall("[a-z]+", text.casefold())
    candidates = await search(client, " OR ".join(sorted(grams)), 20)
    scores: list[tuple[float, str]] = []
    for hit in candidates:
        body = f"{hit.title} {hit.content or ''}"
        if all(word in body.casefold() for word in words):
            scores.append((len(grams & bigrams(body)) / len(grams), hit.file_path))
    return sorted(scores, key=lambda pair: pair[0], reverse=True)


@pytest.mark.asyncio
async def test_multilingual_lexical(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    cases = await seed(search_service)
    api = SearchClient(client, test_project.external_id)
    # Freeze the candidate pool across thresholds. An existing result always wins.
    floors = (None, 0.9, 0.85, 0.8, 0.7)
    ranks: dict[float | None, list[int]] = {floor: [] for floor in floors}
    empty = dict.fromkeys(floors, 0)
    false_hits: dict[float | None, list[str]] = {floor: [] for floor in floors}
    print("\nlocale target and rank at baseline / 90% / 85% / 80% / 70% (0 = absent)")
    for case in cases:
        paths = [hit.file_path for hit in await search(api, case.text, 5)]
        if case.kind == "title":
            assert paths[:1] == [case.target], (case, paths)
            continue

        scores = [] if paths else await overlap(api, case.text)
        for floor in floors:
            results = paths
            if not paths and floor is not None:
                results = [path for score, path in scores if score >= floor][:5]
            if case.target is None:
                if results:
                    false_hits[floor].append(case.locale)
                continue
            if not results:
                empty[floor] += 1
            rank = results.index(case.target) + 1 if case.target in results else 0
            ranks[floor].append(rank)
        if case.target:
            print(case.target, *(ranks[floor][-1] for floor in floors))

    print("mode hit@1 hit@5 MRR@5 wrong-first empty negative hits by locale")
    for floor in floors:
        values = ranks[floor]
        first = values.count(1)
        found = sum(bool(rank) for rank in values)
        mrr = sum(1 / rank for rank in values if rank) / len(values)
        print(
            "baseline" if floor is None else floor,
            first,
            found,
            round(mrr, 3),
            len(values) - empty[floor] - first,
            empty[floor],
            false_hits[floor],
        )

    # Allow the production path to improve without freezing today's misses.
    assert len(ranks[None]) == 36
    assert ranks[None].count(1) == 36
    assert set(false_hits[None]) <= {"ko", "en", "ru", "es", "ar", "fr"}
    assert false_hits[0.85] == false_hits[None]


@pytest.mark.asyncio
async def test_sentence_queries_with_insertions(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    # Public queries from #2395 against synthetic notes. Keep these out of the course scores.
    examples = [
        ("福祉事業所の記録をAIで管理する仕組み", "福祉事業所の記録をAIで管理する新しい仕組み"),
        ("大人が生きる力を身につける学び", "大人が生きる力を身につけるための学び"),
        ("各事業の来年の優先順位", "各事業の来年の重点施策と優先順位"),
    ]
    api = SearchClient(client, test_project.external_id)
    for index, (_, body) in enumerate(examples):
        await index_note(search_service, f"notes/{index}.md", f"Note {index}", body)
    await index_note(search_service, "notes/other.md", "Other", examples[0][1].replace("AI", "IT"))
    for index, (query, _) in enumerate(examples):
        paths = [hit.file_path for hit in await search(api, query, 5)]
        print(query, "baseline", paths)
        assert paths[:1] == [f"notes/{index}.md"]
        if index == 0:
            assert "notes/other.md" not in paths


@pytest.mark.asyncio
async def test_unseen_sentences_and_qualifiers(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    # Different topics from the course. The distractor changes a meaningful qualifier.
    examples = [
        ("図書館の来年の開館予定", "図書館の来年の春の開館予定", "図書館の今年の開館予定"),
        ("城市公共交通线路规划", "城市公共交通年度线路规划", "城市公共交通线路规划收费标准"),
        ("如何备份服务器配置文件", "备份服务器配置文件", "备份服务器配置文件价格"),
        ("도서관자료대출안내", "도서관자료온라인대출안내", "도서관자료반납안내"),
        ("การจองที่พักในกรุงเทพ", "การจองที่พักราคาถูกในกรุงเทพ", "การจองที่พักในภูเก็ต"),
    ]
    api = SearchClient(client, test_project.external_id)
    for i, (_, body, _) in enumerate(examples):
        await index_note(search_service, f"travel/{i}.md", f"Example {i}", body)
    for i, (query, _, negative) in enumerate(examples):
        assert [hit.file_path for hit in await search(api, query, 5)] == [f"travel/{i}.md"]
        assert await search(api, negative, 5) == []


@pytest.mark.asyncio
async def test_scoped_retry_pagination_and_strict_precedence(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    api = ScopedSearchClient(client)
    query = {"text": "都市計画の公開資料一覧", "file_path_prefix": "plans/"}
    for directory in ("plans", "excluded"):
        for i in range(2):
            await index_note(
                search_service,
                f"{directory}/{i}.md",
                f"{directory} {i}",
                "都市計画の最新公開資料一覧",
            )
    pages = [
        await api.search(query, project_ids=[test_project.id], page_size=1, page=page)
        for page in (1, 2)
    ]
    assert [page.has_more for page in pages] == [True, False]
    assert {hit.file_path for page in pages for hit in page.results} == {"plans/0.md", "plans/1.md"}

    await index_note(search_service, "plans/exact.md", "Exact", query["text"])
    first = await api.search(query, project_ids=[test_project.id], page_size=1)
    assert [hit.file_path for hit in first.results] == ["plans/exact.md"]
    later = await api.search(query, project_ids=[test_project.id], page_size=1, page=2)
    assert later.results == []


@pytest.mark.asyncio
async def test_common_endpoints_do_not_fill_the_candidate_page(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    # More short matches for the outer bigrams than fit in the bounded retry.
    for i in range(24):
        await index_note(search_service, f"other/{i}.md", f"都市一覧 {i}", "都市の駅一覧")
    await index_note(
        search_service, "long.md", "Plans", "都市計画の最新公開資料一覧\n" + "長い本文" * 1200
    )
    api = SearchClient(client, test_project.external_id)
    hits = await search(api, "都市計画の公開資料一覧", 5)
    assert [hit.file_path for hit in hits] == ["long.md"]


@pytest.mark.asyncio
async def test_grammatical_variants_keep_meaningful_terms(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    examples = [
        ("根据用户偏好来调整通知", "根据用户偏好调整通知", "根据用户偏好不调整通知"),
        ("公開鍵で署名を確認", "公開鍵を使って署名を確認", "秘密鍵で署名を確認"),
        ("顧客データを保護する方法", "顧客データの保護", "顧客データを削除する方法"),
        ("ဝဘ်ဆိုဒ်များ ဖန်တီးနည်း", "ဝဘ်ဆိုဒ်များ ဖန်တီးခြင်း", "ဝဘ်ဆိုဒ်များ ဖန်တီးစျေးနှုန်း"),
    ]
    api = SearchClient(client, test_project.external_id)
    for i, (_, body, _) in enumerate(examples):
        await index_note(search_service, f"variants/{i}.md", f"Variant {i}", body)
    for i, (query, _, negative) in enumerate(examples):
        assert [hit.file_path for hit in await search(api, query, 5)] == [f"variants/{i}.md"]
        assert await search(api, negative, 5) == []


@pytest.mark.asyncio
async def test_topic_must_be_in_title_when_terms_cross_sentences(
    client: AsyncClient, test_project: Project, search_service: SearchService
) -> None:
    api = SearchClient(client, test_project.external_id)
    for i, (topic, connector, detail) in enumerate(
        [("公共交通", "的", "运营时间"), ("図書館資料", "の", "返却手続")]
    ):
        body = f"{topic}。{detail}"
        await index_note(search_service, f"topic/{i}.md", topic, body)
        await index_note(search_service, f"other/{i}.md", "Other", body)
        hits = await search(api, topic + connector + detail, 5)
        assert [hit.file_path for hit in hits] == [f"topic/{i}.md"]
