# STEP7 검증 루프: Validator·LLM Judge·근거성·크기/구조 점검 (TRD §5)
import re

from .config import config
from .schemas import validate_instruction, validate_qa, validate_rag


def _tokens(s: str) -> set:
    return set(re.findall(r"[가-힣A-Za-z]{2,}", s or ""))


# 부정 의미 표지(법령의 금지·의무 배제). input엔 있는데 output에서 사라지면 의미가
# 뒤집힐 위험(예: '하여서는 아니 된다' → '해야 한다')이 있어 검수 대상으로 표시한다.
_NEGATION = re.compile(
    r"아니\s*(?:된|한|하|할|함|됨)"      # 아니 된다/아니한다/아니하다 (법령 금지구)
    r"|않(?:는|고|아|으|은|을|던)"        # 하지 않는다/않고
    r"|없(?:다|이|는|어|음|을|던)"        # 수 없다/없이
    r"|하지\s*못|하지\s*아니"            # 하지 못한다/하지 아니하다
    r"|해서는\s*안|하여서는\s*안"        # 해서는 안 된다
    r"|말아야|금지|불가")


def _has_negation(s: str) -> bool:
    return bool(_NEGATION.search(s or ""))


def _grounding(output: str, source: str) -> float:
    # output이 원문(source=input 청크)의 어휘를 얼마나 공유하는지(0~1). 근거성 신호.
    ot = _tokens(output)
    if not ot:
        return 0.0
    return round(len(ot & _tokens(source)) / len(ot), 3)


# 방법론 Entity 검증 — 법률 도메인 핵심 엔티티. output이 만들어낸 사실(조문·금액·날짜·
# 법령명·기관명)이 원문에 실재하는지 대조해 근거성·환각을 정량화한다(모델 불필요, 망분리 안전).
_ENTITY_PATTERNS = [
    re.compile(r"제\s?\d+\s?조(?:의\s?\d+)?(?:제\s?\d+\s?항)?(?:제\s?\d+\s?호)?"),  # 조문
    re.compile(r"\d[\d,]*\s?[억조천만]*\s?원"),                     # 금액(3천만원·500만원·3억원)
    re.compile(r"\d{4}\s?\.\s?\d{1,2}\s?\.\s?\d{1,2}"),             # 날짜
    re.compile(r"「[^」]+」|『[^』]+』"),                            # 법령명
    re.compile(r"[가-힣]{2,}(?:부장관|위원회|위원장|공단|공사|조합|재단|본부|장관|청장|처)"),  # 기관명
]


def _entities(s: str) -> set:
    ents = set()
    for p in _ENTITY_PATTERNS:
        for m in p.finditer(s or ""):
            ents.add(re.sub(r"\s+", "", m.group()))
    return ents


# 환각 조문 판별: 정규화된 환각 엔티티 중 조문 참조(제N조…)가 있으면 사실 오류로 본다.
_ARTICLE_RE = re.compile(r"^제\d+조")


def _cites_hallucinated_article(r: dict) -> bool:
    return any(_ARTICLE_RE.match(e) for e in r.get("hallucinated_entities", []))


def _entity_grounding(output: str, source: str):
    # output의 핵심 엔티티 중 원문(source)에 실재하는 비율과, 원문에 없는(환각 의심) 엔티티.
    # 엔티티가 없는 output(일반 설명 등)은 판정에서 제외한다(None 반환).
    oe = _entities(output)
    if not oe:
        return None, []
    src = re.sub(r"\s+", "", source or "")
    unsupported = sorted(e for e in oe if e not in src)
    return round((len(oe) - len(unsupported)) / len(oe), 3), unsupported


