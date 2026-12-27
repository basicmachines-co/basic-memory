"""Build a local-only Markdown corpus from pinned Project Gutenberg plain texts."""

import argparse
import hashlib
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen


@dataclass(frozen=True)
class Book:
    number: int
    language: str
    sha256: str

    @property
    def url(self) -> str:
        return f"https://www.gutenberg.org/cache/epub/{self.number}/pg{self.number}.txt"


BOOKS = (
    Book(24264, "zh", "ff1526996bf4b81807651921a85e5c1c0f1d1d123c9fa4553057ba6a3ec72011"),
    Book(33307, "ja", "394b2e0e94a2c8cc849a5cfa2ad104d21b97ae10fe162304255f184cf5d04aba"),
    Book(30774, "ru", "46aa60d1dd9d3145748e1040e67c51f212fac3c3e5be6e6096fd0359e99a92a8"),
    Book(37196, "ru", "548791b3cbd9fe1e60f7a4228850fd50b9b5fd743b18c628acdbb120f9ce4214"),
)


def passages(source: str) -> list[str]:
    """Prefer whole lines and bound the size of a single long paragraph."""
    _, start, after = source.partition("*** START")
    body, end, _ = after.partition("*** END")
    if not start or not end:
        raise ValueError("Missing Gutenberg text boundaries")
    body = body.partition("\n")[2].strip()
    parts = []
    while len(body) > 800:
        split = body.rfind("\n", 500, 800)
        if split == -1:
            split = body.rfind(" ", 500, 800)
        if split == -1:
            split = 800
        parts.append(body[:split].strip())
        body = body[split:].strip()
    if body:
        parts.append(body)
    return parts


def prepare(root: Path) -> None:
    cache = root / "raw"
    cache.mkdir(parents=True, exist_ok=True)
    output = root / "world-books"
    if output.exists():
        raise FileExistsError(output)
    for book in BOOKS:
        raw = cache / f"{book.number}.txt"
        if not raw.exists():
            with urlopen(book.url, timeout=60) as response:
                raw.write_bytes(response.read())
        if hashlib.sha256(raw.read_bytes()).hexdigest() != book.sha256:
            raise ValueError(f"Source changed at {book.url}")
    for book in BOOKS:
        raw = cache / f"{book.number}.txt"
        sections = passages(raw.read_text(encoding="utf-8-sig"))
        folder = output / book.language / str(book.number)
        folder.mkdir(parents=True)
        for i, section in enumerate(sections, 1):
            key = f"pg-{book.number}-{i:04d}"
            (folder / f"{key}.md").write_text(
                f"---\ntitle: {key}\npermalink: {key}\nlanguage: {book.language}\n"
                f"source: https://www.gutenberg.org/ebooks/{book.number}\n---\n\n{section}\n",
                encoding="utf-8",
            )
        print(book.number, book.language, len(sections))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    prepare(parser.parse_args().root)
