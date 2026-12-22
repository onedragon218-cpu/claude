"""DART(금융감독원 전자공시) 수집기.

- parse_statement(): DART '단일회사 전체 재무제표'(fnlttSinglAcntAll) 응답 JSON을 계정 값으로 바꾼다.
  API로 받은 응답과, 다른 경로로 받아 저장한 같은 형식의 JSON 파일 모두 처리한다.
- fetch_*(): OpenDART API 호출. 환경변수 DART_API_KEY 가 필요하다(무료, opendart.fss.or.kr 에서 발급).
"""
import io
import json
import os
import re
import urllib.parse
import urllib.request
import zipfile

from .. import config

API = "https://opendart.fss.or.kr/api/"
UA = "corp-analyzer/1.0 (personal research; github.com/onedragon218-cpu/claude)"
REPRT_PERIOD = {"11011": "FY", "11012": "H1", "11013": "Q1", "11014": "Q3"}
REPRT_NAME = {"11011": "사업보고서", "11012": "반기보고서", "11013": "1분기보고서", "11014": "3분기보고서"}

# 계정 → (재무제표 구분, 표준 계정 ID 후보, 계정명 후보)
MAP = {
    "acc_revenue": (("IS", "CIS"), ["ifrs-full_Revenue"], ["매출액", "수익(매출액)", "영업수익"]),
    "acc_op": (("IS", "CIS"), ["dart_OperatingIncomeLoss"], ["영업이익", "영업이익(손실)"]),
    "acc_ni": (("IS", "CIS"), ["ifrs-full_ProfitLoss"], ["당기순이익", "당기순이익(손실)"]),
    "acc_ni_owner": (("IS", "CIS"), ["ifrs-full_ProfitLossAttributableToOwnersOfParent"],
                     ["지배기업소유주지분", "지배기업의소유주", "지배기업의소유주지분", "지배주주지분", "지배회사지분", "지배기업소유지분",
                      "지배기업지분", "지배주주순이익", "지배기업소유주지분순이익", "지배기업소유주지분순손익"]),
    # 비지배지분 순이익(2026-11-28): 지배순이익 줄이 없으면 당기순이익 − 비지배지분으로 구함
    "acc_ni_nci": (("IS", "CIS"), ["ifrs-full_ProfitLossAttributableToNoncontrollingInterests"],
                   ["비지배지분", "비지배주주지분", "비지배지분순이익", "비지배지분순손익"]),
    "acc_eps_basic": (("IS", "CIS"), ["ifrs-full_BasicEarningsLossPerShare"], ["기본주당이익", "기본주당순이익", "기본주당이익(손실)", "기본주당순손익", "보통주기본주당순손익"]),
    "acc_assets": (("BS",), ["ifrs-full_Assets"], ["자산총계"]),
    "acc_liab": (("BS",), ["ifrs-full_Liabilities"], ["부채총계"]),
    "acc_eq": (("BS",), ["ifrs-full_Equity"], ["자본총계"]),
    "acc_eq_owner": (("BS",), ["ifrs-full_EquityAttributableToOwnersOfParent"], ["지배기업소유주지분", "지배기업의소유주에게귀속되는자본"]),
}
# 가치평가(DCF·ROIC·WACC)용 계정
MAP.update({
    "acc_pretax": (("IS", "CIS"), ["ifrs-full_ProfitLossBeforeTax"], ["법인세비용차감전순이익", "법인세비용차감전순이익(손실)"]),
    "acc_tax": (("IS", "CIS"), ["ifrs-full_IncomeTaxExpenseContinuingOperations"], ["법인세비용", "법인세비용(수익)", "법인세수익(비용)"]),
    "acc_ocf": (("CF",), ["ifrs-full_CashFlowsFromUsedInOperatingActivities"], ["영업활동현금흐름", "영업활동으로인한현금흐름"]),
    "acc_capex_ppe": (("CF",), ["ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"], ["유형자산의취득", "유형자산취득"]),
    "acc_capex_int": (("CF",), ["ifrs-full_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities"], ["무형자산의취득", "무형자산취득"]),
    # 이자지급: 영업활동 분류(FCFF 계산 때 되더함)와 재무활동 분류를 나눠 둔다. 표준코드가 없으면 영업활동으로 본다
    "acc_int_paid": (("CF",), ["ifrs-full_InterestPaidClassifiedAsOperatingActivities"], ["이자의지급", "이자지급", "이자의지급(영업)"]),
    "acc_int_paid_fin": (("CF",), ["ifrs-full_InterestPaidClassifiedAsFinancingActivities"], []),
    # 현금 추이·증감 원인(화면 H)
    "acc_cash_only": (("BS",), ["ifrs-full_CashAndCashEquivalents"], ["현금및현금성자산"]),
    "acc_cfi": (("CF",), ["ifrs-full_CashFlowsFromUsedInInvestingActivities"], ["투자활동현금흐름", "투자활동으로인한현금흐름"]),
    "acc_cff": (("CF",), ["ifrs-full_CashFlowsFromUsedInFinancingActivities"], ["재무활동현금흐름", "재무활동으로인한현금흐름"]),
    # 감가상각비·무형자산상각비(현금흐름표 조정 항목에 있을 때만, 없으면 XBRL 주석에서 보충)
    "acc_dep": (("CF",), ["dart_AdjustmentsForDepreciationExpense", "ifrs-full_AdjustmentsForDepreciationExpense"],
                ["감가상각비", "유형자산감가상각비", "유형자산상각비"]),
    "acc_amort": (("CF",), ["dart_AdjustmentsForAmortisationExpense", "ifrs-full_AdjustmentsForAmortisationExpense"],
                  ["무형자산상각비"]),
    # 2026-12-09 A7: 나이스정보통신은 '사용권자산감가상각비 조정'(dart_AdjustmentsForDepreciationRightofuseAssets) — 이름이 달라 못 읽었음
    "acc_rou_dep": (("CF",), ["dart_AdjustmentsForDepreciationRightofuseAssets"],
                    ["사용권자산감가상각비", "사용권자산상각비", "사용권자산감가상각비조정", "사용권자산상각비조정"]),
    "acc_da_total": (("CF",), ["ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense"], ["감가상각비및무형자산상각비", "감가상각비와상각비"]),
    "acc_fx": (("CF",), ["ifrs-full_EffectOfExchangeRateChangesOnCashAndCashEquivalents"],
               ["현금및현금성자산에대한환율변동효과", "외화표시현금및현금성자산의환율변동효과", "현금및현금성자산의환율변동효과"]),
    # 신종자본증권(2026-12-07 v4.2 A2·A6): 지배기업 자본으로 분류된 잔액(재무상태표)과 이익분배금(현금흐름표 지급액).
    # 자본변동표의 이익분배금(결의액, EPS 계산에서 빼는 금액)은 acc_hybrid_dist — 구성요소 줄이 여러 개라 _hybrid_dist로 따로 고름
    "acc_hybrid": (("BS",), ["dart_HybridBonds"], ["신종자본증권", "영구채", "신종자본증권(영구채)"]),
    "acc_hybrid_paid": (("CF",), ["dart_InterestPaidToHybridBond"], ["신종자본증권이익분배금", "신종자본증권이자지급", "신종자본증권배당금지급",
                                                                      "신종자본증권분배금지급", "신종자본증권이자의지급", "영구채이자지급"]),
    "acc_hybrid_dist": (("SCE",), ["dart_InterestExpenseForHybridBond"], []),
    # 영업외손익(2026-12-09 N4): 영업이익은 그대로인데 순이익·EPS만 움직인 원인을 숫자로. 금융수익은 음수일 수 있어 부호 그대로
    "acc_fin_income": (("IS", "CIS"), ["ifrs-full_FinanceIncome"], ["금융수익", "금융이익"]),
    "acc_fin_cost": (("IS", "CIS"), ["ifrs-full_FinanceCosts"], ["금융원가", "금융비용"]),
})
# 여러 줄을 더해야 하는 계정(재무상태표): 이름 규칙으로 찾는다
SUM = {
    "acc_debt": re.compile(r"(차입금|차입부채|사채|리스부채|유동성장기부채)"),     # 차입부채(2026-11-28, 전수 점검 D1)
    "acc_cash": re.compile(r"^(현금및현금성자산|단기금융상품)$"),
    "acc_lease_face": re.compile(r"리스부채"),
}
# 1년 내 만기 차입금(v4.2 A7) = 차입금 줄 중 이름이 '단기'·'유동'으로 시작하는 줄(리스부채 제외 — 분모도 리스 제외 차입금·사채)
SUM["acc_debt_cur"] = re.compile(r"^(단기|유동)")
# 단기금융자산(v4.2 A5 순차입금 B): 회사마다 '단기금융상품' 또는 '단기금융자산'으로 적음
SUM["acc_stfin"] = re.compile(r"^(단기금융상품|단기금융자산|단기투자자산|단기예금)$")
SUM_REQUIRE = {"acc_debt_cur": re.compile(r"(차입금|차입부채|사채|유동성장기부채)")}   # 이 정규식에도 맞아야 셈
SUM_EXCLUDE_KEY = {"acc_debt_cur": re.compile(r"리스")}
SUM_EXCLUDE = re.compile(r"(사채할인|상환할증|전환권조정|대여금|이자|미지급|충당)")
ALL_KEYS = list(MAP) + list(SUM)
ABS_KEYS = {"acc_fin_cost", "acc_hybrid_paid", "acc_hybrid_dist", "acc_capex_ppe", "acc_capex_int", "acc_int_paid", "acc_int_paid_fin", "acc_dep", "acc_amort", "acc_rou_dep",
            "acc_da_total"}   # 회사마다 부호 표기가 달라 절댓값 사용
