"""매수 판단 조사 프롬프트(2026-11-27 사용자 요청) — J·P·Q·U탭 후보 회사를 AI에게 조사시키는 글을 만든다

- 화면 J·P·Q·U의 회사 줄마다 [조사 프롬프트] 버튼 → 이 모듈이 글을 만들고 사용자가 복사해 AI(웹 검색 되는 것)에 붙여 넣는다.
- 1단계: 복사만(AI 답을 앱에 다시 넣는 기능 없음). 앱은 아무것도 바꾸지 않음(DB 읽기만).
- 구성(사용자 승인): 1 목적 · 2 앱이 이미 아는 사실(기준일) · 3 뽑힌 이유(탭별, 화면이 보낸 값) · 4 그 근거가 무너질 조건(탭별)
  · 5 공통 점검 ①~⑬ · 6 업종 추가 질문(업종코드로) · 7 지킬 것 · 8 답 형식.
  v4(2026-12-06, 원익머트리얼즈 조사 사례): 4 투자 논지와 믿음을 맨 앞에 넣고 5 무너질 조건 · 6 공통 점검 ①~⑱ · 7 업종 · 8 지킬 것 · 9 답 형식 · 10 이어서 조사. 한장조사(Claude) 결과가 있으면 자동으로 요약해 넣음.
- 한장조사 폴더·Claude 쪽 프로젝트는 건드리지 않는다(앱 DB에 이미 읽어 둔 hj_* 표만 읽음).
리서치 참고자료이며 투자자문이 아님
"""
import datetime as dt
import re

from . import db

VERSION = "조사양식 v4.1"   # v4.1(2026-12-07): 7절 업종 질문을 AI가 실제 전방 산업을 확인해 직접 정함(업종코드 질문 목록은 넣지 않음) / v4(2026-12-06): 4절 투자 논지와 믿음(한 문장 논지·이익 동인·신뢰도 근거표·3단 판정), 점검 ⑭~⑱, 업종 질문 보정 / v3: 이어서 조사할 질문
TABS = {"J": "J. 성장 조건 분류", "P": "P. 우상향 저평가(ROE 적정가)", "Q": "Q. 적정 PER 주가", "U": "U. 우상향 저평가(10년 최저 PBR 적정가)"}

# 4. 탭별 '이 근거가 무너질 조건' — 먼저 확인할 것
BREAK = {
    "P": ["적정가 = ROE × BPS ÷ 10 × 보정 — 미래 ROE·BPS 컨센서스가 믿을 만한가(추정 증권사 수, 마지막 갱신일, 최근 3~6개월 하향 여부)",
          "올해~내후년 ROE 상승이 일회성(자산 매각·환입·환율 이익)이나 업황 정점에 기대고 있지 않은가",
          "우상향(작년 < 올해 < 내년 < 내후년)이 회사 가이던스·수주·업황 자료로 뒷받침되는가, 증권사 추정만의 낙관인가"],
    "U": ["적정가 = 10년 중 가장 낮았던 연말 PBR × 미래 BPS — 그 최저 PBR을 기록한 해의 상황이 지금과 비슷한가. "
          "업종이 구조적으로 나빠지기 전(또는 일시적 호황기)의 PBR이라면 기준으로 의미가 없음",
          "BPS를 깎을 일이 있는가: 자산 손상차손, 대규모 적자, 배당·자사주 외 자본 감소, 유상증자 희석",
          "우상향(작년 < 올해 < 내년 < 내후년) 컨센서스가 믿을 만한가(추정 증권사 수·갱신일·하향 여부)"],
    "Q": ["적정 PER = (1 − g/ROE) ÷ (Ke − g) — 쓴 ROE가 지속 가능한 수준인가(업황 정점 ROE면 과대평가)",
          "컨센서스 순이익에 일회성이 섞였는가, 지배주주 순이익 기준이 맞는가",
          "요구수익률(Ke)과 성장률(g) 가정이 이 회사 위험(부채·업황 변동·지배구조)에 비해 낮지 않은가"],
    "J": ["성장(매출·영업이익률·EPS 증가)이 수요 증가인가, 가격 상승·원가 하락 같은 일시 요인인가",
          "성장을 만드는 사업부·제품이 무엇이고 그 수요가 몇 년 이어질 근거(수주잔고·계약·증설)가 있는가",
          "성장에 필요한 투자·운전자본 때문에 현금흐름이 나빠지거나 증자가 필요해지지 않는가"],
}

# 5. 공통 점검 ①~⑬ (사용자 승인 목록)
CHECKS = [
    ("① 컨센서스의 질", "추정 증권사 수, 마지막 갱신일, 증권사 간 차이, 회사 가이던스와의 차이"),
    ("② 이익의 질", "일회성 손익, 영업현금흐름 ÷ 순이익, 재고·매출채권 증가, 설비투자 대비 감가상각"),
    ("③ 업황과 사이클 위치", "제품 가격·원가 차이(스프레드), 가동률, 경쟁사 증설·감산, 수요 산업 — 지금이 사이클의 어디인가"),
    ("④ 경쟁력", "점유율, 가격 결정력, 대체 위협 — 높은 ROE가 이어질 이유"),
    ("⑤ 자본 배분", "배당 정책, 자사주 매입·소각 여부, 대규모 투자 계획, 인수합병"),
    ("⑥ 지분 희석 위험", "유상증자, 전환사채·신주인수권부사채 잔액과 전환가 조정(리픽싱) 조건, 보호예수 해제 물량"),
    ("⑦ 지배구조", "최대주주 지분과 변동, 승계, 계열사 내부거래·지원, 감사의견, 감사인 교체"),
    ("⑧ 숨은 재무 위험", "차입금 만기 구조, 소송·지급보증 같은 우발채무, 환율 노출"),
    ("⑨ 정책·규제", "업종 구조조정 정책, 환경규제(탄소배출권 등), 관세·무역 — 현재 진행 단계"),
    ("⑩ 시장 측면", "하루 거래대금(유동성), 외국인·기관 보유 추이, 공매도 잔고, 최근 1년 주가 흐름, 기업가치 제고(밸류업) 공시 여부"),
    ("⑪ 저평가 이유 가설", "시장이 왜 이 가격에 두는가 — 가설 3개와 각각의 근거·반박 (가장 중요)"),
    ("⑫ 계기와 일정", "재평가 계기(실적·정책·업황 반등)와 시기, 다음 실적 발표일, 배당 기준일·주주총회"),
    ("⑬ 판단을 바꿀 조건", "무엇이 확인되면 매수 근거가 무너지는가, 앞으로 지켜볼 지표"),
    # v4(2026-12-06): 원익머트리얼즈 조사에서 결론을 좌우한 질문
    ("⑭ 고객 구성", "상위 고객별 매출 비중(%)과 출처(사업보고서 '주요 매출처' 등), 상위 고객의 투자 계획이 바뀌면 이 회사 매출에 닿는 경로"),
    ("⑮ 수요 일정표", "고객사(전방)의 증설·신규 라인 가동 시기(공장별·연도별), 물량 증가가 끊기는 공백 구간이 있는가"),
    ("⑯ 고객·전방 기업 발언", "고객사·전방 기업의 최근 실적발표·컨퍼런스콜에서 나온 수요·공급 기간 발언(날짜)"),
    ("⑰ 증권사 의견 변화", "최근 3개월 목표주가·이익 추정 변경과 그 이유(물량·가격·비용·환율 중 무엇)"),
    ("⑱ 성장 속도", "분기 매출 전년 같은 분기 대비 증가율 최근 5~8분기 — 빨라지는가 느려지는가(DART 분기·반기보고서로 계산, 계산식 표시)"),
]

# (v4.1부터 프롬프트에 넣지 않음 — 7절은 AI가 실제 전방 산업을 확인해 질문을 정함. 업종코드 분류 참고용으로만 남김)
# 6. 업종 추가 질문 — 업종코드(한국표준산업분류) 앞 2자리로 고름. 기본틀(①~⑬)은 그대로 두고 덧붙이는 질문
INDUSTRY = [
    ((19, 20), "석유정제·화학", ["주력 제품의 원료 대비 제품 가격 차(예: 나프타 대비 에틸렌·폴리머)가 최근 1~3년 어디쯤인가",
                             "중국·중동 증설이 이 회사 제품 수급에 주는 영향과 시기",
                             "국내 석유화학 구조조정(설비 감축·통합) 논의가 있다면 현재 단계와 이 회사에 미치는 영향",
                             "고부가(스페셜티) 제품 비중과 그 추세"]),
    ((21, 21), "의약품·바이오", ["매출을 받치는 제품·기술수출 계약과 그 만기", "임상·허가 일정과 실패 시 영향",
                              "연구개발비 회계 처리(비용 처리인가 자산화인가)", "자금이 몇 년 버티는가(현금 소진 속도)"]),
    ((26, 26), "반도체·전자부품", ["주요 고객과 매출 비중, 고객사 투자·재고 사이클 위치", "제품 세대 교체에서 이 회사 위치(점유율·인증)",
                                "가격 하락 압력과 원가 구조",
                                "(소재·부품·장비) 매출이 고객의 웨이퍼 투입량·공정 수·라인 가동 일정에 비례하는가, 메모리 가격에 비례하는가"]),
    ((27, 27), "의료·정밀기기", ["주력 제품 인허가(국가별)와 보험 수가", "수출 지역과 환율 영향", "경쟁 제품 대비 차별점"]),
    ((28, 28), "전기장비·2차전지", ["수주잔고와 납기, 주요 고객 집중도", "원재료(구리·리튬 등) 가격 전가 구조", "증설 투자 규모와 가동률"]),
    ((29, 29), "기계·장비", ["수주잔고·신규 수주 추이", "전방 산업의 투자 사이클 위치", "애프터서비스·부품 매출 비중"]),
    ((30, 30), "자동차·부품", ["주요 완성차 고객과 비중, 차종별 노출(전기차·하이브리드)", "단가 인하 압력과 원가 전가", "해외 공장·관세 영향"]),
    ((31, 31), "조선·운송장비", ["수주잔고(척수·금액·인도 시기)와 선가 추이", "저가 수주 물량이 실적에서 빠지는 시기", "인력·후판 가격 부담"]),
    ((24, 25), "철강·금속", ["제품 가격과 원료(철광석·고철·비철) 가격 차", "중국 수출 물량과 무역 규제", "전방(건설·자동차·조선) 수요"]),
    ((10, 12), "음식료", ["원재료(곡물·설탕·유지 등) 가격과 판가 인상 시점", "해외 매출 비중과 성장", "유통 채널 변화"]),
    ((17, 17), "펄프·종이", ["펄프 가격과 판가 인상·전가 시점(최근 가격 담합 제재·소송 같은 판가 관련 쟁점 포함)",
                         "인쇄용지 수요 감소 속도와 산업용지·포장재·특수지로의 전환", "수입지 가격과 환율", "설비 가동률·노후 설비 정리 계획"]),
    ((13, 18), "섬유·의복·생활소재", ["원재료(펄프·면화 등) 가격과 판가 전가", "주요 고객(브랜드) 주문 동향", "설비 노후·구조조정 계획"]),
    ((41, 42), "건설", ["미분양·미착공 사업장과 부동산 PF 보증 규모", "수주잔고 구성(주택·플랜트·해외)", "원가율 추이와 추가 원가 위험"]),
    ((45, 47), "유통·도소매", ["점포·채널별 매출 추이와 온라인 전환", "재고 회전과 판촉 비용", "임차료·인건비 부담"]),
    ((49, 52), "운송·물류", ["운임 지수 추이와 계약 구조(장기·스팟)", "연료비 전가", "선박·항공기 등 자산 투자와 부채"]),
    ((58, 63), "소프트웨어·IT·인터넷", ["반복 매출(구독·유지보수) 비중과 이탈률", "주요 고객·플랫폼 의존도", "인건비 증가와 수익성"]),
    ((59, 60), "미디어·콘텐츠", ["작품·아티스트 일정과 흥행 의존도", "판권·플랫폼 계약 구조", "제작비 회계 처리"]),
    ((61, 61), "통신", ["가입자·가입자당 매출 추이", "설비투자 주기", "요금 규제"]),
    ((35, 39), "전기·가스·환경", ["요금 규제와 원가 전가 구조", "설비투자와 차입", "정책 변화(에너지 전환)"]),
    ((64, 66), "금융", ["(은행) 예대마진·연체율·충당금 / (보험) 신계약 마진·해지율 / (증권) 거래대금·부동산 PF 노출",
                    "자본비율과 배당 여력", "금리 변화 민감도"]),
    ((68, 68), "부동산", ["보유 자산 감정가와 장부가 차이", "임대율·임대료 추이", "차입 만기와 금리"]),
    ((70, 75), "전문·과학·사업 서비스", ["주요 고객·계약 기간", "인력 확보와 단가", "정부 사업 의존도"]),
]
GENERIC_INDUSTRY = ["이 업종의 핵심 지표(가격·물량·가동률 중 무엇이 이익을 좌우하는가)와 그 최근 추세", "업종 안 경쟁사 2~3곳과 비교한 수익성·성장"]


def _v(conn, code, y, k, per="FY"):
    r = db.current_fact(conn, code, y, k, per)
    return None if r is None else r["value"]


def _eok(v):
    return None if v is None else v / 1e8


def _n(v, d=0, unit=""):
    if v is None:
        return "–"
    s = f"{v:,.{d}f}"
    return s + unit


