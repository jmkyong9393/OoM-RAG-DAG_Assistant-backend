package com.oom.assist.dashboard;

import com.oom.assist.common.context.TenantContext;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import tools.jackson.databind.ObjectMapper;

/**
 * GET /dashboard/summary — 한 번의 호출로 대시보드 전체 집계 (FE-007, BE-HANDOFF-001 §3-5).
 * 실시간 집계(로그·세션·피드백)는 DB 값 그대로(폐기한 기록 제외, 응답 시간은 최근 30일 중앙값). retrieval(검색 품질 hit@5)은 eval_runs 의 최신 실측 행. search_time·eval 은 eval_runs 최신 행에서 오며, 실측 전에는 is_sample=true 인
 * 'sample' 행만 있고, 그것도 없으면 null (화면은 "측정 전"으로 표시한다). 0 을 지어내지 않는다.
 */
@RestController
public class DashboardController {

  private final JdbcClient jdbc;
  private final ObjectMapper json;

  public DashboardController(JdbcClient jdbc, ObjectMapper json) {
    this.jdbc = jdbc;
    this.json = json;
  }

  @GetMapping("/dashboard/summary")
  public Map<String, Object> summary(TenantContext ctx) {
    long ws = ctx.workspaceId();
    Map<String, Object> out = new LinkedHashMap<>();

    // 답변 품질과 탐색 시간은 따로 재서 따로 적재한다 — 한 행으로 고르면 한쪽만 담긴 새 행이 다른 쪽 카드를 비운다. 각각 워크스페이스 행 우선, 없으면 전역
    Map<String, Object> eval = jdbc.sql("""
        SELECT is_sample, faithfulness, answer_relevance, n_samples, meta::text AS meta, dataset_version, run_at
        FROM eval_runs WHERE (workspace_id = ? OR workspace_id IS NULL)
          AND (faithfulness IS NOT NULL OR answer_relevance IS NOT NULL OR (is_sample AND NOT jsonb_exists(meta, 'search_time')))
        ORDER BY (workspace_id IS NOT NULL) DESC, run_at DESC LIMIT 1
        """).param(ws).query().listOfRows().stream().findFirst().orElse(null);
    Map<String, Object> searchRow = jdbc.sql("""
        SELECT is_sample, meta::text AS meta
        FROM eval_runs WHERE (workspace_id = ? OR workspace_id IS NULL) AND jsonb_exists(meta, 'search_time')
        ORDER BY (workspace_id IS NOT NULL) DESC, run_at DESC LIMIT 1
        """).param(ws).query().listOfRows().stream().findFirst().orElse(null);
    Map<String, Object> flagRow = eval != null ? eval : searchRow;
    boolean isSample = flagRow != null && Boolean.TRUE.equals(flagRow.get("is_sample"));
    out.put("is_sample", isSample);
    out.put("search_time", searchRow == null ? null : searchTime(String.valueOf(searchRow.get("meta"))));
    // 표본 수 · 채점 모델 · 관련성 기준선을 함께 준다 — 값만 보면 0.98 을 과하게, 0.63 을 100점 만점처럼 읽는다
    Map<String, Object> evalMeta = eval == null ? Map.of() : meta(eval.get("meta"));
    out.put("eval", eval == null ? map("faithfulness", null, "answer_relevance", null, "n_samples", null, "judge_model", null,
            "relevance_baseline", null, "dataset_version", null, "run_at", null)
        : map("faithfulness", eval.get("faithfulness"), "answer_relevance", eval.get("answer_relevance"), "n_samples", eval.get("n_samples"),
            "judge_model", evalMeta.get("judge_model"), "relevance_baseline", evalMeta.get("relevance_baseline"),
            "dataset_version", eval.get("dataset_version"), "run_at", eval.get("run_at")));

    // 검색 품질: 오프라인 평가(eval/hit_at_k.py --record)의 최신 실측 행. 없으면 null
    out.put("retrieval", jdbc.sql("""
        SELECT hit_at_5, n_samples, mode, dataset_version, run_at, meta::text AS meta
        FROM eval_runs WHERE (workspace_id = ? OR workspace_id IS NULL) AND hit_at_5 IS NOT NULL AND NOT is_sample
        ORDER BY (workspace_id IS NOT NULL) DESC, run_at DESC LIMIT 1
        """).param(ws).query().listOfRows().stream().findFirst().map(this::retrieval).orElse(null));

    // 폐기한 기록은 세지 않는다 — 시험으로 넣고 폐기한 건이 건수와 해결 소요를 흔들었다. 정리 실패만 폐기 여부와 무관하게 센다
    Map<String, Object> logs = jdbc.sql("""
        SELECT count(*) FILTER (WHERE status = 'active') AS total,
               count(*) FILTER (WHERE status = 'active' AND created_at >= now() - interval '7 days') AS week,
               count(*) FILTER (WHERE type = 'fail' AND status = 'active' AND resolved_at IS NULL AND depth = 0) AS open_roots,
               count(*) FILTER (WHERE type = 'fail' AND status = 'active' AND resolved_at IS NOT NULL AND depth = 0) AS resolved_roots,
               count(*) FILTER (WHERE refine_status = 'failed') AS refine_failed
        FROM v_log_nodes WHERE workspace_id = ?
        """).param(ws).query().singleRow();
    out.put("logs", logs);

    out.put("feedback", jdbc.sql("""
        SELECT count(*) FILTER (WHERE f.score = 1) AS up, count(*) FILTER (WHERE f.score = -1) AS down
        FROM answer_feedback f JOIN search_sessions s ON s.id = f.session_id WHERE s.workspace_id = ?
        """).param(ws).query().singleRow());

    // 최근 30일 · 중앙값 · 실제 AI 응답만 — 전체 기간 평균은 초기 시험 입력과 AI 키 없이 돈 응답(model = 'fake')에 끌려갔다
    out.put("latency_ms", jdbc.sql("""
        SELECT round(percentile_cont(0.5) WITHIN GROUP (ORDER BY retrieval_ms))::int AS retrieval,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY first_token_ms))::int AS first_token,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY total_ms))::int AS total,
               count(*)::int AS sample, 30 AS window_days, 'median' AS stat
        FROM search_sessions
        WHERE workspace_id = ? AND status = 'done' AND model IS DISTINCT FROM 'fake' AND created_at >= now() - interval '30 days'
        """).param(ws).query().singleRow());

    Map<String, Object> queries = new LinkedHashMap<>(jdbc.sql("""
        SELECT count(*) FILTER (WHERE created_at >= now() - interval '7 days') AS week, count(*) AS total
        FROM search_sessions WHERE workspace_id = ? AND status <> 'error'
        """).param(ws).query().singleRow());
    queries.put("by_intent", jdbc.sql("""
        SELECT i.intent, count(s.id) AS count
        FROM unnest(ARRAY['policy','troubleshoot','both']) AS i(intent)
        LEFT JOIN search_sessions s ON s.intent = i.intent AND s.workspace_id = ? AND s.status <> 'error'
        GROUP BY i.intent ORDER BY array_position(ARRAY['policy','troubleshoot','both'], i.intent)
        """).param(ws).query().listOfRows());
    out.put("queries", queries);

    // 근거 없이 끝난 질문: done 인데 verified 0건. 중단(error)은 제외한다
    Map<String, Object> noEvidence = new LinkedHashMap<>();
    Map<String, Object> ne = jdbc.sql("""
        SELECT count(*) FILTER (WHERE cardinality(verified_ids) = 0) AS none, count(*) AS done_total
        FROM search_sessions WHERE workspace_id = ? AND status = 'done'
        """).param(ws).query().singleRow();
    long doneTotal = ((Number) ne.get("done_total")).longValue();
    noEvidence.put("rate", doneTotal == 0 ? null : Math.round(((Number) ne.get("none")).doubleValue() / doneTotal * 1000) / 10.0);
    noEvidence.put("recent", jdbc.sql("""
        SELECT id AS session_id, query, intent, created_at FROM search_sessions
        WHERE workspace_id = ? AND status = 'done' AND cardinality(verified_ids) = 0 AND (? OR user_id = ?) ORDER BY created_at DESC LIMIT 5
        """).params(ws, ctx.isAdmin(), ctx.userId()).query().listOfRows());   // 질문 문장은 관리자에게만 전부(이름 없이), 그 밖에는 본인 것만
    out.put("no_evidence", noEvidence);

    out.put("resolve_time", jdbc.sql("""
        SELECT round((EXTRACT(EPOCH FROM percentile_cont(0.5) WITHIN GROUP (ORDER BY resolved_at - created_at)) / 3600)::numeric, 1)::double precision AS median_hours,
               count(*)::int AS sample
        FROM v_log_nodes WHERE workspace_id = ? AND type = 'fail' AND status = 'active' AND depth = 0 AND resolved_at IS NOT NULL
        """).param(ws).query().singleRow());

    out.put("reused", jdbc.sql("""
        SELECT v.id AS node_id, v.title, v.type, v.author_name, count(*)::int AS count
        FROM search_sessions s, unnest(s.verified_ids) AS cid
        JOIN v_log_nodes v ON cid LIKE 'n:%' AND v.id = substr(cid, 3)::bigint
        WHERE s.workspace_id = ? AND s.status = 'done' AND v.status = 'active'
        GROUP BY v.id, v.title, v.type, v.author_name ORDER BY count DESC, v.id LIMIT 5
        """).param(ws).query().listOfRows());
    return out;
  }