CF_KEYS = {"acc_hybrid_paid", "acc_hybrid_dist", "acc_ocf", "acc_capex_ppe", "acc_capex_int", "acc_int_paid", "acc_int_paid_fin", "acc_cfi", "acc_cff", "acc_fx",
           "acc_dep", "acc_amort", "acc_rou_dep", "acc_da_total"}
FLOW = {"acc_revenue", "acc_op", "acc_ni", "acc_ni_owner", "acc_ni_nci", "acc_eps_basic", "acc_pretax", "acc_tax",
        "acc_fin_income", "acc_fin_cost"} | CF_KEYS
PARSER_VERSION = 12  # 12: 설비투자 품목별 취득 줄 합(A5)·사용권자산 상각 줄 이름(A7, 2026-12-09) / 11: 금융수익·금융원가(2026-12-09 N4) / 10: 1년 내 만기 차입금을 계정 ID·유동부채 위치로도 셈(2026-12-09 덴티움) / 9: 신종자본증권·1년 내 만기 차입금·단기금융자산(2026-12-07 v4.2) / 계정을 늘리면 올린다(5: 지배·비지배 순이익 귀속 줄, 6: 차입부채 줄, 7: 중단영업으로 나눠 실은 귀속 줄, 8: 귀속 줄 허용 오차 — 2026-11-29) → 저장해 둔 원본 응답을 네트워크 없이 다시 해석


