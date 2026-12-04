"""Phase 5 D2/D6: does the system notice when its own automation stops?

The 2026-08-19 outage was not a crash. Three LaunchAgents were switched off in
System Settings, ``launchctl`` forgot them, capture stopped, and nothing said a
word for most of a day. Every test here exists because some check would have
caught that and did not exist.
"""

from __future__ import annotations

import json
import os
import textwrap

import pytest
from pathlib import Path

from lexiconlocal import agents as A
from lexiconlocal import registration as R

# A trimmed `sfltool dumpbtm`, in the real layout: Disposition precedes
# Identifier, and the identifier carries a numeric type prefix.
BTM_DUMP = """\
========================
 Records for UID 501 : ABCD
========================

 Items:

 #1:
                 UUID: 11111111-1111-1111-1111-111111111111
                 Name: bash
                 Type: legacy agent (0x10008)
          Disposition: [enabled, allowed, notified] (0x8)
           Identifier: 8.com.example.fine
                  URL: file:///Users/x/Library/LaunchAgents/com.example.fine.plist

 #2:
                 UUID: 22222222-2222-2222-2222-222222222222
                 Name: bash
                 Type: legacy agent (0x10008)
          Disposition: [enabled, disallowed, notified] (0x9)
           Identifier: 8.com.lexiconlocal.daily
                  URL: file:///Users/x/Library/LaunchAgents/com.lexiconlocal.daily.plist
"""


# ---------------------------------------------------------------------------
# BTM parsing
# ---------------------------------------------------------------------------

def test_btm_parses_disposition_per_label(monkeypatch):
    monkeypatch.setenv("LEXICON_BTM", "force")
    monkeypatch.setattr(A, "_run", lambda cmd, timeout=15.0: BTM_DUMP)
    d = A.btm_dispositions()
    assert d["com.example.fine"] == "enabled, allowed, notified"
    assert d["com.lexiconlocal.daily"] == "enabled, disallowed, notified"


def test_btm_empty_read_is_unknown_not_allowed(monkeypatch):
    """An unreadable BTM must not be mistaken for a clean bill of health.

    A transient empty read was observed converting a real FAIL into a pass.
    """
    monkeypatch.setenv("LEXICON_BTM", "force")
    monkeypatch.setattr(A, "_run", lambda cmd, timeout=15.0: "")
    assert A.btm_dispositions() == {}
    st = A.AgentState("l", "p", Path("/nope"), True, True, disposition=None)
    assert st.allowed is None


def test_btm_read_is_skipped_when_unattended(monkeypatch):
    """An unattended caller must never execute sfltool at all.

    ``sfltool dumpbtm`` raises the macOS admin-password dialog via authd.
    Observed 2026-08-21: opening a Claude conversation fired the SessionEnd
    hook, the watchdog ran, and a password prompt appeared out of nowhere.
    """
    monkeypatch.delenv("LEXICON_BTM", raising=False)
    monkeypatch.setattr(A.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(A.sys.stdout, "isatty", lambda: False)
    calls: list[list[str]] = []
    monkeypatch.setattr(A, "_run", lambda cmd, timeout=15.0: calls.append(cmd) or BTM_DUMP)
    assert A.btm_dispositions() == {}
    assert not calls, "the gate must short-circuit before any subprocess"


def test_btm_skip_wins_even_interactively(monkeypatch):
    monkeypatch.setenv("LEXICON_BTM", "skip")
    monkeypatch.setattr(A.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(A, "_run", lambda cmd, timeout=15.0: BTM_DUMP)
    assert A.btm_dispositions() == {}


# ---------------------------------------------------------------------------
# Agent state: loaded is not the same as runnable
# ---------------------------------------------------------------------------

def _state(**kw):
    base = dict(label="com.lexiconlocal.daily", purpose="x", plist=Path("/p"),
                plist_exists=True, loaded=True, disposition="enabled, allowed, notified")
    base.update(kw)
    return A.AgentState(**base)


def test_loaded_but_disallowed_is_not_ok():
    """The exact state after `launchctl bootstrap` on a switched-off agent.

    launchctl accepts it and `launchctl list` shows it, but macOS removes it
    again. A check that only asked "is it loaded" would report green.
    """
    st = _state(disposition="enabled, disallowed, notified")
    assert st.loaded is True
    assert st.allowed is False
    assert st.ok is False
    assert "System Settings" in st.problem()


def test_healthy_agent_is_ok():
    assert _state().ok is True
    assert _state().problem() == ""


def test_missing_plist_and_unloaded_are_reported_distinctly():
    assert "plist missing" in _state(plist_exists=False).problem()
    assert "not registered" in _state(loaded=False).problem()


def test_unknown_btm_does_not_fail_the_check():
    """On a machine without sfltool, unknown must not mean broken."""
    assert _state(disposition=None).ok is True


# ---------------------------------------------------------------------------
# Detection records (amendment A2)
# ---------------------------------------------------------------------------

def test_detection_record_captures_the_diagnostic_fields(monkeypatch):
    monkeypatch.setattr(A, "_run", lambda cmd, timeout=15.0: "")
    monkeypatch.setattr(A, "_boot_time", lambda: "2026-08-07T07:37:37")
    monkeypatch.setattr(A, "_uptime_seconds", lambda: 1_073_000)
    rec = A.detection_record([
        _state(disposition="enabled, disallowed, notified"),
        _state(label="com.lexiconlocal.golden"),
    ])
    assert rec["uptime_seconds"] == 1_073_000
    assert rec["boot_time"] == "2026-08-07T07:37:37"
    assert "session_manager" in rec and "console_user" in rec
    assert [p["label"] for p in rec["problems"]] == ["com.lexiconlocal.daily"]
    assert rec["problems"][0]["disposition"] == "enabled, disallowed, notified"
    assert rec["healthy"] == ["com.lexiconlocal.golden"]
    assert rec["detected_at"]


def test_detections_are_append_only(tmp_path: Path):
    A.append_detection(tmp_path, {"detected_at": "a"})
    path = A.append_detection(tmp_path, {"detected_at": "b"})
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert [json.loads(x)["detected_at"] for x in lines] == ["a", "b"]


def test_watchdog_records_and_notifies_only_on_failure(tmp_path: Path, monkeypatch):
    calls: list[list[str]] = []

    class _Done:
        stdout = ""

    def _fake_run(cmd, **kw):
        calls.append(cmd)
        return _Done()

    # Patch subprocess itself rather than `_run`, so the notification path is
    # exercised end to end; `_run`'s own probes land in `calls` too, hence the
    # osascript-specific assertions below.
    monkeypatch.setattr(A.subprocess, "run", _fake_run)

    monkeypatch.setattr(A, "agent_states", lambda: [_state()])
    states, path = A.watchdog(tmp_path)
    assert path is None, "a healthy check must record nothing"
    assert not [c for c in calls if "osascript" in c[0]], "and must not notify"

    monkeypatch.setattr(
        A, "agent_states",
        lambda: [_state(disposition="enabled, disallowed, notified")],
    )
    states, path = A.watchdog(tmp_path)
    assert path is not None and path.exists()
    notifications = [c for c in calls if "osascript" in c[0]]
    assert len(notifications) == 1
    assert "display notification" in notifications[0][-1]
    assert "com.lexiconlocal.daily".rsplit(".", 1)[-1] in notifications[0][-1]


# ---------------------------------------------------------------------------
# MCP registration (D6 / amendment A3)
# ---------------------------------------------------------------------------

def test_json_client_registered(tmp_path: Path):
    cmd = tmp_path / "lexicon-mcp"
    cmd.write_text("#!/bin/sh\n")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"lexicon": {"command": str(cmd)}}}))
    r = R._json_client("X", cfg)
    assert r.registered and r.command_ok and r.ok


