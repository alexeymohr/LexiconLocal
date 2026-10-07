"""Configuration loading for the Lexicon indexer.

The only source of truth is ``~/Lexicon/config.yaml``. Nothing here holds state
that could not be reconstructed from that file plus the Lexicon tree.
"""

from __future__ import annotations

import fnmatch
import re
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path("~/Lexicon/config.yaml").expanduser()

# Extensions indexed from repo source roots and the curated Lexicon notes.
MARKDOWN_SUFFIXES = {".md", ".markdown"}


def _expand(p: str | os.PathLike[str]) -> Path:
    return Path(os.path.expandvars(str(p))).expanduser()


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """A path glob as a regex: ``**`` spans directories, ``*`` and ``?`` do
    not. Anchored at both ends; a leading ``**/`` also matches no directory
    at all, so ``**/data/*.json`` matches ``data/x.json``."""
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(pattern: str, rel_path: str) -> bool:
    return glob_to_regex(pattern).match(rel_path.replace("\\", "/")) is not None


#: Where live transcripts are written by the tools that produce them, paired
#: with where the archive keeps them. Overridable per deployment through
#: `capture_sources` in `config.yaml`; an explicit empty list disables the
#: check entirely.
DEFAULT_CAPTURE_SOURCES: list = [
    ("codex", "~/.codex/sessions", "archive/codex/sessions"),
    ("claude-code", "~/.claude/projects", "archive/claude-code"),
]


@dataclass
class SourceRoot:
    path: Path
    type: str
    #: Short stable label used to qualify project names. The same directory name
    #: exists under two different roots with different content, so a project
    #: identity is (root_label, dir_name), never dir_name alone.
    label: str


@dataclass
class Config:
    path: Path
    schema_version: int
    lexicon_root: Path
    source_roots: list[SourceRoot]
    exclude_dirs: list[str] = field(default_factory=list)
    exclude_files: list[str] = field(default_factory=list)
    #: Globs (relative to a source root) naming JSON files that are documents
    #: rather than config: a generated edition, an export whose records are
    #: the project's output. Nothing else with a .json suffix is indexed.
    json_documents: list[str] = field(default_factory=list)
    #: Live transcript trees to compare against the archive, as
    #: ``(name, live path, archive path relative to lexicon_root)``. Empty
    #: means "probe nothing", which is what a test fixture wants: the default
    #: list points at the operator's real home, and a report built against a
    #: temporary root has no business reading it.
    capture_sources: list = field(default_factory=list)
    #: Notes-dir names (lowered) whose project has no repository anywhere and
    #: never will -- an installed application being documented, a body of work
    #: that lives only as notes. Declared so the staleness check reports them
    #: from their indexed documents alone instead of alarming every night
    #: about a repo that was never going to exist.
    no_repo: set = field(default_factory=set)
    #: Notes-dir name (lowered) -> repo-relative globs of a project's *content
    #: stream*: files that are its output rather than changes to it. They are
    #: indexed and searchable, but their arrival does not make the curated
    #: notes stale, and the staleness check reports them separately.
    content_streams: dict[str, list[str]] = field(default_factory=dict)
    never_index: list[Path] = field(default_factory=list)
    #: Historical project names -> the current project they belong to, e.g. a
    #: repo that was renamed. Old transcripts recorded under the old name stay
    #: findable when filtering on the new one. Keys are matched case-insensitively.
    historical_aliases: dict[str, str] = field(default_factory=dict)

    # ---- derived locations -------------------------------------------------

    @property
    def index_dir(self) -> Path:
        return self.lexicon_root / "index"

    @property
    def db_path(self) -> Path:
        return self.index_dir / "lexicon.sqlite"

    @property
    def archive_dir(self) -> Path:
        return self.lexicon_root / "archive"

    @property
    def notes_dirs(self) -> list[Path]:
        """Curated Lexicon notes (DESIGN.md ingest root 1)."""
        return [self.lexicon_root / "projects", self.lexicon_root / "topics"]

    @property
    def index_md(self) -> Path:
        return self.lexicon_root / "INDEX.md"

    # ---- exclusion rules ---------------------------------------------------

    def is_excluded_dir(self, name: str) -> bool:
        """Match a single directory *name* (not a path) at any depth."""
        return any(fnmatch.fnmatch(name, pat) for pat in self.exclude_dirs)

    def is_excluded_file(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in self.exclude_files)

    def matches_json_document(self, rel_path: str) -> bool:
        """True if *rel_path* (relative to its source root) is a declared
        JSON document."""
        return any(glob_match(g, rel_path) for g in self.json_documents)

    def is_never_indexed(self, path: Path) -> bool:
        """True if *path* lies inside any ``never_index`` root (e.g. private/)."""
        rp = path.resolve() if path.exists() else path
        for banned in self.never_index:
            try:
                rp.relative_to(banned)
                return True
            except ValueError:
                continue
        return False


def load_config(path: Path | None = None) -> Config:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"Lexicon config not found at {cfg_path}. "
            "Phase 1 creates this; the indexer will not guess a layout."
        )
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    lexicon_root = _expand(raw.get("lexicon_root", "~/Lexicon"))

    roots: list[SourceRoot] = []
    used_labels: set[str] = set()
    for entry in raw.get("source_roots") or []:
        p = _expand(entry["path"])
        label = p.name.lower().replace(" ", "-")
        # ~/Documents/Claude/Projects -> "projects" collides conceptually with
        # the Lexicon's own projects/; disambiguate by parent when needed.
        if label in used_labels or label == "projects":
            label = f"{p.parent.name.lower()}-{label}"
        used_labels.add(label)
        roots.append(SourceRoot(path=p, type=entry.get("type", "repos"), label=label))

    return Config(
        path=cfg_path,
        schema_version=int(raw.get("schema_version", 1)),
        lexicon_root=lexicon_root,
        source_roots=roots,
        exclude_dirs=list(raw.get("exclude_dirs") or []),
        exclude_files=list(raw.get("exclude_files") or []),
        json_documents=[str(g) for g in (raw.get("json_documents") or [])],
        capture_sources=[
            (str(e.get("name") or ""), str(e.get("live") or ""), str(e.get("archive") or ""))
            for e in (raw.get("capture_sources") or [])
            if e.get("name") and e.get("live") and e.get("archive")
        ] if raw.get("capture_sources") is not None else list(DEFAULT_CAPTURE_SOURCES),
        no_repo={
            str(n).strip().lower()
            for n in ((raw.get("staleness") or {}).get("no_repo") or [])
            if str(n).strip()
        },
        content_streams={
            str(k).strip().lower(): [str(g) for g in (v or [])]
            for k, v in ((raw.get("staleness") or {}).get("content_streams") or {}).items()
            if str(k).strip()
        },
        never_index=[_expand(p) for p in (raw.get("never_index") or [])],
        historical_aliases={
            str(k).strip().lower(): str(v).strip()
            for k, v in (raw.get("historical_aliases") or {}).items()
            if str(k).strip() and str(v).strip()
        },
    )
