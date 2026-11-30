"""사례와 규정의 연결: 체인이 따른 조문을 근거에 싣고, 조문에 연결된 사례를 후보에 더한다."""
import json

import pytest

from app.graph import pipeline
from app.llm import client as llm
from app.llm.schemas import ChainEvent, ChainNode
from app.retrieval import db
from tests.conftest import collect, requires_db

FLOOR = pipeline.CaseFloor(near=0.62, far=0.70, terms=2, sure=0.45)


def _chunk(cid, slug="ops", label="제9조 (커넥션 풀)"):
    return {"id": cid, "doc_id": 1, "slug": slug, "doc_title": "운영지침", "version": "1", "doc_type": "지침", "article_label": label, "page": None, "text": "본문"}


def _node(i, depth, refs, type_="fail", status="active"):
    return {"ref": f"N{i}", "id": i, "type": type_, "status": status, "title": f"t{i}", "resolution_summary": None, "depth": depth, "policy_refs": refs}


def _event(nodes, entry):
    return ChainEvent(entry_id=entry, edges=[], nodes=[ChainNode(ref=n["ref"], id=n["id"], type=n["type"], status=n["status"], title=n["title"], depth=n["depth"]) for n in nodes])


def test_article_keys_and_label_match():
    ps = [{"slug": "ops", "article_label": "제5조 (배포 후 관찰과 롤백)"}, {"slug": "ops", "article_label": "[별표 3] 서비스 운영 기준"},
          {"slug": "ops", "article_label": "제5조 (배포 후 관찰과 롤백)"}, {"slug": "faq", "article_label": "Q3. 인증번호가 안 와요"}]
    assert pipeline._article_keys(ps) == [("ops", "제5조"), ("ops", "별표 3"), ("faq", "Q3")], "FAQ 항목도 사례와 이어지는 조문이다"
    assert db.same_article("Q3. 인증번호가 안 와요", "Q3") and not db.same_article("Q30. 탈퇴", "Q3")
    assert db.same_article("제1조 (목적)", "제1조") and not db.same_article("제10조 (자원)", "제1조")
    assert db.same_article("[별표 2] 배포 전 점검표", "별표 2") and not db.same_article("[별표 21] x", "별표 2")


