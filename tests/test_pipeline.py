"""End-to-end: walk, store, search, incremental, rebuild, redaction."""

from __future__ import annotations

import json
import sqlite3
import textwrap
from pathlib import Path

import pytest

from lexiconlocal import db as dbmod
from lexiconlocal.config import load_config
from lexiconlocal.indexer import Indexer
from lexiconlocal.report import build_report
from lexiconlocal.search import Searcher
from lexiconlocal.walk import iter_files
from tests.conftest import _write, _write_jsonl


class FakeEmbedder:
    """Deterministic offline embedder.

    The real embedder talks to localhost Ollama; tests must not depend on a
    running service, so this stands in with a cheap bag-of-characters vector.
    Search still exercises the full fusion path.
    """

    model = "fake-embed"
    batch_size = 8

    def preflight(self) -> int:
        return 16

    @property
    def dims(self) -> int:
        return 16

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * 16
            for i, ch in enumerate(t.lower()):
                v[ord(ch) % 16] += 1.0
            norm = sum(x * x for x in v) ** 0.5 or 1.0
            out.append([x / norm for x in v])
        return out

    def close(self) -> None:
        pass


@pytest.fixture
def indexed(lexicon_tree, claude_code_archive, codex_archive, chatgpt_export, claude_export):
    cfg = load_config(lexicon_tree / "config.yaml")
    idx = Indexer(cfg, FakeEmbedder(), verbose=False)
    summary = idx.run(full=True, batch_size=8)
    return cfg, summary


# --------------------------------------------------------------------------
# Walking and exclusion
# --------------------------------------------------------------------------

def test_walker_honours_excludes_and_never_index(lexicon_tree):
    cfg = load_config(lexicon_tree / "config.yaml")
    repos = lexicon_tree.parent / "programming"
    found = {str(f.path) for f in iter_files(cfg, repos, "programming")}
    assert not any("node_modules" in p for p in found)
    assert not any("/secrets/" in p for p in found)
    assert not any(p.endswith(".env") for p in found)
    assert any(p.endswith("Forge/docs/mission.md") for p in found)


def test_walker_attributes_loose_root_files_to_pseudo_project(lexicon_tree):
    cfg = load_config(lexicon_tree / "config.yaml")
    repos = lexicon_tree.parent / "programming"
    loose = [f for f in iter_files(cfg, repos, "programming") if f.path.name == "loose-note.md"]
    assert loose and loose[0].project == "_loose"


