"""데이터 검증 모듈(지시서 8장, 10개 항목).

validate_accounts(): 원천 계정의 상태(VERIFIED/CONFLICT 등)를 정한다. 지표 계산보다 먼저 돈다.
run(): 10개 항목 검사 결과를 validation 테이블과 보고서(dict)로 남긴다.
"""
import statistics

from . import config, db

TOL = 0.005  # 0.5%


def _rel(a, b):
    if a is None or b is None:
        return None
    return abs(a - b) / max(abs(a), abs(b), 1e-9)


def validate_accounts(conn, code, P):
    """DART 원천 계정: 회계 등식(자산=부채+자본)이 맞고, 다른 출처와 어긋나지 않으면 VERIFIED.
    주가: 연말 거래일의 종가이면 VERIFIED. 역산 값은 항상 UNVERIFIED."""
    rows = conn.execute("SELECT * FROM facts WHERE stock_code=? AND is_current=1", (code,)).fetchall()
    by = {}
    for r in rows:
        by[(r["fiscal_year"], r["period"], r["metric"])] = r
    for r in rows:
        if r["status"] in ("STALE", "MISSING") or r["value"] is None:
            continue
        y, per, m = r["fiscal_year"], r["period"], r["metric"]
        if r["source"] == "DART" and m.startswith("acc_"):
            a, l, e = (by.get((y, per, k)) for k in ("acc_assets", "acc_liab", "acc_eq"))
            ident = None if not (a and l and e) else _rel(a["value"], l["value"] + e["value"])
            others = [o for o in db.observations(conn, code, y, m, per)
                      if o["source"] != "DART" and _rel(o["value"], r["value"]) > TOL
                      and abs(o["value"] - r["value"]) > 6e6]   # 억원 단위 반올림(±0.05억) 차이는 무시
            if others:
                db.set_status(conn, r["id"], "CONFLICT", f"{others[0]['source']} 값 {others[0]['value']:,.0f}와 불일치")
            elif ident is not None and ident > TOL:
                db.set_status(conn, r["id"], "CONFLICT", f"자산≠부채+자본(차이 {ident:.2%})")
            elif ident is not None and ident <= TOL and any(
                    o["source"] != "DART" for o in db.observations(conn, code, y, m, per)):
                db.set_status(conn, r["id"], "VERIFIED", "회계 등식 일치 · 다른 출처(WiseReport)와 일치")
            elif ident is None:
                db.set_status(conn, r["id"], "UNVERIFIED", (r["status_note"] or "") + " · 회계 등식 확인 불가")
            else:
                keep = "CORRECTED" if r["status"] == "CORRECTED" else "VERIFIED"
                db.set_status(conn, r["id"], keep, r["status_note"])
        elif r["source"] == "DART" and m.startswith(("shares_", "treasury_")):
            db.set_status(conn, r["id"], "VERIFIED", r["status_note"])
        elif m == "price_close" and per == "FY":
            ok = r["as_of"] and r["as_of"][5:] >= "12-20"
            db.set_status(conn, r["id"], "VERIFIED" if ok else "UNVERIFIED", r["status_note"])
    conn.commit()


_EXTRA_LABEL = {"acc_pretax": "법인세차감전순이익", "acc_tax": "법인세비용", "acc_dep": "감가상각비", "acc_amort": "무형자산상각비",
                "acc_rou_dep": "사용권자산상각비", "acc_da_total": "감가상각비·상각비 합계", "acc_capex_ppe": "유형자산 취득(설비투자)",
                "acc_capex_int": "무형자산 취득", "acc_int_paid": "이자 지급(영업활동)", "acc_int_paid_fin": "이자 지급(재무활동)",
                "acc_lease_face": "리스부채", "acc_lease_xbrl": "리스부채(주석)", "acc_hybrid": "신종자본증권",
                "acc_hybrid_dist": "신종자본증권 이익분배금", "acc_hybrid_paid": "신종자본증권 이자 지급", "acc_debt_cur": "유동 차입금·사채",
                "acc_stfin": "단기금융자산", "acc_cash_only": "현금성자산", "ebitda_wr": "EBITDA(WiseReport)"}