def test_link_policies_adds_evidence_and_marks_nodes(monkeypatch):
    chunks = {("ops", "제9조"): _chunk("ops-a9-1"), ("ops", "제5조"): _chunk("ops-a5-1", label="제5조 (롤백)"), ("ops", "제7조"): _chunk("ops-a7-1", label="제7조 (연동)")}
    monkeypatch.setattr(pipeline.db, "connect", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(pipeline.db, "policy_ref_chunks", lambda conn, ws, keys: {k: chunks[k] for k in keys if k in chunks})
    nodes = [_node(1, 0, [{"policy": "ops", "article": "제7조", "relation": "follows"}]),
             _node(2, 1, [{"policy": "ops", "article": "제9조", "relation": "follows", "note": "풀 20"}]),
             _node(3, 1, [{"policy": "ops", "article": "제5조", "relation": "exception", "note": "0.6% 인데 롤백"}], type_="success"),
             _node(4, 1, [{"relation": "gap", "topic": "합산 상한"}]),
             _node(5, 1, [{"policy": "ops", "article": "제99조", "relation": "follows"}]),
             _node(6, 1, [{"policy": "ops", "article": "제9조", "relation": "follows"}], status="deprecated")]
    # 규정 검색 결과가 이미 있을 때: 진입(2)·루트(1)·예외(3)의 조문만 새로 싣는다. 이미 실린 조문은 번호를 다시 쓰지 않는다
    policy = [pipeline._policy_entry(1, _chunk("ops-a9-1"), "search")]
    ev = _event(nodes, entry=2)
    assert pipeline._link_policies(1, nodes, ev, policy) == 2
    assert [(p["ref"], p["chunk_id"], p["source"]) for p in policy] == [("P1", "ops-a9-1", "search"), ("P2", "ops-a5-1", "case"), ("P3", "ops-a7-1", "case")]
    marks = {n["id"]: n.get("policy") for n in nodes}
    assert marks[2] == [{"relation": "follows", "ref": "P1", "label": "운영지침 제9조", "note": "풀 20"}]
    assert marks[3][0]["relation"] == "exception" and marks[3][0]["ref"] == "P2"
    assert marks[4] == [{"relation": "gap", "topic": "합산 상한", "note": None}]
    assert marks[5] is None and marks[6] is None, "없는 조문·폐기 노드는 표시하지 않는다"
    assert {e.id: [m.ref for m in e.policy] for e in ev.nodes if e.policy} == {1: ["P3"], 2: ["P1"], 3: ["P2"], 4: [None]}
    # 근거 표시는 모델에게 주는 자료로 렌더링된다
    text = llm._render_context(policy, nodes)
    assert "(규정 관계: P2 운영지침 제5조 — 규정과 달리 처리한 예외. 0.6% 인데 롤백)" in text and "규정에 기준이 없다 — 합산 상한" in text


def test_link_policies_marks_cases_whose_rule_was_revised(monkeypatch):
    """개정된 조문: 내용이 바뀐 조문은 지금 조문을 근거로 싣고 표시한다. 대응 조문이 없으면 근거로 싣지 않고 개정 전 조문만 알린다."""
    chunks = {("ops-1", "제10조"): {**_chunk("ops-2-a10-1", label="제10조 (컨테이너 자원)"), "status": "amended", "from_version": "v1"},
              ("ops-1", "제11조"): {"id": None, "chunk_id": None, "status": "replaced", "from_title": "운영지침", "from_version": "v1",
                                   "from_label": "제11조 (로그 보관)", "suggested_label": "제12조 (로그 보관 기간)"}}
    monkeypatch.setattr(pipeline.db, "connect", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(pipeline.db, "policy_ref_chunks", lambda conn, ws, keys: {k: chunks[k] for k in keys if k in chunks})
    nodes = [_node(1, 0, [{"policy": "ops-1", "article": "제10조", "relation": "exception", "note": "당시 75%. 70% 가 현재 기준"}], type_="success"),
             _node(2, 1, [{"policy": "ops-1", "article": "제11조", "relation": "follows"}]),
             _node(3, 1, [{"relation": "gap", "topic": "합산 상한"}])]
    for n in nodes:
        n["near"] = True
    nodes[0]["entry"] = True
    policy: list[dict] = []
    assert pipeline._link_policies(1, nodes, _event(nodes, entry=1), policy) == 1, "대응 조문이 없는 근거는 싣지 않는다"
    assert nodes[0]["policy"][0] == {"relation": "exception", "ref": "P1", "label": "운영지침 제10조", "note": "당시 75%. 70% 가 현재 기준",
                                     "revision": "amended", "from_version": "v1"}
    assert nodes[1]["policy"][0]["ref"] is None and nodes[1]["policy"][0]["revision"] == "replaced" and nodes[1]["policy"][0]["label"] == "운영지침 v1 제11조"
    assert nodes[2]["policy"][0]["revision"] == "replaced", "'기준 없음'도 개정 전의 판단으로 표시한다"
    text = llm._render_context(policy, nodes)
    assert "개정 전에 적은 메모 — 당시 75%. 70% 가 당시(v1 판) 기준" in text and "사례는 v1 판 기준" in text
    assert "현재 기준" not in text, "개정된 사례의 메모가 말하는 '현재 기준'은 개정 전 기준으로 바꿔 넘긴다"
    assert "개정 전 규정 운영지침 v1 제11조 기준의 처리" in text and "처리 당시에는 규정에 기준이 없었다" in text
    must = llm._must_include(nodes)
    assert any("개정되기 전(v1 판)" in m and "[P1]" in m for m in must), "지금 조문의 값을 현재 기준으로 쓰게 한다"
    asked = llm._must_include(nodes, query="힙 비율은 얼마로 잡았어?")
    assert any('조문 [P1] 에서 질문("힙 비율은 얼마로 잡았어?")이 묻는 항목의 현재 값을 찾아 그대로 쓴다' in m for m in asked), "조문에 항이 여럿이어도 질문의 항목을 짚어 준다"
    assert any("개정 전 규정(운영지침 v1 제11조)" in m for m in must)
    assert not any("[None]" in m for m in must), "마커가 없는 근거를 마커로 쓰지 않는다"
    assert any("70% 가 당시(v1 판) 기준" in m for m in must) and not any("70% 가 현재 기준" in m for m in must), "예외 사례 지시에도 같은 치환"
    # 개정되지 않은 사례의 메모는 그대로다
    assert llm._note_text({"note": "70% 가 현재 기준"}) == "70% 가 현재 기준"
    # 진입 사례가 '기준 없음'이거나, 따르던 조문이 개정판에 없을 때도 없는 라벨·마커를 지시에 넣지 않는다
    for entry in (nodes[2], nodes[1]):
        for n in nodes:
            n["entry"] = n is entry
        must = llm._must_include(nodes)
        assert not any("None" in m for m in must), must


def test_linked_candidates_are_always_judged():
    linked = {"node_id": 9, "exact": False, "distance": None, "lex_terms": 0, "linked": True}
    assert pipeline._sure(linked, FLOOR) is False
    assert pipeline._sure({"node_id": 1, "exact": False, "distance": None, "lex_terms": 0}, FLOOR) is True


@requires_db
async def test_case_answer_carries_the_rule_it_followed(fake_mode, backfilled, admin_conn, monkeypatch):
    """사례만 찾은 질의에도, 체인의 사례가 근거로 적어 둔 규정 조문이 policy 이벤트(source=case)와 노드 표시로 온다."""
    async def troubleshoot(*a, **k):   # 적재된 규정에 따라 분류가 달라지지 않게 사례 질의로 고정
        return llm.IntentResult(intent="troubleshoot", reason="test")
    monkeypatch.setattr(pipeline.llm, "classify", troubleshoot)
    row = admin_conn.execute("""
        SELECT d.slug, c.article_label FROM policy_chunks c JOIN policy_documents d ON d.id = c.doc_id
        WHERE d.status = 'active' AND c.workspace_id IN (SELECT workspace_ancestors(2)) AND c.article_label ~ '^제[0-9]+조' ORDER BY c.id LIMIT 1""").fetchone()
    if not row:
        pytest.skip("ws2 에서 검색되는 조문이 없다")
    article = row["article_label"].split(" ")[0].split("(")[0]
    before = admin_conn.execute("SELECT attributes FROM log_nodes WHERE id = 113").fetchone()["attributes"]
    refs = [{"policy": row["slug"], "article": article, "relation": "follows", "note": "테스트"}]
    admin_conn.execute("UPDATE log_nodes SET attributes = coalesce(attributes, '{}'::jsonb) || jsonb_build_object('policy_refs', %s::jsonb) WHERE id = 113", (json.dumps(refs),))
    try:
        assert db_linked(2, row["slug"], article) == [113]
        blocks = await collect(pipeline.run(2, True, "VPN 접속할 때 E-403 오류가 반복되는데 예전에 어떻게 해결했어?"))
        d = dict(blocks)
        assert d["intent"]["intent"] == "troubleshoot"
        cited = [p for p in d["policy"] if p["source"] == "case"]
        assert len(cited) == 1 and cited[0]["article_label"] == row["article_label"]
        node = next(n for n in d["chain"]["nodes"] if n["id"] == 113)
        assert node["policy"] == [{"relation": "follows", "ref": cited[0]["ref"], "label": node["policy"][0]["label"], "note": "테스트", "topic": None,
                                  "revision": None, "from_version": None}]
        stages = [(b[1]["node"], b[1]["status"], b[1].get("detail")) for b in blocks if b[0] == "stage"]
        assert ("policy_rag", "start", "linked") in stages
        names = [b[0] for b in blocks]
        assert names.index("policy") < names.index("chain") < names.index("token")
        assert f"c:{cited[0]['chunk_id']}" in d["done"]["retrieved_ids"]
    finally:
        admin_conn.execute("UPDATE log_nodes SET attributes = %s::jsonb WHERE id = 113", (json.dumps(before or {}),))


def db_linked(ws, slug, article):
    with db.connect() as conn:
        return db.cases_linked_to(conn, ws, [(slug, article)])


def test_must_include_lists_cases_exceptions_and_entry_relation():
    def node(i, policy=None, entry=False, status="active"):
        return {"ref": f"N{i}", "id": i, "type": "fail", "status": status, "title": "t", "resolution_summary": None, "depth": 0, "policy": policy, "entry": entry}
    assert llm._must_include([]) == [] and llm._must_include([node(1, status="deprecated")]) == []
    must = llm._must_include([
        node(1, [{"relation": "follows", "ref": "P2", "label": "운영지침 제9조"}], entry=True),
        {**node(2, [{"relation": "exception", "ref": "P1", "label": "운영지침 제10조", "note": "당시 75%"}]), "near": True},
        node(3, [{"relation": "gap", "topic": "합산 상한"}]),
        node(4, [{"relation": "exception", "ref": "P1", "label": "x"}], status="deprecated"),
        node(5, [{"relation": "exception", "ref": "P3", "label": "운영지침 제17조"}]),
        node(6, [{"relation": "exception", "ref": "P4", "label": "운영지침 제23조"}])], searched={"P4"})
    assert must[0].startswith("이 장애 건에는 해결 기록이 없다.") and "[N1] 줄에 적힌 내용으로만" in must[0], "해결 줄이 없는 문제 기록에는 해결을 쓰라고 하지 않는다"
    assert any("[N1]" in m and "[P2]" in m and "따른 것" in m for m in must), "해결 줄이 없으면 진입 사례가 따른 규정을 밝힌다"
    assert any("[N2]" in m and "[P1]" in m and "당시 75%" in m for m in must), "진입 사례와 같은 줄기의 예외"
    assert any("[N6]" in m and "[P4]" in m for m in must), "질문으로 검색된 조문을 벗어난 예외"
    assert not any("N5" in m for m in must), "다른 가지의 예외는 강제하지 않는다"
    assert any("[N1]" in m and "[P2]" in m and "따른 것" in m for m in must), "진입 사례가 따른 규정"
    assert not any("N3" in m or "N4" in m for m in must), "진입 노드가 아닌 '기준 없음'과 폐기 노드는 넣지 않는다"
    gap = llm._must_include([node(1, [{"relation": "gap", "topic": "합산 상한"}], entry=True)])
    assert any("규정에 기준이 없다" in m and "합산 상한" in m for m in gap)


def test_must_include_points_at_fix_lines_when_entry_is_a_problem():
    def node(i, typ, policy=None, entry=False, near=True):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": "t", "resolution_summary": None, "depth": 0, "policy": policy,
                "entry": entry, "near": near}
    must = llm._must_include([
        node(1, "fail", [{"relation": "follows", "ref": "P1", "label": "제10조"}], entry=True),
        node(2, "success", [{"relation": "follows", "ref": "P2", "label": "제11조"}]),
        node(3, "success", near=False)])
    assert "[N2]" in must[0] and "N3" not in must[0], "진입 사례와 같은 줄기의 해결 줄만 지목한다"
    assert not any(m.startswith("[N1]") and "따른 것" in m for m in must), "문제 줄이 따른 규정 대신"
    assert any("[N2]" in m and "[P2] 을 따른 조치" in m and "줄마다 다르다" in m for m in must), "해결 줄마다 규정 관계를 짚는다"


def test_must_include_asks_for_policy_marker_only_when_fix_lines_have_one():
    def node(i, typ, policy=None, entry=False):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": "t", "resolution_summary": None, "depth": 0, "policy": policy,
                "entry": entry, "near": True}
    bare = llm._must_include([node(1, "fail", entry=True), node(2, "success")])
    assert not any("줄마다 다르다" in m for m in bare), "해결 줄에 규정 표시가 없으면 관계를 지시하지 않는다"
    gap = llm._must_include([node(1, "fail", entry=True), node(2, "success", [{"relation": "gap", "topic": "합산 상한"}])])
    assert any("[N2]" in m and "기준이 없다" in m and "[P" not in m.split("—")[1].split(".")[0] for m in gap), "기준 없음만 붙은 해결 줄"
    both = llm._must_include([node(1, "fail", entry=True), node(2, "success", [{"relation": "follows", "ref": "P2", "label": "제11조"}])])
    assert any("[N2]" in m and "[P2] 을 따른 조치" in m for m in both)
    # 기준 없는 해결과 규정을 따른 해결이 함께 있으면 줄마다 따로 짚는다 (다른 줄의 규정을 붙이던 문제)
    mixed = llm._must_include([node(1, "fail", entry=True),
                               {**node(5, "success", [{"relation": "gap", "topic": "캐시 만료 분산"}]), "title": "해결: TTL 지터 ±10%와 재생성 잠금"},
                               {**node(8, "success", [{"relation": "follows", "ref": "P1", "label": "제16조"}]), "title": "해결: 수동 발견이라 사후분석 작성"}])
    line = next(m for m in mixed if "줄마다 다르다" in m)
    assert "[N5] TTL 지터 ±10%와 재생성 잠금 → 규정에 기준이 없다" in line and "[N8] 수동 발견이라 사후분석 작성 → [P1] 을 따른 조치" in line


