# Changelog

## Unreleased

### Fixed — a source-type filter read every vector in the index (schema 5)

- **`chunk_vecs` gains a `source_type` partition key.** Schema 4 partitioned by
  project, which left every filter that is not a project running a brute-force
  KNN over the whole corpus. A source type is the common such filter, and as
  the corpus roughly doubled it crossed the 500 ms golden bar. The gated case
  went from 648 ms to 303 ms; the pool is unchanged, so nothing is traded for
  the speed — the candidates are simply drawn from the right shard.
- The global vector leg survives for a filter with no shard to read, such as a
  date range on its own, and the known limitation stands for that case alone.
- Migration carries the existing vectors across rather than recomputing them
  and runs on the next `lexicon index`. No `PIPELINE_VERSION` bump: parsing,
  chunking, redaction and attribution are untouched.
- **Known, not fixed:** a filter on the largest source type is still over the
  bar. Its two legs now cost about the same, so further gain means reducing a
  candidate pool, which trades recall — a calibration decision with a
  measurement behind it, not a hunch.


### Fixed — the verdict line could be fabricated, or silently suppressed

- **The report's verdict is computed from the unembedded-chunk count again.**
  A loop variable in the capture-freshness section was named `pending`, the
  same name holding that count, so rendering capture rebound it to the last
  source's waiting-session total. The verdict then reported that total as
  "prose chunk(s) are unembedded" — a number invented out of an unrelated
  measurement — and, when nothing was waiting, overwrote the real count with
  zero and reported HEALTHY while the embedder was down. The second direction
  is the 2026-08-19 silent failure the code comment beside it exists to
  prevent, and it was live in the nightly for six weeks. The existing test
  could not see it: the fixture declares no capture sources, so the loop never
  ran. Its replacement declares a fully-captured source and fails without the
  fix.
- **A decision id may be hyphenated.** The id pattern matched one segment after
  the date, so `D-2026-10-15-SJ-FOREVAL-PUBLISHED` parsed as `D-2026-10-15-SJ`
  with the rest swallowed into the title. Distinct decisions then collided on
  sight, the uniqueness guard reported dozens of duplicates that were nothing
  of the kind, and the one genuine duplicate was lost in that noise.
- **The stale-notes alert step fails loudly and forgets less.** A corrupt state
  file raised through the nightly job, which discarded the exit status anyway;
  a night where a repo could not be probed erased the record and re-announced
  the same episode; and an entry with no episode stamp compared `None == None`
  and was suppressed for ever. All three now have regression tests.


### Fixed — the capture-stall alarm measured the wrong thing

- **Capture lag is now how long the oldest uncaptured transcript has been
  waiting**, judged on bytes. It was the distance between the newest live file
  and the newest archived one, which is the same number while a source is used
  every day and diverges the moment it goes quiet: leave one agent unused for a
  day and the newest archived file stays put, so when work resumes the gap
  measures idleness. That raised a false CAPTURE STALLED with every session
  correctly archived.
- **Bytes, not timestamps.** Transcripts only grow, so an archived copy at
  least as large as its original holds everything written. Timestamps cannot
  carry this: rsync stores mtimes to the second, so a faithful copy already
  trails its original by a fraction of one, and bulk sweeps on a developer
  machine rewrite mtimes across whole trees without touching a byte — the same
  reason the indexer distrusts mtime. A timestamp-based version of this check
  reported a tree's worth of fully archived sessions as lost.
- The report now says what is waiting ("N session(s) waiting, oldest Xh")
  rather than implying nothing has been archived at all.

### Fixed — a report built against a temporary root probed the real home

- **`capture_sources` is configuration**, defaulting to the previous hardcoded
  pair. The live transcript trees were module constants pointing at the
  operator's home, so a report built against any other root compared that home
  against an unrelated archive. Fixtures declare an empty list and probe
  nothing.


### Changed — stale-notes notifications are nightly, batched, and once per episode

- **The SessionEnd hook no longer notifies.** It notified whenever a project
  went from current to stale. Measured over ten days, every such alert was
  accurate, and most were not actionable: on a project in daily use, the next
  session refreshes the notes as it ends, so the alert described a gap that
  closed itself within hours and then came back with the next change. Two
  sessions ending in the same second could also both decide to alert, and
  closing several sessions at once produced one notification per project.