def metric_label(m):
    """내부 이름(acc_op 등) → 사람이 읽는 이름(영업이익). 계정은 config.ACCOUNTS, 지표는 config.METRIC_NAME"""
    import re as _re
    nm = config.ACCOUNTS.get(m) or config.METRIC_NAME.get(m) or _EXTRA_LABEL.get(m)
    return _re.sub(r"\((원|%|배|주)\)$", "", nm).strip() if nm else m


def run(conn, code, P):
    run_at = db.now()
    conn.execute("DELETE FROM validation WHERE stock_code=?", (code,))   # 최신 검사 결과만 유지
    fm = db.fact_map(conn, code)
    out = []

    def add(no, name, y, metric, level, msg):
        out.append({"check_no": no, "check": name, "year": y, "metric": metric, "level": level, "message": msg})
        conn.execute("INSERT INTO validation (stock_code,run_at,check_no,check_name,fiscal_year,metric,level,message) "
                     "VALUES (?,?,?,?,?,?,?,?)", (code, run_at, no, name, y, metric, level, msg))

    def v(y, k):
        r = fm.get((y, k))
        return None if r is None else r["value"]

    past = P["past"]
    # 1 영업이익률 재계산
    for y in past:
        rev, op, om = v(y, "acc_revenue"), v(y, "acc_op"), v(y, "op_margin")
        if None in (rev, op, om):
            add(1, "영업이익률 재계산", y, "op_margin", "MISSING", "입력값 없음")
        elif abs(op / rev * 100 - om) > 0.01:
            add(1, "영업이익률 재계산", y, "op_margin", "ERROR", f"저장값 {om:.2f}% vs 재계산 {op / rev * 100:.2f}%")
    # 2 EPS와 순이익
    from . import pipeline as _pl
    conflict = _pl.sign_conflicts(fm, past)
    for y, msg in conflict.items():
        add(2, "EPS-순이익 관계", y, "eps", "WARN", msg)
    fac = _pl.share_factors(conn, code, fm)
    _pl.ensure_capital(conn)
    real_issues = [f"{r['ev_date']} {r['kind']}" for r in conn.execute(
        "SELECT ev_date, kind FROM capital_events WHERE stock_code=? AND qty>0 ORDER BY ev_date", (code,))
        if not _pl.ADJ_KIND.search(r["kind"] or "") and not _pl.NO_ADJ_KIND.search(r["kind"] or "")]
    # 2026-12-07 v4.2 A2: 보통주 EPS의 분자 = 지배순이익 − 신종자본증권 이익분배금(자본변동표). 빼지 않으면 신종자본증권이 큰 회사는
    # 주식 수가 부풀려 보여 오탐(코오롱인더 2025: 383억 ÷ 225원 = 1.7억 주). 자본변동표 값이 없으면 수동 입력표(잔액 × 표면금리)로 대신함
    hyb, hyb_src = {}, {}
    man = db.hybrid_list(conn, code)
    for y in past:
        a = v(y, "acc_hybrid_dist")
        if a:
            hyb[y], hyb_src[y] = a, "자본변동표"
        elif man:
            m = sum(r["balance_eok"] * r["coupon_pct"] / 100 * 1e8 for r in man
                    if r["coupon_pct"] is not None and r["balance_eok"] is not None and (r["issue_date"] or "0000")[:4] <= str(y))
            if m:
                hyb[y], hyb_src[y] = m, "수동 입력표(잔액×표면금리)"
    implied = {y: (v(y, "acc_ni_owner") - hyb.get(y, 0)) / v(y, "acc_eps_basic") for y in past
               if v(y, "acc_ni_owner") is not None and v(y, "acc_eps_basic") and y not in conflict}

    def causes(y):
        """경고 문구의 원인 후보(앱이 아는 사실을 붙임)"""
        c = []
        ev = [e for e in real_issues if e[:4] in (str(y), str(y + 1))]
        c.append("주식 수 변동(합병·증자·전환)" + (f": {'; '.join(ev[:2])}" if ev else ""))
        if hyb.get(y):
            c.append(f"신종자본증권 배당 — {hyb[y] / 1e8:,.1f}억을 이미 뺐음({hyb_src[y]})")
        elif v(y, "acc_hybrid"):
            c.append(f"신종자본증권 배당 — 잔액 {v(y, 'acc_hybrid') / 1e8:,.0f}억이 있는데 이익분배금을 못 읽음(빼지 못함)")
        else:
            c.append("신종자본증권 배당(앱 자료에는 없음)")
        c.append("우선주" + (f" {v(y, 'shares_pref'):,.0f}주(우선주 몫 배당 차이)" if v(y, "shares_pref") else "(앱 자료에는 없음)"))
        c.append("일회성 손익·중단영업")
        return "원인 후보: " + " / ".join(c)
    for y, (f, _w) in fac.items():          # 무상증자·분할 전 해: 옛 주식 수 기준 EPS면 지금 주식 수 기준으로 바꿔 비교(주식 수 경고가 증자 탓이면 안 뜨게)
        if y in implied and _pl.eps_needs_adjust(v(y, "acc_ni_owner"), v(y, "acc_eps_basic"), _pl.shares_for_bps(fm, y), f):
            implied[y] = implied[y] / f
    for y, imp in implied.items():
        sh = None
        if v(y, "shares_common"):
            sh = v(y, "shares_common") + (v(y, "shares_pref") or 0) - (v(y, "treasury_common") or 0) - (v(y, "treasury_pref") or 0)
        if sh and y in fac:
            sh = sh / fac[y][0]           # 무상증자·분할 보정 연도: 지금 주식 수 기준끼리 비교
        if sh:
            d = _rel(imp, sh)
            if d > 0.03:
                lab = "(순이익−신종자본증권 배당)/EPS" if hyb.get(y) else "순이익/EPS"
                add(2, "EPS-순이익 관계", y, "eps", "WARN", f"{lab}={imp:,.0f}주, 유통주식수 {sh:,.0f}주(차이 {d:.1%}) · {causes(y)}")
    try:                                     # A9(2026-12-09): 사업보고서 XBRL 주석의 가중평균 주식 수가 있으면 그 값과 비교(기간 중앙값은 없을 때만)
        from .value5 import notes_by_year
        wavg = {y: r["wavg"] for y, r in notes_by_year(code).items() if r.get("wavg")}
    except Exception:          # noqa: BLE001
        wavg = {}
    for y, imp in implied.items():
        if y not in wavg:
            continue
        w = wavg[y] / (fac[y][0] if y in fac else 1.0)
        d = _rel(imp, w)
        lab = "(순이익−신종자본증권 배당)/EPS" if hyb.get(y) else "순이익/EPS"
        if d > 0.03 and abs(v(y, "acc_eps_basic")) >= 300:
            add(2, "EPS-순이익 관계", y, "eps", "WARN", f"{lab}={imp:,.0f}주, 공시 가중평균 주식 수 {w:,.0f}주(사업보고서 XBRL 주석)와 {d:.1%} 차이 · {causes(y)}")
        else:
            add(2, "EPS-순이익 관계", y, "eps", "INFO", f"{lab}={imp:,.0f}주 ≈ 공시 가중평균 주식 수 {w:,.0f}주(차이 {d:.1%}, 사업보고서 XBRL 주석)")
    if implied:
        med = statistics.median(implied.values())
        for y, imp in implied.items():
            if y in wavg:                    # 공시 값과 이미 비교함
                continue
            d = _rel(imp, med)
            if d > 0.03 and abs(v(y, "acc_eps_basic")) >= 300:   # EPS가 작으면 반올림 오차가 커서 제외
                later = [e for e in real_issues if int(e[:4]) > y]
                if later:                     # 그 뒤 유상증자·전환 등 실제 주식 증가가 있었음 → 자료 오류가 아님(2026-11-28)
                    add(2, "EPS-순이익 관계", y, "eps", "INFO",
                        f"순이익/EPS={imp:,.0f}주(무상증자·분할 보정 뒤), 기간 중앙값 {med:,.0f}주와 {d:.1%} 차이 — 그 뒤 실제 주식 증가"
                        f"({'; '.join(later[:2])})로 생긴 차이라 정상")
                else:
                    add(2, "EPS-순이익 관계", y, "eps", "WARN",
                        f"{'(순이익−신종자본증권 배당)/EPS' if hyb.get(y) else '순이익/EPS'}={imp:,.0f}주, 기간 중앙값 {med:,.0f}주와 {d:.1%} 차이 · {causes(y)}")
    if not any(v(y, "shares_common") for y in past):
        add(2, "EPS-순이익 관계", None, "eps", "INFO", "공식 주식 수 미확보 → DART 주식총수 현황 수집 후 정밀 대조")
    # 3 BPS
    for y in past:
        r = fm.get((y, "bps"))
        if r is None or r["value"] is None:
            add(3, "BPS-자본·주식수", y, "bps", "MISSING", "계산 불가")
        elif "역산" in (r["status_note"] or ""):
            add(3, "BPS-자본·주식수", y, "bps", "WARN", "공식 주식 수 없이 역산 주식수 사용")
    # 4 ROE 기준
    for y in past:
        r = fm.get((y, "roe"))
        if r is None or r["value"] is None:
            add(4, "ROE 산출 기준", y, "roe", "MISSING", "계산 불가")
        elif "평균 아님" in (r["status_note"] or ""):
            add(4, "ROE 산출 기준", y, "roe", "WARN", "전년 자본 없음 → 기말 자본 사용")
    add(4, "ROE 산출 기준", None, "roe", "INFO", "지배주주 순이익 / (전년말+당년말 지배주주 자본)/2. DART 공시 ROE와 정의가 다를 수 있음")
    # 5 부채비율
    for y in past:
        l, e, dr = v(y, "acc_liab"), v(y, "acc_eq"), v(y, "debt_ratio")
        if None in (l, e, dr):
            add(5, "부채비율 재계산", y, "debt_ratio", "MISSING", "입력값 없음")
        elif abs(l / e * 100 - dr) > 0.01:
            add(5, "부채비율 재계산", y, "debt_ratio", "ERROR", "저장값과 재계산 불일치")
    # 6 시가총액
    for y in past:
        r = fm.get((y, "market_cap"))
        if r is None or r["value"] is None:
            add(6, "시가총액=주가×주식수", y, "market_cap", "MISSING", "주가 또는 주식 수 없음")
        elif "역산" in (r["status_note"] or ""):
            add(6, "시가총액=주가×주식수", y, "market_cap", "WARN", "공식 주식 수 없이 역산 주식수 사용(주의)")
    r = db.current_fact(conn, code, P["current"], "market_cap", "ASOF")    # 지금 시가총액(v4.2 A1): 대체 경로면 경고
    if r is not None and r["value"] is not None and "주의" in (r["status_note"] or ""):
        add(6, "시가총액=주가×주식수", P["current"], "market_cap", "WARN", "지금 시가총액: " + (r["status_note"] or "")[:200])
    # 7 정정 공시
    for d in conn.execute("SELECT * FROM disclosures WHERE stock_code=? AND is_correction=1", (code,)):
        add(7, "정정 공시", d["report_year"], None, "WARN", f"{d['report_nm']} ({d['rcept_no']})")
    for r in conn.execute("SELECT * FROM facts WHERE stock_code=? AND is_current=1 AND status IN ('STALE','CORRECTED')", (code,)):
        add(7, "정정 공시", r["fiscal_year"], r["metric"], "WARN", f"{r['status']}: {r['status_note']}")
    if not conn.execute("SELECT 1 FROM fetch_log WHERE source='dart_disclosures' AND stock_code=? AND ok=1", (code,)).fetchone():
        add(7, "정정 공시", None, None, "INFO", "DART 공시 목록을 아직 점검하지 못함(API 키 필요) — 정정 여부 미확인")
    # 8 실적·추정 혼합
    for r in conn.execute("SELECT * FROM facts WHERE stock_code=? AND is_current=1 AND data_type='ESTIMATE' AND fiscal_year<?",
                          (code, P["current"])):
        add(8, "실적·추정 혼합", r["fiscal_year"], r["metric"], "ERROR", "과거 연도에 추정치가 저장됨")
    for r in conn.execute("SELECT * FROM facts WHERE stock_code=? AND is_current=1 AND data_type IN ('ACTUAL','PARTIAL') "
                          "AND fiscal_year>?", (code, P["current"])):
        add(8, "실적·추정 혼합", r["fiscal_year"], r["metric"], "ERROR", "미래 연도에 실적이 저장됨")
    # 9 급등락
    lim = {"revenue": 0.5, "bps": 0.5, "market_cap": 1.0, "eps": 1.0}
    for m, L in lim.items():
        for y in past[1:]:
            a, b = v(y - 1, m), v(y, m)
            if a and b is not None and a > 0 and abs(b / a - 1) > L:
                add(9, "전년 대비 급등락", y, m, "WARN", f"{config.METRIC_NAME[m]} {a:,.1f} → {b:,.1f} ({b / a - 1:+.0%})")
            elif a and b is not None and (a > 0) != (b > 0):
                add(9, "전년 대비 급등락", y, m, "WARN", f"{config.METRIC_NAME[m]} 부호 전환 {a:,.1f} → {b:,.1f}")
    for m in ("op_margin", "roe"):
        for y in past[1:]:
            a, b = v(y - 1, m), v(y, m)
            if a is not None and b is not None and abs(b - a) > 10:
                add(9, "전년 대비 급등락", y, m, "WARN", f"{config.METRIC_NAME[m]} {a:.1f}% → {b:.1f}% ({b - a:+.1f}%p)")
    # 10 출처·보고서 간 불일치
    for r in conn.execute("SELECT fiscal_year, period, metric, COUNT(DISTINCT source_ref) n, MIN(value) mn, MAX(value) mx "
                          "FROM observations WHERE stock_code=? GROUP BY fiscal_year, period, metric HAVING n>1", (code,)):
        d = _rel(r["mn"], r["mx"])
        if d and d > TOL:
            add(10, "출처 간 불일치", r["fiscal_year"], r["metric"], "WARN",
                f"{metric_label(r['metric'])}" + (f" {r['period']}" if r["period"] != "FY" else "") +
                (f" 보고서·출처별 값 {r['mn'] / 1e8:,.0f}억 ~ {r['mx'] / 1e8:,.0f}억" if r["metric"].startswith("acc_") and max(abs(r["mn"]), abs(r["mx"])) >= 1e8
                 else f" 보고서·출처별 값 {r['mn']:,.0f} ~ {r['mx']:,.0f}") + f" (차이 {d:.1%}, 후속 보고서 재작성 가능)")
    # 13 ROE·ROA를 FnGuide Financial Highlight 실적 값과 맞춰 보기(같은 정의 — 평균 자산·평균 지배자본). 2026-11-25
    for r in conn.execute("SELECT fiscal_year, metric, value FROM observations WHERE stock_code=? AND source='FnGuide' "
                          "AND metric IN ('roa_fnguide','roe_fg_fnguide') AND period='FY'", (code,)):
        m = "roa" if r["metric"] == "roa_fnguide" else "roe"
        mine = v(r["fiscal_year"], m)
        if mine is None or r["value"] is None:
            continue
        gap = abs(mine - r["value"])
        if gap > 0.3:            # 검사 표에는 문제만 남김(맞으면 기록 없음)
            add(13, "ROE·ROA FnGuide 대조", r["fiscal_year"], m, "WARN",
                f"{config.METRIC_NAME[m]} 앱 계산 {mine:.2f}% · FnGuide {r['value']:.2f}% (차이 {gap:.2f}%p — 연결/별도·자본 정의 차이 확인)")
    # 14 사업부 비중 급변(2026-12-07 v4.2 A9): 0%가 되거나 10%p 넘게 바뀌면 재분류 가능성(사업 정리로 오독하지 않게)
    try:
        from . import factsheet
        for msg in factsheet.segment_jumps(conn, code):
            add(14, "사업부 비중 급변", None, None, "WARN", msg)
    except Exception:          # noqa: BLE001 — 보조 점검이라 실패해도 다른 검증은 유지
        pass
    conn.commit()
    summary = {}
    for o in out:
        summary[o["level"]] = summary.get(o["level"], 0) + 1
    return {"run_at": run_at, "summary": summary, "items": out}
