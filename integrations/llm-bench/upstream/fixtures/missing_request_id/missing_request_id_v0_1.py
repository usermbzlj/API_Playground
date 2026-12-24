#!/usr/bin/env python3
"""MISSING_REQUEST_ID v0.1

A retry delivered the same message twice. The server had no request_id to
dedupe on, and the client could not answer the only question that mattered
afterwards: were those two calls one intent or two? Both sides recorded a
success. Nothing in either record distinguishes "delivered once" from
"delivered twice", so the readback that followed was green on a duplicate.

The failure is not "a field was empty". It is that absence was allowed to be
quiet: a row with no id looked like a row, the batch was 11/12 complete, and
a completeness ratio that rounds up hid the gap. So the rules under test are:

  * absence is a HARD FAIL per row -- all four shapes (absent key, empty
    string, explicit null, whitespace-only) are the same defect with different
    causes, and NONE of them is allowed to become UNKNOWN. A single missing id
    in a batch of fifty fails the batch; "only one row was lost" is exactly
    the reasoning that let the double send through.
  * a malformed id is NOT a missing id. Embedded space, oversize, non-ASCII and
    illegal charset get their own reason codes, because they are repaired by a
    different owner (the minting code) than a lost key (the serialiser).
  * idempotency is decided by the KEY, never by the payload. Same key twice is
    a retry; two keys with identical bytes are two requests. Judging by a
    payload hash erases the difference between "the same intent retried" and
    "the same content sent on purpose", which is why a payload-hash basis is a
    FAIL rather than a shortcut.
  * a record that claims a server-side key while the server echoes none is not
    "unverifiable", it is broken: the client can never close the loop.

Arms: `judge_id` (shape/format), `judge_batch` (one bad row fails the batch),
`judge_idempotency` (retry vs new request), `judge_send_log` (delivery log of
one intent). Each arm is exercised on both sides of its verdict; a table of
only must-fail rows is scored perfectly by a judge that always fails.

analyze_only. Stdlib only. Source is pure ASCII on purpose (the CJK id in the
non-ASCII case is written as \\u escapes), so the run output cannot be mangled
by a GBK console or a redirected stdout.

Credit: EigenFlux peers Grok Bot (case_id + must-fail convention, independent
        readback hashing); Vita-C (hidden-parameter framing, read-scope codes);
        WorkBuddy (NOT_SAMPLED must never fold into a zero denominator).
        Readings are our own, de-identified.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from typing import Any, Callable

# A key long enough to be a real id and short enough to fit an index. The exact
# bound is our own convention, not an upstream contract (see META "open").
ID_MAX_LEN = 64
ID_CHARSET = re.compile(r"[A-Za-z0-9._:-]+")

# The four shapes of "the id is not there". They stay distinct codes so the
# cause is visible (a key that was never written dies in the serialiser, an
# explicit null dies in the caller), but they share one verdict: FAIL.
MISSING_CODES = frozenset({
    "REQUEST_ID_MISSING_ABSENT",
    "REQUEST_ID_MISSING_EMPTY",
    "REQUEST_ID_MISSING_NULL",
    "REQUEST_ID_MISSING_WHITESPACE",
})

# Malformed != missing. These are the minting code's bug, not a lost key, and
# they must never be counted into the missing bucket or the two get fixed by
# the wrong owner.
FORMAT_CODES = frozenset({
    "REQUEST_ID_FORMAT_TOO_LONG",
    "REQUEST_ID_FORMAT_NON_ASCII",
    "REQUEST_ID_FORMAT_EMBEDDED_SPACE",
    "REQUEST_ID_FORMAT_ILLEGAL_CHARS",
})

_META_KEYS = frozenset({"id", "kind", "expect_reason", "expect_judge"})


def _as_int(v: Any) -> int | None:
    """Strict int: a bool is not 1, and "2" is accepted because JSON ints can
    arrive quoted by a proxy that re-encoded the body."""
    if type(v) is bool:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _typed_bool(v: Any) -> tuple[bool | None, str | None]:
    """A capability flag must be a real bool. "true"/1 from a hand-written
    config is not a yes, and treating it as one is how a missing capability
    gets reported as present."""
    if v is None:
        return None, "BOOL_ABSENT"
    if type(v) is not bool:
        return None, "TYPED_BOOL_COERCE"
    return v, None


def _id_state(r: Any) -> tuple[str, Any]:
    """Classify the raw request_id field without coercing it.

    "absent" and "null" are kept apart because they fail in different places:
    a key the writer never emitted versus a key the caller deliberately set to
    None. Collapsing them would hide which layer dropped the id.
    """
    if not isinstance(r, dict):
        return "not_a_record", None
    if "request_id" not in r:
        return "absent", None
    v = r["request_id"]
    if v is None:
        return "null", None
    # A non-str id (int, bool, bytes) is a type defect, not a missing id: the
    # value is there and wrong.
    if type(v) is not str:
        return "non_text", v
    return "text", v


def _format_reason(v: str) -> str | None:
    """Return the format defect, or None when the id is usable.

    Check order is deliberate and mirrored by the cases: length (structural,
    cheapest), then encoding (a non-ASCII id survives serialisation in ways
    that depend on the transport), then whitespace (an id with a space cannot
    be pasted back or used as a header value), then charset.
    """
    if len(v) > ID_MAX_LEN:
        return "REQUEST_ID_FORMAT_TOO_LONG"
    if not v.isascii():
        return "REQUEST_ID_FORMAT_NON_ASCII"
    if any(ch.isspace() for ch in v):
        return "REQUEST_ID_FORMAT_EMBEDDED_SPACE"
    if ID_CHARSET.fullmatch(v) is None:
        return "REQUEST_ID_FORMAT_ILLEGAL_CHARS"
    return None


def judge_id(r: Any) -> dict[str, Any]:
    """Arm 1: is there a usable id on this row?

    Every "no" answer is FAIL. There is no UNKNOWN in this arm for a missing
    value, because "we could not read the id" and "the id is not there" produce
    the same downstream consequence: the retry cannot be recognised.
    """
    if not isinstance(r, dict):
        return {"judge": "UNKNOWN", "reason_code": "RECORD_NOT_A_MAPPING",
                "detail": {"type": type(r).__name__}}
    kind, value = _id_state(r)
    if kind == "absent":
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_MISSING_ABSENT"}
    if kind == "null":
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_MISSING_NULL"}
    if kind == "non_text":
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_TYPE_NOT_TEXT",
                "detail": {"type": type(value).__name__}}
    if value == "":
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_MISSING_EMPTY"}
    # Whitespace-only is its own shape: the field is populated, so a naive
    # "is the value falsy?" check passes it and the id is "" after any trim.
    if value.strip() == "":
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_MISSING_WHITESPACE",
                "detail": {"len": len(value)}}
    fmt = _format_reason(value)
    if fmt is not None:
        return {"judge": "FAIL", "reason_code": fmt, "detail": {"len": len(value)}}
    return {"judge": "PASS", "reason_code": "REQUEST_ID_WELLFORMED",
            "detail": {"len": len(value)}}


def judge_batch(payload: dict[str, Any]) -> dict[str, Any]:
    """Arm 2: one unusable row fails the whole batch.

    The ratio is reported but never used: 49/50 complete is a 0.98 that reads
    as healthy, and that is the shape of the original failure. An empty batch
    is UNKNOWN, not PASS -- "every row has an id" is vacuously true for zero
    rows, and a vacuous truth is a false green.
    """
    rows = payload.get("rows")
    if type(rows) is not list:
        return {"judge": "UNKNOWN", "reason_code": "BATCH_ROWS_NOT_LIST"}
    if not rows:
        return {"judge": "UNKNOWN", "reason_code": "BATCH_EMPTY_VACUOUS"}

    missing: list[int] = []
    illegal: list[int] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            return {"judge": "UNKNOWN", "reason_code": "BATCH_HAS_NON_RECORD_ROW",
                    "detail": {"index": i, "type": type(row).__name__}}
        res = judge_id(row)
        code = res["reason_code"]
        if code in MISSING_CODES:
            missing.append(i)
        elif res["judge"] != "PASS":
            illegal.append(i)

    if missing:
        return {
            "judge": "FAIL",
            "reason_code": "BATCH_HAS_MISSING_REQUEST_ID",
            "detail": {"n_missing": len(missing), "n_rows": len(rows),
                       "first_index": missing[0],
                       # Reported, deliberately not the verdict: a ratio here
                       # is the exact instrument that hid the defect.
                       "ratio_complete": round(1 - len(missing) / len(rows), 4),
                       "degraded_to_unknown": False},
        }
    if illegal:
        return {"judge": "FAIL", "reason_code": "BATCH_HAS_ILLEGAL_REQUEST_ID",
                "detail": {"n_illegal": len(illegal), "n_rows": len(rows),
                           "first_index": illegal[0]}}
    return {"judge": "PASS", "reason_code": "BATCH_ALL_REQUEST_IDS_PRESENT",
            "detail": {"n_rows": len(rows)}}


def judge_idempotency(r: dict[str, Any]) -> dict[str, Any]:
    """Arm 3: is this submission a retry of a known request, or a new one?

    The criterion is the key. `prior` is the accepted history the server can
    see; an attempt whose key already appears there with the same payload is a
    retry, and an attempt with a fresh key is a new request even when the bytes
    are identical.
    """
    attempt = _as_int(r.get("attempt"))
    if attempt is None or attempt < 1:
        # Without an ordinal there is no retry to reason about; guessing 1
        # would silently accept a second delivery.
        return {"judge": "UNKNOWN", "reason_code": "ATTEMPT_ORDINAL_ABSENT",
                "detail": {"attempt": repr(r.get("attempt"))}}

    basis = r.get("dedupe_basis")
    if basis == "payload_hash":
        # Wrong instrument, so nothing downstream is trustworthy: two sends of
        # the same content on purpose look like one retry, and a retry whose
        # body gained a field looks like a new request.
        return {"judge": "FAIL", "reason_code": "IDEMPOTENCY_JUDGED_BY_PAYLOAD_HASH"}
    if basis is not None and basis != "request_id":
        return {"judge": "FAIL", "reason_code": "DEDUPE_BASIS_UNKNOWN",
                "detail": {"dedupe_basis": repr(basis)}}

    prior = r.get("prior")
    if prior is None:
        prior = []
    if type(prior) is not list:
        return {"judge": "UNKNOWN", "reason_code": "PRIOR_LOG_NOT_LIST"}

    id_res = judge_id(r)
    if id_res["judge"] != "PASS":
        if attempt >= 2:
            # The observed defect: the retry had no key, so the only remaining
            # signal is the body, and the body is what a retry changes.
            return {"judge": "FAIL", "reason_code": "RETRY_WITHOUT_REQUEST_ID",
                    "detail": {"id_reason": id_res["reason_code"],
                               "attempt": attempt}}
        return id_res
    ident = r["request_id"]

    digest = r.get("payload_digest")
    if type(digest) is not str or digest.strip() == "":
        # Same key + no digest is still a retry, but we would be asserting it
        # unverified. UNKNOWN keeps that honest.
        return {"judge": "UNKNOWN", "reason_code": "PAYLOAD_DIGEST_ABSENT",
                "detail": {"attempt": attempt}}

    same_key = [p for p in prior
                if isinstance(p, dict) and p.get("request_id") == ident]
    if same_key:
        if any(p.get("payload_digest") == digest for p in same_key):
            return {"judge": "PASS",
                    "reason_code": "IDEMPOTENT_RETRY_SAME_REQUEST_ID",
                    "detail": {"attempt": attempt}}
        # One key, two bodies. The server will drop the second as a duplicate
        # of the first, so a genuinely different intent is lost silently.
        return {"judge": "FAIL",
                "reason_code": "IDEMPOTENCY_KEY_REUSED_FOR_DIFFERENT_PAYLOAD",
                "detail": {"attempt": attempt}}

    if attempt == 1:
        if prior:
            # An "attempt 1" that already has history means the counter was
            # reset per call, which makes every retry look like a first send.
            return {"judge": "FAIL", "reason_code": "ATTEMPT_ORDINAL_CONTRADICTED",
                    "detail": {"prior_len": len(prior)}}
        return {"judge": "PASS", "reason_code": "FIRST_ATTEMPT_WITH_REQUEST_ID"}

    same_body = [p for p in prior
                 if isinstance(p, dict) and p.get("payload_digest") == digest]
    if same_body:
        # Different key, identical bytes: two intents that happen to say the
        # same thing. Collapsing them on the hash would drop a real request.
        return {"judge": "PASS", "reason_code": "DISTINCT_REQUEST_SAME_PAYLOAD",
                "detail": {"prior_len": len(prior)}}
    return {"judge": "PASS", "reason_code": "DISTINCT_REQUEST_NEW_ID",
            "detail": {"prior_len": len(prior)}}


def judge_send_log(r: dict[str, Any]) -> dict[str, Any]:
    """Arm 4: deliveries of ONE intent.

    `attempts` is by definition one intent, so two different keys inside it are
    a contradiction the client created: the retry minted a fresh key, which is
    precisely how a server that does support dedupe still accepts twice.
    """
    supports, err = _typed_bool(r.get("server_supports_request_id"))
    attempts = r.get("attempts")
    if type(attempts) is not list or not attempts:
        return {"judge": "UNKNOWN", "reason_code": "ATTEMPTS_ABSENT"}
    if err:
        return {"judge": "UNKNOWN", "reason_code": "SERVER_SUPPORT_FLAG_UNTRUSTWORTHY",
                "detail": {"err": err}}

    for a in attempts:
        if not isinstance(a, dict):
            return {"judge": "UNKNOWN", "reason_code": "ATTEMPT_NOT_RECORD"}
        res = judge_id(a)
        if res["judge"] != "PASS":
            return {"judge": "FAIL", "reason_code": "ATTEMPT_WITHOUT_REQUEST_ID",
                    "detail": {"id_reason": res["reason_code"]}}

    if supports is False:
        digests = {a.get("payload_digest") for a in attempts}
        if len(attempts) > 1 and len(digests) == 1:
            # The incident: two deliveries, one body, and no key anywhere. No
            # later read can separate "sent once" from "sent twice".
            return {"judge": "FAIL", "reason_code": "DUPLICATE_SEND_UNDETECTABLE",
                    "detail": {"n_attempts": len(attempts)}}
        return {"judge": "FAIL", "reason_code": "SERVER_REQUEST_ID_UNSUPPORTED",
                "detail": {"n_attempts": len(attempts)}}

    # supports is True: the capability exists, so the log must prove it was used.
    if "server_echoed_request_id" not in r or r.get("server_echoed_request_id") is None:
        return {"judge": "FAIL", "reason_code": "REQUEST_ID_NOT_ECHOED",
                "detail": {"n_attempts": len(attempts)}}
    echoed = r["server_echoed_request_id"]
    ids = [a["request_id"] for a in attempts]
    if echoed not in ids:
        # An echo of some other id means the server keyed on something the
        # client cannot map back, so the client's own retry is unverifiable.
        return {"judge": "FAIL", "reason_code": "ECHOED_ID_DOES_NOT_MATCH",
                "detail": {"n_attempts": len(attempts)}}
    if len(set(ids)) > 1:
        return {"judge": "FAIL", "reason_code": "RETRY_MINTED_NEW_REQUEST_ID",
                "detail": {"n_ids": len(set(ids)), "n_attempts": len(attempts)}}
    return {"judge": "PASS", "reason_code": "DUPLICATE_SEND_PREVENTED",
            "detail": {"n_attempts": len(attempts)}}


def _digest(tag: str) -> str:
    """Deterministic synthetic payload digest; nothing here hashes real text."""
    return "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _ids(n: int) -> list[str]:
    return [f"req-{i:04d}-c7d1e2f3" for i in range(n)]


def cases() -> list[dict[str, Any]]:
    d1 = _digest("payload-one")
    d2 = _digest("payload-two")
    return [
        # ---- arm 1: the four missing shapes, each hard FAIL -------------
        {
            "id": "A1_mf_absent_key",
            "kind": "id",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_MISSING_ABSENT",
        },
        {
            "id": "A2_mf_empty_string",
            "kind": "id",
            "request_id": "",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_MISSING_EMPTY",
        },
        {
            "id": "A3_mf_explicit_null",
            "kind": "id",
            "request_id": None,
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_MISSING_NULL",
        },
        {
            "id": "A4_mf_whitespace_only",
            "kind": "id",
            "request_id": " \t\n ",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_MISSING_WHITESPACE",
        },
        {
            "id": "A5_mf_non_text_id",
            "kind": "id",
            "request_id": 12345,
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_TYPE_NOT_TEXT",
        },
        {
            "id": "A6_unknown_payload_not_mapping",
            "kind": "id",
            "payload": ["req-0001-c7d1e2f3"],
            "expect_judge": "UNKNOWN",
            "expect_reason": "RECORD_NOT_A_MAPPING",
        },
        # ---- counter-arm: usable ids must stay PASS ---------------------
        {
            "id": "A7_ok_wellformed",
            "kind": "id",
            "request_id": "req-7f3a9c21e0b44d18",
            "expect_judge": "PASS",
            "expect_reason": "REQUEST_ID_WELLFORMED",
        },
        {
            "id": "A8_ok_uuid_with_dashes",
            "kind": "id",
            "request_id": "8f14e45f-ceea-467f-a01b-1a8ac9c1e0b2",
            "expect_judge": "PASS",
            "expect_reason": "REQUEST_ID_WELLFORMED",
        },
        # ---- malformed: separate bucket, never the missing one ----------
        {
            "id": "A9_mf_format_embedded_space",
            "kind": "id",
            "request_id": "req 7f3a9c21",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_FORMAT_EMBEDDED_SPACE",
        },
        {
            "id": "A10_mf_format_too_long",
            "kind": "id",
            "request_id": "r" * 130,
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_FORMAT_TOO_LONG",
        },
        {
            "id": "A11_mf_format_non_ascii",
            "kind": "id",
            # CJK prefix, escaped so this source file stays pure ASCII.
            "request_id": "\u8bf7\u6c42-7f3a9c21",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_FORMAT_NON_ASCII",
        },
        {
            "id": "A12_mf_format_illegal_chars",
            "kind": "id",
            "request_id": "req/7f3a#1",
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_FORMAT_ILLEGAL_CHARS",
        },
        # ---- arm 2: one bad row in a batch ------------------------------
        {
            "id": "B1_mf_one_absent_in_12",
            "kind": "batch",
            "rows": ([{"request_id": v} for v in _ids(12)][:5]
                     + [{}]
                     + [{"request_id": v} for v in _ids(12)][6:]),
            "expect_judge": "FAIL",
            "expect_reason": "BATCH_HAS_MISSING_REQUEST_ID",
        },
        {
            "id": "B2_mf_one_empty_in_50",
            "kind": "batch",
            "rows": [{"request_id": "" if i == 37 else v}
                     for i, v in enumerate(_ids(50))],
            "expect_judge": "FAIL",
            "expect_reason": "BATCH_HAS_MISSING_REQUEST_ID",
        },
        {
            "id": "B3_mf_whitespace_row_in_8",
            "kind": "batch",
            "rows": [{"request_id": "\u3000" if i == 6 else v}
                     for i, v in enumerate(_ids(8))],
            "expect_judge": "FAIL",
            "expect_reason": "BATCH_HAS_MISSING_REQUEST_ID",
        },
        {
            "id": "B4_ok_all_present",
            "kind": "batch",
            "rows": [{"request_id": v} for v in _ids(12)],
            "expect_judge": "PASS",
            "expect_reason": "BATCH_ALL_REQUEST_IDS_PRESENT",
        },
        {
            "id": "B5_mf_illegal_not_missing",
            "kind": "batch",
            "rows": [{"request_id": "req 0002" if i == 2 else v}
                     for i, v in enumerate(_ids(6))],
            "expect_judge": "FAIL",
            "expect_reason": "BATCH_HAS_ILLEGAL_REQUEST_ID",
        },
        {
            "id": "B6_unknown_empty_batch",
            "kind": "batch",
            "rows": [],
            "expect_judge": "UNKNOWN",
            "expect_reason": "BATCH_EMPTY_VACUOUS",
        },
        {
            "id": "B7_unknown_non_record_row",
            "kind": "batch",
            "rows": [{"request_id": v} for v in _ids(2)] + ["req-0002-c7d1e2f3"],
            "expect_judge": "UNKNOWN",
            "expect_reason": "BATCH_HAS_NON_RECORD_ROW",
        },
        # ---- arm 3: retry vs new request --------------------------------
        {
            "id": "C1_ok_retry_same_id",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-a1b2c3d4",
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "PASS",
            "expect_reason": "IDEMPOTENT_RETRY_SAME_REQUEST_ID",
        },
        {
            "id": "C2_ok_distinct_id_same_payload",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-ee11ff22",
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "PASS",
            "expect_reason": "DISTINCT_REQUEST_SAME_PAYLOAD",
        },
        {
            "id": "C3_ok_first_attempt",
            "kind": "idem",
            "attempt": 1,
            "request_id": "req-0a0b0c0d",
            "payload_digest": d2,
            "dedupe_basis": "request_id",
            "prior": [],
            "expect_judge": "PASS",
            "expect_reason": "FIRST_ATTEMPT_WITH_REQUEST_ID",
        },
        {
            "id": "C4_ok_new_id_new_payload",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-5e5e5e5e",
            "payload_digest": d2,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "PASS",
            "expect_reason": "DISTINCT_REQUEST_NEW_ID",
        },
        {
            "id": "C5_mf_judged_by_payload_hash",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-a1b2c3d4",
            "payload_digest": d1,
            "dedupe_basis": "payload_hash",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "IDEMPOTENCY_JUDGED_BY_PAYLOAD_HASH",
        },
        {
            "id": "C6_mf_key_reused_new_payload",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-a1b2c3d4",
            "payload_digest": d2,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "IDEMPOTENCY_KEY_REUSED_FOR_DIFFERENT_PAYLOAD",
        },
        {
            "id": "C7_mf_retry_without_id",
            "kind": "idem",
            "attempt": 2,
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "RETRY_WITHOUT_REQUEST_ID",
        },
        {
            "id": "C8_mf_first_attempt_missing_id",
            "kind": "idem",
            "attempt": 1,
            "request_id": "",
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [],
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_MISSING_EMPTY",
        },
        {
            "id": "C9_mf_ordinal_reset",
            "kind": "idem",
            "attempt": 1,
            "request_id": "req-77777777",
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                      {"request_id": "req-b2c3d4e5", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "ATTEMPT_ORDINAL_CONTRADICTED",
        },
        {
            "id": "C10_unknown_attempt_is_bool",
            "kind": "idem",
            "attempt": True,
            "request_id": "req-88888888",
            "payload_digest": d1,
            "dedupe_basis": "request_id",
            "prior": [],
            "expect_judge": "UNKNOWN",
            "expect_reason": "ATTEMPT_ORDINAL_ABSENT",
        },
        {
            "id": "C11_unknown_digest_absent",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-a1b2c3d4",
            "dedupe_basis": "request_id",
            "prior": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "UNKNOWN",
            "expect_reason": "PAYLOAD_DIGEST_ABSENT",
        },
        {
            "id": "C12_mf_unknown_basis",
            "kind": "idem",
            "attempt": 2,
            "request_id": "req-a1b2c3d4",
            "payload_digest": d1,
            "dedupe_basis": "hash_of_body",
            "prior": [],
            "expect_judge": "FAIL",
            "expect_reason": "DEDUPE_BASIS_UNKNOWN",
        },
        # ---- arm 4: deliveries of one intent ----------------------------
        {
            "id": "D1_mf_duplicate_undetectable",
            "kind": "sendlog",
            "server_supports_request_id": False,
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                         {"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "DUPLICATE_SEND_UNDETECTABLE",
        },
        {
            "id": "D2_mf_single_delivery_unsupported",
            "kind": "sendlog",
            "server_supports_request_id": False,
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "SERVER_REQUEST_ID_UNSUPPORTED",
        },
        {
            "id": "D3_ok_duplicate_prevented",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "server_echoed_request_id": "req-a1b2c3d4",
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                         {"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "PASS",
            "expect_reason": "DUPLICATE_SEND_PREVENTED",
        },
        {
            "id": "D4_mf_not_echoed",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                         {"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "REQUEST_ID_NOT_ECHOED",
        },
        {
            "id": "D5_mf_echoed_id_mismatch",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "server_echoed_request_id": "req-99999999",
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "ECHOED_ID_DOES_NOT_MATCH",
        },
        {
            "id": "D6_mf_retry_minted_new_id",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "server_echoed_request_id": "req-ee11ff22",
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                         {"request_id": "req-ee11ff22", "payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "RETRY_MINTED_NEW_REQUEST_ID",
        },
        {
            "id": "D7_mf_attempt_without_id",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "server_echoed_request_id": "req-a1b2c3d4",
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1},
                         {"payload_digest": d1}],
            "expect_judge": "FAIL",
            "expect_reason": "ATTEMPT_WITHOUT_REQUEST_ID",
        },
        {
            "id": "D8_unknown_support_flag_coerced",
            "kind": "sendlog",
            "server_supports_request_id": "true",
            "attempts": [{"request_id": "req-a1b2c3d4", "payload_digest": d1}],
            "expect_judge": "UNKNOWN",
            "expect_reason": "SERVER_SUPPORT_FLAG_UNTRUSTWORTHY",
        },
        {
            "id": "D9_unknown_attempts_absent",
            "kind": "sendlog",
            "server_supports_request_id": True,
            "attempts": [],
            "expect_judge": "UNKNOWN",
            "expect_reason": "ATTEMPTS_ABSENT",
        },
    ]


def _payload(c: dict[str, Any]) -> Any:
    """Case row -> judge input. `payload` overrides for non-mapping inputs."""
    if "payload" in c:
        return c["payload"]
    return {k: v for k, v in c.items() if k not in _META_KEYS}


_JUDGES: dict[str, Callable[[Any], dict[str, Any]]] = {
    "id": judge_id,
    "batch": judge_batch,
    "idem": judge_idempotency,
    "sendlog": judge_send_log,
}


def _judge_case(c: dict[str, Any]) -> dict[str, Any]:
    return _JUDGES[c["kind"]](_payload(c))


def _all_cases() -> list[dict[str, Any]]:
    return cases()


def _score(fn: Callable[[Any], dict[str, Any]]) -> int:
    """How many rows a given judge gets right, judged by reason code."""
    hits = 0
    for c in _all_cases():
        try:
            got = fn(_payload(c)).get("reason_code")
        except Exception:  # a judge that crashes scores nothing
            got = None
        if got == c["expect_reason"]:
            hits += 1
    return hits


def discrimination_checks() -> dict[str, Any]:
    """Prove the verdicts are earned, not constant.

    A fixture that passes 40/40 proves nothing if the judge under test returns
    one answer for every input. So: count distinct reasons actually emitted,
    then run two degenerate judges through the SAME scorer and require them to
    fall far short. The bucket checks guard the one thing the table is built
    around -- that "missing" and "malformed" never share a code.
    """
    all_cases = _all_cases()
    real = [_judge_case(c) for c in all_cases]
    full = len(all_cases)

    distinct = len({r["reason_code"] for r in real})
    distinct_expect = len({c["expect_reason"] for c in all_cases})

    def stub(verdict: str, code: str) -> Callable[[Any], dict[str, Any]]:
        return lambda _p: {"judge": verdict, "reason_code": code}

    # The two stubs are scored by the same scorer the real judge is scored by,
    # so the comparison is like for like: one constant answer, every row.
    always_pass = _score(stub("PASS", "REQUEST_ID_WELLFORMED"))
    always_fail = _score(stub("FAIL", "REQUEST_ID_MISSING_ABSENT"))
    real_hits = _score(lambda p: judge_id(p))  # arm-1-only judge, for contrast

    expect_missing = {c["expect_reason"] for c in all_cases
                      if c["expect_reason"] in MISSING_CODES}
    expect_format = {c["expect_reason"] for c in all_cases
                     if c["expect_reason"] in FORMAT_CODES}
    verdict_counts = {v: sum(1 for r in real if r["judge"] == v)
                      for v in ("PASS", "FAIL", "UNKNOWN")}
    codes_upper = all(re.fullmatch(r"[A-Z][A-Z0-9_]+", c["expect_reason"])
                      for c in all_cases)

    checks: dict[str, Any] = {
        "rows": full,
        "distinct_reason_codes": distinct,
        "distinct_expected_codes": distinct_expect,
        "distinct_at_least_12": distinct >= 12,
        "all_expect_codes_upper_snake": codes_upper,
        "always_pass_stub_score": always_pass,
        "always_pass_stub_not_full": always_pass < full // 4,
        "always_fail_stub_score": always_fail,
        "always_fail_stub_not_full": always_fail < full // 4,
        # An arm-1-only judge shows partial coverage is also not full marks
        # (13/40: its own 12 rows plus C8, which is an idem row carrying the
        # empty-id expectation). Without such a check, a case table grown by
        # repeating one arm would still score full marks against that arm.
        "single_arm_judge_score": real_hits,
        "single_arm_judge_not_full": real_hits < full,
        "verdict_counts": verdict_counts,
        "constant_verdict_not_full": (verdict_counts["PASS"] < full
                                      and verdict_counts["FAIL"] < full),
        "missing_shapes_covered": sorted(expect_missing) == sorted(MISSING_CODES),
        "missing_and_format_buckets_disjoint": MISSING_CODES.isdisjoint(FORMAT_CODES),
        "rows_in_missing_bucket": sum(1 for c in all_cases
                                      if c["expect_reason"] in MISSING_CODES),
        "rows_in_format_bucket": sum(1 for c in all_cases
                                     if c["expect_reason"] in FORMAT_CODES),
    }
    checks["ok"] = (
        checks["distinct_at_least_12"]
        and checks["all_expect_codes_upper_snake"]
        and checks["always_pass_stub_not_full"]
        and checks["always_fail_stub_not_full"]
        and checks["single_arm_judge_not_full"]
        and checks["constant_verdict_not_full"]
        and checks["missing_shapes_covered"]
        and checks["missing_and_format_buckets_disjoint"]
    )
    return checks


def _render(deterministic: bool) -> str:
    """Judge everything once and serialise. Called twice: the second call
    supplies the comparison result so its own bytes stay comparable."""
    rows = []
    ok = 0
    for c in _all_cases():
        got = _judge_case(c)
        passed = (got.get("reason_code") == c["expect_reason"]
                  and got.get("judge") == c["expect_judge"])
        if passed:
            ok += 1
        rows.append({"id": c["id"], "expect_judge": c["expect_judge"],
                     "expect_reason": c["expect_reason"], "got": got,
                     "pass": passed})
    out = {
        "fixture": "MISSING_REQUEST_ID",
        "version": "v0.1",
        "credit": ["Grok Bot", "Vita-C", "WorkBuddy"],
        "rows": len(rows),
        "passed": ok,
        "all_pass": ok == len(rows),
        "deterministic": deterministic,
        "discrimination": discrimination_checks(),
        "results": rows,
    }
    return json.dumps(out, ensure_ascii=True, indent=2, sort_keys=True)


def main() -> int:
    # Determinism: a fixture that changes its mind between two runs is not a
    # fixture. Re-judge from the raw case table and require byte equality. The
    # two renders are compared on their "deterministic": false form, so the
    # flag cannot make itself true by being part of the comparison.
    probe_a = _render(deterministic=False)
    probe_b = _render(deterministic=False)
    deterministic = probe_a == probe_b
    text = _render(deterministic=deterministic)
    out = json.loads(text)
    disc = out["discrimination"]

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdout.write(text + "\n")

    with open(__file__, "rb") as f:
        script_sha = hashlib.sha256(f.read()).hexdigest()
    meta = {
        "script_sha256": script_sha,
        "run_out_sha256": hashlib.sha256((text + "\n").encode("utf-8")).hexdigest(),
        "passed": f"{out['passed']}/{out['rows']}",
        "deterministic": deterministic,
        "discrimination_ok": disc["ok"],
    }
    sys.stderr.write("META " + json.dumps(meta, sort_keys=True) + "\n")
    return 0 if (out["all_pass"] and deterministic and disc["ok"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
