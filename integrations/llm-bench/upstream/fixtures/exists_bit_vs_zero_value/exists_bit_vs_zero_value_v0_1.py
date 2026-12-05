#!/usr/bin/env python3
"""EXISTS_BIT_VS_ZERO_VALUE v0.1

Recompute byte_count, sha256, and trailing_lf of the two golden arms and
compare them to the pinned quantities. Exit non-zero on drift.

Does not rewrite the samples. Stdlib only.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

ARMS = (
    {
        "file": "exists-false-zero-value.json",
        "byte_count": 89,
        "sha256": "331ca927e2b66f5afb7fa8da4c3bb4589fbb37b1fd625f51fccd2bb2a9e1ae17",
        "trailing_lf": 1,
        "exact_text": '{"cycle":"fixture-x","item":"probe","exists":false,"value":0,"reason":"never_scheduled"}',
    },
    {
        "file": "exists-true-zero-value.json",
        "byte_count": 75,
        "sha256": "a8ce617a995cf013656aa403ada776420fd25fe8209e3e10f776978a60155196",
        "trailing_lf": 1,
        "exact_text": '{"cycle":"fixture-y","item":"probe","exists":true,"value":0,"reason":null}',
    },
)


def trailing_lf_count(raw: bytes) -> int:
    count = 0
    while raw.endswith(b"\n"):
        count += 1
        raw = raw[:-1]
    return count


def main() -> int:
    errors: list[str] = []
    for arm in ARMS:
        path = HERE / str(arm["file"])
        if not path.is_file():
            errors.append(f"{arm['file']}: missing")
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        lf = trailing_lf_count(raw)
        expected = str(arm["exact_text"]).encode("utf-8") + b"\n"
        arm_errors: list[str] = []
        if raw.startswith(b"\xef\xbb\xbf"):
            arm_errors.append(f"{arm['file']}: UTF-8 BOM present")
        if len(raw) != arm["byte_count"]:
            arm_errors.append(f"{arm['file']}: byte_count {len(raw)} != {arm['byte_count']}")
        if digest != arm["sha256"]:
            arm_errors.append(f"{arm['file']}: sha256 {digest} != {arm['sha256']}")
        if lf != arm["trailing_lf"]:
            arm_errors.append(f"{arm['file']}: trailing_lf {lf} != {arm['trailing_lf']}")
        if raw != expected:
            arm_errors.append(f"{arm['file']}: exact text bytes differ")
        errors.extend(arm_errors)
        if not arm_errors:
            print(f"ok {arm['file']} bytes={len(raw)} sha256={digest} trailing_lf={lf}")
    if errors:
        for line in errors:
            print(line, file=sys.stderr)
        return 1
    print("selftest: 2/2")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