def _num(s):
    if s in (None, "", "-"):
        return None
    s = str(s).replace(",", "").strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _norm_id(aid):
    return (aid or "").replace("ifrs_", "ifrs-full_", 1) if (aid or "").startswith("ifrs_") else (aid or "")


# 순이익 귀속(지배·비지배) 줄은 '당기순이익의 귀속'과 '총포괄손익의 귀속'에 같은 이름으로 두 번 나온다(단일 포괄손익계산서는 순서도 회사마다 다름).
# 예전엔 이름만 보고 첫 줄을 골라, 당기순이익 귀속 줄 이름이 목록과 다르면 총포괄손익 귀속 줄(기타포괄손익 포함)을 지배순이익으로 잡을 수 있었음
# → 순이익과 EPS 부호가 다른 해가 생김(덕산하이메탈 2023, 2026-11-28).
# 이제: 표준 ID(당기순이익 귀속 전용)가 있으면 그것, 없으면 이름 후보들 중 '지배 + 비지배 = 당기순이익'이 맞는 쌍만 씀. 못 고르면 결측.
ATTRIB = {"acc_ni_owner": re.compile(r"^지배(기업|회사|주주|지분)"), "acc_ni_nci": re.compile(r"^비지배")}


def _is_comprehensive(it):
    aid = _norm_id(it.get("account_id"))
    return "ComprehensiveIncome" in aid or "포괄" in (it.get("account_nm") or "")


def _attrib_candidates(lst, key, col):
    sjs, ids, names = MAP[key]
    out = []
    for sj in sjs:
        for it in lst:
            if it.get("sj_div") != sj or _is_comprehensive(it):
                continue
            nm = re.sub(r"\s", "", it.get("account_nm", ""))
            if key == "acc_ni_owner" and nm.startswith("비지배"):
                continue
            if nm in names or ATTRIB[key].search(nm):
                v = _num(it.get(col))
                if v is not None:
                    out.append(v)
    return out


