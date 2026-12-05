"""Scoring behaviour: static boosts and absolute confidence.

Reciprocal rank fusion is ordinal, so on its own it cannot tell "best match in
the corpus" from "least bad of fifty irrelevant chunks". These cover the two
corrections that came out of running the real index.
"""

from __future__ import annotations

import re

from lexiconlocal.search import (
    BOOSTS,
    MIN_CONFIDENCE,
    VEC_CONFIDENT_L2,
    VEC_HOPELESS_L2,
    _confidence,
    _lexical_coverage,
    boost_for,
    is_exact_query,
)


def test_boost_hierarchy_matches_the_design():
    """DESIGN.md 6.2: curated notes > in-repo docs > transcripts > tool events."""
    assert BOOSTS["lexicon"] > BOOSTS["repo-doc:top"]
    assert BOOSTS["repo-doc:top"] > BOOSTS["transcript:prose"]
    assert BOOSTS["transcript:prose"] > BOOSTS["transcript:tool_event"]
    assert BOOSTS["transcript:prose"] > BOOSTS["repo-doc:deep"]
    assert BOOSTS["chatgpt:abandoned"] < BOOSTS["transcript:prose"]


def test_boost_spread_can_outweigh_matching_in_both_legs():
    """A document matching both legs roughly doubles its fused score.

    If the doc-over-transcript boost is smaller than that, the hierarchy
    inverts -- which is exactly what the first real index did.
    """
    assert BOOSTS["repo-doc:top"] / BOOSTS["transcript:prose"] >= 2.0


def test_docs_directory_beats_deep_paths():
    top = boost_for("repo-doc", "prose", "/Users/a/programming/X/docs/mission.md", None)
    deep = boost_for("repo-doc", "prose", "/Users/a/programming/X/src/a/b/c/d/e/notes.md", None)
    assert top > deep


def test_confidence_separates_present_from_absent_topics():
    """Measured on the real corpus: present ~0.76-0.82, absent ~0.96-0.99."""
    present = _confidence(0.78, 0.0)
    absent = _confidence(0.97, 0.0)
    assert present > 0.9
    assert absent <= MIN_CONFIDENCE + 1e-9
    assert present > absent * 2


def test_confidence_never_reaches_zero():
    """A weak hit is still worth showing, just not showing confidently."""
    assert _confidence(1.5, 0.0) == MIN_CONFIDENCE
    assert _confidence(None, 0.0) == MIN_CONFIDENCE


def test_confidence_bounds_are_ordered():
    assert VEC_CONFIDENT_L2 < VEC_HOPELESS_L2


def test_lexical_coverage_rescues_exact_matches_the_vector_leg_misses():
    """An exact identifier can have no semantic neighbours at all."""
    q = '"uv run pytest"'
    text = "[exec] /bin/zsh -lc uv run pytest (exit 2)"
    assert _lexical_coverage(q, text) == 1.0
    # full coverage means full confidence even with no vector hit
    assert _confidence(None, _lexical_coverage(q, text)) == 1.0


def test_lexical_coverage_penalises_single_term_matches():
    q = "photosynthesis chlorophyll absorption spectra"
    text = "the absorption of the audio signal was measured"
    cov = _lexical_coverage(q, text)
    assert cov <= 0.25
    assert _confidence(0.97, cov) < 0.4


def test_exact_query_detection():
    assert is_exact_query('"some exact phrase"')
    assert is_exact_query("src/render/bounce.py")
    assert is_exact_query("AAFParseError.invalid_slot")
    assert not is_exact_query("how do we isolate a track bounce")


# ---------------------------------------------------------------------------
# D4: which distance is the confidence model actually reading?
# ---------------------------------------------------------------------------

