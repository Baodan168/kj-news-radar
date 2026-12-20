#!/usr/bin/env python3
"""golden set 回归评测 — 打分/精选准入规则的防退化基线。

用途：每次改 cross_relevance.py 的关键词/权重或精选准入规则后跑一遍，
确认线上误判过的条目不会复现、正常信号不会被误杀。

借鉴 AIHOT eval-selection 的校准口径（v4）：
- 完整准确率：打分环节失败（抛异常、返回不完整）也算错，计入分母，
  不让失败样本从指标里"隐藏"掉；有效输出准确率只看成功判定的样本
- 门槛扫描：把亚马逊线阈值 0.40→0.85 每 0.05 扫一遍（非亚马逊线保持
  +0.15 间距），输出每个门槛下的准确率——调门槛不再拍脑袋

用法：
    python tools/eval/run_eval.py            # 摘要 + 门槛扫描
    python tools/eval/run_eval.py --verbose  # 逐条明细
    python tools/eval/run_eval.py --no-sweep # 只跑基线回归（快）

退出码：0 = 全部符合预期；1 = 存在偏差（可直接挂 CI / pre-commit）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import scripts.cross_relevance as cross_relevance_mod  # noqa: E402
from scripts.cross_relevance import add_cross_relevance_fields, pick_verdict  # noqa: E402
from scripts.update_crossborder import BUILTIN_SOURCES  # noqa: E402

GOLDEN_PATH = Path(__file__).resolve().parent / "golden_set.json"

# 门槛扫描范围：亚马逊线从 0.40 到 0.85 步长 0.05，
# 非亚马逊线保持现行 +0.15 间距（0.60/0.75 的基线关系）
SWEEP_AMAZON_START = 0.40
SWEEP_AMAZON_STOP = 0.85
SWEEP_STEP = 0.05
SWEEP_OTHER_GAP = 0.15


def _score_case(case: dict) -> dict:
    """打分单条 golden 样本，失败时返回带 error 的结果（不中断评测）。"""
    record = {
        "title": case["title"],
        "site_id": case["site_id"],
        "site_name": case.get("site_name", ""),
        "source": case.get("source", ""),
        "url": f"https://example.com/{case['id']}",
    }
    try:
        scored = add_cross_relevance_fields(record)
        if "cross_score" not in scored:
            raise ValueError("add_cross_relevance_fields 未产出 cross_score")
        return {"ok": True, "scored": scored, "error": None}
    except Exception as e:  # 打分失败也算错，计入完整准确率分母
        return {"ok": False, "scored": None, "error": str(e)[:120]}


def _verdict_at(scored: dict, community_ids: set[str], official_ids: set[str],
                amazon_thr: float, other_thr: float) -> bool:
    """在指定门槛下重放 pick_verdict（其余判定门不变）。"""
    am = cross_relevance_mod.PICK_THRESHOLD_AMAZON
    ot = cross_relevance_mod.PICK_THRESHOLD_OTHER
    cross_relevance_mod.PICK_THRESHOLD_AMAZON = amazon_thr
    cross_relevance_mod.PICK_THRESHOLD_OTHER = other_thr
    try:
        eligible, _thr, _reason = pick_verdict(scored, community_ids, official_ids)
    finally:
        cross_relevance_mod.PICK_THRESHOLD_AMAZON = am
        cross_relevance_mod.PICK_THRESHOLD_OTHER = ot
    return eligible


def main() -> int:
    parser = argparse.ArgumentParser(description="golden set 回归评测")
    parser.add_argument("--verbose", action="store_true", help="逐条打印明细")
    parser.add_argument("--json", action="store_true", help="输出机器可读结果")
    parser.add_argument("--no-sweep", action="store_true", help="跳过门槛扫描")
    args = parser.parse_args()

    data = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    cases = data.get("cases", [])
    community_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "community"}
    official_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "official"}

    failures: list[dict[str, object]] = []
    results: list[dict[str, object]] = []
    scored_cache: list[dict] = []

    for case in cases:
        sc = _score_case(case)
        scored_cache.append({"case": case, **sc})
        if not sc["ok"]:
            # 打分失败 = 完整准确率口径下的错例（有效输出口径不计入）
            results.append({
                "id": case["id"], "expect": case["expect"], "actual": "error",
                "score": None, "threshold": None, "reason": sc["error"],
                "label": None, "why": None, "ok": False,
            })
            failures.append(results[-1])
            continue
        scored = sc["scored"]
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

    # ---- 指标（借鉴 AIHOT：有效输出 vs 完整口径） ----
    n_total = len(cases)
    n_error = sum(1 for sc in scored_cache if not sc["ok"])
    n_effective = n_total - n_error
    n_correct_effective = sum(1 for row in results if row["ok"] and row["actual"] != "error")
    effective_accuracy = n_correct_effective / n_effective if n_effective else 0.0
    complete_accuracy = n_correct_effective / n_total if n_total else 0.0
    coverage = n_effective / n_total if n_total else 0.0

    # ---- 门槛扫描 ----
    sweep: list[dict[str, object]] = []
    if not args.no_sweep and n_effective:
        t = SWEEP_AMAZON_START
        while t <= SWEEP_AMAZON_STOP + 1e-9:
            ok_count = 0
            picks = 0
            for entry in scored_cache:
                if not entry["ok"]:
                    continue  # 打分失败的样本任何门槛都过不了，不计入扫描
                eligible = _verdict_at(entry["scored"], community_site_ids,
                                       official_site_ids, t, t + SWEEP_OTHER_GAP)
                ok_count += 1 if (("pick" if eligible else "reject") == entry["case"]["expect"]) else 0
                picks += 1 if eligible else 0
            sweep.append({
                "amazon_threshold": round(t, 2),
                "other_threshold": round(t + SWEEP_OTHER_GAP, 2),
                "accuracy": round(ok_count / n_effective, 4),
                "picks": picks,
                "is_baseline": abs(t - cross_relevance_mod.PICK_THRESHOLD_AMAZON) < 1e-9,
            })
            t = round(t + SWEEP_STEP, 2)

    if args.json:
        print(json.dumps({
            "total": n_total,
            "passed": n_total - len(failures),
            "coverage": round(coverage, 4),
            "effective_accuracy": round(effective_accuracy, 4),
            "complete_accuracy": round(complete_accuracy, 4),
            "scoring_errors": n_error,
            "failures": failures,
            "threshold_sweep": sweep,
        }, ensure_ascii=False, indent=2))
        return 0 if not failures else 1

    print(f"golden set: {n_total - len(failures)}/{n_total} 通过 | "
          f"覆盖率 {coverage:.0%} | 有效输出准确率 {effective_accuracy:.0%} | "
          f"完整准确率 {complete_accuracy:.0%}"
          + (f"（{n_error} 条打分失败计入分母）" if n_error else ""))

    if sweep:
        print("\n门槛扫描（亚马逊线门槛 / 非亚马逊线=+0.15）:")
        for pt in sweep:
            mark = " ←现行" if pt["is_baseline"] else ""
            print(f"  {pt['amazon_threshold']:.2f}/{pt['other_threshold']:.2f}  "
                  f"准确率 {pt['accuracy']:.0%}  精选 {pt['picks']} 条{mark}")

    if args.verbose:
        for row in results:
            flag = "PASS" if row["ok"] else "FAIL"
            score_s = f"{row['score']:.2f}" if isinstance(row["score"], float) else "N/A"
            print(f"[{flag}] {row['id']:<32} expect={row['expect']:<6} "
                  f"actual={row['actual']:<6} score={score_s} "
                  f"thr={row['threshold']} ({row['reason']})")
            if row.get("why"):
                print(f"        why: {row['why']}")

    if failures:
        print(f"\n✗ {len(failures)}/{n_total} 条不符合预期:")
        for row in failures:
            if isinstance(row["score"], float):
                detail = f"score={row['score']:.2f}, thr={row['threshold']}, {row['reason']}"
            else:
                detail = f"打分失败: {row['reason']}"
            print(f"  - {row['id']}: 期望 {row['expect']}，实际 {row['actual']} ({detail})")
        return 1

    print("✓ golden set 全通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
