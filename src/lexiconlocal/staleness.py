"""Query-time probes that say where a project's curated notes stand.

`lexicon distill --stale` used to compare indexed document dates: the newest
curated document against the newest raw one. That is rebuildable, and it is
blind. A release, a reversed decision, a removed feature gate -- none of it
enters the index unless it touched a Markdown file, and the notes stay "fresh"
while describing a version that no longer exists. Worse, the notes' own date
was a file mtime, so any tool that rewrote a note file it did not change made
the project look freshly distilled.

Everything in this module reads at query time and writes nothing to the
database. That is deliberate and load-bearing: the index must stay
rebuildable from the data repo's files alone (`lexicon index --full`), and
a live repo's git history is not one of those files. Caching commit state in
the DB would have closed the blind spot by breaking the invariant that makes
the index disposable. So `report`, the CLI, the MCP server and the SessionEnd
hook each ask git when they need the answer, and the indexer never does.

Three signals, in the order they were found to matter on a real corpus:

1. **Commits** on any local branch after the notes' timestamp, minus the
   "pointer-only" ones (see :func:`is_pointer_only_commit`).
2. **Uncommitted paths** newer than the notes, minus the configured exclusions.
3. **Sessions** whose transcript *started* after the notes' timestamp -- the
   rule that replaced a seven-day threshold (see :func:`sessions_after`).

A project whose repo cannot be found, or whose repo path no longer exists, is
reported as UNKNOWN. A supervision check that cannot see is not one that saw
nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .config import Config, glob_match

#: Seconds any single git invocation may take before it is treated as a
#: failed probe. Every probe degrades to a reported error, never a hang.
GIT_TIMEOUT_S = 10.0

#: Basenames whose change is Lexicon-convention maintenance rather than
#: project work, at any depth. A commit that touches nothing else is noise.
POINTER_BASENAMES = frozenset({"CLAUDE.md", "AGENTS.md"})

#: A directory whose entire subtree is agent configuration, not the project.
POINTER_DIRS = frozenset({".claude"})

#: Source types whose documents live inside the project's repo. When the repo
#: resolved, git accounts for them and their `doc_date` (an mtime fallback that
#: a checkout resets) is not used as a signal.
IN_REPO_SOURCES = frozenset({"repo-doc", "data-doc"})

#: `git status` codes for a path that no longer exists on disk. There is no
#: mtime to compare against the notes, so deletions are not counted; a commit
#: of the deletion will be.
_DELETED_STATUS = {"D"}


# --------------------------------------------------------------------------
# timestamps
# --------------------------------------------------------------------------


def parse_ts(value: str | None) -> datetime | None:
    """An ISO-8601 timestamp (with `Z` or an offset) as an aware UTC datetime.

    A bare date is accepted and treated as midnight UTC, so a document's
    `doc_date` can be compared against a commit's full timestamp.
    """
    if not value:
        return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


# --------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GitResult:
    ok: bool
    out: str
    err: str


def _git(repo: Path, *args: str) -> GitResult:
    """Run git in *repo*; never raises. Missing git, a timeout, a missing
    directory or a non-repo all come back as ``ok=False`` with the reason."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError) as e:
        return GitResult(False, "", str(e))
    return GitResult(proc.returncode == 0, proc.stdout, proc.stderr.strip())


