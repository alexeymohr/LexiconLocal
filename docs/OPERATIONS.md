# Operations

What runs unattended, what every failure means, and which numbers were measured rather than derived.

A healthy system is **silent**. Every alarm below fires only on a problem, because an alarm that fires on good days gets ignored on bad ones.

## What runs, and when

| When | What | Label |
|---|---|---|
| Every Claude Code session end | `scripts/session_end_hook.sh` — archive the transcript, kick an incremental index, run the watchdog at most once a day | (hook in `~/.claude/settings.json`) |
| Daily 03:30 | `scripts/lexicon_daily.sh` — sync Codex sessions, re-snapshot memories on change, file dropped exports, preflight → index → report, regenerate `HOME.md`, safety-net commit of the data repo, export-freshness warning | `com.lexiconlocal.daily` |
| Sunday 04:00 | `scripts/run_golden.sh` — the golden-query suite against the live index | `com.lexiconlocal.golden` |
| 1st of the month 10:00 | a notification reminding you to run the account exports | `com.lexiconlocal.export-reminder` |

macOS only: the three scheduled jobs are `launchd` agents rendered from `scripts/launchd/*.template` by `scripts/install_agents.sh`. The hook is portable. If the Mac is asleep at the scheduled time, `launchd` runs the job on wake.

Logs: `<lexicon_root>/index/logs/` — `daily.log`, `golden.log`, `hook.log`, plus `launchd` stdout/stderr captures. The daily log keeps the last 30 runs.

## Preflight

`lexicon preflight` proves seven things, and the daily job runs it before indexing:

| Check | What "proven" means |
|---|---|
| `ollama` | reachable at the configured host; started via the Ollama app if not |
| `embed model` | the local model is present; a `:cloud` variant is never an acceptable substitute |
| `embedding` | **a probe string was actually embedded and a real vector came back.** Reachability is not health: a server once answered every ping for twenty hours while failing every embed. On failure, one restart is attempted and the probe re-run |
| `database` | the index file opens and its directory is writable |
| `lexicon repo` | the data repo exists and is a git repository |
| `launch agents` | (macOS) each agent is registered with `launchctl` **and** not disallowed by Background Task Management — see below |
| `mcp registration` | each installed client's config carries the `lexicon` server and its command exists on disk |

Exit 2 on any failure. The daily job continues past a preflight failure (parsing needs no embedder; stage one is stored and the report says what is pending), but records it as a problem.

## What each failure means

**`lexicon report` exits non-zero.** Read the verdict line:

- `IMPORTER ERRORS` — a parser failed on a file. The file list is above the verdict. A parser that skips a file must record it; this is that record.
- `DEGRADED` — parsing is fine but prose chunks are unembedded. The embedder was down during the run. `lexicon preflight`, then `lexicon index` to resume.
- `CAPTURE STALLED` — a live transcript has been waiting more than 26 hours for the archive to catch up. The capture path has stopped. `lexicon agents` says which job. The count beside it is how many sessions are waiting, and the age is the oldest one's.
- `NEVER ARCHIVED` — a configured live source has never been synced at all.

**`lexicon agents` shows FAIL.** Three distinct causes, reported distinctly:

- *plist missing* — `scripts/install_agents.sh`.
- *not registered with launchd* — same script; it boots out any stale instance and bootstraps fresh.
- *disallowed in Background Task Management* — **a script cannot fix this.** The agent was switched off in System Settings → General → Login Items & Extensions, where unsigned `bash` and `osascript` entries appear under "Unknown Developer" and are easy to switch off by accident. Re-enable it there. Until you do, `launchctl bootstrap` will succeed and `launchctl list` will show the agent, and macOS will remove it again — which is why the check reads both states.

A detection record is appended to `index/state/agent-detections.jsonl` each time the watchdog finds an agent down: wall-clock time, boot time, uptime, GUI session manager, console user, and the disposition of each failing agent. It exists so a recurrence can be diagnosed from evidence rather than re-guessed.

**The golden suite fails.** Read the section. Sections 0, 4 and 4b are corpus-independent and a failure there is a real regression in ranking, probe generation or confidence calibration. Sections 1–3, 5 and 5b assert things *you* wrote in `golden/checks.yaml`; a failure there is either a regression or a stale assertion, and the section's output says which result came back.

**A macOS password prompt appears out of nowhere.** Something unattended invoked `sfltool dumpbtm`, which reads Background Task Management and raises the admin dialog. The code gates that read on a TTY being attached; if you see the prompt, find what called `lexicon agents` or `install_agents.sh` without one. `LEXICON_BTM=skip` silences the read entirely.

