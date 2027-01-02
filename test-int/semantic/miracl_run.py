"""Select a reproducible, language-balanced sample of judged questions."""

import json
import random
from dataclasses import dataclass
from pathlib import Path

from semantic.miracl_load import repository
from semantic.miracl_passages import LANGUAGES

__all__ = ["Topic", "repository", "topics"]


@dataclass(frozen=True)
class Topic:
    key: str
    question: str
    positives: list[str]


def topics(root: Path, count: int) -> list[Topic]:
    rng = random.Random(2433)
    by_language = []
    for lang in LANGUAGES:
        entries = json.loads((root / f"{lang}.json").read_text())
        by_language.append(
            rng.sample([Topic(f"{lang}-{k}", q, pos) for k, (q, pos) in entries.items()], count)
        )
    return [q for group in zip(*by_language, strict=True) for q in group]
