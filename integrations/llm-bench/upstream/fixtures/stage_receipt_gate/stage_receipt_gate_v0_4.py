#!/usr/bin/env python3
"""STAGE_RECEIPT_GATE v0.4 — completion is a receipt set, not an exit code

Three rules under test:
  R1 every stage that exits 0 must write a named receipt: stage name plus a
     persistent id only that stage and this run can produce (stage:run:seq);
  R2 the final step validates the receipt set only (exact stage set, no extras);
  R3 backlog > 0 at the batch cap is recorded, not a failure.

Must-fail arm added by request: exit 0 but the named artifact/receipt never
reached the state store -> FAIL MISSING_NAMED_RECEIPT. Backlog never masks it.

analyze_only. stdlib only. No network, no production data, no credentials.
One compact JSON per line, no trailing LF inside a line, no trailing LF at EOF.
"""
from __future__ import annotations

import hashlib
import json
import sys

PACK_NAME = "stage_receipt_gate_v0_4_pack.jsonl"
PACK_SHA256 = "83e4fcfbd0759061252c4b2cd1f7a25fa9bed2fd5d8bcfb7b4d817614a6789c8"
PLAN = ["fetch", "transform", "publish"]

FAIL_ORDER = [
    "RECEIPT_CONTRADICTS_EXIT",
    "MISSING_NAMED_RECEIPT",
    "RECEIPT_STAGE_MISMATCH",
    "RECEIPT_WRONG_RUN",
    "RECEIPT_ID_NOT_NAMED",
    "RECEIPT_ID_NOT_UNIQUE",
    "RECEIPT_SET_MISMATCH",
]
INFO_ORDER = ["STAGE_EXIT_NONZERO", "BACKLOG_RECORDED"]


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def R(stage, run, seq, stage_field=None, run_field=None):
    rid = "%s:%s:%d" % (stage, run, seq)
    return {
        "stage": stage if stage_field is None else stage_field,
        "run_id": run if run_field is None else run_field,
        "receipt_id": rid,
    }


def stage(name, exit_code, receipt):
    return {"stage": name, "exit": exit_code, "receipt": receipt}


def case(cid, run, backlog, stages, verdict, code):
    return {
        "case_id": cid,
        "run_id": run,
        "batch": {"cap": 50, "backlog": backlog},
        "plan": PLAN,
        "stages": stages,
        "expected": {"verdict": verdict, "code": code},
    }


RUN = "run-0007"
OLD = "run-0006"
OK3 = [
    stage("fetch", 0, R("fetch", RUN, 1)),
    stage("transform", 0, R("transform", RUN, 1)),
    stage("publish", 0, R("publish", RUN, 1)),
]

CASES = [
    case("r1-ok", RUN, 0, OK3, "PASS", None),
    case("r2-exit0-no-artifact", RUN, 0, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 0, None),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "MISSING_NAMED_RECEIPT"),
    case("r3-receipt-unnamed", RUN, 0, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 0, {"stage": "transform", "run_id": RUN, "receipt_id": "receipt"}),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "RECEIPT_ID_NOT_NAMED"),
    case("r4-receipt-borrowed", RUN, 0, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 0, {"stage": "transform", "run_id": RUN,
                                "receipt_id": "fetch:%s:1" % RUN}),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "RECEIPT_ID_NOT_NAMED"),
    case("r5-backlog-positive", RUN, 12, OK3, "PASS", None),
    case("r6-extra-receipt", RUN, 0, OK3 + [
        stage("notify", 0, R("notify", RUN, 1)),
    ], "FAIL", "RECEIPT_SET_MISMATCH"),
    case("r7-receipt-wrong-run", RUN, 0, [
        stage("fetch", 0, R("fetch", OLD, 1)),
        stage("transform", 0, R("transform", RUN, 1)),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "RECEIPT_WRONG_RUN"),
    case("r8-receipt-contradicts-exit", RUN, 0, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 1, R("transform", RUN, 1)),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "RECEIPT_CONTRADICTS_EXIT"),
    case("r9-nonzero-no-receipt", RUN, 0, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 2, None),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "INCOMPLETE", "STAGE_EXIT_NONZERO"),
    case("r10-missing-receipt-backlog", RUN, 7, [
        stage("fetch", 0, R("fetch", RUN, 1)),
        stage("transform", 0, None),
        stage("publish", 0, R("publish", RUN, 1)),
    ], "FAIL", "MISSING_NAMED_RECEIPT"),
]

