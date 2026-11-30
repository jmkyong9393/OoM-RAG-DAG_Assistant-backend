"""사람이 잰 탐색 시간 기록 → 평가 결과 파일의 탐색 시간 행 (eval/export_search_time.py). DB · LLM 없이 돈다."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
import export_search_time as st  # noqa: E402

HEAD = "이름,조,과제,부서,방식,질문,걸린 시간(초),끝낸 사유(찾음 / 못 찾음 / 10분 넘김),찾은 답(한 줄),근거(문서 이름과 조문, 또는 사례 제목),잰 날짜와 시각,메모"
KINDS = {1: "policy", 2: "policy", 3: "policy", 4: "policy", 5: "policy", 6: "policy", 7: "troubleshoot", 8: "troubleshoot", 9: "both", 10: "both"}


def record(tmp_path, name, direct_odd, secs, why=None):
    """한 사람의 기록 파일. direct_odd 면 홀수 과제를 직접 찾는다. secs 에 없는 과제는 빈 칸으로 둔다."""
    lines = [HEAD]
    for t in range(1, 11):
        mode = st.DIRECT if (t % 2 == 1) == direct_odd else st.SERVICE
        sec = secs.get(t, "")
        lines.append(f'{name},가,{t},부서,{mode},"쉼표, 든 질문",{sec},{(why or {}).get(t, "찾음") if sec != "" else ""},답,근거,11/29 14:20,')
    p = tmp_path / f"탐색시간_기록_{name}.csv"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return p


def test_summary_is_the_median_per_method_in_minutes(tmp_path):
    record(tmp_path, "갑", True, {t: 120 if t % 2 else 30 for t in range(1, 11)})     # 직접(홀수) 120초 · 서비스(짝수) 30초
    record(tmp_path, "을", False, {t: 24 if t % 2 else 180 for t in range(1, 11)}, why={2: "못 찾음", 4: "10분 넘김"})
    recs = st.read_records([tmp_path])
    assert len(recs) == 20
    out = st.summarize(recs, KINDS, {("갑", 1, st.DIRECT): True, ("갑", 2, st.SERVICE): False, ("을", 1, st.SERVICE): True}, task_author="을")
    s = out["search_time"]
    assert (s["before_sec"], s["after_sec"], s["n_before"], s["n_after"]) == (150, 27, 10, 10)     # 중간값: (120 · 180) · (24 · 30)
    assert (s["before_min"], s["after_min"], s["reduction_pct"]) == (2.5, 0.5, 82.0)
    assert [b["intent"] for b in s["by_intent"]] == ["policy", "troubleshoot", "both"] and s["by_intent"][0]["n_before"] == 6
    assert out["ended"][st.DIRECT] == {"찾음": 8, "못 찾음": 1, "10분 넘김": 1}
    assert out["correct"] == {st.DIRECT: {"n": 1, "ok": 1}, st.SERVICE: {"n": 2, "ok": 1}}
    assert out["excluding_task_author"]["before_sec"] == 120 and out["excluding_task_author"]["after_sec"] == 30
    assert out["measurers"] == 2 and out["tasks"] == 10


def test_blank_rows_are_skipped_and_too_few_values_stop(tmp_path):
    record(tmp_path, "갑", True, {1: 100, 2: 20, 3: 90})      # 직접 2 · 서비스 1 — 나머지는 아직 재지 않음
    recs = st.read_records([tmp_path])
    assert [(r["task"], r["mode"]) for r in recs] == [(1, st.DIRECT), (2, st.SERVICE), (3, st.DIRECT)]
    with pytest.raises(SystemExit, match="모자랍니다"):
        st.summarize(recs, KINDS, {})
    bad = tmp_path / "bad.csv"
    bad.write_text(HEAD + "\n갑,가,1,부서,서비스,q,700,찾음,,,,\n", encoding="utf-8-sig")
    with pytest.raises(SystemExit, match="이상합니다"):
        st.read_records([bad])


def test_rows_go_to_the_measured_departments_and_replace_the_previous_ones(tmp_path):
    record(tmp_path, "갑", True, {t: 120 if t % 2 else 30 for t in range(1, 11)})
    summary = st.summarize(st.read_records([tmp_path]), KINDS, {})
    rows = st.build_rows(summary, [1, 2, 3], "search_time v1", "2026-11-29T23:00:00+09:00", "실측")
    assert [r["workspace_id"] for r in rows] == [1, 2, 3] and all(r["n_samples"] == 10 and r["mode"] is None for r in rows)
    assert rows[0]["meta"]["search_time"]["before_min"] == 2.0 and "source" in rows[0]["meta"]
    old = [{"workspace_id": 1, "dataset_version": "evalset v1", "meta": {"mrr": 0.9}},
           {"workspace_id": 1, "dataset_version": "search_time v1", "meta": {"search_time": {"before_min": 9}}}]
    merged = st.merge(old, rows)
    assert len(merged) == 4 and merged[0]["meta"] == {"mrr": 0.9}
    assert json.loads(json.dumps(merged, ensure_ascii=False))[1]["meta"]["search_time"]["after_min"] == 0.5


def test_verdicts_can_be_split_by_method(tmp_path):
    """한 사람이 같은 과제를 두 방식으로 쟀으면 판정 파일의 방식 칸으로 가른다. 방식 칸이 없으면 두 방식 모두에 건다."""
    v = tmp_path / "v.csv"
    v.write_text("이름,과제,정답,방식\n갑,1,O,서비스\n갑,2,X,서비스\n을,3,O,\n", encoding="utf-8-sig")
    got = st.read_verdicts(v)
    assert got == {("갑", 1, st.SERVICE): True, ("갑", 2, st.SERVICE): False, ("을", 3, st.DIRECT): True, ("을", 3, st.SERVICE): True}