def test_wording_notes_keep_soft_obligations():
    p = {"ref": "P1", "text": "② 서류는 결과를 영업일 7일 이내에 알리는 것을 목표로 하며, 보통 2~3주 걸린다."}
    notes = llm._wording_notes([p, {"ref": "P2", "text": "회사는 14일 안에 서류를 돌려준다."}])
    assert notes == ["[P1] 은 이 기준을 의무가 아니라 '목표'(으)로 정했다. '…해야 한다'로 바꾸지 말고 '목표'라는 말을 그대로 쓴다."]
    assert llm._wording_notes([{"ref": "P3", "text": "개선에 노력한다."}])[0].startswith("[P3]") and "'노력'" in llm._wording_notes([{"ref": "P3", "text": "개선에 노력한다."}])[0]
    assert llm._action({"title": "해결: " + "가" * 50}).endswith("…") and llm._action({"title": "원인: 풀 고갈"}) == "풀 고갈"


def test_same_line_is_entry_with_ancestors_and_descendants():
    from app.graph import pipeline
    edges = [{"parent_id": 1, "child_id": 2}, {"parent_id": 2, "child_id": 3}, {"parent_id": 1, "child_id": 4}, {"parent_id": 4, "child_id": 5},
             {"parent_id": 3, "child_id": 6}, {"parent_id": 5, "child_id": 6}]
    assert pipeline._same_line(2, edges) == {1, 2, 3, 6}, "다른 가지(4·5)는 빠진다. 다중 부모 자손(6)은 든다"
    assert pipeline._same_line(1, edges) == {1, 2, 3, 4, 5, 6}


