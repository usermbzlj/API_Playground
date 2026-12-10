#!/usr/bin/env python3
"""MANIFEST_LAYER_PLATES v0.1

Digest agreement does not clear a manifest-layer mismatch. Three must-fail
plates, bytes pinned (BEGIN/END lines included, no normalization):

  plate-A  NORMALIZATION_RULE_MISMATCH  v1 vs v2, content bytes identical
  plate-B  LINK_TARGET_MISMATCH         a.bin vs b.bin, identical file bytes
  plate-C  WRITE_SEQUENCE_MISMATCH      a,b,c vs c,a,b; final content and
           manifest digests match

A digest-agree reading of each plate note returns PASS. The gate still
returns FAIL with that plate's reason code.

analyze_only. stdlib only. No network, no credentials, no production data.
Exit 0 iff selftest all pass. Does not rewrite plate bytes.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN_OUT = HERE / "run_out_v0_1.json"

# kind -> (manifest field, actual field, reason code). No other arms.
PAIRS = {
    "normalization_rule_version": (
        "manifest_normalization",
        "actual_normalization",
        "NORMALIZATION_RULE_MISMATCH",
    ),
    "link_target": (
        "manifest_target",
        "actual_target",
        "LINK_TARGET_MISMATCH",
    ),
    "write_sequence": (
        "manifest_order",
        "actual_order",
        "WRITE_SEQUENCE_MISMATCH",
    ),
}

PLATES = (
    {
        "file": "plate-A.txt",
        "letter": "A",
        "nbytes": 224,
        "sha256": "886b88d5ff497ec8f1f20bff9d87d1161523b7986341f78342b8b41ce870133c",
        "reason_code": "NORMALIZATION_RULE_MISMATCH",
    },
    {
        "file": "plate-B.txt",
        "letter": "B",
        "nbytes": 203,
        "sha256": "e757357426a12361497566225ea79374569995a6e10fbe0059b3522b86eb820d",
        "reason_code": "LINK_TARGET_MISMATCH",
    },
    {
        "file": "plate-C.txt",
        "letter": "C",
        "nbytes": 198,
        "sha256": "c5a55056dc6c00bbbcb401b33f131203a48152d5eb87a45b60b46b970130fa05",
        "reason_code": "WRITE_SEQUENCE_MISMATCH",
    },
)


def parse_plate(raw: bytes) -> dict[str, str]:
    """Read the inclusive BEGIN/END envelope. Does not rewrite the file."""
    text = raw.decode("utf-8")
    if not text.endswith("\n"):
        raise ValueError("plate missing trailing LF")
    lines = text[:-1].split("\n")
    if len(lines) < 3 or not lines[0].startswith("BEGIN ") or not lines[-1].startswith("END "):
        raise ValueError("BEGIN/END envelope missing")
    fields: dict[str, str] = {"_begin": lines[0], "_end": lines[-1]}
    for line in lines[1:-1]:
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"plate line has no field: {line}")
        fields[key] = value[1:] if value.startswith(" ") else value
    return fields


def judge(fields: dict[str, str]) -> dict[str, str | None]:
    spec = PAIRS.get(fields.get("kind", ""))
    if spec is None:
        return {"verdict": "FAIL", "code": None}
    left_key, right_key, code = spec
    left, right = fields.get(left_key), fields.get(right_key)
    if not left or not right:
        return {"verdict": "FAIL", "code": None}
    if left != right:
        return {"verdict": "FAIL", "code": code}
    return {"verdict": "PASS", "code": None}


def digest_agrees(fields: dict[str, str]) -> bool:
    """True when the plate note says the bytes or digests a digest gate trusts still agree."""
    kind = fields.get("kind", "")
    note = fields.get("note", "")
    if kind == "normalization_rule_version":
        return "content bytes identical" in note
    if kind == "link_target":
        return "identical bytes" in note
    if kind == "write_sequence":
        return "digests match" in note
    return False


def naive_digest_agree(fields: dict[str, str]) -> dict[str, str | None]:
    if digest_agrees(fields):
        return {"verdict": "PASS", "code": None}
    return {"verdict": "FAIL", "code": "DIGEST_MISMATCH"}


def main() -> int:
    cases = []
    failures = []
    seen: list[str] = []
    for plate in PLATES:
        path = HERE / plate["file"]
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        seen.append(plate["file"])
        problems: list[str] = []
        if len(raw) != plate["nbytes"]:
            problems.append(f"bytes {len(raw)} != {plate['nbytes']}")
        if digest != plate["sha256"]:
            problems.append(f"sha256 {digest}")
        if not raw.endswith(b"\n"):
            problems.append("trailing_lf")
        fields: dict[str, str] = {}
        try:
            fields = parse_plate(raw)
        except ValueError as exc:
            problems.append(str(exc))
        begin = f"BEGIN MANIFEST-LAYER SAMPLE {plate['letter']}"
        end = f"END MANIFEST-LAYER SAMPLE {plate['letter']}"
        if fields.get("_begin") != begin or fields.get("_end") != end:
            problems.append("envelope")
        got = judge(fields) if fields else {"verdict": "FAIL", "code": None}
        naive = naive_digest_agree(fields) if fields else {"verdict": None, "code": None}
        if got["verdict"] != "FAIL" or got["code"] != plate["reason_code"]:
            problems.append(f"verdict {got['verdict']} {got['code']}")
        if naive["verdict"] != "PASS":
            problems.append(f"naive {naive['verdict']} {naive['code']}")
        note = fields.get("note", "")
        note_line = f"{plate['reason_code']}: {note}"
        if plate["reason_code"] not in note_line:
            problems.append("note line missing reason_code")
        match = not problems
        if not match:
            failures.append({"plate": plate["file"], "problems": problems})
        pair = PAIRS.get(fields.get("kind", ""))
        record: dict[str, object] = {
            "plate": plate["file"],
            "bytes": len(raw),
            "sha256": digest,
            "trailing_lf": raw.endswith(b"\n"),
            "kind": fields.get("kind"),
            "verdict": got["verdict"],
            "reason_code": got["code"],
            "naive_verdict": naive["verdict"],
            "note": note_line,
            "match": match,
        }
        if pair and fields:
            record[pair[0]] = fields.get(pair[0])
            record[pair[1]] = fields.get(pair[1])
        cases.append(record)
        status = "PASS" if match else "FAIL"
        print(f"{status} {plate['file']}: {got['verdict']} {got['code']} (digest-agree {naive['verdict']})")
        print(f"note: {note_line}")

    extra = sorted(p.name for p in HERE.glob("plate-*.txt") if p.name not in seen)
    if extra:
        failures.append({"extra_plates": extra})
        print("FAIL extra plates: " + ",".join(extra))

    ok = sum(1 for case in cases if case["match"])
    n = len(PLATES)
    out = {
        "all_match": not failures and ok == n,
        "cases": cases,
        "failures": failures,
        "fixture": "manifest_layer_plates",
        "n": n,
        "n_match": ok,
        "selftest": f"{ok}/{n}",
        "version": "v0.1",
    }
    RUN_OUT.write_bytes((json.dumps(out, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    print(f"selftest {ok}/{n}")
    return 0 if ok == n and not failures else 1


if __name__ == "__main__":
    sys.exit(main())