def industry(induty_code):
    s = str(induty_code or "").strip()
    if len(s) < 2 or not s[:2].isdigit():
        return None, GENERIC_INDUSTRY
    two = int(s[:2])
    for (a, b), name, qs in INDUSTRY:
        if a <= two <= b:
            return name, qs
    return None, GENERIC_INDUSTRY


def _fr(conn, code, y, k, per="FY"):
    return db.current_fact(conn, code, y, k, per)


def _financials(conn, code, cy):
    """최근 5년 실적 표. 자료 충돌·주식 수 보정·지배순이익 대체 계산은 칸에 표시하고 아래에 이유(2026-11-28)"""
    ys = [y for y in range(cy - 5, cy) if _v(conn, code, y, "acc_revenue") is not None]
    if not ys:
        return ["(DART 실적 없음)"], None
    head = ("| 연도 | 매출(억) | 영업이익(억) | 지배순이익(억) | 당기순이익(억, 비지배 포함) | 영업현금흐름(억) | 설비투자(억) | 감가상각(억) | "
            "영업이익률 | ROE(지배 기준) | ROA(당기순이익 기준) | 부채비율 | EPS(원) | BPS(원) |")
    L, notes = [head, "|" + "---|" * 14], []
    for y in ys:
        g = lambda k: _v(conn, code, y, k)
        from . import standards
        dep, dep_note = standards.da_amount(lambda yy, k: _v(conn, code, yy, k), y, standards.wr_ebitda(conn, code, y), g("acc_op"))
        if dep is not None and dep_note.startswith("WiseReport"):
            notes.append(f"- § {y}년 감가상각: {dep_note}")
        nio_r, eps_r, bps_r, roe_r = _fr(conn, code, y, "acc_ni_owner"), _fr(conn, code, y, "eps"), _fr(conn, code, y, "bps"), _fr(conn, code, y, "roe")
        nio = "–" if nio_r is None or nio_r["value"] is None else _n(_eok(nio_r["value"])) + ("‡" if nio_r["source"] == "derived" else "")
        conflict = any(r is not None and r["value"] is None and (r["status_note"] or "").startswith("자료 충돌") for r in (eps_r, roe_r))
        adj = lambda r: r is not None and r["value"] is not None and "주식 수 보정:" in (r["status_note"] or "")
        eps = "**자료 충돌**" if conflict else _n(g("eps")) + ("†" if adj(eps_r) else "")
        roe = "**자료 충돌**" if conflict else _n(g("roe"), 1, "%")
        bps = _n(g("bps")) + ("†" if adj(bps_r) else "")
        L.append(f"| {y} | {_n(_eok(g('acc_revenue')))} | {_n(_eok(g('acc_op')))} | {nio} | {_n(_eok(g('acc_ni')))} | "
                 f"{_n(_eok(g('acc_ocf')))} | {_n(_eok(g('acc_capex_ppe')))} | {_n(_eok(dep))}{'§' if dep is not None and dep_note.startswith('WiseReport') else ''} | {_n(g('op_margin'), 1, '%')} | {roe} | "
                 f"{_n(g('roa'), 1, '%')} | {_n(g('debt_ratio'), 0, '%')} | {eps} | {bps} |")
        if conflict:
            r = eps_r if eps_r is not None and (eps_r["status_note"] or "").startswith("자료 충돌") else roe_r
            notes.append(f"- {y}년 **자료 충돌**: 지배순이익 {_n(_eok(g('acc_ni_owner')))}억원과 보고서 EPS {_n(g('acc_eps_basic'))}원의 부호가 다름 — "
                         "앱은 이 해의 EPS·ROE를 판정에서 뺐음. DART 원문(연결 손익계산서의 지배기업 소유주지분 순이익·기본주당이익)으로 어느 쪽이 맞는지 확인해 주세요.")
        if nio_r is not None and nio_r["source"] == "derived" and nio_r["value"] is not None:
            notes.append(f"- ‡ {y}년 지배순이익: {nio_r['status_note']}")
        for k, nm in (("acc_revenue", "매출"), ("acc_op", "영업이익"), ("acc_ni_owner", "지배순이익")):
            fr = _fr(conn, code, y, k)
            if fr is not None and "처음 보고한 숫자" in (fr["status_note"] or ""):
                first = fr["status_note"].split("처음 보고한 숫자", 1)[1].split("·")[0].strip()
                try:
                    num, rest = first.split("(", 1)
                    first = f"{float(num.replace(',', '')) / 1e8:,.0f}억({rest}"
                except ValueError:
                    pass
                notes.append(f"- {y}년 {nm}: 표는 나중에 고쳐 실은 숫자, 처음 보고한 숫자는 {first}")
        for nm, r in (("EPS", eps_r), ("BPS", bps_r)):
            if adj(r):
                notes.append(f"- † {y}년 {nm} {r['status_note'].split('주식 수 보정:', 1)[1].strip()[:160]} (지금 주식 수 기준)")
    seen = []
    L += [""] + [x for x in notes if not (x in seen or seen.append(x))] if notes else []
    part = None
    for per, nm in (("Q3", "3분기 누적"), ("H1", "반기 누적"), ("Q1", "1분기")):
        rv, op = _v(conn, code, cy, "acc_revenue", per), _v(conn, code, cy, "acc_op", per)
        if rv is not None:
            pr, pp = _v(conn, code, cy - 1, "acc_revenue", per), _v(conn, code, cy - 1, "acc_op", per)
            gr = f" (전년 같은 기간 대비 매출 {((rv / pr - 1) * 100):+.1f}%)" if pr else ""
            part = f"{cy}년 {nm}: 매출 {_n(_eok(rv))}억 · 영업이익 {_n(_eok(op))}억{gr}" + (f" · 전년 같은 기간 영업이익 {_n(_eok(pp))}억" if pp is not None else "")
            break
    return L, part


def _cons_by_year(conn, code):
    by = {}
    for r in [dict(x) for x in db.latest_consensus(conn, code)]:
        by.setdefault(r["target_year"], {}).setdefault(r["metric"], r)
    return by


def _consensus(conn, code, P, short=False):
    cy = P["current"]
    by = _cons_by_year(conn, code)
    ys = [y for y in (cy, cy + 1, cy + 2) if y in by]
    if not ys:
        return ["(증권사 추정치 없음 — 컨센서스가 없는 회사)"]
    try:
        from . import standards
        F = standards.factors(conn, code, P)
    except Exception:          # noqa: BLE001
        F = {}
    L = ["| 해 | 매출(억) | 영업이익(억) [보정] | 순이익(억) [보정] | EPS(원) [보정] | BPS(원) | ROE | 추정 증권사 수 | 기준일 · 출처 |", "|" + "---|" * 9]
    for y in ys:
        m = by[y]
        g = lambda k: (m.get(k) or {}).get("value")

        def wf(k):                         # 이익 숫자 옆에 보정값(×0.83, 3개월 급하향이면 ×0.73 — 컨센 실제 달성률 가운데값). 매출·BPS는 보정 안 함
            v = g(k)
            f = (F.get((y, k)) or (None,))[0]
            return _n(v) if v is None or not f else f"{_n(v)} [{_n(v * f)}]"
        anyr = next(iter(m.values()))
        ns = [x.get("n_estimates") for x in m.values() if x.get("n_estimates") is not None]
        n_est = max(ns) if ns else None
        ntxt = f"{n_est}곳" if n_est and n_est > 1 else (f"{n_est}곳 · 원천 1/미상" if n_est == 1 else "미상 · 원천 1/미상")
        L.append(f"| {y}E | {_n(g('revenue'))} | {wf('op_income')} | {wf('net_income')} | {wf('eps')} | {_n(g('bps'))} | "
                 f"{_n(g('roe'), 1, '%')} | {ntxt} | {anyr['as_of']} · {anyr['provider']} |")
    fs = sorted({(F.get((y, 'eps')) or (None, None))[1] for y in ys} - {None})
    L.append("- [보정] = 원래 값 × 앱 보정계수(근거는 판정 기준 5번째 줄)" if short else
             f"- [보정] = 원래 값 × 앱 보정계수(컨센서스 실제 달성률 가운데값 0.83, 3개월 사이 5% 넘게 하향이면 0.73)" + (f" · {'; '.join(fs)[:200]}" if fs else ""))
    # 변화: 영업이익·EPS 컨센서스가 3·6·12개월 전보다 얼마나 바뀌었나. 판정 기준 4번째 줄·보정계수와 같은 계산(report.consensus_trend:
    # 월말 값끼리 비교)을 씀 — 예전엔 여기만 '오늘 − 90일' 방식이라 같은 요청문 안에서 숫자가 달랐음(2026-12-08 수정)
    from .report import consensus_trend
    ch = []
    try:
        tr = consensus_trend(conn, code, P)
    except Exception:          # noqa: BLE001
        tr = {}
    for y in (cy, cy + 1):
        for k, nm in (("op_income", "영업이익"), ("eps", "EPS")):
            ser = (tr.get("series") or {}).get(f"{y}:{k}") or []
            it = next((x for x in tr.get("summary") or [] if x["year"] == y and x["metric"] == k), None)
            if not it or len(ser) < 2:
                continue
            idx = {m_: (d_, v_) for m_, d_, v_ in ser}
            lm = ser[-1][0]
            parts = []
            for mth in (3, 6, 12):
                t_ = int(lm[:4]) * 12 + int(lm[5:]) - 1 - mth
                old = idx.get(f"{t_ // 12:04d}-{t_ % 12 + 1:02d}")
                if not old:
                    continue
                pc, tag = it["ch"].get(mth), it["tag"].get(mth)
                parts.append(f"{mth}개월 전 {_n(old[1])}({old[0]})" + (f" {pc:+.1f}%" if pc is not None else "") + (f" {tag}" if tag else ""))
            if parts:
                ch.append(f"- {y}E {nm}: 지금 {_n(it['value'])}({it['as_of']}) ← " + ", ".join(parts))
    if ch:
        L += ["", "컨센서스 변화(영업이익 억원 · EPS 원 · 월말 값끼리 비교, 판정 기준 4번째 줄과 같은 계산):"] + ch
    return L


def _thesis_numbers(conn, code, P):
    """4절 재료 — 마지막 실적 영업이익과 컨센서스 영업이익(원래 값), 필요한 성장률(계산식 표시). 앱 숫자만 씀"""
    cy = P["current"]
    ly = next((y for y in range(cy - 1, cy - 4, -1) if _v(conn, code, y, "acc_op") is not None), None)
    if ly is None:
        return []
    op = _eok(_v(conn, code, ly, "acc_op"))
    by = _cons_by_year(conn, code)
    L = [f"- 마지막 실적 영업이익: {ly}년 {_n(op)}억원 (DART)"]
    for y in (cy, cy + 1, cy + 2):
        v = ((by.get(y) or {}).get("op_income") or {}).get("value")
        if v is None:
            continue
        if op and op > 0:
            L.append(f"- {y}E 컨센서스 영업이익 {_n(v)}억원 → 필요한 성장 = {_n(v)} ÷ {_n(op)} − 1 = {(v / op - 1) * 100:+.0f}%"
                     + (f" (연평균 {((v / op) ** (1 / (y - ly)) - 1) * 100:+.0f}%)" if v > 0 and y - ly > 1 else ""))
        else:
            L.append(f"- {y}E 컨센서스 영업이익 {_n(v)}억원 (마지막 실적이 0 이하라 성장률 계산 안 함)")
    return L


CF_GAP = 30.0      # 보완 B ②: EPS 3개월 수정률 − 영업이익 3개월 수정률이 이 %p 이상이면 경고


def consensus_flags(conn, code, P, nd=None):
    """컨센서스 일회성 경고(2026-11-28 사용자 결정). 반환: [문장]
    ① 같은 해 컨센 순이익 > 영업이익인데 순차입금 > 0(빚이 있어 이자를 내는 회사가 영업이익보다 많이 번다고 봄) → '영업 밖 이익 전제'
    ② 3개월 EPS 컨센 변화율 − 영업이익 컨센 변화율 ≥ 30%p → 'EPS 상향이 영업에서 오지 않음'(영업이익 기준값이 0 이하면 계산 안 함)"""
    cy = P["current"]
    out = []
    if nd is None:
        try:
            from . import goodco
            nd = goodco.Data(conn, code, P).net_debt()[0]
        except Exception:      # noqa: BLE001
            nd = None
    by = _cons_by_year(conn, code)
    for y in (cy, cy + 1, cy + 2):
        m = by.get(y) or {}
        ni, op = (m.get("net_income") or {}).get("value"), (m.get("op_income") or {}).get("value")
        if ni is not None and op is not None and ni > op and nd is not None and nd > 0:
            out.append(f"영업 밖 이익 전제: {y}E 컨센 순이익 {_n(ni)}억 > 영업이익 {_n(op)}억인데 순차입금 {_n(nd)}억(빚이 있음) — "
                       "자산 매각·평가이익 같은 일회성을 전제했을 수 있음")
    # ③ 갱신 늦음 의심(2026-12-01 대한유화): 올해 컨센서스가 이미 발표된 누적 실적(분기 누적)보다 작음
    m = by.get(cy) or {}
    for per, nm in (("Q3", "3분기"), ("H1", "반기"), ("Q1", "1분기")):
        cum = {k: _v(conn, code, cy, a, per) for k, a in (("revenue", "acc_revenue"), ("op_income", "acc_op"), ("net_income", "acc_ni_owner"))}
        if all(v is None for v in cum.values()):
            continue
        for k, lab in (("op_income", "영업이익"), ("revenue", "매출"), ("net_income", "순이익")):
            c, a = (m.get(k) or {}).get("value"), cum[k]
            if c is not None and a is not None and a > 0 and c < a / 1e8:
                out.append(f"컨센서스 갱신 늦음 의심: {cy}E {lab} 컨센 {_n(c)}억 < 이미 발표된 {nm} 누적 {_n(a / 1e8)}억 — 실적 발표 뒤 추정이 안 바뀐 증권사가 섞였을 수 있음")
        break
    try:
        from .report import consensus_trend
        tr = {(it["year"], it["metric"]): it for it in consensus_trend(conn, code, P).get("summary", [])}
    except Exception:          # noqa: BLE001
        tr = {}
    for y in (cy, cy + 1):
        e, o = tr.get((y, "eps")), tr.get((y, "op_income"))
        if not e or not o:
            continue
        ce, co = e["ch"].get(3), o["ch"].get(3)
        if ce is None or co is None or e["tag"].get(3) or o["tag"].get(3):
            continue
        if ce - co >= CF_GAP:
            out.append(f"EPS 상향이 영업에서 오지 않음: {y}E EPS 컨센 3개월 {ce:+.0f}% vs 영업이익 {co:+.0f}% (차이 {ce - co:.0f}%p ≥ {CF_GAP:.0f}%p)")
    return out