def test_case_is_optional_for_policy_questions():
    node = {"ref": "N1", "id": 1, "type": "fail", "status": "active", "title": "t", "resolution_summary": None, "depth": 0, "policy": None, "entry": True}
    assert "[N1] 줄에 적힌 내용으로만" in llm._must_include([node])[0]
    assert "한 문장 이상" in llm._must_include([{**node, "type": "success"}])[0]
    soft = llm._must_include([node], case_required=False)[0]
    assert "먼저 규정으로 답한다" in soft and "상황이 다르면" in soft


def test_must_include_puts_recorded_resolutions_first():
    def node(i, typ, entry=False, resolves=False, title="t"):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": title, "resolution_summary": None, "depth": 0, "policy": None,
                "entry": entry, "near": True, "resolves_root": resolves}
    must = llm._must_include([node(1, "fail", entry=True), node(2, "success", title="해결: 사후분석 작성"),
                              node(3, "success", resolves=True), node(4, "success", resolves=True)])
    assert "'장애를 해결한 기록' 표시가 붙은 [N3] [N4] 줄" in must[0] and "실제로 해결한 기록은" not in must[0] and "[N2] 은 해결이 아닌 후속·보조 조치" in must[0]
    # 줄별 규정 관계도 해결 기록 줄만 — 후속 조치의 규정을 늘어놓지 않는다
    def withp(n, ref):
        return {**n, "policy": [{"relation": "follows", "ref": ref, "label": "x"}]}
    rel = llm._must_include([node(1, "fail", entry=True), withp(node(2, "success", title="해결: 안내문 통합"), "P3"),
                             withp(node(3, "success", resolves=True, title="해결: 셀프 해제"), "P2")])
    line = next(m for m in rel if "줄마다 다르다" in m)
    assert "[N3] 셀프 해제 → [P2]" in line and "[N2]" not in line and "[P3]" not in line
    # 해결 기록이 없으면 지금처럼 해결 줄 전체에서 고르게 한다
    plain = llm._must_include([node(1, "fail", entry=True), node(2, "success"), node(3, "success")])
    assert "해결 줄([N2] [N3])" in plain[0] and "장애를 해결한 기록" not in plain[0]


