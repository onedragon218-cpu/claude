"""상장 유지 위험 점검(종목 찾기용). 근거는 DART에 올라온 거래소 공시와 DART 주요계정뿐이다.

(2026-12-04 사용자 지시) 체크를 막지 않고 사용자가 보고 판단한다. 단계는 위험 · 주의 · 정상(참고 표시 가능).
위험(DANGER) — 실제 퇴출 절차가 진행 중이거나 재무 요건을 이미 충족
  관리종목 · 상장폐지·실질심사 · 감사의견 비적정 · 회생·파산(최근 12개월 거래소 공시, 해제·상장유지 공시가 뒤에 있으면 풀림)
  자본잠식 50% 이상(최근 보고서) · 자기자본 10억 미만(코스닥, 직전 사업연도)
  매출액 기준 미달(직전 사업연도: 코스닥 30억 · 유가증권 50억 미만)
  법인세비용차감전계속사업손실(법차손) 요건(코스닥): 최근 3년 중 2년 법차손 > 자기자본 50% 이면서 10억 이상 + 직전 연도도 법차손
주의(CAUTION) — 근접 또는 지정 우려
  관리종목 지정 우려 · 투자주의환기종목 · 거래정지(시장 경보 외 사유) · 부분 자본잠식
  매출액 기준 근접(기준의 2배 미만) · 법차손 근접(직전 연도 1년만 요건 해당)
참고(INFO) — 단계에 반영하지 않고 이름만 표시
  시장 경보(투자경고·투자위험·단기과열 지정, 그에 따른 매매거래정지): 주가 변동성 때문이지 재무 문제가 아님
영업손실 연속 요건(코스닥 4년 관리종목)은 2022년 규정 개정으로 삭제되어 쓰지 않는다. 시가총액 요건은 주가가 필요해 점검하지 않는다.
기술특례 상장사는 매출액·법차손 요건이 일정 기간 면제될 수 있다(앱은 구분하지 않으므로 화면에 적는다).
"""
import datetime as dt
import re

from .collectors import dart

RISK_VER = 3          # 3: 재무 체력(vital) 추가(2026-12-04)
DANGER = ["관리종목", "상장폐지·실질심사", "감사의견 비적정", "회생·파산", "자본잠식 50% 이상", "자기자본 10억 미만",
          "매출액 기준 미달", "법차손 요건"]
CAUTION = ["관리종목 지정 우려", "투자주의환기종목", "거래정지", "부분 자본잠식", "매출액 기준 근접", "법차손 근접"]
INFO = ["시장 경보"]
EXCLUDE = DANGER          # 예전 이름(호환)
WARN_RX = re.compile(r"(투자경고|투자위험|단기과열|시장경보)")
REV_MIN = {"KOSDAQ": 30e8, "KOSPI": 50e8}


def _n(s):
    return re.sub(r"\s", "", s or "")


def from_disclosures(items, today=None):
    """거래소 공시 목록(최근 12개월) → [(사유, 내용, 날짜, 접수번호)]"""
    rows = sorted(items, key=lambda d: (d.get("rcept_dt", ""), d.get("rcept_no", "")))
    state = {}   # 사유 → (내용, 날짜, 접수번호) 또는 None(해제)
    for d in rows:
        nm, date, no = _n(d.get("report_nm")), d.get("rcept_dt"), d.get("rcept_no")
        raw = re.sub(r"\s+", " ", d.get("report_nm", "")).strip()
        if "관리종목지정우려" in nm:
            state["관리종목 지정 우려"] = (raw, date, no)
        elif "관리종목" in nm and "해제" in nm:
            state["관리종목"] = None
            state["감사의견 비적정"] = None     # 감사의견 사유가 해소되어 해제된 경우 함께 풀림
        elif "관리종목지정" in nm:
            state["관리종목"] = (raw, date, no)
        if "투자주의환기종목" in nm:
            state["투자주의환기종목"] = None if "해제" in nm else (raw, date, no)
        if "상장유지" in nm:
            state["상장폐지·실질심사"] = None
            state["감사의견 비적정"] = None
        elif "상장폐지" in nm or "상장적격성실질심사" in nm or "기업심사위원회" in nm:
            state["상장폐지·실질심사"] = (raw, date, no)
        if WARN_RX.search(nm) and "해제" not in nm:
            state["시장 경보"] = (raw, date, no)            # 변동성 경보(그에 따른 1일 정지 포함) — 참고만
        elif "매매거래정지" in nm or "거래재개" in nm:
            state["거래정지"] = None if ("해제" in nm or "거래재개" in nm) else (raw, date, no)
        if re.search(r"(감사의견|의견).*(거절|부적정|한정)|의견거절", nm) and "해제" not in nm:
            state["감사의견 비적정"] = (raw, date, no)
        if "회생절차" in nm or "파산" in nm:
            state["회생·파산"] = (raw, date, no)
    return [(k, *v) for k, v in state.items() if v]


