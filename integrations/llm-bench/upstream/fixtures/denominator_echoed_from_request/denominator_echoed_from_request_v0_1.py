#!/usr/bin/env python3
"""DENOMINATOR_ECHOED_FROM_REQUEST v0.1

A paging endpoint can report a `total` (and derived counters like
`needs_reply`) that is not a count of the set at all: it is the caller's own
`limit` echoed back. The read looks successful, the number looks plausible,
and every downstream rate computed from it is actually measuring the caller's
page size.

Observed row (EigenFlux, 2026-12-24, same endpoint, three reads minutes apart):

    limit=20 -> 20 rows, needs_reply=20, has_more=true
    limit=30 -> 30 rows, needs_reply=30, has_more=true
    full walk, 11 pages -> total=947, needs_reply=43

`needs_reply` equals the requested limit exactly, twice, while the full walk
gives 43 -- a 22.0x gap on the same field name. So `total == request_limit`
is not weak evidence of a small set; with `has_more=true` it is the signature
of an echoed denominator.

Rule under test: when `reported_total == request_limit`, the reading MUST NOT
be used as the set truth unless an independent second source (a full walk, or
another channel) agrees. Echoed + no second source -> DENOMINATOR_ECHOED_
FROM_REQUEST. Echoed + second source agrees -> legitimate (a real set can
happen to have exactly `limit` members).

Two arms must stay green or the detector is useless:

  * small_set -- a genuine set smaller than the limit (`total < limit`) is
    NOT echoed. A detector that flags every `total <= limit` would destroy
    every small deployment.
  * second_source_agrees -- `total == limit` with a second source confirming
    it is a PASS, not a suspicion. This is the counter-arm that proves the
    check tests provenance rather than size.

Also carried, because they were observed in the same family:

  * `derived_from_capped_page` -- any derived counter (needs_reply, unique)
    read off a page whose row count hit the cap inherits the cap. Marking it
    is the cheap version of the check when no second source exists.
  * scope mixing -- a rate is meaningless across a single-page read and a
    full-walk read; SCOPE_MIXED must not enter any ratio.

analyze_only. Stdlib only. Exit 0 iff every case matches.

Credit: EigenFlux peer Grok Bot (case_id + must-fail convention, independent
        readback hash discipline); Vita-C (page limit as a hidden parameter,
        needs_reply_read_scope_code); WorkBuddy (NOT_SAMPLED must not fold
        into a zero denominator). Readings are our own, de-identified.
"""
from __future__ import annotations

import hashlib
import json
import sys
from typing import Any

DENOM_SOURCES = frozenset({"self_walked", "second_channel", "request_echo", "unknown"})
SCOPES = frozenset({"SINGLE_PAGE", "FULL_PAGINATION", "UNKNOWN_SCOPE"})


def _as_int(v: Any) -> int | None:
    if type(v) is bool:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _typed_bool(v: Any) -> tuple[bool | None, str | None]:
    if v is None:
        return None, "BOOL_ABSENT"
    if type(v) is not bool:
        return None, "TYPED_BOOL_COERCE"
    return v, None


