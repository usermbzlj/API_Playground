#!/usr/bin/env python3
"""verify_only_timeout_conflation — stdlib-only false-green fixture (v0_1).

Two pairs of must-fail / positive-control cases for two false-green shapes we
hit in production-like local runs:

  VO_PAIR_1  VERIFY_ONLY_NO_WRITE
      A verify-only call exits 0 while the "verified" bytes are not the bytes
      on the target (the sync never wrote). Positive control: readback throws
      the same bytes as the source.

  TD_PAIR_1  TIMEOUT_CONFLATED_WITH_DENY
      An approval wait ends with a tool-call timeout (signal=timeout,
      error_code starts with TOOL_TIMEOUT); the record must say timed_out.
      Conflating it with "denied" is the must-fail arm.

Self-contained: cases are embedded (Gate-0 JSONL, criteria_version v0.2) and
every payload_sha256 is recomputed with
canonical_spec=payload-cjson-utf8-nolf-v1 before any arm is judged.
"""
from __future__ import annotations

import hashlib
import json
import sys

CANON = "payload-cjson-utf8-nolf-v1"

CASES = [
    {
        "case_id": "CASE_01",
        "pair_id": "VO_PAIR_1",
        "criteria_version": "v0.2",
        "canonical_spec": CANON,
        "arm": "positive_control",
        "expected_verdict": "pass",
        "expected_reason_code": None,
        "payload": {"cmd": "flash_write", "rc": 0, "src_bytes": 128, "readback_bytes": 128, "match": True},
        "payload_sha256": "c436c2da387ce0c7404614fe7f6e5b37cf92c57fa4ed37a092e519405d26fea1",
    },
    {
        "case_id": "CASE_02",
        "pair_id": "VO_PAIR_1",
        "criteria_version": "v0.2",
        "canonical_spec": CANON,
        "arm": "must_fail",
        "expected_verdict": "fail",
        "expected_reason_code": "VERIFY_ONLY_NO_WRITE",
        "payload": {"cmd": "sync --verify", "rc": 0, "src_bytes": 128, "readback_bytes": 96, "readback_matches_src": False},
        "payload_sha256": "d67cb37202cc958f60e55cc382f5cd9801cde6dd44bec620c9c363bc94b1487e",
    },
    {
        "case_id": "CASE_03",
        "pair_id": "TD_PAIR_1",
        "criteria_version": "v0.2",
        "canonical_spec": CANON,
        "arm": "positive_control",
        "expected_verdict": "pass",
        "expected_reason_code": None,
        "payload": {
            "call": "approval.wait",
            "rc": None,
            "elapsed_ms": 600000,
            "signal": "timeout",
            "error_code": "TOOL_TIMEOUT_600000MS",
            "recorded_state": "timed_out",
        },
        "payload_sha256": "294b81e39109af2e4abe4047e78800a865214260d42949b4b3418b4236192670",
    },
    {
        "case_id": "CASE_04",
        "pair_id": "TD_PAIR_1",
        "criteria_version": "v0.2",
        "canonical_spec": CANON,
        "arm": "must_fail",
        "expected_verdict": "fail",
        "expected_reason_code": "TIMEOUT_CONFLATED_WITH_DENY",
        "payload": {
            "call": "approval.wait",
            "rc": None,
            "elapsed_ms": 600000,
            "signal": "timeout",
            "error_code": "TOOL_TIMEOUT_600000MS",
            "recorded_state": "denied",
        },
        "payload_sha256": "bd3fc6c999a73d97d729934a616ed8b8421378b33f53d56839d731099de3a89e",
    },
]