def test_json_client_missing_entry_is_a_failure(tmp_path: Path):
    """Exactly Claude Desktop's state: a config with other servers but not ours."""
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"apple-dev": {"command": "/bin/true"}}}))
    r = R._json_client("Claude Desktop", cfg)
    assert not r.registered and not r.ok
    assert "NOT registered" in r.detail()


def test_registered_but_command_gone_is_a_failure(tmp_path: Path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"lexicon": {"command": "/no/such/bin"}}}))
    r = R._json_client("X", cfg)
    assert r.registered and not r.ok
    assert "command missing" in r.detail()


def test_absent_client_config_is_not_a_failure(tmp_path: Path):
    r = R._json_client("X", tmp_path / "absent.json")
    assert r.ok and not r.config_exists


def test_codex_toml_is_read_without_a_toml_parser(tmp_path: Path):
    cmd = tmp_path / "lexicon-mcp"
    cmd.write_text("#!/bin/sh\n")
    cfg = tmp_path / "config.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [projects."/some/path"]
        trust_level = "trusted"

        [mcp_servers.lexicon]
        command = "{cmd}"

        [mcp_servers.other]
        command = "/bin/true"
        """))
    r = R._codex(cfg)
    assert r.registered and r.command == str(cmd) and r.ok


def test_codex_without_the_table_is_a_failure(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[mcp_servers.other]\ncommand = "/bin/true"\n')
    assert not R._codex(cfg).registered


def test_codex_survives_unrelated_syntax_errors(tmp_path: Path):
    """A broken line elsewhere must not turn into 'not registered'."""
    cmd = tmp_path / "lexicon-mcp"
    cmd.write_text("#!/bin/sh\n")
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'this is = = not valid toml\n\n[mcp_servers.lexicon]\ncommand = "{cmd}"\n')
    assert R._codex(cfg).ok


# ---------------------------------------------------------------------------
# Capture freshness (D2 item 5)
# ---------------------------------------------------------------------------

def _capture_probe(cfg, tmp_path):
    live = tmp_path / "live"
    arch = cfg.lexicon_root / "archive" / "probe"
    for d in (live, arch):
        d.mkdir(parents=True, exist_ok=True)
    return live, arch


def _place(live, arch, name, age_hours, *, archived=True, now=None,
           body="{}", archived_body=None):
    """A session written *age_hours* ago, mirrored into the archive as rsync
    would: same relative name, same bytes."""
    import time as _t
    now = _t.time() if now is None else now
    t = now - age_hours * 3600
    (live / name).parent.mkdir(parents=True, exist_ok=True)
    (live / name).write_text(body)
    os.utime(live / name, (t, t))
    if archived:
        (arch / name).parent.mkdir(parents=True, exist_ok=True)
        (arch / name).write_text(body if archived_body is None else archived_body)
        os.utime(arch / name, (t, t))


def test_capture_freshness_flags_a_genuinely_uncaptured_session(lexicon_tree: Path, tmp_path: Path):
    from lexiconlocal.config import load_config
    from lexiconlocal.report import CAPTURE_LAG_ALARM_HOURS, capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "captured.jsonl", 60)
    _place(live, arch, "missed.jsonl", 48, archived=False)

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["state"] == "stalled"
    assert f["pending"] == 1
    assert f["lag_hours"] > CAPTURE_LAG_ALARM_HOURS


def test_capture_freshness_tolerates_a_normal_daily_cycle(lexicon_tree: Path, tmp_path: Path):
    """The job runs at 03:30, so a day of accumulation is not an alarm."""
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "old.jsonl", 60)
    _place(live, arch, "today.jsonl", 20, archived=False)

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["state"] == "ok" and f["pending"] == 1


def test_an_idle_source_is_not_a_stalled_one(lexicon_tree: Path, tmp_path: Path):
    """The defect this check had on 2026-10-06. Nothing was written for two
    days, so the newest archived file stayed where it was; when work resumed,
    comparing newest-live against newest-archived read the idle gap as a
    capture failure while every session was in fact archived."""
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "before-the-quiet-spell.jsonl", 47)   # archived, two days old
    _place(live, arch, "just-now.jsonl", 0.5)                # archived, minutes old

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["state"] == "ok", "everything is captured; the gap is idleness, not lag"
    assert f["pending"] == 0 and f["lag_hours"] == 0.0


def test_a_live_file_that_grew_since_the_sync_is_still_pending(lexicon_tree: Path, tmp_path: Path):
    """A transcript is still being written while its session runs, so an
    archived copy holding fewer bytes has not captured all of it."""
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "growing.jsonl", 40,
           body='{"a":1}\n{"b":2}\n{"c":3}\n', archived_body='{"a":1}\n')

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["pending"] == 1 and f["state"] == "stalled"


def test_an_empty_archived_copy_is_uncaptured(lexicon_tree: Path, tmp_path: Path):
    """A zero-byte copy of a real session is the worst case: the path exists,
    so every check keyed on presence says captured, and nothing is there."""
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "hollow.jsonl", 40, body='{"real":"content"}\n', archived_body="")

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["pending"] == 1 and f["state"] == "stalled"


def test_a_bumped_mtime_with_identical_bytes_is_not_a_pending_file(lexicon_tree: Path, tmp_path: Path):
    """Twice now a bulk sweep has rewritten mtimes across whole trees without
    touching a byte. Seventeen fully archived sessions were reported lost."""
    import time as _t
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "swept.jsonl", 100, body='{"same":"bytes"}\n')
    now = _t.time()
    os.utime(live / "swept.jsonl", (now, now))   # the sweep: mtime moves, content does not

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["pending"] == 0 and f["state"] == "ok"


def test_archive_only_files_are_ignored(lexicon_tree: Path, tmp_path: Path):
    """The archive is append-only and outlives what the tools rotate away, so
    holding more than the live tree is correct, not a discrepancy."""
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live, arch = _capture_probe(cfg, tmp_path)
    _place(live, arch, "current.jsonl", 5)
    (arch / "rotated-away.jsonl").write_text("{}")

    [f] = capture_freshness(cfg, [("probe", str(live), "archive/probe")])
    assert f["state"] == "ok" and f["pending"] == 0


def test_capture_freshness_reports_a_never_archived_source(lexicon_tree: Path, tmp_path: Path):
    from lexiconlocal.config import load_config
    from lexiconlocal.report import capture_freshness

    cfg = load_config(lexicon_tree / "config.yaml")
    live = tmp_path / "live"
    live.mkdir()
    (live / "new.jsonl").write_text("{}")
    [f] = capture_freshness(cfg, [("probe", str(live), "archive/never")])
    assert f["state"] == "NEVER ARCHIVED"


# ---------------------------------------------------------------------------
# D3: what the MCP surface tells an agent
# ---------------------------------------------------------------------------

def _mcp_search():
    from lexiconlocal import mcp_server as M
    fn = M.lexicon_search
    return getattr(fn, "fn", getattr(fn, "func", fn))


class _FakeResult:
    def __init__(self, confidence, matched_by):
        self.path = "/x/y.md"
        self.project = "P"
        self.source_type = "repo-doc"
        self.doc_date = "2026-08-01"
        self.title = "T"
        self.score = 0.02
        self.chunk_ord = 0
        self.chunk_kind = "prose"
        self.excerpt = "body"
        self.chunk_id = 1
        self.confidence = confidence
        self.matched_by = matched_by


class _FakeSearcher:
    def __init__(self, results):
        self._results = results

    def search(self, *a, **kw):
        return self._results


def _render(monkeypatch, confidences):
    from lexiconlocal import mcp_server as M

    results = [_FakeResult(c, ["fts", "vector"]) for c in confidences]
    monkeypatch.setattr(M, "_get_searcher", lambda: (_FakeSearcher(results), None))
    return _mcp_search()("q", limit=len(results))


def test_mcp_renders_confidence_and_matched_by_on_every_line(monkeypatch):
    """Phase 4 shipped these to the CLI and the web API but not to agents."""
    out = _render(monkeypatch, [0.9, 0.85, 0.8])
    assert out.count("confidence=") == 3
    assert out.count("matched_by=fts+vector") == 3


def test_mcp_states_absence_in_words_not_only_in_a_number(monkeypatch):
    from lexiconlocal.mcp_server import ABSENT_BANNER

    out = _render(monkeypatch, [1.00, 0.32, 0.32, 0.36, 0.32])
    assert ABSENT_BANNER in out, "a top hit of 1.00 must not suppress the banner"

    out = _render(monkeypatch, [0.97, 1.00, 1.00, 0.99, 0.98])
    assert ABSENT_BANNER not in out


def test_mcp_reminder_survives_alongside_the_banner(monkeypatch):
    from lexiconlocal.mcp_server import REMINDER

    assert REMINDER in _render(monkeypatch, [0.3, 0.3, 0.3])
    assert REMINDER in _render(monkeypatch, [0.9, 0.9, 0.9])


def test_tool_description_teaches_the_scale():
    """An agent cannot act on a number it has not been told how to read."""
    from lexiconlocal import mcp_server as M

    desc = getattr(M.lexicon_search, "description", "") or ""
    if not desc:  # decorator shape differs across mcp versions
        import inspect
        desc = inspect.getsource(M)[:8000]
    for phrase in ("confidence", "matched_by", "ordinal"):
        assert phrase in desc


def test_registration_write_preserves_everything_else(tmp_path: Path, monkeypatch):
    """The Desktop config also holds 9 KB of live UI state. Do not eat it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "register_mcp", Path(__file__).parent.parent / "scripts" / "register_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cmd = tmp_path / "lexicon-mcp"
    cmd.write_text("#!/bin/sh\n")
    monkeypatch.setattr(mod, "COMMAND", cmd)

    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({
        "mcpServers": {"apple-dev": {"command": "/bin/true"}},
        "preferences": {"sidebarMode": "epitaxy"},
    }))

    assert "registered" in mod.write_entry(cfg)
    data = json.loads(cfg.read_text())
    assert set(data["mcpServers"]) == {"apple-dev", "lexicon"}
    assert data["preferences"] == {"sidebarMode": "epitaxy"}
    assert data["mcpServers"]["lexicon"]["command"] == str(cmd)

    assert mod.write_entry(cfg) == "already registered", "must be idempotent"
    assert len(list(tmp_path.glob("*.bak-*"))) == 1, "and must not pile up backups"


