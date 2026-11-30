package com.oom.assist.api;

import static org.hamcrest.Matchers.closeTo;
import static org.hamcrest.Matchers.hasSize;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import org.junit.jupiter.api.Test;

/** 검색 내역 재열람·피드백·대시보드 집계. 집계값이 세션·로그 원천과 일치하는지(인수 테스트 §7-7). */
class SessionFeedbackDashboardApiTest extends AbstractApiTest {

  private long session(long ws, String status, String intent, String answer, String[] verified, String[] unverified, Integer total) {
    return jdbc.sql("""
        INSERT INTO search_sessions (workspace_id, user_id, query, mode, status, intent, answer_text, verified_ids, unverified_ids, retrieved_ids,
          retrieval_ms, first_token_ms, total_ms, policy_refs, chain_ref)
        VALUES (?, ?, 'q', 'dag_only', ?, ?, ?, ?, ?, ?, 10, 20, ?,
          '[{"ref":"P1","chunk_id":"vpn-a12-1","doc_id":1,"doc_title":"VPN","version":"v2","article_label":"제12조","page":7,"text":"t"}]'::jsonb,
          '{"entry_id":101,"nodes":[{"ref":"N1","id":101,"type":"fail","status":"active","title":"E-403","depth":0,"path_label":"root.n101","last_confirmed_at":null}],"edges":[]}'::jsonb)
        RETURNING id
        """).params(ws, userBackend, status, intent, answer, verified, unverified, verified, total).query(Long.class).single();
  }

  @Test
  void sessionsListMapsStoredIdsBackToRefsAndIncludesScore() throws Exception {
    long s = session(wsSw, "done", "troubleshoot", "답변", new String[] {"n:101", "c:vpn-a12-1"}, new String[] {"n:999"}, 300);
    jdbc.sql("INSERT INTO answer_feedback (session_id, score) VALUES (?, 1)").param(s).update();
    session(wsHr, "done", "policy", "다른 부서", new String[0], new String[0], 100);
    mvc.perform(as(get("/sessions"), userBackend, wsSw))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$", hasSize(1)))
        .andExpect(jsonPath("$[0].id").value(s))
        .andExpect(jsonPath("$[0].user_name").value("장문경"))
        .andExpect(jsonPath("$[0].answer_text").value("답변"))
        .andExpect(jsonPath("$[0].policy[0].ref").value("P1"))
        .andExpect(jsonPath("$[0].chain.entry_id").value(101))
        .andExpect(jsonPath("$[0].citations.verified[0]").value("N1"))
        .andExpect(jsonPath("$[0].citations.verified[1]").value("P1"))
        .andExpect(jsonPath("$[0].citations.unverified[0]").value("n:999"))   // 매핑 불가 id 는 그대로
        .andExpect(jsonPath("$[0].latency.total_ms").value(300))
        .andExpect(jsonPath("$[0].score").value(1));
    mvc.perform(as(get("/sessions/" + s), userBackend, wsSw)).andExpect(status().isOk()).andExpect(jsonPath("$.status").value("done"));
    mvc.perform(as(get("/sessions/" + s), userBackend, wsHr)).andExpect(status().isNotFound());
  }