  @SuppressWarnings("unchecked")
  private Map<String, Object> meta(Object metaJson) {
    return metaJson == null ? Map.of() : json.readValue(String.valueOf(metaJson), Map.class);
  }

  @SuppressWarnings("unchecked")
  private Map<String, Object> searchTime(String metaJson) {
    Map<String, Object> meta = json.readValue(metaJson, Map.class);
    Object st = meta.get("search_time");
    return st instanceof Map<?, ?> m ? (Map<String, Object>) m : null;
  }

  @SuppressWarnings("unchecked")
  private Map<String, Object> retrieval(Map<String, Object> row) {
    Map<String, Object> meta = json.readValue(String.valueOf(row.get("meta")), Map.class);
    return map("hit_at_5", row.get("hit_at_5"), "n_samples", row.get("n_samples"), "mode", row.get("mode"),
        "mrr", meta.get("mrr"), "by_kind", meta.get("by_kind"), "embedding_model", meta.get("embedding_model"),
        "dataset_version", row.get("dataset_version"), "run_at", row.get("run_at"));
  }

  private static Map<String, Object> map(Object... kv) {
    Map<String, Object> m = new LinkedHashMap<>();
    for (int i = 0; i < kv.length; i += 2) m.put((String) kv[i], kv[i + 1]);
    return m;
  }
}