def _std_rows(lst, key, col):
    sjs, ids, _ = MAP[key]
    return [_num(it.get(col)) for sj in sjs for it in lst
            if it.get("sj_div") == sj and _norm_id(it.get("account_id")) in ids and _num(it.get(col)) is not None]


def _find_attrib(lst, key, col):
    """지배·비지배 순이익. 중단영업이 있는 회사는 귀속 줄을 '계속영업분'·'중단영업분'으로 나눠 싣고, 표준 ID를 계속영업분에만 붙이기도 함
    (삼성전기·LG이노텍·덕산하이메탈 등 — 2026-11-28 전수 점검 A3·A4). 그래서 표준 ID 줄도 그대로 믿지 않고 **지배 + 비지배 = 당기순이익**이
    맞는 조합만 씀: 한 줄씩 → 이웃한 두 줄의 합 → 전부의 합 순서. 당기순이익을 모르면 표준 ID 줄, 그것도 없으면 이름 후보가 하나일 때만. 못 고르면 결측"""
    ni = _find(lst, "acc_ni", col)
    all_o, all_n = _attrib_candidates_all(lst, "acc_ni_owner", col), _attrib_candidates_all(lst, "acc_ni_nci", col)
    if ni is None:
        std = _std_rows(lst, key, col)
        xs = all_o if key == "acc_ni_owner" else all_n
        return std[0] if std else (xs[0] if len(xs) == 1 else None)
    tol = max(abs(ni) * 0.002, 1e7)             # 0.2% 또는 1천만 원 — 원 단위 원본이라 맞는 조합은 거의 정확히 맞음(2026-11-29: 1%는 우연한 조합을 받아들였음)

    def opts(xs, zero_ok):
        o = list(xs)
        o += [xs[i] + xs[i + 1] for i in range(len(xs) - 1)]
        if len(xs) > 2:
            o.append(sum(xs))
        if zero_ok and not xs:                  # 비지배지분 줄이 아예 없을 때만 0으로 봄(줄이 있는데 0으로 두면 셀트리온 2022처럼 비지배 몫이 사라짐)
            o.append(0.0)
        return o
    for O in opts(all_o, False):
        for N in opts(all_n, True):
            if abs(O + N - ni) <= tol:
                return O if key == "acc_ni_owner" else N
    return None


SPLIT_NM = re.compile(r"^(계속|중단)영업(손익|이익|손실|순이익|순손실|이익\(손실\))$")


def _attrib_candidates_all(lst, key, col):
    """귀속 줄 후보를 표에 나온 순서대로: 표준 ID 줄 + 이름 후보 + (지배 쪽만) 당기순이익 줄 **뒤에** 나오는 ID 없는 '계속/중단영업손익' 줄
    (ISC처럼 지배 귀속을 '계속영업손익·중단영업손익'으로 적은 경우). 총포괄손익 귀속 줄은 뺌"""
    sjs, ids, names = MAP[key]
    out = []
    for sj in sjs:
        after_ni = False
        for it in lst:
            if it.get("sj_div") != sj:
                continue
            aid = _norm_id(it.get("account_id"))
            nm = re.sub(r"\s", "", it.get("account_nm", ""))
            if aid == "ifrs-full_ProfitLoss":
                after_ni = True
                continue
            if _is_comprehensive(it) or (key == "acc_ni_owner" and nm.startswith("비지배")):
                continue
            hit = aid in ids or nm in names or ATTRIB[key].search(nm) or \
                (key == "acc_ni_owner" and after_ni and SPLIT_NM.match(nm) and not aid.startswith("ifrs-full_ProfitLossFrom"))
            if hit:
                v = _num(it.get(col))
                if v is not None and v not in out:
                    out.append(v)
    return out


HYBRID_DIST_NM = re.compile(r"^(신종자본증권|영구채|자본증권)(의)?(이익)?(배당|분배금|이자|이익분배|상환이자)")