def from_accounts(items):
    """주요계정 목록 → (자본잠식률, 자본금, 자본총계, 기준) 또는 None"""
    for fs in ("CFS", "OFS"):
        cap = eq = None
        for it in items:
            if it.get("fs_div") != fs or it.get("sj_div") != "BS":
                continue
            nm = _n(it.get("account_nm"))
            v = dart._num(it.get("thstrm_amount"))
            if nm == "자본금" and v is not None:
                cap = v
            elif nm == "자본총계" and v is not None:
                eq = v
        if cap and eq is not None:
            return ((cap - eq) / cap, cap, eq, "연결" if fs == "CFS" else "별도")
    return None


def _mk(market):
    m = (market or "").upper()
    return "KOSDAQ" if "KOSDAQ" in m or "코스닥" in m else ("KOSPI" if "KOSPI" in m or "유가" in m else None)


def from_annual(items, market=None, year=None):
    """직전 사업보고서 주요계정(당기·전기·전전기 열) → 재무 요건 flags. 연결이 있으면 연결, 없으면 별도."""
    mk = _mk(market)
    for fs in ("CFS", "OFS"):
        rows = [it for it in items if it.get("fs_div") == fs]
        if not rows:
            continue
        def get(rx, sj, col):
            for it in rows:
                if it.get("sj_div") == sj and re.search(rx, _n(it.get("account_nm"))):
                    v = dart._num(it.get(col))
                    if v is not None:
                        return v
            return None
        cols = ("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount")
        rev = get(r"^(매출액|수익\(매출액\)|영업수익|매출)$", "IS", cols[0])
        eqs = [get(r"^자본총계$", "BS", c) for c in cols]
        pti = [get(r"^법인세(비용)?차감전", "IS", c) for c in cols]
        basis = f"{year or ''} 사업보고서({'연결' if fs == 'CFS' else '별도'})".strip()
        flags = []
        thr = REV_MIN.get(mk)
        if rev is not None and thr:
            if rev < thr:
                flags.append(("매출액 기준 미달", f"{basis} 매출액 {rev / 1e8:,.1f}억 < {mk} 기준 {thr / 1e8:.0f}억(기술특례 상장사는 면제 기간이 있을 수 있음)"))
            elif rev < 2 * thr:
                flags.append(("매출액 기준 근접", f"{basis} 매출액 {rev / 1e8:,.1f}억(기준 {thr / 1e8:.0f}억의 2배 미만)"))
        if mk == "KOSDAQ":
            if eqs[0] is not None and 0 < eqs[0] < 10e8:
                flags.append(("자기자본 10억 미만", f"{basis} 자본총계 {eqs[0] / 1e8:,.1f}억"))
            hit = [p is not None and e is not None and p < 0 and -p > 0.5 * e and -p >= 10e8 for p, e in zip(pti, eqs)]
            if pti[0] is not None and pti[0] < 0:
                yrs = "·".join(str((year or 0) - i) if year else ["당기", "전기", "전전기"][i] for i, h in enumerate(hit) if h)
                if sum(hit) >= 2:
                    flags.append(("법차손 요건", f"{basis} 최근 3년 중 {sum(hit)}년({yrs}) 법차손이 자기자본 50% 초과·10억 이상, 직전 연도도 법차손(기술특례 면제 가능)"))
                elif hit[0]:
                    flags.append(("법차손 근접", f"{basis} 직전 연도 법차손 {-pti[0] / 1e8:,.1f}억 > 자기자본 50%(3년 중 2년이면 관리종목 요건)"))
        return flags
    return []


VITAL_GOOD = {"op_pos": 3, "debt_max": 2.0, "cur_min": 1.0}     # 좋음: 영업흑자 3/3 · 부채비율 ≤ 200% · 유동비율 ≥ 100%
VITAL_WEAK = {"op_pos_max": 1, "debt_over": 4.0}               # 약함: 영업흑자 ≤ 1/3 또는 부채비율 > 400% 또는 자본총계 ≤ 0