def _survival(conn, code, P):
    """2절 맨 앞 '생존·빚' 칸(2026-11-28 사용자 결정)"""
    from . import goodco
    cy = P["current"]
    D = goodco.Data(conn, code, P)
    last = D.years[-1] if D.years else cy - 1
    L = []
    nd, when = D.net_debt()
    L.append(f"- {goodco.nd_ebitda_text(D, last)}")
    if nd is None and "미식별" in (when or ""):
        # 차입금이 '금융부채' 묶음 줄에 들어 있는 회사: 원본 줄을 그대로 보여 줌(차입금만 따로 표시되지 않아 순차입금은 만들지 않음, 2026-11-28 전수 점검 D1)
        try:
            from . import audit
            r = conn.execute("SELECT source_ref FROM facts WHERE stock_code=? AND fiscal_year=? AND period='FY' AND metric='acc_liab' AND is_current=1",
                             (code, last)).fetchone()
            ev = audit.raw_lines(code, r["source_ref"] if r else None, r"금융부채$|차입|사채$")
            if ev and "없음" not in ev[:20]:
                L.append(f"- 참고 — 본문의 금융부채·차입 줄{ev.split('원본 줄', 1)[1] if '원본 줄' in ev else ev} "
                         "(차입금이 금융부채 묶음 안에 있어 따로 알 수 없음 — 주석의 차입금 명세로 확인해 주세요)")
        except Exception:      # noqa: BLE001
            pass
    icr, icr_t = goodco.interest_cover(D, last)
    L.append(f"- {icr_t}" + (" — 1배 미만: 영업이익으로 이자를 다 못 냄" if icr is not None and icr < 1 else ""))
    fcf = []
    for y in range(cy - 5, cy):
        o, c = _v(conn, code, y, "acc_ocf"), _v(conn, code, y, "acc_capex_ppe")
        if o is not None and c is not None:
            fcf.append((y, (o - c) / 1e8))
    if fcf:
        L.append(f"- 영업현금흐름 − 설비투자(유형자산 취득) {fcf[0][0]}~{fcf[-1][0]} 합 {_n(sum(v for _, v in fcf))}억 "
                 f"({', '.join(f'{y} {_n(v)}' for y, v in fcf)})" + (f" · {5 - len(fcf)}개 연도 자료 없음" if len(fcf) < 5 else ""))
    else:
        L.append("- 영업현금흐름 − 설비투자: 자료 없음")
    since = (dt.date.today() - dt.timedelta(days=3 * 365)).strftime("%Y%m%d")
    rx = "유상증자|전환사채|신주인수권|교환사채|주식관련사채"
    hits = [f"{str(r['d'])[:4]}-{str(r['d'])[4:6]}-{str(r['d'])[6:8]} {r['t']}" for r in conn.execute(
        "SELECT rcept_dt d, report_nm t FROM disclosures WHERE stock_code=? AND rcept_dt>=? UNION "
        "SELECT rcept_dt d, title t FROM events WHERE stock_code=? AND rcept_dt>=? ORDER BY d DESC", (code, since, code, since))
        if __import__("re").search(rx, r["t"] or "")]
    L.append("- 최근 3년 유상증자·전환사채 등 공시: " + ("; ".join(hits[:6]) if hits else "앱이 받은 공시 목록에는 없음(목록 밖일 수 있으니 확인)"))
    return L, nd


def _remaining(conn, code, P):
    """남은 분기에 필요한 이익: (올해 컨센 영업이익 − 누적 영업이익)과 필요한 남은 분기 이익률"""
    cy = P["current"]
    m = _cons_by_year(conn, code).get(cy) or {}
    cop, crev = (m.get("op_income") or {}).get("value"), (m.get("revenue") or {}).get("value")
    for per, nq, nm in (("Q3", 1, "3분기"), ("H1", 2, "반기"), ("Q1", 3, "1분기")):
        rv, op = _v(conn, code, cy, "acc_revenue", per), _v(conn, code, cy, "acc_op", per)
        if rv is None or op is None:
            continue
        if cop is None or crev is None:
            return f"- 남은 {nq}개 분기에 필요한 이익: 올해 컨센서스가 없어 계산 못 함"
        rv, op = rv / 1e8, op / 1e8
        rem_op, rem_rev = cop - op, crev - rv
        cm = op / rv * 100 if rv else None
        need = rem_op / rem_rev * 100 if rem_rev > 0 else None
        t = (f"- 남은 {nq}개 분기에 필요한 이익: 올해 컨센 영업이익 {_n(cop)}억 − {nm} 누적 {_n(op)}억 = **{_n(rem_op)}억**, "
             f"필요한 이익률 {_n(need, 1, '%')} (남은 매출 {_n(rem_rev)}억 기준) vs {nm} 누적 이익률 {_n(cm, 1, '%')}")
        if rem_op < 0 and op > 0:
            t += " — ⚠ 올해 컨센서스가 이미 달성한 누적 실적보다 낮음: 실적 발표 뒤 추정이 갱신되지 않았을 가능성(올해 컨센서스로 낸 판정·적정가는 낮게 잡혀 있을 수 있음)"
        return t
    return None


def _segments(conn, code):
    from . import segments
    asof, mix = segments.latest_mix(conn, code)
    if not mix:
        return "(사업부 구성비 자료 없음)"
    return f"{asof} 기준 · " + ", ".join(f"{m['name']} {m['pct']:.1f}%" for m in mix if m.get("pct") is not None) + f" (출처 {mix[0].get('source') or '–'})"


FIX_TITLE = re.compile(r"^\s*\[(기재|첨부|발행조건)?정정\]\s*")


def sales_mix_lines(conn, code):
    """지역별·제품별 매출(최근 정기보고서 원문 표 · 합계가 누적 매출과 맞을 때만). 없으면 [미수집]과 이유"""
    from . import factsheet as fs
    from .pipeline import latest_report
    from .collectors import dart_mix
    lr = latest_report(conn, code)
    miss = "원문 II장 '매출 및 수주상황'·영업부문 주석에서 지역별·제품별 매출을 찾을 것"
    if not lr:
        return [f"- 지역별·제품별 매출: {fs.MISSING}(DART 정기보고서 매출 자료 없음) — {miss}"]
    rc, y, per, rev = lr
    try:
        r = dart_mix.read(code, rc, rev, allow_fetch=False)
    except Exception as e:     # noqa: BLE001
        r, err = None, f"원문 읽기 실패({type(e).__name__})"
    else:
        err = "원문을 아직 받지 않음 — [갱신] 때 받음"
    when = f"{y} {({'FY': '연간', 'Q1': '1분기', 'H1': '반기', 'Q3': '3분기 누적'})[per]}"
    if r is None:
        return [f"- 지역별·제품별 매출: {fs.MISSING}({err}) — {miss}"]
    L = []
    if r["geo"]:
        g = r["geo"]
        L.append(f"- 지역별 매출({when}, 연결 · DART 원문 영업부문 주석 '지역에 대한 공시' · 접수번호 {rc}): "
                 + ", ".join(f"{i['name']} {i['pct']:.1f}%({i['value'] / 1e8:,.1f}억)" for i in sorted(g["items"], key=lambda i: -i["value"]))
                 + (f" · {g['note']}" if g.get("note") else ""))
    else:
        L.append(f"- 지역별 매출: {fs.MISSING}({r['geo_why']}) — 원문 영업부문 주석·II장을 찾을 것")
    if r["prod"]:
        it = sorted(r["prod"]["items"], key=lambda i: -i["value"])
        top, rest = it[:8], it[8:]
        L.append(f"- 제품별 매출({when}, 연결 · DART 원문 II장 '주요 제품 및 서비스' 표 · 접수번호 {rc}): "
                 + ", ".join(f"{i['name']} {i['pct']:.1f}%" for i in top)
                 + (f", 나머지 {len(rest)}개 합 {sum(i['pct'] for i in rest):.1f}%" if rest else ""))
    else:
        L.append(f"- 제품별 매출: {fs.MISSING}({r['prod_why']}) — 원문 II장 '주요 제품 및 서비스'를 찾을 것")
    return L


TYPE_MIX = {"제품", "상품", "서비스", "용역", "기타", "임대", "공사", "수수료", "제품매출", "상품매출", "기타매출", "용역매출"}


def seg_is_type_mix(conn, code):
    """WiseReport 구성비가 사업부가 아니라 매출 유형(제품/상품/서비스)만으로 돼 있으면 True(C5·N8 임시 표시)"""
    from . import segments
    try:
        _, mix = segments.latest_mix(conn, code)
    except Exception:          # noqa: BLE001
        return False
    names = {re.sub(r"\s|\(.*?\)", "", m.get("name") or "") for m in (mix or [])}
    return bool(names) and names <= TYPE_MIX


def _disclosures(conn, code, since, fold=False):
    """fold=True(v4.3 C4): 정정 공시를 한 줄로 묶음(날짜 범위 · 건수 · 원래 보고서 이름)"""
    out, fixes = [], []
    for r in conn.execute("SELECT rcept_dt d, report_nm t, rcept_no n FROM disclosures WHERE stock_code=? AND rcept_dt>=? "
                          "UNION SELECT rcept_dt d, title t, rcept_no n FROM events WHERE stock_code=? AND rcept_dt>=? ORDER BY d DESC LIMIT 25",
                          (code, since.replace("-", ""), code, since.replace("-", ""))):
        d = str(r["d"] or "")
        d = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 and d.isdigit() else d
        if fold and FIX_TITLE.match(r["t"] or ""):
            fixes.append((d, FIX_TITLE.sub("", r["t"]).strip()))
            continue
        out.append(f"- {d} {r['t']} (접수번호 {r['n']})")
    if fixes:
        names = list(dict.fromkeys(t for _, t in sorted(fixes)))
        ds = sorted(d for d, _ in fixes)
        out.append(f"- {ds[0]}" + (f"~{ds[-1]}" if ds[-1] != ds[0] else "") + f" 정정 공시 {len(fixes)}건(한 줄로 묶음): "
                   + ", ".join(names[:8]) + (f" 외 {len(names) - 8}" if len(names) > 8 else "")
                   + " — 숫자를 고친 정정이면 앱은 고친 값을 씀")
    return out or ["(최근 6개월 공시 기록 없음 — DART 키가 없거나 아직 받지 않음)"]


_SPAM = re.compile(r"카지노|바카라|토토|슬롯|먹튀|홀덤|파워볼|https?://|www\.|\.(com|net|xyz|top)\b", re.I)


def _news(conn, code, since, names=None, limit=20):
    """최근 뉴스 제목. 광고·도박 글(카지노·토토·주소가 든 제목)은 뺌(2026-12-07 — 요청문에 섞여 들어간 것을 확인).
    names(v4.3 C3): 제목에 회사 이름이 든 것만(띄어쓰기 무시) · limit개까지"""
    keys = [re.sub(r"\s|\(주\)|㈜|주식회사", "", n) for n in (names or []) if n]
    keys = [k for k in keys if len(k) >= 2]
    out = [f"- {str(r['published'])[:10]} {r['title']}{(' · ' + r['press']) if r['press'] else ''}"
           for r in conn.execute("SELECT published, title, press FROM news WHERE stock_code=? AND published>=? AND COALESCE(source,'') NOT LIKE '네이버%' ORDER BY published DESC LIMIT 200",
                                 (code, since)) if not _SPAM.search(r["title"] or "")
           and (not keys or any(k in re.sub(r"\s", "", r["title"] or "") for k in keys))][:limit]
    if keys:
        return out or [f"(최근 3개월 뉴스 중 제목에 '{keys[0]}'가 든 기사 없음)"]
    return out or ["(최근 3개월 뉴스 기록 없음)"]