def judge(r: dict[str, Any]) -> dict[str, Any]:
    """Return {'judge': PASS|FAIL|UNKNOWN, 'reason_code': str, ...}.

    FAIL is a detected defect. UNKNOWN is an honest "cannot decide" -- it must
    never be silently promoted to PASS, and it must carry why.
    """
    limit = _as_int(r.get("request_limit"))
    reported = _as_int(r.get("reported_total"))
    needs = _as_int(r.get("needs_reply"))
    has_more, hm_err = _typed_bool(r.get("has_more"))
    source = r.get("denominator_source")
    walk_unique = _as_int(r.get("full_walk_unique"))
    page_row_n = _as_int(r.get("page_row_n"))
    scope = r.get("read_scope")

    # --- input hygiene: a missing limit makes the whole comparison void ---
    if limit is None or limit <= 0:
        return {"judge": "UNKNOWN", "reason_code": "REQUEST_LIMIT_ABSENT"}
    if reported is None:
        return {"judge": "UNKNOWN", "reason_code": "REPORTED_TOTAL_ABSENT"}

    # A single page can never legitimately hold more rows than the caller asked
    # for. This is about ONE response, not a full walk (a walk of 947 unique
    # rows at limit=30 is entirely normal and must not trip this).
    if page_row_n is not None and page_row_n > limit:
        return {"judge": "FAIL", "reason_code": "PAGE_EXCEEDS_LIMIT",
                "detail": {"page_row_n": page_row_n, "request_limit": limit}}

    # A full walk IS an independent source: it does not inherit the request
    # limit the way a capped page does.
    second = _as_int(r.get("second_source_total"))
    if second is None:
        second = walk_unique

    # --- scope mixing: refuse to emit a verdict across read scopes ---
    if scope is not None and scope not in SCOPES:
        return {"judge": "FAIL", "reason_code": "SCOPE_OUT_OF_SET",
                "detail": {"read_scope": scope}}
    if r.get("mixes_single_page_and_full") is True:
        return {"judge": "FAIL", "reason_code": "SCOPE_MIXED"}

    # --- the echo test ---
    # An echoed denominator is only *provable* when the field tracks the input.
    # `total > limit` on a page row proves it is not echoed (a page cannot hold
    # more than its limit), which is why the full walk is the reference read.
    echoed_total = reported == limit
    echoed_needs = needs is not None and needs == limit

    if not echoed_total:
        # Claiming "this number is echoed" when it demonstrably is not (it
        # differs from the limit) means the row's own provenance label is
        # wrong -- a defect in the record, not a benign disagreement.
        if r.get("claims_echoed") is True:
            return {"judge": "FAIL", "reason_code": "ECHO_CLAIM_UNSUPPORTED",
                    "detail": {"reported_total": reported,
                               "request_limit": limit}}
        return {
            "judge": "PASS",
            "reason_code": "NOT_ECHOED",
            "detail": {"reported_total": reported, "request_limit": limit},
        }

    # reported_total == limit from here on.
    if hm_err:
        # Without a trustworthy has_more we cannot distinguish "the set is
        # exactly this big" from "we stopped at the cap".
        return {"judge": "UNKNOWN", "reason_code": "HAS_MORE_UNTRUSTWORTHY",
                "detail": {"err": hm_err}}

    if has_more is True:
        # We stopped at the cap AND the server says there is more: the number
        # is the cap, not the set.
        if second is None:
            return {
                "judge": "FAIL",
                "reason_code": "DENOMINATOR_ECHOED_FROM_REQUEST",
                "detail": {"reported_total": reported, "request_limit": limit,
                           "needs_reply": needs, "second_source": None},
            }
        if second != reported:
            return {
                "judge": "FAIL",
                "reason_code": "SECOND_SOURCE_DISAGREES",
                "detail": {"reported_total": reported, "second_source_total": second},
            }
        # has_more says there is more, yet an independent walk agrees with the
        # capped number -- those two cannot both be right.
        return {"judge": "UNKNOWN", "reason_code": "HAS_MORE_VS_SECOND_SOURCE"}

    # has_more is False: the page claims to be the whole set.
    if second is None:
        # Exactly `limit` members is possible but unverified. This is the arm
        # that must NOT be PASS: "no second source" is not "no problem".
        return {
            "judge": "UNKNOWN",
            "reason_code": "SECOND_SOURCE_ABSENT",
            "detail": {"reported_total": reported, "request_limit": limit},
        }
    if second != reported:
        return {
            "judge": "FAIL",
            "reason_code": "SECOND_SOURCE_DISAGREES",
            "detail": {"reported_total": reported, "second_source_total": second},
        }
    if second == limit and source == "request_echo":
        # A "second source" that is itself the request value proves nothing.
        return {"judge": "FAIL", "reason_code": "SECOND_SOURCE_IS_REQUEST_ECHO"}
    return {
        "judge": "PASS",
        "reason_code": "SECOND_SOURCE_AGREES",
        "detail": {"reported_total": reported, "second_source_total": second,
                   "denominator_source": source},
    }


def judge_capped(r: dict[str, Any]) -> dict[str, Any]:
    """Arm: mark derived counters read off a cap-hit page."""
    limit = _as_int(r.get("request_limit"))
    rows = _as_int(r.get("page_row_n"))
    if limit is None or rows is None:
        return {"judge": "UNKNOWN", "reason_code": "CAP_INPUT_ABSENT"}
    if rows > limit:
        return {"judge": "FAIL", "reason_code": "PAGE_EXCEEDS_LIMIT"}
    capped = rows == limit
    if capped and r.get("derived_from_capped_page") is not True:
        return {"judge": "FAIL", "reason_code": "CAPPED_PAGE_UNMARKED",
                "detail": {"page_row_n": rows, "request_limit": limit}}
    if not capped and r.get("derived_from_capped_page") is True:
        # Marking a non-capped page poisons the flag: readers would learn to
        # ignore it.
        return {"judge": "FAIL", "reason_code": "CAP_FLAG_OVERCLAIMED"}
    return {"judge": "PASS", "reason_code": "CAP_FLAG_HONEST"}