def _hybrid_dist(lst, col):
    """자본변동표의 신종자본증권 이익분배금(결의액). 자본 구성요소별 줄이 여러 개라 '지배기업 소유주 지분 합계' 줄 → '연결재무제표 합계' 줄
    → 구성요소 표시가 없는 줄 순서로 하나만 고름(이익잉여금 칸 줄과 합계 줄을 더하면 두 번 셈). 못 고르면 None"""
    rows = [it for it in lst if it.get("sj_div") == "SCE" and (_norm_id(it.get("account_id")) == "dart_InterestExpenseForHybridBond"
            or HYBRID_DIST_NM.match(re.sub(r"\s", "", it.get("account_nm", ""))))]
    if not rows:
        return None
    det = lambda it: re.sub(r"\s", "", it.get("account_detail") or "-")
    for ok in (lambda d: d.endswith("지배기업의소유주에게귀속되는지분[구성요소]") and d.count("|") == 1,
               lambda d: d.startswith("연결재무제표[member]") or d == "자본[구성요소]",
               lambda d: d in ("-", "")):
        vs = [_num(it.get(col)) for it in rows if ok(det(it)) and _num(it.get(col)) is not None]
        if vs:
            return vs[0]
    return None


def _find(lst, key, col):
    if key == "acc_hybrid_dist":
        return _hybrid_dist(lst, col)
    if key in ATTRIB:
        return _find_attrib(lst, key, col)
    sjs, ids, names = MAP[key]
    for sj in sjs:                       # 1순위: 표준 계정 ID
        for it in lst:
            if it.get("sj_div") == sj and _norm_id(it.get("account_id")) in ids:
                v = _num(it.get(col))
                if v is not None:
                    return v
    for sj in sjs:                       # 2순위: 계정 이름
        for it in lst:
            if it.get("sj_div") == sj and re.sub(r"\s", "", it.get("account_nm", "")) in names:
                v = _num(it.get(col))
                if v is not None:
                    return v
    return None


# 설비투자 계정(2026-12-09 A5): '유형자산의 취득' 합계 줄 없이 집기비품·기계장치·건설중인자산(유형) 등을 따로 싣는 회사가 있음
# (나이스정보통신 2025: 표준 ID는 '회원권의 취득' 0원 한 줄뿐 → 무형 투자 40억이 0으로 잡혔음).
# 규칙: 합계 줄(표준 ID 줄이 품목 이름이 아니거나, 이름이 '유형/무형자산의 취득')이 있으면 그 줄 · 없으면 품목별 취득 줄을 모두 더함(절댓값).
CAPEX_ITEM = {
    "acc_capex_ppe": re.compile(r"^(토지|건물|구축물|기계장치|차량운반구|차량|공구와기구|공기구|집기비품|비품|공구기구비품|시설장치|선박|항공기|"
                                r"기타유형자산|건설중인자산(\(유형자산\)|\(유형\))?|사용권자산외유형자산)의?취득"),
    "acc_capex_int": re.compile(r"^(소프트웨어|기타의?무형자산|개발비|산업재산권|특허권|상표권|회원권|라이선스|라이센스|시설이용권|"
                                r"건설중인자산\((무형자산|무형)\)|건설중인무형자산)의?취득"),
}


def capex_rules(lst, key, col):
    rx = CAPEX_ITEM[key]
    _, ids, names = MAP[key]
    total, items, seen = None, [], set()
    for i, it in enumerate(lst):
        if it.get("sj_div") != "CF":
            continue
        nm = re.sub(r"\s", "", it.get("account_nm", ""))
        v = _num(it.get(col))
        if v is None or "처분" in nm:
            continue
        is_std = _norm_id(it.get("account_id")) in ids
        if rx.match(nm):
            if i not in seen:
                items.append(abs(v)); seen.add(i)
        elif (is_std or nm in names) and total is None:
            total = abs(v)
    if total is not None:
        return total
    return sum(items) if items else None


# 1년 내 만기 차입금(2026-12-09 덴티움 E1): 유동부채 아래 줄 이름이 그냥 '차입금'인 회사(계정 ID CurrentBorrowings…)를 0으로 셌음.
# 이제 ① 계정 ID ② 재무상태표에서 '유동부채'와 '비유동부채(또는 부채총계)' 사이에 있는 차입금·사채 줄 ③ 이름이 '단기·유동'으로 시작하는 줄
# 중 하나라도 맞으면 셈(②를 찾으면 ③은 쓰지 않음). 리스부채는 뺌(분모도 리스 제외 차입금·사채).
CUR_DEBT_IDS = {"ifrs-full_CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings", "ifrs-full_ShorttermBorrowings",
                "ifrs-full_CurrentPortionOfLongtermBorrowings", "ifrs-full_CurrentPortionOfNoncurrentBorrowings",
                "ifrs-full_CurrentBondsIssued", "ifrs-full_CurrentPortionOfBondsIssued"}