def _validation(conn, code, since_year=None):
    """지금 검증 표의 경고·실패 전부(연도 포함). 예전에는 가장 늦은 실행 시각 줄만 골라, 가치평가 점검(11·12번)이 뒤에 다시 쓰면
    EPS·정정 경고가 빠졌음(2026-12-07 수정 — validate.run이 회사별로 지우고 새로 쓰므로 표에는 최신 결과만 있음)"""
    groups, old_n = {}, 0
    for x in conn.execute("SELECT level, check_name, fiscal_year, message FROM validation WHERE stock_code=? AND level IN ('WARN','FAIL') "
                          "ORDER BY CASE level WHEN 'FAIL' THEN 0 ELSE 1 END, check_no, fiscal_year DESC", (code,)):
        if since_year and x["fiscal_year"] and x["fiscal_year"] < since_year:     # v4.2: 최근 5년만(머리말 규칙과 맞춤, 2026-12-09 E6)
            old_n += 1
            continue
        yr = f" {x['fiscal_year']}" if x["fiscal_year"] else ""
        line = f"- [{x['level']}] {x['check_name']}{yr}: {x['message']}"[:240]
        g = groups.setdefault((x["level"], x["check_name"]), [])
        if line not in g:
            g.append(line)
    out = []
    for (lv, nm), g in groups.items():           # 항목마다 최근 3줄까지(한 항목이 다른 경고를 밀어내지 않게)
        out += g[:3] + ([f"  - [{lv}] {nm} 같은 경고 {len(g) - 3}건 더(앱 '검증' 화면에서 전부 확인)"] if len(g) > 3 else [])
    if old_n:
        out.append(f"- ({since_year}년 이전 경고 {old_n}건은 생략 — 결론에 영향이 있을 때만 앱 '검증' 화면에서 확인)")
    return out


def _good6(conn, code, P):
    try:
        from . import goodco
        g = goodco.good6(conn, code, P)
    except Exception:          # noqa: BLE001
        return None
    names = g.get("names") or {}
    L = [f"- {str(names.get(k, k)).split('(')[0].strip()}: {v.get('mark', '')}" for k, v in (g.get("rows") or {}).items()]
    return [f"앱 '좋은 기업 7조건' 점수 {g.get('score', '–')}/{g.get('n_conditions', '–')}"] + L


def _peer(conn, code, P):
    try:
        from . import peerrank, pcache
        pr = pcache.get("업종 안 순위(전체)", P["base_year"], lambda: peerrank.compute(conn, P), pcache.signature(conn))
        x = (pr or {}).get("companies", {}).get(code)
    except Exception:          # noqa: BLE001
        return None
    if not x or not x.get("group"):
        return None
    lab = {m: (l, u) for m, l, u, _ in pr["metrics"]}
    parts = [f"{lab[m][0]} {r['rank']}위/{r['n']}" for m, r in (x.get("metrics") or {}).items() if r.get("rank")]
    return f"{x['group']} · 앱 DB 안 {x['n']}곳 중({x['year']}년 실적, 시장 전체 아님): " + ", ".join(parts)


def _hanjang(conn, code):
    """Claude 한장조사 결과(앱이 읽어 둔 것)를 짧게. 없으면 None"""
    try:
        from . import hanjang
        hanjang.ensure(conn)
        d = hanjang.load(conn, code, "claude")
    except Exception:          # noqa: BLE001
        return None
    if not d:
        return None
    c = d["company"]
    age = None
    try:
        age = (dt.date.today() - dt.date.fromisoformat(str(c.get("asof"))[:10])).days
    except (TypeError, ValueError):
        pass
    L = [f"조사일 {c.get('asof') or '–'}" + (f"({age}일 전)" if age is not None else "")]
    for n in d["nodes"][:6]:
        bits = [f"{n.get('kind') or '사업부'}"]
        if n.get("share_pct") is not None:
            bits.append(f"매출 {n['share_pct']:.0f}%")
        if n.get("rep"):
            bits.append(f"판정 {n['rep']}")
        if n.get("land"):
            bits.append(n["land"])
        line = f"- {n.get('name')}({', '.join(bits)})"
        if n.get("triggers"):
            line += f" · 판정을 바꿀 것: {str(n['triggers'])[:120]}"
        L.append(line)
    if d.get("verdict"):
        L.append(f"- 총평: {str(d['verdict'])[:400]}")
    return L


def _known(conn, code, P, today, x=None, v43=False):
    """2절 '앱이 이미 아는 사실' 본문(v4.1·v4.2 공통). x = v4.2 추가 자료(dict) — None이면 v4.1과 글자 하나 다르지 않게 만든다"""
    c = conn.execute("SELECT name, induty_code FROM companies WHERE stock_code=?", (code,)).fetchone()
    if not c:
        raise ValueError(f"DB에 없는 회사: {code}")
    name, ind = c["name"] or code, c["induty_code"]
    cy = P["current"]
    from . import peerrank
    lv = peerrank._levels(ind)
    ind_label = lv[1][1] if len(lv) > 1 else (lv[0][1] if lv else "업종코드 없음")
    price = _v(conn, code, cy, "price_close", "ASOF")
    pr_row = db.current_fact(conn, code, cy, "price_close", "ASOF")
    mcap = _v(conn, code, cy, "market_cap", "ASOF")
    fin, part = _financials(conn, code, cy)
    s6 = (today - dt.timedelta(days=183)).isoformat()
    s3 = (today - dt.timedelta(days=92)).isoformat()
    surv, nd = _survival(conn, code, P)
    flags = consensus_flags(conn, code, P, nd)
    rem = _remaining(conn, code, P)
    seg = f"- 사업부 구성: {_segments(conn, code)}"
    L = ["### 생존·빚 (먼저 확인)"] + ([ln.replace("이자보상배율", "현금이자 보상배율") for ln in surv] if x else surv)
    if x:
        L += ["", "### 기준 자료 — 주식 수 (앱 계산의 기준 · v4.2)"] + x["shares"]
        L += ["", "### 기준 자료 — 순차입금 세 가지와 만기"] + x["nd"] + [x["maturity"]]
        L += ["", "### 기준 자료 — 수익성·빚 지표(연간과 최근 12개월)"] + x["lev"]
        L += ["", "### 기준 자료 — 신종자본증권"] + x["hybrid"] + x["eps"]
        if x.get("nonop"):
            L += ["", "### 기준 자료 — 영업외손익(최근 분기 단독 · 판정에 쓰지 않는 참고)"] + x["nonop"]
        if x.get("events"):
            L += ["", "### 확정 사건 — 주식 수·회사 범위를 바꾸는 공시(최근 1년, 날짜순 · 분할·소각은 원문 표에서 읽은 값)"] + x["events"]
    L += ["", f"- 업종: {ind_label} (업종코드 {ind or '–'})", seg]
    if x and x["seg_jumps"]:
        L += [f"  - ⚠ {m}" for m in x["seg_jumps"]]
    L += ["", "### 최근 실적 (DART 사업보고서, 연결 기준 우선, 나중에 고쳐 실은 숫자 · EPS·BPS는 지금 주식 수 기준, 금액 억원)"] + fin + \
        ([f"- {part}"] if part else []) + ([rem] if rem else []) + [
        "", "### 컨센서스 (증권사 평균, 원래 값 · [ ] 안은 앱 보정값)"] + _consensus(conn, code, P, short=v43)
    if x and x["fair"]:
        L += ["", "### 조정 적정가 (신종자본증권 배당 차감 · 판정 기준 3번째 줄의 계산)"] + x["fair"]
    if flags:
        L += ["", "### 컨센서스 경고"] + [f"- ⚠ {f}" for f in flags]
    pe = _peer(conn, code, P)
    if pe:
        L += ["", f"### 업종 안 위치", f"- {pe}"]
    g6 = _good6(conn, code, P)
    if g6:
        L += ["", "### 앱 판정 요약"] + [f"- {g6[0]}"] + g6[1:]
    va = _validation(conn, code, (cy - 5) if x else None)
    if va:
        L += ["", "### 앱 검증에서 걸린 항목 (DART·컨센서스 숫자 대조 경고)"] + va
    L += ["", "### 최근 6개월 공시 (제목)"] + _disclosures(conn, code, s6, fold=v43)
    L += ["", "### 최근 3개월 뉴스 (제목" + (" · 회사 이름이 든 것만, 최대 10개)" if v43 else ")")] + \
        (_news(conn, code, s3, names=[name], limit=10) if v43 else _news(conn, code, s3))
    hj = _hanjang(conn, code)
    if hj:
        L += ["", "### 이전 조사(한장조사) 요약 — 이미 조사된 내용이니 반복하지 말고, 그 뒤 바뀐 것만 확인해 주세요"] + [f"- {hj[0]}"] + hj[1:]
    if v43:                    # C1: 주가는 머리말 1절 한 번만
        return {"name": name, "ind": ind, "ind_label": ind_label, "lines": L}
    L += ["", "### 주가 (숫자를 먼저 보고 가격은 마지막에)",
          f"- 주가: {_n(price)}원" + ((f" ({x['price_tag']})" if x and x.get("price_tag") else
                                    f" ({str(pr_row['as_of'] or pr_row['collected_at'] or '')[:10]} 기준)") if pr_row else "") +
          (f" · 시가총액 {_n(mcap)}억원" if mcap else "")]
    return {"name": name, "ind": ind, "ind_label": ind_label, "lines": L}


def build(conn, code, P, tab="P", why="", today=None):
    """조사 프롬프트 글 v4.1(마크다운). why = 화면이 보낸 '이 탭에서 뽑힌 이유' 한두 줄(화면 설정에 따라 달라서 화면이 만든다).
    2026-12-07: v4.2(build_v42)가 기본값이 됐고, 이 함수는 버전 선택 'v4.1'로 그대로 남김"""
    today = today or dt.date.today()
    tab = tab if tab in TABS else "P"
    k = _known(conn, code, P, today)
    name, ind, ind_label = k["name"], k["ind"], k["ind_label"]
    why = " ".join(str(why or "").split())[:1500]

    L = [f"# 매수 판단 조사 요청 — {name}({code})", "",
         f"요청 번호: {tab}-{code}-{today.isoformat()} · {VERSION} · 만든 곳: 재무분석 앱 화면 {TABS[tab]}", "",
         "## 1. 목적",
         f"{name}을(를) 매수할지 판단할 재료를 조사해 주세요. 이 회사는 제 분석 앱의 숫자 규칙으로 뽑힌 후보입니다. "
         "회사 소개보다 **앱이 이 회사를 고른 근거가 맞는지 검증하고, 반대 근거를 먼저 찾는 것**이 목적입니다. "
         "매수·매도 추천이 아니라 판단 재료를 원합니다.", "",
         "## 2. 앱이 이미 아는 사실 (다시 찾지 않아도 됨 · 다르면 알려 주세요)"] + k["lines"]
    L += ["", "## 3. 이 회사가 뽑힌 이유", f"- 화면 {TABS[tab]}: {why or '(화면에서 이유를 받지 못함)'}", "",
          "## 4. 투자 논지와 믿음 (가장 먼저 · 아래 5~7절 조사는 이 문장을 검증하는 데 맞출 것)",
          "1) **왜 사는가 — 사업 기준 한 문장**: \"무엇 때문에(동인) 언제까지 어떤 숫자(매출·영업이익)가 된다\". "
          "그 숫자가 마지막 실적 대비 요구하는 성장률을 계산식과 함께 적고, \"이 한 문장을 믿을 수 있는가\"를 판단의 중심에 둘 것.",
          "   - 계산 재료(앱 숫자 · 컨센서스는 증권사 원래 값, 보정 전):"] + ["      " + x for x in (_thesis_numbers(conn, code, P) or ["- (영업이익 실적·컨센서스 없음)"])] + [
          "2) **믿음을 회사에 맞게 좁히기**: 이 회사 매출을 직접 움직이는 양(물량·가격·공정 수·가동률·고객 투자 등)은 무엇인가. "
          "시장에서 많이 거론되는 변수 중 이 회사에는 간접적인 것은 무엇인가(예: 소재 회사에게 제품 가격보다 고객의 생산량이 직접 변수일 수 있음).",
          "3) **뒷받침 근거 표 / 반대 근거 표**: 근거 | 내용(숫자·날짜) | 신뢰도(공식 공시 / 회사 발언 / 증권사 / 언론 / 커뮤니티 / 추론). "
          "직접 추론한 내용은 반드시 '추론'으로 표시.",
          "4) **3단 판정** — 각각 근거 강함·중간·약함과 확신(높음·중간·낮음): "
          "① 산업 방향 ② 그 효과가 이 회사 이익으로 이어지는가(고객 집중·비용·점유율) "
          "③ 최근 주가 움직임(1년 고점·저점 대비 등락률)의 이유가 업종 공통인가, 회사 고유인가",
          "", "## 5. 먼저 확인할 것 — 3절 근거가 무너질 조건"] + [f"- {x}" for x in BREAK[tab]] + [
          "", "## 6. 공통 점검 (4절 논지와 관련된 항목은 자세히, 관련이 적은 항목은 한 줄로)"] + [f"- {a}: {b}" for a, b in CHECKS] + [
          "", "## 7. 업종 질문 — 직접 정해서 답하기",
          f"- 앱의 업종 분류는 공시 업종코드 기준이라 실제 사업과 다를 수 있습니다(이 회사: {ind_label}, 코드 {ind or '–'}). "
          "앱이 질문을 고르지 않았으니, 아래 순서로 직접 정하고 답해 주세요.",
          "1) **실제 전방 산업 확인**: 사업보고서 'II. 사업의 내용'(주요 제품·매출처·매출 비중)으로 이 회사가 실제로 누구에게 무엇을 파는지 적고 출처를 붙일 것. "
          "공시 업종코드와 다르면 다르다고 적을 것.",
          "2) **업종 질문 3~5개 만들기**: 그 전방 산업에서 이 회사 이익을 좌우하는 변수(물량·가격·원가·가동률·고객 투자·규제 등)를 묻는 질문. "
          "4절 2)의 '직접 변수'와 이어지게.",
          "3) 만든 질문마다 6절과 같은 형식으로 답할 것.",
          "", "## 8. 지킬 것",
          "- 모든 사실에 출처 링크와 날짜를 붙여 주세요. 공시는 DART 접수번호나 링크로.",
          "- 확인하지 못한 것은 추측하지 말고 \"확인 못함\"이라고 적어 주세요.",
          "- 위 2절의 앱 숫자와 다른 값을 찾으면 둘을 나란히 적고 어느 쪽이 맞는지 근거를 주세요.",
          "- 사실과 의견(전망)을 구분해 주세요. 최신 자료(특히 정책·규제·주가)는 검색해서 기준일을 적어 주세요.",
          "", "## 9. 답 형식",
          "1) **투자 논지 한 문장**과 필요한 성장률(계산식) — 4절 1)",
          "2) 믿음 좁히기: 직접 변수와 간접 변수 — 4절 2)",
          "3) 뒷받침 근거 표와 반대 근거 표(신뢰도 칸 포함) — 4절 3)",
          "4) **3단 판정**(산업 방향 / 회사 이익으로 이어지는가 / 주가 움직임 이유) — 4절 4)",
          "5) 7절: 실제 전방 산업(출처)과 직접 만든 업종 질문 · 5·6·7절 항목마다: **확인한 사실 / 출처·날짜 / 앱 판단에 미치는 영향(올림·내림·없음) / 확신(높음·중간·낮음)** "
          "(논지와 관련이 적은 항목은 한 줄)",
          "6) 저평가 이유 가설 3개 (각각 근거와 반박)",
          "7) 판단을 바꿀 조건과 앞으로 지켜볼 지표",
          "8) 다음 확인 일정 (실적 발표·배당 기준일·주주총회·고객사 라인 가동 등, 날짜)",
          "9) 결론: \"검토 계속 / 보류 / 제외\" 중 하나와 그 이유 세 줄",
          "10) 10절의 '이어서 조사할 질문'",
          ""] + follow_up_section(f"{tab}-{code}-{today.isoformat()}", name, code, today) + [
          "", f"(이 글은 재무분석 앱이 만든 조사 요청입니다 · 숫자 기준일은 각 줄에 적힘 · 리서치 참고자료이며 투자자문이 아님)"]
    return "\n".join(L)