def git_root(path: Path, *, stop_at: Path | None = None) -> Path | None:
    """The main working tree that contains *path*, or None.

    Walks up to the nearest `.git` (a directory, or the file a linked worktree
    carries) and resolves a linked worktree to the repository it belongs to,
    so a document indexed from under `.claude/worktrees/` still names the one
    repo whose branches hold that work. The walk stops at *stop_at* so a
    source root that happens to live inside some larger checkout is never
    mistaken for the project.
    """
    for candidate in [path, *path.parents]:
        if stop_at is not None and candidate == stop_at.parent:
            return None
        marker = candidate / ".git"
        if marker.is_dir():
            return candidate
        if marker.is_file():
            res = _git(candidate, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if res.ok and res.out.strip():
                return Path(res.out.strip()).parent
            return candidate
    return None


# --------------------------------------------------------------------------
# where the notes stand
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NotesStamp:
    """When the curated notes were last *meaningfully* written.

    ``signal`` says which fact produced the timestamp:

    - ``commit`` -- the last commit in the data repo touching the notes dir.
      A touched-but-unchanged file does not move this, which is the point.
    - ``uncommitted`` -- the notes dir has modified or untracked files newer
      than that commit; their mtime is taken. This is the window between a
      distillation pass writing its notes and the nightly sync committing
      them, during which the commit alone would date the notes weeks back
      and flag the project the moment it was distilled.
    - ``mtime`` -- the data repo is not a git repository or the notes are
      untracked; the newest file mtime is all there is.
    """

    ts: datetime
    signal: str


def notes_stamp(lexicon_root: Path, notes_dir: Path) -> NotesStamp | None:
    try:
        rel = notes_dir.relative_to(lexicon_root).as_posix()
    except ValueError:
        rel = None

    committed: datetime | None = None
    if rel is not None:
        res = _git(lexicon_root, "log", "-1", "--format=%cI", "--", f"{rel}/")
        if res.ok:
            committed = parse_ts(res.out.strip())

    dirty: datetime | None = None
    if committed is not None and rel is not None:
        res = _git(lexicon_root, "status", "--porcelain", "--untracked-files=all", "--", f"{rel}/")
        if res.ok:
            for line in res.out.splitlines():
                p = _status_path(line)
                if p is None:
                    continue
                m = _mtime(lexicon_root / p)
                if m is not None and (dirty is None or m > dirty):
                    dirty = m

    if committed is not None:
        if dirty is not None and dirty > committed:
            return NotesStamp(dirty, "uncommitted")
        return NotesStamp(committed, "commit")

    newest: datetime | None = None
    for p in notes_dir.rglob("*"):
        if p.is_file():
            m = _mtime(p)
            if m is not None and (newest is None or m > newest):
                newest = m
    return NotesStamp(newest, "mtime") if newest is not None else None


def _status_path(line: str) -> str | None:
    """The on-disk path from one `git status --porcelain` line, or None for a
    deletion. Renames report the new name."""
    if len(line) < 4:
        return None
    code, rest = line[:2], line[3:]
    if code.strip() in _DELETED_STATUS:
        return None
    if " -> " in rest:
        rest = rest.split(" -> ", 1)[1]
    return rest.strip('"')


# --------------------------------------------------------------------------
# what the project has done since
# --------------------------------------------------------------------------


def is_pointer_only_commit(paths: Iterable[str]) -> bool:
    """True when a commit's changed files are all Lexicon-convention pointers.

    "Add the Lexicon pointer" commits -- `CLAUDE.md`, `AGENTS.md`, anything
    under `.claude/` -- are maintenance the Lexicon itself asked for, not
    project work, and two projects on a real corpus were flagged stale by
    nothing else. A commit that changes no files at all (a merge, listed
    without `-m`) is also not evidence: the commits it merged are counted on
    their own.
    """
    for raw in paths:
        p = raw.strip()
        if not p:
            continue
        parts = p.split("/")
        if parts[-1] in POINTER_BASENAMES:
            continue
        if any(part in POINTER_DIRS for part in parts[:-1]):
            continue
        return False
    return True


def is_excluded_path(cfg: Config, rel_path: str) -> bool:
    """The config's `exclude_dirs` / `exclude_files`, applied to a repo-relative
    path -- the same rules the indexer applies, so an uncommitted `build/`
    artefact or a `.DS_Store` counts for the check exactly as much as it
    counts for the index: not at all."""
    parts = [p for p in rel_path.split("/") if p]
    if not parts:
        return True
    if any(cfg.is_excluded_dir(d) for d in parts[:-1]):
        return True
    if cfg.is_excluded_file(parts[-1]):
        return True
    if parts[-1] in POINTER_BASENAMES or any(d in POINTER_DIRS for d in parts[:-1]):
        return True
    return False


@dataclass
class Commit:
    ts: datetime
    subject: str


@dataclass
class RepoActivity:
    repo: Path
    commits: list[Commit] = field(default_factory=list)
    uncommitted: list[str] = field(default_factory=list)
    #: Files that belong to the project's declared content stream -- its
    #: output, not changes to it -- seen in commits or uncommitted since the
    #: notes. Reported, never counted against the notes.
    stream_files: int = 0
    #: Which probe produced this result: ``git`` when the repo has history to
    #: read, ``mtime`` when it is a plain directory and file times are all
    #: there is. A degraded signal is still an answer; it is reported as such
    #: so nobody reads "nothing changed" as stronger than it is.
    signal: str = "git"
    error: str | None = None

    @property
    def newest_commit(self) -> Commit | None:
        return max(self.commits, key=lambda c: c.ts) if self.commits else None


def is_content_stream(patterns: list[str], rel_paths: list[str]) -> bool:
    """True when every path is in the project's declared content stream.

    A generated edition landing every other day is the project *working*,
    not the project *changing*: the notes describe how editions are made and
    are not wrong because another one exists. The index still captures each
    one; this only keeps them from reading as drift. Declared per project in
    `config.yaml` (`staleness.content_streams`), never inferred from a file
    type -- a project whose work *is* data must not be blinded by a rule
    that JSON does not count.
    """
    if not patterns or not rel_paths:
        return False
    return all(any(glob_match(g, p) for g in patterns) for p in rel_paths)


def _in_stream(patterns: list[str], rel_path: str, repo_prefix: str) -> bool:
    return any(glob_match(g, f) for g in patterns for f in _stream_candidates(rel_path, repo_prefix))


def _stream_candidates(rel_path: str, repo_prefix: str) -> list[str]:
    """The forms a pattern may name a path in: relative to the repo it is in,
    and relative to the project's top-level directory when the repo is nested
    inside it, so one pattern list covers a project of several repos."""
    forms = [rel_path]
    if repo_prefix:
        forms.append(f"{repo_prefix}/{rel_path}")
    return forms


#: Files a single mtime walk will look at before giving up. The measured
#: worst case on a real machine was ~50k files in a quarter of a second, so
#: this is a guard against a pathological tree, not a working limit.
MTIME_WALK_CAP = 200_000


def _mtime_activity(
    cfg: Config, root: Path, since: datetime, act: RepoActivity,
    streams: list[str] | None, prefix: str,
) -> RepoActivity:
    """Activity in a directory that is not a git repository.

    Plenty of real projects are collections rather than codebases -- a
    research folder, a corpus, a pile of reference material nobody ever ran
    `git init` on. The git probe cannot see them at all, and reporting that as
    UNKNOWN is wrong twice over: it is not unknown, and an alarm that fires
    every night for a directory that is behaving normally is an alarm people
    stop reading.

    File mtimes are a weaker signal than a commit -- no subject line, no
    author, and a checkout or a copy resets them -- so the result is marked
    ``signal="mtime"`` and the report says so.
    """
    act.signal = "mtime"
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d != ".git" and not cfg.is_excluded_dir(d)
        ]
        for name in filenames:
            if cfg.is_excluded_file(name):
                continue
            seen += 1
            if seen > MTIME_WALK_CAP:
                act.error = f"directory too large to scan ({MTIME_WALK_CAP:,}+ files)"
                return act
            full = Path(dirpath) / name
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_excluded_path(cfg, rel):
                continue
            m = _mtime(full)
            if m is None or m <= since:
                continue
            if streams and _in_stream(streams, rel, prefix):
                act.stream_files += 1
                continue
            act.uncommitted.append(rel)
    return act