def test_knn_distance_is_l2_not_cosine(tmp_path):
    """Pin the metric the confidence thresholds were calibrated against.

    ``chunk_vecs`` declares no distance, so sqlite-vec's KNN returns L2. Every
    comment called it cosine until Phase 5. The thresholds were right all along
    -- they were measured, not derived -- but the wrong name is a live trap: the
    natural way to write a scoped vector query is ``vec_distance_cosine``, which
    returns roughly 0.34 where KNN returns 0.82 for the same pair. Confidence
    would clamp to 1.00 for every result and the "the Lexicon does not cover
    this" signal would vanish without a single test going red.

    If sqlite-vec ever changes its default metric, this test fails instead.
    """
    import math

    from lexiconlocal import db as dbmod

    conn = dbmod.connect(tmp_path / "vec.sqlite")
    dbmod.init_schema(conn, 4)

    # Deliberately not parallel and not unit-length-trivial, so L2 and cosine
    # cannot coincide by accident.
    stored = [0.6, 0.8, 0.0, 0.0]
    query = [0.0, 1.0, 0.0, 0.0]
    conn.execute("INSERT INTO chunk_vecs(chunk_id, embedding) VALUES (1, ?)",
                 (dbmod.serialize_f32(stored),))
    conn.commit()

    q = dbmod.serialize_f32(query)
    knn = conn.execute(
        "SELECT distance FROM chunk_vecs WHERE embedding MATCH ? AND k = 1", (q,)
    ).fetchone()["distance"]
    l2 = conn.execute("SELECT vec_distance_l2(embedding, ?) d FROM chunk_vecs", (q,)
                      ).fetchone()["d"]
    cosine = conn.execute("SELECT vec_distance_cosine(embedding, ?) d FROM chunk_vecs", (q,)
                          ).fetchone()["d"]
    conn.close()

    assert math.isclose(knn, l2, rel_tol=1e-5), "KNN must be L2"
    assert not math.isclose(knn, cosine, rel_tol=1e-3), (
        f"L2 ({l2}) and cosine ({cosine}) must stay distinguishable, or this "
        f"test proves nothing"
    )
    # And the arithmetic that makes them interchangeable for *ranking* only:
    assert math.isclose(l2, math.hypot(0.6 - 0.0, 0.8 - 1.0), rel_tol=1e-5)


# ---------------------------------------------------------------------------
# D3: the corpus-coverage signal agents actually read
# ---------------------------------------------------------------------------

def _r(conf):
    from lexiconlocal.search import Result
    return Result(path="p", project=None, source_type="repo-doc", doc_date=None,
                  title=None, score=0.01, chunk_ord=0, chunk_kind="prose",
                  excerpt="", chunk_id=1, confidence=conf)


def test_median_confidence_survives_a_single_self_quoting_document():
    """The reason the signal is a median and not a maximum.

    This corpus indexes its own repo, so a doc that quotes a query verbatim
    scores 1.00 on lexical coverage alone. Two of the four original absent
    probes were compromised exactly that way -- the top hit read 1.00 while
    every other result sat near the floor.
    """
    from lexiconlocal.search import CONFIDENCE_ABSENT_MEDIAN, median_confidence

    spiked = [_r(1.00), _r(0.32), _r(0.32), _r(0.36), _r(0.32)]
    assert max(r.confidence for r in spiked) == 1.00
    assert median_confidence(spiked) < CONFIDENCE_ABSENT_MEDIAN

    covered = [_r(0.97), _r(1.00), _r(1.00), _r(0.99), _r(0.98)]
    assert median_confidence(covered) >= CONFIDENCE_ABSENT_MEDIAN


def test_median_confidence_handles_empty_and_even_counts():
    from lexiconlocal.search import median_confidence

    assert median_confidence([]) == 0.0
    assert abs(median_confidence([_r(0.4), _r(0.8)]) - 0.6) < 1e-9


def test_confidence_bands_are_ordered_and_within_the_scale():
    from lexiconlocal.search import (
        CONFIDENCE_ABSENT_MEDIAN,
        CONFIDENCE_COVERED,
        MIN_CONFIDENCE,
    )

    assert MIN_CONFIDENCE < CONFIDENCE_ABSENT_MEDIAN < CONFIDENCE_COVERED <= 1.0


# --- the lexical leg's MATCH expression -------------------------------------
#
# The expression is an OR, so its cost is the union of its terms' postings and
# a single everyday word decides that union alone. On the largest corpus here a
# six-word natural question swept 77.9% of all chunks into the ranking and
# spent most of a 500 ms budget there before the vector leg began.


def test_a_natural_question_searches_only_its_carrying_words():
    from lexiconlocal.search import _fts_query

    expr = _fts_query("what decisions and constraints govern this")
    assert expr == "decisions OR constraints OR govern"


def test_an_everyday_word_cannot_widen_the_match_on_its_own():
    """The defect, stated as a property: no term may be a corpus-wide one."""
    from lexiconlocal.search import _STOPWORDS, _fts_query

    for question in (
        "how do we isolate a track bounce",
        "why is the index rebuilt from scratch",
        "what are the constraints on the archive",
    ):
        terms = _fts_query(question).split(" OR ")
        assert terms, question
        assert not [t for t in terms if t.lower() in _STOPWORDS], question