## Capture freshness

`lexicon report` asks, per live transcript source (configured as `capture_sources`; `~/.claude/projects` and `~/.codex/sessions` by default), **how long the oldest uncaptured session has been waiting**. Capture is judged on bytes: a transcript only grows, so an archived copy at least as large as its original holds everything written so far. Timestamps cannot carry this — `rsync` stores mtimes to the second, so a faithful copy already trails its original by a fraction of one, and a bulk sweep can rewrite mtimes across a whole tree without changing a byte, which is why the indexer distrusts mtime too. An earlier version compared the newest live file against the newest archived one; that reads the same while a source is used daily and measures idleness the moment it goes quiet, so a weekend away raised a false CAPTURE STALLED with everything correctly archived.

### The archive is the only copy

A live transcript directory is the tool's working state, not a record, and at
least one of them prunes itself: a Codex session directory that held thousands
of sessions can be reduced to the handful currently in play, and the directory
can disappear altogether between runs, which is what `no live source` in the
nightly log means. Nothing is wrong when that line appears and nothing is
waiting — but it does mean the archive under `<lexicon_root>/archive/` is the
sole surviving copy of everything older, and that the nightly rsync is the only
thing standing between a pruned history and no history. Two consequences worth
keeping in mind: a capture gap cannot be made up later, because the source will
not still be there; and whatever backs up the data repo is, in practice, the
backup for every session ever run. `lexicon report` shows waiting bytes rather
than a date precisely so a source going quiet reads as quiet, not as broken.

## Stale notes: the three states

The notes' own date is the data repo's last commit touching `projects/<name>/` — or the mtime of anything under it not yet committed, so a pass that has written its notes but not committed them is not flagged by the very commit it just described. A touched-but-unchanged note file does not move the date. What has happened since is read from the project's repo **at report time, never at index time**: commits on any local branch (`--branches`, which includes linked worktrees and excludes stashes), uncommitted paths newer than the notes, and archived sessions that *started* after the notes. Commits touching only `CLAUDE.md`, `AGENTS.md` or `.claude/` are Lexicon-convention maintenance and do not count; uncommitted paths the index would exclude do not count either. Nothing from a live repo's git history is stored — the index stays rebuildable from the data repo's files alone.

- **current** — nothing has happened since the notes. Not listed unless asked for (`--project`).
- **stale** — the entry says what: commits, sessions, uncommitted files, the newest commit's subject. Run an update pass from the project's repo. Never changes the nightly verdict; the gap is editorial. `STALE_NOTES_DAYS` is 0: a project is stale when something has happened since its notes, full stop. The week it used to be existed only to hide the distillation session's own transcript, which the session rule now handles precisely.
- **UNKNOWN** — the check could not look at all. This is not "fresh", and it is now rare: a project whose directory is gone, or a repo git refused to read. The entry names the cause. A plain directory that was never `git init`ed is *not* UNKNOWN — see the degraded signal below — and a project that genuinely has no repository anywhere should be declared in `staleness.no_repo` (`CONFIGURATION.md`) rather than left to alarm nightly.

The same answer reaches the places the harm lands: `lexicon_search` and `lexicon_read` prepend a `NOTE:` line when a returned curated note belongs to a stale project, and the `SessionEnd` hook logs where the ending session's project stands to `hook.log`. A probe that fails or runs long degrades to silence in the MCP tools, never to an error.

**Notifications come from the nightly job, not from sessions ending.** One notification, listing every project that has been behind its notes for more than a day (`STALE_ALERT_AFTER_HOURS`, measured from the first activity after the notes) and has not already been alerted in this episode. An episode ends when someone updates the notes; a project that simply stays neglected is announced once, not every night, and stays visible in HOME.md and the report. Projects whose own sessions refresh their notes as they end — the usual state of a project in daily use — never reach the threshold. `lexicon distill --stale --alert --dry-run` shows what tonight's job would send. The earlier design notified from the hook on every current-to-stale change; in practice most of those described a gap the next session closed within hours, and two sessions ending in the same second could both send one.

**Which signal answered.** Most projects are read from git history. Two weaker signals exist and each entry says which one it used, because "nothing changed" from a weak signal is a weaker claim than the same words from a strong one. `mtime` means the project is a plain directory with no git history — file times are all there is, and a checkout or a copy resets those. `documents` means the project was declared to have no repository at all, so only its indexed documents and sessions speak. A stale entry from either signal is still worth acting on; a *current* one is worth slightly less trust than a git-backed one.