FOLLOW_MAX, ROUND_MAX = 5, 5      # 후속 프롬프트 최대 5개 · 5차까지(2026-12-01 사용자 결정)


def follow_up_section(req_no, name, code, today, round_no=1):
    """10절 — 답 끝에 핵심 정리와 복붙용 후속 프롬프트를 만들게 함(차수 한도). 후속 프롬프트에도 같은 10절 규칙을 넣게 해 이어서 돌게 함"""
    last = round_no >= ROUND_MAX
    L = ["## 10. 이어서 조사할 질문 (" + (f"이번이 {round_no}차 · {ROUND_MAX}차가 마지막" if not last else f"이번이 마지막 {ROUND_MAX}차") + ")"]
    if last:
        L += ["- 이번은 마지막 차수입니다. 후속 프롬프트를 만들지 말고, 지금까지의 조사 전체를 **최종 정리**해 주세요: 핵심 사실 5줄(출처), "
              "남은 불확실성, 결론(검토 계속 / 보류 / 제외)과 그 이유 세 줄."]
        return L
    L += [
        "1) **핵심 정리 5줄** — 지금까지 확인된 사실 중 투자 판단에 가장 중요한 것만, 줄마다 출처와 날짜.",
        f"2) **후속 프롬프트 최대 {FOLLOW_MAX}개** — 고르는 순서: '결론을 바꿀 가능성 × 지금 모르는 정도'가 큰 것부터. "
        "앞의 답에서 '확인 못함'으로 남은 것 중 결론에 영향이 큰 것을 먼저.",
        "3) 각 후속 프롬프트는 **새 대화에 붙여 넣어도 혼자 이해되게** 쓰기: "
        f"회사명·종목코드({name} {code})·기준일, 앞 조사의 핵심 사실 3줄(출처 포함), 구체 질문 하나, 필요한 근거의 종류(공시·사업보고서·IR·업계 자료 등), 답 형식.",
        "4) 각 후속 프롬프트에 **판정 기준을 미리** 적기 — 예: '…이면 검토 계속, …이면 제외에 가까움'.",
        "5) 후속 프롬프트 중 **최소 1개는 반대 근거를 찾는 질문**(매수 근거를 무너뜨릴 수 있는 사실 찾기).",
        "6) 각 후속 프롬프트에 **'앞 조사의 핵심 사실을 원문으로 다시 확인한 뒤 답할 것'**을 넣기(앞 단계의 틀린 내용이 옮겨지지 않게).",
        f"7) 각 후속 프롬프트의 맨 위에 요청 번호 **{req_no}-{round_no + 1}차**를 적고, 맨 끝에 이 10절 규칙을 차수만 하나 올려 그대로 붙이기"
        f"(그 답도 다음 질문을 만들게). **{ROUND_MAX}차**에서는 후속 프롬프트 없이 최종 정리만.",
        "8) **끝내는 규칙** — 더 조사해도 결론이 바뀔 가능성이 낮으면 후속 프롬프트 대신 '추가 조사 불필요 — 이유'를 적기.",
        "9) 후속 프롬프트는 하나씩 **코드 상자(```)** 안에 넣어 한 번에 복사되게.",
    ]
    return L


# ================================================================ v4.2 (2026-12-07 사용자 승인 1단계)
# 구조: 조사(역할 3개) → 대조 → 후속. 템플릿 문구는 사용자 명세(B3) 그대로 쓰고 [ ] 부분만 앱이 채움.
# 번호가 겹치지 않게 앱 자료 절 이름만 '자료 1·2'로 바꿈(기존 2절·3절 내용 그대로 + A 수정 자료).
VERSION42 = "조사양식 v4.2"
VERSIONS = ("v4.3", "v4.2", "v4.1")
ROLES = (("num", "숫자검증", "숫자 검증"), ("biz", "사업산업", "사업·산업"), ("mkt", "시장일정", "시장·일정"))

COMMON_HEAD = """───── 공통 머리말 시작 ─────
## 0. 답 첫 줄에 적을 것
- 도구 상태: 웹 검색 [가능/불가] · DART 원문 [가능/부분/불가]
  - '가능' = 아래 접수번호 보고서의 재무제표·주석 표를 직접 읽었음.
    목차만 열린 경우, 요약 기사나 집계 사이트만 본 경우는 '불가'.
  - OpenDART API, KIND 외부 열람, 접수번호가 그대로 붙은 DART 미러는 원문으로 인정하되
    출처 칸에 경로를 적을 것. 숫자를 다시 가공한 집계 사이트는 '커뮤니티'.
  - '부분'이면 모든 숫자에 [원문 확인]/[원문 미확인]을 붙이고,
    미확인 항목은 앱 값을 맞다고도 틀리다고도 적지 말 것(판정 보류).
  - '불가'면: 1·5·6절은 생략하고, 2절(웹으로 확인한 새 사실, 출처 종류 표시)과 7절만 적을 것.

## 1. 기준값 (계산을 일관되게 하려는 값이지, 맞다고 확인된 값이 아님)
- 주가: {price}원. 답 전체에서 이 값 하나만 쓸 것.
  거래소 종가와 다르면 검증표에 적되, 계산은 기준값으로 할 것.
- 주식 수: 보통주 {common}주 · 우선주 {pref}주 · 자사주 {treasury}주 ({shares_asof}){shares_warn}
  먼저 기준일 이후 주식분할·병합·소각·자사주 취득을 확인하고,
  달라졌으면 최신 값으로 다시 계산해 검증표 첫 줄에 적을 것.
  (분기보고서에는 '주식의 총수' 항목이 없을 수 있음 → 'VII. 주주' 각주의 발행주식총수와 주당순이익 주석을 볼 것)
- 주가·EPS·BPS·주식 수가 같은 시점(분할 전/후) 기준인지 확인하고, 섞여 있으면 1순위 오류로 적을 것.
- 분기 실적: 중단사업 재분류 후 기준. 분기 합이 누적값과 맞는지 검산할 것.
- 순차입금: A(현금성자산 차감) {nd_a}억 / B(단기금융자산까지 차감) {nd_b}억
- 신종자본증권: 잔액 {hy_bal}억 · 연 배당 {hy_div}억 → 잔액이 0이 아니거나 확인되지 않을 때만 부채/자본 두 경우를 계산
- 수익성·빚 지표: 연간과 최근 12개월을 둘 다

## 2. 답 순서
1) 앱 숫자 검증표 (가장 먼저)
   항목 | 앱 값 | 확인 값 | 차이 | 원인 | 출처(접수번호·URL·날짜) | 맞는 쪽 | 확신
2) 앱에 없는 새 사실 — 결론에 영향이 큰 순서로 최대 10개
3) 투자 논지 한 문장 + 필요 성장률 두 가지(마지막 연간 대비 / 올해 예상 대비, 계산식 포함)
4) 매수 쪽 가장 강한 논리 3개와 반대 쪽 가장 강한 논리 3개 — 같은 깊이로
5) 아래 '판정 기준' 적용 결과 — 기준을 바꾸지 말 것. 기준이 부적절하다고 보면 원래 결과를 먼저 적고 의견을 따로 적을 것
6) 사실 장부 (형식 고정)
   ID | 항목 | 값 | 기준일 | 기준(연결/별도·재분류 전후) | 출처 종류 | 접수번호·URL | 확신
7) 확인 못함 목록 — 결론 영향이 큰 순서로

## 3. 규칙
- 출처 종류는 원문 공시 / IR / 회사 발언 / 증권사 / 언론 / 커뮤니티 / 앱 / 추론 중 하나. 앱 데이터를 '공시'로 적지 말 것.
- '추론'에는 확신 '높음'을 붙이지 말 것.
- 원문을 확인하지 않은 항목에는 올림·내림 판정을 하지 말고 '판정 보류'로 적을 것.
- 사실과 의견(전망)을 구분하고, 정책·규제는 현재 단계(발의/통과/시행일)를 적을 것.
- 후속 프롬프트는 쓰지 말 것(대조 단계에서 만든다).
- 고객 비중·제품 비중·가동률은 분기·사업보고서 원문 수치만 쓰고 연결/별도 기준을 적을 것. 블로그·커뮤니티 수치는 쓰지 말 것.
- 기간이 다른 수치(9개월 누적 vs 12개월)는 같은 기간으로 맞춘 뒤 비교할 것.
- 앱 적정가(이익 × 10 × 앱 보정계수)와 비교하는 이익에는 같은 보정계수를 적용할 것.
- 인수·계약·증설 같은 외부 사건은 발표일과 완료일을 1차 출처로 적고, 끝난 일인지 진행 중인지 표시할 것.
- 판정 기준의 입력값이 비어 있거나 원문으로 확인하지 못하면 임의로 판정하지 말고 '보류'로 적을 것.
- 확신은 높음/중간/낮음 세 단계만 쓴다.
- 앱 적정가 두 방식(순이익÷주식 수, EPS×10)이 20% 넘게 다르면 판정 전에 원인부터 적을 것.
- 필요 성장률 정의: 필요 지배순이익 = 주가 × 유통주식 ÷ (10 × 보정계수).
  이 값을 ①마지막 연간 지배순이익 ②올해 컨센서스 순이익×보정계수와 비교한다.
- 9개월 누적 값과 3개월 단독 값을 표에 함께 적을 때는 칸마다 기간을 적는다.
- 사실 장부 ID는 고정 목록을 쓰고, 목록에 없는 항목만 F90부터 번호를 붙인다.
  F01 발행주식 / F02 자사주 / F03 유통주식 / F04 시가총액 / F05 누적 매출 / F06 누적 영업이익
  / F07 누적 지배순이익 / F08 현금성자산 / F09 단기금융자산 / F10 차입금(리스 제외) / F11 리스부채
  / F12 1년 내 만기 / F13 최근 12개월 영업현금흐름 / F14 최근 12개월 잉여현금
- 앱 검증 경고는 최근 5년치만 확인한다. 그 이전 것은 결론에 영향이 있을 때만 다룬다.
- 리서치 참고자료이며 투자자문이 아님.
───── 공통 머리말 끝 ─────"""

ROLE_TEXT = {
    "num": """───── 역할 모듈: 숫자 검증 ─────
[역할: 숫자 검증] 첫 작업은 주당 단위 일치 점검(머리말 1절). 그다음 앱 공식 재계산(ROE×BPS÷10 ≈ EPS×10),
BPS 구성(신종자본증권·기타포괄이익·금융자산 평가), 현금흐름·만기, 앱 검증 경고의 원인 순서로 확인할 것.
───── 끝 ─────""",
    "biz": """───── 역할 모듈: 사업·산업 ─────
[역할: 사업·산업] 사업부별 분기 손익, 경쟁사 증설·감산 일정, 최근 실적발표의 회사 발언(날짜),
고객사·전방 산업 수요를 집중 확인할 것.
'가동률·판가·원가·증설'은 제조업 항목이다. 이 업종에 맞는 단위경제 지표로 바꿔 확인할 것.
(예: 결제업이면 처리건수 점유율, 수수료율, PG 거래액 대비 매출, TRS 환급액·가맹점 수)
사업보고서 'II. 사업의 내용'으로 실제 전방 산업을 확인할 것(공시 업종코드 {ind}와 다르면 다르다고 적을 것).
(핵심 질문은 이 요청에서 만들지 말 것 — 따로 '핵심 질문 만들기' 프롬프트로 만든다)
검증표에는 사업 관련 항목(업종코드 vs 실제 사업, 부문 구성)만 적고, 재무 숫자는 숫자 검증 역할에 맡길 것.
───── 끝 ─────""",
    "mkt": """───── 역할 모듈: 시장·일정 ─────
[역할: 시장·일정] 최근 3개월 증권사 목표가·추정 변경, 수급(외국인·기관·공매도·거래대금),
조회공시·사업재편 진행 단계, 정책·규제의 현재 단계, 다음 공시·배당·주총 일정을 집중 확인할 것.
검증표는 생략한다. 목표가·추정 변경은 증권사·날짜·이유·원문 여부를,
수급은 KRX 확정 데이터 여부를, 정책은 발의/통과/시행일을 적을 것.
───── 끝 ─────""",
}

