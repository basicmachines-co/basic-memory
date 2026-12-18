"""Opt-in replay of multilingual hybrid rankings. See fixtures/lexical/HYBRID.md."""

import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import BaseModel, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory.repository.embedding_provider_factory import create_embedding_provider
from basic_memory.repository.script_ngrams import script_run_grams, script_runs
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.schemas.search import SearchItemType, SearchQuery, SearchRetrievalMode
from semantic.conftest import SearchCombo, create_search_service, skip_if_needed
from semantic.multilingual_benchmark import (
    benchmark_storage_case,
    embedding_benchmark_config,
    embedding_model_case,
)
from semantic.multilingual_corpus import (
    MULTILINGUAL_CORPUS,
    MultilingualDocument,
    seed_multilingual_documents,
)

pytestmark = [
    pytest.mark.real_embedder,
    pytest.mark.benchmark,
    pytest.mark.skipif(
        os.getenv("BM_HYBRID_BENCHMARK") != "1", reason="requires real multilingual MiniLM"
    ),
]
type EngineFactory = tuple[AsyncEngine, async_sessionmaker[AsyncSession]]
FIXTURES = Path(__file__).parents[1] / "fixtures" / "lexical"


class Lesson(BaseModel):
    title: str
    body: str
    query: str


class Collection(BaseModel):
    locale: str
    lessons: list[Lesson]
    negative: str


@dataclass(frozen=True)
class Prompt:
    text: str
    targets: tuple[str, ...] = ()
    passage: str | None = None

    def rank(self, hits: list[SearchIndexRow]) -> int:
        for position, hit in enumerate(hits, 1):
            if hit.permalink not in self.targets:
                continue
            # The existing long-note cases require the right passage as well as the note.
            if (
                self.passage
                and self.passage not in (hit.matched_chunk_text or "").partition("\n---\n")[0]
            ):
                continue
            return position
        return 0


def corpus(suite: str) -> tuple[list[MultilingualDocument], list[Prompt]]:
    docs: list[MultilingualDocument] = []
    prompts: list[Prompt] = []
    if suite == "control":
        return list(MULTILINGUAL_CORPUS.documents), [
            Prompt(q.text, q.relevant_permalinks, q.required_chunk_text)
            for q in MULTILINGUAL_CORPUS.queries
        ]
    if suite == "excerpts":
        collections = TypeAdapter(list[Collection]).validate_json(
            (FIXTURES / "lessons.json").read_bytes()
        )
        for group in collections:
            for number, lesson in enumerate(group.lessons, 7):
                key = f"{group.locale.lower()}-{number}"
                docs.append(MultilingualDocument(lesson.title, key, group.locale, lesson.body))
                prompts.append(Prompt(lesson.query, (key,)))
            prompts.append(Prompt(group.negative))
        return docs, prompts

    root = Path(os.environ["BM_LESSON_DIR"])
    lessons = (
        "01-introduction-to-genai",
        "02-exploring-and-comparing-different-llms",
        "04-prompt-engineering-fundamentals",
    )
    filename = "passage_queries.json" if suite == "passage" else "full_queries.json"
    questions = TypeAdapter(dict[str, list[str]]).validate_json((FIXTURES / filename).read_bytes())
    for locale, queries in questions.items():
        for lesson, query in zip(lessons, queries, strict=True):
            body = (root / locale / lesson / "README.md").read_text(encoding="utf-8")
            key = f"{locale.lower()}-{lesson[:2]}"
            docs.append(MultilingualDocument(body.splitlines()[0].strip("# "), key, locale, body))
            prompts.append(Prompt(query, (key,)))
    if suite == "passage":
        return docs, prompts
    prompts.extend(
        Prompt(text)
        for text in (
            "東京の明日の天気予報",
            "上海酒店退款政策",
            "台北捷運首班車時間",
            "ဘတ်စ်ကားအချိန်ဇယား",
        )
    )
    return docs, prompts


def bigrams(text: str) -> set[str]:
    return {gram for run in script_runs(text) if len(run) > 1 for gram in script_run_grams(run)}


def replay(hits: list[SearchIndexRow], text: str, *, include_chunk: bool) -> list[SearchIndexRow]:
    """Rescore a fixed top ten without fetching data or admitting extra hits."""
    grams = bigrams(text)
    if len(grams) < 3:
        return hits

    def score(hit: SearchIndexRow) -> float:
        evidence = bigrams(hit.title or "")
        if include_chunk:
            evidence.update(bigrams(hit.matched_chunk_text or ""))
        return (hit.score or 0.0) + 0.2 * len(grams & evidence) / len(grams)

    return sorted(hits, key=score, reverse=True)