A project whose output is files — a generated edition every other day — declares them as a **content stream** (`staleness.content_streams` in `CONFIGURATION.md`). They are captured and searchable; the check reports them and does not count them, so the project is not stale forever for doing its job.

Known bounds, stated rather than hidden: a session that commits its notes early and keeps working is under-counted; notes committed by the nightly safety-net sync are dated at the sync, not at the write, so a session started between the two is suppressed for that one day; deleted-but-uncommitted files carry no mtime and are not counted until committed.

## The leak guard

This code repo is public. `scripts/leak_guard.py` keeps your project names out of it:

- The protected set is **derived at run time** from your data repo — every top-level entry under every source root, every curated project, every `INDEX.md` row, every alias, your username — minus short and generic words. Nobody maintains a list.
- `scripts/install_hooks.sh` wires it into `pre-commit` (staged content), `commit-msg` (the message), and `pre-push` (prints every outgoing commit, guards the whole range, waits for a typed `yes`; refuses without a terminal).
- `<lexicon_root>/private/leak-allow.txt` permits names it should not block (this repo's own name lands in the set because it lives under a source root). `leak-extra.txt` adds names no filesystem knows.
- `LEAK_GUARD=off` overrides a refusal, with the hits printed anyway. `--no-verify` bypasses git hooks entirely and is never appropriate here.
- **The guard catches names. It cannot catch meaning.** A transcript phrase in a test, a client in prose, a constant explained by your business — the push-time read is for those.

## Calibrated constants — starting points, not truths

Every number below was **measured on one corpus** and is correct for it. For yours it is where to start. Each lives in `src/lexiconlocal/search.py` with the measurement that produced it in a comment; the golden suite is how you check whether it still holds.

| Constant | Value | What it is | How to re-measure |
|---|---|---|---|
| `BOOSTS` | lexicon 3.0 · memories 2.4 · project briefs 2.0 · top-level repo docs 2.0 · deep repo docs 0.7 · transcripts 1.0 · tool events 0.5 · abandoned branches 0.3 | Static multipliers that make the curated-over-raw hierarchy actually separate under RRF | Golden section 1: does curated material lead for a query a curated note answers? |
| `VEC_CONFIDENT_L2` / `VEC_HOPELESS_L2` | 0.80 / 0.95 | L2 distances at which a vector hit is fully confident / hopeless | Search a handful of topics your notes cover and a handful they do not; present topics should cluster below the first, absent above the second |
| `CONFIDENCE_ABSENT_MEDIAN` | 0.60 | Below this median confidence the MCP tool says the corpus likely does not cover the query | Golden section 4b measures both bands every run and fails if they meet |
| `EXACT_SCAN_MAX_CHUNKS` | 3,000 | Above this many chunks a scoped vector search stops doing an exact scan. A **project** filter then reads that project's vector partition; any other filter falls back to the global pool | Measured: the exact scan costs 3,181 ms on the largest project here, 15× the global KNN, because `vec_distance_l2` in a SELECT list goes through SQL row by row. Raising this constant makes things slower, not faster |
| `BROAD_CANDIDATES` | 1,600 | Global pool size for broad filters | KNN cost plateaus around here; it is the first size at which a narrow source type fills a page |
| `RRF_K` | 60 | The standard RRF constant | Leave it |

## Routine maintenance

- **After any change to parsing, chunking, redaction or attribution:** bump `PIPELINE_VERSION` in the same commit, then run the golden suite.
- **After an Ollama upgrade:** re-embed a few stored chunks and compare. A changed embedding space would degrade retrieval without any error anywhere.
- **Monthly:** run the ChatGPT and Claude account exports and drop them into `downloaded_archives/`. The reminder fires on the 1st; the daily freshness check warns if an export goes stale.
- **Whenever you rename a repo:** add the old name to `historical_aliases` in `config.yaml`, and an alias to its `INDEX.md` row.
- **`lexicon distill`** lists projects that have raw material but no curated notes, ranked by volume decayed against recency. There is deliberately no target for how many to distil.
- **`lexicon distill --stale`** lists projects whose curated notes have fallen behind their own project. The backlog cannot see these — it lists only projects with *no* notes — and they are the more misleading case: an agent following the convention reads `overview.md` first and gets a clean, authoritative, out-of-date answer while the repo and the transcripts beside it hold the current one. See *Stale notes: the three states* below for what the check reads and what each state asks of you. `--stale --suggest` prints the update-pass prompt; `--stale --project <name-or-path>` asks about one project.
