"""Structured data files as documents.

Some of a project's most important material is not prose in a Markdown file
but records in JSON: a generated edition, an export, a manifest whose
contents *are* the work. The Markdown-only walk cannot see any of it, and a
project whose output is data can look, to the index, like a project that
produces nothing.

Nothing here knows any particular schema. A file is rendered generically:
every string value long enough to carry meaning, in document order, under a
heading per top-level key, with the keys that are plumbing rather than
content (ids, URLs, image geometry, hashes) dropped. The result is Markdown,
so it goes through the same redaction and chunking as every other document
and is searchable the same way. Which files get this treatment is the
operator's call, declared as globs in ``config.yaml`` (``json_documents``),
because almost every JSON file in a repository is a lockfile or a config and
indexing those would be noise.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from ..chunk import KIND_PROSE, chunk_markdown, content_hash
from ..redact import redact
from .base import ParsedDoc

#: A string shorter than this is a label or an enum value, not content.
MIN_TEXT_CHARS = 12

#: Rendered text beyond this is dropped. A JSON file this large is a data
#: dump, not a document; the first part still indexes so the file is
#: findable, and ``extra["truncated"]`` records that it was cut.
MAX_RENDERED_CHARS = 200_000

#: Keys whose values are addressing or geometry, never something a person
#: would search for. Matched against the key alone, case-insensitively.
NOISE_KEYS = re.compile(
    r"^(id|.*_id|uuid|url|.*_url|href|src|slug|hash|.*_hash|checksum|"
    r"image|.*_image|thumbnail|crop_.*|natural_[wh]|width|height|"
    r"lang|locale|timezone|.*_version|.*_timestamp|.*_at|published|"
    r"mime|content_type|type|tier|.*_tier|.*_count|count|total_.*)$",
    re.IGNORECASE,
)

#: Keys that name a record. The first such string at the top level titles the
#: document; inside a list item it leads the bullet.
TITLE_KEYS = ("headline", "title", "name", "subject", "summary")

_DATE_KEYS = ("date", "published_at", "published", "generated_at", "created_at", "updated_at")
_DATE_IN_NAME = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def _is_text(v: object) -> bool:
    return isinstance(v, str) and len(v.strip()) >= MIN_TEXT_CHARS


def _title_key(d: dict) -> str | None:
    """The key that best names *d*, in TITLE_KEYS order: an exact ``headline``
    beats a key merely containing it, and any headline beats a summary."""
    keys = [k for k in d if isinstance(k, str)]
    for t in TITLE_KEYS:
        for k in keys:
            if k.lower() == t and _is_text(d[k]):
                return k
        for k in keys:
            kl = k.lower()
            if t in kl and not NOISE_KEYS.match(kl) and _is_text(d[k]):
                return k
    return None


def _render(value: object, out: list[str], indent: int = 0, skip: str | None = None) -> None:
    pad = "  " * indent
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str) or k == skip or NOISE_KEYS.match(k):
                continue
            if isinstance(v, str):
                if _is_text(v):
                    out.append(f"{pad}{k}: {v.strip()}")
            elif isinstance(v, dict):
                sub: list[str] = []
                _render(v, sub, indent + 1)
                if sub:
                    out.append(f"{pad}{k}:")
                    out.extend(sub)
            elif isinstance(v, list):
                sub = []
                _render_list(v, sub, indent + 1)
                if sub:
                    out.append(f"{pad}{k}:")
                    out.extend(sub)
    elif isinstance(value, list):
        _render_list(value, out, indent)
    elif _is_text(value):
        out.append(f"{pad}{str(value).strip()}")


def _render_list(items: list, out: list[str], indent: int) -> None:
    pad = "  " * indent
    for item in items:
        if isinstance(item, dict):
            tk = _title_key(item)
            if tk is not None:
                out.append(f"{pad}- {item[tk].strip()}")
                _render(item, out, indent + 1, skip=tk)
            else:
                sub: list[str] = []
                _render(item, sub, indent + 1)
                if sub:
                    out.append(f"{pad}-")
                    out.extend(sub)
        elif isinstance(item, list):
            _render_list(item, out, indent + 1)
        elif _is_text(item):
            out.append(f"{pad}- {item.strip()}")


def render_json_document(data: object, fallback_title: str) -> tuple[str, str]:
    """(title, markdown) for a parsed JSON value. Generic; see the module doc."""
    title = fallback_title
    if isinstance(data, dict):
        tk = _title_key(data)
        if tk is not None:
            title = data[tk].strip()
    lines: list[str] = [f"# {title}", ""]
    if isinstance(data, dict):
        for k, v in data.items():
            if not isinstance(k, str) or NOISE_KEYS.match(k):
                continue
            if isinstance(v, str):
                if _is_text(v) and k != (tk if isinstance(data, dict) else None):
                    lines.append(f"{k}: {v.strip()}")
                    lines.append("")
                continue
            body: list[str] = []
            _render(v, body)
            if body:
                lines.append(f"## {k}")
                lines.append("")
                lines.extend(body)
                lines.append("")
    else:
        _render(data, lines)
    return title, "\n".join(lines).rstrip() + "\n"


def _doc_date(data: object, path: Path, mtime: float) -> str:
    m = _DATE_IN_NAME.search(path.name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    if isinstance(data, dict):
        for k in _DATE_KEYS:
            v = data.get(k)
            if isinstance(v, str):
                m2 = re.match(r"(20\d{2}-\d{2}-\d{2})", v)
                if m2:
                    return m2.group(1)
    return datetime.fromtimestamp(mtime, tz=timezone.utc).date().isoformat()


def parse_json_document(
    path: Path,
    *,
    source_type: str,
    project: str | None,
    root: str | None,
) -> ParsedDoc | None:
    """A JSON file as an indexable document, or None when it holds nothing.

    A file that is not valid JSON raises, so the indexer records it as an
    error rather than skipping it silently: a file the operator asked for and
    could not be read is a fact the report must carry.
    """
    try:
        raw = path.read_text(encoding="utf-8")
        stat = path.stat()
    except OSError:
        return None
    if not raw.strip():
        return None
    data = json.loads(raw)  # ValueError propagates: fail loud

    title, text = render_json_document(data, path.stem)
    if text.count("\n") <= 2:
        return None  # a title and nothing under it: ids and counts, no content
    truncated = len(text) > MAX_RENDERED_CHARS
    if truncated:
        text = text[:MAX_RENDERED_CHARS]
    clean, kinds = redact(text)
    chunks = chunk_markdown(clean, KIND_PROSE, 0)
    if not chunks:
        return None
    keys = [k for k in data] if isinstance(data, dict) else []
    return ParsedDoc(
        path=str(path),
        source_type=source_type,
        content_hash=content_hash(clean),
        chunks=chunks,
        project=project,
        root=root,
        doc_date=_doc_date(data, path, stat.st_mtime),
        mtime=stat.st_mtime,
        size=stat.st_size,
        title=title,
        extra={
            "suffix": ".json",
            "format": "json-document",
            "top_level_keys": keys[:40],
            "truncated": truncated,
        },
        redactions=kinds,
    )
