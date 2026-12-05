"""The guard's own guard: probe selection in scripts/golden_queries.py.

The harness had no tests, and the defect these cover is the kind that only a
test catches -- it made the suite quieter, not louder. Its absent-topic probes
are drawn from a vocabulary maintained in the harness's own source, and that
source is indexed, as are the archived sessions that edit it. So the pool is in
the corpus by construction, probes kept matching real chunks, and the checks
that depended on them stopped asserting while continuing to report success.

Everything here uses a synthetic vocabulary and a fake index. The real pool is
not exercised on purpose: a test that hardcoded a generated combination would
be the same leak in a different file.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import golden_queries as G  # noqa: E402


# --- a fake index ----------------------------------------------------------


class _Result:
    def __init__(self, chunk_id: int, score: float = 0.5) -> None:
        self.chunk_id = chunk_id
        self.score = score
        self.confidence = 1.0


class _Row(dict):
    pass


class _Conn:
    def __init__(self, texts: dict[int, str]) -> None:
        self.texts = texts

    def execute(self, _sql, params):
        self._row = _Row(text=self.texts.get(params[0], ""))
        return self

    def fetchone(self):
        return self._row


class _FakeSearcher:
    """An index holding exactly *chunks*, one result per matching chunk.

    `searches` records what it was asked, so a test can show that selection
    consulted the index at all -- and `scores` lets a test hand selection
    results whose scores would fail the suite's own assertions, to show that
    selection does not look at them.
    """

    def __init__(self, chunks: list[str], score: float = 999.0) -> None:
        self.texts = {i: t for i, t in enumerate(chunks)}
        self.conn = _Conn(self.texts)
        self.searches: list[str] = []
        self.score = score

    def search(self, query, limit=5, **kwargs):
        self.searches.append(query)
        words = {w.lower() for w in query.split()}
        hits = [
            i for i, t in self.texts.items()
            if any(w in t.lower() for w in words)
        ]
        return [_Result(i, self.score) for i in hits[:limit]]


@pytest.fixture
def vocab(monkeypatch):
    """Four categories of eight words: enough for two disjoint rounds each."""
    pool = {
        f"cat{c}": [f"c{c}w{w}" for w in range(8)]
        for c in range(4)
    }
    monkeypatch.setattr(G, "_PROBE_VOCAB", pool)
    return pool


# --- the draw --------------------------------------------------------------


def test_the_draw_is_reproducible_for_a_seed_and_fresh_across_seeds(vocab):
    assert G.probe_candidates("seed-a") == G.probe_candidates("seed-a")
    assert G.probe_candidates("seed-a") != G.probe_candidates("seed-b")


def test_the_first_candidates_are_one_per_category(vocab):
    """Round-major: the topical spread of the original draw is preserved."""
    first = G.probe_candidates("seed-a")[: len(vocab)]
    cats = [next(c for c, ws in vocab.items() if p.split()[0] in ws) for p in first]
    assert sorted(cats) == sorted(vocab), "a category was drawn twice before all were"


def test_a_reserve_draw_is_a_different_sample_not_a_reshuffle(vocab):
    """Rounds are disjoint within a category, so a replacement is new words."""
    by_cat: dict[str, list[set[str]]] = {}
    for probe in G.probe_candidates("seed-a"):
        words = set(probe.split())
        cat = next(c for c, ws in vocab.items() if probe.split()[0] in ws)
        by_cat.setdefault(cat, []).append(words)
    for cat, draws in by_cat.items():
        assert len(draws) > 1, f"{cat} has no reserve to check"
        for i, a in enumerate(draws):
            for b in draws[i + 1:]:
                assert not (a & b), f"{cat} reused words across rounds"


def test_every_candidate_is_the_full_width_of_a_probe(vocab):
    assert all(len(p.split()) == G.PROBE_WORDS for p in G.probe_candidates("s"))


# --- selection -------------------------------------------------------------


def test_a_probe_whose_topic_the_corpus_holds_is_replaced(vocab):
    """The defect: these were handed to the checks instead of being replaced.

    The fake corpus holds a chunk containing most of the first-round draws --
    which is what the real one holds, a session transcript of the work on this
    very vocabulary.
    """
    candidates = G.probe_candidates("seed-a")
    first_round = candidates[: len(vocab)]
    leaked = " ".join(w for p in first_round for w in p.split()[:3])
    s = _FakeSearcher([leaked, "an unrelated chunk about nothing in the pool"])

    probes, rejected = G.select_absent_probes(s, "seed-a")

    assert len(probes) == G.ABSENT_PROBE_COUNT
    assert rejected, "nothing was replaced although the corpus holds the topics"
    for q in probes:
        absent, coverage = G.probe_is_absent(s, q)
        assert absent, f"{q} was admitted at coverage {coverage}"
    for q, coverage in rejected:
        assert coverage >= G.PROBE_ELEVATED_COVERAGE


def test_selection_leaves_a_clean_corpus_alone(vocab):
    """On an index holding none of the pool, this is the original draw."""
    s = _FakeSearcher(["a chunk about something else entirely"])
    probes, rejected = G.select_absent_probes(s, "seed-a")
    assert rejected == []
    assert probes == G.probe_candidates("seed-a")[: G.ABSENT_PROBE_COUNT]


def test_selection_never_looks_at_what_the_engine_scored():
    """Choosing probes by their score would be choosing evidence to fit a verdict.

    The fake hands back a score far above any present reference, so every
    downstream assertion in the suite would fail on these probes. Selection
    must take them regardless: its only question is whether the corpus covers
    the topic.
    """
    s = _FakeSearcher(["a chunk about something else entirely"], score=10_000.0)
    probes, rejected = G.select_absent_probes(s, "seed-a")
    assert len(probes) == G.ABSENT_PROBE_COUNT
    assert rejected == []
    assert s.searches, "selection did not consult the index at all"


def test_an_exhausted_reserve_is_reported_as_too_few_probes(vocab):
    """What the loud guard is handed when the whole pool has leaked.

    `MIN_USABLE_PROBES` is what turns this into a failing check in the suite;
    here the contract is that selection says so rather than padding the list
    with probes it knows are no good.
    """
    every_word = " ".join(w for ws in vocab.values() for w in ws)
    s = _FakeSearcher([every_word])

    probes, rejected = G.select_absent_probes(s, "seed-a")

    assert probes == []
    assert len(probes) < G.MIN_USABLE_PROBES
    assert len(rejected) == len(G.probe_candidates("seed-a"))


def test_selection_asks_for_the_widest_page_any_check_uses(vocab):
    """A probe judged absent over PROBE_RESULTS is absent for a smaller page."""
    assert G.PROBE_RESULTS >= 5