_CUR_START_ID, _CUR_START_NM = "ifrs-full_CurrentLiabilities", {"유동부채", "유동부채합계"}
_CUR_END_ID = {"ifrs-full_NoncurrentLiabilities", "ifrs-full_Liabilities", "ifrs-full_Equity", "ifrs-full_EquityAndLiabilities"}
_CUR_END_NM = {"비유동부채", "비유동부채합계", "부채총계", "자본총계", "부채와자본총계", "자본"}
_DEBT_NM = re.compile(r"(차입금|차입부채|사채|유동성장기부채)")


def debt_cur_rules(lst, col):
    """1년 내 만기 차입금을 세 규칙으로 따로 셈. 반환: dict(id, pos, name, used, section) — 원 단위, 규칙이 쓸 수 없으면 None"""
    ids = pos = nm_ = used = 0.0
    hit_id = hit_nm = hit_used = False
    sec, found = None, False
    for it in lst:
        if it.get("sj_div") != "BS":
            continue
        aid, nm = _norm_id(it.get("account_id")), re.sub(r"\s", "", it.get("account_nm", ""))
        if aid == _CUR_START_ID or nm in _CUR_START_NM:
            sec, found = "cur", True
            continue
        if aid in _CUR_END_ID or nm in _CUR_END_NM:
            sec = None
            continue
        v = _num(it.get(col))
        if v is None or SUM_EXCLUDE.search(nm) or "리스" in nm:
            continue
        a = aid in CUR_DEBT_IDS
        b = sec == "cur" and bool(_DEBT_NM.search(nm))
        c = bool(SUM["acc_debt_cur"].search(nm)) and bool(SUM_REQUIRE["acc_debt_cur"].search(nm))
        if a:
            ids += v; hit_id = True
        if b:
            pos += v
        if c:
            nm_ += v; hit_nm = True
        if a or b or (c and not found):
            used += v; hit_used = True
    has_bs = any(it.get("sj_div") == "BS" and _num(it.get(col)) is not None for it in lst)
    if not has_bs:
        return {"id": None, "pos": None, "name": None, "used": None, "section": False}
    return {"id": ids if hit_id else None, "pos": pos if found else None, "name": nm_ if hit_nm else 0.0,
            "used": used if (hit_used or has_bs) else None, "section": found}


def _sum(lst, key, col):
    if key == "acc_debt_cur":
        return debt_cur_rules(lst, col)["used"]
    rx, tot, hit = SUM[key], 0.0, False
    for it in lst:
        if it.get("sj_div") != "BS":
            continue
        nm = re.sub(r"\s", "", it.get("account_nm", ""))
        if rx.search(nm) and not SUM_EXCLUDE.search(nm) and (key not in SUM_REQUIRE or SUM_REQUIRE[key].search(nm)) \
                and not (key in SUM_EXCLUDE_KEY and SUM_EXCLUDE_KEY[key].search(nm)):
            v = _num(it.get(col))
            if v is not None:
                tot += v; hit = True
    has_bs = any(it.get("sj_div") == "BS" and _num(it.get(col)) is not None for it in lst)
    return tot if (hit or has_bs) else None   # 재무상태표는 있는데 해당 줄이 없으면 0


def _val(lst, key, col):
    v = _sum(lst, key, col) if key in SUM else (capex_rules(lst, key, col) if key in CAPEX_ITEM else _find(lst, key, col))
    if key == "acc_int_paid" and v is not None:
        # 이름으로 찾은 '이자지급'이 실제로는 재무활동 분류 줄이면 영업활동 이자로 보지 않는다
        has_op_id = any(_norm_id(it.get("account_id")) == "ifrs-full_InterestPaidClassifiedAsOperatingActivities" for it in lst)
        if not has_op_id and _find(lst, "acc_int_paid_fin", col) is not None:
            v = None
    if v is not None and key in ABS_KEYS:
        v = abs(v)
    return v