def test_a_quoted_phrase_keeps_the_everyday_words_inside_it():
    from lexiconlocal.search import _fts_query

    assert _fts_query('"the index is disposable"') == '"the index is disposable"'


def test_an_identifier_is_never_mistaken_for_an_everyday_word():
    from lexiconlocal.search import _fts_query

    expr = _fts_query("where does src/do/this.py write")
    assert '"src/do/this.py"' in expr
    assert "where" not in expr


def test_a_phrase_does_not_drag_loose_everyday_words_along():
    from lexiconlocal.search import _fts_query

    assert _fts_query('what about "append only"') == '"append only"'


def test_a_question_of_nothing_but_everyday_words_still_searches_them():
    """Slow beats empty: such a query has no other terms to stand on."""
    from lexiconlocal.search import _fts_query

    assert _fts_query("what is this") == "what OR is OR this"


def test_an_empty_query_still_produces_a_valid_match_expression():
    from lexiconlocal.search import _fts_query

    assert _fts_query("   ") == '""'


# --- confidence must not be drawn from the text being English ---------------
#
# `_confidence` takes the better of vector similarity and lexical coverage, so
# anything that inflates coverage inflates the "we have nothing" signal. The
# term pattern takes every run of three or more word characters, which made
# the, and, what, how, does and where terms of the query -- and every one of
# them is present in any paragraph of prose.


def test_an_unrelated_paragraph_of_prose_draws_no_confidence():
    """The defect: a chunk scoring for being English rather than relevant."""
    q = "where are the tests and what do they cover"
    unrelated = (
        "The operator asked what the delivery date was and where they should "
        "send the invoice, and so we agreed that they are to be paid monthly."
    )
    assert _lexical_coverage(q, unrelated) == 0.0
    assert _confidence(None, _lexical_coverage(q, unrelated)) == MIN_CONFIDENCE


def test_a_function_word_is_not_something_a_query_is_about():
    from lexiconlocal.search import _STOPWORDS, _TERM

    q = "how does the indexer decide what to skip"
    # Most of this question's terms are function words ...
    terms = {t.lower() for t in _TERM.findall(q)}
    assert len({t for t in terms if t in _STOPWORDS}) > len(terms) / 2
    # ... and a text holding only those must not count as covering it.
    assert _lexical_coverage(q, "how does one do what they are for") == 0.0


def test_the_carrying_words_still_count_in_full():
    q = "how does the indexer decide what to skip"
    assert _lexical_coverage(q, "the indexer will decide what to skip") == 1.0
    assert _confidence(None, _lexical_coverage(q, "the indexer decides to skip")) == 1.0


def test_coverage_is_proportional_to_the_carrying_words_present():
    q = "which constants were calibrated and on what measurement"
    # carrying: constants, calibrated, measurement
    assert _lexical_coverage(q, "the constants were set") == 1 / 3
    assert _lexical_coverage(q, "the constants were calibrated") == 2 / 3


def test_a_query_of_nothing_but_function_words_is_still_scored():
    """Scoring it 0.0 would fire the not-covered banner on every result."""
    assert _lexical_coverage("what is this about", "what is this about then") == 1.0
    assert _lexical_coverage("what is this about", "an unrelated sentence") == 0.0


def test_coverage_and_the_lexical_leg_agree_on_what_a_query_is_about():
    """One notion of the query, shared by retrieval and by confidence in it.

    Were these to drift, the leg would retrieve on one set of terms and the
    confidence attached to the result would be computed from another -- so a
    result could be retrieved on terms it is then not credited for, or
    credited for terms that were never searched.
    """
    from lexiconlocal.search import _fts_query

    for q in (
        "how does the indexer decide what to skip",
        "which constants were calibrated and on what measurement",
        "what decisions and constraints govern this",
        "where are the tests and what do they cover",
    ):
        searched = [t.strip('"') for t in _fts_query(q).split(" OR ")]
        # A text made of exactly what the leg searched for is fully covered.
        assert _lexical_coverage(q, " ".join(searched)) == 1.0, q
        # A text made of everything the leg left out is not covered at all.
        left_out = [
            t for t in re.findall(r"[A-Za-z0-9_]{3,}", q)
            if t.lower() not in {s.lower() for s in searched}
        ]
        assert left_out, f"{q} has no dropped words to check"
        assert _lexical_coverage(q, " ".join(left_out)) == 0.0, q