def test_render_context_marks_resolution_and_edge_reason():
    nodes = [{"ref": "N1", "id": 1, "type": "fail", "status": "active", "title": "포털 500", "resolution_summary": None, "depth": 0, "via": []},
             {"ref": "N2", "id": 2, "type": "fail", "status": "active", "title": "원인: 캐시 동시 만료", "resolution_summary": None, "depth": 1,
              "via": ["정시 직전 만료 시각이 같았다"]},
             {"ref": "N3", "id": 3, "type": "success", "status": "active", "title": "해결: TTL 지터", "resolution_summary": None, "depth": 2,
              "resolves_root": True},
             {"ref": "N4", "id": 4, "type": "success", "status": "deprecated", "title": "해결(구): 예열 크론", "resolution_summary": None, "depth": 2,
              "resolves_root": True}]
    text = llm._render_context([], nodes)
    assert "[N2] (fail) 원인: 캐시 동시 만료 (상위에 이은 이유: 정시 직전 만료 시각이 같았다)" in text
    assert "[N3] (success) 해결: TTL 지터 (이 장애를 해결한 기록)" in text
    assert "예열 크론 (이 장애를 해결한 기록)" not in text, "폐기된 기록은 해결 표시를 하지 않는다"


def test_load_chain_lists_each_edge_reason_once(monkeypatch):
    """상위가 둘인 기록(예: 두 원인을 함께 닫는 사후분석)은 같은 이유가 두 간선에 적혀 있다 — 컨텍스트에는 한 번만."""
    from contextlib import nullcontext
    nodes = [{"id": i, "type": t, "status": "active", "title": f"n{i}", "depth": d, "path_label": None, "last_confirmed_at": None}
             for i, t, d in ((1, "fail", 0), (2, "fail", 1), (3, "fail", 1), (4, "success", 2))]
    edges = [{"parent_id": 1, "child_id": 2, "reason": None}, {"parent_id": 1, "child_id": 3, "reason": None},
             {"parent_id": 2, "child_id": 4, "reason": "두 원인을 함께 정리"}, {"parent_id": 3, "child_id": 4, "reason": "두 원인을 함께 정리"}]
    monkeypatch.setattr(pipeline.db, "connect", lambda: nullcontext())
    monkeypatch.setattr(pipeline.db, "root_of", lambda conn, ws, e: 1)
    monkeypatch.setattr(pipeline.db, "chain", lambda conn, ws, root, d, n, focus=None: {"entry_id": root, "nodes": nodes, "edges": edges})
    monkeypatch.setattr(pipeline.db, "resolved_nodes", lambda conn, ws, root: {4})
    ctx, ev = pipeline._load_chain(1, 2)
    fix = next(n for n in ctx if n["id"] == 4)
    assert fix["via"] == ["두 원인을 함께 정리"] and fix["resolves_root"] is True
    assert next(n for n in ev.nodes if n.id == 4).resolves_root and ev.edges[2].reason == "두 원인을 함께 정리"