def parse_statement(d, fs_div="CFS"):
    """반환: dict(meta=..., values=[(fiscal_year, period, metric, value, col)])"""
    lst = d.get("list") or []
    if not lst:
        return {"meta": {"status": d.get("status"), "message": d.get("message")}, "values": []}
    year = int(lst[0]["bsns_year"])
    reprt = lst[0]["reprt_code"]
    period = REPRT_PERIOD[reprt]
    meta = {"rcept_no": lst[0]["rcept_no"], "bsns_year": year, "reprt_code": reprt, "period": period,
            "basis": fs_div, "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={lst[0]['rcept_no']}"}
    out = []
    if reprt == "11011":
        cols = [("thstrm_amount", year, "당기"), ("frmtrm_amount", year - 1, "전기"), ("bfefrmtrm_amount", year - 2, "전전기")]
        for col, y, cname in cols:
            for key in ALL_KEYS:
                v = _val(lst, key, col)
                if v is not None:
                    out.append((y, "FY", key, v, cname))
    else:
        for key in ALL_KEYS:
            col = "thstrm_add_amount" if (key in FLOW and key not in CF_KEYS) else "thstrm_amount"
            v = _val(lst, key, col)
            if v is None and key in FLOW:   # 1분기 보고서는 누적 열이 비어 있을 수 있음
                v = _val(lst, key, "thstrm_amount")
            if v is not None:
                out.append((year, period, key, v, "당기누적" if key in FLOW else "당기말"))
            if key in FLOW:                 # 전년 같은 기간 누적(최근 12개월 계산용)
                pcol = "frmtrm_amount" if key in CF_KEYS else "frmtrm_add_amount"
                pv = _val(lst, key, pcol)
                if pv is not None:
                    out.append((year - 1, period, key, pv, "전년동기누적"))
    return {"meta": meta, "values": out}


def parse_shares(d):
    """주식의 총수 현황(stockTotqySttus) 응답 → {'common':..., 'pref':..., 'treasury_common':..., ...}"""
    res = {}
    for it in d.get("list") or []:
        se = re.sub(r"\s", "", it.get("se", ""))
        kind = "common" if "보통" in se else "pref" if "우선" in se else None
        if kind is None:
            continue
        issued = _num(it.get("istc_totqy"))
        treasury = _num(it.get("tesstk_co"))
        if issued is not None:
            res[kind] = issued
        if treasury is not None:
            res["treasury_" + kind] = treasury
    if d.get("list"):
        res["rcept_no"] = d["list"][0].get("rcept_no")
    return res


# ---------------- OpenDART API ----------------
class DartUnavailable(Exception):
    pass


def key_file():
    """저장소 밖의 사용자 폴더(윈도우: %APPDATA%\\corp-analyzer)에 키를 둔다. 저장소에 커밋될 일이 없다."""
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "corp-analyzer", "dart_api_key.txt")


def api_key():
    """1순위 환경변수 DART_API_KEY, 2순위 키 파일."""
    k = os.environ.get("DART_API_KEY", "").strip()
    if not k and os.path.exists(key_file()):
        with open(key_file(), encoding="utf-8") as f:
            k = f.read().strip()
    if not k:
        raise DartUnavailable("DART_API_KEY가 없습니다(환경변수 또는 키 파일).")
    return k


def has_key():
    try:
        api_key()
        return True
    except DartUnavailable:
        return False


def _get(path, **params):
    params["crtfc_key"] = api_key()
    url = API + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception as e:  # 네트워크 차단 등
        raise DartUnavailable(f"DART 접속 실패: {e}") from e


def get_json(path, **params):
    d = json.loads(_get(path, **params).decode("utf-8"))
    if d.get("status") not in ("000", "013"):   # 013 = 조회된 데이터 없음
        raise DartUnavailable(f"DART 오류 {d.get('status')}: {d.get('message')}")
    return d


def corp_list(refresh_days=30, allow_download=True):
    """상장사 전체 목록 {종목코드: {corp_code, name}}. data/corp_codes.json 에 저장해 두고,
    30일이 지났거나 없으면(키가 있을 때) 다시 받는다. 키가 없으면 저장본만 쓴다."""
    import time
    cache = os.path.join(config.DATA_DIR, "corp_codes.json")
    fresh = os.path.exists(cache) and (time.time() - os.path.getmtime(cache)) < refresh_days * 86400
    if os.path.exists(cache) and (fresh or not allow_download or not has_key()):
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    if not has_key():
        return {}
    try:
        raw = _get("corpCode.xml")
    except DartUnavailable:
        if os.path.exists(cache):
            with open(cache, encoding="utf-8") as f:
                return json.load(f)
        raise
    z = zipfile.ZipFile(io.BytesIO(raw))
    xml = z.read(z.namelist()[0]).decode("utf-8")
    m = {}
    for blk in re.findall(r"<list>(.*?)</list>", xml, re.S):
        sc = re.search(r"<stock_code>\s*([0-9][0-9A-Z]{5})\s*</stock_code>", blk)
        if sc:
            m[sc.group(1)] = {"corp_code": re.search(r"<corp_code>(\d+)</corp_code>", blk).group(1),
                              "name": re.search(r"<corp_name>(.*?)</corp_name>", blk).group(1).strip()}
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
    return m