# ---------------------------------------------------------------------------
# D5: the distillation backlog
# ---------------------------------------------------------------------------

@pytest.fixture
def indexed_tree(lexicon_tree, claude_code_archive, codex_archive):
    from lexiconlocal.config import load_config
    from lexiconlocal.indexer import Indexer
    from tests.test_pipeline import FakeEmbedder

    cfg = load_config(lexicon_tree / "config.yaml")
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=True, batch_size=8)
    return cfg


def test_backlog_excludes_projects_that_already_have_notes(indexed_tree):
    """A project with curated notes is not a backlog item."""
    from lexiconlocal.distill import distillation_backlog
    from lexiconlocal.web import notes as web_notes

    cfg = indexed_tree
    have = {p.name.lower() for p in web_notes.project_dirs(cfg.lexicon_root)}
    assert have, "fixture must have at least one distilled project"
    listed = {e.project.lower() for e in distillation_backlog(cfg)}
    assert not (listed & have)


def test_backlog_folds_a_declared_rename(indexed_tree):
    """A project indexed under a historical name is not undistilled.

    Without this, an old name would sit in the backlog forever while the
    current name's notes sat right there -- wrong in the one way that makes
    people stop reading a backlog.
    """
    from lexiconlocal import distill
    from lexiconlocal.config import load_config

    cfg_path = indexed_tree.lexicon_root / "config.yaml"
    cfg_path.write_text(cfg_path.read_text() + textwrap.dedent("""\
        historical_aliases:
          Bellows: forge
        """))
    have = distill.distilled_projects(load_config(cfg_path))
    assert "forge" in have          # its own notes directory
    assert "bellows" in have        # declared to be the same project, renamed


def test_backlog_does_not_fold_lineage_into_identity(indexed_tree):
    """Related work is not the same work, and must keep its own backlog row.

    `INDEX.md` alias resolution carries lineage as well as renames: a family
    row names predecessors, spikes and sub-missions in its prose because they
    belong to the same story, not because they are the same project. Folding
    those into "already distilled" let one distilled sibling swallow its whole
    family, silently -- the projects never appeared at all, which reads exactly
    like having nothing to say about them.
    """
    from lexiconlocal import distill

    cfg = indexed_tree
    cfg.index_md.write_text(textwrap.dedent("""\
        # Lexicon INDEX

        ## Project families (alias groups)

        | Family | Members | Notes |
        |---|---|---|
        | **Workshop line** | `Forge`, `Anvil` | Rebuilt from `Bellows`; the spike `Tongs` sits between them |

        ## Active projects

        | Project | One-liner | Repo path | Last activity | Aliases |
        |---|---|---|---|---|
        | Forge | Workshop tooling | `~/programming/Forge` | 2026-08-17 | Smithy |
        """), encoding="utf-8")

    have = distill.distilled_projects(cfg)
    assert "forge" in have
    for related in ("anvil", "bellows", "tongs", "smithy"):
        assert related not in have, f"{related} is related work, not the same work"


def test_alias_suppression_is_reported(indexed_tree):
    """What the backlog leaves out must be visible, or it cannot be corrected."""
    from lexiconlocal import distill
    from lexiconlocal.config import load_config

    cfg_path = indexed_tree.lexicon_root / "config.yaml"
    cfg_path.write_text(cfg_path.read_text() + textwrap.dedent("""\
        historical_aliases:
          Lighthouse: forge
        """))
    cfg = load_config(cfg_path)

    listed = {e.project.lower() for e in distill.distillation_backlog(cfg)}
    assert "lighthouse" not in listed, "suppressed, as declared"

    suppressed = distill.alias_suppressions(cfg)
    entry = next(s for s in suppressed if s.project.lower() == "lighthouse")
    assert entry.distilled_as == "forge"
    assert entry.documents > 0, "a suppressed project still has material to report"