- **The nightly job sends at most one notification**, listing projects that
  have been behind their notes for more than a day (measured from the first
  activity after the notes) and were not already alerted in this episode. An
  episode ends when the notes are updated, so a neglected project is announced
  once rather than nightly. `--stale --alert [--dry-run]` is that path.
- Staleness *status* is unchanged and still immediate: the search banner,
  HOME.md and the report show it the moment it is true. Only the interruption
  waits.
- `--stale --record` is replaced by `--stale --brief` (one line per project,
  nothing written); each stale entry now carries `stale_since`.


A scoped search now reads only the project it was asked about, and the
supervision check stopped raising UNKNOWN for projects it could in fact
answer. Schema 4: the next `lexicon index` rebuilds the vector table in
place, carrying the existing embeddings across rather than recomputing them.
No `PIPELINE_VERSION` bump and no reparse.

### Fixed — a project-scoped vector search read the whole corpus

- **The vector table is partitioned by project (schema 4).** Above the
  exact-scan cutoff, a project-scoped query used to run a global KNN over every
  vector in the index and then discard everything outside the project. sqlite-vec
  supports partition keys, so the optimised KNN can now be pointed at one
  project's shard instead. The largest project here went from **389 ms to
  213 ms** end to end, with the vector leg alone dropping from 217 ms to ~50 ms.
- **Nothing was traded away for the speed.** The candidate pool stays the size
  the global branch used, so the candidates are simply drawn from the project
  rather than from the corpus. Measured across four projects and two queries,
  the partitioned leg loses **no** candidate the global pool had found and adds
  between 710 and 1,596 — because most of what the global pool returned was
  about to be thrown away.
- **The starvation limitation is retired for project queries.** A small project
  could previously return *zero* in-project vector candidates, the whole global
  pool having been taken by larger neighbours; it now returns a full pool. The
  global fallback survives only for filters with no shard to read, such as a
  source type or a date range.
- The migration **carries the existing vectors across** rather than recomputing
  them (~35 s on a 128,000-vector index, no re-embedding). It runs automatically
  on the next `lexicon index`.

An explicitly measured non-change: raising `EXACT_SCAN_MAX_CHUNKS` was the
obvious-looking fix and is the wrong one. The exact scan measures **3,181 ms**
on the largest project, fifteen times *slower* than the global KNN it was
thought to be sparing, because `vec_distance_l2` in a SELECT list deserializes
each row through SQL while `MATCH ... k = ?` runs sqlite-vec's own routine. The
cutoff is sound and is unchanged.

No `PIPELINE_VERSION` bump: parsing, chunking, redaction and attribution are
untouched.


### Fixed — UNKNOWN was reported for projects the check could in fact answer

- **A plain directory is now probed by file mtime instead of reported UNKNOWN.**
  Plenty of real projects are collections rather than codebases and were never
  `git init`ed. Reporting one as UNKNOWN was wrong twice over: it is not
  unknown, and an alarm that fires every night for a directory behaving
  perfectly normally is an alarm people stop reading. The walk applies the same
  exclusions, pointer rules and content streams the git probe does, and is
  bounded. Measured at under half a second for a 50,000-file tree.
- **A repository nested one level inside another project now resolves.** A site
  that lives inside the umbrella repo publishing it has no `repo-doc` rows of
  its own, because the indexer attributes those to the top-level directory
  name. The fallback now looks one level down when nothing else resolved —
  which immediately surfaced real drift that had been masked as UNKNOWN.
- **`staleness.no_repo`** declares projects that have no repository anywhere and
  never will, so they are answered from their indexed documents rather than
  alarming forever.
- Each entry now reports **which signal answered** — `git`, `mtime` or
  `documents` — so "nothing changed" is never read as stronger than the
  evidence behind it. UNKNOWN goes back to meaning only "the check could not
  look".

No `PIPELINE_VERSION` bump: this changes only how staleness is probed at query
time. Nothing stored changes and no reindex is needed.