def repo_activity(
    cfg: Config, repo: Path, since: datetime, *, streams: list[str] | None = None,
    repo_prefix: str = "",
) -> RepoActivity:
    """Commits and uncommitted work in *repo* after *since*, noise removed.

    `--branches`, not `--all`: linked worktrees' branches are ordinary
    `refs/heads/*` entries in the main repo, so unmerged work parked in a
    worktree is counted -- while `--all` would also walk `refs/stash` (three
    synthetic commits per stash) and whatever checkpoint refs an agent tool
    keeps under `refs/`, none of which is project work the notes could be
    behind on.
    """
    act = RepoActivity(repo=repo)
    if not repo.is_dir():
        act.error = "repo path does not exist"
        return act
    if not (repo / ".git").exists():
        return _mtime_activity(cfg, repo, since, act, streams, repo_prefix)

    res = _git(
        repo, "log", "--branches", f"--since={_iso(since)}",
        "--format=%x1e%cI%x1f%s", "--name-only",
    )
    if not res.ok:
        if "does not have any commits" in res.err or "bad default revision" in res.err:
            pass  # an unborn branch: zero commits is the honest answer
        else:
            act.error = res.err.splitlines()[0] if res.err else "git log failed"
            return act
    else:
        for record in res.out.split("\x1e"):
            if not record.strip():
                continue
            head, _, body = record.partition("\n")
            ts_text, _, subject = head.partition("\x1f")
            ts = parse_ts(ts_text)
            if ts is None or ts <= since:
                continue
            files = [ln for ln in body.splitlines() if ln.strip()]
            if is_pointer_only_commit(files):
                continue
            if streams and files and all(
                _in_stream(streams, p, repo_prefix) for p in files
            ):
                act.stream_files += len(files)
                continue
            act.commits.append(Commit(ts, subject.strip()))

    res = _git(repo, "status", "--porcelain", "--untracked-files=all")
    if not res.ok:
        act.error = res.err.splitlines()[0] if res.err else "git status failed"
        return act
    for line in res.out.splitlines():
        p = _status_path(line)
        if p is None or is_excluded_path(cfg, p):
            continue
        if (repo / p / ".git").exists():
            continue  # a repo nested inside this one; it is probed on its own
        m = _mtime(repo / p)
        if m is None or m <= since:
            continue
        if streams and _in_stream(streams, p, repo_prefix):
            act.stream_files += 1
            continue
        act.uncommitted.append(p)
    return act