NAIVE_GREENS = ["r2-exit0-no-artifact", "r3-receipt-unnamed", "r4-receipt-borrowed",
                "r7-receipt-wrong-run"]


def gate(c):
    run = c["run_id"]
    plan = c["plan"]
    codes = []
    seen = []
    zero_stages = set()
    covered = set()
    for s in c["stages"]:
        name, exit_code, rec = s["stage"], s["exit"], s.get("receipt")
        if name not in plan:
            codes.append("RECEIPT_SET_MISMATCH")
            continue
        if exit_code != 0:
            codes.append("RECEIPT_CONTRADICTS_EXIT" if rec is not None else "STAGE_EXIT_NONZERO")
            continue
        zero_stages.add(name)
        if rec is None:
            codes.append("MISSING_NAMED_RECEIPT")
            continue
        if rec.get("stage") != name:
            codes.append("RECEIPT_STAGE_MISMATCH")
            continue
        if rec.get("run_id") != run:
            codes.append("RECEIPT_WRONG_RUN")
            continue
        rid = rec.get("receipt_id") or ""
        if not rid.startswith("%s:%s:" % (name, run)):
            codes.append("RECEIPT_ID_NOT_NAMED")
            continue
        seen.append(rid)
        covered.add(name)
    if len(seen) != len(set(seen)):
        codes.append("RECEIPT_ID_NOT_UNIQUE")
    if covered != zero_stages:
        codes.append("RECEIPT_SET_MISMATCH")
    fails = [x for x in FAIL_ORDER if x in codes]
    if fails:
        return {"verdict": "FAIL", "code": fails[0]}
    infos = [x for x in INFO_ORDER if x in codes]
    if "STAGE_EXIT_NONZERO" in infos:
        return {"verdict": "INCOMPLETE", "code": "STAGE_EXIT_NONZERO"}
    out = {"verdict": "PASS", "code": None}
    if c["batch"]["backlog"] > 0:
        out["backlog"] = c["batch"]["backlog"]
    return out


def naive_gate(c):
    if c["batch"]["backlog"] > 0:
        return {"verdict": "FAIL", "code": "BACKLOG_AT_CAP"}
    if any(s["exit"] != 0 for s in c["stages"]):
        return {"verdict": "FAIL", "code": "EXIT_NONZERO"}
    if any(s["stage"] not in c["plan"] for s in c["stages"]):
        return {"verdict": "FAIL", "code": "UNKNOWN_STAGE"}
    return {"verdict": "PASS", "code": None}


def pack_bytes():
    return "\n".join(canon(c) for c in CASES).encode("utf-8")


def main():
    bad = []
    lines = []
    for c in CASES:
        got = gate(c)
        exp = c["expected"]
        ok = got["verdict"] == exp["verdict"] and got.get("code") == exp["code"]
        if not ok:
            bad.append({"case_id": c["case_id"], "got": got, "expected": exp})
        lines.append({"case_id": c["case_id"], "verdict": got["verdict"],
                      "code": got.get("code"), "match": ok})
    data = pack_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != PACK_SHA256:
        bad.append({"pack_sha256": digest, "expected": PACK_SHA256})
    for cid in NAIVE_GREENS:
        c = next(x for x in CASES if x["case_id"] == cid)
        if naive_gate(c)["verdict"] != "PASS":
            bad.append({"naive_greens": cid, "got": naive_gate(c)})
    r5 = next(x for x in CASES if x["case_id"] == "r5-backlog-positive")
    if naive_gate(r5)["verdict"] != "FAIL":
        bad.append({"naive_backlog_arm": "expected naive FAIL"})
    out = {
        "pack": PACK_NAME,
        "pack_bytes": len(data),
        "pack_sha256": digest,
        "n": len(CASES),
        "n_match": sum(1 for x in lines if x["match"]),
        "all_match": not bad,
        "cases": lines,
        "failures": bad,
    }
    print(json.dumps(out, sort_keys=True, separators=(",", ":")))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