  @Test
  void sessionsAndUnansweredQuestionsStayWithTheAsker() throws Exception {
    long s = session(wsSw, "done", "policy", "답 없음", new String[0], new String[0], 100);   // userBackend(SW 개발 member)의 질문, 근거 0건
    long staff = user("신입", "사원", "T0031", "staff31@test.local");
    member(wsSw, staff, "member");
    // 질문 기록: 부서 관리자와 동료에게 보이지 않는다
    mvc.perform(as(get("/sessions"), userBackend, wsSw)).andExpect(jsonPath("$", hasSize(1))).andExpect(jsonPath("$[0].mine").value(true));
    mvc.perform(as(get("/sessions"), userLead, wsSw)).andExpect(jsonPath("$", hasSize(0)));
    mvc.perform(as(get("/sessions"), staff, wsSw)).andExpect(jsonPath("$", hasSize(0)));
    mvc.perform(as(get("/sessions/" + s), userLead, wsSw)).andExpect(status().isNotFound());
    // 대시보드의 "근거 없이 끝난 질문": 비율은 모두에게, 문장은 부서 관리자에게 전부 · 그 밖에는 본인 것만
    mvc.perform(as(get("/dashboard/summary"), userLead, wsSw)).andExpect(jsonPath("$.no_evidence.rate").value(100.0))
        .andExpect(jsonPath("$.no_evidence.recent", hasSize(1)));
    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw)).andExpect(jsonPath("$.no_evidence.recent", hasSize(1)));
    mvc.perform(as(get("/dashboard/summary"), staff, wsSw)).andExpect(jsonPath("$.no_evidence.rate").value(100.0))
        .andExpect(jsonPath("$.no_evidence.recent", hasSize(0)));
  }

  @Test
  void feedbackUpsertsAndNullWithdraws() throws Exception {
    long s = session(wsSw, "done", "troubleshoot", "a", new String[0], new String[0], 1);
    mvc.perform(as(post("/feedback"), userBackend, wsSw).content("{\"session_id\":" + s + ",\"score\":1}")).andExpect(status().isNoContent());
    mvc.perform(as(post("/feedback"), userBackend, wsSw).content("{\"session_id\":" + s + ",\"score\":-1,\"comment\":\"틀림\"}")).andExpect(status().isNoContent());
    mvc.perform(as(get("/sessions/" + s), userBackend, wsSw)).andExpect(jsonPath("$.score").value(-1));
    mvc.perform(as(post("/feedback"), userBackend, wsSw).content("{\"session_id\":" + s + ",\"score\":null}")).andExpect(status().isNoContent());
    mvc.perform(as(get("/sessions/" + s), userBackend, wsSw)).andExpect(jsonPath("$.score").isEmpty());
    mvc.perform(as(post("/feedback"), userBackend, wsSw).content("{\"session_id\":" + s + ",\"score\":5}")).andExpect(status().isBadRequest());
    mvc.perform(as(post("/feedback"), userBackend, wsHr).content("{\"session_id\":" + s + ",\"score\":1}")).andExpect(status().isNotFound());
  }

  @Test
  void dashboardAggregatesMatchSources() throws Exception {
    // 로그: 완료 루트 1(해결 소요 48h), 진행 루트 1, 정제 실패 1
    long resolved = node(wsSw, "fail", "완료 장애", userBackend);
    jdbc.sql("UPDATE log_nodes SET created_at = now() - interval '2 days', resolved_at = now() WHERE id = ?").param(resolved).update();
    long open = node(wsSw, "fail", "진행 장애", userBackend);
    long fix = node(wsSw, "success", "해결", userBackend);
    edge(wsSw, resolved, fix);
    jdbc.sql("UPDATE log_nodes SET refine_status = 'failed' WHERE id = ?").param(open).update();
    // 세션: 근거 있음 2(둘 다 n:resolved 인용), 근거 없음 1, 오류 1(집계 제외)
    long s1 = session(wsSw, "done", "troubleshoot", "a", new String[] {"n:" + resolved}, new String[0], 100);
    long s2 = session(wsSw, "done", "both", "b", new String[] {"n:" + resolved, "n:" + fix}, new String[0], 300);
    session(wsSw, "done", "policy", "c", new String[0], new String[0], 200);
    session(wsSw, "error", null, "", new String[0], new String[0], null);
    jdbc.sql("INSERT INTO answer_feedback (session_id, score) VALUES (?, 1), (?, -1)").params(s1, s2).update();
    // 평가: 예시 행
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, is_sample, faithfulness, answer_relevance, meta) VALUES (?, 'sample', true, 0.94, 0.91, "
        + "'{\"search_time\":{\"before_min\":5.5,\"after_min\":1.4,\"by_intent\":[]}}'::jsonb)").param(wsSw).update();
    // 검색 품질 실측 행: 전체(NULL)와 이 부서 — 부서 행이 우선. 예시 행을 가리지 않는다
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, mode, hit_at_5, n_samples, meta) VALUES "
        + "(NULL, 'evalset v1', 'hybrid', 0.95, 452, '{\"mrr\":0.86}'::jsonb), "
        + "(?, 'evalset v1', 'hybrid', 0.9, 30, '{\"mrr\":0.8,\"by_kind\":{\"policy\":{\"hit\":27,\"n\":30}}}'::jsonb)").param(wsSw).update();

    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.is_sample").value(true))
        .andExpect(jsonPath("$.search_time.before_min").value(5.5))
        .andExpect(jsonPath("$.eval.faithfulness").value(0.94))
        .andExpect(jsonPath("$.retrieval.hit_at_5").value(0.9))
        .andExpect(jsonPath("$.retrieval.n_samples").value(30))
        .andExpect(jsonPath("$.retrieval.mrr").value(0.8))
        .andExpect(jsonPath("$.retrieval.by_kind.policy.hit").value(27))
        .andExpect(jsonPath("$.logs.total").value(3))
        .andExpect(jsonPath("$.logs.open_roots").value(1))
        .andExpect(jsonPath("$.logs.resolved_roots").value(1))
        .andExpect(jsonPath("$.logs.refine_failed").value(1))
        .andExpect(jsonPath("$.feedback.up").value(1))
        .andExpect(jsonPath("$.feedback.down").value(1))
        .andExpect(jsonPath("$.latency_ms.total").value(200))              // (100+300+200)/3, error 제외
        .andExpect(jsonPath("$.queries.total").value(3))
        .andExpect(jsonPath("$.queries.by_intent", hasSize(3)))
        .andExpect(jsonPath("$.queries.by_intent[1].intent").value("troubleshoot"))
        .andExpect(jsonPath("$.queries.by_intent[1].count").value(1))
        .andExpect(jsonPath("$.no_evidence.rate").value(33.3))
        .andExpect(jsonPath("$.no_evidence.recent", hasSize(1)))
        .andExpect(jsonPath("$.resolve_time.median_hours").value(48.0))
        .andExpect(jsonPath("$.resolve_time.sample").value(1))
        .andExpect(jsonPath("$.reused", hasSize(2)))
        .andExpect(jsonPath("$.reused[0].node_id").value(resolved))
        .andExpect(jsonPath("$.reused[0].count").value(2))
        .andExpect(jsonPath("$.reused[0].author_name").value("장문경"));
  }

  @Test
  void answerQualityAndSearchTimeComeFromTheirOwnRows() throws Exception {
    // 부서의 답변 품질 실측 행 + 전역 탐색 시간 실측 행 — 한 행으로 고르면 전역 탐색 시간이 부서 행에 가려졌다
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, is_sample, faithfulness, answer_relevance, run_at) VALUES (?, 'answer_checks v1', false, 0.95, 0.66, now() - interval '2 days')")
        .param(wsSw).update();
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, is_sample, meta, run_at) VALUES (NULL, 'search_time v1', false, "
        + "'{\"search_time\":{\"before_min\":6.0,\"after_min\":1.2,\"by_intent\":[]}}'::jsonb, now() - interval '1 day')").update();
    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw))
        .andExpect(jsonPath("$.eval.faithfulness").value(0.95)).andExpect(jsonPath("$.search_time.before_min").value(6.0))
        .andExpect(jsonPath("$.is_sample").value(false));
    // 부서의 탐색 시간만 담긴 새 행이 와도 답변 품질 카드는 비지 않는다
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, is_sample, meta) VALUES (?, 'search_time v2', false, "
        + "'{\"search_time\":{\"before_min\":5.0,\"after_min\":1.0,\"by_intent\":[]}}'::jsonb)").param(wsSw).update();
    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw))
        .andExpect(jsonPath("$.eval.faithfulness").value(0.95)).andExpect(jsonPath("$.search_time.before_min").value(5.0));
  }

  @Test
  void dashboardLeavesOutDeprecatedLogsAndReportsRecentMedianLatency() throws Exception {
    // 로그: 살아 있는 완료 루트 1(48h) + 폐기한 완료 루트 1(0h) + 폐기한 기록 1 — 폐기한 것은 건수와 해결 소요에서 빠진다
    long resolved = node(wsSw, "fail", "완료 장애", userBackend);
    jdbc.sql("UPDATE log_nodes SET created_at = now() - interval '2 days', resolved_at = now() WHERE id = ?").param(resolved).update();
    long dropped = node(wsSw, "fail", "시험으로 넣고 폐기한 건", userBackend);
    jdbc.sql("UPDATE log_nodes SET resolved_at = created_at, status = 'deprecated' WHERE id = ?").param(dropped).update();
    jdbc.sql("UPDATE log_nodes SET status = 'deprecated' WHERE id = ?").param(node(wsSw, "ref", "폐기한 메모", userBackend)).update();
    // 세션: 실제 응답 2(100 · 300ms) + AI 키 없이 돈 응답 1 + 40일 전 응답 1 — 뒤의 둘은 응답 시간에서 빠진다
    session(wsSw, "done", "policy", "a", new String[0], new String[0], 100);
    session(wsSw, "done", "policy", "b", new String[0], new String[0], 300);
    jdbc.sql("UPDATE search_sessions SET model = 'fake' WHERE id = ?").param(session(wsSw, "done", "policy", "c", new String[0], new String[0], 5)).update();
    jdbc.sql("UPDATE search_sessions SET created_at = now() - interval '40 days' WHERE id = ?")
        .param(session(wsSw, "done", "policy", "d", new String[0], new String[0], 9000)).update();
    // 평가: 표본 수 · 채점 모델 · 관련성 기준선이 함께 온다
    jdbc.sql("INSERT INTO eval_runs (workspace_id, dataset_version, faithfulness, answer_relevance, n_samples, meta) VALUES (?, 'answer_checks v1', 0.98, 0.63, 11, "
        + "'{\"judge_model\":\"gpt-4.1\",\"relevance_baseline\":0.266}'::jsonb)").param(wsSw).update();

    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.logs.total").value(1))
        .andExpect(jsonPath("$.logs.week").value(1))                       // 방금 만든 폐기 기록 2건은 이번 주 등록에도 세지 않는다
        .andExpect(jsonPath("$.logs.resolved_roots").value(1))
        .andExpect(jsonPath("$.resolve_time.median_hours").value(48.0))
        .andExpect(jsonPath("$.resolve_time.sample").value(1))
        .andExpect(jsonPath("$.latency_ms.total").value(200))
        .andExpect(jsonPath("$.latency_ms.sample").value(2))
        .andExpect(jsonPath("$.latency_ms.window_days").value(30))
        .andExpect(jsonPath("$.latency_ms.stat").value("median"))
        .andExpect(jsonPath("$.queries.total").value(4))                   // 질문 수는 기간 · 모델로 거르지 않는다
        .andExpect(jsonPath("$.eval.n_samples").value(11))
        .andExpect(jsonPath("$.eval.judge_model").value("gpt-4.1"))
        .andExpect(jsonPath("$.eval.relevance_baseline").value(0.266));
  }

  @Test
  void dashboardWithoutDataReturnsNullsNotZeros() throws Exception {
    mvc.perform(as(get("/dashboard/summary"), userBackend, wsSw))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.is_sample").value(false))
        .andExpect(jsonPath("$.search_time").isEmpty())
        .andExpect(jsonPath("$.eval.faithfulness").isEmpty())
        .andExpect(jsonPath("$.retrieval").isEmpty())
        .andExpect(jsonPath("$.latency_ms.total").isEmpty())
        .andExpect(jsonPath("$.no_evidence.rate").isEmpty())
        .andExpect(jsonPath("$.resolve_time.median_hours").isEmpty())
        .andExpect(jsonPath("$.logs.total").value(0));
  }
}