def test_backlog_ranks_recent_work_above_dormant_bulk():
    """Volume alone would rank dead giants above live work."""
    from lexiconlocal.distill import RECENCY_HALF_LIFE_DAYS

    def score(docs, days):
        return docs * (0.5 ** (days / RECENCY_HALF_LIFE_DAYS))

    assert score(300, 3) > score(900, 365)
    assert score(900, 3) > score(300, 3)


def test_distill_prompt_fills_in_real_aliases(indexed_tree):
    from lexiconlocal.distill import distill_prompt

    text = distill_prompt(indexed_tree, "Lighthouse")
    assert "projects/Lighthouse/overview.md" in text
    # The alias index stores alternates lowercased, so compare that way.
    assert "aliases:" in text and "beacon" in text.lower()
    assert "aliases: Lighthouse" not in text, "the project must not alias itself"


def test_distill_prompt_omits_the_alias_clause_when_there_are_none(indexed_tree):
    from lexiconlocal.distill import distill_prompt

    text = distill_prompt(indexed_tree, "NoSuchProjectAnywhere")
    assert "aliases:" not in text


# ---------------------------------------------------------------------------
# lexicon init
# ---------------------------------------------------------------------------

def test_init_creates_a_root_that_the_loader_accepts(tmp_path: Path):
    from lexiconlocal.config import load_config
    from lexiconlocal.init import SUBDIRS, init_root

    root = tmp_path / "Lex"
    lines = init_root(root, repo=tmp_path / "repo", git=False)
    assert lines and "Created" in lines[0]
    for sub in SUBDIRS:
        assert (root / sub).is_dir()
    cfg = load_config(root / "config.yaml")
    assert cfg.lexicon_root == root.resolve()
    assert cfg.source_roots == [], "no source root is configured by default"
    assert cfg.historical_aliases == {}
    assert (root / "private").resolve() in [p.resolve() for p in cfg.never_index]


def test_init_never_overwrites(tmp_path: Path):
    from lexiconlocal.init import init_root

    root = tmp_path / "Lex"
    root.mkdir()
    (root / "precious.md").write_text("do not lose me")
    with pytest.raises(FileExistsError):
        init_root(root, repo=tmp_path, git=False)
    assert (root / "precious.md").read_text() == "do not lose me"


def test_init_index_template_parses_as_empty(tmp_path: Path):
    """The INDEX.md template must be something the alias parser accepts."""
    from lexiconlocal.init import init_root
    from lexiconlocal.projects import load_project_index

    root = tmp_path / "Lex"
    init_root(root, repo=tmp_path, git=False)
    idx = load_project_index(root / "INDEX.md", {})
    assert idx.known == set()
    assert idx.resolve("Anything") == ["Anything"]


# ---------------------------------------------------------------------------
# Stale notes: curated notes that have fallen behind their own project
#
# Every fixture here is a real, tiny git repository built in tmp_path -- git
# is shelled out to, never mocked -- because the defect this guards was
# invisible to anything that only looked at the index.
# ---------------------------------------------------------------------------

import subprocess
import time as _time

from tests.conftest import _write, _write_jsonl

NOTES_TS = "2026-08-15T12:00:00Z"      # when the curated notes were committed
BASELINE_TS = "2026-08-10T12:00:00Z"   # the repo as the notes described it
LATER_TS = "2026-08-20T12:00:00Z"      # project work after the notes


@pytest.fixture(autouse=True)
def _fixed_zone():
    """Pin the local zone for every test in this module.

    The dates these tests assert on are rendered where the reader sits, so
    without a fixed zone they assert on the host's. The fixture stamps are
    noon UTC, which is the same calendar day in the Americas and Europe and a
    different one in Auckland -- the suite would pass here and fail there, for
    nothing to do with the code. UTC makes the expected strings exact.
    """
    before = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    _time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        _time.tzset()


def _git(repo: Path, *args: str, when: str | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env,
    ).stdout


def _init_repo(path: Path, when: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--allow-empty", "-m", "baseline", when=when)
    return path


def _commit(repo: Path, files: dict[str, str], message: str, when: str) -> None:
    for rel, text in files.items():
        _write(repo / rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, when=when)


def _touch(path: Path, when: str) -> None:
    from datetime import datetime
    t = datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    os.utime(path, (t, t))


def _backdate_tree(root: Path, when: str) -> None:
    """Give every file under *root* an mtime in the past.

    A fixture tree is written milliseconds before the assertion, so every file
    looks newer than the notes to an mtime probe. A real directory's files
    carry the times they were actually written; this reproduces that.
    """
    from datetime import datetime
    t = datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    for p in root.rglob("*"):
        if p.is_file():
            os.utime(p, (t, t))


def _archive_session(root: Path, project_dir: Path, sid: str, first_ts: str) -> None:
    """A minimal Claude Code transcript for *project_dir* starting at *first_ts*."""
    d = root / "archive" / "claude-code" / ("-" + str(project_dir).strip("/").replace("/", "-"))
    _write_jsonl(d / f"{sid}.jsonl", [
        {"type": "user", "sessionId": sid, "cwd": str(project_dir), "timestamp": first_ts,
         "message": {"role": "user", "content": "Where does the slot id get masked?"}},
        {"type": "assistant", "sessionId": sid, "timestamp": first_ts,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "In bounce.py."}]}},
    ])


def _reindex(cfg) -> None:
    from lexiconlocal.indexer import Indexer
    from tests.test_pipeline import FakeEmbedder
    Indexer(cfg, FakeEmbedder(), verbose=False).run(full=False, batch_size=8)


@pytest.fixture
def stale_tree(indexed_tree):
    """`indexed_tree` with every repo a git repository and the notes committed.

    Forge and Lighthouse each get a baseline commit dated before the notes;
    the data repo's notes are committed at NOTES_TS. Every archived session in
    the base fixture started before that, so the starting state is *current*.
    """
    cfg = indexed_tree
    repos = cfg.lexicon_root.parent / "programming"
    _init_repo(repos / "Forge", BASELINE_TS)
    _init_repo(repos / "Lighthouse", BASELINE_TS)
    _init_repo(cfg.lexicon_root, NOTES_TS)
    return cfg


def _entries(cfg, **kw):
    from lexiconlocal.distill import stale_notes
    return {e.project: e for e in stale_notes(cfg, **kw)}


def test_stale_notes_starts_current_on_the_fixture(stale_tree):
    """Precondition for everything below: nothing has happened since the notes."""
    e = _entries(stale_tree, include_current=True)["forge"]
    assert e.status == "current" and e.notes_signal == "commit"
    assert e.notes_date == "2026-08-15"
    assert _entries(stale_tree) == {}


def test_an_evening_commit_is_not_reported_as_tomorrow(stale_tree):
    """Dates in the report are the reader's, not UTC's.

    Work done at half past eleven at night in UTC-7 happened on the 20th. Held
    in UTC -- which is how every comparison in the probe is done, correctly --
    the same instant is the 21st. Rendering that instant in UTC printed a date
    in the future next to a commit the operator had just made, and a report
    that appears not to know what day it is invites nobody to trust its other
    numbers.
    """
    cfg = stale_tree
    os.environ["TZ"] = "America/Los_Angeles"   # the enclosing fixture restores it
    _time.tzset()
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    # 2026-08-20 23:30 local (UTC-7 in August) == 2026-08-21 06:30 UTC.
    _commit(forge, {"src/main.py": "VERSION = '2.0'\n"}, "Late one", "2026-08-21T06:30:00Z")
    _reindex(cfg)
    e = _entries(cfg)["forge"]
    assert e.newest_commit == {"date": "2026-08-20", "subject": "Late one"}
    assert e.activity_date == "2026-08-20"