# --------------------------------------------------------------------------
# which repo(s) a project is
# --------------------------------------------------------------------------


def resolve_repos(cfg: Config, conn, names: set[str]) -> list[Path]:
    """The distinct git working trees holding a project's indexed repo docs.

    Index-derived, not `INDEX.md`-derived: the path column there is
    hand-maintained prose that drifts, while a `repo-doc` row's path is where
    a file really was when it was indexed. A project with no `repo-doc` rows
    falls back to a source-root directory whose name matches the project or
    one of its declared old names.
    """
    lowered = {n.lower() for n in names}
    placeholders = ",".join("?" for _ in lowered)
    rows = conn.execute(
        f"SELECT DISTINCT path FROM documents WHERE source_type='repo-doc' "
        f"AND LOWER(project) IN ({placeholders})",
        tuple(lowered),
    ).fetchall()
    roots: dict[Path, None] = {}
    source_dirs = [r.path for r in cfg.source_roots]
    for r in rows:
        p = Path(r[0])
        stop = next((s for s in source_dirs if _is_under(p, s)), None)
        if stop is None:
            continue
        root = git_root(p.parent, stop_at=stop)
        if root is not None:
            roots.setdefault(root)
    if roots:
        return list(roots)
    for s in source_dirs:
        try:
            for d in s.iterdir():
                if d.is_dir() and d.name.lower() in lowered:
                    roots.setdefault(d)
        except OSError:
            continue
    if roots:
        return list(roots)
    # One level down. A project can live inside another project's directory --
    # a site inside the umbrella repo that publishes it -- and it has no
    # `repo-doc` rows of its own because the indexer attributes those to the
    # top-level directory name. Only reached when nothing else resolved.
    for s in source_dirs:
        try:
            parents = list(s.iterdir())
        except OSError:
            continue
        for parent in parents:
            if not parent.is_dir() or cfg.is_excluded_dir(parent.name):
                continue
            try:
                for d in parent.iterdir():
                    if d.is_dir() and d.name.lower() in lowered:
                        roots.setdefault(d)
            except OSError:
                continue
    return list(roots)