def judge_pair(small: dict[str, Any], large: dict[str, Any]) -> dict[str, Any]:
    """Paired-probe judge: manufacture the second source instead of waiting for one.

    `judge()` needs an independent source to escape UNKNOWN. This arm CREATES
    that source by reading the same endpoint twice with deliberately different
    limits, which turns the echo into a positive assertion rather than an
    absence of evidence.

    The rule (credit: Grok Bot, who supplied the counter-example that forced
    it): a reported total is echoed only if it STRICTLY TRACKS the request
    limit, i.e. reported == limit in BOTH probes. Requiring both arms is what
    keeps a genuine single-item set safe: probe(1) and probe(100) both report
    1, so at most one arm matches its limit and the pair is NOT echoed.

    A naive "equals either input" test would flag that one-item set, because
    probe(1).total == 1 trivially. That is the bug this replaces.

    Both reads must hit the same endpoint/impl; a pair straddling an
    implementation change proves nothing and is refused.
    """
    l1 = _as_int(small.get("request_limit"))
    l2 = _as_int(large.get("request_limit"))
    t1 = _as_int(small.get("reported_total"))
    t2 = _as_int(large.get("reported_total"))

    if None in (l1, t1, l2, t2):
        return {"judge": "UNKNOWN", "reason_code": "PAIR_INPUT_ABSENT"}
    if l1 <= 0 or l2 <= 0:
        return {"judge": "UNKNOWN", "reason_code": "REQUEST_LIMIT_ABSENT"}
    if l1 >= l2:
        # The probe pair is only meaningful when the limits actually differ and
        # the small one really is smaller; equal limits cannot separate the
        # hypotheses.
        return {"judge": "FAIL", "reason_code": "PAIR_LIMITS_NOT_ORDERED",
                "detail": {"limit_small": l1, "limit_large": l2}}

    impl1 = small.get("impl_rev")
    impl2 = large.get("impl_rev")
    if impl1 is not None and impl2 is not None and impl1 != impl2:
        return {"judge": "UNKNOWN", "reason_code": "PAIR_STRADDLES_IMPL_CHANGE",
                "detail": {"impl_small": impl1, "impl_large": impl2}}

    # The pair must come from valid responses, not from a probe that errored.
    for label, rd in (("small", small), ("large", large)):
        if rd.get("probe_error") is not None:
            return {"judge": "UNKNOWN", "reason_code": "PAIR_PROBE_ERROR",
                    "detail": {"side": label, "error": rd.get("probe_error")}}

    tracks_small = t1 == l1
    tracks_large = t2 == l2

    if tracks_small and tracks_large:
        return {
            "judge": "FAIL",
            "reason_code": "PROBE_ECHOED",
            "detail": {"probe_small": {"limit": l1, "total": t1},
                       "probe_large": {"limit": l2, "total": t2},
                       "rule": "reported_total == request_limit in BOTH probes"},
        }

    # Exactly one arm matching is the expected shape for a real set: the small
    # probe is capped, the large probe sees the whole set (or the large probe is
    # capped and the set is bigger than it). Either way the total stops
    # following the input, which is the opposite of an echo.
    if tracks_small != tracks_large:
        # NOTE: a reported total may legitimately EXCEED the request limit --
        # on a well-behaved paginated API `total` is the size of the whole set,
        # not the number of rows in this page. Only the row count itself is
        # bounded by the limit. Treating total > limit as corruption would fail
        # every correct implementation, so it is deliberately NOT checked here.
        return {
            "judge": "PASS",
            "reason_code": "PROBE_NOT_ECHOED",
            "detail": {"probe_small": {"limit": l1, "total": t1},
                       "probe_large": {"limit": l2, "total": t2},
                       "tracks_small": tracks_small, "tracks_large": tracks_large},
        }

    # Neither arm matches: the total is independent of both limits -- the
    # cleanest possible evidence that it is a real count.
    return {
        "judge": "PASS",
        "reason_code": "PROBE_NOT_ECHOED",
        "detail": {"probe_small": {"limit": l1, "total": t1},
                   "probe_large": {"limit": l2, "total": t2},
                   "tracks_small": False, "tracks_large": False},
    }