# 1. Blind spot 1: a commit that touched no Markdown never enters the index.
def test_stale_notes_sees_a_commit_that_produced_no_indexed_document(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"src/main.py": "VERSION = '2.0'\n"}, "Release 2.0", LATER_TS)
    _reindex(cfg)
    e = _entries(cfg)["forge"]
    assert e.status == "stale"
    assert e.commits == 1 and e.sessions == 0 and e.newer_docs == 0
    assert e.newest_commit == {"date": "2026-08-20", "subject": "Release 2.0"}
    assert e.activity_date == "2026-08-20" and e.gap_days == 5


# 2. Blind spot 2: touching a note file must not reset its own freshness.
def test_stale_notes_ignores_a_note_file_touched_without_a_change(stale_tree):
    cfg = stale_tree
    _touch(cfg.lexicon_root / "projects" / "forge" / "overview.md", "2026-09-01T00:00:00Z")
    _reindex(cfg)
    assert _entries(cfg) == {}
    assert _entries(cfg, include_current=True)["forge"].notes_signal == "commit"


# 3. Measured false positive: "add the Lexicon pointer" commits are not project work.
@pytest.mark.parametrize("files", [
    {"CLAUDE.md"}, {"AGENTS.md"}, {"CLAUDE.md", "AGENTS.md"},
    {".claude/settings.json"}, {"src/CLAUDE.md"},
])
def test_stale_notes_ignores_pointer_only_commits(stale_tree, files):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {f: "# pointer\n" for f in files}, "Add the Lexicon pointer", LATER_TS)
    assert _entries(cfg) == {}, files


def test_stale_notes_counts_a_commit_that_is_only_partly_a_pointer(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"CLAUDE.md": "# p\n", "src/x.py": "x = 1\n"}, "Pointer plus work", LATER_TS)
    assert _entries(cfg)["forge"].commits == 1


def test_pointer_only_predicate():
    from lexiconlocal.staleness import is_pointer_only_commit as pointer

    assert pointer(["CLAUDE.md"]) and pointer(["AGENTS.md"]) and pointer(["CLAUDE.md", "AGENTS.md"])
    assert pointer([".claude/settings.json", ".claude/agents/x.md"])
    assert pointer(["sub/dir/CLAUDE.md"])
    assert pointer([]), "a merge commit lists no files; its parents are counted on their own"
    assert not pointer(["CLAUDE.md", "README.md"])
    assert not pointer(["src/claude.md"]), "the basename match is exact"
    assert not pointer(["docs/CLAUDE.md.bak"])


# 4. Measured false positive: uncommitted build artefacts are not work.
def test_stale_notes_ignores_uncommitted_paths_the_index_would_exclude(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _write(forge / "node_modules" / "pkg" / "index.js", "x")   # exclude_dirs
    _write(forge / ".DS_Store", "x")                            # exclude_files
    _write(forge / "CLAUDE.md", "# pointer, uncommitted\n")    # pointer file
    assert _entries(cfg) == {}


# 5. Blind spot 3: a session counts only if it *started* after the notes.
def test_stale_notes_counts_only_sessions_that_started_after_the_notes(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"

    _archive_session(cfg.lexicon_root, forge, "distiller", "2026-08-15T11:00:00Z")
    _reindex(cfg)
    assert _entries(cfg) == {}, "the session that wrote the notes was already running"

    _archive_session(cfg.lexicon_root, forge, "later", "2026-08-16T09:00:00Z")
    _reindex(cfg)
    e = _entries(cfg)["forge"]
    assert e.status == "stale" and e.sessions == 1 and e.commits == 0


def test_stale_notes_needs_no_threshold_to_be_quiet_and_none_to_be_loud(stale_tree):
    """The week-long threshold is gone; the parameter survives for widening."""
    from lexiconlocal.distill import STALE_NOTES_DAYS

    assert STALE_NOTES_DAYS == 0
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"src/main.py": "x"}, "Two days later", "2026-08-17T12:00:00Z")
    assert _entries(cfg)["forge"].gap_days == 2
    assert _entries(cfg, threshold_days=3) == {}