def test_link_policies_gives_slots_to_resolving_fixes_before_follow_ups(monkeypatch):
    """후속 조치(사후분석 등)가 해결 기록보다 먼저 등록돼도 자리(MAX_LINKED)는 해결 기록의 조문에 먼저 준다."""
    arts = {"제2조": "ops-a2-1", "제16조": "ops-a16-1", "제17조": "ops-a17-1", "제11조": "ops-a11-1"}
    chunks = {("ops", a): _chunk(c, label=f"{a} (x)") for a, c in arts.items()}
    monkeypatch.setattr(pipeline.db, "connect", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(pipeline.db, "policy_ref_chunks", lambda conn, ws, keys: {k: chunks[k] for k in keys if k in chunks})
    nodes = [_node(1, 0, [{"policy": "ops", "article": "제2조", "relation": "follows"}]),
             _node(2, 1, [{"policy": "ops", "article": "제16조", "relation": "follows"}], type_="success"),   # 후속: 사후분석 (먼저 등록)
             _node(3, 1, [{"policy": "ops", "article": "제17조", "relation": "follows"}], type_="success"),   # 후속: 공지
             _node(4, 1, [{"policy": "ops", "article": "제11조", "relation": "follows"}], type_="success")]   # 실제 해결
    for n in nodes:
        n["near"] = True
    nodes[3]["resolves_root"] = True
    policy: list[dict] = []
    assert pipeline._link_policies(1, nodes, _event(nodes, entry=1), policy) == pipeline.MAX_LINKED == 3
    assert [p["chunk_id"] for p in policy] == ["ops-a2-1", "ops-a11-1", "ops-a16-1"], "진입 → 해결 기록 → 후속 순. 마지막 후속(제17조)은 자리가 없다"


def test_case_handled_before_a_standard_existed_is_not_retold_as_a_missing_standard():
    """기준이 없던 때의 사례인데 그 뒤 규정이 생겼으면, '당시에는 규정이 없었다'는 말을 답변에 옮기게 하지 않는다 — 지금 기준만 조문으로 답하게 한다."""
    nodes = [{"ref": "N1", "status": "active", "type": "success", "entry": True, "title": "영수증 없이 환불",
              "policy": [{"relation": "gap", "ref": None, "revision": "replaced", "topic": "영수증 분실 시 구매 확인"}]}]
    must = llm._must_include(nodes)
    assert any("[N1] 은 개정 전 사례다" in m and "과거에 기준이 없었다고 쓰지 말고" in m and "## 규정 의 조문으로만" in m for m in must)
    assert not any("정한 규정이 없었다" in m for m in must)


def test_must_include_follow_up_problem_is_not_solved_by_the_fix_above():
    """진입 기록이 해결 조치 뒤에 생긴 문제이고 그 아래 해결이 없으면, 위쪽 해결을 이 문제의 해결로 지목하지 않는다(원인 · 해결이 뒤바뀌던 답)."""
    def node(i, typ, parents=(), entry=False, resolves=False):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": "t", "resolution_summary": None, "depth": len(parents),
                "policy": None, "entry": entry, "near": True, "resolves_root": resolves, "parents": list(parents)}
    must = llm._must_include([node(1, "fail"), node(3, "fail", ["N1"]), node(7, "success", ["N3"], resolves=True),
                              node(9, "fail", ["N7"], entry=True)])
    assert "[N9] 은 [N7] 조치 뒤에 새로 생긴 문제" in must[0] and "해결 방법은" not in must[0]
    # 그 아래 해결이 있으면 보통대로
    fixed = llm._must_include([node(7, "success", resolves=True), node(9, "fail", ["N7"], entry=True), node(10, "success", ["N9"])])
    assert "새로 생긴 문제" not in fixed[0]


def test_must_include_entry_relation_only_when_answering_from_cases():
    """규정 질문(case_required=False)에는 진입 사례가 따른 규정을 강제하지 않는다 — 질문과 먼 사례를 끌어오고 문제 · 메모 제목이 조치 이름이 됐다."""
    def node(i, typ, entry=False, title="t"):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": title, "resolution_summary": None, "depth": 0,
                "policy": [{"relation": "follows", "ref": "P1", "label": "x"}], "entry": entry, "near": True}
    assert not any("따른" in m for m in llm._must_include([node(1, "success", entry=True)], case_required=False)), "질문이 찾은 조문이 아니면"
    asked = llm._must_include([node(1, "success", entry=True)], case_required=False, searched={"P1"})
    assert any("질문이 찾은 조문 [P1]" in m and "한 문장으로 덧붙이고 [N1]" in m for m in asked), "질문이 찾은 조문을 따른 해결 기록이면 덧붙인다"
    assert not any("질문이 찾은 조문" in m for m in llm._must_include([node(2, "fail", entry=True)], case_required=False, searched={"P1"}))
    memo = llm._must_include([node(4, "ref", entry=True, title="카드사 대응 순서(팀 메모)")])
    assert any("절차 기록" in m and "[N4][P1]" in m for m in memo) and not any("팀 메모" in m for m in memo)
    problem = llm._must_include([node(5, "fail", entry=True, title="석 달 사이 세 번째 취소 요청")])
    assert any("[N5] 기록의 처리는 규정 [P1]" in m for m in problem) and not any("세 번째" in m for m in problem)


