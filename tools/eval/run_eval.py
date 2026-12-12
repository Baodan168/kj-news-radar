#!/usr/bin/env python3
"""golden set 回归评测 — 打分/精选准入规则的防退化基线。

用途：每次改 cross_relevance.py 的关键词/权重或精选准入规则后跑一遍，
确认线上误判过的条目不会复现、正常信号不会被误杀。

用法：
    python tools/eval/run_eval.py            # 摘要
    python tools/eval/run_eval.py --verbose  # 逐条明细

退出码：0 = 全部符合预期；1 = 存在偏差（可直接挂 CI / pre-commit）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.cross_relevance import add_cross_relevance_fields, pick_verdict  # noqa: E402
from scripts.update_crossborder import BUILTIN_SOURCES  # noqa: E402

GOLDEN_PATH = Path(__file__).resolve().parent / "golden_set.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="golden set 回归评测")
    parser.add_argument("--verbose", action="store_true", help="逐条打印明细")
    parser.add_argument("--json", action="store_true", help="输出机器可读结果")
    args = parser.parse_args()

    data = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    cases = data.get("cases", [])
    community_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "community"}
    official_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "official"}

    failures: list[dict[str, object]] = []
    results: list[dict[str, object]] = []

    for case in cases:
        record = {
            "title": case["title"],
            "site_id": case["site_id"],
            "site_name": case.get("site_name", ""),
            "source": case.get("source", ""),
            "url": f"https://example.com/{case['id']}",
        }
        scored = add_cross_relevance_fields(record)
        eligible, threshold, reason = pick_verdict(scored, community_site_ids, official_site_ids)
        actual = "pick" if eligible else "reject"
        ok = actual == case["expect"]
        row = {
            "id": case["id"],
            "expect": case["expect"],
            "actual": actual,
            "score": scored["cross_score"],
            "threshold": threshold,
            "reason": reason,
            "label": scored["cross_label"],
            "why": scored["cross_why"],
            "ok": ok,
        }
        results.append(row)
        if not ok:
            failures.append(row)

    passed = len(cases) - len(failures)

    if args.json:
        print(json.dumps({"total": len(cases), "passed": passed, "failures": failures},
                         ensure_ascii=False, indent=2))
        return 0 if not failures else 1

    if args.verbose:
        for row in results:
            flag = "PASS" if row["ok"] else "FAIL"
            print(f"[{flag}] {row['id']:<32} expect={row['expect']:<6} "
                  f"actual={row['actual']:<6} score={row['score']:.2f} "
                  f"thr={row['threshold']:.2f} ({row['reason']})")
            print(f"        why: {row['why']}")

    if failures:
        print(f"\n✗ {len(failures)}/{len(cases)} 条不符合预期:")
        for row in failures:
            print(f"  - {row['id']}: 期望 {row['expect']}，实际 {row['actual']} "
                  f"(score={row['score']:.2f}, thr={row['threshold']:.2f}, {row['reason']})")
        return 1

    print(f"✓ golden set 全通过: {passed}/{len(cases)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