def test_private_directory_is_never_indexed(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    # NB: match the actual private/ directory, not the substring "private" --
    # macOS temp paths are themselves under /private/var/folders.
    private_dir = str(cfg.lexicon_root / "private")
    rows = conn.execute(
        "SELECT path FROM documents WHERE path LIKE ?", (f"{private_dir}%",)
    ).fetchall()
    assert rows == []
    hits = conn.execute("SELECT text FROM chunks WHERE text LIKE '%hunter2%'").fetchall()
    assert hits == [], "content under private/ must never reach the index"
    conn.close()


def test_symlinks_are_not_followed(lexicon_tree):
    cfg = load_config(lexicon_tree / "config.yaml")
    repos = lexicon_tree.parent / "programming"
    target = repos / "Forge" / "docs"
    link = repos / "Lighthouse" / "linked-docs"
    link.symlink_to(target, target_is_directory=True)
    found = [str(f.path) for f in iter_files(cfg, repos, "programming")]
    assert not any("linked-docs" in p for p in found)


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

def test_secrets_never_reach_the_database(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    for needle in ("sk-abcdefghijklmnopqrstuvwxyz012345",
                   "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
                   "AKIAIOSFODNN7EXAMPLE"):
        rows = conn.execute("SELECT 1 FROM chunks WHERE text LIKE ?", (f"%{needle}%",)).fetchall()
        assert rows == [], f"{needle} leaked into the index"
    redacted = conn.execute("SELECT 1 FROM chunks WHERE text LIKE '%[REDACTED:%' LIMIT 1").fetchall()
    assert redacted, "redaction should be visible, not silent"
    conn.close()


# --------------------------------------------------------------------------
# Storage shape
# --------------------------------------------------------------------------

def test_sessions_are_documents_not_files(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    rows = conn.execute(
        "SELECT path FROM documents WHERE source_type='transcript' AND path LIKE '%#session=%'"
    ).fetchall()
    assert len(rows) == 2, "three Claude Code files hold two sessions"
    conn.close()


def test_transcripts_get_project_attribution_from_cwd(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    row = conn.execute(
        "SELECT project FROM documents WHERE path LIKE '%session-aaaa-bbbb%'"
    ).fetchone()
    assert row["project"] == "Forge"
    conn.close()


def test_only_prose_chunks_are_embedded(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    n_events = conn.execute("SELECT COUNT(*) n FROM chunks WHERE kind='tool_event'").fetchone()["n"]
    assert n_events > 0
    leaked = conn.execute(
        "SELECT COUNT(*) n FROM chunk_vecs v JOIN chunks c ON c.id=v.chunk_id "
        "WHERE c.kind='tool_event'"
    ).fetchone()["n"]
    assert leaked == 0, "tool_event chunks are FTS-only by decision D-2026-08-18-07"
    conn.close()


def test_identical_chunks_stored_once_with_multiple_occurrences(lexicon_tree):
    repos = lexicon_tree.parent / "programming"
    body = "# Duplicate\n\n" + ("identical paragraph text. " * 40)
    (repos / "Lighthouse" / "dup1.md").write_text(body, encoding="utf-8")
    (repos / "Forge" / "dup2.md").write_text(body, encoding="utf-8")
    cfg = load_config(lexicon_tree / "config.yaml")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    conn = dbmod.connect(cfg.db_path, read_only=True)
    dup = conn.execute(
        """SELECT chunk_hash, COUNT(*) AS n FROM occurrences
           GROUP BY chunk_hash HAVING n > 1"""
    ).fetchall()
    assert dup, "identical content in two documents should share one chunk row"
    for row in dup:
        cnt = conn.execute(
            "SELECT COUNT(*) n FROM chunks WHERE content_hash=?", (row["chunk_hash"],)
        ).fetchone()["n"]
        assert cnt == 1
    conn.close()


# --------------------------------------------------------------------------
# Incremental and rebuild
# --------------------------------------------------------------------------

def test_incremental_rerun_reports_nothing_new(indexed):
    cfg, _ = indexed
    summary = Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)
    assert summary["docs_written"] == 0
    assert summary["files_unchanged"] > 0
    assert summary["errors"] == 0


def test_edited_file_is_reindexed(indexed):
    cfg, _ = indexed
    p = cfg.source_roots[0].path / "Lighthouse" / "README.md"
    p.write_text("# Lighthouse\n\nNEWLY_EDITED_MARKER content.\n", encoding="utf-8")
    summary = Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)
    assert summary["docs_written"] >= 1
    conn = dbmod.connect(cfg.db_path, read_only=True)
    hit = conn.execute("SELECT 1 FROM chunks WHERE text LIKE '%NEWLY_EDITED_MARKER%'").fetchone()
    assert hit is not None
    conn.close()


def test_deleted_file_is_pruned(indexed):
    cfg, _ = indexed
    p = cfg.source_roots[0].path / "Lighthouse" / "README.md"
    p.unlink()
    summary = Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)
    assert summary["documents_pruned"] >= 1
    conn = dbmod.connect(cfg.db_path, read_only=True)
    assert conn.execute("SELECT 1 FROM documents WHERE path=?", (str(p),)).fetchone() is None
    conn.close()


def test_deleting_the_index_rebuilds_from_files(indexed):
    cfg, first = indexed
    dbmod.reset_index(cfg.db_path)
    assert not cfg.db_path.exists()
    second = Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    assert second["docs_written"] == first["docs_written"]
    assert second["chunks_written"] == first["chunks_written"]


def test_interrupted_embedding_resumes(indexed):
    """An interrupted run must continue, never restart from zero."""
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    conn.execute("UPDATE chunks SET embedded=0 WHERE kind='prose'")
    conn.execute("DELETE FROM chunk_vecs")
    pending = conn.execute(
        "SELECT COUNT(*) n FROM chunks WHERE embedded=0 AND kind='prose'"
    ).fetchone()["n"]
    conn.commit()
    conn.close()
    assert pending > 0

    idx = Indexer(cfg, FakeEmbedder(), verbose=False)
    conn = dbmod.connect(cfg.db_path)
    done = idx.embed_pending(conn, batch_size=4)
    conn.close()
    assert done == pending

    conn = dbmod.connect(cfg.db_path, read_only=True)
    left = conn.execute("SELECT COUNT(*) n FROM chunks WHERE embedded=0 AND kind='prose'").fetchone()["n"]
    conn.close()
    assert left == 0


def test_embed_model_mismatch_refuses_to_search(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    dbmod.set_meta(conn, "embed_model", "some-other-model")
    conn.commit()
    conn.close()
    conn = dbmod.connect(cfg.db_path, read_only=True)
    with pytest.raises(RuntimeError, match="not comparable"):
        dbmod.check_embed_compatibility(conn, "fake-embed", 16)
    conn.close()


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------

def test_exact_identifier_found_via_fts(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    results = s.search('"AAFParseError: invalid slot id 0x1F"', limit=5)
    assert results, "exact error strings must be findable"
    assert any("mission.md" in r.path for r in results)
    assert any("fts" in r.matched_by for r in results)
    s.close()


def test_exact_string_in_a_tool_event_header_is_findable(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    results = s.search('"pytest tests/test_slots.py"', limit=10)
    assert results, "commands captured as tool_event headers must be searchable"
    assert any(r.chunk_kind == "tool_event" for r in results)
    s.close()


def test_curated_lexicon_notes_outrank_transcripts(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    results = s.search("Isolated stem render", limit=10)
    assert results
    types = [r.source_type for r in results]
    best_lexicon = types.index("lexicon") if "lexicon" in types else 999
    best_transcript = types.index("transcript") if "transcript" in types else 999
    assert best_lexicon < best_transcript, "curated notes must outrank raw transcripts"
    s.close()


def test_project_filter_excludes_other_projects(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    results = s.search("AAF", project="Forge", limit=10)
    for r in results:
        assert (r.project or "").lower() in {"forge", "hammer"}
    s.close()


def test_historical_alias_resolves_to_current_project(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    assert "Lighthouse" in s.projects.resolve("Beacon")
    assert any(p.lower() == "beacon" for p in s.projects.resolve("Lighthouse"))
    s.close()


def test_known_absent_topic_returns_nothing_confident(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    results = s.search('"quantum chromodynamics lattice gauge"', limit=5)
    assert all("fts" not in r.matched_by for r in results), (
        "an absent phrase must not produce a confident lexical hit"
    )
    s.close()


def test_read_returns_chunk_with_context(indexed):
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    hit = s.search("Isolated stem", limit=1)[0]
    data = s.read(hit.path, hit.chunk_ord, context_chunks=1)
    assert "text" in data and data["text"]
    assert data["path"] == hit.path
    s.close()


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def test_the_capture_section_cannot_suppress_the_embedding_verdict(indexed, tmp_path):
    """The verdict must see unembedded chunks even when capture is caught up.

    A loop variable in the capture-freshness section was named `pending`, the
    same name holding the unembedded prose-chunk count the verdict is computed
    from, and rendering capture rebound it to that source's waiting count. Just
    after the nightly sync that count is zero -- so the real count was
    overwritten with zero and the DEGRADED branch became unreachable. The check
    was dead in the nightly for six weeks while the log said HEALTHY.

    The capture source here must be *fully captured*: a source with sessions
    waiting would leave a non-zero value behind and hide the defect, which is
    exactly how the first version of this test passed against the bug.
    """
    import sqlite3

    from lexiconlocal.config import load_config

    cfg, _ = indexed
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)

    live = tmp_path / "live"
    arch = cfg.lexicon_root / "archive" / "probe"
    for d in (live, arch):
        d.mkdir(parents=True, exist_ok=True)
    (live / "done.jsonl").write_text('{"a":1}\n')
    (arch / "done.jsonl").write_text('{"a":1}\n')     # same bytes: nothing waiting

    cfg.path.write_text(
        cfg.path.read_text(encoding="utf-8").replace(
            "capture_sources: []",
            f'capture_sources:\n  - name: probe\n    live: {live}\n    archive: archive/probe\n',
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg.path)
    assert cfg.capture_sources, "precondition: the capture loop must actually run"

    conn = sqlite3.connect(cfg.db_path)
    try:
        cid = conn.execute("SELECT id FROM chunks WHERE kind='prose' LIMIT 1").fetchone()[0]
        conn.execute("UPDATE chunks SET embedded=0 WHERE id=?", (cid,))
        conn.commit()
    finally:
        conn.close()

    text = "\n".join(build_report(cfg).lines)
    assert "nothing waiting" in text, "precondition: the source must be fully captured"
    assert "VERDICT: DEGRADED" in text, text[-700:]
    assert "1 prose chunk(s) are unembedded" in text


def test_report_distinguishes_nothing_new_from_broken(indexed):
    cfg, _ = indexed
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "NOTHING NEW" in text
    assert rep.exit_code == 0


def test_report_marks_missing_sources_untested(lexicon_tree, claude_code_archive):
    cfg = load_config(lexicon_tree / "config.yaml")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "chatgpt" in text and "UNTESTED" in text


def test_report_with_no_index_is_not_nothing_new(lexicon_tree):
    cfg = load_config(lexicon_tree / "config.yaml")
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "NO INDEX" in text
    assert rep.exit_code == 1


def test_pipeline_version_bump_forces_reparse_but_keeps_embeddings(indexed, monkeypatch):
    """A parser/redaction change must reach already-indexed documents.

    The incremental path compares mtime+size, so without this a code fix would
    only ever apply to files edited afterwards. Re-parsing must not throw away
    vectors for chunks whose text did not actually change.
    """
    from lexiconlocal import indexer as idxmod

    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path, read_only=True)
    before = conn.execute("SELECT COUNT(*) n FROM chunk_vecs").fetchone()["n"]
    conn.close()
    assert before > 0

    monkeypatch.setattr(idxmod, "PIPELINE_VERSION", "999")
    idx = idxmod.Indexer(cfg, FakeEmbedder(), verbose=False)
    summary = idx.run(full=False, batch_size=8)
    assert idx.force_reparse is True
    assert summary["files_parsed"] > 0, "every document should be re-parsed"

    conn = dbmod.connect(cfg.db_path, read_only=True)
    after = conn.execute("SELECT COUNT(*) n FROM chunk_vecs").fetchone()["n"]
    stored = dbmod.get_meta(conn, "pipeline_version")
    conn.close()
    assert stored == "999"
    assert after == before, "unchanged chunks must keep their existing embeddings"
    assert summary["chunks_embedded"] == 0, "nothing changed, so nothing to re-embed"


def test_shared_chunk_survives_deletion_of_the_document_that_first_stored_it(indexed):
    """Chunks are shared by content hash; doc_id is 'first seen here', not owner.

    A cascade on chunks.doc_id deletes a shared chunk when its first document
    is pruned, silently punching holes in every other document that still
    references it. Found live in Phase 3.
    """
    cfg, _ = indexed
    repos = cfg.source_roots[0].path
    body = "# Shared\n\n" + ("exactly the same paragraph. " * 60)
    a = repos / "Lighthouse" / "shared_a.md"
    b = repos / "Forge" / "shared_b.md"
    a.write_text(body, encoding="utf-8")
    b.write_text(body, encoding="utf-8")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)

    conn = dbmod.connect(cfg.db_path, read_only=True)
    shared = conn.execute(
        """SELECT chunk_hash FROM occurrences GROUP BY chunk_hash HAVING COUNT(*) > 1"""
    ).fetchall()
    conn.close()
    assert shared, "the two files should share chunk rows"

    # Delete the file that was indexed first, so its document is pruned.
    a.unlink()
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)

    conn = dbmod.connect(cfg.db_path, read_only=True)
    integ = dbmod.integrity_check(conn)
    surviving = conn.execute(
        "SELECT COUNT(*) n FROM chunks c JOIN occurrences o ON o.chunk_hash=c.content_hash "
        "JOIN documents d ON d.id=o.doc_id WHERE d.path LIKE '%shared_b.md'"
    ).fetchone()["n"]
    conn.close()
    assert integ["dangling_occurrences"] == 0, (
        "the surviving document must not be left referencing deleted chunk text"
    )
    assert surviving > 0, "shared_b.md must still have its chunks"


def test_integrity_damage_is_repaired_without_a_full_rebuild(indexed):
    """Damage must heal on the next incremental run, not require --full."""
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    row = conn.execute(
        "SELECT c.id, c.content_hash FROM chunks c JOIN occurrences o "
        "ON o.chunk_hash = c.content_hash LIMIT 1"
    ).fetchone()
    # Simulate the damage: chunk row gone, occurrence left behind.
    conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (row["id"],))
    conn.execute("DELETE FROM chunk_vecs WHERE chunk_id=?", (row["id"],))
    conn.execute("DELETE FROM chunks WHERE id=?", (row["id"],))
    conn.commit()
    assert dbmod.integrity_check(conn)["dangling_occurrences"] > 0
    conn.close()

    idx = Indexer(cfg, FakeEmbedder(), verbose=False)
    idx.run(full=False, batch_size=8)
    assert idx.repair_mode is True, "damage should switch the indexer into repair mode"

    conn = dbmod.connect(cfg.db_path, read_only=True)
    assert dbmod.integrity_check(conn)["dangling_occurrences"] == 0
    conn.close()


def test_report_flags_index_damage_loudly(indexed):
    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    row = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()
    conn.execute("DELETE FROM chunks WHERE id=?", (row["id"],))
    conn.commit(); conn.close()
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "INDEX INTEGRITY: DAMAGED" in text
    assert "NOT retrievable" in text
    assert rep.exit_code == 1


def test_report_verdict_is_not_healthy_while_chunks_are_unembedded(lexicon_tree, claude_code_archive):
    """A run that parsed cleanly but embedded nothing is DEGRADED, not HEALTHY.

    The first unattended nightly run printed "VERDICT: HEALTHY" one line under
    "PENDING EMBED : 2,560 prose chunks" because the verdict only considered
    parse errors. The exit code was already correct; the sentence a human reads
    was not.
    """
    cfg = load_config(lexicon_tree / "config.yaml")
    conn = dbmod.connect(cfg.db_path)
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    conn = dbmod.connect(cfg.db_path)
    conn.execute("UPDATE chunks SET embedded=0 WHERE kind='prose'")
    conn.commit()
    conn.close()
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "VERDICT: DEGRADED" in text
    assert "VERDICT: HEALTHY" not in text
    assert rep.exit_code == 1


# --------------------------------------------------------------------------
# Phase 5 D1: scoped retrieval, not post-filtering
# --------------------------------------------------------------------------

def _post_filter_search(s, query, project, limit=10):
    """The pre-D1 behaviour, reproduced: global top-50, filtered afterwards.

    Kept as a local reimplementation rather than a flag on `search()` -- the old
    path is a defect, not a mode, and should not survive in shipping code.
    """
    from lexiconlocal.search import CANDIDATES

    fts = s._fts_leg(query, CANDIDATES)
    vec = s._vec_leg(query, CANDIDATES)
    ids = {cid for cid, _ in fts} | {cid for cid, _, _ in vec}
    if not ids:
        return set()
    ph = ",".join("?" for _ in ids)
    want = {p.lower() for p in s.projects.resolve(project)}
    rows = s.conn.execute(
        f"SELECT d.path AS path, d.project AS project FROM chunks c "
        f"JOIN documents d ON d.id = c.doc_id WHERE c.id IN ({ph})",
        list(ids),
    ).fetchall()
    return {r["path"] for r in rows if (r["project"] or "").lower() in want}


def test_scoped_search_is_a_superset_of_the_old_post_filter(indexed):
    """D1: scoping retrieval may add results, and must never remove one.

    The old path took the global top-50 and threw away everything outside the
    project. Anything it found is by definition inside the project, so a search
    that retrieves within the project must still find it.
    """
    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    for query in ("AAF", "Isolated stem", "decisions"):
        for project in ("Forge", "Lighthouse"):
            old = _post_filter_search(s, query, project)
            new = {r.path for r in s.search(query, project=project, limit=50)}
            assert old <= new, (
                f"scoped search lost {old - new} for {query!r} in {project}"
            )
    s.close()


def test_scoped_search_reaches_material_the_global_pool_never_sees(indexed):
    """The actual D1 failure: a small project starved out of the global top-50.

    Reproduced by shrinking the global pool to 1 -- whatever the corpus size,
    that guarantees the post-filter has almost nothing to filter, which is what
    39-document Harbor faced against 9,077 documents in the live index.
    """
    import lexiconlocal.search as search_mod

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    original = search_mod.CANDIDATES
    try:
        search_mod.CANDIDATES = 1
        starved = _post_filter_search(s, "AAF", "Lighthouse")
        scoped = {r.path for r in s.search("AAF", project="Lighthouse", limit=10)}
    finally:
        search_mod.CANDIDATES = original
    assert scoped, "a scoped search must find a project's own material"
    assert len(scoped) > len(starved)
    s.close()


def test_filter_scoping_is_decided_by_selectivity_not_by_filter_type(indexed, monkeypatch):
    """Amendment A1 said only a project filter should scope the vector leg.

    Measurement narrows that. The cost of an exact scan follows the number of
    eligible chunks, not which filter produced them: a narrow source-type
    filter is 865 chunks and 64 ms on the live corpus -- worth scoping, and it
    ranks within the requested subset instead of within the whole library. A
    coarse one is 167,000 chunks and still falls back. The decision is the
    eligible count against EXACT_SCAN_MAX_CHUNKS; the filter's name is not
    evidence about its size.
    """
    import lexiconlocal.search as search_mod

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    seen: list[tuple[int, object]] = []
    real_vec = s._vec_leg

    def spy(query, limit, filters=None, partitions=None, source_partition=None):
        seen.append((limit, filters, source_partition))
        return real_vec(query, limit, filters, partitions, source_partition)

    s._vec_leg = spy

    # Small eligible set -> exact scan, scoped to the filter.
    s.search("AAF", source_type="repo-doc", limit=10)
    assert len(seen) == 1
    limit, filters, source_partition = seen[0]
    assert limit == search_mod.SCOPED_CANDIDATES
    assert filters is not None and filters.source_type == "repo-doc"
    assert source_partition is None, "below the cutoff the exact scan applies every filter"

    # Same filter, forced above the cutoff -> its own shard, not the corpus.
    # Partitioning by project alone left this case reading every vector, and
    # it crossed the latency bar as the corpus grew (schema 5).
    seen.clear()
    monkeypatch.setattr(search_mod, "EXACT_SCAN_MAX_CHUNKS", 0)
    s.search("AAF", source_type="repo-doc", limit=10)
    assert seen == [(search_mod.BROAD_CANDIDATES, None, "repo-doc")]

    # The unfiltered path is untouched by any of this.
    seen.clear()
    s.search("AAF", limit=10)
    assert seen == [(search_mod.CANDIDATES, None, None)], "unfiltered path must be untouched"
    s.close()


def test_large_project_reads_its_own_partition_not_the_whole_corpus(indexed):
    """Above EXACT_SCAN_MAX_CHUNKS a project query reads its own vector shard.

    The exact scan really is unaffordable at that size -- it is slower than a
    global KNN, not faster, because `vec_distance_l2` in a SELECT list goes
    through SQL row by row. But the answer is not to give up on scoping: since
    schema 4 the vector table is partitioned by project, so the optimised KNN
    can be pointed at one shard. That is cheaper than going global *and* it
    cannot starve, which the global fallback can.
    """
    import lexiconlocal.search as search_mod

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    calls: list[tuple] = []
    real_vec, real_fts = s._vec_leg, s._fts_leg
    s._vec_leg = lambda q, limit, filters=None, partitions=None: (
        calls.append(("vec", limit, filters, partitions))
        or real_vec(q, limit, filters, partitions))
    s._fts_leg = lambda q, limit, filters=None: (
        calls.append(("fts", limit, filters)) or real_fts(q, limit, filters))

    original = search_mod.EXACT_SCAN_MAX_CHUNKS
    try:
        search_mod.EXACT_SCAN_MAX_CHUNKS = 0  # force every project to be "large"
        s.search("AAF", project="Forge", limit=10)
    finally:
        search_mod.EXACT_SCAN_MAX_CHUNKS = original

    kinds = {c[0]: c for c in calls}
    assert kinds["fts"][2], "the lexical leg must stay scoped"
    assert kinds["vec"][3], "the vector leg must name a partition, not go global"
    assert "forge" in [p.lower() for p in kinds["vec"][3]]
    assert kinds["vec"][1] == search_mod.BROAD_CANDIDATES, (
        "the pool must stay the size the global branch used -- speed here comes "
        "from reading the right shard, not from asking for fewer candidates")
    s.close()


def test_a_source_type_filter_above_the_cutoff_reads_its_own_shard(indexed):
    """Schema 4 partitioned by project alone, so every other filter still read
    the whole corpus. A source type is the common one and it crossed the 500 ms
    bar as the corpus grew; since schema 5 it is a shard of its own."""
    import lexiconlocal.search as search_mod

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    calls: list[tuple] = []
    real_vec = s._vec_leg
    s._vec_leg = lambda q, limit, filters=None, partitions=None, source_partition=None: (
        calls.append((limit, partitions, source_partition))
        or real_vec(q, limit, filters, partitions, source_partition))

    original = search_mod.EXACT_SCAN_MAX_CHUNKS
    try:
        search_mod.EXACT_SCAN_MAX_CHUNKS = 0
        s.search("AAF", source_type="repo-doc", limit=10)
    finally:
        search_mod.EXACT_SCAN_MAX_CHUNKS = original

    assert calls and calls[0][2] == "repo-doc", calls
    assert calls[0][1] is None, "a source type is not a project partition"
    assert calls[0][0] == search_mod.BROAD_CANDIDATES
    s.close()


def test_a_filter_with_no_shard_still_goes_global(indexed):
    """A date range on its own has nothing to partition by. The global fallback
    survives for exactly that case, and the known limitation with it."""
    import lexiconlocal.search as search_mod

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    calls: list[tuple] = []
    real_vec = s._vec_leg
    s._vec_leg = lambda q, limit, filters=None, partitions=None, source_partition=None: (
        calls.append((limit, partitions, source_partition))
        or real_vec(q, limit, filters, partitions, source_partition))

    original = search_mod.EXACT_SCAN_MAX_CHUNKS
    try:
        search_mod.EXACT_SCAN_MAX_CHUNKS = 0
        s.search("AAF", after="2000-01-01", limit=10)
    finally:
        search_mod.EXACT_SCAN_MAX_CHUNKS = original

    assert calls and calls[0][1] is None and calls[0][2] is None, calls
    assert calls[0][0] == search_mod.BROAD_CANDIDATES
    s.close()


def test_the_vector_table_is_partitioned_and_rows_carry_their_project(indexed):
    """The partition value is what makes the scoped KNN possible, so it has to
    actually be written -- an empty column would silently return nothing."""
    from lexiconlocal import db as dbmod

    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    try:
        assert dbmod.vectors_are_partitioned(conn)
        rows = conn.execute(
            "SELECT DISTINCT project FROM chunk_vecs WHERE project <> ''"
        ).fetchall()
        assert rows, "vectors were written with no partition value"
        assert all(p[0] == p[0].lower() for p in rows), "partitions must be lowered"
        stypes = conn.execute(
            "SELECT DISTINCT source_type FROM chunk_vecs WHERE source_type IS NOT NULL"
        ).fetchall()
        assert stypes, "the source_type partition must be written too (schema 5)"
    finally:
        conn.close()


def test_migrating_an_unpartitioned_index_keeps_every_vector(indexed):
    """The vectors are the expensive part of the index. A schema change that
    exists to add a column derived from `documents` must not recompute them."""
    from lexiconlocal import db as dbmod

    cfg, _ = indexed
    conn = dbmod.connect(cfg.db_path)
    try:
        before = conn.execute("SELECT chunk_id FROM chunk_vecs ORDER BY chunk_id").fetchall()
        dims = int(dbmod.get_meta(conn, "embed_dims"))

        # Rebuild the pre-schema-4 shape, vectors intact, partition column gone.
        conn.execute("CREATE TABLE old_vecs(chunk_id INTEGER PRIMARY KEY, embedding BLOB)")
        conn.execute("INSERT INTO old_vecs SELECT chunk_id, embedding FROM chunk_vecs")
        conn.execute("DROP TABLE chunk_vecs")
        conn.execute(
            f"CREATE VIRTUAL TABLE chunk_vecs USING vec0("
            f"chunk_id INTEGER PRIMARY KEY, embedding FLOAT[{dims}])"
        )
        conn.execute("INSERT INTO chunk_vecs SELECT chunk_id, embedding FROM old_vecs")
        conn.execute("DROP TABLE old_vecs")
        conn.commit()
        assert not dbmod.vectors_are_partitioned(conn), "precondition: schema 3 shape"

        moved = dbmod.migrate_vector_partitions(conn, dims)
        assert dbmod.vectors_are_partitioned(conn)
        assert moved == len(before)
        after = conn.execute("SELECT chunk_id FROM chunk_vecs ORDER BY chunk_id").fetchall()
        assert after == before, "every vector must survive the migration"
        assert conn.execute(
            "SELECT COUNT(*) FROM chunk_vecs WHERE project <> ''").fetchone()[0] > 0
    finally:
        conn.close()


def test_the_selectivity_probe_never_touches_the_vector_table(indexed):
    """The size probe must be cheap, or it costs what it is deciding about.

    Carried forward from the project-only probe this replaced: a COUNT over the
    join to `chunk_vecs` costs about the same per row as the distance query the
    probe exists to avoid.
    """
    from lexiconlocal.search import _Filters

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    try:
        for filters in (_Filters(projects=s.projects.resolve("Forge")),
                        _Filters(kind="tool_event"),
                        _Filters(source_type="lexicon"),
                        _Filters(after="2026-01-01")):
            pred, params = filters.sql()
            join = "JOIN documents d ON d.id = c.doc_id" if filters.needs_documents else ""
            plan = [r["detail"] for r in s.conn.execute(
                f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM chunks c {join} WHERE {pred}",
                params).fetchall()]
            assert not any("chunk_vecs" in d for d in plan), (filters, plan)
            assert s._eligible_chunk_count(filters) >= 0
        # and the probe reports a real number where there is material
        assert s._eligible_chunk_count(_Filters(kind="prose")) > 0
    finally:
        s.close()


# --------------------------------------------------------------------------
# historical_aliases comes from config.yaml, not from code
# --------------------------------------------------------------------------

def test_historical_aliases_are_read_from_config(lexicon_tree):
    """A renamed repo's old name must resolve without an INDEX.md row.

    These used to be a constant compiled into the package -- one operator's
    renamed projects shipped to every user. They are configuration.
    """
    from lexiconlocal.config import load_config
    from lexiconlocal.projects import load_project_index

    cfg_path = lexicon_tree / "config.yaml"
    cfg_path.write_text(cfg_path.read_text() + textwrap.dedent("""\
        historical_aliases:
          Old-Spike: NewProject
          old-spike-v2: NewProject
        """))
    cfg = load_config(cfg_path)
    assert cfg.historical_aliases == {"old-spike": "NewProject", "old-spike-v2": "NewProject"}

    idx = load_project_index(cfg.index_md, cfg.historical_aliases)
    assert "NewProject" in idx.resolve("old-spike")
    assert {"old-spike", "old-spike-v2"} <= set(idx.resolve("NewProject"))


def test_empty_historical_aliases_resolve_a_name_to_itself(lexicon_tree):
    from lexiconlocal.config import load_config
    from lexiconlocal.projects import load_project_index

    cfg = load_config(lexicon_tree / "config.yaml")
    assert cfg.historical_aliases == {}
    assert load_project_index(cfg.index_md, {}).resolve("Anything") == ["Anything"]


# --------------------------------------------------------------------------
# The local-only embedding invariant
#
# `embed.py` has always *said* localhost only. It did not enforce it: any host
# was accepted and contacted, and a `:cloud` entry satisfied model availability
# because the tag was stripped before comparing. Every chunk of the corpus goes
# through this transport, so the promise is either kept here or not at all.
# --------------------------------------------------------------------------

class _RecordingClient:
    """Stands in for httpx.Client and fails loudly if it is ever used."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url, **kw):  # noqa: D102, ANN001
        self.calls.append(url)
        raise AssertionError(f"a request was made to a refused target: {url}")

    def post(self, url, **kw):  # noqa: D102, ANN001
        self.calls.append(url)
        raise AssertionError(f"a request was made to a refused target: {url}")

    def close(self) -> None:
        pass


@pytest.mark.parametrize("host", [
    "http://localhost:11434",
    "http://127.0.0.1:11434",
    "http://127.0.0.1",
    "https://localhost:11434",
    "http://[::1]:11434",
    "http://127.5.5.5:11434",   # the whole 127/8 block is loopback
])
def test_loopback_embedding_targets_are_accepted(host):
    from lexiconlocal.embed import require_local_host

    assert require_local_host(host).startswith(("http://", "https://"))


@pytest.mark.parametrize("host", [
    "http://192.168.1.50:11434",     # LAN
    "http://10.0.0.7:11434",         # LAN
    "http://8.8.8.8:11434",          # public
    "http://ollama.example.com",     # ordinary hostname
    "http://localhost.evil.com",     # looks local, is not
    "http://[2001:4860:4860::8888]", # public IPv6
    "ftp://localhost:11434",         # not an HTTP transport
])
def test_nonlocal_embedding_targets_are_refused(host):
    from lexiconlocal.embed import EmbedTargetRefused, require_local_host

    with pytest.raises(EmbedTargetRefused):
        require_local_host(host)


def test_a_refused_target_never_reaches_the_network(monkeypatch):
    """The refusal must happen before the connection, not after it."""
    from lexiconlocal import embed as embed_mod

    recorder = _RecordingClient()
    monkeypatch.setattr(embed_mod.httpx, "Client", lambda **kw: recorder)
    with pytest.raises(embed_mod.EmbedTargetRefused):
        embed_mod.Embedder(host="http://192.168.1.50:11434")
    assert recorder.calls == []


def test_cloud_model_names_are_refused():
    from lexiconlocal.embed import EmbedTargetRefused, is_cloud_model, require_local_model

    assert is_cloud_model("nomic-embed-text:cloud")
    assert not is_cloud_model("nomic-embed-text")
    with pytest.raises(EmbedTargetRefused):
        require_local_model("nomic-embed-text:cloud")


def test_a_cloud_tagged_entry_does_not_satisfy_local_model_discovery(monkeypatch):
    """`nomic-embed-text:cloud` must not answer for `nomic-embed-text`.

    Stripping the tag before comparing meant a machine holding only the hosted
    model passed preflight and embedded the corpus through the vendor.
    """
    from lexiconlocal import embed as embed_mod

    class _TagsOnly:
        def get(self, url, **kw):  # noqa: ANN001
            class R:
                status_code = 200

                @staticmethod
                def raise_for_status():
                    return None

                @staticmethod
                def json():
                    return {"models": [{"name": "nomic-embed-text:cloud"}]}
            return R()

        def post(self, url, **kw):  # noqa: ANN001
            raise AssertionError("must not embed when no local model is present")

        def close(self) -> None:
            pass

    monkeypatch.setattr(embed_mod.httpx, "Client", lambda **kw: _TagsOnly())
    emb = embed_mod.Embedder()
    with pytest.raises(embed_mod.EmbedError) as ei:
        emb.preflight()
    assert "cloud" in str(ei.value).lower()


def test_search_refuses_a_nonlocal_host_instead_of_degrading(monkeypatch, capsys):
    """A refused target is an operator error, not a missing service.

    `cmd_search` degrades to lexical-only when Ollama is unreachable, which is
    right. Routing a *refusal* down that path answered the query while quietly
    ignoring the `--host` that was asked for, because EmbedTargetRefused is an
    EmbedError. It must stop instead.
    """
    import argparse

    from lexiconlocal import cli

    args = argparse.Namespace(
        config=None, model="nomic-embed-text", host="http://192.168.1.50:11434",
        no_vector=False, query="anything", limit=5, project=None, source_type=None,
        after=None, before=None, kind=None, json=False, exact=False,
    )
    assert cli.cmd_search(args) == 2
    assert "REFUSED" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Stage 2 — surfaces that describe behaviour accurately
# --------------------------------------------------------------------------

def test_mcp_advertises_the_installed_package_version():
    """One authoritative version, read rather than restated.

    The server carried its own literal and drifted: it told every client 0.2.0
    while the package was 0.3.0. Asserting equality rather than a fixed string
    keeps this test correct when the version next changes.
    """
    from importlib.metadata import version

    from lexiconlocal.mcp_server import _package_version

    assert _package_version() == version("lexiconlocal")


def test_the_absent_banner_has_one_definition():
    """CLI and MCP must not drift into two different warnings."""
    from lexiconlocal import mcp_server, search

    assert mcp_server.ABSENT_BANNER is search.ABSENT_BANNER


def test_human_search_output_leads_with_confidence_and_keeps_score(capsys):
    import argparse

    from lexiconlocal import cli
    from lexiconlocal.search import Result

    r = Result(
        chunk_id=1, path="/x/y.md", title="T", project="P",
        source_type="lexicon", doc_date="2026-01-01", chunk_ord=0,
        chunk_kind="prose", excerpt="body", score=0.1234,
        matched_by=["fts"], confidence=0.91,
    )
    cli._render_results(argparse.Namespace(json=False), [r])
    out = capsys.readouterr().out
    assert "conf=0.91" in out, "confidence must be shown"
    assert "0.1234" in out, "score must remain as secondary diagnostics"
    assert out.index("conf=") < out.index("score"), "confidence leads"


def test_low_median_confidence_emits_the_coverage_warning(capsys):
    import argparse

    from lexiconlocal import cli
    from lexiconlocal.search import ABSENT_BANNER, Result

    weak = [Result(chunk_id=i, path=f"/x/{i}.md", title="T", project="P",
                   source_type="lexicon", doc_date="2026-01-01", chunk_ord=0,
                   chunk_kind="prose", excerpt="body", score=0.01,
                   matched_by=["fts"], confidence=0.20) for i in range(3)]
    cli._render_results(argparse.Namespace(json=False), weak)
    assert ABSENT_BANNER in capsys.readouterr().out


def test_confident_results_do_not_emit_the_coverage_warning(capsys):
    import argparse

    from lexiconlocal import cli
    from lexiconlocal.search import ABSENT_BANNER, Result

    strong = [Result(chunk_id=i, path=f"/x/{i}.md", title="T", project="P",
                     source_type="lexicon", doc_date="2026-01-01", chunk_ord=0,
                     chunk_kind="prose", excerpt="body", score=0.5,
                     matched_by=["fts"], confidence=0.95) for i in range(3)]
    cli._render_results(argparse.Namespace(json=False), strong)
    assert ABSENT_BANNER not in capsys.readouterr().out


def test_json_search_output_shape_is_unchanged(capsys):
    """JSON is a public surface; Stage 2 changes the human view only."""
    import argparse
    import json as _json

    from lexiconlocal import cli
    from lexiconlocal.search import Result

    r = Result(
        chunk_id=1, path="/x/y.md", title="T", project="P",
        source_type="lexicon", doc_date="2026-01-01", chunk_ord=3,
        chunk_kind="prose", excerpt="body", score=0.1234,
        matched_by=["fts"], confidence=0.91,
    )
    cli._render_results(argparse.Namespace(json=True), [r])
    payload = _json.loads(capsys.readouterr().out)
    assert payload == [r.as_dict()]
    assert set(payload[0]) == set(r.as_dict())


# --------------------------------------------------------------------------
# Stage 3 — lexicon_read refuses to guess
# --------------------------------------------------------------------------

def _reader(indexed):
    """A read-only Searcher over the indexed fixture corpus."""
    from lexiconlocal.search import Searcher
    cfg, _ = indexed
    return Searcher(cfg, None)


def test_exact_path_wins_over_partial_matches(indexed):
    s = _reader(indexed)
    try:
        rows = s.conn.execute("SELECT path FROM documents ORDER BY path").fetchall()
        exact = rows[0]["path"]
        got = s.read(exact)
        assert got.get("path") == exact, got.get("error")
    finally:
        s.close()


def test_a_unique_partial_path_still_resolves(indexed):
    s = _reader(indexed)
    try:
        full = s.conn.execute(
            "SELECT path FROM documents WHERE path LIKE '%mission.md' LIMIT 1"
        ).fetchone()["path"]
        got = s.read("mission.md")
        assert got.get("path") == full, got.get("error")
    finally:
        s.close()


def test_an_ambiguous_partial_path_refuses_to_guess(indexed):
    """Several matches must produce a refusal, not an arbitrary first row."""
    s = _reader(indexed)
    try:
        n = s.conn.execute(
            "SELECT COUNT(*) c FROM documents WHERE path LIKE '%.md'"
        ).fetchone()["c"]
        assert n > 1, "fixture must have several .md documents for this to mean anything"
        got = s.read(".md")
        assert "error" in got
        assert "refusing to guess" in got["error"]
        assert len(got["candidates"]) > 1
        assert got["candidates"] == sorted(got["candidates"]), "must be deterministic"
    finally:
        s.close()


def test_the_candidate_list_is_capped(indexed):
    from lexiconlocal.search import AMBIGUOUS_READ_LIMIT

    s = _reader(indexed)
    try:
        got = s.read("/")  # matches every document
        assert "error" in got
        assert len(got["candidates"]) <= AMBIGUOUS_READ_LIMIT
    finally:
        s.close()


def test_like_wildcards_in_the_path_are_literal(indexed):
    """`_` and `%` are ordinary characters in a path, not pattern syntax.

    Unescaped, `_` matches any character -- so `a_b` would silently match `axb`.
    Real paths are full of underscores, so this was not a corner case.
    """
    s = _reader(indexed)
    try:
        assert s.conn.execute(
            "SELECT COUNT(*) c FROM documents WHERE path LIKE '%mission.md'"
        ).fetchone()["c"] >= 1
        # 'mission_md' only matches 'mission.md' if `_` is treated as a wildcard.
        got = s.read("mission_md")
        assert "error" in got and "No indexed document" in got["error"], got
    finally:
        s.close()


def test_a_missing_path_still_reports_not_found(indexed):
    s = _reader(indexed)
    try:
        got = s.read("definitely-not-in-this-corpus.xyz")
        assert "No indexed document" in got.get("error", "")
        assert "candidates" not in got
    finally:
        s.close()


# --------------------------------------------------------------------------
# Stage 4.1 — filters scope retrieval instead of trimming its output
# --------------------------------------------------------------------------
def test_the_eligible_count_joins_only_what_the_filter_needs(indexed):
    """A `kind` filter must not drag in `documents`.

    With the join, counting tool-event chunks measured 115 ms on the live index;
    without it, 4 ms off a covering index. Same answer, different query.
    """
    from lexiconlocal.search import _Filters

    cfg, _ = indexed
    s = Searcher(cfg, FakeEmbedder())
    try:
        kind_only = _Filters(kind="tool_event")
        assert kind_only.needs_documents is False
        assert _Filters(source_type="lexicon").needs_documents is True
        assert _Filters(after="2026-01-01").needs_documents is True
        direct = s.conn.execute(
            "SELECT COUNT(*) n FROM chunks WHERE kind='tool_event'"
        ).fetchone()["n"]
        assert s._eligible_chunk_count(kind_only) == direct
    finally:
        s.close()


# --------------------------------------------------------------------------
# Proxy independence
#
# Validating the host proved where a request was *pointed*, not where it would
# *travel*. httpx honours HTTP_PROXY / ALL_PROXY by default and applies them to
# loopback URLs unless NO_PROXY happens to exclude them, so an environment
# variable could route corpus text through a proxy while every host check
# passed. Asserted through the transport httpx actually selects, not a flag.
# --------------------------------------------------------------------------

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "http_proxy", "https_proxy", "all_proxy", "no_proxy")


def _pool_name(client, url="http://localhost:11434/api/embed"):
    """Which httpcore pool httpx would use — ConnectionPool or HTTPProxy."""
    import httpx as _httpx
    return type(getattr(client._transport_for_url(_httpx.URL(url)), "_pool", None)).__name__


@pytest.mark.parametrize("proxy_env", [
    {"ALL_PROXY": "http://198.51.100.9:3128"},
    {"HTTP_PROXY": "http://198.51.100.9:3128"},
    {"HTTPS_PROXY": "http://198.51.100.9:3128", "ALL_PROXY": "http://198.51.100.9:3128"},
])
def test_ollama_traffic_ignores_environment_proxies(monkeypatch, proxy_env):
    from lexiconlocal.embed import ollama_client

    for v in _PROXY_VARS:
        monkeypatch.delenv(v, raising=False)
    for k, v in proxy_env.items():
        monkeypatch.setenv(k, v)

    with ollama_client() as client:
        assert _pool_name(client) == "ConnectionPool", (
            "loopback Ollama traffic was routed through a proxy"
        )


def test_the_proxy_risk_this_guards_against_is_real(monkeypatch):
    """A default httpx client really does proxy loopback — this is not theatre.

    If httpx ever stops honouring proxy variables for loopback URLs, this test
    fails and the guard above can be reconsidered. Until then it documents why
    the guard exists.
    """
    import httpx

    for v in _PROXY_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("ALL_PROXY", "http://198.51.100.9:3128")
    with httpx.Client() as default:
        assert _pool_name(default) == "HTTPProxy"


def test_every_ollama_call_path_uses_the_shared_client(monkeypatch):
    """Embedder and both preflight probes must go through one factory."""
    from lexiconlocal import embed as embed_mod
    from lexiconlocal import preflight as pf

    made: list[bool] = []
    real = embed_mod.ollama_client

    def counting(*a, **k):
        made.append(True)
        return real(*a, **k)

    monkeypatch.setattr(embed_mod, "ollama_client", counting)
    monkeypatch.setattr(pf, "ollama_client", counting)

    embed_mod.Embedder().close()
    pf._tags("http://127.0.0.1:1")          # refused connection is fine; the client is what matters
    pf.check_embedding(host="http://127.0.0.1:1")
    assert len(made) == 3, "a call path bypassed the shared Ollama client"


def test_the_shared_client_sets_trust_env_false():
    from lexiconlocal.embed import ollama_client

    with ollama_client() as c:
        assert c.trust_env is False


# --------------------------------------------------------------------------
# Cloud-tag recognition
#
# Ollama writes hosted models two ways. Matching only `:cloud` caught
# `minimax-m3:cloud` and let `gpt-oss:120b-cloud` through -- a guard that
# covered one of the forms actually in use.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "minimax-m3:cloud",
    "gpt-oss:120b-cloud",
    "qwen3-coder:480b-cloud",
    "GEMMA4:31B-CLOUD",
    "Some-Model:CLOUD",
])
def test_every_ollama_cloud_tag_form_is_rejected(name):
    from lexiconlocal.embed import EmbedTargetRefused, is_cloud_model, require_local_model

    assert is_cloud_model(name), name
    with pytest.raises(EmbedTargetRefused):
        require_local_model(name)


@pytest.mark.parametrize("name", [
    "nomic-embed-text",
    "nomic-embed-text:latest",
    "cloudy-thing:latest",      # "cloud" appears, but not as the tag
    "my-cloud-model:v2",        # ditto
    "mxbai-embed-large:335m",
])
def test_ordinary_local_models_are_not_mistaken_for_cloud(name):
    from lexiconlocal.embed import is_cloud_model, require_local_model

    assert not is_cloud_model(name), name
    assert require_local_model(name) == name


def test_one_predicate_governs_both_modules():
    """preflight must not keep its own spelling of the rule."""
    from lexiconlocal import preflight as pf
    from lexiconlocal.embed import is_cloud_model

    assert pf.is_cloud_model is is_cloud_model


def test_preflight_discovery_rejects_a_sized_cloud_tag():
    """A `120b-cloud` entry must not satisfy local availability."""
    from lexiconlocal.preflight import check_model

    tags = {"models": [{"name": "gpt-oss:120b-cloud"}]}
    c = check_model(tags, model="gpt-oss")
    assert not c.ok
    assert "cloud" in c.detail.lower()


def test_a_requested_cloud_model_never_reaches_the_embed_endpoint(monkeypatch):
    """The refusal must land before any request carrying corpus text."""
    from lexiconlocal import embed as embed_mod

    recorder = _RecordingClient()
    monkeypatch.setattr(embed_mod, "ollama_client", lambda *a, **k: recorder)
    with pytest.raises(embed_mod.EmbedTargetRefused):
        embed_mod.Embedder(model="gpt-oss:120b-cloud")
    assert recorder.calls == [], "a cloud model reached the network"


# --------------------------------------------------------------------------
# Work Package B — filtered-retrieval regressions that cannot pass vacuously
#
# The Stage 4 tests asserted `all(r.<field> == expected for r in hits)`, which
# an empty result list satisfies. They proved a filter never returned something
# wrong; they never proved it returned the right thing. Every test below names a
# target and asserts that target came back.
# --------------------------------------------------------------------------

#: A token that appears nowhere else in the fixtures, so BM25 competition is
#: exactly what these tests construct and nothing more.
TOKEN = "zorblax"


@pytest.fixture
def retrieval_corpus(lexicon_tree):
    """A controlled corpus: one target per scenario, plus stronger distractors.

    Distractors repeat TOKEN so they outrank the targets on BM25. Under the old
    global-then-filter behaviour they would fill a reduced candidate pool and
    starve the target out; under scoped retrieval they are excluded before
    ranking, so the target survives.
    """
    repos = lexicon_tree.parent / "programming"
    strong = " ".join([TOKEN] * 40)

    # Alpha: the in-date target, and a stronger out-of-date sibling.
    _write(repos / "Alpha" / f"target-2026-08-15.md", f"# Alpha target\n\n{TOKEN} appears once.\n")
    _write(repos / "Alpha" / f"alpha-old-2026-01-10.md", f"# Alpha old\n\n{strong}\n")
    # Beta: in date range, wrong project — the cross-filter distractor.
    _write(repos / "Beta" / f"beta-2026-08-16.md", f"# Beta\n\n{strong}\n")
    # More out-of-date bulk, to exhaust a reduced pool on its own.
    for i in range(4):
        _write(repos / "Beta" / f"bulk-{i}-2026-02-0{i + 1}.md", f"# Bulk {i}\n\n{strong}\n")
    # A lexicon-tier note carrying the token, for the source-type case.
    _write(lexicon_tree / "projects" / "alpha" / "overview.md",
           f"# Alpha overview\n\nDate: 2026-08-15\n\n{TOKEN} in a curated note.\n")

    # A transcript whose *tool* record carries the token, with stronger prose
    # in the same session competing for it.
    tdir = lexicon_tree / "archive" / "claude-code" / "-Users-operator-programming-Alpha"
    _write_jsonl(tdir / "toolcase.jsonl", [
        {"type": "user", "sessionId": "sess-zorb", "cwd": str(repos / "Alpha"),
         "timestamp": "2026-08-15T10:00:00Z",
         "message": {"role": "user", "content": f"prose {strong}"}},
        {"type": "assistant", "sessionId": "sess-zorb", "timestamp": "2026-08-15T10:00:05Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": f"more prose {strong}"},
             {"type": "tool_use", "name": "Bash",
              "input": {"command": f"run --flag {TOKEN}", "description": "the tool target"}},
         ]}},
    ])

    cfg = load_config(lexicon_tree / "config.yaml")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    return cfg


def _paths(results):
    return [r.path for r in results]


def test_a_date_scoped_target_is_retrieved_despite_stronger_out_of_date_matches(
    retrieval_corpus, monkeypatch
):
    """B1 — the starvation case, proven by retrieval rather than by absence.

    The pool is shrunk so the out-of-date distractors would fill it entirely.
    Scoping first is the only reason the target can come back.
    """
    import lexiconlocal.search as search_mod

    monkeypatch.setattr(search_mod, "BROAD_CANDIDATES", 3)
    monkeypatch.setattr(search_mod, "CANDIDATES", 3)
    s = Searcher(retrieval_corpus, FakeEmbedder())
    try:
        hits = s.search(TOKEN, after="2026-08-01", limit=10)
        assert hits, "the in-date target was starved out of the candidate pool"
        assert any("target-2026-08-15.md" in p for p in _paths(hits)), _paths(hits)
        assert not any("2026-01-10" in p or "2026-02-0" in p for p in _paths(hits)), _paths(hits)
    finally:
        s.close()


def test_a_project_and_date_conjunction_returns_only_the_intended_target(retrieval_corpus):
    """B5 — both filters at once, with a distractor that defeats each alone."""
    s = Searcher(retrieval_corpus, FakeEmbedder())
    try:
        hits = s.search(TOKEN, project="Alpha", after="2026-08-01", limit=10)
        assert hits, "conjunction of project and date returned nothing"
        paths = _paths(hits)
        assert any("target-2026-08-15.md" in p for p in paths), paths
        assert not any("alpha-old" in p for p in paths), "same project, wrong date"
        assert not any("/Beta/" in p for p in paths), "right date, wrong project"
    finally:
        s.close()


def test_date_bounds_are_inclusive_on_both_ends(retrieval_corpus):
    """B4 — after == before == the target's own day must find it."""
    s = Searcher(retrieval_corpus, FakeEmbedder())
    try:
        hits = s.search(TOKEN, after="2026-08-15", before="2026-08-15", limit=10)
        assert hits, "an inclusive single-day window returned nothing"
        assert any("target-2026-08-15.md" in p for p in _paths(hits)), _paths(hits)
    finally:
        s.close()


def test_a_source_type_target_survives_candidate_truncation(retrieval_corpus, monkeypatch):
    """B6 — the lexicon-tier note is retrievable though repo-docs outrank it."""
    import lexiconlocal.search as search_mod

    monkeypatch.setattr(search_mod, "BROAD_CANDIDATES", 3)
    s = Searcher(retrieval_corpus, FakeEmbedder())
    try:
        hits = s.search(TOKEN, source_type="lexicon", limit=10)
        assert hits, "the lexicon-tier target was starved by stronger repo-docs"
        assert all(r.source_type == "lexicon" for r in hits)
        assert any("projects/alpha/overview.md" in p for p in _paths(hits)), _paths(hits)
    finally:
        s.close()


def test_a_tool_event_target_is_retrieved_not_merely_unstarved(retrieval_corpus):
    """B2 — prove retrieval, and prove the vector leg never ran.

    The earlier version asserted only that no vector leg was called, which is
    true of a search that returns nothing at all.
    """
    s = Searcher(retrieval_corpus, FakeEmbedder())
    calls: list[int] = []
    real_vec = s._vec_leg
    s._vec_leg = lambda q, limit, filters=None: (calls.append(limit), real_vec(q, limit, filters))[1]
    try:
        hits = s.search(TOKEN, kind="tool_event", limit=10)
        assert hits, "the tool-event target was not retrieved"
        assert all(r.chunk_kind == "tool_event" for r in hits)
        assert any(TOKEN in r.excerpt.lower() for r in hits), [r.excerpt[:80] for r in hits]
        assert calls == [], "a vector leg ran for chunks that carry no vectors"
    finally:
        s.close()


def test_an_undated_document_is_excluded_by_either_bound_while_a_dated_one_is_returned(
    retrieval_corpus,
):
    """B3 — the asymmetry, with a target proving the search still works.

    Markdown always receives a date (filename, header, or mtime), so an undated
    document is made here the only way one really arises: a row whose date the
    parser could not determine.
    """
    import sqlite3

    conn = sqlite3.connect(retrieval_corpus.db_path)
    conn.execute(
        "UPDATE documents SET doc_date = NULL WHERE path LIKE '%beta-2026-08-16.md'"
    )
    conn.commit()
    conn.close()

    s = Searcher(retrieval_corpus, FakeEmbedder())
    try:
        for kwargs in ({"after": "2026-01-01"}, {"before": "2099-01-01"}):
            hits = s.search(TOKEN, limit=20, **kwargs)
            assert hits, f"no results at all for {kwargs} — the assertion below would be vacuous"
            assert all(r.doc_date for r in hits), f"an undated document satisfied {kwargs}"
            assert not any("beta-2026-08-16.md" in r.path for r in hits), kwargs
        # and without a bound it comes back, so the exclusion is the filter's doing
        unfiltered = s.search(TOKEN, limit=20)
        assert any("beta-2026-08-16.md" in r.path for r in unfiltered), _paths(unfiltered)
    finally:
        s.close()


# ---------------------------------------------------------------------------
# JSON documents: declared data files rendered and indexed as `data-doc`
# ---------------------------------------------------------------------------

EDITION = {
    "date": "2026-08-30",
    "prime_headline": "Sails trimmed, a lantern relit, and the harbour tide turns",
    "summary": "The lighthouse crew fixed the lantern this week while the harbour master reopened the east quay.",
    "hero_image": {"url": "https://example.invalid/lantern.jpg", "alt": "Lantern lens, official photo",
                   "crop_x": 0.5, "natural_w": 2400},
    "lead_stories": [
        {"id": "cluster-01", "headline": "The east quay reopens after the storm repairs",
         "dek": "Dredging finished two days early and the ferry timetable is back.",
         "take": "Expect the freight rate to fall once the second berth clears.",
         "sources": [{"id": "s1", "url": "https://example.invalid/a", "title": "Quay reopens ahead of schedule",
                      "published": "2026-08-29T10:00:00Z", "lang": "en", "tier": 1}]},
    ],
    "community": [{"title": "A brick-built lantern by the harbour society", "type": "video",
                   "url": "https://example.invalid/v"}],
    "empty_section": [],
    "meta": {"edition_id": "ED-12", "total_leads": 1, "secret": "sk-abcdefghijklmnopqrstuvwxyz012345"},
}


def _json_tree(lexicon_tree, *, declare: bool = True):
    import json as _json
    from tests.conftest import CONFIG_TEMPLATE, _write

    root = lexicon_tree
    repos = root.parent / "programming"
    _write(repos / "Lighthouse" / "site" / "data" / "editions" / "2026-08-30.json",
           _json.dumps(EDITION))
    _write(repos / "Lighthouse" / "package-lock.json", _json.dumps({"name": "x", "lockfileVersion": 3}))
    extra = 'json_documents:\n  - "**/data/editions/*.json"\n' if declare else ""
    _write(root / "config.yaml", CONFIG_TEMPLATE.format(root=root, repos=repos) + extra)
    cfg = load_config(root / "config.yaml")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    return cfg


def _docs(cfg, where: str):
    conn = sqlite3.connect(cfg.db_path)
    try:
        return conn.execute(f"SELECT path, source_type, project, doc_date, title, extra_json "
                            f"FROM documents WHERE {where}").fetchall()
    finally:
        conn.close()


def test_glob_to_regex_spans_directories_only_with_double_star():
    from lexiconlocal.config import glob_match

    assert glob_match("**/data/editions/*.json", "site/data/editions/2026-08-30.json")
    assert glob_match("**/data/editions/*.json", "data/editions/x.json")
    assert not glob_match("**/data/editions/*.json", "data/editions/sub/x.json")
    assert not glob_match("data/*.json", "site/data/x.json")
    assert glob_match("site/**", "site/a/b/c.json")
    assert glob_match("?.json", "a.json") and not glob_match("?.json", "ab.json")


def test_declared_json_is_indexed_as_a_data_doc_with_project_and_date(lexicon_tree):
    cfg = _json_tree(lexicon_tree)
    rows = _docs(cfg, "source_type='data-doc'")
    assert len(rows) == 1, rows
    path, st, project, doc_date, title, extra = rows[0]
    assert path.endswith("2026-08-30.json") and project == "Lighthouse"
    assert doc_date == "2026-08-30", "the date in the filename wins"
    assert title == "Sails trimmed, a lantern relit, and the harbour tide turns"
    assert json.loads(extra)["format"] == "json-document"
    assert not _docs(cfg, "path LIKE '%package-lock.json'"), "an undeclared .json is not a document"


def test_undeclared_json_is_never_walked(lexicon_tree):
    cfg = _json_tree(lexicon_tree, declare=False)
    assert not _docs(cfg, "source_type='data-doc'")
    assert not _docs(cfg, "path LIKE '%.json'")


def test_json_document_renders_content_and_drops_plumbing(lexicon_tree):
    cfg = _json_tree(lexicon_tree)
    conn = sqlite3.connect(cfg.db_path)
    try:
        text = "\n".join(r[0] for r in conn.execute(
            "SELECT c.text FROM chunks c JOIN occurrences o ON o.chunk_hash=c.content_hash "
            "JOIN documents d ON d.id=o.doc_id WHERE d.source_type='data-doc' ORDER BY o.ord"))
    finally:
        conn.close()
    assert "## lead_stories" in text and "- The east quay reopens after the storm repairs" in text
    assert "dek: Dredging finished two days early" in text
    assert "take: Expect the freight rate to fall" in text
    assert "Quay reopens ahead of schedule" in text, "nested source titles are content"
    assert "A brick-built lantern by the harbour society" in text
    assert "example.invalid" not in text, "URLs are plumbing"
    assert "cluster-01" not in text and "crop_x" not in text and "ED-12" not in text
    assert "## empty_section" not in text, "an empty section renders nothing"
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in text, "redaction applies to data files too"


def test_json_document_falls_back_to_a_top_level_date_and_the_stem(tmp_path):
    from lexiconlocal.parsers.jsondoc import parse_json_document

    p = tmp_path / "edition-twelve.json"
    p.write_text(json.dumps({"published_at": "2026-07-04T09:00:00Z",
                             "body": "Twelve paragraphs of harbour news follow here."}))
    doc = parse_json_document(p, source_type="data-doc", project="P", root="r")
    assert doc is not None and doc.doc_date == "2026-07-04" and doc.title == "edition-twelve"


def test_json_document_with_nothing_to_say_is_skipped_and_bad_json_fails_loud(tmp_path):
    from lexiconlocal.parsers.jsondoc import parse_json_document

    p = tmp_path / "ids.json"
    p.write_text(json.dumps({"id": "abc", "count": 3, "tags": ["a", "b"]}))
    assert parse_json_document(p, source_type="data-doc", project=None, root=None) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ValueError):
        parse_json_document(bad, source_type="data-doc", project=None, root=None)


def test_invalid_declared_json_is_recorded_as_an_indexer_error(lexicon_tree):
    from tests.conftest import _write
    _write(lexicon_tree.parent / "programming" / "Lighthouse" / "site" / "data" / "editions" / "broken.json",
           "{not json")
    cfg = _json_tree(lexicon_tree)
    conn = sqlite3.connect(cfg.db_path)
    try:
        errors = conn.execute("SELECT errors_json FROM ingest_runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert errors and "broken.json" in (errors[0] or ""), errors


def test_data_docs_are_searchable_and_filterable_by_source_type(lexicon_tree):
    from lexiconlocal.search import Searcher

    cfg = _json_tree(lexicon_tree)
    s = Searcher(cfg, FakeEmbedder())
    hits = s.search("east quay reopens after the storm", source_type="data-doc", limit=3)
    assert hits and hits[0].source_type == "data-doc" and hits[0].project == "Lighthouse"