FOLLOW_TEMPLATE = """───── 후속 템플릿 시작 ─────
요청 번호: {tab}-{code}-{date}-[차수]
대상: {name}({code}) · 기준일 {date} · 역할: [ ]
다시 확인할 장부 줄 (답하기 전에 원문으로 확인할 것):
- [ID] [항목: 값 (출처)]
- [ID] ...
질문: [하나]
판정 기준: [ ]이면 검토 계속, [ ]이면 제외 쪽
답 형식: ① 장부 재확인 결과 ② 질문의 답(계산식 포함) ③ 장부에 더하거나 고칠 줄(장부 형식) ④ 기준 적용 결과
───── 후속 템플릿 끝 ─────"""

COMPARE_TEMPLATE = """───── 대조 프롬프트 시작 ─────
# 조사 결과 대조 — {name}({code}) · 기준일 {date}
요청 번호: {tab}-{code}-{date}-대조 · {ver}
아래에 역할이 다른 조사 답변 3개를 붙입니다. 새 조사보다 대조가 목적입니다.

1) 통합 사실 장부: ID | 항목 | 값 | 기준일 | 기준 | 출처 | 어느 답에서 | 확신
2) 충돌 목록: 항목 | 답별 값 | 원인(기준 시점·정의·재분류·오류) | 맞는 쪽 | 확신. 판정이 안 되면 '원문 확인 필요'와 확인할 문서.
3) 오류 목록: 출처 없는 단정, 앱 데이터를 공시로 적은 곳, 원문 확인 없이 내린 판정, 기준 변경.
4) 판정 기준 적용표: 기준 | 값 | 결과 | 근거 ID
5) 결론: 검토 계속 / 보류-일정 대기(재검토 날짜) / 보류-정보 부족 / 제외 중 하나와 이유 3줄
6) 후속 질문 최대 3개:
   - 충돌 목록과 '확인 못함' 중 결론을 바꿀 가능성이 큰 것만
   - 이미 어느 답에서 확인된 질문은 금지
   - 질문마다 맡길 역할(숫자 검증/사업·산업/시장·일정)과 판정 기준을 적을 것
   - 질문마다 다시 확인할 장부 ID를 적을 것
   - 결론을 바꿀 질문이 없으면 '추가 조사 불필요 — 이유'만 적을 것
   - 코드 상자에 하나씩, 아래 후속 템플릿 형식으로
검색이 가능하면 충돌을 해소하는 데만 쓰고, 그렇게 했다고 표시할 것.

[후속 템플릿]
{follow}

[판정 기준]
{criteria}

[답변 1]

[답변 2]

[답변 3]
───── 대조 프롬프트 끝 ─────"""


QUESTION_RULES = """## 할 일 (순서대로)
1. 아래 나무 중 하나를 고르고, 고른 이유를 한 줄로 적는다.
   - 일반 (제조·서비스): 매출(물량×가격) → 이익률(가격−원가−고정비) → ROE(이익률×회전율×부채)
   - 수수료형 (결제·플랫폼·중개): 매출(거래액×수수료율) → 이익률(수수료율−처리원가) → ROE
   - 금융: 이자마진·대손비용·자본비율 → ROE
   - 지주: 핵심 자회사 가치 + 순자산 대비 할인율
   - 적자 바이오: 임상·허가 일정 + 현금으로 버틸 수 있는 기간(분기 수)
   - 경기 민감 (철강·화학·정유·해운): 스프레드·운임
   - 수주 (건설·조선): 수주잔고 + 원가율
2. 나무의 가지마다 영향과 불확실성을 아래 기준으로 평가해 표로 보여 준다.
   - 영향 높음: 이 가지가 바뀌면 2년 뒤 영업이익(적자 기업은 기업가치)이 20% 넘게 달라짐
     / 중간: 5~20% / 낮음: 5% 미만
   - 불확실성 높음: 결과를 정할 사건이 아직 일어나지 않았거나 전망이 갈림
     / 낮음: 이미 숫자로 확인됨
   - 평가마다 근거를 한 줄로 적는다.
   - 고른 나무에 없는 가지(예: 경영권 분쟁, 지배구조)는 표에 [나무 밖]으로 표시하고 질문으로 만들지 않는다.
     그 대신 '버리는 조건' 후보로 적는다.
3. 영향과 불확실성이 둘 다 '높음'인 가지만 질문으로 만든다. 최대 3개.
   같은 원인(예: 같은 가격 정책)에서 나온 질문은 하나로 합친다.
   4개 이상 필요해 보이면 '이해 어려움'으로 적고 멈춘다.
   '높음·높음'이 하나도 없으면 '핵심 질문 없음 — 가격 판단만 남음'으로 적는다.
4. 질문마다 아래를 붙인다.
   - 신호 3개: 공시·분기보고서 또는 공식 통계·지수(출처명 명시)로 확인할 수 있는 것.
     현재 값 / 맞아 가는 쪽 / 틀려 가는 쪽을 적는다.
   - 버리는 조건 1개: 날짜나 숫자가 들어가야 한다.
   - 첫 확인일

## 숫자 규칙
- 현재 값은 입력 자료에 있는 값을 우선 쓴다.
- 입력에 없는 값은 출처 종류(원문 공시 / 공식 통계 / 회사 발언 / 언론)와 기준일을 붙인다.
- 찾지 못하면 [미확인]으로 적는다. 추정값을 현재 값처럼 쓰지 않는다.
- 입력 자료의 '확정 사건'에서 [끝남]으로 표시된 일은 계획이나 신호로 쓰지 않는다(이미 일어난 사실로만 쓴다).

## 질문 검사 기준 (하나라도 어기면 다시 만든다)
- 예/아니오로 답할 수 있다.
- 2년 안에 판가름 난다. 더 걸리면 중간 단계로 바꾼다
  (예: '허가를 받을까' → '심사를 시작하게 할까').
- 공시·분기보고서 또는 공식 통계·지수로 확인할 수 있다.
- 이미 결론 난 사실이 아니다.
- 회사 홍보 문구를 그대로 옮기지 않았다.

## 출력 형식
| 질문 | 신호 1·2·3 (현재 값 / 맞아 가는 쪽 / 틀려 가는 쪽) | 버리는 조건 | 첫 확인일 |
그리고 질문마다 '이 질문의 약점'을 한 줄 적는다.
"""

QUESTION_TEMPLATE = """───── 핵심 질문 만들기 시작 ─────
# 핵심 질문 만들기 — {name}({code})
요청 번호: {tab}-{code}-{date}-질문 · 만든 곳: 재무분석 앱 · 같은 글을 3번(같은 AI 3번 또는 다른 AI 3개) 돌린 뒤 '핵심 질문 대조'에 붙일 것

## 입력 자료 (앱이 채움 · 없는 칸은 [미수집])
- 매출 구성: {seg}
{mix}
- 부문별 영업이익: [미수집] → 사업보고서·분기보고서 원문에서 찾되, 못 찾으면 [미확인]
- 최근 분기 실적(연결, 억원): {qtr}
- 컨센서스 2년치(증권사 평균 원래 값, 억원):
{cons}
- 최근 6개월 공시 제목:
{disc}
- 업종 분류: {ind}
- 확정 사건(주식 수·회사 범위를 바꾸는 공시, 최근 1년):
{events}

{rules}## 예시 (형식과 수준만 참고. 질문 유형을 따라 하지 말 것)
{examples}

리서치 참고자료이며 투자자문이 아님.
───── 핵심 질문 만들기 끝 ─────"""

QUESTION_EXAMPLES = (
    ("", """[예시 1 · 적자 바이오형에 가까운 허가 일정형 · 메디톡스]
- 질문: 2027년 안에 MT10109L의 미국 허가 신청을 다시 내고, FDA가 심사를 시작하게 만들 수 있을까?
- 신호: ① 재제출 공시 (9월 30일 기준 '제출 예정' · 분기보고서)
        ② 분기 제품 매출 (2026년 3분기 512.2억 · 분기보고서)
        ③ 누적 영업이익률 (2026년 1~9월 14.7% · 분기보고서)
- 버리는 조건: 2027년 반기보고서까지 재제출 공시가 없거나, 다시 접수가 거절되면
- 약점: 미국에서 돈을 벌 수 있는지는 보지 않는다."""),
    ("036800", """[예시 2 · 수수료형 · 나이스정보통신]
- 질문: KIS 편입 뒤에도 2027년 연간 영업이익률이 2025년(5.1%)보다 높게 유지될까?
- 신호: ① VAN 처리건수 합산 점유율 (2026년 3분기 42.6% · 분기보고서, VAN협회 자료 인용)
        ② 분기 영업이익률 (2026년 3분기 5.74% · 분기보고서)
        ③ 카드수수료 재산정 발표 (금융위원회 보도자료)
- 버리는 조건: 분기 영업이익률이 2분기 연속 5% 미만이거나, 합산 점유율이 40% 미만이면
- 약점: PG 부문의 이익 기여가 공시되지 않아, VAN과 PG 중 어디서 이익이 나는지 구분하지 못한다."""),
)   # (그 회사를 시험할 때 뺄 종목코드, 글) — 예시 회사 자신의 요청문에서는 그 예시를 자동으로 뺌(정답을 미리 보여 주지 않게)

QUESTION_COMPARE = """───── 핵심 질문 대조 시작 ─────
# 핵심 질문 대조 — {name}({code})
요청 번호: {tab}-{code}-{date}-질문대조

아래는 같은 '핵심 질문 만들기' 프롬프트에 대한 답 3개입니다.

[답 A]

[답 B]

[답 C]

## 할 일
0. 빈 답 칸은 '답 ○ 비어 있음'만 적고 건너뛴다. 답이 1개뿐이면 묶지 말고 '질문 검사 기준' 점검만 한다.
1. 세 답의 질문을 '뜻'으로 묶는다. 문장이 달라도 같은 원인과 같은 판가름 조건을 물으면 같은 질문이다.
2. 묶음마다 몇 개의 답에 나왔는지 센다.
   - 2개 이상: '채택 후보'
   - 1개: '후보'
3. 채택 후보마다 세 답의 신호와 버리는 조건 가운데 가장 구체적이고, 출처가 확인된 것을 고른다.
   현재 값이 답마다 다르면 둘 다 적고 [불일치]로 표시한다.
4. 세 답이 고른 나무가 서로 다르면 그 사실을 맨 위에 적는다.

## 출력 형식
| 구분(채택 후보/후보) | 질문 | 나온 답(A·B·C) | 신호 3개 | 버리는 조건 | [불일치] 여부 |

## 주의
- 세 답이 모두 같아도 정답이라는 보장은 없다. 같은 방향으로 함께 틀릴 수 있다.
  최종 판단은 사용자가 한다.

리서치 참고자료이며 투자자문이 아님.
───── 핵심 질문 대조 끝 ─────"""


def question_inputs(conn, code, P, today, d=None):
    """핵심 질문 만들기 입력 자료(앱 DB 값만 · 없으면 [미수집])"""
    from . import factsheet as fs
    c = (d or {}).get("ctx") or fs.Ctx(conn, code, P, today)
    D, cy = c.D, c.cy
    per = D.latest_interim()
    prev = {"Q3": "H1", "H1": "Q1"}.get(per)
    lab = {"Q1": "1분기", "H1": "반기", "Q3": "3분기"}
    q = fs.MISSING + "(올해 분기 실적 없음)"
    if per:
        rv, op = D.eok(cy, "acc_revenue", per), D.eok(cy, "acc_op", per)
        q = f"{cy} {lab[per]} 누적 매출 {_n(rv)} · 영업이익 {_n(op)}"
        if prev:
            rv0, op0 = D.eok(cy, "acc_revenue", prev), D.eok(cy, "acc_op", prev)
            q += f" / 직전 보고서({lab[prev]}) 누적 매출 {_n(rv0)} · 영업이익 {_n(op0)}"
            if None not in (rv, op, rv0, op0):
                q += (f" → {lab[per][0]}분기 단독(빼기 · 계산값) 매출 {_n(rv - rv0)} · 영업이익 {_n(op - op0)}"
                      + (f" · 영업이익률 {(op - op0) / (rv - rv0):.1%}" if rv - rv0 else ""))
            else:
                q += " → 한쪽 값이 없어 분기 단독 값은 [미수집]"
        else:
            q += " (1분기는 누적 = 분기 단독)"
    by = _cons_by_year(conn, code)
    cons = []
    for y in (cy, cy + 1):
        m = by.get(y) or {}
        g = lambda k: (m.get(k) or {}).get("value")
        if not m:
            cons.append(f"  - {y}E: {fs.MISSING}")
            continue
        r0 = next(iter(m.values()))
        cons.append(f"  - {y}E: 매출 {_n(g('revenue'))} · 영업이익 {_n(g('op_income'))} · 순이익 {_n(g('net_income'))} ({r0['as_of']} · {r0['provider']})")
    row = conn.execute("SELECT induty_code FROM companies WHERE stock_code=?", (code,)).fetchone()
    ind = row["induty_code"] if row else None
    from . import peerrank
    lv = peerrank._levels(ind)
    ind_label = lv[1][1] if len(lv) > 1 else (lv[0][1] if lv else "업종코드 없음")
    seg = _segments(conn, code)
    mix = sales_mix_lines(conn, code)
    if seg_is_type_mix(conn, code):
        seg += " — 매출 유형(제품/상품/서비스) 구분이라 질문 재료로 부족: 아래 지역별·제품별 매출을 쓸 것"
    return {"seg": (fs.MISSING + seg) if seg.startswith("(") else seg, "mix": "\n".join(mix), "qtr": q, "cons": "\n".join(cons),
            "disc": "\n".join("  " + x for x in _disclosures(conn, code, (today - dt.timedelta(days=183)).isoformat())),
            "ind": f"{ind_label} (업종코드 {ind or '–'})",
            "events": "\n".join("  " + e for e in ((d or {}).get("x", {}).get("events") if d else fs.confirmed_events(conn, code, today))
                                ) or "  (최근 1년 확정 사건 없음)"}


