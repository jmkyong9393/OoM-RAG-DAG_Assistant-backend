"""토크나이저 단위 테스트. kiwi 가 설치된 환경과 정규식 폴백 둘 다 검증한다."""
import pytest

from app.retrieval import tokenize
from app.retrieval.tokenize import Tokenizer, extract_error_code


@pytest.mark.parametrize("text,expected", [
    ("VPN 접속 시 E-403 반복 발생", "E-403"),
    ("FAQ 연동 API 타임아웃(504) 발생, HTTP 504 반환", "HTTP 504"),
    ("http504 가 떴다", "HTTP 504"),
    ("임베딩 배치 HTTP 429 반복 실패", "HTTP 429"),
    ("제12조 원격접속 신청 기준", None),
    ("2026년 10월 배포", None),
])
def test_extract_error_code_normalizes(text, expected):
    assert extract_error_code(text) == expected


def test_colloquial_expiry_synonym_expands_query():
    """구어 '날짜 지난' 은 유통기한 묶음으로 확장된다(평가셋 '날짜 지난 물건' 이 hybrid 2위로 올라온 근거, 2026-10-29)."""
    tok = Tokenizer()
    expanded = tok.query_tokens("날짜 지난 물건이 들어 있었어요", tokenize.synonym_groups({})).split()
    assert "유통" in expanded and "기한" in expanded, expanded


def test_query_tokens_expand_synonyms_only_on_query_side():
    """기본 묶음(가전제품↔전자제품, 유통기한↔소비기한, 환불↔환급)이 질의 토큰에만 OR 로 붙고, 묶음이 없으면 tokens() 와 같다."""
    tok = Tokenizer()
    groups = tokenize.synonym_groups({})
    q = "구입 10일 안에 고장난 가전제품 교환이나 환불"
    assert tok.query_tokens(q) == tok.tokens(q)
    expanded = tok.query_tokens(q, groups).split()
    assert expanded[: len(tok.tokens(q).split())] == tok.tokens(q).split(), "원래 토큰이 앞에 그대로"
    assert "환급" in expanded and ("전자" in expanded or "전자제품" in expanded)
    # 여러 토큰으로 쪼개지는 표현도 전부 있을 때만 확장된다
    multi = tok.query_tokens("유통기한 지난 제품을 팔았을 때 교환", groups).split()
    assert "소비" in multi, f"유통+기한 → 소비기한 토큰 추가: {multi}"
    assert "소비" not in tok.query_tokens("기한 안에 신청", groups).split(), "'기한' 하나로는 확장하지 않는다"
    # 워크스페이스 settings.synonyms 가 더해진다
    ws_groups = tokenize.synonym_groups({"synonyms": [["사내망", "인트라넷"]]})
    assert "인트라넷" in tok.query_tokens("사내망 접속", ws_groups).split()


def test_kiwi_tokens_keep_nouns_and_error_code():
    tok = Tokenizer()
    if tok.backend != "kiwi":
        pytest.skip("kiwipiepy not installed")
    t = tok.tokens("VPN 접속 시 E-403 반복 발생. 토큰 갱신 배치가 중단된 것을 확인하고 배치 주기를 30분으로 조정함.")
    parts = t.split()
    assert "e-403" in parts            # 에러 코드는 형태소 분석과 무관하게 보존
    assert "vpn" in parts
    assert "토큰" in parts and "배치" in parts and "접속" in parts
    assert "시" not in parts            # 1글자 조사·의존명사는 버린다
    assert len(parts) == len(set(parts))  # 중복 제거


def test_user_terms_are_kept_as_one_token():
    tok = Tokenizer(["게이트웨이인증"])
    if tok.backend != "kiwi":
        pytest.skip("kiwipiepy not installed")
    assert "게이트웨이인증" in tok.tokens("게이트웨이인증 로그를 확인한다").split()


def test_regex_fallback_when_kiwi_missing(monkeypatch):
    monkeypatch.setattr(tokenize, "_kiwi", lambda: None)
    tok = Tokenizer(["무시됨"])
    assert tok.backend == "regex"
    parts = tok.tokens("VPN 접속 E-403 반복").split()
    assert parts[0] == "e-403" and "vpn" in parts and "접속" in parts
    assert tok.nouns("배치 배치 토큰", limit=2) == ["배치", "토큰"]


def test_query_and_index_share_tokenizer():
    tok = Tokenizer()
    idx = set(tok.tokens("제12조 (원격접속 신청) 사외에서 사내망에 접속하려는 임직원은 사전에 신청하여야 한다").split())
    q = set(tok.tokens("원격접속 신청은 어떻게 하나요").split())
    assert idx & q, "질의 토큰과 인덱스 토큰이 하나도 겹치지 않으면 어휘 검색이 불가능하다"


def test_directed_synonyms_expand_only_from_colloquial_side():
    """한 방향 묶음: 구어('물러달라', '얼린')는 규정 용어를 부르지만, 규정 용어('반품')로 물으면 구어 토큰이 붙지 않는다."""
    tok = Tokenizer()
    groups = tokenize.synonym_groups({})
    colloquial = tok.query_tokens("얼린 고기 잘못 샀다고 물러달라는데", groups).split()
    assert {"냉동", "반품", "신선", "식품"} <= set(colloquial) or {"냉동", "반품", "신선식품"} <= set(colloquial), colloquial
    formal = "불량 상품은 언제까지 반품 받아줄 수 있어요"
    assert tok.query_tokens(formal, groups) == tok.tokens(formal), "규정 용어만 있으면 확장하지 않는다"
    # 워크스페이스 설정도 같은 형식을 받는다. 형식이 틀린 묶음은 버린다
    ws = tokenize.synonym_groups({"synonyms": [{"from": ["빵꾸"], "to": ["장애"]}, {"from": [], "to": ["x"]}, ["하나뿐"], "문자열"]})
    assert {"from": ["빵꾸"], "to": ["장애"]} in ws and len(ws) == len(groups) + 1


def test_injury_colloquial_reaches_policy_terms():
    """구어 '다치다'는 규정 용어 '부상' · '재해'를 부른다 — 조문은 "부상이나 질병", "산업재해"로 적혀 있다. 규정 용어로 물으면 구어가 붙지 않는다."""
    tok = Tokenizer()
    groups = tokenize.synonym_groups({})
    asked = tok.query_tokens("물류센터 직원이 다쳐서 5일 쉬게 됐는데 제출해야할게있나?", groups).split()
    assert {"다치", "부상", "재해"} <= set(asked), asked
    formal = "부상이 생기면 무엇을 내야 해?"
    assert tok.query_tokens(formal, groups) == tok.tokens(formal), "규정 용어만 있으면 확장하지 않는다"