def corp_code(stock_code):
    """종목코드 → DART 고유번호."""
    m = corp_list()
    if stock_code not in m:
        m = corp_list(refresh_days=0)      # 신규 상장일 수 있으니 한 번 새로 받아 본다
    if stock_code not in m:
        raise DartUnavailable(f"{stock_code}: DART 고유번호를 찾지 못했습니다.")
    return m[stock_code]


def norm_name(s):
    """회사 이름 비교용: (주)·㈜·주식회사·공백·기호를 빼고 소문자로"""
    s = re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사", "", str(s or ""))
    return re.sub(r"[\s\.\,·\-&()\[\]]", "", s).lower()


def corp_names(refresh_days=30, allow_download=True):
    """DART 전체 회사(상장폐지·비상장 포함) {정리한 이름: [corp_code, …]}. data/corp_names.json에 저장.
    상장폐지 회사는 corp_list(지금 상장 종목코드)에 없어서 따로 둠(2026-12-22, 과거 PBR)"""
    import time
    cache = os.path.join(config.DATA_DIR, "corp_names.json")
    fresh = os.path.exists(cache) and (time.time() - os.path.getmtime(cache)) < refresh_days * 86400
    if os.path.exists(cache) and (fresh or not allow_download or not has_key()):
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    if not has_key():
        return {}
    raw = _get("corpCode.xml")
    z = zipfile.ZipFile(io.BytesIO(raw))
    xml = z.read(z.namelist()[0]).decode("utf-8")
    m = {}
    for blk in re.findall(r"<list>(.*?)</list>", xml, re.S):
        cc = re.search(r"<corp_code>(\d+)</corp_code>", blk)
        nm = re.search(r"<corp_name>(.*?)</corp_name>", blk)
        if cc and nm:
            m.setdefault(norm_name(nm.group(1)), []).append(cc.group(1))
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
    return m


def company_jurir(corp):
    """DART 기업개황의 법인등록번호(숫자 13자리, 없으면 '')"""
    d = get_json("company.json", corp_code=corp)
    return re.sub(r"\D", "", str(d.get("jurir_no") or ""))


def fetch_statement(corp, year, reprt="11011", fs_div="CFS"):
    return get_json("fnlttSinglAcntAll.json", corp_code=corp, bsns_year=str(year), reprt_code=reprt, fs_div=fs_div)


def fetch_shares(corp, year, reprt="11011"):
    return get_json("stockTotqySttus.json", corp_code=corp, bsns_year=str(year), reprt_code=reprt)


def fetch_main_accounts(corp, year, reprt="11011"):
    """단일회사 주요계정(fnlttSinglAcnt): 자본금·자본총계 등(연결·별도 모두)"""
    return get_json("fnlttSinglAcnt.json", corp_code=corp, bsns_year=str(year), reprt_code=reprt)


def fetch_disclosures(corp, bgn_de, end_de=None, pblntf_ty="A", max_pages=10):
    """공시 목록. pblntf_ty: A=정기공시, I=거래소공시(관리종목·매매거래정지·상장폐지 등). 정정 공시는 [기재정정] 등이 붙는다."""
    out, page = [], 1
    while page <= max_pages:
        p = dict(corp_code=corp, bgn_de=bgn_de, page_no=page, page_count=100)
        if pblntf_ty:                      # 비우면 모든 공시 유형(2026-12-09 신탁 취득상황보고서 찾기)
            p["pblntf_ty"] = pblntf_ty
        if end_de:
            p["end_de"] = end_de
        d = get_json("list.json", **p)
        out += d.get("list") or []
        if page >= int(d.get("total_page") or 1):
            return out
        page += 1
    return out