def repo_prefix(cfg: Config, repo: Path) -> str:
    """Where *repo* sits inside its project's top-level directory, as a
    posix prefix (empty for the top-level repo itself). A project can be an
    umbrella repo with repos nested inside it; content-stream patterns are
    written relative to the project directory and this lets them match."""
    for s in cfg.source_roots:
        if _is_under(repo, s.path):
            parts = repo.relative_to(s.path).parts
            return "/".join(parts[1:])
    return ""


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def project_for_path(cfg: Config, conn, path: Path, candidates: dict[str, set[str]]) -> str | None:
    """The distilled project whose repo contains *path*, or None.

    *candidates* maps each notes-dir name to the set of names (itself and its
    declared old names) that identify it in the index. The SessionEnd hook
    only knows the ending session's working directory; this is how it asks
    about one project without sweeping the corpus.
    """
    stop = next((s.path for s in cfg.source_roots if _is_under(path, s.path)), None)
    root = git_root(path, stop_at=stop) or path
    root = root.resolve()
    for name, names in candidates.items():
        for repo in resolve_repos(cfg, conn, names):
            if repo.resolve() == root:
                return name
    return None


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------


@dataclass
class SessionSignal:
    started_after: int
    newest: datetime | None
    #: When the first of that activity happened -- the moment the notes went
    #: stale, as far as sessions and dated documents can say.
    earliest: datetime | None
    #: Documents with no session start time (web-chat exports, memory stores)
    #: dated after the notes -- the pre-existing document-date comparison,
    #: kept for the sources git cannot see.
    newer_docs: int


def sessions_after(conn, names: set[str], since: datetime, *, repo_resolved: bool) -> SessionSignal:
    """Sessions that *started* after the notes, plus dated documents git
    cannot account for.

    A session already running when the notes were written is, by
    construction, the session that wrote them -- or one that predates them.
    Either way it is not evidence of drift, so the rule is `first_ts > since`
    and nothing else. That replaced a seven-day threshold whose only job was
    to hide the distillation session's own transcript, at the cost of hiding
    a week of real drift with it.

    Known bound: a pass that commits its notes early and keeps working
    under-reports that session. Rare, and the alternative -- guessing which
    session authored a commit -- is guesswork.

    When the repo resolved, `repo-doc` rows are left to git: their `doc_date`
    falls back to mtime, and a checkout resets every mtime.
    """
    lowered = {n.lower() for n in names}
    placeholders = ",".join("?" for _ in lowered)
    rows = conn.execute(
        f"SELECT source_type, doc_date, extra_json FROM documents "
        f"WHERE LOWER(project) IN ({placeholders}) AND source_type <> 'lexicon'",
        tuple(lowered),
    ).fetchall()
    started_after = 0
    newer_docs = 0
    newest: datetime | None = None
    earliest: datetime | None = None
    for source_type, doc_date, extra_json in rows:
        first = last = None
        if extra_json:
            try:
                extra = json.loads(extra_json)
                first, last = parse_ts(extra.get("first_ts")), parse_ts(extra.get("last_ts"))
            except (ValueError, TypeError, AttributeError):
                first = last = None
        if first is not None:
            if first > since:
                started_after += 1
                end = last or first
                newest = end if newest is None or end > newest else newest
                earliest = first if earliest is None or first < earliest else earliest
            continue
        if source_type in IN_REPO_SOURCES and repo_resolved:
            continue
        d = parse_ts(doc_date)
        if d is not None and d.date() > since.date():
            newer_docs += 1
            newest = d if newest is None or d > newest else newest
            earliest = d if earliest is None or d < earliest else earliest
    return SessionSignal(started_after, newest, earliest, newer_docs)


