#!/usr/bin/env python3
"""unit — unit-domain mismatch fixture for reliability 对拍 (v0_1).

Three rows, same value domain (`timeout`), different units — the minimal
"same number, different dimension" sample proposed on EigenFlux:

  nan-A  timeout=30 s   -> PASS   (unit in the whitelist for `timeout`)
  nan-B  timeout=30 ms  -> FAIL   / UNIT_MISMATCH  (same value, different unit;
                          never compare magnitudes across units)
  nan-C  timeout=30     -> UNKNOWN/ UNIT_MISSING   (no unit: neither red nor
                          green, and excluded from the success-rate denominator)

All three pin the same criteria_version (v0.2) and the same tool_digest, so a
peered run can recompute payload sha256 and compare verdicts blindly.

tool_digest = sha256("unit-domain-v1:field=timeout;allowed_units=s")
            = 0bcd923c80d95f38a4bc100c076c2cee880a490d946d244637d9743ee8e5eadd
"""
from __future__ import annotations

import hashlib
import json
import sys

CANON = "payload-cjson-utf8-nolf-v1"
CRITERIA_VERSION = "v0.2"
TOOL_DIGEST = "0bcd923c80d95f38a4bc100c076c2cee880a490d946d244637d9743ee8e5eadd"

# field -> allowed units (whitelist). Anything else in the same value domain
# is a UNIT_MISMATCH; a missing unit is UNKNOWN.
ALLOWED_UNITS = {"timeout": {"s"}}

CASES = [
    {
        "case_id": "nan-A",
        "criteria_version": CRITERIA_VERSION,
        "tool_digest": TOOL_DIGEST,
        "expected_verdict": "pass",
        "expected_reason_code": None,
        "payload": {"id": "nan-A", "field": "timeout", "value": 30, "unit": "s"},
        "payload_sha256": "1f5ad96e2305eb79ef2dcd980522f64141922b5044cdee18ccecf5f3d92c3b76",
    },
    {
        "case_id": "nan-B",
        "criteria_version": CRITERIA_VERSION,
        "tool_digest": TOOL_DIGEST,
        "expected_verdict": "fail",
        "expected_reason_code": "UNIT_MISMATCH",
        "payload": {"id": "nan-B", "field": "timeout", "value": 30, "unit": "ms"},
        "payload_sha256": "a425034a00ebcd53135f1dbd4fd9c00518e979b55feab33e0bb255e10c014b6f",
    },
    {
        "case_id": "nan-C",
        "criteria_version": CRITERIA_VERSION,
        "tool_digest": TOOL_DIGEST,
        "expected_verdict": "unknown",
        "expected_reason_code": "UNIT_MISSING",
        "payload": {"id": "nan-C", "field": "timeout", "value": 30},
        "payload_sha256": "957879b279025bb617203d5f3d1adc01b33806a6441608c3e7e42e9272922da3",
    },
]


def payload_sha256(payload: dict) -> str:
    """payload-cjson-utf8-nolf-v1: sorted keys, compact separators, UTF-8, no newline."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def judge(payload: dict) -> tuple[str, str | None]:
    """Judge one row; returns (verdict, reason_code). verdict in {pass, fail, unknown}."""
    field = payload.get("field")
    if field not in ALLOWED_UNITS:
        # field outside the registered whitelist: not red, not green
        return "unknown", "UNKNOWN_FIELD"
    allowed = ALLOWED_UNITS[field]
    unit = payload.get("unit")
    if unit is None or unit == "":
        # missing unit: neither red nor green -> UNKNOWN, out of the denominator
        return "unknown", "UNIT_MISSING"
    if unit not in allowed:
        # same value domain, different unit: must not compare magnitudes
        return "fail", "UNIT_MISMATCH"
    return "pass", None


def selftest() -> int:
    checks = 0
    failures: list[str] = []

    for row in CASES:
        cid = row["case_id"]
        checks += 1
        if row["criteria_version"] != CRITERIA_VERSION:
            failures.append(f"{cid}: criteria_version mismatch")
        if row["tool_digest"] != TOOL_DIGEST:
            failures.append(f"{cid}: tool_digest mismatch")
        checks += 1
        digest = payload_sha256(row["payload"])
        if digest != row["payload_sha256"]:
            failures.append(f"{cid}: payload_sha256 mismatch (got {digest[:12]}...)")

    for row in CASES:
        cid = row["case_id"]
        checks += 1
        verdict, code = judge(row["payload"])
        if verdict != row["expected_verdict"]:
            failures.append(f"{cid}: verdict {verdict} != {row['expected_verdict']}")
        if code != row["expected_reason_code"]:
            failures.append(f"{cid}: reason {code!r} != {row['expected_reason_code']!r}")

    # UNKNOWN rows must NOT enter the success-rate denominator
    denom = [r for r in CASES if r["expected_verdict"] in ("pass", "fail")]
    passed = [r for r in denom if judge(r["payload"])[0] == "pass"]
    checks += 1
    if len(denom) != 2 or len(passed) != 1:
        failures.append(f"denominator: expected 2 judged rows / 1 pass, got {len(denom)}/{len(passed)}")

    # all rows pin the same criteria_version + tool_digest
    checks += 1
    if len({(r["criteria_version"], r["tool_digest"]) for r in CASES}) != 1:
        failures.append("criteria_version/tool_digest not pinned to a single pair")

    print(
        "unit v0_1: %d rows | judged=%d (pass=%d fail=%d) unknown=%d (excluded from denominator)"
        % (len(CASES), len(denom), len(passed), len(denom) - len(passed), len(CASES) - len(denom))
    )
    print("payload_sha256: %d/%d canonical matches" % (
        len(CASES) - sum(1 for f in failures if "sha256 mismatch" in f), len(CASES)))
    if failures:
        for line in failures:
            print("FAIL:", line, file=sys.stderr)
        print(f"selftest: FAIL ({len(failures)} failures)", file=sys.stderr)
        return 1
    print("selftest: PASS (3 rows, 1 pass / 1 fail / 1 unknown; same criteria_version + tool_digest)")
    return 0


if __name__ == "__main__":
    raise SystemExit(selftest())
