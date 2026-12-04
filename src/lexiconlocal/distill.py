"""Which projects have raw material but no distilled notes, worst first.

DESIGN.md §7 makes distillation lazy on purpose: a project stays
raw-archive-only until it is touched again, and stays semantically searchable
the whole time. That is the right default and this module does not change it.

What it changes is visibility. Surveyed 2026-08-19, 16 of 54 repos had curated
notes and 35 had only raw material -- and nothing anywhere said so. An agent
landing in one of those 35 can *find* things but has to read session
transcripts to learn them, which is the difference between retrieval and
orientation. A backlog turns an implicit gap into a ranked list someone can
decide about.

No target is proposed for how many to distil. That is the operator's call about
where the knowledge is worth the pass.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from pathlib import Path

from . import db as dbmod
from .config import Config
from .projects import load_project_index

#: Half-life, in days, of a project's claim on attention.
#:
#: Volume alone ranks dead giants above live work: an abandoned repo with 9,000
#: archived chunks is not more worth distilling than an active one with 300.
#: Ninety days means a project touched last week outranks an equal-sized one
#: untouched for a quarter, without ever driving an old project's score to zero.
RECENCY_HALF_LIFE_DAYS = 90.0

#: Sources that constitute *distilled* knowledge rather than raw material. A
#: project whose only documents are transcripts has nothing anyone has read.
DISTILLED_SOURCES = {"lexicon", "codex-memory", "claude-memory", "claude-project"}


@dataclass
class BacklogEntry:
    project: str
    documents: int
    chunks: int
    last_activity: str | None
    repo_docs: int
    transcripts: int
    score: float

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "documents": self.documents,
            "chunks": self.chunks,
            "last_activity": self.last_activity,
            "repo_docs": self.repo_docs,
            "transcripts": self.transcripts,
            "score": round(self.score, 1),
        }


def _days_since(iso: str | None) -> float:
    if not iso:
        return 3650.0
    try:
        t = time.mktime(time.strptime(iso[:10], "%Y-%m-%d"))
    except (ValueError, OverflowError):
        return 3650.0
    return max(0.0, (time.time() - t) / 86400.0)


def project_note_dirs(lexicon_root: Path) -> list[Path]:
    """Curated `projects/<name>/` directories.

    Duplicated from `web.notes` rather than imported: `web` is the presentation
    layer and importing it from here inverts the dependency -- and did in fact
    produce a circular import through `web.dashboard`.
    """
    base = lexicon_root / "projects"
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith("."))


def _renames(cfg: Config) -> dict[str, set[str]]:
    """Current name (lowered) -> the historical names that mean the same project."""
    out: dict[str, set[str]] = {}
    for old, current in (cfg.historical_aliases or {}).items():
        out.setdefault(str(current).strip().lower(), set()).add(str(old).strip().lower())
    return out


def distilled_projects(cfg: Config) -> set[str]:
    """Projects that already have `projects/<name>/` notes, plus their old names.

    Only *declared renames* are folded in: the `historical_aliases` table in
    `config.yaml`, which exists precisely to record "this is the same project
    under a name it used to have". A project indexed under an old name really
    is distilled once its current name has notes, and listing it forever would
    make the backlog wrong in the one way that makes people stop reading it.

    What is deliberately **not** folded in is `INDEX.md` alias resolution. That
    map also carries *lineage* -- predecessors, spikes, POCs, false starts and
    sub-missions -- named in a family row's prose because they are related
    work, not the same work. Resolving through it let one distilled sibling
    swallow its whole family, and did so silently: projects with real material
    simply never appeared, including the spikes that sit between a rebuild and
    the thing it replaced.

    That is backwards for how the material is actually produced. A rebuild from
    scratch is a different body of learning from its predecessor -- the reason
    it was rebuilt is itself the knowledge -- and a sub-mission spun out of a
    parent project has its own dead ends. Each earns its own notes. Where a
    judgement to merge two names is genuinely made, it is declared in
    `historical_aliases` and reported by :func:`alias_suppressions`.
    """
    renames = _renames(cfg)
    have: set[str] = set()
    for pdir in project_note_dirs(cfg.lexicon_root):
        name = pdir.name.lower()
        have.add(name)
        have |= renames.get(name, set())
    return have


@dataclass
class Suppression:
    """A project the backlog omits, and the declared rename that omits it."""

    project: str
    documents: int
    distilled_as: str

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "documents": self.documents,
            "distilled_as": self.distilled_as,
        }


def alias_suppressions(cfg: Config) -> list[Suppression]:
    """Projects with indexed material that the backlog omits as declared renames.

    Suppression is a judgement -- someone decided two names are one project --
    and a judgement that cannot be seen cannot be corrected. This is the
    backlog's version of the rule that `report` must distinguish "nothing new"
    from "importer broke": a wrong entry in `historical_aliases` would
    otherwise show up as a project that simply never appears, which is
    indistinguishable from having nothing to say about it.

    The list is short by construction -- it can only contain declared renames
    -- so it stays checkable at a glance.
    """
    renames = {
        str(old).strip().lower(): str(current).strip()
        for old, current in (cfg.historical_aliases or {}).items()
    }
    own = {p.name.lower() for p in project_note_dirs(cfg.lexicon_root)}
    have = distilled_projects(cfg)

    conn = dbmod.connect(cfg.db_path, read_only=True)
    try:
        rows = conn.execute(
            """
            SELECT project, COUNT(DISTINCT id) AS documents
            FROM documents
            WHERE project IS NOT NULL AND project <> ''
            GROUP BY project
            """
        ).fetchall()
    finally:
        conn.close()

    out = [
        Suppression(
            project=r["project"],
            documents=int(r["documents"] or 0),
            distilled_as=renames.get(r["project"].lower(), r["project"]),
        )
        for r in rows
        if r["project"].lower() not in own and r["project"].lower() in have
    ]
    out.sort(key=lambda s: (-s.documents, s.project))
    return out


def distillation_backlog(cfg: Config, limit: int | None = None) -> list[BacklogEntry]:
    conn = dbmod.connect(cfg.db_path, read_only=True)
    try:
        rows = conn.execute(
            """
            SELECT d.project                                   AS project,
                   COUNT(DISTINCT d.id)                        AS documents,
                   COUNT(c.id)                                 AS chunks,
                   MAX(d.doc_date)                             AS last_activity,
                   -- COUNT(DISTINCT ... CASE) and not SUM(): the join to
                   -- chunks multiplies each document by its chunk count, so a
                   -- SUM here counts chunks while calling them documents.
                   COUNT(DISTINCT CASE WHEN d.source_type = 'repo-doc'
                                       THEN d.id END)          AS repo_docs,
                   COUNT(DISTINCT CASE WHEN d.source_type = 'transcript'
                                       THEN d.id END)          AS transcripts,
                   COUNT(DISTINCT CASE WHEN d.source_type IN ({distilled})
                                       THEN d.id END)          AS distilled
            FROM documents d LEFT JOIN chunks c ON c.doc_id = d.id
            WHERE d.project IS NOT NULL AND d.project <> ''
            GROUP BY d.project
            """.format(distilled=", ".join(f"'{s}'" for s in sorted(DISTILLED_SOURCES)))
        ).fetchall()
    finally:
        conn.close()

    have = distilled_projects(cfg)
    out: list[BacklogEntry] = []
    for r in rows:
        name = r["project"]
        if name.lower() in have or (r["distilled"] or 0) > 0:
            continue
        days = _days_since(r["last_activity"])
        score = (r["documents"] or 0) * (0.5 ** (days / RECENCY_HALF_LIFE_DAYS))
        out.append(BacklogEntry(
            project=name,
            documents=int(r["documents"] or 0),
            chunks=int(r["chunks"] or 0),
            last_activity=r["last_activity"],
            repo_docs=int(r["repo_docs"] or 0),
            transcripts=int(r["transcripts"] or 0),
            score=score,
        ))
    out.sort(key=lambda e: (-e.score, e.project))
    return out[:limit] if limit else out


#: Days a project's notes may trail activity in its repo before they are
#: reported stale. Zero: a project is stale when something has happened since
#: its notes, full stop. The week this used to be was never a judgement about
#: tolerable drift -- it existed to hide the distillation session's own
#: transcript, which is archived under the project the day the notes are
#: written, and it hid a week of real drift with it. That false positive is
#: now handled precisely (`staleness.sessions_after`), so the cover is gone.
#: Kept as a parameter so a caller can widen it.
STALE_NOTES_DAYS = 0

#: Status values of a `StaleEntry`. UNKNOWN is a first-class answer: a check
#: that could not see the repo must never read as "nothing happened".
STATUS_CURRENT = "current"
STATUS_STALE = "stale"
STATUS_UNKNOWN = "unknown"


def _local_date(dt: datetime) -> str:
    """The calendar date *dt* fell on where the operator is sitting.

    Every timestamp in this module is carried and compared in UTC, which is
    what makes the arithmetic sound. Rendering in UTC is a different matter: a
    commit made at 17:16 in UTC-8 is 01:16 the next day in UTC, so the report
    printed tomorrow's date for work done this evening and read as though the
    probe had lost its grip on time. Dates a person reads are local; the
    instants the code compares stay UTC.
    """
    return dt.astimezone().date().isoformat()


@dataclass
class StaleEntry:
    project: str
    status: str
    notes_date: str | None
    activity_date: str | None
    gap_days: int
    newer_docs: int
    notes_ts: str | None = None
    notes_signal: str | None = None
    commits: int = 0
    sessions: int = 0
    uncommitted: int = 0
    newest_commit: dict | None = None
    repos: list[str] = field(default_factory=list)
    reason: str | None = None
    #: Content-stream files seen since the notes: reported, never counted.
    stream_files: int = 0
    #: When the notes went stale: the first activity after them. The nightly
    #: alert measures how long a project has been behind from here.
    stale_since: str | None = None
    #: Which probe answered: ``git``, ``mtime`` (a plain directory), or
    #: ``documents`` (a project declared to have no repo at all).
    activity_signal: str = "git"

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "status": self.status,
            "notes_date": self.notes_date,
            "activity_date": self.activity_date,
            "gap_days": self.gap_days,
            "newer_docs": self.newer_docs,
            "notes_ts": self.notes_ts,
            "notes_signal": self.notes_signal,
            "commits": self.commits,
            "sessions": self.sessions,
            "uncommitted": self.uncommitted,
            "newest_commit": self.newest_commit,
            "repos": list(self.repos),
            "reason": self.reason,
            "stream_files": self.stream_files,
            "activity_signal": self.activity_signal,
            "stale_since": self.stale_since,
        }

    def summary(self) -> str:
        """One line, in the register of the report: what is behind the notes."""
        if self.status == STATUS_UNKNOWN:
            return f"UNKNOWN -- {self.reason or 'repo unresolved'}"
        parts = [f"{self.commits} commit(s)", f"{self.sessions} session(s)"]
        if self.uncommitted:
            parts.append(f"{self.uncommitted} uncommitted file(s)")
        if self.newer_docs:
            parts.append(f"{self.newer_docs} newer doc(s)")
        text = ", ".join(parts) + f" since the notes ({self.notes_date}, {self.notes_signal})"
        if self.newest_commit:
            text += f"; newest {self.newest_commit['date']} \"{self.newest_commit['subject']}\""
        if self.stream_files:
            text += f"; {self.stream_files} content-stream file(s) captured, not counted"
        if self.activity_signal != "git":
            text += f" [{self.activity_signal} signal: no git history to read]"
        return text


def stale_candidates(cfg: Config) -> dict[str, set[str]]:
    """Notes-dir name -> the index names (itself plus declared old names)."""
    renames = _renames(cfg)
    out: dict[str, set[str]] = {}
    for pdir in project_note_dirs(cfg.lexicon_root):
        name = pdir.name.lower()
        out[pdir.name] = {name} | renames.get(name, set())
    return out


def stale_notes(
    cfg: Config,
    threshold_days: int | None = None,
    limit: int | None = None,
    *,
    project: str | None = None,
    include_current: bool = False,
) -> list[StaleEntry]:
    """Projects whose curated notes have fallen behind their own project.

    `distillation_backlog` sees only projects with *no* notes. A project whose
    notes exist but describe last month is invisible to it, and is the more
    dangerous case: an agent following the convention reads `overview.md`
    first and gets a clean, authoritative, stale answer while the repo and
    the transcripts beside it hold the current one.

    The notes' own date is the data repo's last commit touching them (or the
    mtime of anything not yet committed), and what has happened since is read
    from the project's repo at query time: commits on any local branch,
    uncommitted paths, and sessions that started after the notes. None of it
    is stored -- see `staleness` for why. The three states:

    - ``stale``   -- something happened since the notes; the entry says what.
    - ``current`` -- nothing did. Returned only with *include_current*.
    - ``unknown`` -- the repo could not be found or probed. Always returned:
      a check that cannot see must never read as "nothing happened".

    *project* restricts the sweep to one notes directory, by its name.
    """
    from . import staleness as S

    threshold = STALE_NOTES_DAYS if threshold_days is None else threshold_days
    candidates = stale_candidates(cfg)
    if project is not None:
        wanted = {k for k in candidates if k.lower() == project.lower()}
        candidates = {k: candidates[k] for k in wanted}

    conn = dbmod.connect(cfg.db_path, read_only=True)
    out: list[StaleEntry] = []
    try:
        for pdir_name, names in candidates.items():
            pdir = cfg.lexicon_root / "projects" / pdir_name
            stamp = S.notes_stamp(cfg.lexicon_root, pdir)
            if stamp is None:
                continue  # an empty notes directory has nothing to be behind
            since = stamp.ts
            notes_date = _local_date(since)

            streams = [g for n in names for g in cfg.content_streams.get(n, [])]
            declared_no_repo = bool(names & cfg.no_repo)
            repos = [] if declared_no_repo else S.resolve_repos(cfg, conn, names)
            activities = [
                S.repo_activity(cfg, r, since, streams=streams,
                                repo_prefix=S.repo_prefix(cfg, r))
                for r in repos
            ]
            probed = [a for a in activities if a.error is None]
            failed = [a for a in activities if a.error is not None]

            if not probed and not declared_no_repo:
                reason = ("no repo found for this project" if not repos else
                          "; ".join(f"{a.repo.name}: {a.error}" for a in failed))
                out.append(StaleEntry(
                    pdir_name, STATUS_UNKNOWN, notes_date, None, 0, 0,
                    notes_ts=S._iso(since), notes_signal=stamp.signal,
                    repos=[str(r) for r in repos], reason=reason,
                ))
                continue

            # A declared no-repo project has nothing on disk to account for its
            # documents, so their dates are the signal rather than a duplicate
            # of one git already gave.
            sig = S.sessions_after(conn, names, since, repo_resolved=not declared_no_repo)
            commits = sum(len(a.commits) for a in probed)
            uncommitted = sum(len(a.uncommitted) for a in probed)
            stream_files = sum(a.stream_files for a in probed)
            newest_commits = [a.newest_commit for a in probed if a.newest_commit]
            newest_commit = max(newest_commits, key=lambda c: c.ts) if newest_commits else None

            latest: datetime | None = newest_commit.ts if newest_commit else None
            for a in probed:
                for p in a.uncommitted:
                    m = S._mtime(a.repo / p)
                    if m is not None and (latest is None or m > latest):
                        latest = m
            if sig.newest is not None and (latest is None or sig.newest > latest):
                latest = sig.newest

            firsts = [c.ts for a in probed for c in a.commits]
            firsts += [m for a in probed for p in a.uncommitted
                       if (m := S._mtime(a.repo / p)) is not None]
            if sig.earliest is not None:
                firsts.append(sig.earliest)
            stale_since = S._iso(min(firsts)) if firsts else None

            happened = commits + uncommitted + sig.started_after + sig.newer_docs
            gap = max(0, (latest - since).days) if latest is not None else 0
            reason = None
            if failed:
                reason = "partly probed: " + "; ".join(
                    f"{a.repo.name}: {a.error}" for a in failed)
            activity_signal = ("documents" if declared_no_repo
                               else ("mtime" if any(a.signal == "mtime" for a in probed)
                                     else "git"))
            status = STATUS_STALE if happened and gap >= threshold else STATUS_CURRENT
            if status == STATUS_CURRENT and not include_current:
                continue
            if not happened:
                latest, gap = None, 0
            out.append(StaleEntry(
                pdir_name, status, notes_date,
                _local_date(latest) if latest else None, gap, sig.newer_docs,
                notes_ts=S._iso(since), notes_signal=stamp.signal,
                commits=commits, sessions=sig.started_after, uncommitted=uncommitted,
                newest_commit=(
                    {"date": _local_date(newest_commit.ts),
                     "subject": newest_commit.subject} if newest_commit else None),
                repos=[str(a.repo) for a in probed], reason=reason,
                stream_files=stream_files, activity_signal=activity_signal,
                stale_since=stale_since,
            ))
    finally:
        conn.close()

    order = {STATUS_STALE: 0, STATUS_UNKNOWN: 1, STATUS_CURRENT: 2}
    out.sort(key=lambda e: (order[e.status], -e.gap_days, -(e.commits + e.sessions), e.project))
    return out[:limit] if limit else out


DISTILL_PROMPT = """\
Distill this project's history into the Lexicon. Start with the repo's own
docs (PROJECT_OVERVIEW.md, CONTEXT.md, docs/ mission briefs) — link to them,
don't restate them. Then search lexicon_search and ~/Lexicon/archive/ for
everything related to {project}{aliases}. Create/update
projects/{project}/overview.md, decisions.md, and a backfill entry in log.md
summarizing the project's history: goals, evolution, key decisions and why,
failed approaches and why they failed, current state, open questions. Cite
archive sources. Flag anything uncertain rather than guessing. Then commit."""


def distill_prompt(cfg: Config, project: str) -> str:
    """DESIGN.md §7's prompt, with this project's real aliases filled in."""
    index = load_project_index(cfg.index_md, cfg.historical_aliases)
    others = [a for a in index.resolve(project) if a.lower() != project.lower()]
    aliases = f" (aliases: {', '.join(sorted(others))})" if others else ""
    return DISTILL_PROMPT.format(project=project, aliases=aliases)