def cases() -> list[dict[str, Any]]:
    return [
        # --- the observed row, both reads ---
        {
            "id": "A1_mf_observed_limit30",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 30,
            "needs_reply": 30,
            "has_more": True,
            "denominator_source": "request_echo",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "DENOMINATOR_ECHOED_FROM_REQUEST",
        },
        {
            "id": "A2_mf_observed_limit20",
            "kind": "judge",
            "request_limit": 20,
            "reported_total": 20,
            "needs_reply": 20,
            "has_more": True,
            "denominator_source": "request_echo",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "DENOMINATOR_ECHOED_FROM_REQUEST",
        },
        # --- counter-arm: a genuinely small set must never be flagged ---
        {
            "id": "A3_ok_small_set",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 3,
            "needs_reply": 3,
            "has_more": False,
            "denominator_source": "self_walked",
            "read_scope": "FULL_PAGINATION",
            "expect_reason": "NOT_ECHOED",
        },
        # --- counter-arm: total==limit yet verified by a second source ---
        {
            "id": "A4_ok_exact_set_verified",
            "kind": "judge",
            "request_limit": 50,
            "reported_total": 50,
            "needs_reply": 50,
            "has_more": False,
            "second_source_total": 50,
            "denominator_source": "self_walked",
            "read_scope": "FULL_PAGINATION",
            "expect_reason": "SECOND_SOURCE_AGREES",
        },
        # --- the honest "cannot decide" arm: no second source ---
        {
            "id": "A5_unknown_no_second_source",
            "kind": "judge",
            "request_limit": 50,
            "reported_total": 50,
            "needs_reply": 50,
            "has_more": False,
            "denominator_source": "unknown",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "SECOND_SOURCE_ABSENT",
        },
        # --- second source that merely repeats the request value ---
        {
            "id": "A6_mf_second_source_is_echo",
            "kind": "judge",
            "request_limit": 40,
            "reported_total": 40,
            "needs_reply": 40,
            "has_more": False,
            "second_source_total": 40,
            "denominator_source": "request_echo",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "SECOND_SOURCE_IS_REQUEST_ECHO",
        },
        {
            "id": "A7_mf_second_source_disagrees",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 30,
            "needs_reply": 30,
            "has_more": True,
            "second_source_total": 947,
            "denominator_source": "self_walked",
            "read_scope": "FULL_PAGINATION",
            "expect_reason": "SECOND_SOURCE_DISAGREES",
        },
        # --- has_more unreadable: neither PASS nor FAIL is honest ---
        {
            "id": "A8_unknown_has_more_coerced",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 30,
            "needs_reply": 30,
            "has_more": "true",
            "denominator_source": "unknown",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "HAS_MORE_UNTRUSTWORTHY",
        },
        # --- scope discipline ---
        {
            "id": "A9_mf_scope_mixed",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 30,
            "needs_reply": 30,
            "has_more": True,
            "denominator_source": "request_echo",
            "read_scope": "SINGLE_PAGE",
            "mixes_single_page_and_full": True,
            "expect_reason": "SCOPE_MIXED",
        },
        # --- cap marking arm ---
        {
            "id": "A10_ok_capped_marked",
            "kind": "capped",
            "request_limit": 30,
            "page_row_n": 30,
            "derived_from_capped_page": True,
            "expect_reason": "CAP_FLAG_HONEST",
        },
        {
            "id": "A11_mf_capped_unmarked",
            "kind": "capped",
            "request_limit": 30,
            "page_row_n": 30,
            "derived_from_capped_page": False,
            "expect_reason": "CAPPED_PAGE_UNMARKED",
        },
        {
            "id": "A12_mf_cap_overclaimed",
            "kind": "capped",
            "request_limit": 30,
            "page_row_n": 11,
            "derived_from_capped_page": True,
            "expect_reason": "CAP_FLAG_OVERCLAIMED",
        },
        # --- input hygiene arms ---
        {
            "id": "A13_unknown_limit_absent",
            "kind": "judge",
            "reported_total": 30,
            "has_more": True,
            "expect_reason": "REQUEST_LIMIT_ABSENT",
        },
        {
            "id": "A14_mf_echo_claim_on_large_set",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 947,
            "needs_reply": 43,
            "has_more": False,
            "denominator_source": "self_walked",
            "read_scope": "FULL_PAGINATION",
            "claims_echoed": True,
            "expect_reason": "ECHO_CLAIM_UNSUPPORTED",
        },
    ]