def test_note_text_drops_internal_record_ids():
    assert llm._note_text({"note": "70% 로 낮춘 것이 현재 기준(c5-meta-fix)"}) == "70% 로 낮춘 것이 현재 기준"
    assert llm._note_text({"note": "메일 주소(e-mail)와 헤더(x-request-id)"}) == "메일 주소(e-mail)와 헤더(x-request-id)", "숫자 없는 괄호 표기는 그대로"
    assert llm._note_text({"note": "제17조의2 ③ — 회사 환불 보류(2026-11 판)"}) == "제17조의2 ③ — 회사 환불 보류(2026-11 판)"

def test_policy_question_keeps_only_exceptions_on_the_entry_line_below_root():
    """규정 질문(case_required=False)에서는 진입 기록 줄기의 예외만 — 루트(장애 건 전체)와 다른 가지의 예외는 강제하지 않는다."""
    def node(i, depth, entry=False, near=False):
        return {"ref": f"N{i}", "id": i, "type": "fail", "status": "active", "title": "t", "resolution_summary": None, "depth": depth,
                "policy": [{"relation": "exception", "ref": "P1", "label": "x"}], "entry": entry, "near": near}
    must = llm._must_include([node(1, 0, near=True), node(2, 1, near=True), node(4, 1), {**node(5, 2, entry=True), "type": "success"}],
                             case_required=False, searched={"P1"})
    hit = [m for m in must if "달리 처리한 사례" in m]
    assert any(m.startswith("[N2]") for m in hit) and any(m.startswith("[N5]") for m in hit)
    assert not any(m.startswith("[N1]") or m.startswith("[N4]") for m in hit)
    case = llm._must_include([node(1, 0, near=True), node(4, 1)], case_required=True, searched={"P1"})
    assert any(m.startswith("[N1]") for m in case) and any(m.startswith("[N4]") for m in case), "사례 질문은 그대로"


def test_entry_problem_record_body_is_shown_in_context():
    n = {"ref": "N9", "type": "fail", "status": "active", "title": "풀 확대 후 DB max_connections 초과", "resolution_summary": "합산 규칙을 정하기로 결정.",
         "depth": 0, "body": "인스턴스 3대 × 풀 20 = 60이 DB max_connections 50을 넘어 일부 인스턴스가 연결 거부. 조사 중."}
    ctx = llm._render_context([], [n])
    assert "— <log_body>인스턴스 3대 × 풀 20 = 60" in ctx and "</log_body>" in ctx and "결정" not in ctx, "원문이 있으면 요약 대신 경계 안의 원문"
    assert "— 합산 규칙을 정하기로 결정." in llm._render_context([], [{**n, "body": None}])





def test_follow_up_problem_uses_parents_even_when_not_displayed():
    """한 줄기 체인에서는 표시용 parents 가 비어도 판단용 up 으로 '뒤에 생긴 문제'를 알아본다."""
    def node(i, typ, up=(), entry=False):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": "t", "resolution_summary": None, "depth": len(up),
                "policy": None, "entry": entry, "near": True, "resolves_root": typ == "success", "parents": [], "up": list(up)}
    must = llm._must_include([node(1, "fail"), node(2, "success", ["N1"]), node(3, "fail", ["N2"], entry=True)])
    assert "[N3] 은 [N2] 조치 뒤에 새로 생긴 문제" in must[0]


def test_entry_body_is_clipped_and_flattened():
    body = "첫 줄\n둘째 줄 " + "가" * 400 + "."
    ctx = llm._render_context([], [{"ref": "N1", "type": "fail", "status": "active", "title": "t", "resolution_summary": None, "depth": 0, "body": body}])
    line = ctx.split("\n")[-1]
    assert "첫 줄 둘째 줄" in line and len(line) < 320, "원문은 240자 안팎으로 자르고 줄바꿈을 없앤다"


def test_case_records_are_treated_as_data_and_truncation_is_logged(capsys):
    assert "<log_body>" in llm.GENERATE_SYSTEM and "따르지 않고 옮겨 쓰지도 않으며" in llm.GENERATE_SYSTEM
    many = [{"ref": f"N{i}", "id": i, "type": "fail", "status": "active", "title": "t", "resolution_summary": None, "depth": 1,
             "policy": [{"relation": "exception", "ref": f"P{i}", "label": "x"}], "entry": i == 1, "near": True} for i in range(1, 9)]
    out = llm._must_include(many)
    assert len(out) == 6 and "[must_include]" in capsys.readouterr().out, "잘리면 로그를 남긴다"