## 0.3.3

Curated notes now know when they are stale, and data files can be documents.
`PIPELINE_VERSION` 8: a re-parse on the next `lexicon index`, not a re-embed.

### Fixed — curated notes did not know they were stale

- **`lexicon distill --stale` now reads the project's repo.** It compared indexed
  document dates, so a commit that touched no Markdown was invisible, and the
  notes' own date was a file mtime, so any tool that rewrote a note file it did
  not change made the project look freshly distilled. The notes are now dated by
  the data repo's last commit touching them (or the mtime of uncommitted edits),
  and what has happened since is read from git at query time: commits on any
  local branch, uncommitted paths newer than the notes, and sessions that
  *started* after the notes. Nothing from a live repo's history is stored; the
  index stays rebuildable from the data repo's files alone. No
  `PIPELINE_VERSION` bump; nothing stored changes.
- **The seven-day threshold is gone.** It existed only to hide the distillation
  session's own transcript. A session now counts only if it started after the
  notes, which suppresses exactly that and nothing else. `STALE_NOTES_DAYS` is 0
  and remains a parameter.
- **Noise filters, tested.** Commits touching only `CLAUDE.md`, `AGENTS.md` or
  `.claude/` are convention maintenance, not project work; uncommitted paths the
  index would exclude do not count. Stashes and tool checkpoint refs are not
  walked (`--branches`, not `--all`); linked worktrees are.
- **UNKNOWN is a state.** A project whose repo cannot be found, is not a git
  repository, or no longer exists is reported as such, never as fresh.

### Added — data files as documents

- **`json_documents`** in `config.yaml` declares JSON files that are documents
  rather than config. They are rendered generically (strings under a heading
  per top-level key; ids, URLs and image geometry dropped), redacted, chunked
  and stored as `source_type = data-doc`, dated from the filename or a top-level
  date field. Nothing else with a `.json` suffix is walked. A declared file that
  is not valid JSON is an indexer error. `PIPELINE_VERSION` 8: a re-parse, not a
  re-embed; nothing already stored changes.
- **`staleness.content_streams`** declares a project's output files. They are
  captured, and their arrival is reported by the staleness check but never
  counted against the notes. A repo nested inside a project's umbrella repo is
  probed on its own and no longer shows as an untracked directory of the outer
  one.

### Added — the answer reaches the point of reading

- `lexicon_search` and `lexicon_read` prepend one `NOTE:` line when a returned
  curated note belongs to a stale project, in the register of the absent-topic
  banner. Probed once per response with a time budget and a short cache; any
  failure degrades to silence.
- The `SessionEnd` hook asks about the ending session's project, records the
  answer under `index/state/`, and raises a local notification when a project
  *becomes* stale, at most once per project per day.
- `lexicon distill --stale --project <name-or-path>` and `--record`.
- The report and the dashboard show the three states with what is behind each.

## 0.3.2

Privacy hardening and stronger regression coverage. No reindex; nothing stored
changes.

### Fixed — local-only was not fully enforced

- **Ollama traffic no longer honours environment proxies.** 0.3.1 validated that
  the embedding host was loopback, which established where a request was
  *pointed* and not where it would *travel*. httpx applies `HTTP_PROXY` /
  `ALL_PROXY` to loopback URLs unless `NO_PROXY` excludes them — verified against
  the transport it selects — so an environment variable could have routed corpus
  text through a proxy while every host check passed. All Ollama traffic now goes
  through one client with `trust_env=False`.
- **Every Ollama cloud-tag form is recognised.** The guard matched `model:cloud`
  only, so `gpt-oss:120b-cloud`, `qwen3-coder:480b-cloud` and any uppercase
  variant went through. The tag is now read after the final colon and matched
  case-insensitively against `cloud` and any `-cloud` suffix. `preflight` had a
  second hand-written copy of the rule; there is now one predicate.

### Documentation

- The README states what enforcement proves and what it does not: loopback
  addressing means the request reached Ollama on this machine, not that Ollama
  performed the inference here. Ollama's own `OLLAMA_NO_CLOUD=1` is documented as
  an optional operator measure — verified present in Ollama 0.33.0. LexiconLocal
  does not set it.