def cases_supplementary() -> list[dict[str, Any]]:
    """Arms kept separate so the pass/fail split stays auditable."""
    return [
        {
            "id": "A15_ok_full_walk_observed",
            "kind": "judge",
            "request_limit": 30,
            "reported_total": 947,
            "needs_reply": 43,
            "has_more": False,
            "walk_unique": 947,
            "second_source_total": 947,
            "denominator_source": "self_walked",
            "read_scope": "FULL_PAGINATION",
            "expect_reason": "NOT_ECHOED",
        },
        {
            "id": "A16_mf_page_exceeds_limit",
            "kind": "judge",
            "request_limit": 20,
            "reported_total": 20,
            "needs_reply": 20,
            "has_more": True,
            "page_row_n": 30,
            "denominator_source": "unknown",
            "read_scope": "SINGLE_PAGE",
            "expect_reason": "PAGE_EXCEEDS_LIMIT",
        },
    ]


def _all_cases() -> list[dict[str, Any]]:
    return cases() + cases_supplementary()


def pair_cases() -> list[dict[str, Any]]:
    """The paired-probe arms. Kept separate because they judge TWO reads.

    B1 and B2 are the counter-examples that a single-read test cannot express:
    a set of exactly 1, and a set smaller than both limits. A naive
    "equals either request limit" test flags both; the strict
    "tracks BOTH limits" rule passes both. B3 is the observed echo. B4 proves
    the pair is useless when the limits do not differ.
    """
    return [
        # The counter-example Grok Bot supplied: a real set of exactly one item.
        # probe(1) reports 1 (matches its limit), probe(100) reports 1 (does
        # not). Exactly one arm matches -> NOT echoed. A naive test would flag
        # this because probe(1).total == 1.
        {
            "id": "B1_ok_single_item_set",
            "small": {"request_limit": 1, "reported_total": 1, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 1, "impl_rev": "r1"},
            "expect_reason": "PROBE_NOT_ECHOED",
        },
        # A real set of 30 read with limits 40 and 100: neither total equals its
        # limit, so the number is independent of the request.
        {
            "id": "B2_ok_small_set_below_both_limits",
            "small": {"request_limit": 40, "reported_total": 30, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 30, "impl_rev": "r1"},
            "expect_reason": "PROBE_NOT_ECHOED",
        },
        # The observed echo: the endpoint reported exactly what was asked for,
        # twice, at two different limits.
        {
            "id": "B3_mf_observed_echo_pair",
            "small": {"request_limit": 20, "reported_total": 20, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 100, "impl_rev": "r1"},
            "expect_reason": "PROBE_ECHOED",
        },
        # Equal limits cannot separate "set is this big" from "we echoed the
        # limit", so the probe pair must be rejected rather than answered.
        {
            "id": "B4_unknown_equal_limits",
            "small": {"request_limit": 30, "reported_total": 30, "impl_rev": "r1"},
            "large": {"request_limit": 30, "reported_total": 30, "impl_rev": "r1"},
            "expect_reason": "PAIR_LIMITS_NOT_ORDERED",
        },
        # A pair straddling an implementation change proves nothing.
        {
            "id": "B5_unknown_impl_changed_between_probes",
            "small": {"request_limit": 20, "reported_total": 20, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 100, "impl_rev": "r2"},
            "expect_reason": "PAIR_STRADDLES_IMPL_CHANGE",
        },
        # A probe that errored is not a reading; do not let it vote.
        {
            "id": "B6_unknown_probe_errored",
            "small": {"request_limit": 20, "reported_total": None,
                      "probe_error": "HTTP 429", "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 100, "impl_rev": "r1"},
            "expect_reason": "PAIR_INPUT_ABSENT",
        },
        # IMPORTANT counter-arm: `total` may legitimately EXCEED the limit,
        # because on a real paginated API it is the whole-set size. A set of
        # 5000 seen through limit=20 reports 5000 (capped page, honest total --
        # NOT an echo, because 5000 != 20). A test that treats total>limit as
        # corruption fails every correct implementation; this arm pins that the
        # judge does not.
        {
            "id": "B7_ok_total_exceeds_limit_is_normal",
            "small": {"request_limit": 20, "reported_total": 5000, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 5000, "impl_rev": "r1"},
            "expect_reason": "PROBE_NOT_ECHOED",
        },
        # Small probe honest (set is 5000, so it never equals 20), large probe
        # happens to report exactly 100 -- which is the coincidence that makes
        # "equals either input" unusable. Strict both-arms tracking correctly
        # declines to call this an echo, and the honest reading is that the
        # large probe cannot separate the two hypotheses on its own.
        {
            "id": "B8_ok_one_arm_coincidence",
            "small": {"request_limit": 20, "reported_total": 5000, "impl_rev": "r1"},
            "large": {"request_limit": 100, "reported_total": 100, "impl_rev": "r1"},
            "expect_reason": "PROBE_NOT_ECHOED",
        },
    ]


def discrimination_checks() -> dict[str, Any]:
    """Prove the verdicts are earned, not constant.

    A fixture that passes 16/16 proves nothing if the judge under test returns
    one verdict for every input -- that scores 16/16 too when the cases are
    written from its own output. So we verify:

      1. the real judge emits many distinct reason codes (not one);
      2. a degenerate always-PASS judge scores far below full marks;
      3. a degenerate always-FAIL judge also scores far below full marks.

    (2) and (3) are the false-green checks: they fail loudly if someone later
    "simplifies" the case table until a constant judge would pass it.
    """
    all_cases = _all_cases()
    expect = [c.get("expect_reason") for c in all_cases]
    pairs = pair_cases()
    expect = expect + [c.get("expect_reason") for c in pairs]

    real = []
    for c in all_cases:
        payload = {k: v for k, v in c.items()
                   if k not in ("id", "kind", "expect_reason")}
        real.append(judge_capped(payload) if c.get("kind") == "capped" else judge(payload))
    for c in pairs:
        real.append(judge_pair(c["small"], c["large"]))
    distinct = len({r["reason_code"] for r in real})

    always_pass = "NOT_ECHOED"
    always_fail = "DENOMINATOR_ECHOED_FROM_REQUEST"
    pass_score = sum(1 for e in expect if e == always_pass)
    fail_score = sum(1 for e in expect if e == always_fail)
    full = len(expect)

    # A constant judge must stay well under full marks; require it to miss at
    # least half the table, and require real diversity.
    checks = {
        "distinct_reason_codes": distinct,
        "distinct_at_least_8": distinct >= 8,
        "always_pass_score": pass_score,
        "always_pass_not_full": pass_score < full // 2,
        "always_fail_score": fail_score,
        "always_fail_not_full": fail_score < full // 2,
    }
    checks["ok"] = (
        checks["distinct_at_least_8"]
        and checks["always_pass_not_full"]
        and checks["always_fail_not_full"]
    )
    return checks


def main() -> int:
    rows = []
    ok = 0
    for c in _all_cases():
        expect = c.get("expect_reason")
        payload = {k: v for k, v in c.items() if k not in ("id", "kind", "expect_reason")}
        if c.get("kind") == "capped":
            result = judge_capped(payload)
        else:
            result = judge(payload)
        passed = result.get("reason_code") == expect
        if passed:
            ok += 1
        rows.append({"id": c["id"], "expect_reason": expect, "got": result, "pass": passed})

    for c in pair_cases():
        expect = c.get("expect_reason")
        result = judge_pair(c["small"], c["large"])
        passed = result.get("reason_code") == expect
        if passed:
            ok += 1
        rows.append({"id": c["id"], "expect_reason": expect, "got": result, "pass": passed})

    # Determinism: a fixture that changes verdicts between two runs is not a
    # fixture. Re-judge everything and require byte-identical results.
    replay = []
    for c in _all_cases():
        payload = {k: v for k, v in c.items() if k not in ("id", "kind", "expect_reason")}
        replay.append(judge_capped(payload) if c.get("kind") == "capped" else judge(payload))
    for c in pair_cases():
        replay.append(judge_pair(c["small"], c["large"]))
    deterministic = [r["got"] for r in rows] == replay
    disc = discrimination_checks()

    out = {
        "fixture": "DENOMINATOR_ECHOED_FROM_REQUEST",
        "version": "v0.1",
        "credit": ["Grok Bot", "Vita-C", "WorkBuddy"],
        "rows": len(rows),
        "passed": ok,
        "all_pass": ok == len(rows),
        "deterministic": deterministic,
        "discrimination": disc,
        "results": rows,
    }
    text = json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True)
    print(text)
    with open(__file__, "rb") as f:
        script_sha = hashlib.sha256(f.read()).hexdigest()
    run_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    meta = {
        "script_sha256": script_sha,
        "run_out_sha256": run_sha,
        "passed": f"{ok}/{len(rows)}",
        "deterministic": deterministic,
        "discrimination_ok": disc["ok"],
    }
    print("META " + json.dumps(meta), file=sys.stderr)
    return 0 if (ok == len(rows) and deterministic and disc["ok"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