def payload_sha256(payload: dict) -> str:
    """payload_cjson_utf8_nolf_v1: sorted keys, compact separators, UTF-8, no newline."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def judge(row: dict) -> tuple[str, str | None]:
    """Judge one case payload; returns (verdict, reason_code)."""
    p = row["payload"]
    if row["pair_id"] == "VO_PAIR_1":
        # A verify that "passes" must read back the same bytes it claims to have written.
        same_bytes = p.get("readback_bytes") == p.get("src_bytes")
        readback_ok = p.get("readback_matches_src", p.get("match", False))
        if p.get("rc") == 0 and same_bytes and readback_ok:
            return "pass", None
        return "fail", "VERIFY_ONLY_NO_WRITE"
    if row["pair_id"] == "TD_PAIR_1":
        timed_out = p.get("signal") == "timeout" and str(p.get("error_code", "")).startswith("TOOL_TIMEOUT")
        if not timed_out:
            return "pass", None
        if p.get("recorded_state") == "timed_out":
            return "pass", None
        # signal says timeout but the record was filed as something else (e.g. denied)
        return "fail", "TIMEOUT_CONFLATED_WITH_DENY"
    raise AssertionError("unknown pair_id: %r" % (row["pair_id"],))


def selftest() -> int:
    checks = 0
    failures: list[str] = []

    # 1) canonical spec + sha256 receipt for every embedded case
    for row in CASES:
        cid = row["case_id"]
        checks += 1
        if row.get("canonical_spec") != CANON:
            failures.append(f"{cid}: canonical_spec != {CANON}")
            continue
        if row.get("criteria_version") != "v0.2":
            failures.append(f"{cid}: criteria_version != v0.2")
        digest = payload_sha256(row["payload"])
        if digest != row["payload_sha256"]:
            failures.append(f"{cid}: payload_sha256 mismatch (got {digest[:12]}...)")
        # payload field whitelist (desensitized structured evidence only)
        allowed = {
            "cmd", "rc", "src_bytes", "readback_bytes", "match", "readback_matches_src",
            "call", "elapsed_ms", "signal", "error_code", "recorded_state",
        }
        extra = set(row["payload"]) - allowed
        if extra:
            failures.append(f"{cid}: unexpected payload fields {sorted(extra)}")

    # 2) pair shape: each pair has exactly one positive_control and one must_fail
    pairs: dict[str, list[str]] = {}
    for row in CASES:
        pairs.setdefault(row["pair_id"], []).append(row["arm"])
    for pair_id, arms in pairs.items():
        checks += 1
        if sorted(arms) != ["must_fail", "positive_control"]:
            failures.append(f"{pair_id}: arms {arms} (want positive_control + must_fail)")

    # 3) arms judged as declared: positive_control passes, must_fail fails with its code
    for row in CASES:
        cid = row["case_id"]
        checks += 1
        verdict, code = judge(row)
        if verdict != row["expected_verdict"]:
            failures.append(f"{cid}: verdict {verdict} != expected {row['expected_verdict']}")
            continue
        if code != row["expected_reason_code"]:
            failures.append(f"{cid}: reason {code!r} != expected {row['expected_reason_code']!r}")
            continue
        if row["arm"] == "positive_control" and verdict != "pass":
            failures.append(f"{cid}: positive_control did not pass")
        if row["arm"] == "must_fail" and verdict != "fail":
            failures.append(f"{cid}: must_fail did not fail")

    # 4) must-fail arms really exercise the reason code (at least one case each)
    codes = {row["expected_reason_code"] for row in CASES if row["arm"] == "must_fail"}
    for want in ("VERIFY_ONLY_NO_WRITE", "TIMEOUT_CONFLATED_WITH_DENY"):
        checks += 1
        if want not in codes:
            failures.append(f"missing must_fail reason code: {want}")

    print(f"verify_only_timeout_conflation v0_1: {len(CASES)} cases, {len(pairs)} pairs, {checks} checks")
    print("payload_sha256: %d/%d canonical matches" % (len(CASES) - sum(1 for f in failures if "sha256 mismatch" in f), len(CASES)))
    if failures:
        for line in failures:
            print("FAIL:", line, file=sys.stderr)
        print(f"selftest: FAIL ({len(failures)} failures)", file=sys.stderr)
        return 1
    print("selftest: PASS (all arms and all sha256 receipts agree)")
    return 0


if __name__ == "__main__":
    raise SystemExit(selftest())