def vitality(items, year=None):
    """직전 사업보고서 주요계정(3년 열) → 재무 체력. 1차 거르기용(10년 판단은 DB 추가 뒤 H·M탭)."""
    for fs in ("CFS", "OFS"):
        rows = [it for it in items if it.get("fs_div") == fs]
        if not rows:
            continue
        def get(name, sj, col):
            for it in rows:
                if it.get("sj_div") == sj and _n(it.get("account_nm")) == name:
                    return dart._num(it.get(col))
            return None
        cols = ("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount")
        ops = [v for v in (get("영업이익", "IS", c) for c in cols) if v is not None]
        nis = [v for v in (get("당기순이익", "IS", c) for c in cols) if v is not None]
        liab, eq = get("부채총계", "BS", cols[0]), get("자본총계", "BS", cols[0])
        ca, cl = get("유동자산", "BS", cols[0]), get("유동부채", "BS", cols[0])
        fin = ca is None and cl is None          # 유동·비유동 구분이 없는 형식(은행·보험 등) → 부채비율 판정 안 함
        out = {"basis": f"{year or ''} 사업보고서({'연결' if fs == 'CFS' else '별도'})".strip(),
               "op_pos": sum(v > 0 for v in ops), "op_n": len(ops), "ni_pos": sum(v > 0 for v in nis), "ni_n": len(nis),
               "debt": liab / eq if liab is not None and eq and eq > 0 else None, "cur": ca / cl if ca is not None and cl else None,
               "equity": eq, "fin": fin}
        if not ops or eq is None:
            out["grade"] = "미확인"
        elif eq <= 0 or (out["op_pos"] <= VITAL_WEAK["op_pos_max"]) or (not fin and out["debt"] is not None and out["debt"] > VITAL_WEAK["debt_over"]):
            out["grade"] = "약함"
        elif (out["op_n"] == 3 and out["op_pos"] == VITAL_GOOD["op_pos"] and (fin or (out["debt"] is not None and out["debt"] <= VITAL_GOOD["debt_max"]
              and out["cur"] is not None and out["cur"] >= VITAL_GOOD["cur_min"]))):
            out["grade"] = "좋음"
        else:
            out["grade"] = "보통"
        return out
    return {"grade": "미확인"}


def level_of(flags):
    types = {f["type"] for f in flags}
    return "위험" if types & set(DANGER) else ("주의" if types & set(CAUTION) else "정상")


def assess(corp, today=None, market=None):
    """DART 거래소 공시(최근 12개월) + 최근 보고서 주요계정으로 위험을 판정한다. DART 키 필요."""
    today = today or dt.date.today()
    flags = []
    lst = dart.fetch_disclosures(corp, (today - dt.timedelta(days=365)).strftime("%Y%m%d"), pblntf_ty="I", max_pages=5)
    for k, raw, date, no in from_disclosures(lst, today):
        flags.append({"type": k, "detail": raw, "date": date, "rcept_no": no})
    imp = None
    # 최근 보고서부터: 올해 3분기→반기→1분기→작년 사업보고서
    for year, reprt, label in ((today.year, "11014", "3분기"), (today.year, "11012", "반기"), (today.year, "11013", "1분기"),
                               (today.year - 1, "11011", "사업보고서")):
        d = dart.fetch_main_accounts(corp, year, reprt)
        r = from_accounts(d.get("list") or [])
        if r:
            ratio, cap, eq, basis = r
            imp = {"ratio": ratio, "capital": cap, "equity": eq, "basis": basis, "period": f"{year} {label}"}
            break
    if imp:
        if imp["equity"] <= 0 or imp["ratio"] >= 0.5:
            flags.append({"type": "자본잠식 50% 이상", "detail": f"{imp['period']}({imp['basis']}) 자본잠식률 {imp['ratio']:.0%}",
                          "date": None, "rcept_no": None})
        elif imp["ratio"] > 0:
            flags.append({"type": "부분 자본잠식", "detail": f"{imp['period']}({imp['basis']}) 자본잠식률 {imp['ratio']:.0%}",
                          "date": None, "rcept_no": None})
    # 재무 요건(직전 사업보고서: 매출액·자기자본·법차손 3년)
    ay = today.year - 1
    ann = dart.fetch_main_accounts(corp, ay, "11011")
    if not ann.get("list"):                    # 사업보고서 제출 전(1~3월)이면 그 전해
        ay -= 1
        ann = dart.fetch_main_accounts(corp, ay, "11011")
    for k, detail in from_annual(ann.get("list") or [], market, ay):
        flags.append({"type": k, "detail": detail, "date": None, "rcept_no": None})
    return {"checked": True, "level": level_of(flags), "flags": flags, "impairment": imp, "checked_at": today.isoformat(),
            "ver": RISK_VER, "vital": vitality(ann.get("list") or [], ay)}