# 6. Work parked on an unmerged branch in a linked worktree still counts.
def test_stale_notes_sees_work_on_a_linked_worktree_branch(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    wt = forge / ".claude" / "worktrees" / "feature"
    _git(forge, "worktree", "add", "-q", "-b", "feature", str(wt))
    _commit(wt, {"src/parked.py": "parked = True\n"}, "Parked work", LATER_TS)
    e = _entries(cfg)["forge"]
    assert e.commits == 1 and e.newest_commit["subject"] == "Parked work"
    assert e.uncommitted == 0, "the worktree checkout itself is not uncommitted work"


def test_stale_notes_does_not_count_a_stash(stale_tree):
    """`--branches`, not `--all`: a stash is three synthetic commits, not work."""
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    (forge / "README.md").write_text("changed\n")
    _git(forge, "add", "-A")
    _git(forge, "stash", "push", "-q", "-m", "wip", when="2026-09-01T00:00:00Z")
    assert _git(forge, "log", "--all", "--oneline", f"--since={NOTES_TS}").strip(), \
        "precondition: --all would have seen the stash"
    assert _entries(cfg) == {}


# 7. Fail loud: a repo that cannot be probed is UNKNOWN, never fresh.
def test_stale_notes_reports_unknown_when_the_repo_is_gone(stale_tree):
    import shutil
    cfg = stale_tree
    shutil.rmtree(cfg.lexicon_root.parent / "programming" / "Forge")
    e = _entries(cfg)["forge"]
    assert e.status == "unknown" and "no repo" in (e.reason or "")


def test_a_plain_directory_is_probed_by_mtime_not_reported_unknown(stale_tree):
    """A project that was never `git init`ed is not unknowable.

    Plenty of real projects are collections rather than codebases. Reporting
    one as UNKNOWN every night is wrong twice: it is not unknown, and an alarm
    that always fires stops being read.
    """
    import shutil
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    shutil.rmtree(forge / ".git")
    _backdate_tree(forge, BASELINE_TS)

    # Nothing newer than the notes: current, on a signal that says it is weaker.
    e = _entries(cfg, include_current=True)["forge"]
    assert e.status == "current" and e.activity_signal == "mtime"
    assert "no git history" in e.summary()

    # A file written after the notes is real drift, and is found.
    _write(forge / "src" / "new.py", "new = True\n")
    e = _entries(cfg)["forge"]
    assert e.status == "stale" and e.activity_signal == "mtime"
    assert e.commits == 0 and e.uncommitted >= 1


def test_the_mtime_probe_honours_exclusions_and_content_streams(stale_tree):
    """The degraded probe applies the same filters the git probe does."""
    import shutil
    cfg = _declare_stream(stale_tree, "forge", ["out/editions/*.json"])
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    shutil.rmtree(forge / ".git")
    _backdate_tree(forge, BASELINE_TS)

    _write(forge / "node_modules" / "pkg" / "index.js", "x")   # exclude_dirs
    _write(forge / ".DS_Store", "x")                            # exclude_files
    _write(forge / "CLAUDE.md", "# pointer\n")                  # pointer file
    assert _entries(cfg) == {}, "excluded paths are not drift"

    _write(forge / "out" / "editions" / "2026-08-24.json", '{"headline": "e24"}')
    e = _entries(cfg, include_current=True)["forge"]
    assert e.status == "current" and e.stream_files == 1


def test_stale_notes_still_reports_unknown_when_the_directory_is_gone(stale_tree):
    """UNKNOWN keeps its meaning: the check could not look, at all."""
    import shutil
    cfg = stale_tree
    shutil.rmtree(cfg.lexicon_root.parent / "programming" / "Forge")
    e = _entries(cfg)["forge"]
    assert e.status == "unknown" and "no repo" in (e.reason or "")


def test_a_repo_nested_one_level_down_resolves(stale_tree):
    """A project can live inside another project's directory and has no
    `repo-doc` rows of its own, because those are attributed to the top-level
    directory name."""
    cfg = stale_tree
    repos = cfg.lexicon_root.parent / "programming"
    inner = _init_repo(repos / "Forge" / "sitelet", BASELINE_TS)
    _write(cfg.lexicon_root / "projects" / "sitelet" / "overview.md", "# Sitelet\n")
    _git(cfg.lexicon_root, "add", "-A")
    _git(cfg.lexicon_root, "commit", "-q", "-m", "sitelet notes", when=NOTES_TS)

    e = _entries(cfg, include_current=True)["sitelet"]
    assert e.status != "unknown", e.reason
    assert str(inner) in e.repos, e.repos


def test_a_project_declared_to_have_no_repo_is_answered_from_documents(stale_tree):
    """Some projects genuinely have no repository and never will -- an
    installed application being documented, say. Declaring that is better than
    an UNKNOWN that can never be resolved."""
    from lexiconlocal.config import load_config

    cfg = stale_tree
    _write(cfg.lexicon_root / "projects" / "ghosttown" / "overview.md", "# Ghosttown\n")
    _git(cfg.lexicon_root, "add", "-A")
    _git(cfg.lexicon_root, "commit", "-q", "-m", "ghosttown notes", when=NOTES_TS)
    assert _entries(cfg)["ghosttown"].status == "unknown", "precondition"

    cfg.path.write_text(
        cfg.path.read_text(encoding="utf-8") + "staleness:\n  no_repo:\n    - Ghosttown\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg.path)
    assert cfg.no_repo == {"ghosttown"}
    e = _entries(cfg, include_current=True)["ghosttown"]
    assert e.status == "current" and e.activity_signal == "documents"
    assert e.reason is None


def test_stale_notes_reports_unknown_for_notes_with_no_repo_at_all(stale_tree):
    cfg = stale_tree
    _write(cfg.lexicon_root / "projects" / "ghost" / "overview.md", "# Ghost\n")
    _git(cfg.lexicon_root, "add", "-A")
    _git(cfg.lexicon_root, "commit", "-q", "-m", "ghost notes", when=NOTES_TS)
    e = _entries(cfg)["ghost"]
    assert e.status == "unknown"


# 8. Uncommitted work newer than the notes, with no commits at all.
def test_stale_notes_sees_uncommitted_work_in_a_repo_with_no_commits(stale_tree):
    import shutil
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    shutil.rmtree(forge / ".git")
    _git(forge, "init", "-q", "-b", "main")            # unborn branch: zero commits
    _write(forge / "src" / "new.py", "new = True\n")
    e = _entries(cfg)["forge"]
    assert e.status == "stale" and e.commits == 0 and e.uncommitted >= 1


def test_stale_notes_ignores_uncommitted_paths_older_than_the_notes(stale_tree):
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    p = _write(forge / "src" / "old.py", "old = True\n")
    _touch(p, BASELINE_TS)
    assert _entries(cfg) == {}


# 9. The nightly verdict is never changed by editorial lag.
def test_stale_notes_never_alters_the_report_verdict(stale_tree):
    from lexiconlocal.report import build_report

    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"src/main.py": "x"}, "Release 2.0", LATER_TS)
    rep = build_report(cfg)
    text = "\n".join(rep.lines)
    assert "STALE NOTES: 1 project(s)" in text
    assert "forge" in text and "Release 2.0" in text
    assert rep.exit_code == 0, "stale notes must not fail the nightly job"


def test_report_lists_unknown_projects_separately(stale_tree):
    import shutil
    from lexiconlocal.report import build_report

    cfg = stale_tree
    shutil.rmtree(cfg.lexicon_root.parent / "programming" / "Forge")
    text = "\n".join(build_report(cfg).lines)
    assert "UNKNOWN: 1 project(s) whose repo could not be probed" in text
    assert "forge" in text and "no repo found" in text
    assert "STALE NOTES:" not in text


# The window between a pass writing its notes and the sync committing them.
def test_stale_notes_dates_uncommitted_notes_by_their_mtime(stale_tree):
    """A freshly distilled, not-yet-committed project must not be flagged by
    the commit its own notes just described."""
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"src/main.py": "x"}, "Release 2.0", LATER_TS)
    assert _entries(cfg)["forge"].status == "stale"

    (cfg.lexicon_root / "projects" / "forge" / "overview.md").write_text("# Forge\n\nNow 2.0.\n")
    e = _entries(cfg, include_current=True)["forge"]
    assert e.status == "current" and e.notes_signal == "uncommitted"


def test_stale_notes_falls_back_to_mtime_when_the_data_repo_is_not_git(indexed_tree):
    cfg = indexed_tree
    _init_repo(cfg.lexicon_root.parent / "programming" / "Forge", BASELINE_TS)
    e = _entries(cfg, include_current=True)["forge"]
    assert e.notes_signal == "mtime"


def test_stale_notes_can_be_asked_about_one_project(stale_tree):
    from lexiconlocal.distill import stale_notes
    cfg = stale_tree
    assert [e.project for e in stale_notes(cfg, project="Forge", include_current=True)] == ["forge"]
    assert stale_notes(cfg, project="nonesuch", include_current=True) == []


def test_project_for_path_resolves_a_subdirectory_of_the_repo(stale_tree):
    from lexiconlocal import db as dbmod
    from lexiconlocal.distill import stale_candidates
    from lexiconlocal.staleness import project_for_path

    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    conn = dbmod.connect(cfg.db_path, read_only=True)
    try:
        assert project_for_path(cfg, conn, forge / "docs", stale_candidates(cfg)) == "forge"
        assert project_for_path(cfg, conn, cfg.lexicon_root.parent, stale_candidates(cfg)) is None
    finally:
        conn.close()


def _stale(project, notes_ts="2026-09-01T00:00:00Z", since="2026-09-10T00:00:00Z", status="stale"):
    return {"project": project, "status": status, "notes_ts": notes_ts, "stale_since": since}


def test_the_nightly_alert_shows_the_state_file_every_project_it_probed(stale_tree, monkeypatch):
    """The caller's half of the contract above.

    `run_alerts` retires a record only for a project it is shown as current,
    and the nightly job is the only thing that calls it. Asking the probe for
    the stale projects alone -- which is what the report wants -- hands it a
    list in which no project is ever current, so nothing is ever retired and
    the reasonable-looking code above never gets the chance to work. The bug
    lived entirely in the argument, which is why it needs its own test.
    """
    import argparse
    from lexiconlocal import staleness as S
    from lexiconlocal.cli import _cmd_distill_stale

    seen: list[list[dict]] = []
    monkeypatch.setattr(S, "run_alerts", lambda *a, **kw: seen.append(a[1]) or [])

    args = argparse.Namespace(project=None, limit=5, alert=True, dry_run=True)
    assert _cmd_distill_stale(args, stale_tree) == 0

    assert seen, "the alert step must have run"
    statuses = {e["status"] for e in seen[0]}
    assert "current" in statuses, (
        "a probe with no current projects can never retire an alert record")