def question_parts(conn, code, P, name, tab, today, d=None):
    """[핵심 질문 만들기, 핵심 질문 대조] 두 부분"""
    x = question_inputs(conn, code, P, today, d)
    ex = [t for skip, t in QUESTION_EXAMPLES if skip != code]
    skipped = [t.splitlines()[0] for skip, t in QUESTION_EXAMPLES if skip == code]
    exs = "\n\n".join(ex) + (f"\n\n(이 회사를 시험하는 중이라 {', '.join(skipped)}는 뺌)" if skipped else "")
    date = today.isoformat()
    return [{"key": "q", "title": "핵심 질문 만들기",
             "text": QUESTION_TEMPLATE.format(name=name, code=code, tab=tab, date=date, examples=exs, rules=QUESTION_RULES, **x)},
            {"key": "qcmp", "title": "핵심 질문 대조", "text": QUESTION_COMPARE.format(name=name, code=code, tab=tab, date=date)}]


def v42_data(conn, code, P, today=None):
    """v4.2 기준 자료(factsheet) — 요청문과 화면이 같은 값을 씀"""
    from . import factsheet as fs
    c = fs.Ctx(conn, code, P, today)
    s, h, t = fs.shares(c), fs.hybrid(c), fs.ttm(c)
    nd = fs.net_debt(c)
    cr = fs.criteria(c, s, h, t)
    return {"ctx": c, "shares": s, "hybrid": h, "ttm": t, "nd": nd, "criteria": cr,
            "x": {"shares": fs.shares_lines(s), "nd": fs.nd_lines(c), "maturity": fs.maturity_line(fs.maturity(c)),
                  "lev": fs.leverage_lines(c, t), "hybrid": fs.hybrid_lines(h, conn, code), "eps": fs.eps_check_lines(c, h),
                  "seg_jumps": fs.segment_jumps(conn, code), "fair": fs.fair_lines(cr, s, h),
                  "nonop": fs.nonop_lines(cr.get("nonop")),
                  "events": fs.confirmed_events(conn, code, c.today),
                  "price_tag": f"{s['price_asof'] or '–'} {s.get('price_kind') or '종가'}"}}


def _criteria_block(cr):
    return "\n".join(["───── 판정 기준 시작 ─────", "## 판정 기준 (앱 제공 · 바꾸지 말 것)"] + cr["lines"] + ["───── 판정 기준 끝 ─────"])


def build_v42(conn, code, P, tab="P", why="", today=None):
    """반환: dict(version, parts=[{key, title, text}]) — 역할 3개 요청문 · 대조 프롬프트 · 후속 템플릿(각각 복사 버튼)"""
    from . import factsheet as fs
    today = today or dt.date.today()
    tab = tab if tab in TABS else "P"
    d = v42_data(conn, code, P, today)
    k = _known(conn, code, P, today, d["x"])
    name, ind, ind_label = k["name"], k["ind"], k["ind_label"]
    why = " ".join(str(why or "").split())[:1500]
    s, h, nd = d["shares"], d["hybrid"], d["nd"]
    n = lambda v: fs.MISSING if v is None else f"{v:,.0f}"
    head = COMMON_HEAD.format(
        price=(f"{s['price_asof']} {s.get('price_kind') or '종가'} {s['price']:,.0f}" if s["price"] is not None else fs.MISSING),
        common=n(s["common"]), pref=n(s["pref"] or 0 if s["common"] else None),
        treasury=(f"{(s['treasury_common'] or 0) + (s['treasury_pref'] or 0):,.0f}(보통 {s['treasury_common'] or 0:,.0f} · 우선 {s['treasury_pref'] or 0:,.0f})"
                  if s["common"] else fs.MISSING),
        shares_asof=(f"{s['label']} · DART 주식의 총수 현황" if s["common"] else "주식 수 자료 없음"),
        shares_warn=("".join(
            ([f"\n  [경고] 기준일 뒤 주식 수가 바뀜(공시 원문으로 계산): " + " → ".join(s["adj"]["steps"])
              + f" → 유통 {s['float_all_fix']:,.0f}주. 판정 기준·조정 적정가는 이 값으로 계산함"] if s.get("adj") and s["adj"]["steps"] else [])
            + [f"\n  [경고] {w}" for w in ((s.get("adj") or {}).get("pending", []) + (s.get("adj") or {}).get("unknown", []))]
            + ([f"\n  {s['price_warn']}"] if s.get("price_warn") else []))),
        nd_a=n(nd["A"] if nd else None), nd_b=n(nd["B"] if nd else None),
        hy_bal=((n(h["balance"]) if h["balance"] is not None else
                 f"{fs.MISSING}(재무상태표) · 수동 입력 합 {sum(r['balance_eok'] or 0 for r in h['manual']):,.0f}" if h["manual"] else fs.MISSING)
                if h["has"] else "0(앱 자료에 없음)"),
        hy_div=((f"{h['annual']:,.1f}" if h["annual"] is not None else fs.MANUAL) if h["has"] else "0"))   # 근거는 자료 1 '기준 자료 — 신종자본증권'에
    crit = _criteria_block(d["criteria"])
    data = (["## 자료 1. 앱이 이미 아는 사실 (기존 2절 · 다시 찾지 않아도 됨 · 다르면 검증표에 적을 것)"] + k["lines"] +
            ["", "## 자료 2. 이 회사가 뽑힌 이유 (기존 3절)", f"- 화면 {TABS[tab]}: {why or '(화면에서 이유를 받지 못함)'}"]
            + ([f"- 주의: 위 이유 글의 가격·%는 화면을 만든 때 값일 수 있음 — 계산은 머리말 1절 주가 {s['price']:,.0f}원 하나로 할 것"]
               if why and s["price"] is not None else []))
    date = today.isoformat()
    parts = []
    for key, tag, label in ROLES:
        role = ROLE_TEXT[key].format(ind=f"{ind_label}·{ind or '–'}")
        L = [f"# 매수 판단 조사 요청 — {name}({code}) · 역할: {label}", "",
             f"요청 번호: {tab}-{code}-{date}-{tag} · {VERSION42} · 만든 곳: 재무분석 앱 화면 {TABS[tab]}", "",
             head, ""] + data + ["", crit, "", role, "",
                                 "(이 글은 재무분석 앱이 만든 조사 요청입니다 · 숫자 기준일은 각 줄에 적힘 · 리서치 참고자료이며 투자자문이 아님)"]
        parts.append({"key": key, "title": f"조사 ①~③ — {label}", "text": "\n".join(L)})
    follow = FOLLOW_TEMPLATE.format(tab=tab, code=code, date=date, name=name)
    parts.append({"key": "cmp", "title": "대조 프롬프트",
                  "text": COMPARE_TEMPLATE.format(name=name, code=code, date=date, tab=tab, ver=VERSION42, follow=follow, criteria=crit)})
    parts.append({"key": "fol", "title": "후속 템플릿", "text": follow})
    parts += question_parts(conn, code, P, name, tab, today, d)
    for i, (key, tag, label) in enumerate(ROLES):
        parts[i]["title"] = f"조사 {'①②③'[i]} {label}"
    from .collectors import dart_hybrid
    a = h.get("auto") or {}
    hy = {"rows": [{k: r.get(k) for k in ("round", "pay_date", "face_won", "coupon", "annual_eok", "stepup", "call_date", "call_basis",
                                          "maturity", "status", "why", "rcept_no", "missing", "stepped")} for r in a.get("rows") or []],
          "note": a.get("note"), "annual_note": a.get("annual_note"), "annual": h["annual"], "annual_src": h["annual_src"],
          "balance": h["balance"], "balance_when": h["balance_when"], "has": h["has"], "guide": dart_hybrid.GUIDE,
          "bad": [{"rcept_no": r["rcept_no"], "report_nm": r["report_nm"], "error": r["error"]} for r in h.get("auto_bad") or []]}
    return {"version": VERSION42, "parts": parts, "hybrid_auto": hy}


# ================================================================ v4.3 통합 조사 요청(2026-12-09 묶음 3)
# 역할 3개 + 핵심 질문 → '통합 조사 요청' 1개(같은 글을 AI 3개에) · 결과 대조 + 질문 대조 → '통합 대조' 1개. 붙여 넣기 8번 → 4번.
# 판정은 통합 대조에서만(N2). v4.2·v4.1은 선택으로 남김.
VERSION43 = "조사양식 v4.3"

HEAD43 = """───── 머리말 시작 ─────
## 0. 답 첫 줄에 적을 것
- 도구 상태: 웹 검색 [가능/불가] · DART 원문 [가능/부분/불가]
  - '가능' = 아래 접수번호 보고서의 재무제표·주석 표를 직접 읽었음. 목차만 열린 경우, 요약 기사나 집계 사이트만 본 경우는 '불가'.
  - OpenDART API, KIND 외부 열람, 접수번호가 그대로 붙은 DART 미러는 원문으로 인정(출처 칸에 경로). 숫자를 다시 가공한 집계 사이트는 '커뮤니티'.
  - '부분'·'불가'면 원문으로 못 본 숫자는 앱 값을 맞다고도 틀리다고도 적지 말 것.

## 1. 기준값 (계산을 일관되게 하려는 값이지, 맞다고 확인된 값이 아님)
- 주가: {price}원. 답 전체에서 이 값 하나만 쓸 것(이 글의 다른 곳에는 주가를 다시 적지 않음).
- 주식 수: 보통주 {common}주 · 우선주 {pref}주 · 자사주 {treasury}주 ({shares_asof}){shares_warn}
  (분기보고서에는 '주식의 총수' 항목이 없을 수 있음 → 'VII. 주주' 각주의 발행주식총수와 주당순이익 주석을 볼 것)
- 순차입금: A(현금성자산 차감) {nd_a}억 / B(단기금융자산까지 차감) {nd_b}억
- 신종자본증권: 잔액 {hy_bal}억 · 연 배당 {hy_div}억

## 2. 답 순서 (A~E · 이 순서와 형식을 지킬 것)
A. 판정 입력값 원문 대조 — 최대 8줄
   항목 | 앱 값 | 원문 값 | 맞는 쪽 | 접수번호
   대상(판정 기준에 들어가는 값만): 주식 수(기준일 뒤 분할·소각·자사주 취득 포함) / 1년 내 만기 차입금 /
   현금성자산 + 단기금융자산 / 최근 12개월 영업현금흐름·설비투자 / 올해 누적 영업이익(남은 분기 필요 이익의 입력).
   판정 기준 줄 끝 꼬리표가 '[입력값 불일치 …]'인 항목을 먼저. 컨센서스는 증권사 평균이라 대상 아님.
   원문을 못 읽었으면 원문 값 칸에 '원문 못 읽음'만 적고 다음 줄로.
B. 핵심 질문 — 아래 '핵심 질문 입력'과 '핵심 질문 규칙'대로
C. 시장·일정 — 각각 날짜와 출처
   최근 3개월 증권사 목표가·추정 변경(증권사·날짜·이유·원문 여부) / 수급(외국인·기관·공매도, KRX 확정 여부) /
   조회공시·사업재편 진행 단계 / 정책·규제 현재 단계(발의/통과/시행일) / 다음 공시·배당·주총 일정
D. 판정 기준은 참고만 — 이 답에서는 통과·걸림을 적지 말 것(판정은 '통합 대조'에서 한 번만 한다).
   A절에서 앱 값과 다른 원문 값을 찾았으면 '바뀐 값 → 영향받는 판정 줄 번호'만 한 줄씩.
E. 사실 장부 + 확인 못함
   ID | 항목 | 값 | 앱 값 | 기준일 | 기준(연결/별도·재분류 전후) | 출처 종류 | 접수번호·URL | 확신
   - '앱 값' 칸: 자료 1에 같은 항목이 있으면 그 값, 없으면 '–'(검증표를 따로 만들지 않음 — 이 칸이 검증표).
   - 자료 1과 같은 값을 다시 옮겨 적지 말 것. 원문으로 다시 확인한 값과 새 사실만, 결론 영향이 큰 순서로 최대 12줄.
   - 확인 못함 목록은 결론 영향이 큰 순서로.

## 3. 규칙
- 출처 종류는 원문 공시 / IR / 회사 발언 / 증권사 / 언론 / 커뮤니티 / 앱 / 추론 중 하나. 앱 데이터를 '공시'로 적지 말 것. '추론'에는 확신 '높음'을 붙이지 말 것.
- 사실과 의견(전망)을 구분. 인수·계약·증설 같은 외부 사건은 발표일과 완료일을 1차 출처로 적고 끝난 일인지 진행 중인지 표시.
- 고객·제품·지역 비중과 가동률은 분기·사업보고서 원문 수치만(연결/별도 기준 적기). 블로그·커뮤니티 수치는 쓰지 말 것.
- 기간이 다른 수치(9개월 누적 vs 12개월, 누적 vs 3개월 단독)는 칸마다 기간을 적고 같은 기간으로 맞춘 뒤 비교.
- 주가·EPS·BPS·주식 수가 같은 시점(분할 전/후) 기준인지 확인하고, 섞여 있으면 A절 첫 줄에 적을 것.
- 사실 장부 ID는 고정 목록을 쓰고, 목록에 없는 항목만 F90부터.
  F01 발행주식 / F02 자사주 / F03 유통주식 / F04 시가총액 / F05 누적 매출 / F06 누적 영업이익 / F07 누적 지배순이익
  / F08 현금성자산 / F09 단기금융자산 / F10 차입금(리스 제외) / F11 리스부채 / F12 1년 내 만기 / F13 최근 12개월 영업현금흐름 / F14 최근 12개월 잉여현금
- 확신은 높음/중간/낮음 세 단계만. 후속 프롬프트는 쓰지 말 것(통합 대조에서 만든다).
- 리서치 참고자료이며 투자자문이 아님.
───── 머리말 끝 ─────"""