# --------------------------------------------------------------------------
# recording the hook's view, and notifying on transition
# --------------------------------------------------------------------------

#: Hours a project must have been behind its notes before the nightly job
#: interrupts anyone about it. Status is instant everywhere else -- the search
#: banner, HOME.md, the report. Only the notification waits, because on a
#: project in daily use the next session usually refreshes the notes within
#: hours, and an alert about a gap that closes itself teaches people to
#: ignore the alert.
STALE_ALERT_AFTER_HOURS = 24

ALERT_STATE_FILE = "stale-alerts.json"


def due_alerts(
    entries: Iterable[dict], alerted: dict[str, str], now: datetime,
    after_hours: float = STALE_ALERT_AFTER_HOURS,
) -> list[dict]:
    """The stale entries worth interrupting someone about.

    A project qualifies when it has been behind its notes for at least
    *after_hours*, measured from the first activity after the notes, and it
    has not already been alerted in this episode. An episode is identified by
    the notes' own timestamp: once someone updates the notes and the project
    falls behind again, that is a new episode and may alert again. A project
    that simply stays neglected alerts once, not every night.
    """
    due = []
    for e in entries:
        if e.get("status") != "stale":
            continue
        since = parse_ts(e.get("stale_since"))
        if since is None or (now - since).total_seconds() < after_hours * 3600:
            continue
        episode = e.get("notes_ts")
        # `None == None` would suppress a project with no notes timestamp for
        # ever. An episode we cannot identify is treated as a new one: a
        # repeated alert is a nuisance, silence about a stale project is the
        # failure this check exists to prevent.
        if episode is not None and alerted.get(e["project"]) == episode:
            continue
        due.append(e)
    return due


def alert_message(due: list[dict]) -> str:
    if len(due) == 1:
        e = due[0]
        since = (e.get("stale_since") or "")[:10]
        return f"{e['project']} has been behind its notes since {since}. Run an update pass."
    names = ", ".join(e["project"] for e in due)
    return f"{len(due)} projects behind their notes for over a day: {names}."


def run_alerts(
    state_dir: Path, entries: list[dict], *, now: datetime, notify=None,
    dry_run: bool = False, after_hours: float = STALE_ALERT_AFTER_HOURS,
) -> list[dict]:
    """Send at most one notification for every due project, and remember it.

    Called once a night by a single job, so there is exactly one writer: two
    sessions ending in the same second can no longer both decide to alert.
    The state file only records which episode each still-stale project was
    alerted for; it is as disposable as the index, and deleting it costs at
    most one repeated notification.
    """
    path = state_dir / ALERT_STATE_FILE
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        alerted = loaded.get("alerted") if isinstance(loaded, dict) else None
        # A hand-edited or truncated file must not take the alert step down
        # with it: every shape that is not a mapping of project -> episode is
        # discarded, which costs at most one repeated notification.
        if not isinstance(alerted, dict):
            alerted = {}
        alerted = {str(k): v for k, v in alerted.items() if isinstance(k, str)}
    except (OSError, ValueError, AttributeError, TypeError):
        alerted = {}
    due = due_alerts(entries, alerted, now, after_hours)
    if dry_run:
        return due
    if due and notify is not None:
        notify("Lexicon: notes behind", alert_message(due))
    # Keep the record for anything still stale *and* for anything we could not
    # see this time. A night where the probe comes back `unknown` -- an
    # unmounted volume, a git lock, a moved repo -- used to erase the entry and
    # re-announce the identical episode the next night, which is the repetition
    # this design set out to end.
    by_project = {e["project"]: e for e in entries}
    unresolved = {p for p, e in by_project.items() if e.get("status") == "unknown"}
    still_stale = {e["project"]: e.get("notes_ts") for e in entries if e.get("status") == "stale"}
    kept = {
        p: ts for p, ts in alerted.items()
        if still_stale.get(p) == ts or p in unresolved or p not in by_project
    }
    kept.update({e["project"]: e.get("notes_ts") for e in due})
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"alerted": kept}, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return due