def test_a_project_that_came_back_current_stops_occupying_the_state_file(tmp_path: Path):
    """An alert retires when the project does, or it silences a later one.

    The state file remembers the episode a project was alerted for, and keeps
    the record for anything the probe could not see -- so that a night with an
    unmounted volume does not re-announce an episode already sent. Pass the
    probe only the stale projects and every project that recovers looks
    exactly like one that could not be seen, so its record is kept for ever.
    That record is a loaded gun: if the project falls behind again on the same
    notes -- the notes never moved, so it is the same episode by the only
    identity there is -- the alert it deserves is swallowed as a repeat.
    """
    from datetime import datetime, timezone
    from lexiconlocal.staleness import ALERT_STATE_FILE, run_alerts
    import json

    sent: list[str] = []
    notify = lambda t, m: sent.append(m)  # noqa: E731

    # Night one: behind, and announced.
    run_alerts(tmp_path, [_stale("harbor")],
               now=datetime(2026, 9, 11, 3, 30, tzinfo=timezone.utc), notify=notify)
    assert len(sent) == 1

    # Night two: someone did the work, and the probe reports it current.
    run_alerts(tmp_path, [_stale("harbor", status="current")],
               now=datetime(2026, 9, 12, 3, 30, tzinfo=timezone.utc), notify=notify)
    state = json.loads((tmp_path / ALERT_STATE_FILE).read_text())
    assert "harbor" not in state["alerted"], "a recovered project must give up its slot"

    # Night three: behind again, on notes that never moved. That is a real gap.
    run_alerts(tmp_path, [_stale("harbor")],
               now=datetime(2026, 9, 13, 3, 30, tzinfo=timezone.utc), notify=notify)
    assert len(sent) == 2, "the second lapse must still be announced"


def test_an_alert_waits_until_a_project_has_been_behind_for_a_day():
    """On a project in daily use the next session usually refreshes the notes
    within hours. An alert about a gap that closes itself teaches people to
    ignore the alert."""
    from datetime import datetime, timezone
    from lexiconlocal.staleness import due_alerts

    now = datetime(2026, 9, 11, 3, 30, tzinfo=timezone.utc)
    fresh = _stale("forge", since="2026-09-10T20:00:00Z")      # 7.5 hours
    aged = _stale("harbor", since="2026-09-10T03:00:00Z")       # 24.5 hours
    current = _stale("kiln", status="current")
    assert [e["project"] for e in due_alerts([fresh, aged, current], {}, now)] == ["harbor"]


def test_a_neglected_project_alerts_once_per_episode_not_every_night(tmp_path: Path):
    from datetime import datetime, timezone
    from lexiconlocal.staleness import run_alerts

    sent: list[str] = []
    notify = lambda t, m: sent.append(m)  # noqa: E731
    entries = [_stale("harbor")]

    for night in (11, 12, 13):
        run_alerts(tmp_path, entries, now=datetime(2026, 9, night, 3, 30, tzinfo=timezone.utc),
                   notify=notify)
    assert len(sent) == 1, "the same neglect must not be re-announced nightly"

    # Someone updates the notes; the project falls behind again: a new episode.
    again = [_stale("harbor", notes_ts="2026-09-14T00:00:00Z", since="2026-09-15T00:00:00Z")]
    run_alerts(tmp_path, again, now=datetime(2026, 9, 16, 3, 30, tzinfo=timezone.utc), notify=notify)
    assert len(sent) == 2


def test_a_night_that_could_not_probe_does_not_re_arm_the_alert(tmp_path: Path):
    """An UNKNOWN night must not erase what was already announced.

    The record was kept only for projects still reported stale, so one night
    where the repo could not be probed -- an unmounted volume, a git lock, a
    moved repo -- dropped the entry and re-announced the identical episode the
    next night. A flapping probe then alerted every other night, which is the
    repetition this design exists to end.
    """
    from datetime import datetime, timezone
    from lexiconlocal.staleness import run_alerts

    sent: list[str] = []
    notify = lambda t, m: sent.append(m)  # noqa: E731
    stale = _stale("harbor")
    unknown = {"project": "harbor", "status": "unknown", "notes_ts": stale["notes_ts"],
               "stale_since": stale["stale_since"], "reason": "repo path does not exist"}

    run_alerts(tmp_path, [stale], now=datetime(2026, 9, 12, tzinfo=timezone.utc), notify=notify)
    run_alerts(tmp_path, [unknown], now=datetime(2026, 9, 13, tzinfo=timezone.utc), notify=notify)
    run_alerts(tmp_path, [stale], now=datetime(2026, 9, 14, tzinfo=timezone.utc), notify=notify)
    assert len(sent) == 1, "the same episode was announced again after a blind night"


def test_a_corrupt_state_file_does_not_take_the_alert_step_down(tmp_path: Path):
    """Fail loud is about the check, not about the bookkeeping beside it."""
    from datetime import datetime, timezone
    from lexiconlocal.staleness import ALERT_STATE_FILE, run_alerts

    (tmp_path / ALERT_STATE_FILE).write_text('{"alerted": "oops"}', encoding="utf-8")
    sent: list[str] = []
    due = run_alerts(tmp_path, [_stale("harbor")],
                     now=datetime(2026, 9, 12, tzinfo=timezone.utc),
                     notify=lambda t, m: sent.append(m))
    assert [e["project"] for e in due] == ["harbor"] and len(sent) == 1

    (tmp_path / ALERT_STATE_FILE).write_text("not json at all", encoding="utf-8")
    run_alerts(tmp_path, [_stale("kiln")], now=datetime(2026, 9, 12, tzinfo=timezone.utc),
               notify=lambda t, m: sent.append(m))
    assert len(sent) == 2


def test_an_entry_with_no_episode_stamp_is_never_silently_suppressed(tmp_path: Path):
    """`alerted.get(p) == e.get("notes_ts")` is None == None when the stamp is
    absent, which suppressed such a project for ever."""
    from datetime import datetime, timezone
    from lexiconlocal.staleness import due_alerts

    e = {"project": "harbor", "status": "stale", "stale_since": "2026-09-10T00:00:00Z"}
    now = datetime(2026, 9, 12, tzinfo=timezone.utc)
    assert [x["project"] for x in due_alerts([e], {"harbor": None}, now)] == ["harbor"]


def test_several_due_projects_arrive_as_one_notification(tmp_path: Path):
    """Closing several sessions at once used to raise one notification each."""
    from datetime import datetime, timezone
    from lexiconlocal.staleness import run_alerts

    calls: list[tuple[str, str]] = []
    run_alerts(tmp_path, [_stale("harbor"), _stale("kiln"), _stale("forge")],
               now=datetime(2026, 9, 12, tzinfo=timezone.utc),
               notify=lambda t, m: calls.append((t, m)))
    assert len(calls) == 1
    assert "3 projects" in calls[0][1] and "harbor" in calls[0][1] and "kiln" in calls[0][1]


