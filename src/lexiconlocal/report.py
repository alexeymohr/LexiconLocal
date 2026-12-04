"""Coverage and health reporting.

The governing requirement (CLAUDE.md): "nothing new" and "importer broke" must
be unmistakably different. So the report always states, per source, whether it
produced documents, whether it errored, and whether it has ever seen real data
at all -- a source with zero files is UNTESTED, which is neither healthy nor
broken and must not be reported as either.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from . import db as dbmod
from .chunk import KIND_PROSE, KIND_TOOL_EVENT
from .config import DEFAULT_CAPTURE_SOURCES, Config
from .indexer import SOURCE_KEYS

#: Sources that cannot work yet because the data has not arrived.
PENDING_SOURCES = {
    "chatgpt": "ChatGPT account export has not been dropped into archive/chatgpt/",
    "claude-export": "Claude account export has not been dropped into archive/claude/",
    "claude-memory": ("neither a Claude account export (archive/claude/) nor a "
                      "memory export (archive/claude-memory/) has been dropped"),
    "claude-project": "Claude account export has not been dropped into archive/claude/",
}


@dataclass
class Report:
    lines: list[str]
    exit_code: int


def health(cfg: Config) -> dict:
    """The same facts ``build_report`` prints, as data rather than as lines.

    A second reader of the same tables rather than a refactor of the printer:
    ``build_report`` interleaves formatting with exit-code accumulation and its
    verdict logic has tests behind it, so rewriting it to serve a UI would risk
    the health report to benefit the dashboard. The duplication is deliberate
    and is pinned by a test asserting the two agree on every shared number --
    the link that keeps them from drifting apart is that test, not convention.
    """
    if not cfg.db_path.exists():
        return {"ok": False, "state": "no-index", "detail": f"no database at {cfg.db_path}"}

    conn = dbmod.connect(cfg.db_path, read_only=True)
    try:
        one = lambda q, *a: conn.execute(q, a).fetchone()  # noqa: E731
        docs = one("SELECT COUNT(*) n FROM documents")["n"]
        chunks = one("SELECT COUNT(*) n FROM chunks")["n"]
        prose = one("SELECT COUNT(*) n FROM chunks WHERE kind=?", KIND_PROSE)["n"]
        events = one("SELECT COUNT(*) n FROM chunks WHERE kind=?", KIND_TOOL_EVENT)["n"]
        vecs = one("SELECT COUNT(*) n FROM chunk_vecs")["n"]
        pending = one(
            "SELECT COUNT(*) n FROM chunks WHERE embedded=0 AND kind=?", KIND_PROSE
        )["n"]
        by_type = {
            r["source_type"]: r["n"]
            for r in conn.execute(
                "SELECT source_type, COUNT(*) n FROM documents GROUP BY source_type"
            )
        }
        run = one("SELECT * FROM ingest_runs ORDER BY id DESC LIMIT 1")
        per_source = {}
        if run and run["per_source_json"]:
            try:
                per_source = json.loads(run["per_source_json"])
            except ValueError:
                per_source = {}
        integ = dbmod.integrity_check(conn)

        errors = sum(len(v.get("errors") or []) for v in per_source.values())
        sources = []
        for key in SOURCE_KEYS:
            st = per_source.get(key, {})
            seen = st.get("files_seen", 0)
            status = (
                "untested" if not seen
                else "errors" if st.get("errors")
                else "ok"
            )
            sources.append({
                "key": key,
                "status": status,
                "files_seen": seen,
                "files_parsed": st.get("files_parsed", 0),
                "docs_written": st.get("docs_written", 0),
                "errors": len(st.get("errors") or []),
                "why": PENDING_SOURCES.get(key) if not seen else None,
            })

        damaged = bool(integ["dangling_occurrences"])
        if damaged or errors:
            state = "red"
        elif pending:
            state = "amber"
        else:
            state = "green"

        return {
            "ok": True,
            "state": state,
            "documents": docs,
            "chunks": chunks,
            "prose_chunks": prose,
            "tool_event_chunks": events,
            "embedded": vecs,
            "pending_embed": pending,
            "documents_by_type": by_type,
            "sources": sources,
            "parse_errors": errors,
            "integrity": integ,
            "db_bytes": cfg.db_path.stat().st_size,
            "embed_model": dbmod.get_meta(conn, "embed_model"),
            "last_full_rebuild": dbmod.get_meta(conn, "last_full_rebuild"),
            "last_run": {
                "started": run["started"],
                "finished": run["finished"],
                "mode": run["mode"],
                "docs_written": run["docs_written"] or 0,
                "chunks_embedded": run["chunks_embedded"] or 0,
                "files_seen": run["files_seen"] or 0,
            } if run else None,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Capture freshness (Phase 5 D2)
# ---------------------------------------------------------------------------

#: Where transcripts live before they are archived. Codex reaches the archive
#: only through the nightly rsync; Claude Code also has the SessionEnd hook,
#: which is why the two lag very differently and why both are shown.
#: Kept as the module-level default so existing callers and docs still have a
#: name to refer to; the live list comes from the config (`capture_sources`).
LIVE_CAPTURE_SOURCES: list[tuple[str, str, str]] = list(DEFAULT_CAPTURE_SOURCES)

#: The daily job runs at 03:30, so a full cycle of accumulation is normal and
#: must not raise an alarm. Past 26 hours it is not accumulation any more --
#: capture has stopped, which is what happened on 2026-08-19 and went unseen.
CAPTURE_LAG_ALARM_HOURS = 26.0

#: Bytes of a live transcript that may be missing from its archived copy before
#: the file counts as uncaptured. Zero: transcripts only ever grow, so a copy
#: holding every byte has captured everything, and one byte short has not.
CAPTURE_SIZE_SLACK_BYTES = 0


def _newest_mtime(root: Path, pattern: str = "*.jsonl") -> float | None:
    newest: float | None = None
    if not root.exists():
        return None
    for f in root.rglob(pattern):
        try:
            m = f.stat().st_mtime
        except OSError:
            continue
        if newest is None or m > newest:
            newest = m
    return newest


def _oldest_pending(
    live_root: Path, arch_root: Path, pattern: str = "*.jsonl"
) -> tuple[float | None, int]:
    """The mtime of the oldest live transcript the archive has not captured,
    and how many are waiting.

    Capture is judged on **bytes, not timestamps**. A transcript only ever
    grows, so an archived copy at least as large as its live original holds
    everything written so far; a shorter one is genuinely behind, whatever the
    clocks say.

    Timestamps cannot carry this. rsync stores mtimes to the second, so a
    faithful copy already trails its original by a fraction of one, and on this
    machine bulk sweeps have twice rewritten mtimes across whole trees without
    touching a byte -- the reason the indexer distrusts mtime too. Judging
    capture by mtime reported a tree's worth of fully archived sessions as lost and
    would have raised an alarm every night until someone stopped reading it.

    Files only the archive has are ignored: it is append-only and deliberately
    outlives what the tools rotate away.
    """
    oldest: float | None = None
    pending = 0
    for f in live_root.rglob(pattern):
        try:
            st = f.stat()
        except OSError:
            continue
        try:
            arch_size = (arch_root / f.relative_to(live_root)).stat().st_size
        except (OSError, ValueError):
            arch_size = -1
        if arch_size + CAPTURE_SIZE_SLACK_BYTES >= st.st_size:
            continue
        pending += 1
        if oldest is None or st.st_mtime < oldest:
            oldest = st.st_mtime
    return oldest, pending


def capture_freshness(
    cfg: Config, sources: list[tuple[str, str, str]] | None = None,
    now: float | None = None,
) -> list[dict]:
    """How far behind the archive is, per live transcript source.

    The lag is **how long the oldest uncaptured session has been waiting**, not
    the distance between the newest live file and the newest archived one.
    Those look identical while a source is used every day and diverge sharply
    the moment it goes quiet: leave Codex alone for a day and the newest
    archived file stays where it is, so when work resumes the difference
    measures the idle gap rather than any failure to capture. That read cost a
    false CAPTURE STALLED on 2026-10-06, with every session correctly archived.

    An alarm nobody can trust is the thing this check exists to prevent, so it
    now answers the question it is actually asked: is anything waiting, and
    since when.
    """
    out: list[dict] = []
    now = time.time() if now is None else now
    if sources is None:
        sources = getattr(cfg, "capture_sources", None)
        if sources is None:
            sources = LIVE_CAPTURE_SOURCES
    for name, live_str, archive_rel in sources:
        live_root = Path(live_str).expanduser()
        arch_root = cfg.lexicon_root / archive_rel
        live = _newest_mtime(live_root)
        arch = _newest_mtime(arch_root)
        if live is None:
            out.append({"source": name, "state": "no live source",
                        "live_root": str(live_root), "lag_hours": None})
            continue
        if arch is None:
            out.append({"source": name, "state": "NEVER ARCHIVED",
                        "live_root": str(live_root), "lag_hours": None})
            continue
        oldest, pending = _oldest_pending(live_root, arch_root)
        lag = 0.0 if oldest is None else max(0.0, (now - oldest) / 3600.0)
        out.append({
            "source": name,
            "state": "stalled" if lag > CAPTURE_LAG_ALARM_HOURS else "ok",
            "live_root": str(live_root),
            "lag_hours": lag,
            "pending": pending,
            "newest_live": time.strftime("%Y-%m-%d %H:%M", time.localtime(live)),
            "newest_archived": time.strftime("%Y-%m-%d %H:%M", time.localtime(arch)),
        })
    return out


def build_report(cfg: Config) -> Report:
    out: list[str] = []
    exit_code = 0

    if not cfg.db_path.exists():
        return Report(
            [
                "IMPORTER STATE: NO INDEX",
                f"  No database at {cfg.db_path}",
                "  This is not 'nothing new' -- the index has never been built.",
                "  Run: lexicon index --full",
            ],
            1,
        )

    conn = dbmod.connect(cfg.db_path, read_only=True)
    out.append("Lexicon index report")
    out.append("=" * 72)

    model = dbmod.get_meta(conn, "embed_model")
    dims = dbmod.get_meta(conn, "embed_dims")
    schema = dbmod.get_meta(conn, "schema_version")
    last_full = dbmod.get_meta(conn, "last_full_rebuild")
    out.append(f"  database      : {cfg.db_path}")
    size_mb = cfg.db_path.stat().st_size / 1048576
    out.append(f"  size          : {size_mb:,.1f} MB")
    out.append(f"  schema        : v{schema}")
    out.append(f"  embed model   : {model} ({dims} dims)")
    out.append(f"  last full     : {last_full or 'never'}")

    docs = conn.execute("SELECT COUNT(*) n FROM documents").fetchone()["n"]
    chunks = conn.execute("SELECT COUNT(*) n FROM chunks").fetchone()["n"]
    occ = conn.execute("SELECT COUNT(*) n FROM occurrences").fetchone()["n"]
    prose = conn.execute("SELECT COUNT(*) n FROM chunks WHERE kind=?", (KIND_PROSE,)).fetchone()["n"]
    events = conn.execute("SELECT COUNT(*) n FROM chunks WHERE kind=?", (KIND_TOOL_EVENT,)).fetchone()["n"]
    vecs = conn.execute("SELECT COUNT(*) n FROM chunk_vecs").fetchone()["n"]
    pending = conn.execute(
        "SELECT COUNT(*) n FROM chunks WHERE embedded=0 AND kind=?", (KIND_PROSE,)
    ).fetchone()["n"]

    out.append("")
    out.append(f"  documents     : {docs:,}")
    out.append(f"  unique chunks : {chunks:,}  (prose {prose:,} / tool_event {events:,})")
    out.append(f"  occurrences   : {occ:,}  (dedupe saved {occ - chunks:,} duplicate chunks)")
    out.append(f"  embedded      : {vecs:,}")
    if pending:
        out.append(f"  PENDING EMBED : {pending:,} prose chunks -- run `lexicon index` to resume")
        exit_code = max(exit_code, 1)

    # ---- integrity ---------------------------------------------------------
    integ = dbmod.integrity_check(conn)
    out.append("")
    if integ["dangling_occurrences"] or integ["orphaned_vectors"]:
        out.append("INDEX INTEGRITY: DAMAGED")
        if integ["dangling_occurrences"]:
            out.append(
                f"  {integ['dangling_occurrences']:,} occurrence(s) across "
                f"{integ['documents_with_holes']:,} document(s) reference chunk text that is "
                f"no longer stored — that content is in the archive but NOT retrievable."
            )
            out.append("  Repair: lexicon index --full  (the files are the truth)")
            exit_code = max(exit_code, 1)
        if integ["orphaned_vectors"]:
            out.append(f"  {integ['orphaned_vectors']:,} vector(s) with no chunk (harmless, cleaned on next index)")
    else:
        out.append("Index integrity: ok (no dangling occurrences, no orphaned vectors)")

    # ---- per source --------------------------------------------------------
    out.append("")
    out.append("Per-source coverage")
    out.append("-" * 72)

    run = conn.execute(
        "SELECT * FROM ingest_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    per_source = {}
    if run and run["per_source_json"]:
        try:
            per_source = json.loads(run["per_source_json"])
        except ValueError:
            per_source = {}

    doc_counts = {
        r["source_type"]: r["n"]
        for r in conn.execute(
            "SELECT source_type, COUNT(*) n FROM documents GROUP BY source_type"
        )
    }

    for key in SOURCE_KEYS:
        s = per_source.get(key, {})
        seen = s.get("files_seen", 0)
        parsed = s.get("files_parsed", 0)
        skipped = s.get("files_skipped", 0)
        unchanged = s.get("files_unchanged", 0)
        errs = s.get("error_count", 0)
        docs_w = s.get("docs_written", 0)

        if seen == 0 and parsed == 0:
            if key == "data-doc" and not cfg.json_documents:
                out.append(f"  {key:<14} not configured -- no `json_documents` globs in config.yaml")
                continue
            why = PENDING_SOURCES.get(key)
            if why:
                out.append(f"  {key:<14} UNTESTED   -- {why}")
            else:
                out.append(f"  {key:<14} UNTESTED   -- no files seen at this source")
            continue

        status = "ERRORS" if errs else "ok"
        if errs:
            exit_code = max(exit_code, 1)
        out.append(
            f"  {key:<14} {status:<10} seen={seen:<6} parsed={parsed:<6} "
            f"unchanged={unchanged:<6} skipped={skipped:<5} docs={docs_w:<6} errors={errs}"
        )
        for line in s.get("errors", [])[:10]:
            out.append(f"       ERROR: {line}")
        if errs > 10:
            out.append(f"       ... and {errs - 10} more errors")

    # ---- bundled-source batch surveys --------------------------------------
    # Account exports arrive as a bundle of files rather than one file per
    # document, so per-file classification is printed here: what was parsed,
    # what was excluded as PII, what was skipped on purpose, and -- the point
    # of the whole exercise -- anything the parser did not recognise.
    for key, heading in (
        ("claude-export", "Claude export batches"),
        ("chatgpt", "ChatGPT export batches"),
    ):
        surveys = per_source.get(key, {}).get("extra_notes") or []
        if not surveys:
            continue
        out.append("")
        out.append(heading)
        out.append("-" * 72)
        for sv in surveys:
            out.append(f"  {sv['batch']}")
            parsed = sv.get("parsed") or []
            shown = ", ".join(parsed[:4]) + (f", ... (+{len(parsed) - 4} more)" if len(parsed) > 4 else "")
            out.append(f"    parsed       : {shown or '(none)'}")
            out.append(f"    PII EXCLUDED : {', '.join(sv.get('pii_excluded') or []) or '(none)'}")
            for line in sv.get("skipped") or []:
                out.append(f"    skipped      : {line}")
            if sv.get("unknown"):
                out.append(f"    UNRECOGNISED : {', '.join(sv['unknown'])}  <-- not indexed")

    # ---- encoding fallbacks ------------------------------------------------
    fallbacks = []
    if run and run["fallback_encoding"]:
        try:
            fallbacks = json.loads(run["fallback_encoding"])
        except ValueError:
            fallbacks = []
    out.append("")
    if fallbacks:
        out.append(f"Encoding fallbacks ({len(fallbacks)} files read with errors='replace'):")
        for f in fallbacks[:30]:
            out.append(f"  {f}")
        if len(fallbacks) > 30:
            out.append(f"  ... and {len(fallbacks) - 30} more")
    else:
        out.append("Encoding fallbacks: none")

    # ---- redactions --------------------------------------------------------
    red_totals: dict[str, int] = {}
    for s in per_source.values():
        for kind, n in (s.get("redactions") or {}).items():
            red_totals[kind] = red_totals.get(kind, 0) + n
    out.append("")
    if red_totals:
        out.append("Redactions applied before storage:")
        for kind, n in sorted(red_totals.items(), key=lambda kv: -kv[1]):
            out.append(f"  {kind:<20} {n} documents")
    else:
        out.append("Redactions applied: none")

    # ---- capture freshness -------------------------------------------------
    # Indexing well is worthless if nothing new is arriving. This is the only
    # part of the report that looks outside the index at all.
    out.append("")
    out.append("Capture freshness (live source vs archive)")
    out.append("-" * 72)
    for f in capture_freshness(cfg):
        if f["lag_hours"] is None:
            out.append(f"  {f['source']:<14} {f['state']}: {f['live_root']}")
            if f["state"] == "NEVER ARCHIVED":
                exit_code = max(exit_code, 1)
            continue
        # NB: not `pending` -- that name holds the unembedded prose-chunk count
        # the verdict below depends on, and rebinding it here silently disabled
        # the DEGRADED check for six weeks. See the regression test.
        waiting_sessions = f.get("pending", 0)
        waiting = (f"{waiting_sessions} session(s) waiting, oldest {f['lag_hours']:.1f}h"
                   if waiting_sessions else "nothing waiting")
        line = (f"  {f['source']:<14} newest live {f['newest_live']} | "
                f"newest archived {f['newest_archived']} | {waiting}")
        out.append(line)
        if f["state"] == "stalled":
            out.append(f"  {'':<14} CAPTURE STALLED -- {waiting_sessions} session(s) uncaptured, the "
                       f"oldest waiting {f['lag_hours']:.0f}h. Check `lexicon agents`.")
            exit_code = max(exit_code, 1)

    # ---- export freshness --------------------------------------------------
    # Every other source captures itself. These two cannot: a ChatGPT or Claude
    # web export is a button a person presses, and nothing in the system can
    # press it. The nightly job has warned about this all along, but only into
    # its own log and a notification -- so the one command anybody runs to ask
    # "is the Lexicon healthy?" answered yes while months of conversations sat
    # outside it. A gap nobody can see is a gap nobody closes.
    from .dropbox import EXPORT_STALE_DAYS, export_freshness
    out.append("")
    out.append("Export freshness (manual exports -- nothing can fetch these for you)")
    out.append("-" * 72)
    for source, age in export_freshness(cfg.lexicon_root):
        if age is None:
            out.append(f"  {source:<14} no export has ever arrived")
        elif age > EXPORT_STALE_DAYS:
            out.append(f"  {source:<14} newest export is {age} days old "
                       f"(over the {EXPORT_STALE_DAYS}-day mark) -- "
                       f"{age} days of conversations are outside the index")
        else:
            out.append(f"  {source:<14} newest export is {age} days old")

    # ---- stale notes -------------------------------------------------------
    # Capture can be current to the hour while the curated layer -- the one an
    # agent reads first -- describes last month. That is worse than no note,
    # because a note reads as authoritative. Reported every night; nothing here
    # changes the verdict, because ingest is healthy and the gap is editorial.
    # The probe reads each project's repo at report time and stores nothing.
    from .distill import STATUS_STALE, STATUS_UNKNOWN, stale_notes
    entries = stale_notes(cfg)
    stale = [e for e in entries if e.status == STATUS_STALE]
    unknown = [e for e in entries if e.status == STATUS_UNKNOWN]
    out.append("")
    out.append("Stale notes (curated notes with project activity since they were written)")
    out.append("-" * 72)
    if stale:
        out.append(f"  STALE NOTES: {len(stale)} project(s) -- run `lexicon distill --stale` "
                   f"for the pass prompt")
        for e in stale[:10]:
            out.append(f"  {e.project:<28} {e.gap_days:>3}d behind | {e.summary()}")
        if len(stale) > 10:
            out.append(f"  ... and {len(stale) - 10} more")
    else:
        out.append("  none -- every probed project's notes are current")
    if unknown:
        out.append(f"  UNKNOWN: {len(unknown)} project(s) whose repo could not be probed -- "
                   f"not fresh, not seen. See OPERATIONS.md.")
        for e in unknown[:10]:
            out.append(f"  {e.project:<28} {e.reason}")
        if len(unknown) > 10:
            out.append(f"  ... and {len(unknown) - 10} more")

    # ---- last run ----------------------------------------------------------
    out.append("")
    out.append("Last ingest run")
    out.append("-" * 72)
    if run is None:
        out.append("  IMPORTER STATE: no ingest run has ever been recorded.")
        exit_code = max(exit_code, 1)
    else:
        changed = (run["docs_written"] or 0)
        out.append(f"  mode          : {run['mode']}")
        out.append(f"  started       : {run['started']}")
        out.append(f"  finished      : {run['finished']}")
        out.append(f"  files seen    : {run['files_seen']:,}")
        out.append(f"  files parsed  : {run['files_parsed']:,}")
        out.append(f"  unchanged     : {run['files_unchanged']:,}")
        out.append(f"  docs written  : {changed:,}")
        out.append(f"  chunks written: {run['chunks_written']:,}")
        out.append(f"  chunks embedded: {run['chunks_embedded']:,}")
        total_errors = 0
        if run["errors_json"]:
            try:
                total_errors = sum(len(v) for v in json.loads(run["errors_json"]).values())
            except ValueError:
                total_errors = 0
        out.append("")
        if total_errors:
            out.append(f"  VERDICT: IMPORTER ERRORS -- {total_errors} file(s) failed to parse. See above.")
            exit_code = max(exit_code, 1)
        elif pending:
            # The 2026-08-19 03:30 run printed "VERDICT: HEALTHY" directly under
            # "PENDING EMBED : 2,560 prose chunks". The exit code was right, but a
            # verdict line that says HEALTHY while half the pipeline is dead is
            # exactly the silent failure this report exists to prevent.
            out.append(
                f"  VERDICT: DEGRADED -- parsing is fine ({changed:,} documents written) but "
                f"{pending:,} prose chunk(s) are unembedded. Semantic search is incomplete "
                f"until they are. Check `lexicon preflight`."
            )
        elif changed == 0 and (run["files_seen"] or 0) > 0:
            out.append("  VERDICT: NOTHING NEW -- every source was seen and was already current.")
        else:
            out.append(f"  VERDICT: HEALTHY -- {changed:,} documents written, no parse errors.")

    docs_by_type = ", ".join(f"{k}={v:,}" for k, v in sorted(doc_counts.items()))
    out.append("")
    out.append(f"Documents by source_type: {docs_by_type or '(none)'}")

    conn.close()
    return Report(out, exit_code)
