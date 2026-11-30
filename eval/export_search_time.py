"""사람이 잰 탐색 시간 기록(CSV) → data/eval/eval_runs.json 의 탐색 시간 행. LLM·DB 호출 없음.

방식별 중간값을 내어 대시보드가 읽는 모양(meta.search_time — 분 단위 before_min · after_min · by_intent)으로 넣는다.
행은 과제를 잰 부서마다 하나씩 만든다(값은 전체 합산). 다시 돌리면 같은 데이터셋의 앞 행을 바꿔 넣는다. 운영 DB 는 배포 때 이 파일을 받는다.

실행: python eval/export_search_time.py --records <기록 폴더 또는 CSV ...> [--verdicts <판정.csv>] [--task-author <이름>]
      [--measured-at 2026-11-29T23:00:00+09:00] [--out data/eval/eval_runs.json] [--dry-run]
판정 파일은 "이름,과제,정답[,방식]"(정답은 O / X)이고 없으면 정답 수를 적지 않는다. 한 사람이 같은 과제를 두 방식으로 쟀으면 방식 칸으로 가른다.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "data" / "eval" / "search_time_tasks_v1.json"
DEFAULT_OUT = ROOT / "data" / "eval" / "eval_runs.json"
DIRECT, SERVICE = "직접 찾기", "서비스"
KINDS = ("policy", "troubleshoot", "both")
CAP = 600   # 10분 넘김은 600초로 적는다
MIN_EACH = 5   # 방식마다 이보다 적으면 대표값으로 쓰지 않는다


def read_records(paths: list[Path]) -> list[dict]:
    """기록 CSV 를 읽어 시간이 적힌 줄만 돌려준다. 칸은 머리글 이름으로 찾는다(뒤에 붙은 설명은 무시)."""
    files = [f for p in paths for f in (sorted(p.glob("*.csv")) if p.is_dir() else [p])]
    out = []
    for f in files:
        rows = list(csv.reader(io.StringIO(f.read_text(encoding="utf-8-sig"))))
        if not rows:
            continue
        col = {name: next((i for i, h in enumerate(rows[0]) if h.strip().startswith(name)), None)
               for name in ("이름", "과제", "방식", "걸린 시간", "끝낸 사유")}
        if None in col.values():
            raise SystemExit(f"{f.name}: 기록 파일의 머리글이 다릅니다 — {rows[0]}")
        for r in rows[1:]:
            sec = r[col["걸린 시간"]].strip() if len(r) > col["걸린 시간"] else ""
            if not sec:
                continue
            mode, sec = r[col["방식"]].strip(), float(sec)
            if mode not in (DIRECT, SERVICE) or not 0 < sec <= CAP:
                raise SystemExit(f"{f.name} 과제 {r[col['과제']]}: 방식 또는 시간이 이상합니다 — {mode!r} {sec}")
            out.append({"name": r[col["이름"]].strip(), "task": int(r[col["과제"]]), "mode": mode, "sec": sec, "why": r[col["끝낸 사유"]].strip()})
    return out


def read_verdicts(path: Path | None) -> dict[tuple[str, int, str], bool]:
    """(이름, 과제, 방식) → 정답 여부. 방식 칸이 비었으면 그 사람의 두 방식 모두에 건다."""
    if not path:
        return {}
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    out = {}
    for r in rows[1:]:
        if len(r) >= 3 and r[1].strip():
            ok = r[2].strip().upper() in ("O", "TRUE", "1", "정답")
            for mode in ([r[3].strip()] if len(r) > 3 and r[3].strip() else [DIRECT, SERVICE]):
                out[(r[0].strip(), int(r[1]), mode)] = ok
    return out


def _median(recs: list[dict], mode: str) -> float | None:
    v = [r["sec"] for r in recs if r["mode"] == mode]
    return statistics.median(v) if v else None


def _pair(recs: list[dict]) -> dict | None:
    """직접 찾기 · 서비스의 중간값. 한쪽이 비면 None."""
    b, a = _median(recs, DIRECT), _median(recs, SERVICE)
    if b is None or a is None:
        return None
    return {"before_min": round(b / 60, 1), "after_min": round(a / 60, 1), "before_sec": round(b, 1), "after_sec": round(a, 1),
            "reduction_pct": round((1 - a / b) * 100, 1),
            "n_before": sum(r["mode"] == DIRECT for r in recs), "n_after": sum(r["mode"] == SERVICE for r in recs)}


def summarize(recs: list[dict], kinds: dict[int, str], verdicts: dict, task_author: str | None = None) -> dict:
    """대시보드가 읽는 search_time 값과 함께 적어 둘 집계."""
    for r in recs:
        if r["task"] not in kinds:
            raise SystemExit(f"과제 파일에 없는 과제 번호: {r['task']}")
    total = _pair(recs)
    if not total or min(total["n_before"], total["n_after"]) < MIN_EACH:
        raise SystemExit(f"잰 값이 모자랍니다(방식마다 {MIN_EACH}건 이상) — 직접 찾기 {sum(r['mode'] == DIRECT for r in recs)} · 서비스 {sum(r['mode'] == SERVICE for r in recs)}")
    by_intent = [{"intent": k, **p} for k in KINDS if (p := _pair([r for r in recs if kinds[r["task"]] == k]))]
    search_time = {**total, "by_intent": by_intent, "unit": "min", "stat": "median"}
    extra = {"measurers": len({r["name"] for r in recs}), "tasks": len({r["task"] for r in recs}),
             "ended": {m: {w: sum(r["mode"] == m and r["why"] == w for r in recs) for w in ("찾음", "못 찾음", "10분 넘김")} for m in (DIRECT, SERVICE)}}
    if verdicts:
        judged = {m: {"n": sum(r["mode"] == m and (r["name"], r["task"], m) in verdicts for r in recs),
                      "ok": sum(r["mode"] == m and verdicts.get((r["name"], r["task"], m), False) for r in recs)} for m in (DIRECT, SERVICE)}
        extra["correct"] = {m: c for m, c in judged.items() if c["n"]}   # 판정하지 않은 방식은 적지 않는다
    if task_author:
        rest = _pair([r for r in recs if r["name"] != task_author])
        extra["excluding_task_author"] = {"name": task_author, **rest} if rest else None
    return {"search_time": search_time, **extra}


METHOD = "같은 과제를 한 사람은 화면(규정 문서 · 업무로그)에서 직접 찾고 다른 사람은 서비스로 찾아 사람이 잰 시간"


def build_rows(summary: dict, workspace_ids: list[int], version: str, measured_at: str, source: str, method: str = METHOD) -> list[dict]:
    meta = {**summary, "source": source, "method": method}
    n = summary["search_time"]["n_before"] + summary["search_time"]["n_after"]
    return [{"workspace_id": ws, "dataset_version": version, "mode": None, "n_samples": n, "meta": meta, "run_at": measured_at} for ws in workspace_ids]


def merge(existing: list[dict], rows: list[dict]) -> list[dict]:
    """같은 데이터셋의 앞 탐색 시간 행을 빼고 새 행을 붙인다."""
    version = rows[0]["dataset_version"]
    return [r for r in existing if not (r.get("dataset_version") == version and "search_time" in (r.get("meta") or {}))] + rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--records", nargs="+", type=Path, required=True)
    ap.add_argument("--verdicts", type=Path)
    ap.add_argument("--task-author", help="과제를 만든 사람 — 이 사람의 값을 뺀 결과를 함께 적는다")
    ap.add_argument("--measured-at", default=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    ap.add_argument("--source", default="사람이 잰 탐색 시간 실측")
    ap.add_argument("--method", default=METHOD, help="잰 방법 한 줄 — 누가 어떤 순서로 쟀는지")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tasks = json.loads(TASKS.read_text(encoding="utf-8"))
    kinds = {t["id"]: t["kind"] for t in tasks["tasks"]}
    summary = summarize(read_records(args.records), kinds, read_verdicts(args.verdicts), args.task_author)
    st = summary["search_time"]
    print(f"직접 찾기 {st['before_sec']}초({st['n_before']}건) → 서비스 {st['after_sec']}초({st['n_after']}건) · 단축 {st['reduction_pct']}%")
    for b in st["by_intent"]:
        print(f"  {b['intent']}: {b['before_sec']}초({b['n_before']}) → {b['after_sec']}초({b['n_after']}) · {b['reduction_pct']}%")
    for k in ("ended", "correct", "excluding_task_author"):
        if k in summary:
            print(f"  {k}: {json.dumps(summary[k], ensure_ascii=False)}")
    rows = build_rows(summary, sorted({t["workspace_id"] for t in tasks["tasks"]}), tasks["version"], args.measured_at, args.source, args.method)
    if args.dry_run:
        print("미리 보기 — 파일은 그대로 둔다")
        return 0
    merged = merge(json.loads(args.out.read_text(encoding="utf-8")) if args.out.exists() else [], rows)
    args.out.write_text(json.dumps(merged, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{args.out.name}: 탐색 시간 {len(rows)}행 — 커밋하면 서버도 이 값을 받는다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