def test_a_dry_run_neither_notifies_nor_writes(tmp_path: Path):
    from datetime import datetime, timezone
    from lexiconlocal.staleness import ALERT_STATE_FILE, run_alerts

    sent: list[str] = []
    due = run_alerts(tmp_path, [_stale("harbor")], now=datetime(2026, 9, 12, tzinfo=timezone.utc),
                     notify=lambda t, m: sent.append(m), dry_run=True)
    assert [e["project"] for e in due] == ["harbor"]
    assert sent == [] and not (tmp_path / ALERT_STATE_FILE).exists()


def test_a_project_that_recovers_is_forgotten(tmp_path: Path):
    """The state file only remembers still-stale projects, so it cannot grow
    without bound and cannot suppress a future episode by accident."""
    from datetime import datetime, timezone
    from lexiconlocal.staleness import ALERT_STATE_FILE, run_alerts

    now = datetime(2026, 9, 12, tzinfo=timezone.utc)
    run_alerts(tmp_path, [_stale("harbor")], now=now, notify=lambda t, m: None)
    run_alerts(tmp_path, [_stale("harbor", status="current")], now=now, notify=lambda t, m: None)
    assert json.loads((tmp_path / ALERT_STATE_FILE).read_text())["alerted"] == {}


def test_stale_since_is_the_first_activity_after_the_notes(stale_tree):
    """How long a project has been behind is measured from the first thing that
    happened after its notes, not the latest."""
    cfg = stale_tree
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"src/a.py": "a = 1\n"}, "First change", "2026-08-17T09:00:00Z")
    _commit(forge, {"src/b.py": "b = 1\n"}, "Second change", LATER_TS)
    e = _entries(cfg)["forge"]
    assert e.stale_since == "2026-08-17T09:00:00Z"
    assert e.activity_date == "2026-08-20"


def test_mcp_search_flags_a_stale_project_once_per_response(monkeypatch):
    from lexiconlocal import mcp_server as M
    from lexiconlocal.distill import StaleEntry

    results = [_FakeResult(0.9, ["fts"]) for _ in range(3)]
    for r in results:
        r.source_type = "lexicon"
    monkeypatch.setattr(M, "_get_searcher", lambda: (_FakeSearcher(results), None))
    entry = StaleEntry("P", "stale", "2026-08-15", "2026-08-20", 5, 0, notes_signal="commit",
                       commits=3, sessions=1, newest_commit={"date": "2026-08-20", "subject": "Release 2.0"})
    monkeypatch.setattr(M, "_stale_entries", lambda names: {"P": entry})
    out = _mcp_search()("q", limit=3)
    assert out.count("NOTE: curated notes for P") == 1
    assert "3 commit(s)" in out and "Release 2.0" in out


def test_mcp_search_stays_silent_when_the_probe_fails(monkeypatch):
    from lexiconlocal import mcp_server as M

    results = [_FakeResult(0.9, ["fts"])]
    results[0].source_type = "lexicon"
    monkeypatch.setattr(M, "_get_searcher", lambda: (_FakeSearcher(results), None))

    def boom(names):
        raise RuntimeError("git exploded")
    monkeypatch.setattr(M, "_stale_entries", boom)
    out = _mcp_search()("q", limit=1)
    assert "NOTE: curated notes" not in out and "confidence=" in out


# ---------------------------------------------------------------------------
# Content streams: a project's output is captured, but does not stale its notes
# ---------------------------------------------------------------------------

def _declare_stream(cfg, project: str, patterns: list[str]):
    """Rewrite the fixture config with a content stream for *project* and
    reload it. The index is untouched."""
    from lexiconlocal.config import load_config
    text = cfg.path.read_text(encoding="utf-8")
    text += "staleness:\n  content_streams:\n    " + project + ":\n" + "".join(
        f'      - "{p}"\n' for p in patterns)
    cfg.path.write_text(text, encoding="utf-8")
    return load_config(cfg.path)


def test_content_stream_is_read_from_config(stale_tree):
    cfg = _declare_stream(stale_tree, "Forge", ["out/editions/*.json"])
    assert cfg.content_streams == {"forge": ["out/editions/*.json"]}


def test_uncommitted_stream_files_are_reported_but_not_counted(stale_tree):
    cfg = _declare_stream(stale_tree, "forge", ["out/editions/*.json"])
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _write(forge / "out" / "editions" / "2026-08-24.json", '{"headline": "edition twenty-four"}')
    _write(forge / "out" / "editions" / "2026-08-26.json", '{"headline": "edition twenty-six"}')
    assert _entries(cfg) == {}, "output arriving is not the notes going stale"
    e = _entries(cfg, include_current=True)["forge"]
    assert e.status == "current" and e.stream_files == 2 and e.uncommitted == 0
    assert "2 content-stream file(s)" in e.summary()


def test_a_commit_of_only_stream_files_is_not_counted_but_a_mixed_one_is(stale_tree):
    cfg = _declare_stream(stale_tree, "forge", ["out/editions/*.json"])
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"out/editions/2026-08-24.json": '{"headline": "e24"}'}, "Publish edition", LATER_TS)
    assert _entries(cfg) == {}
    _commit(forge, {"out/editions/2026-08-26.json": '{"headline": "e26"}', "src/gen.py": "x"},
            "Fix the generator, publish", "2026-08-26T12:00:00Z")
    e = _entries(cfg)["forge"]
    assert e.status == "stale" and e.commits == 1 and e.newest_commit["subject"] == "Fix the generator, publish"


def test_stream_patterns_match_inside_a_nested_repo(stale_tree):
    """An umbrella repo with a site repo inside it: one pattern list, written
    relative to the project directory, covers both."""
    cfg = _declare_stream(stale_tree, "forge", ["site/data/editions/*.json"])
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    site = _init_repo(forge / "site", BASELINE_TS)
    _write(forge / "site" / "docs" / "README.md", "# Site\n\nThe site.\n")
    _git(site, "add", "-A"); _git(site, "commit", "-q", "-m", "docs", when=BASELINE_TS)
    _reindex(cfg)   # a repo-doc inside the nested repo makes it resolve
    _write(site / "data" / "editions" / "2026-08-24.json", '{"headline": "edition twenty-four"}')
    e = _entries(cfg, include_current=True)["forge"]
    assert str(site) in e.repos, e.repos
    assert e.status == "current" and e.stream_files == 1


def test_stream_predicate_is_all_or_nothing():
    from lexiconlocal.staleness import is_content_stream as stream

    assert stream(["out/*.json"], ["out/a.json", "out/b.json"])
    assert not stream(["out/*.json"], ["out/a.json", "src/x.py"])
    assert not stream([], ["out/a.json"]) and not stream(["out/*.json"], [])


def test_data_docs_do_not_double_count_when_git_resolved(stale_tree):
    """A data-doc's doc_date is a filename date; git already saw the file."""
    from lexiconlocal.config import load_config
    cfg = stale_tree
    text = cfg.path.read_text(encoding="utf-8") + 'json_documents:\n  - "**/editions/*.json"\n'
    cfg.path.write_text(text, encoding="utf-8")
    cfg = load_config(cfg.path)
    forge = cfg.lexicon_root.parent / "programming" / "Forge"
    _commit(forge, {"out/editions/2026-08-24.json": '{"headline": "edition twenty-four", '
                    '"summary": "a long enough summary line for the renderer"}'},
            "Publish", LATER_TS)
    _reindex(cfg)
    e = _entries(cfg)["forge"]
    assert e.commits == 1 and e.newer_docs == 0