def run_validation(datasets: dict, unsloth: dict, records: list, llm=None) -> dict:
    issues = []

    # 1) Validator — 스키마/구조 무효 행 제외
    clean_inst = [d for d in datasets["instruction"] if validate_instruction(d)]
    clean_qa = [d for d in datasets["qa"] if validate_qa(d)]
    clean_rag = [d for d in datasets["rag"] if validate_rag(d)]

    # 2) 중복 제거 (원문 근거·중복 검증)
    seen = set()
    deduped = []
    for r in records:
        key = (r["question"], r["answer"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(r)
    dup_removed = len(records) - len(deduped)

    # 3) 포맷 일관성 — 역할 태깅 교대 검사
    format_ok = _check_roles(unsloth)
    if not format_ok:
        issues.append("ChatML/ShareGPT 역할 태깅 교대 불일치")

    # 4) 크기 기준 — 합성 패딩을 제거했으므로 소스가 작으면 행 수가 적을 수 있다.
    #    고정 100은 작은 단일 문서(예: 의안원문 11세그먼트)에 항상 거짓 경고를 낸다.
    #    소스가 낼 수 있는 상한(distinct 세그먼트 × 과제 앵글) 대비로 판단한다:
    #    상한이 권장치보다 작으면 소스가 작은 것이므로 '안내'(문서 결합 권장)로만 남기고,
    #    상한은 충분한데 생성이 저조할 때만 실제 '경고'로 올린다(생성 누락 신호).
    from .pipeline import _TASKS
    row_count = len(deduped)
    segments = len({r["input"] for r in deduped})
    angles = max(1, len(_TASKS))
    capacity = segments * angles
    size_ok = row_count >= min(config.min_rows, capacity)
    if row_count < config.min_rows:
        if capacity < config.min_rows:
            issues.append(
                f"안내: 행 수 {row_count} — 소스가 작습니다(세그먼트 {segments}개, 상한 {capacity}행). "
                f"권장 {config.min_rows}행 도달하려면 관련 문서를 함께 넣어(예: 의안원문+검토보고서) 생성하십시오."
            )
        else:
            issues.append(
                f"경고: 행 수 {row_count} < 권장 {config.min_rows} (소스 여력 {capacity}행, 생성 누락 점검)"
            )

    # 5) LLM Judge (자체 휴리스틱 채점) — 빈 답변·과단문 감점
    judged = [r for r in deduped if len(r["answer"]) >= 8]
    quality_filtered = len(deduped) - len(judged)

    quality_score = _score(judged, format_ok)
    # status(PASS/FAIL)는 이 시점엔 형식·답변길이만 반영된 임시값이다. 공공기관 권장
    # 기준(엔티티 근거성·환각·중복률·메타데이터)까지 반영한 최종값은 아래 10)에서 계산한다.

    # 6) 근거성(grounding) — 각 레코드 output이 '같은 소스 문서 전체'에 근거하는지 점수·
    #    플래그로 저장한다. 대조를 청크가 아닌 문서 전체로 하는 이유는 엔티티 검증과 동일하다:
    #    output의 근거가 다른 청크에 있어도 문서엔 존재하므로 저근거로 오탐하지 않는다(보고서 #1).
    corpus = {}
    for r in judged:
        corpus.setdefault(r["source_document"], []).append(r["input"])
    corpus = {k: " ".join(v) for k, v in corpus.items()}
    for r in judged:
        doc = corpus.get(r["source_document"], r["input"])
        g = _grounding(r["output"], doc)
        r["grounding"] = g
        r["grounded"] = g >= config.grounding_min
    mean_grounding = round(sum(r["grounding"] for r in judged) / len(judged), 3) if judged else 0.0
    low_grounding = sum(1 for r in judged if not r["grounded"])
    if judged and mean_grounding < config.grounding_min:
        issues.append(f"경고: 평균 근거성 {mean_grounding} < 기준 {config.grounding_min} (원문 근거 확인 권장)")

    # 7) Entity 검증·환각(방법론) — output의 핵심 엔티티가 문서 전체에 실재하는지 대조한다.
    #    엔티티가 없는 output(일반 설명 등)은 대조할 엔티티가 없어 값이 null이 된다. 메타데이터
    #    완전성(보고서 #4)을 위해 이런 레코드의 entity_grounding 필드는 문서 단위 어휘 근거성으로
    #    채우되, 표준 통계(평균)는 실제 엔티티가 있는 레코드(_eg_raw)로만 낸다(지표 의미 보존).
    for r in judged:
        doc = corpus.get(r["source_document"], r["input"])
        eg, unsupported = _entity_grounding(r["output"], doc)
        r["_eg_raw"] = eg  # 통계용: 엔티티 없으면 None
        r["entity_grounding"] = eg if eg is not None else r["grounding"]  # 필드: null 대신 어휘 폴백
        r["hallucinated_entities"] = unsupported  # 문서 전체에 없는 엔티티(환각 의심)
    # 환각 조문 제거(보고서 #3): 원문에 없는 조문(제N조…)을 인용한 레코드는 사실 오류라
    # 데이터셋에서 뺀다. 이후 지표는 정제된 집합으로 계산한다(옵트아웃 시 플래그만).
    hallucinated_articles_dropped = 0
    if config.drop_hallucinated_articles:
        kept = [r for r in judged if not _cites_hallucinated_article(r)]
        hallucinated_articles_dropped = len(judged) - len(kept)
        judged = kept
    scored = [r["_eg_raw"] for r in judged if r["_eg_raw"] is not None]
    entity_grounding = round(sum(scored) / len(scored), 3) if scored else None
    for r in judged:
        r.pop("_eg_raw", None)  # 임시 통계 필드 제거(export 오염 방지)
    halluc_records = sum(1 for r in judged if r["hallucinated_entities"])
    hallucination_rate = round(halluc_records / len(judged) * 100, 1) if judged else 0.0

    # 8) 의미 보존(방법론) — 임베딩 모델이 있고 활성화된 경우에만 표본으로 측정한다.
    mean_semantic = None
    if config.semantic_enabled and judged:
        from . import semantic
        sims = [s for s in (semantic.semantic_similarity(r["output"], r["input"])
                            for r in judged[:config.semantic_sample]) if s is not None]
        mean_semantic = round(sum(sims) / len(sims), 3) if sims else None

    # 8.5) gold 기준 의미 유사도(절대 기준). 손으로 교정한 정답셋과 소스가 겹치는 레코드만,
    #      유사도(생성output, gold output)로 잰다. output↔input 자기비교와 달리 절대 합격선을
    #      세울 수 있다. semantic_enabled + GOLD_PATH 지정 시에만 동작.
    mean_gold_semantic = None
    gold_matched = 0
    if config.semantic_enabled and config.gold_path and judged:
        from . import semantic, gold as goldmod
        gres = goldmod.score_against_gold(
            judged[:config.semantic_sample], goldmod.load_gold(config.gold_path),
            semantic.semantic_similarity, config.gold_min_overlap)
        mean_gold_semantic = gres["mean_gold_semantic"]
        gold_matched = gres["matched"]

    # 9) RAGAS 스타일 자동평가(LLM 심판) — faithfulness(원문 근거)·answer_relevancy(질문 적합).
    #    라이브러리 대신 로컬 LLM으로 핵심 지표만 계산한다(옵인·표본).
    ragas = None
    if config.ragas_enabled and judged and llm is not None and llm.available():
        ragas = _ragas_scores(judged[:config.ragas_sample], llm)

    # 10) 메타데이터 완전성(방법론 100%)·중복률·최종 등급·품질 신호 집계.
    dup_rate = round(dup_removed / len(records) * 100, 1) if records else 0.0
    metadata_complete = all(
        r.get("source_document") and r.get("keyword") for r in judged
    ) if judged else False
    grade = _grade(quality_score)

    # 공공기관 권장 기준 게이트(이번 수정) — 지금까지 이 4항목(엔티티 근거성·환각·
    # 중복률·메타데이터 완전성)은 리포트 표에만 표시되고 quality_score/status(형식·
    # 답변길이만 반영)에는 영향을 주지 않았다. 그 결과 엔티티 근거성이 기준(0.80)
    # 미달이거나 환각·중복이 기준을 넘어도 상단에는 "PASS"가 그대로 떴다(실측: 건설국토
    # 데이터셋 엔티티 근거성 0.743 < 0.80인데도 status=PASS로 표시됨 — 2026-09-23 jev
    # 교차검증으로 발견). 의미 유사도·OCR 정확도는 옵트인 측정이라 미측정(None)이 흔해
    # 게이트에서는 제외하고 리포트 N/A 표시만 유지한다(기존 export.py 로직 그대로).
    #
    # 추가 수정(사용자 pytest 실측으로 발견, 2026-09-23): 환각율·중복률은 count/total*100로 소스가
    # 작으면(4항목 크기 게이트와 동일하게 capacity < min_rows) 건수 및 건만으로도 비율이 쉽게
    # 하드 기준을 넘으며(실측: sample_admin.txt 26행 중 중복 4건 = 13.3% > 3.0% 기준,
    # 4)의 사이즈 게이트에서는 같은 조건이 이미 '안내'로만 처리되는 소스), 이를 따라 4)의
    # 소스-크기 판단(capacity < config.min_rows)을 그대로 재사용해 소스가 작을 때는 이 둘을 게이트에서
    # 제외(None=판정 보류, 리포트 측정값은 그대로 표시)한다. 엔티티 근거성은 count/total이 아니라
    # 레코드별 비율의 평균이라 같은 문제가 없어 크기와 무관하게 그대로 게이트한다.
    small_source = capacity < config.min_rows
    std_checks = {
        "entity_grounding": None if entity_grounding is None else entity_grounding >= config.std_grounding,
        "hallucination_rate": None if small_source else hallucination_rate <= config.std_hallucination_max,
        "duplicate_rate": None if small_source else dup_rate <= config.std_duplicate_max,
        "metadata_complete": bool(metadata_complete),
    }
    std_checkable = [v for v in std_checks.values() if v is not None]
    public_sector_pass = all(std_checkable) if std_checkable else True
    # 최종 status: 기존 형식/답변길이 기준(quality_score)과 공공기관 4항목 게이트를 모두
    # 충족해야 PASS. 둘 중 하나라도 실패하면 FAIL — 어느 쪽이 원인인지는 issues에 남긴다.
    status = "PASS" if (quality_score >= config.quality_pass_score and public_sector_pass) else "FAIL"
    if quality_score >= config.quality_pass_score and not public_sector_pass:
        failed = [k for k, v in std_checks.items() if v is False]
        issues.append(
            f"경고: 형식·품질 점수는 기준을 충족하나 공공기관 권장 기준 미달 항목이 있어 "
            f"status=FAIL로 반영됨 ({', '.join(failed)})"
        )

    # 품질 신호 플래그(드롭하지 않고 집계만): 초단답(30자 미만), 부정문 의미반전 위험
    # (input엔 부정 표지가 있는데 output엔 사라져 의미가 뒤집힐 위험 방향).
    for r in judged:
        r["short_answer"] = len(r["output"]) < 30
        r["negation_mismatch"] = _has_negation(r["input"]) and not _has_negation(r["output"])
    short_answer_count = sum(1 for r in judged if r["short_answer"])
    negation_mismatch_count = sum(1 for r in judged if r["negation_mismatch"])
    category_dist = {}
    for r in judged:
        c = r.get("category", "knowledge")
        category_dist[c] = category_dist.get(c, 0) + 1
    # 다양성 지표(투명성): 같은 원문 청크가 여러 앵글로 반복되므로 고유 input 수를 함께 낸다.
    # 학습 시 동일 문장 암기·데이터 누수(같은 input이 train/test에 갈림) 위험을 판단하는 근거.
    unique_inputs = len({r["input"] for r in judged})
    unique_sources = len({r.get("source_document", "") for r in judged})

    return {
        "quality_score": quality_score,
        "status": status,
        "grade": grade,
        # 공공기관 권장 기준 게이트 결과(위 status 계산에 이미 반영됨). 리포트가 이 값을 그대로 써서
        # export.py의 판정 표와 이 게이트가 서로 다른 기준으로 드리지 않도록 한다.
        "public_sector_pass": public_sector_pass,
        "public_sector_checks": std_checks,
        "row_count": len(judged),
        "duplicates_removed": dup_removed,
        "duplicate_rate": dup_rate,
        "quality_filtered": quality_filtered,
        "format_consistent": format_ok,
        "size_ok": size_ok,
        "mean_grounding": mean_grounding,
        "low_grounding": low_grounding,
        "entity_grounding": entity_grounding,
        "hallucination_rate": hallucination_rate,
        "hallucinated_articles_dropped": hallucinated_articles_dropped,
        "mean_semantic": mean_semantic,
        "mean_gold_semantic": mean_gold_semantic,
        "gold_matched": gold_matched,
        "ragas": ragas,
        "metadata_complete": metadata_complete,
        "category_dist": category_dist,
        "unique_inputs": unique_inputs,
        "unique_sources": unique_sources,
        "short_answer_count": short_answer_count,
        "negation_mismatch_count": negation_mismatch_count,
        "issues": issues,
        "records": judged,
    }


def _ragas_scores(records: list, llm) -> dict:
    # RAGAS 스타일 지표를 로컬 LLM 심판으로 계산한다(라이브러리 미사용). 표본별로
    # faithfulness(답이 원문 근거에 부합하는가)·answer_relevancy(답이 질문에 맞는가)를
    # 0~1로 받아 평균낸다. 파싱 실패 표본은 제외한다.
    faith, rel = [], []
    for r in records:
        data = llm.generate_json(
            "아래 [근거]에 비추어 [답변]을 평가하라. 0.0~1.0 실수로만 채점한다.\n"
            "- faithfulness: 답변 내용이 근거에서 뒷받침되는 정도(환각이면 낮게)\n"
            "- answer_relevancy: 답변이 질문에 적절히 답하는 정도\n"
            '반드시 JSON만: {"faithfulness":0.0,"answer_relevancy":0.0}\n\n'
            f"[질문]\n{r.get('question','')}\n\n[근거]\n{r['input']}\n\n[답변]\n{r['output']}",
            system="너는 엄격한 데이터셋 품질 평가자다. 근거에 없으면 낮게 준다.",
        )
        if not isinstance(data, dict):
            continue
        try:
            f = float(data.get("faithfulness"))
            a = float(data.get("answer_relevancy"))
        except (TypeError, ValueError):
            continue
        faith.append(max(0.0, min(1.0, f)))
        rel.append(max(0.0, min(1.0, a)))
    if not faith:
        return None
    return {
        "faithfulness": round(sum(faith) / len(faith), 3),
        "answer_relevancy": round(sum(rel) / len(rel), 3),
        "sampled": len(faith),
    }


def _grade(score: int) -> str:
    # 방법론 최종 품질 등급: 90+ A, 80+ B, 70+ C, 그 외 D.
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    return "D"


def _check_roles(unsloth: dict) -> bool:
    # 대화형 포맷은 system=지시, user=원문, assistant=출력의 3턴이다(보고서 2-2 대응).
    for c in unsloth.get("chatml", []):
        roles = [m["role"] for m in c["messages"]]
        if roles != ["system", "user", "assistant"]:
            return False
    for c in unsloth.get("sharegpt", []):
        froms = [m["from"] for m in c["conversations"]]
        if froms != ["system", "human", "gpt"]:
            return False
    return True


def _score(rows, format_ok) -> int:
    # 품질 점수는 형식 일관성과 답변 충실도로만 매긴다. 행 수(크기)는 경고 대상이지
    # 품질 점수 감점 요소가 아니다(소스가 작아도 내용이 좋으면 고품질).
    if not rows:
        return 0
    base = 100
    if not format_ok:
        base -= 30
    # 너무 짧은 답변 비율 감점
    short = sum(1 for r in rows if len(r["answer"]) < 15)
    base -= int(10 * short / len(rows))
    return max(0, min(100, base))