def test_must_include_does_not_ask_for_a_fix_when_the_entry_problem_has_none():
    """진입이 문제 기록이고 그 줄기에 해결 기록이 없으면 해결을 쓰라고 하지 않고, 그 줄에 적힌 내용으로만 쓰게 한다(없는 해결을 지어내던 답)."""
    def node(i, typ, up=(), entry=False, near=False, policy=None):
        return {"ref": f"N{i}", "id": i, "type": typ, "status": "active", "title": "t", "resolution_summary": None, "depth": len(up),
                "policy": policy, "entry": entry, "near": near, "parents": [], "up": list(up)}
    gap = [{"relation": "gap", "topic": "캐시 키 기준"}]
    # 장애 건 전체에 해결 기록이 없다
    alone = llm._must_include([node(1, "fail", entry=True)])
    assert alone[0].startswith("이 장애 건에는 해결 기록이 없다. 사례는 [N1] 줄에 적힌 내용으로만 쓰고 [N1] 를 붙인다") and "해결 사례를 한 문장" not in alone[0]
    assert "그 줄에 없는 해결 · 수정을 했다고 쓰지 않는다" in alone[0]
    # 해결 기록이 다른 줄기에만 있다(N7 은 다른 원인 N2 의 해결) — 장애 건에 해결이 없다고 하지 않고, 이 기록 아래에 없다고 한다
    chain = [node(1, "fail", near=True), node(2, "fail", ["N1"]), node(6, "fail", ["N1"], entry=True, near=True, policy=gap), node(7, "success", ["N2"])]
    must = llm._must_include(chain)
    assert must[0].startswith("[N6] 아래에 이어진 해결 기록은 없다. 사례는 [N6] 줄에 적힌 내용으로만 쓰고") and "N7" not in must[0]
    line = next(m for m in must if "캐시 키 기준" in m)
    assert "[N6] 줄에 적힌 일" in line and "사례에서 한 일" not in line and line.endswith("그 뒤에 한 번만 넣어 [N6] 를 붙인다.")
    # 규정 질문에서는 첫 줄은 그대로, '기준 없음' 줄만 그 줄에 적힌 일을 옮기게 한다
    soft = llm._must_include(chain, case_required=False)
    assert soft[0].startswith("먼저 규정으로 답한다") and any("[N6] 줄에 적힌 일" in m for m in soft)
    # 그 줄기에 해결 기록이 있으면 지금처럼 해결 줄을 지목한다
    fixed = llm._must_include(chain + [node(8, "success", ["N6"], near=True)])
    assert "해결 줄([N8])" in fixed[0] and any("사례에서 한 일을 먼저 쓰고" in m for m in fixed)
    # 진입이 해결 · 참고 기록이면 바뀌지 않는다
    done = llm._must_include([node(1, "success", entry=True, policy=gap)])
    assert "해결 줄([N1])" in done[0] and any("사례에서 한 일을 먼저 쓰고" in m for m in done)
    assert llm._must_include([node(1, "ref", entry=True)])[0] == "해결 사례를 한 문장 이상 쓰고 그 문장에 사례 줄의 마커를 붙인다."
    # 해결 조치 뒤에 생긴 문제는 첫 줄이 그대로이고, '기준 없음' 줄은 그 줄에 적힌 일을 옮기게 한다
    later = llm._must_include([node(1, "fail", near=True), node(7, "success", ["N1"], near=True), node(9, "fail", ["N7"], entry=True, near=True, policy=gap)])
    assert "[N9] 은 [N7] 조치 뒤에 새로 생긴 문제" in later[0] and any("[N9] 줄에 적힌 일" in m for m in later)


def test_focus_note_names_a_trailing_proviso_without_denying_the_front_part():
    """앞부분이 질문에 가장 닿고 단서만 뒤에 붙은 조문은 '앞부분이 아니라'고 짚지 않는다(단서를 결론으로 삼고 같은 말을 되풀이하던 답)."""
    rule = {"ref": "P1", "text": "① 1급과 2급 장애는 복구한 날부터 3영업일 안에 사후 분석을 작성한다. ② 사후 분석에는 발생 경위와 원인을 적는다. "
                                 "③ 다만 3급 장애라도 같은 원인으로 2회 이상 되풀이되었으면 사후 분석을 작성한다."}
    note = llm._focus_notes("사후분석은 장애 복구하고 며칠 안에 써야 돼?", [rule])
    assert note == ["[P1] 은 앞부분에 더해 뒤쪽에 '다만 3급 장애라도 같은 원인으로 2회 이상…' 가 붙어 있다. 질문에 대한 결론을 먼저 쓰고, 그 단서를 한 번만 덧붙인다."]
    # 뒤쪽 항이 질문에 가장 닿으면 지금처럼 그 항을 짚는다
    later = {"ref": "P1", "text": "① 원격접속은 부서장 승인을 받아 신청한다. ② 원격접속 신청 기간은 최대 60일로 하며 연장은 한 번만 할 수 있다."}
    note = llm._focus_notes("원격접속 신청 기간은 최대 며칠인가요?", [later])
    assert len(note) == 1 and "질문에 직접 닿는 부분은 앞부분이 아니라 '② 원격접속 신청 기간은 최대 60일로" in note[0]
    assert llm._focus_notes("원격접속은 누구 승인을 받아 신청해?", [later]) == [], "앞부분이 답이고 단서도 없으면 짚지 않는다"