FOLLOW43 = """───── 후속 템플릿 시작 ─────
요청 번호: {tab}-{code}-{date}-[차수]
대상: {name}({code}) · 기준일 {date} · 볼 절: [A 입력값 / B 핵심 질문 / C 시장·일정]
다시 확인할 장부 줄 (답하기 전에 원문으로 확인할 것):
- [ID] [항목: 값 (출처)]
질문: [하나]
판정 기준: [ ]이면 검토 계속, [ ]이면 제외 쪽
답 형식: ① 장부 재확인 결과 ② 질문의 답(계산식 포함) ③ 장부에 더하거나 고칠 줄(장부 형식)
───── 후속 템플릿 끝 ─────"""

COMPARE43 = """───── 통합 대조 시작 ─────
# 통합 대조 — {name}({code}) · 기준일 {date}
요청 번호: {tab}-{code}-{date}-대조 · {ver}
아래에 같은 '통합 조사 요청'에 대한 답을 1~3개 붙입니다. 새 조사보다 대조가 목적입니다.
빈 답 칸은 '답 ○ 비어 있음'만 적고 건너뛸 것.

## 답 순서
0) 답 상태: 답마다 도구 상태(웹·DART 원문)와 A절 원문 대조를 실제로 했는지 한 줄씩.
1) 충돌 목록: 항목 | 답별 값 | 앱 값 | 원인(기준 시점·정의·재분류·오류) | 맞는 쪽 | 확신
   - 판정이 안 되면 '원문 확인 필요'와 확인할 문서.
   - 오류도 여기에: 출처 없는 단정, 앱 데이터를 공시로 적은 곳, 원문 확인 없이 앱 값을 맞다/틀리다 한 곳, 판정 기준을 바꾼 곳.
2) 핵심 질문 묶기
   - 답이 2개 이상: 질문을 '뜻'으로 묶는다(문장이 달라도 같은 원인·같은 판가름 조건이면 같은 질문). 2개 이상 답에 나오면 '채택 후보', 1개면 '후보'.
   - 답이 1개: 묶지 말고 '질문 검사 기준'(예/아니오 · 2년 안 · 공시·공식 통계로 확인 · 이미 결론 나지 않음 · 홍보 문구 아님) 점검만.
   - 고른 나무가 답마다 다르면 맨 위에 적는다. [나무 밖] 가지는 질문이 아니라 '버리는 조건 후보'로 옮긴다.
   - 같은 원인에서 나온 질문은 하나로. 확정 사건에서 [끝남]인 일을 계획·신호로 쓴 질문은 고친다.
   - 표: 구분(채택 후보/후보) | 질문 | 나온 답 | 신호 3개(현재 값이 답마다 다르면 둘 다 적고 [불일치]) | 버리는 조건 | 첫 확인일
3) 판정 기준 적용표 — 판정은 여기서 한 번만: 기준 | 값 | 결과 | 근거(답 번호·장부 ID)
   - 값은 A절에서 원문으로 고친 값이 있으면 그 값, 없으면 앱 값.
   - 판정 줄 꼬리표가 '보류 — 입력값 불일치'이거나, 그 줄의 입력값을 어느 답도 원문으로 확인하지 못했고 앱 점검도 없으면 '보류'.
   - 기준을 바꾸지 말 것. 기준이 부적절하다고 보면 원래 결과를 먼저 적고 의견은 따로.
4) 결론: 검토 계속 / 보류-일정 대기(재검토 날짜) / 보류-정보 부족 / 제외 중 하나와 이유 3줄.
   채택 후보 질문의 첫 확인일을 재검토 날짜 후보로 쓴다.
5) 후속 질문 최대 3개
   - 충돌 목록과 '확인 못함' 중 결론을 바꿀 가능성이 큰 것만 · 이미 어느 답에서 확인된 질문은 금지
   - 질문마다 볼 절(A/B/C)·판정 기준·다시 확인할 장부 ID를 적을 것
   - 결론을 바꿀 질문이 없으면 '추가 조사 불필요 — 이유'만
   - 코드 상자에 하나씩, 아래 후속 템플릿 형식으로
검색이 가능하면 충돌을 해소하는 데만 쓰고, 그렇게 했다고 표시할 것.
세 답이 모두 같아도 정답이라는 보장은 없음(같은 방향으로 함께 틀릴 수 있음) — 최종 판단은 사용자가 한다.

[후속 템플릿]
{follow}

[판정 기준]
{criteria}

[답변 1]

[답변 2]

[답변 3]
───── 통합 대조 끝 ─────"""


def _head_values(s, h, nd):
    """머리말 1절 값(v4.2·v4.3 같은 값)"""
    from . import factsheet as fs
    n = lambda v: fs.MISSING if v is None else f"{v:,.0f}"
    return dict(
        price=(f"{s['price_asof']} {s.get('price_kind') or '종가'} {s['price']:,.0f}" if s["price"] is not None else fs.MISSING),
        common=n(s["common"]), pref=n(s["pref"] or 0 if s["common"] else None),
        treasury=(f"{(s['treasury_common'] or 0) + (s['treasury_pref'] or 0):,.0f}(보통 {s['treasury_common'] or 0:,.0f} · 우선 {s['treasury_pref'] or 0:,.0f})"
                  if s["common"] else fs.MISSING),
        shares_asof=(f"{s['label']} · DART 주식의 총수 현황" if s["common"] else "주식 수 자료 없음"),
        shares_warn=("".join(
            ([f"\n  [경고] 기준일 뒤 주식 수가 바뀜(공시 원문으로 계산): " + " → ".join(s["adj"]["steps"])
              + f" → 유통 {s['float_all_fix']:,.0f}주. 판정 기준·조정 적정가는 이 값으로 계산함"] if s.get("adj") and s["adj"]["steps"] else [])
            + [f"\n  [경고] {w}" for w in ((s.get("adj") or {}).get("pending", []) + (s.get("adj") or {}).get("unknown", []))]
            + ([f"\n  {s['price_warn']}"] if s.get("price_warn") else []))),
        nd_a=n(nd["A"] if nd else None), nd_b=n(nd["B"] if nd else None),
        hy_bal=((n(h["balance"]) if h["balance"] is not None else
                 f"{fs.MISSING}(재무상태표) · 수동 입력 합 {sum(r['balance_eok'] or 0 for r in h['manual']):,.0f}" if h["manual"] else fs.MISSING)
                if h["has"] else "0(앱 자료에 없음)"),
        hy_div=((f"{h['annual']:,.1f}" if h["annual"] is not None else fs.MANUAL) if h["has"] else "0"))


def short_why(why):
    """자료 2(C1): 화면 글의 첫 문장(분류·조건)만 — 가격·적정가·지표 숫자는 자료 1과 머리말에 있음"""
    why = " ".join(str(why or "").split())
    if not why:
        return ""
    m = re.match(r"(.+?[.。])(\s|$)", why)
    first = (m.group(1) if m else why)[:300]
    return first + (" (화면 글의 가격·적정가·지표 숫자는 생략 — 같은 값이 자료 1과 머리말에 있음)" if len(first) < len(why) else "")


def _market_lines():
    """자료 3(2026-12-17): 코스피 시장 온도 몇 줄 — 저장된 자료로만(받기는 배경에서). 실패해도 요청문은 만든다"""
    try:
        from . import market
        return market.prompt_lines()
    except Exception as e:      # noqa: BLE001
        return [f"- [미수집] 시장 온도 계산 실패: {type(e).__name__}"]


def build_v43(conn, code, P, tab="P", why="", today=None):
    """반환: dict(version, parts=[통합 조사 요청, 통합 대조]) — 같은 요청문을 AI 3개에, 답을 통합 대조 1개에"""
    from . import factsheet as fs
    today = today or dt.date.today()
    tab = tab if tab in TABS else "P"
    d = v42_data(conn, code, P, today)
    x = d["x"]
    s, h, nd = d["shares"], d["hybrid"], d["nd"]
    x43 = dict(x, shares=fs.shares_lines(s, short=True), fair=fs.fair_lines(d["criteria"], s, h, short=True))
    k = _known(conn, code, P, today, x43, v43=True)
    name = k["name"]
    head = HEAD43.format(**_head_values(s, h, nd))
    crit = _criteria_block(d["criteria"])
    qi = question_inputs(conn, code, P, today, d)
    ex = [t for skip, t in QUESTION_EXAMPLES if skip != code]
    skipped = [t.splitlines()[0] for skip, t in QUESTION_EXAMPLES if skip == code]
    exs = "\n\n".join(ex) + (f"\n\n(이 회사를 시험하는 중이라 {', '.join(skipped)}는 뺌)" if skipped else "")
    sw = short_why(why)
    date = today.isoformat()
    qblock = ["───── 핵심 질문 입력 (B절용 · 앱이 채움 · 없는 칸은 [미수집]) ─────",
              f"- 매출 구성: {qi['seg']}", qi["mix"],
              "- 부문별 영업이익: [미수집] → 사업보고서·분기보고서 원문에서 찾되, 못 찾으면 [미확인]",
              f"- 최근 분기 실적(연결, 억원): {qi['qtr']}",
              "- 컨센서스·공시 제목·확정 사건·업종: 자료 1에 있음(같은 값을 다시 적지 않음)",
              "", "───── 핵심 질문 규칙 (B절) ─────",
              QUESTION_RULES.replace("## 할 일 (순서대로)", "### B절 할 일 (순서대로)").replace("## 숫자 규칙", "### 숫자 규칙")
              .replace("## 질문 검사 기준", "### 질문 검사 기준").replace("## 출력 형식", "### B절 출력 형식").rstrip(),
              "", "### 예시 (형식과 수준만 참고. 질문 유형을 따라 하지 말 것)", exs]
    L = [f"# 매수 판단 통합 조사 요청 — {name}({code})", "",
         f"요청 번호: {tab}-{code}-{date}-통합 · {VERSION43} · 만든 곳: 재무분석 앱 화면 {TABS[tab]}",
         "(같은 글을 AI 3개 — 또는 같은 AI의 새 대화 3번 — 에 각각 붙여 넣고, 답을 '통합 대조'에 붙입니다)", "",
         head, "",
         "## 자료 1. 앱이 이미 아는 사실 (다시 찾지 않아도 됨 · 원문과 다르면 장부의 '앱 값' 칸과 함께 적을 것)"] + k["lines"] + [
         "", "## 자료 2. 이 회사가 뽑힌 이유", f"- 화면 {TABS[tab]}: {sw or '(화면에서 이유를 받지 못함)'}", "",
         "## 자료 3. 시장 온도 (참고 · 판정에 쓰지 않음 · C절 배경용)"] + _market_lines() + [""] + qblock + [
         "", crit.replace("## 판정 기준 (앱 제공 · 바꾸지 말 것)", "## 판정 기준 (앱 제공 · 바꾸지 말 것 · 이 답에서는 참고만 — 판정은 통합 대조에서)"), "",
         "(이 글은 재무분석 앱이 만든 조사 요청입니다 · 숫자 기준일은 각 줄에 적힘 · 리서치 참고자료이며 투자자문이 아님)"]
    follow = FOLLOW43.format(tab=tab, code=code, date=date, name=name)
    parts = [{"key": "req", "title": "① 통합 조사 요청", "text": "\n".join(L)},
             {"key": "cmp43", "title": "② 통합 대조",
              "text": COMPARE43.format(name=name, code=code, date=date, tab=tab, ver=VERSION43, follow=follow, criteria=crit)}]
    r = build_v42_hybrid(h)
    return {"version": VERSION43, "parts": parts, "hybrid_auto": r}


def build_v42_hybrid(h):
    """요청문 창의 신종자본증권 자동 표(v4.2·v4.3 같음)"""
    from .collectors import dart_hybrid
    a = h.get("auto") or {}
    return {"rows": [{k: r.get(k) for k in ("round", "pay_date", "face_won", "coupon", "annual_eok", "stepup", "call_date", "call_basis",
                                            "maturity", "status", "why", "rcept_no", "missing", "stepped")} for r in a.get("rows") or []],
            "note": a.get("note"), "annual_note": a.get("annual_note"), "annual": h["annual"], "annual_src": h["annual_src"],
            "balance": h["balance"], "balance_when": h["balance_when"], "has": h["has"], "guide": dart_hybrid.GUIDE,
            "bad": [{"rcept_no": r["rcept_no"], "report_nm": r["report_nm"], "error": r["error"]} for r in h.get("auto_bad") or []]}