def trigrams(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFC", text.casefold())
    return {word[i : i + 3] for word in normalized.split() for i in range(len(word) - 2)}


def best_passage(hits: list[SearchIndexRow], text: str) -> list[SearchIndexRow]:
    """Reward evidence concentrated in one field, using the same rule for every script."""
    grams = trigrams(text)
    if len(grams) < 3:
        return hits

    def score(hit: SearchIndexRow) -> float:
        passages = (hit.matched_chunk_text or "").split("\n---\n")
        overlap = max(len(grams & trigrams(part)) for part in [hit.title or "", *passages])
        return (hit.score or 0.0) + 0.2 * overlap / len(grams)

    return sorted(hits, key=score, reverse=True)


@pytest.fixture
def hybrid_engine(request: pytest.FixtureRequest) -> EngineFactory | None:
    backend = os.getenv("BASIC_MEMORY_MULTILINGUAL_BACKEND", "sqlite")
    if backend not in ("sqlite", "postgres"):
        raise ValueError("Use sqlite or postgres for hybrid replay")
    return request.getfixturevalue(f"{backend}_engine_factory")


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["control", "excerpts", "full", "passage"])
async def test_hybrid_phrase_replay(
    suite: str, hybrid_engine: EngineFactory | None, tmp_path: Path
) -> None:
    if suite in ("full", "passage") and not os.getenv("BM_LESSON_DIR"):
        pytest.skip("Set BM_LESSON_DIR to the pinned translations directory")
    if hybrid_engine is None:
        pytest.skip("Selected database unavailable")
    model = embedding_model_case("multilingual-minilm")
    store = benchmark_storage_case(os.getenv("BASIC_MEMORY_MULTILINGUAL_BACKEND", "sqlite"))
    combo = SearchCombo(store.key, store.database_backend, "fastembed", model.dimensions)
    skip_if_needed(combo)
    config = embedding_benchmark_config(model, store)
    service = await create_search_service(
        hybrid_engine,
        combo,
        tmp_path,
        embedding_provider=create_embedding_provider(config),
        benchmark_config=config,
    )
    docs, prompts = corpus(suite)
    await seed_multilingual_documents(service, docs)
    floor = config.resolved_semantic_min_similarity()
    for threshold in (0.0, floor, 0.55):
        ranks: dict[str, list[int]] = {"hybrid": [], "title": [], "chunk": [], "best": []}
        topic_first = dict.fromkeys(ranks, 0)
        negative_hits = 0
        for prompt in prompts:
            hits = await service.search(
                SearchQuery(
                    text=prompt.text,
                    entity_types=[SearchItemType.ENTITY],
                    retrieval_mode=SearchRetrievalMode.HYBRID,
                    min_similarity=threshold,
                ),
                limit=10,
            )
            if not prompt.targets:
                negative_hits += bool(hits)
                continue
            # Lesson keys end in the lesson number. Count any translation separately
            # so a better language match cannot look like a newly discovered topic.
            topic = prompt
            if suite != "control":
                suffix = "-" + prompt.targets[0].rsplit("-", 1)[1]
                translations = tuple(d.permalink for d in docs if d.permalink.endswith(suffix))
                topic = Prompt(prompt.text, translations)
            for mode, ordered in (
                ("hybrid", hits),
                ("title", replay(hits, prompt.text, include_chunk=False)),
                ("chunk", replay(hits, prompt.text, include_chunk=True)),
                ("best", best_passage(hits, prompt.text)),
            ):
                ranks[mode].append(prompt.rank(ordered))
                topic_first[mode] += topic.rank(ordered) == 1
        assert any(ranks["hybrid"]), "No relevant results. Check the model and vector index."
        for mode, values in ranks.items():
            print(
                "HYBRID",
                json.dumps(
                    dict(
                        suite=suite,
                        backend=store.key,
                        threshold=threshold,
                        mode=mode,
                        positives=len(values),
                        first=values.count(1),
                        topic_first=topic_first[mode],
                        top5=sum(0 < r <= 5 for r in values),
                        absent=values.count(0),
                        lost_first=sum(
                            a == 1 and b != 1 for a, b in zip(ranks["hybrid"], values, strict=True)
                        ),
                        negative_hits=negative_hits,
                        negatives=len(prompts) - len(values),
                        ranks=values,
                    )
                ),
                flush=True,
            )