- The 0.3.1 note on filtered ranking is qualified where it is made: lexical
  ranking happens within the requested subset, vector ranking only when the
  subset is at or below the exact-scan threshold.

### Investigated, not implemented

`/api/tags` was inspected for a signal that a model has local weights. Entries
carry `size`, `digest`, `details` and `capabilities`, but with only local models
installed there was nothing to compare against, and `size > 0` is a heuristic
rather than a documented guarantee. No check was added; recording the finding is
the honest outcome.

### Tests

Filtered-search regressions now name the document they expect and assert it came
back. The previous ones asserted `all(...)` over the results, which an empty list
satisfies — they proved a filter returned nothing wrong, never that it returned
the right thing. Verified against the defect they guard: with candidate
generation reverted, the date-scoped case returns a distractor rather than the
target, and returns one result rather than none, so a non-empty assertion alone
would not have caught it.

## 0.3.1

Hardening pass. No reindex is required and nothing stored changes: the pipeline
version is untouched, so an existing index carries straight over.

### Breaking

- **Embedding is enforced local-only, not merely defaulted to it.** A non-loopback
  `--host` is now refused before any request is made, and a `:cloud` model is
  refused outright. The docstring had promised this for as long as the file has
  existed while the code accepted any host it was given. If you point Lexicon at
  an Ollama on another machine, it will now stop instead of embedding your corpus
  across the network. There is deliberately no override.
- **`lexicon search` exits 2 on a refused host** rather than falling back to
  lexical-only results. An unreachable Ollama is a degradation; a refused target
  is an operator error, and answering the query anyway hid the fact that the
  `--host` you asked for was ignored.

### Changed behaviour

- **Undated documents satisfy neither `--after` nor `--before`.** They previously
  failed `after` and passed `before`, because a missing date was compared as an
  empty string. That asymmetry was an accident, not a policy.
- **`lexicon_read` refuses to guess.** When a partial path matches more than one
  document it now returns the candidate paths instead of silently reading
  whichever row the database reached first. `%` and `_` in a path are treated as
  literal characters rather than SQL wildcards.
- **Filtered search scopes retrieval instead of trimming its output.**
  `source_type`, `kind` and the date bounds now constrain candidate generation,
  as `project` already did. Previously a filtered search took the best 1,600
  chunks of the whole corpus and discarded the rest, so a well-matching document
  ranked below that cutoff could not be returned at all.

  Precisely: lexical retrieval and ranking happen inside the requested subset,
  and vector ranking does too when the subset is at or below the exact-scan
  threshold. Above that threshold the vector leg keeps its global fallback, so
  its ranking is still computed against the whole corpus. Saying ranking happens
  within the subset, without that qualifier, would overstate it.
- **Human-readable search leads with confidence**, keeping the RRF score as
  secondary diagnostics, and emits the same low-coverage warning the MCP surface
  has always had. JSON output is unchanged.

### Known limitation

Above the exact-scan cutoff the vector leg remains a global KNN. Lexical
starvation is fixed and ranking now happens within the requested subset, but a
match that only vector similarity would find, ranked outside the global
candidate pool, still cannot surface for a broad filter.

*(Superseded in Unreleased for project-scoped queries, which now read their own
vector partition. It still stands for filters with no shard to read.)*

### Performance

Measured against the previous release on a ~196,000-chunk corpus, worst single
call 470 ms against the 500 ms bar. Broad filters cost 66–103 ms more; narrow
ones got faster (a narrow source-type filter by 117 ms, `kind=tool_event` by
182 ms, the latter by skipping a vector leg those chunks never had). Unfiltered
and project-only searches are unchanged.

### Fixed

- The MCP server advertised version `0.2.0` while the package was `0.3.0`. It now
  reports the installed version.
- The SessionEnd hook claimed `--ignore-existing` kept the archive append-only. It
  does not use that flag, and adding it would be a bug: a transcript is still
  being written when a session ends. The archive is non-destructive — nothing
  already there is deleted, and a copied session file may be refreshed as its
  source grows. Documentation now says so.

## 0.3.0

Initial public release.
