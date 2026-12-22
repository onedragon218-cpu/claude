"""조사 요청 v4.2 기준 자료(2026-12-07 사용자 승인 1단계) — 요청문의 '기준 고정'·'판정 기준'에 들어갈 숫자를 한곳에서 계산한다.

- A1 주식 수 표: DART 주식의 총수 현황(가장 최근 분기말 → 연말). 지금 시가총액 = 보통주 종가 × 보통주 발행주식(자사주 포함, 우선주 제외)
- A2 신종자본증권: 잔액(재무상태표)·이익분배금(자본변동표 결의액, 현금흐름표 지급액) + 발행 공시 자동 읽기(collectors.dart_hybrid, 재무상태표 잔액과 대조)
  + 자동 값이 틀릴 때만 쓰는 수동 입력표(db.hybrid_manual). 연 배당 우선순위: 수동 > 자동(대조 일치) > 자본변동표 실제
- A5 순차입금 A/B/C: A = 차입금·사채(리스 제외) − 현금성자산 / B = A − 단기금융자산 / C = 앱 값(리스 포함, 화면 G·O와 같은 식)
- A7 1년 내 만기 비중 = 유동 차입금·사채 ÷ 차입금·사채(리스 제외)
- A9 사업부 비중 급변(0%가 되거나 10%p 넘게 바뀜) → '재분류 가능성 — 원문 확인 필요'
- A10 판정 기준 4줄: 4분기 필요 영업이익 · 유동성 비율 · 조정 적정가 · 컨센서스 3개월 변화
원칙: 앱 DB 값만 쓰고, 없으면 '[미수집]' 또는 '[수동 입력]'으로 표시(추정하지 않음). DB를 바꾸지 않음(읽기만).
리서치 참고자료이며 투자자문이 아님
"""
from . import db

MISSING, MANUAL = "[미수집]", "[수동 입력]"
PER_KO = {"Q1": "1분기", "H1": "반기", "Q3": "3분기", "FY": "연간"}
SEG_JUMP = 10.0          # A9: 사업부 비중이 이 %p 넘게 바뀌면 경고


def _n(v, d=0, unit=""):
    return "–" if v is None else f"{v:,.{d}f}{unit}"


def _e(v):
    return None if v is None else v / 1e8


def _latest_close(asof, today, now=None):
    """장 마감(15:40) 전 평일이면 직전 평일 종가가 가장 최근 종가 → 날짜가 달라도 경고하지 않음(2026-12-22).
    공휴일은 모르므로 직전 '평일'만 인정(공휴일이 끼면 경고가 그대로 남음 — 보수적으로)"""
    import datetime as _d
    now = now or _d.datetime.now()
    if not asof or now.date() != today or today.weekday() >= 5 or now.strftime("%H:%M") >= "15:40":
        return False
    prev = today - _d.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= _d.timedelta(days=1)
    return asof == prev.isoformat()


class Ctx:
    """한 회사의 기준 자료. goodco.Data를 그대로 씀(같은 값·같은 식)"""

    def __init__(self, conn, code, P, today=None):
        from . import goodco
        import datetime as _d
        self.conn, self.code, self.P, self.cy = conn, code, P, P["current"]
        self.today = today or _d.date.today()
        self.D = goodco.Data(conn, code, P)
        try:
            from .value5 import notes_by_year
            self.xn = notes_by_year(code)
        except Exception:      # noqa: BLE001
            self.xn = {}
        per = self.D.latest_interim()
        if per and self.D.v(self.cy, "acc_debt", per) is not None:
            self.pt = (self.cy, per)
        else:
            ly = next((y for y in reversed(self.D.years) if self.D.v(y, "acc_debt") is not None), None)
            self.pt = (ly, "FY") if ly else (None, None)

    def v(self, y, k, per="FY"):
        return self.D.v(y, k, per)

    def pt_label(self, pt=None):
        y, per = pt or self.pt
        if y is None:
            return "자료 없음"
        return f"{y}년말" if per == "FY" else f"{y} { {'Q1': '1분기', 'H1': '반기', 'Q3': '3분기'}[per]}말"


# ---------------------------------------------------------------- A1 주식 수
def shares(c):
    from . import pipeline
    q = pipeline.current_shares(c.conn, c.code, c.P)
    price = c.v(c.cy, "price_close", "ASOF")
    pr = db.current_fact(c.conn, c.code, c.cy, "price_close", "ASOF")
    mc = db.current_fact(c.conn, c.code, c.cy, "market_cap", "ASOF")
    out = dict(q, price=price, price_asof=(str(pr["as_of"] or "")[:10] if pr else None),
               mcap_app=mc["value"] if mc else None, mcap_note=mc["status_note"] if mc else None)
    cm, pf, tc, tp = q["common"], q["pref"] or 0, q["treasury_common"] or 0, q["treasury_pref"] or 0
    out["float_common"] = cm - tc if cm else None
    out["float_all"] = cm + pf - tc - tp if cm else None          # EPS·BPS·적정가에 쓰는 주식 수(앱 BPS와 같은 정의)
    out["mcap_issued"] = price * cm / 1e8 if price and cm else None
    out["mcap_float"] = price * (cm - tc) / 1e8 if price and cm else None
    # 지난 연말과 비교(합병·증자·소각)
    ly = max([y for y in c.P["past"] if c.v(y, "shares_common")] or [None], key=lambda x: x or 0)
    out["fy_year"], out["fy_common"] = ly, (c.v(ly, "shares_common") if ly else None)
    ev = []
    if ly:
        try:
            from . import pipeline as _pl
            _pl.ensure_capital(c.conn)
            ev = [f"{r['ev_date']} {r['kind']} {r['qty']:,.0f}주" for r in c.conn.execute(
                "SELECT ev_date, kind, qty FROM capital_events WHERE stock_code=? AND ev_date>? ORDER BY ev_date", (c.code, f"{ly}-12-31"))
                if r["qty"]]
        except Exception:      # noqa: BLE001
            ev = []
    out["events_since_fy"] = ev
    # A4: 주가가 장중 값인지(받은 시각이 그날 15:40 전) · 오늘과 날짜가 다른지
    today = c.today.isoformat()
    out["price_kind"], out["price_warn"] = "종가", None
    if pr and out["price_asof"]:
        got = str(pr["created_at"] or "")
        if got[:10] == out["price_asof"] and len(got) >= 16 and "09:00" <= got[11:16] < "15:40":     # 장 중(PC 시각 기준)에 받은 값
            out["price_kind"] = f"장중 값({got[11:16]}에 받음 — 종가 아님)"
        if out["price_asof"] != today and not _latest_close(out["price_asof"], c.today):
            out["price_warn"] = (f"[경고] 주가 기준일 {out['price_asof']} — 오늘({today})과 다름"
                                 "(휴장일이 아니면 [갱신]으로 다시 받을 것 · 계산은 이 값으로 통일)")
    # A1: 주식 수 기준일 뒤 주식분할·병합·소각 공시(원문에서 읽은 비율·수량)를 반영한 값 — 계산값
    out["adj"], out["float_all_fix"] = None, None
    try:
        from .collectors import dart_shares
        evs = db.shev_list(c.conn, c.code)
        for e in evs:                       # 신탁 취득상황보고서: 일별 취득 줄은 보관 원문에서(DB에는 요약만)
            if e["kind"] == "trust":
                try:
                    e["daily"] = dart_shares.trust_detail(dart_shares.load(c.code, e["rcept_no"], allow_fetch=False))["daily"]
                except Exception:          # noqa: BLE001
                    e["daily"] = []
        out["share_events"] = evs
        a = dart_shares.adjust({"common": cm, "treasury_common": tc}, evs, q["as_of"] or (f"{q['year']}-12-31" if q["year"] else ""), today) \
            if cm else None
    except Exception:          # noqa: BLE001
        out["share_events"], a = [], None
    if a:
        out["adj"] = a
        if a["steps"]:
            out["float_all_fix"] = a["common"] + pf - a["treasury_common"] - tp
    return out


def explain_change(s):
    """연말 → 최근 보고서 보통주 변동을 분할·소각 공시(원문 값)로 설명할 수 있나. 반환: dict(ok, text, left) 또는 None(관련 공시 없음)"""
    fy, cur = s.get("fy_common"), s.get("common")
    if not fy or not cur or not s.get("fy_year"):
        return None
    start, end = f"{s['fy_year']}-12-31", (s.get("as_of") or "")[:10]
    evs = [e for e in s.get("share_events") or [] if e.get("eff_date") and start < e["eff_date"] <= end]
    if not evs:
        return None
    x, parts = float(fy), []
    for e in sorted(evs, key=lambda e: e["eff_date"]):
        if e["kind"] == "cancel" and e["qty"]:
            x -= e["qty"]; parts.append(f"{e['eff_date']} 소각 {e['qty']:,.0f}주")
        elif e["kind"] in ("split", "merge") and e["ratio"]:
            x *= e["ratio"]; parts.append(f"{e['eff_date']} {'분할' if e['ratio'] >= 1 else '병합'} ×{e['ratio']:g}")
    if not parts:
        return None
    n = sum(1 for p in parts if "소각" in p)
    txt = (f"소각 {n}건 — " if n == len(parts) else "") + " · ".join(parts)
    return {"ok": abs(x - cur) < 1, "text": txt, "left": cur - x}


def shares_lines(s, short=False):
    """short=True(v4.3 C1): 주가를 다시 적지 않음(머리말 1절 주가 하나만)"""
    if not s["common"]:
        return [f"- 주식 수: {MISSING} (DART 주식의 총수 현황을 받지 못함 — 시가총액은 역산 주식수로 계산돼 틀릴 수 있음)"]
    L = ["| 구분 | 보통주 | 우선주 | 기준 |", "|---|---|---|---|",
         f"| 발행주식 | {_n(s['common'])} | {_n(s['pref'] or 0)} | {s['label']} · DART 주식의 총수 현황(접수번호 {s['rcept_no'] or '–'}) |",
         f"| 자사주 | {_n(s['treasury_common'] or 0)} | {_n(s['treasury_pref'] or 0)} | 같은 보고서 |",
         f"| 유통(발행 − 자사주) | {_n(s['float_common'])} | {_n((s['pref'] or 0) - (s['treasury_pref'] or 0))} | 계산 |"]
    px_txt = "머리말 1절 주가" if short else f"보통주 주가 {_n(s['price'])}원({s['price_asof'] or '–'} {s.get('price_kind') or '종가'})"
    L.append(f"- **시가총액 기준**: {px_txt} × 보통주 **발행**주식 {_n(s['common'])}주"
             f"(자사주 포함·우선주 제외, 거래소 기준) = {_n(s['mcap_issued'])}억원 · 앱 저장값 {_n(s['mcap_app'])}억원"
             + (f" · 유통 보통주 기준이면 {_n(s['mcap_float'])}억원" if s['treasury_common'] else ""))
    if s["pref"]:
        L.append(f"- 우선주 시가총액: {MISSING}(앱이 우선주 주가를 받지 않음) — 우선주 {_n(s['pref'])}주")
    L.append(f"- EPS·BPS·적정가에 쓰는 주식 수: 유통 보통주 + 유통 우선주 = **{_n(s['float_all'])}주**(앱 BPS와 같은 정의). "
             "회사 공시 EPS는 가중평균 보통주 기준이라 기간 중 주식 수가 바뀐 해는 다를 수 있음")
    a = s.get("adj")
    if a:
        if a["steps"]:
            L.append(f"- **[경고] 주식 수 기준일({s['label']}) 뒤 주식 수가 바뀜** — 공시 원문으로 다시 계산(계산값): "
                     + " → ".join(a["steps"])
                     + f" → **유통 {_n(s['float_all_fix'])}주**(위 표 {_n(s['float_all'])}주는 바뀌기 전 값). 주가는 바뀐 뒤 기준이라 계산은 바뀐 뒤 값으로 할 것")
        for x in a["pending"] + a["unknown"]:
            L.append(f"- [경고] {x}")
    if s["period"] == "FY":
        L.append(f"- 주의: 올해 분기말 주식 수를 아직 못 받아 {s['label']} 주식 수를 씀 — 그 뒤 합병·증자·소각이 있었으면 어긋남")
    elif s["fy_common"] and abs(s["common"] - s["fy_common"]) >= 1:
        head = f"- {s['fy_year']}년말 보통주 {_n(s['fy_common'])}주 → {s['label']} {_n(s['common'])}주({s['common'] - s['fy_common']:+,.0f}주)"
        ex = explain_change(s)
        if ex and ex["ok"]:
            L.append(head + f" · **설명됨**({ex['text']} — 공시 원문으로 계산한 값과 일치)")
        else:
            L.append(head + (f" · 공시로 설명되는 변동: {ex['text']} → 남은 차이 {ex['left']:+,.0f}주 — 원인 공시(합병·증자·전환·소각)를 확인할 것" if ex else
                             (f" · 앱이 아는 주식 변동: {'; '.join(s['events_since_fy'][:4])}" if s["events_since_fy"] else " · 원인 공시(합병·증자·전환·소각)를 확인할 것")))
    return L


# ---------------------------------------------------------------- A2·A6 신종자본증권
def hybrid(c):
    y, per = c.pt
    bal = c.v(y, "acc_hybrid", per) if y else None
    act = {yy: c.v(yy, "acc_hybrid_dist") for yy in c.P["past"] if c.v(yy, "acc_hybrid_dist") is not None}
    paid = {yy: c.v(yy, "acc_hybrid_paid") for yy in c.P["past"] if c.v(yy, "acc_hybrid_paid") is not None}
    man = db.hybrid_list(c.conn, c.code)
    man_full = bool(man) and all(r["coupon_pct"] is not None and r["balance_eok"] is not None for r in man)
    man_annual = sum(r["balance_eok"] * r["coupon_pct"] / 100 for r in man if r["coupon_pct"] is not None and r["balance_eok"] is not None) if man else None
    last_act_y = max(act) if act else None
    auto, auto_bad = None, []
    try:
        import datetime as _dt
        from .collectors import dart_hybrid
        from .pipeline import _period_end
        iss, auto_bad = db.hyiss_latest(c.conn, c.code)
        if iss:
            auto = dart_hybrid.outstanding(iss, _e(bal), _period_end(y, per) if y else None, _dt.date.today().isoformat())
    except Exception:      # noqa: BLE001 — 자동 자료가 없거나 깨져도 기존 값으로
        auto = None
    if man_full:
        annual, src = man_annual, "수동 입력표(잔액 × 표면금리 합) — 사람이 고친 값이 자동 값보다 앞섬"
    elif auto and auto["annual"] is not None:
        annual, src = auto["annual"], "DART 발행 공시 자동 읽기(남은 회차 권면 × 표면이자율 합, 재무상태표 잔액과 대조 일치)"
    elif last_act_y is not None and act[last_act_y]:
        annual, src = act[last_act_y] / 1e8, f"{last_act_y}년 자본변동표 실제 이익분배금(DART)"
    else:
        annual, src = None, None
    return {"balance": _e(bal), "balance_when": c.pt_label(), "actual": {k: v / 1e8 for k, v in act.items()},
            "paid": {k: v / 1e8 for k, v in paid.items()}, "manual": man, "manual_full": man_full, "manual_annual": man_annual,
            "annual": annual, "annual_src": src, "auto": auto, "auto_bad": auto_bad,
            "has": bool((bal or 0) > 0 or any(act.values()) or man or (auto and auto["face_sum"]))}


def hybrid_lines(h, conn=None, code=None):
    if not h["has"]:
        return ["- 신종자본증권: 앱 자료에는 없음(재무상태표에 '신종자본증권' 줄 없음 · 수동 입력 없음)"]
    L = [f"- 잔액(지배기업 자본으로 분류): {_n(h['balance'])}억원({h['balance_when']}, 재무상태표)",
         "- 연도별 이익분배금(자본변동표 결의액 → EPS 계산에서 빼는 금액 · 현금흐름표 지급액): "
         + (", ".join(f"{y} {_n(v, 1)}억" + (f"(지급 {_n(h['paid'].get(y), 1)}억)" if h['paid'].get(y) is not None else "")
                      for y, v in sorted(h["actual"].items())) or MISSING)]
    a = h.get("auto")
    if a and a["rows"]:
        L += ["", "**발행 공시에서 자동으로 읽은 회차(DART 주요사항보고서 '자본으로인정되는채무증권발행결정')**", "",
              "| 회차 | 납입일 | 권면(억) | 표면금리 | 연 배당(억) | 스텝업(이자율조정일1) | 콜 시점 | 만기 | 상태 | 접수번호 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
        for r in a["rows"]:
            st = r["status"] + (" · 스텝업 지남" if r.get("stepped") else "")
            L.append(f"| 제{r['round']}회 | {r.get('pay_date') or MISSING} | {_n(r['face_won'] / 1e8)} | "
                     f"{_n(r['coupon'], 3, '%') if r.get('coupon') is not None else MISSING} | {_n(r.get('annual_eok'), 1)} | "
                     f"{r.get('stepup') or MISSING} | {r.get('call_date') or MISSING} | {r.get('maturity') or MISSING} | {st} | {r['rcept_no']} |")
        for r in a["rows"]:
            if r.get("why"):
                L.append(f"  - 제{r['round']}회 {r['status']}: {r['why']}")
        if a["note"]:
            L.append(f"- 잔액 대조: {a['note']}")
        L.append(f"- 자동 연 배당: {a['annual_note']}")
        miss = [f"제{r['round']}회 {', '.join(r['missing'])}" for r in a["rows"] if r.get("missing")]
        if miss:
            L.append(f"- 원문에서 못 읽은 칸: {'; '.join(miss)} → {MISSING}(추정하지 않음)")
    for r in h.get("auto_bad") or []:
        L.append(f"- 읽지 못한 발행 공시: {str(r['rcept_dt'] or '')[:8]} {r['report_nm']} ({r['rcept_no']}) — {r['error'] or '회차를 못 읽음'}")
    if h["manual"]:
        L += ["", "| 발행일 | 잔액(억) | 표면금리 | 연 배당(억, 잔액×금리) | 스텝업 시점 | 콜 날짜 | 출처 접수번호 |", "|---|---|---|---|---|---|---|"]
        for r in h["manual"]:
            ann = r["balance_eok"] * r["coupon_pct"] / 100 if r["coupon_pct"] is not None and r["balance_eok"] is not None else None
            L.append(f"| {r['issue_date'] or MANUAL} | {_n(r['balance_eok'])} | {_n(r['coupon_pct'], 3, '%') if r['coupon_pct'] is not None else MANUAL} | "
                     f"{_n(ann, 1) if ann is not None else '–'} | {r['stepup_date'] or MANUAL} | {r['call_date'] or MANUAL} | {r['rcept_no'] or MANUAL} |")
        L.append(f"| 합계 | {_n(sum(r['balance_eok'] or 0 for r in h['manual']))} | | {_n(h['manual_annual'], 1)} | | | (사람이 공시를 보고 적은 값) |")
        if h["balance"] is not None and abs(sum(r['balance_eok'] or 0 for r in h['manual']) - h["balance"]) > max(1, 0.02 * h["balance"]):
            L.append(f"- 주의: 수동 입력 잔액 합 {_n(sum(r['balance_eok'] or 0 for r in h['manual']))}억 ≠ 재무상태표 {_n(h['balance'])}억"
                     "(발행비용 차감·상환·추가 발행 확인)")
    elif not (a and a["rows"]):
        L.append(f"- 건별 발행일·표면금리·스텝업·콜 날짜: {MISSING} (발행 공시를 아직 못 받음 — [갱신]하면 DART에서 자동으로 읽음)")
    if conn is not None:
        import re
        rx = re.compile(r"자본으로인정되는채무증권|신종자본|영구채|조건부자본증권")
        hits = [r for r in conn.execute("SELECT rcept_dt d, report_nm t, rcept_no n FROM disclosures WHERE stock_code=? UNION "
                                        "SELECT rcept_dt d, title t, rcept_no n FROM events WHERE stock_code=? ORDER BY d DESC", (code, code))
                if rx.search(re.sub(r"\s", "", r["t"] or ""))]
        if hits:
            L.append("- 관련 공시(앱이 받은 목록): " + "; ".join(f"{str(r['d'])[:8]} {r['t']} ({r['n']})" for r in hits[:5]))
    L.append(f"- 요청문 계산에 쓰는 연 배당: {_n(h['annual'], 1)}억원 · 근거 {h['annual_src'] or MISSING}")
    return L


# ---------------------------------------------------------------- A5·A7 순차입금·만기
def net_debt(c, pt=None):
    from . import standards
    y, per = pt or c.pt
    if y is None:
        return None
    g = lambda k: c.v(y, k, per)
    debt, lease_face, cash_only, stfin = g("acc_debt"), g("acc_lease_face") or 0, g("acc_cash_only"), g("acc_stfin")
    if debt is None:
        return None
    notes = c.xn.get(y if per == "FY" else c.cy - 1)
    app = standards.net_debt(lambda yy, k, pp="FY": c.v(yy, k, pp), y, per, notes)
    lease = app["lease"] or 0
    lease_found = app["lease"] is not None or bool(g("acc_lease_face"))
    dx = debt - lease_face
    A = dx - (cash_only or 0) if cash_only is not None else None
    B = A - stfin if A is not None and stfin is not None else None
    C = app["nd"]
    return {"when": c.pt_label((y, per)), "y": y, "per": per, "debt_ex_lease": _e(dx), "lease": _e(lease), "lease_face": _e(lease_face),
            "cash_only": _e(cash_only), "stfin": _e(stfin), "A": _e(A), "B": _e(B), "C": _e(C), "app_cash": _e(app["cash"]),
            "app_debt": _e(app["debt"]), "debt_cur": _e(g("acc_debt_cur")), "lease_found": lease_found,
            "acc_cash": _e(g("acc_cash")), "stfin_added": _e(app.get("stfin_added") or 0)}


def nd_lines(c):
    nd = net_debt(c)
    if nd is None:
        return [f"- 순차입금: {MISSING}(차입금 자료 없음)"]
    L = [f"- 기준 시점 {nd['when']} 연결 재무상태표 · 차입금·사채(리스 제외) {_n(nd['debt_ex_lease'])}억 · 현금성자산 {_n(nd['cash_only'])}억 · "
         f"단기금융자산 {_n(nd['stfin']) if nd['stfin'] is not None else MISSING}억 · 리스부채 "
         + (f"{_n(nd['lease'])}억" if nd["lease_found"] else f"{MISSING}(재무상태표·주석에서 리스부채 줄을 못 찾음 — 0으로 계산)"),
         f"- **A**(차입금·사채 − 현금성자산) = {_n(nd['debt_ex_lease'])} − {_n(nd['cash_only'])} = **{_n(nd['A'])}억**",
         f"- **B**(A − 단기금융자산) = " + (f"{_n(nd['A'])} − {_n(nd['stfin'])} = **{_n(nd['B'])}억**" if nd["B"] is not None
                                          else f"{MISSING}(단기금융자산 줄을 못 읽음 — [갱신] 뒤 다시 확인)"),
         f"- **C**(앱이 다른 화면에 쓰는 값, 리스 포함) = 차입금 {_n(nd['app_debt'])}억"
         + ("(리스 포함)" if nd["lease_found"] else f"(리스 {MISSING} — 리스부채 줄을 못 찾아 더하지 못함)")
         + f" − 현금 {_n(nd['app_cash'])}억 = **{_n(nd['C'])}억**"]
    if nd["B"] is not None and nd["C"] is not None:
        gap = nd["C"] - nd["B"]
        cash_gap = (nd["cash_only"] or 0) + (nd["stfin"] or 0) - (nd["app_cash"] or 0)
        L.append(f"  - C − B = {gap:+,.0f}억 = 리스부채 {_n(nd['lease']) if nd['lease_found'] else MISSING}억 + 현금 차감 차이 {cash_gap:+,.0f}억"
                 f"(B는 현금성+단기금융 {_n((nd['cash_only'] or 0) + (nd['stfin'] or 0))}억을 빼고, C는 {_n(nd['app_cash'])}억을 뺌)")
    if nd["C"] is not None and nd["app_cash"] is not None:     # A8: C에서 뺀 현금이 무엇을 더한 값인지
        ac, co = nd["acc_cash"], nd["cash_only"]
        parts = [f"현금및현금성자산 {_n(co, 1)}억"]
        if ac is not None and co is not None and abs(ac - co) >= 0.05:
            parts.append(f"재무상태표 '단기금융상품' 줄 {_n(ac - co, 1)}억")
        if nd["stfin_added"]:
            parts.append(f"XBRL 주석 단기금융자산 {_n(nd['stfin_added'], 1)}억(본문에 단기금융상품 줄이 없어 더함)")
        t = f"  - C의 현금 {_n(nd['app_cash'], 1)}억 = " + " + ".join(parts)
        if ac is not None and co is not None and nd["stfin"] is not None and abs((ac - co) - nd["stfin"]) >= 1 and not nd["stfin_added"]:
            t += (f" · C는 '단기금융상품' 이름의 줄만 더하고({_n(ac - co, 1)}억), B는 단기금융상품·단기금융자산·단기투자자산·단기예금 줄을 모두 뺌"
                  f"({_n(nd['stfin'], 1)}억) → 차이 {nd['stfin'] - (ac - co):+,.1f}억은 이름이 다른 줄 때문 — 원문 재무상태표 줄 확인")
        L.append(t)
    return L


def maturity(c):
    y, per = c.pt
    if y is None:
        return None
    nd = net_debt(c)
    cur = None if nd is None or nd["debt_cur"] is None or not nd["debt_ex_lease"] else nd["debt_cur"] / nd["debt_ex_lease"]
    prev = None
    py = y - 1 if per == "FY" else c.cy - 1
    pn = net_debt(c, (py, "FY")) if c.v(py, "acc_debt") is not None else None
    if pn and pn["debt_cur"] is not None and pn["debt_ex_lease"]:
        prev = (py, pn["debt_cur"], pn["debt_ex_lease"], pn["debt_cur"] / pn["debt_ex_lease"])
    return {"when": nd["when"] if nd else None, "cur": nd["debt_cur"] if nd else None, "tot": nd["debt_ex_lease"] if nd else None,
            "share": cur, "prev": prev}


def maturity_line(m):
    if not m or m["share"] is None:
        return f"- 1년 내 만기 비중: {MISSING}(유동 차입금 줄을 못 읽음 — [갱신] 뒤 다시 확인)"
    t = f"- 1년 내 만기 비중 = 유동 차입금·사채 {_n(m['cur'])} ÷ 차입금·사채(리스 제외) {_n(m['tot'])} = **{m['share'] * 100:.1f}%**({m['when']})"
    if m["cur"] == 0 and m["tot"]:
        t += " · **[경고] 유동 차입금 0 — 차입금이 있는데 1년 내 만기가 0인 경우는 드묾, 원문 재무상태표 유동부채 확인**"
    if m["prev"]:
        t += f" · {m['prev'][0]}년말 {_n(m['prev'][1])} ÷ {_n(m['prev'][2])} = {m['prev'][3] * 100:.1f}%"
    return t


# ---------------------------------------------------------------- 판정 입력값 점검(2026-12-09 N1·E1·E2)
def _raw_list(code, rcept_no):
    """그 값이 나온 DART 재무제표 원본 응답(보관본). 없으면 None"""
    import glob
    import json
    import os
    from . import config, pipeline
    if not rcept_no:
        return None
    fs = glob.glob(os.path.join(pipeline.RAW_DIR, code, f"dart_*_CFS_{rcept_no}.json"))
    fs += [f for f in glob.glob(os.path.join(config.SEED_DIR, code, "dart_*_CFS*.json")) if f not in fs]
    for f in fs:
        try:
            with open(f, encoding="utf-8") as fh:
                lst = (json.load(fh).get("list") or [])
        except (OSError, ValueError):
            continue
        if lst and lst[0].get("rcept_no") == rcept_no:
            return lst
    return None


def _col(lst, y):
    by = int(lst[0]["bsns_year"])
    return {by: "thstrm_amount", by - 1: "frmtrm_amount", by - 2: "bfefrmtrm_amount"}.get(y, "thstrm_amount")


def _warn10(conn, code, y, per, metrics):
    """같은 항목·같은 연도·같은 기간에 '출처 간 불일치'(검증 10번) 경고가 있으면 그 문장들"""
    from .validate import metric_label
    out = []
    for m in metrics:
        tag = f"{metric_label(m)} {per} 보고서" if per != "FY" else f"{metric_label(m)} 보고서"
        try:
            rows = conn.execute("SELECT message FROM validation WHERE stock_code=? AND check_no=10 AND fiscal_year=? AND metric=? AND level IN ('WARN','FAIL')",
                                (code, y, m)).fetchall()
        except Exception:      # noqa: BLE001
            rows = []
        out += [f"{y}{'' if per == 'FY' else ' ' + per} {r['message'][:90]}" for r in rows if r["message"].startswith(tag)]
    return out


def input_checks(c, t=None):
    """판정 기준 줄마다 입력값 점검. 같은 OpenDART 원본을 서로 다른 규칙(계정 ID · 유동부채 위치 · 이름)으로 다시 읽어 맞춰 보고,
    같은 항목·연도·기간의 '보고서 간 불일치' 경고를 확인한다(같은 자료를 다시 읽는 것이라 '원문 대조'라고 쓰지 않음).
    반환: {1|2|3|4: dict(state='일치'|'불일치'|'점검 없음', done=[한 일], bad=[문제])}"""
    from .collectors import dart
    t = t or ttm(c)
    y, per = c.pt
    cy, tp = c.cy, t.get("per")
    R = {k: {"done": [], "bad": []} for k in (1, 2, 3, 4)}
    # ② 1년 내 만기 · 현금성 · 단기금융 · 잉여현금
    if y is not None:
        g = lambda k: c.v(y, k, per)
        debt, lease, cur = g("acc_debt"), g("acc_lease_face") or 0, g("acc_debt_cur")
        if debt is not None and debt - lease > 0 and (cur or 0) == 0:
            R[2]["bad"].append(f"유동 차입금 0억인데 차입금·사채(리스 제외) {(debt - lease) / 1e8:,.0f}억 — 원문 확인")
        f = db.current_fact(c.conn, c.code, y, "acc_debt_cur", per)
        lst = _raw_list(c.code, f["source_ref"] if f else None)
        if lst is None:
            R[2]["bad"].append("유동 차입금: 원본 보관본이 없어 규칙 대조 못 함")
        else:
            r = dart.debt_cur_rules(lst, _col(lst, y))
            e = lambda v: "–" if v is None else f"{v / 1e8:,.1f}억"
            R[2]["done"].append(f"유동 차입금 계정 ID {e(r['id'])} · 유동부채 위치 {e(r['pos']) if r['section'] else '구역 못 찾음'} · 이름 {e(r['name'])}")
            if cur is not None and r["used"] is not None and abs(cur - r["used"]) > max(0.5e8, abs(r["used"]) * 0.01):
                R[2]["bad"].append(f"유동 차입금 앱 저장값 {e(cur)} vs 원본 다시 읽은 값 {e(r['used'])}([갱신] 필요)")
            if r["section"] and r["pos"] is not None and cur is not None and abs(cur - r["pos"]) > max(0.5e8, abs(r["pos"]) * 0.01):
                R[2]["bad"].append(f"유동 차입금 앱 {e(cur)} vs 유동부채 위치 규칙 {e(r['pos'])}")
            ci = dart._find([it for it in lst if dart._norm_id(it.get("account_id")) == "ifrs-full_CashAndCashEquivalents"], "acc_cash_only", _col(lst, y))
            cn = next((dart._num(it.get(_col(lst, y))) for it in lst if it.get("sj_div") == "BS"
                       and dart.re.sub(r"\s", "", it.get("account_nm", "")) == "현금및현금성자산"), None)
            if ci is not None and cn is not None:
                R[2]["done"].append("현금성자산 계정 ID·이름 " + ("일치" if abs(ci - cn) < 1e6 else "다름"))
                if abs(ci - cn) >= 1e6:
                    R[2]["bad"].append(f"현금성자산 계정 ID {ci / 1e8:,.1f}억 vs 이름 {cn / 1e8:,.1f}억")
        w = _warn10(c.conn, c.code, y, per, ("acc_debt_cur", "acc_debt", "acc_cash_only", "acc_stfin", "acc_cash"))
        if tp:
            for yy, pp in ((cy, tp), (cy - 1, "FY"), (cy - 1, tp)):
                w += _warn10(c.conn, c.code, yy, pp, ("acc_ocf", "acc_capex_ppe"))
        R[2]["done"].append("보고서 간 불일치 경고 확인")
        R[2]["bad"] += [f"보고서 간 불일치: {x}" for x in w]
    # ① 누적 영업이익
    if tp:
        R[1]["done"].append("보고서 간 불일치 경고 확인(누적 영업이익)")
        R[1]["bad"] += [f"보고서 간 불일치: {x}" for x in _warn10(c.conn, c.code, cy, tp, ("acc_op",))]
    # ③ 주식 수
    R[3]["done"].append("기준일 뒤 분할·병합·소각 공시 확인")
    # ④ 컨센서스는 증권사 평균이라 원본 대조 대상이 아님
    for k, v in R.items():
        v["state"] = "불일치" if v["bad"] else ("일치" if v["done"] else "점검 없음")
    return R


def check_tag(r):
    if r is None:
        return ""
    if r["state"] == "불일치":
        return (" · **[입력값 불일치: " + " / ".join(r["bad"][:3]) + (f" 외 {len(r['bad']) - 3}건" if len(r["bad"]) > 3 else "")
                + "] → 이 줄은 판정하지 말고 '보류 — 입력값 불일치'로 적을 것**")
    if r["state"] == "일치":
        return " · [입력값 점검 일치: " + " / ".join(r["done"]) + "]"
    return " · [입력값 점검 없음]"


# ---------------------------------------------------------------- 최근 12개월(누적값으로 계산 — 분기 단독 실적은 2단계)
def ttm(c):
    from . import standards
    per = c.D.latest_interim()
    cy = c.cy
    v = c.v
    ip = lambda y, p: None if v(y, "acc_int_paid", p) is None and v(y, "acc_int_paid_fin", p) is None else \
        (v(y, "acc_int_paid", p) or 0) + (v(y, "acc_int_paid_fin", p) or 0)
    da = lambda y, p: standards.da_amount(lambda yy, k: v(yy, k, p), y)[0]
    fcf = lambda y, p: None if v(y, "acc_ocf", p) is None or v(y, "acc_capex_ppe", p) is None else v(y, "acc_ocf", p) - v(y, "acc_capex_ppe", p)
    fcf_all = lambda y, p: None if fcf(y, p) is None else fcf(y, p) - (v(y, "acc_capex_int", p) or 0)   # 무형자산 취득까지(줄이 없으면 0)
    op = lambda y, p: v(y, "acc_op", p)
    out = {"per": per, "label": None}
    if not per:
        return out
    out["label"] = f"{cy} {PER_KO[per]} 누적 + {cy - 1} 연간 − {cy - 1} {PER_KO[per]} 누적"
    for k, f in (("op", op), ("int", ip), ("da", da), ("fcf", fcf), ("fcf_all", fcf_all)):
        a, b, p = f(cy, per), f(cy - 1, "FY"), f(cy - 1, per)
        out[k] = None if None in (a, b, p) else (a + b - p) / 1e8
        out[k + "_parts"] = (_e(a), _e(b), _e(p))
    out["ebitda"] = None if out["op"] is None or out["da"] is None else out["op"] + out["da"]
    return out


def leverage_lines(c, t):
    """이자보상배율·순차입금÷EBITDA를 연간과 최근 12개월로(v4.2 기준 고정). ⑤번 판정 기준 변경은 2단계"""
    from . import goodco, standards
    D = c.D
    ly = D.years[-1] if D.years else None
    L = []
    icr, icr_t = goodco.interest_cover(D, ly) if ly else (None, "–")
    nd = net_debt(c)
    ndC = nd["C"] if nd else None
    op_y = D.eok(ly, "acc_op") if ly else None
    da_y = standards.da_amount(lambda yy, k: D.v(yy, k), ly, standards.wr_ebitda(c.conn, c.code, ly), D.v(ly, "acc_op"))[0] if ly else None
    eb_y = op_y + da_y / 1e8 if op_y is not None and da_y is not None else None
    # A7(2026-12-09): 순차입금 C는 리스부채를 포함 → EBITDA에도 사용권자산 상각이 들어가야 같은 기준
    if ly:
        _, da_note = standards.da_amount(lambda yy, k: D.v(yy, k), ly, standards.wr_ebitda(c.conn, c.code, ly), D.v(ly, "acc_op"))
        rou = D.eok(ly, "acc_rou_dep")
        lease = nd["lease"] if nd else None
        if da_note.startswith("감가상각비 + "):
            basis = (f"사용권자산 상각 {_n(rou, 1)}억 포함 → 리스를 포함한 순차입금 C와 같은 기준" if rou is not None else
                     ("사용권자산 상각 줄 없음 — C에 리스부채 " + f"{_n(lease)}억이 들어 있어 배율이 높게 나올 수 있음(원문 현금흐름표 확인)" if lease else
                      "사용권자산 상각 줄 없음 · 리스부채도 없음 → 기준 차이 없음"))
        elif da_note.startswith("감가상각비및"):
            basis = ("합계 줄에 사용권자산 상각이 포함됐는지 원문 확인" + (f"(별도 줄 {_n(rou, 1)}억 있음 — 이 값은 더하지 않음)" if rou is not None else ""))
        else:
            basis = da_note
        L.append(f"- EBITDA 기준({ly}): 상각비 = {da_note} · {basis}")
    icr_t = icr_t.replace("이자보상배율", "현금이자 보상배율(영업이익 ÷ 현금흐름표 이자 지급액)")
    L.append(f"- 연간({ly}): {icr_t} · 순차입금(C) ÷ EBITDA = "
             + (f"{_n(ndC)} ÷ {_n(eb_y)} = {ndC / eb_y:.1f}배" if ndC is not None and eb_y and eb_y > 0 else MISSING))
    if t.get("label"):
        ti = f"{t['op']:,.0f} ÷ {t['int']:,.0f} = {t['op'] / t['int']:.2f}배" if t.get("op") is not None and t.get("int") else MISSING
        te = f"{_n(ndC)} ÷ {_n(t['ebitda'])} = {ndC / t['ebitda']:.1f}배" if ndC is not None and t.get("ebitda") and t["ebitda"] > 0 else MISSING
        L.append(f"- 최근 12개월({t['label']}): 영업이익 {_n(t['op'])}억 · 이자 지급 {_n(t['int'])}억 · EBITDA {_n(t['ebitda'])}억 · "
                 f"현금이자 보상배율 {ti} · 순차입금(C) ÷ EBITDA {te}")
        L.append(f"- 최근 12개월 잉여현금: 설비 기준(영업현금흐름 − 유형자산 취득) {_n(t.get('fcf'))}억 · 전체 투자 반영(− 무형자산 취득까지) "
                 f"{_n(t.get('fcf_all'))}억" + ("" if c.v(c.cy, "acc_capex_int", t["per"]) is not None else "(무형자산 취득 줄을 못 찾아 0으로 계산)")
                 + f" · 투자부동산 취득은 {MISSING}")
        if t.get("op") is not None:
            a, b, p = t["op_parts"]
            L.append(f"  - 최근 12개월 영업이익 = {_n(a)} + ({_n(b)} − {_n(p)}) = {_n(t['op'])}억(누적값 기준 · 분기 단독 실적 표는 2단계)")
    else:
        L.append(f"- 최근 12개월: {MISSING}(올해 분기 실적 없음)")
    return L


# ---------------------------------------------------------------- A9 사업부 비중 급변
def segment_jumps(conn, code):
    from . import segments
    hist = segments.mix_history(conn, code)
    dates = sorted({h["as_of"] for h in hist})
    if not dates:
        return []
    if len(dates) < 2:
        return [f"'{h['name']}' 0.0%({dates[-1]}) — 재분류 가능성 — 원문 확인 필요(사업 정리로 단정하지 말 것)"
                for h in hist if h["pct"] == 0]
    a = {h["name"]: h["pct"] for h in hist if h["as_of"] == dates[-2] and h["pct"] is not None}
    b = {h["name"]: h["pct"] for h in hist if h["as_of"] == dates[-1] and h["pct"] is not None}
    out = []
    # 이름만 바뀐 줄(예: '제품' → '제품(치과용 임플란트와 장비)'): 사라진 이름과 새 이름의 앞부분이 같고 비중 차이가 작으면 한 줄로(2026-12-22)
    base = lambda n: n.split("(")[0].strip()
    gone = [n for n in a if n not in b and (a[n] or 0) > 0]
    new = [n for n in b if n not in a]
    renamed = {}
    for g in gone:
        m = [n for n in new if n not in renamed.values() and base(n) == base(g) and b[n] is not None and abs(b[n] - a[g]) <= SEG_JUMP]
        if len(m) == 1:
            renamed[g] = m[0]
    for g, n in sorted(renamed.items()):
        out.append(f"'{g}' {a[g]:.1f}% → '{n}' {b[n]:.1f}%({dates[-2]} → {dates[-1]}) — 이름만 바뀐 것으로 보임(앞 이름이 같고 비중 차이 {abs(b[n] - a[g]):.1f}%p — 앱 추정, 원문 확인 권장)")
    for nm in sorted((set(a) | set(b)) - set(renamed) - set(renamed.values())):
        x, y = a.get(nm), b.get(nm)
        if x is not None and x > 0 and (y is None or y == 0):
            out.append(f"'{nm}' {x:.1f}% → {'0.0%' if y == 0 else '목록에서 사라짐'}({dates[-2]} → {dates[-1]}) — 재분류 가능성 — 원문 확인 필요"
                       "(사업 정리로 단정하지 말 것)")
        elif x is not None and y is not None and abs(y - x) > SEG_JUMP:
            out.append(f"'{nm}' {x:.1f}% → {y:.1f}%({y - x:+.1f}%p, {dates[-2]} → {dates[-1]}) — 재분류 가능성 — 원문 확인 필요")
        elif x is None and y is not None and y > SEG_JUMP and a:
            out.append(f"'{nm}' 새로 생김 {y:.1f}%({dates[-1]}) — 재분류 가능성 — 원문 확인 필요")
    # 가장 최근 표에 0.0%로 남아 있는 줄: 직전 표에서도 0이었어도 경고(예전 표에서는 값이 있었을 수 있음, 2026-12-07)
    for nm in sorted(b):
        if b[nm] == 0 and not (a.get(nm) is not None and a[nm] > 0):
            prev = [(d, h["pct"]) for d in dates[:-1] for h in hist if h["as_of"] == d and h["name"] == nm and (h["pct"] or 0) > 0]
            out.append(f"'{nm}' 0.0%({dates[-1]})" + (f" — 예전 {prev[-1][0]} {prev[-1][1]:.1f}%" if prev else "")
                       + " — 재분류 가능성 — 원문 확인 필요(사업 정리로 단정하지 말 것)")
    return out


# ---------------------------------------------------------------- A10 판정 기준
PREV_PER = {"Q3": "H1", "H1": "Q1", "Q1": None}


def nonop(c, per=None):
    """최근 분기 단독(3개월) 영업외손익 분해(억원). 2026-12-09 N4.
    단독 = 이번 누적 − 직전 누적(1분기는 누적 그대로). 기타 = 세전이익 − 영업이익 − 금융수익 + 금융원가(계산값).
    값 하나라도 없으면 그 칸은 None — 짐작해 채우지 않는다"""
    D, cy = c.D, c.cy
    per = per or D.latest_interim()
    if not per:
        return None
    pp = PREV_PER[per]
    keys = ("acc_revenue", "acc_op", "acc_fin_income", "acc_fin_cost", "acc_pretax", "acc_ni_owner")
    out = {"per": per, "q": {"Q1": 1, "H1": 2, "Q3": 3}[per], "cum": {}, "q3m": {}}
    for k in keys:
        cur = D.eok(cy, k, per)
        prev = D.eok(cy, k, pp) if pp else 0.0
        out["cum"][k] = cur
        out["q3m"][k] = None if cur is None or prev is None else cur - prev
    q = out["q3m"]
    if None not in (q["acc_pretax"], q["acc_op"], q["acc_fin_income"], q["acc_fin_cost"]):
        q["other"] = q["acc_pretax"] - q["acc_op"] - q["acc_fin_income"] + q["acc_fin_cost"]
    else:
        q["other"] = None
    q["margin"] = q["acc_op"] / q["acc_revenue"] * 100 if q["acc_op"] is not None and q["acc_revenue"] else None
    ni_c = D.c(cy, "net_income")
    cum_ni = out["cum"]["acc_ni_owner"]
    out["need_ni"] = ni_c - cum_ni if ni_c is not None and cum_ni is not None else None
    out["ni_cons"] = ni_c
    return out


def nonop_lines(n):
    """기준 자료 줄. 판정에 쓰지 않는 참고 값"""
    if not n:
        return []
    q, qn = n["q3m"], f"{n['q']}분기"
    if q["acc_op"] is None:
        return [f"- {qn} 단독 영업외손익: {MISSING}(누적 영업이익 또는 직전 누적 없음)"]
    f = lambda x: _n(x, 1)
    L = [f"- {qn} 단독(3개월, 계산값 = 이번 누적 − 직전 누적) 영업이익 {f(q['acc_op'])}억"
         + (f" · 금융수익 {f(q['acc_fin_income'])}억 · 금융원가 {f(q['acc_fin_cost'])}억" if q["acc_fin_income"] is not None else
            f" · 금융수익·금융원가 {MISSING}(공시에 줄 없음)")
         + (f" · 기타 영업외 {f(q['other'])}억(세전 − 영업 − 금융수익 + 금융원가)" if q["other"] is not None else "")
         + f" → 세전이익 {f(q['acc_pretax'])}억 · 지배주주 순이익 {f(q['acc_ni_owner'])}억"]
    if n["need_ni"] is not None:
        rest = "4분기" if n["q"] == 3 else f"남은 {4 - n['q']}개 분기"
        L.append(f"- {rest} 필요 지배주주 순이익(계산값): {f(n['need_ni'])}억 = {n['ni_cons'] and _n(n['ni_cons'])}억(올해 컨센서스 순이익) − "
                 f"{f(n['cum']['acc_ni_owner'])}억({n['q']}분기 누적 지배주주 순이익) — 영업이익은 맞는데 EPS가 내렸으면 이 값과 영업외손익을 같이 볼 것")
    return L


def criteria(c, s=None, h=None, t=None):
    """반환: dict(lines=[판정 기준 4줄], parts=...). 숫자가 없으면 [미수집]·[수동 입력]"""
    from . import standards
    s = s or shares(c)
    h = h or hybrid(c)
    t = t or ttm(c)
    D, cy = c.D, c.cy
    # 1) 남은 분기 필요 영업이익
    cop = D.c(cy, "op_income")
    per = t.get("per")
    cum = D.eok(cy, "acc_op", per) if per else None
    nq = {"Q3": 1, "H1": 2, "Q1": 3}.get(per)
    if cop is not None and cum is not None:
        need = cop - cum
        q_txt = f"{_n(need)}억(= {cy}E 컨센서스 {_n(cop)} − {PER_KO[per]} 누적 {_n(cum)}" + (")" if nq == 1 else f", 남은 {nq}개 분기 합)")
    else:
        need, q_txt = None, MISSING + ("(올해 컨센서스 없음)" if cop is None else "(올해 누적 실적 없음)")
    lab = "4분기" if nq == 1 else (f"남은 {nq}개 분기" if nq else "올해 남은 분기")
    l1 = (f"- {lab} 영업이익: 최저 증권사 {lab} 추정({MANUAL} — 앱이 증권사별 추정치를 받지 않음) ≥ 필요치 {q_txt} → 검토 계속 / "
          "미만 → 제외 쪽 / 최저 추정을 증권사 원문으로 못 찾으면 → 보류"
          + (" (3분기 단독 실적과의 비교는 참고로만 적는다)" if nq == 1 else ""))
    # N3 가(2026-12-09): 보조 지표 — 판정 기준은 그대로(최저 증권사 원문 없으면 보류)
    no = nonop(c, per)
    crev = D.c(cy, "revenue")
    crev_cum = D.eok(cy, "acc_revenue", per) if per else None
    if need is not None and crev is not None and crev_cum is not None and crev - crev_cum > 0:
        nm = need / (crev - crev_cum) * 100
        qm = no["q3m"]["margin"] if no else None
        l1 += (f" · 참고(판정에 쓰지 않음): {lab} 필요 이익률 {nm:.1f}% = 필요 영업이익 {_n(need)} ÷ (컨센서스 매출 {_n(crev)} − 누적 매출 {_n(crev_cum)})"
               + (f" vs 최근 분기 단독 이익률 {qm:.1f}%(차이 {nm - qm:+.1f}%p)" if qm is not None else ""))
    # 2) 유동성 비율
    m = maturity(c)
    nd = net_debt(c)
    if m and m["cur"] is not None and nd:
        cash = (nd["cash_only"] or 0) + (nd["stfin"] or 0)
        fcf = t.get("fcf")
        if fcf is not None and cash + fcf > 0:
            r = m["cur"] / (cash + fcf)
            lr = f"{m['cur']:,.0f} ÷ ({_n(nd['cash_only'])} + {_n(nd['stfin'])} + {'(' + format(fcf, ',.0f') + ')' if fcf < 0 else format(fcf, ',.0f')}) = {r:.2f}배"
        elif fcf is None:
            r = None
            lr = f"{MISSING}(최근 12개월 잉여현금 없음 — 참고: 잉여현금 빼고 {m['cur']:,.0f} ÷ {cash:,.0f} = {m['cur'] / cash:.2f}배)" if cash > 0 else MISSING
        else:
            r, lr = None, (f"분모 {_n(nd['cash_only'])} + {_n(nd['stfin'])} + ({fcf:,.0f}) = {cash + fcf:,.0f}억(0 이하) → **걸림**"
                           "(갚을 돈이 없다는 뜻 — 배율은 계산 안 함)")
    else:
        r, lr = None, MISSING + "(유동 차입금 줄 없음)"
    if r is not None and t.get("fcf_all") is not None and t["fcf_all"] != t.get("fcf") and cash + t["fcf_all"] > 0:
        lr += f" (잉여현금을 무형자산 취득까지 빼서 {t['fcf_all']:,.0f}억으로 보면 {m['cur'] / (cash + t['fcf_all']):.2f}배)"
    l2 = (f"- 1년 내 만기 ÷ (현금성 + 단기금융자산 + 최근 12개월 설비 기준 잉여현금): {lr} → 1.0배 이하 통과 / 1.5배 초과 걸림 "
          f"(잉여현금이 음수면 그 음수를 그대로 분모에 넣음 · 상장 금융자산 {MISSING}억은 참고만)")
    # 3) 조정 적정가
    try:
        F = standards.factors(c.conn, c.code, c.P)
    except Exception:          # noqa: BLE001
        F = {}
    sh0, px = s.get("float_all"), s.get("price")
    sh = s.get("float_all_fix") or sh0          # 머리말 1절 주식 수 점검(분할·소각 반영)을 반영한 값으로 판정
    rows, pct = [], []
    for y in (cy, cy + 1, cy + 2):
        ni, eps, roe, bps = D.c(y, "net_income"), D.c(y, "eps"), D.c(y, "roe"), D.c(y, "bps")
        if ni is None and eps is None:
            continue
        f = (F.get((y, "net_income")) or (1.0, None))[0] or 1.0
        hyb = h["annual"] if h["has"] else 0.0
        adj = None
        adj0 = None
        if ni is not None and sh and (hyb is not None):
            adj = (ni - hyb) * 1e8 / sh * 10 * f
            if sh0 and sh0 != sh:
                adj0 = (ni - hyb) * 1e8 / sh0 * 10 * f
        old = roe * bps / 10 * f if roe is not None and bps is not None else None     # ROE(%) × BPS ÷ 10 × 보정 (upvalue와 같은 식)
        e10 = eps * 10 * f if eps is not None else None
        p = lambda x: "" if x is None or not px else f"({x / px - 1:+.0%})"
        if adj is not None and px:
            pct.append((y, f"{y}E {adj / px - 1:+.0%}"))
        gap = adj / e10 - 1 if adj and e10 else None
        rows.append({"y": y, "ni": ni, "hyb": hyb, "f": f, "adj": adj, "adj0": adj0, "old": old, "e10": e10, "eps": eps, "roe": roe, "bps": bps,
                     "gap": gap,
                     "txt": f"{y}E 조정 {_n(adj)}원{p(adj)}"
                            + (f"(주식 수 고친 값 · 앱 주식 수 {_n(sh0)}주로는 {_n(adj0)}원{p(adj0)})" if adj0 is not None else "")
                            + f" · 기존 ROE×BPS÷10 {_n(old)}원{p(old)} ≈ EPS×10 {_n(e10)}원{p(e10)} [×{f:.2f}]"
                            + (f" · 두 방식 차이 {old / e10 - 1:+.1%}(ROE가 평균 자본 기준이고 BPS는 기말 값이라 생김)" if old and e10 else "")
                            + (f" · **[경고] 순이익÷주식 수 방식과 EPS×10 방식이 {gap:+.0%} 다름(20% 초과) — 주식 수 기준(분할 전/후)·"
                               "지배/전체 순이익·신종자본증권 차감을 먼저 확인할 것**" if gap is not None and abs(gap) > 0.2 else "")})
    if h["has"] and h["annual"] is None:
        l3_val = f"{MISSING}(신종자본증권이 있는데 연 배당을 모름 — {MANUAL}표에 표면금리를 적거나 자본변동표 확인)"
    elif pct:
        main = [t for y, t in pct if y == cy + 1]
        ref = [t for y, t in pct if y != cy + 1]
        l3_val = ((f"**{main[0]}**(판정 연도 = 내년 {cy + 1}E로 고정)" if main else f"{MISSING}(내년 {cy + 1}E 값 없음 — 판정 보류)")
                  + (f" · 참고만: {', '.join(ref)}" if ref else ""))
    else:
        l3_val = MISSING + "(컨센서스 순이익 또는 주식 수 없음)"
    fix_note = (f" · 주식 수는 기준일 뒤 분할·소각을 반영한 {_n(sh)}주(앱 표 값 {_n(sh0)}주 — 둘 다 아래 '조정 적정가'에 적힘)"
                if sh != sh0 else " · 머리말 1절의 주식 수 점검에서 값이 바뀌면 앱 값과 고친 값을 둘 다 적고 고친 값으로 판정")
    l3 = f"- 조정 적정가(신종자본증권 배당 차감) vs 현재가({cy + 1}E): {l3_val} → +30% 이상 검토 계속 / +15% 미만 제외 쪽{fix_note}"
    # 4) 컨센서스 3개월 변화
    try:
        from .report import consensus_trend
        tr = {(it["year"], it["metric"]): it for it in consensus_trend(c.conn, c.code, c.P).get("summary", [])}
    except Exception:          # noqa: BLE001
        tr = {}

    def ch(y, m):
        it = tr.get((y, m))
        if not it or it["ch"].get(3) is None:
            return MISSING
        return f"{it['ch'][3]:+.1f}%" + (f"({it['tag'][3]})" if it["tag"].get(3) else "")
    def chv(y, m):
        it = tr.get((y, m))
        return it["ch"].get(3) if it else None
    split = [f"{y}E" for y in (cy, cy + 1) if (chv(y, "op_income") or 0) >= 0 and chv(y, "op_income") is not None
             and chv(y, "eps") is not None and chv(y, "eps") < 0]
    l4 = (f"- 컨센서스 3개월 변화: 영업이익 {cy}E {ch(cy, 'op_income')}·{cy + 1}E {ch(cy + 1, 'op_income')} · "
          f"EPS {cy}E {ch(cy, 'eps')}·{cy + 1}E {ch(cy + 1, 'eps')} → 4개 중 하나라도 −10% 이하면 걸림 / 아니면 통과"
          + (f" · {', '.join(split)}은 영업이익은 그대로·올랐는데 EPS만 내림 → 원인 후보(영업외손익, 주식 수 정의, 증권사 수 변화)를 함께 적을 것"
             if split else " · 영업이익은 오르고 EPS만 내렸으면 원인 후보(영업외손익, 주식 수 정의, 증권사 수 변화)를 함께 적을 것"))
    # 보정계수 근거(해마다): standards.cons_factor와 같은 규칙
    fb = []
    for y in (cy, cy + 1, cy + 2):
        f, _why = F.get((y, "eps")) or (standards.CUT_NORMAL, "")
        v, it = chv(y, "eps"), tr.get((y, "eps"))
        tag = (it or {}).get("tag", {}).get(3) if it else None
        fb.append(f"{y}E EPS " + (f"{v:+.1f}%" if v is not None else "자료 없음") + (f"({tag})" if tag else "") + f" → {f:.2f}")
    l5 = ("- 보정계수 근거(앱 계산): " + " / ".join(fb)
          + f" (규칙: EPS 컨센서스 3개월 변화가 {standards.DEEP_DROP:+.0f}%보다 나쁘거나 적자전환·적자확대면 {standards.CUT_DEEP}, 아니면 {standards.CUT_NORMAL})")
    try:
        ic = input_checks(c, t)
    except Exception as e:     # noqa: BLE001 — 점검이 실패해도 요청문은 만든다
        ic = {k: {"state": "불일치", "done": [], "bad": [f"입력값 점검 실패({type(e).__name__})"]} for k in (1, 2, 3, 4)}
    sa = s.get("adj") or {}
    if sa.get("pending") or sa.get("unknown"):
        ic[3]["bad"] += sa.get("unknown", [])
        ic[3]["state"] = "불일치" if ic[3]["bad"] else ic[3]["state"]
    l1, l2, l3 = l1 + check_tag(ic[1]), l2 + check_tag(ic[2]), l3 + check_tag(ic[3])
    if no and no.get("need_ni") is not None:
        l4 += f" · 참고: 남은 분기 필요 지배주주 순이익 {_n(no['need_ni'], 1)}억(계산값 — 기준 자료 '영업외손익' 줄)"
    l4 += " · [증권사 평균 — 원본 대조 대상 아님]"
    return {"lines": [l1, l2, l3, l4, l5], "fair": rows, "need_q": need, "liq": r, "checks": ic, "nonop": no}


def fair_lines(cr, s, h, short=False):
    if not cr["fair"]:
        return []
    shf = s.get("float_all_fix")
    L = [f"- 조정 적정가 = (컨센서스 순이익 − 신종자본증권 연 배당 {_n(h['annual'], 1) if h['has'] else '0'}억) ÷ 주식 수 "
         + (f"{_n(shf)}주(기준일 뒤 분할·소각 반영 — 계산값 · 앱 표 값 {_n(s['float_all'])}주)" if shf else f"{_n(s['float_all'])}주")
         + " × 10 × 앱 보정계수"
         + ("" if short else f" · 현재가 {_n(s['price'])}원({s['price_asof'] or '–'} {s.get('price_kind') or '종가'})")]
    L += [f"  - {r['txt']}" for r in cr["fair"]]
    L.append("  - 참고: ROE(%) × BPS ÷ 10은 ROE가 기말 자본 기준일 때만 EPS × 10과 같음(앱 ROE는 평균 자본 기준이라 '≈'). "
             "컨센서스 순이익은 WiseReport 값(지배주주 기준으로 보임 — 다르면 알려 줄 것)")
    return L


def eps_check_lines(c, h):
    """A2: 마지막 연도 EPS 검증식(신종자본증권 배당 차감)"""
    D = c.D
    ly = next((y for y in reversed(D.years) if D.v(y, "acc_eps_basic") and D.v(y, "acc_ni_owner") is not None), None)
    if ly is None:
        return []
    ni, eps = D.eok(ly, "acc_ni_owner"), D.v(ly, "acc_eps_basic")
    hy = h["actual"].get(ly)
    sh = (D.v(ly, "shares_common") or 0) + (D.v(ly, "shares_pref") or 0) - (D.v(ly, "treasury_common") or 0) - (D.v(ly, "treasury_pref") or 0)
    t = (f"- EPS 검증({ly}): (지배순이익 {ni:,.1f} − 신종자본증권 이익분배금 {_n(hy, 1) if hy is not None else '0'})억 ÷ "
         f"회사 공시 EPS {eps:,.0f}원(DART 손익계산서 기본주당이익 — 가중평균 주식 수 기준) = ")
    imp = (ni - (hy or 0)) * 1e8 / eps
    t += (f"{imp:,.0f}주 vs {ly}년말 유통주식" + (f"(발행 {D.v(ly, 'shares_common'):,.0f} + 우선 − 자사주, {ly} 사업보고서) {sh:,.0f}주({imp / sh - 1:+.1%})"
                                                if sh else f" {MISSING}(주식 수 자료 없음)"))
    w = (c.xn.get(ly) or {}).get("wavg")
    if w:                                   # A9: 회사가 주석에 공시한 가중평균 주식 수(사업보고서 XBRL)
        t += f" · 공시 가중평균 주식 수 {w:,.0f}주(사업보고서 XBRL 주석) 대비 {imp / w - 1:+.1%}"
    if hy is None and h["has"]:
        t += f" · 주의: 신종자본증권이 있는데 {ly}년 이익분배금을 못 읽어 빼지 못함"
    # A2: 그 뒤 분할·병합이 있으면 이 줄은 바뀌기 전 주당 단위 — 표시하고 바뀐 뒤 값을 함께(비율은 공시 원문)
    r = 1.0
    for e in db.shev_list(c.conn, c.code):
        if e["kind"] in ("split", "merge") and e["ratio"] and (e["eff_date"] or "") > f"{ly}-12-31":
            r *= e["ratio"]
    if r != 1.0:
        t += (f" · ({ly} 사업보고서 기준 — 분할 전 주당 단위) 그 뒤 분할·병합 비율 ×{r:g}(공시 원문)로 바꾸면 "
              f"EPS {eps / r:,.0f}원 · 유통주식 {sh * r:,.0f}주(계산값) — 지금 주가와 비교할 때는 이 값을 쓸 것")
    return [t]


# ---------------------------------------------------------------- A11 확정 사건(공시)
EVENT_TITLE = None


def confirmed_events(conn, code, today, days=365):
    """주식 수·회사 범위를 바꾸는 공시를 날짜순으로(분할·소각은 원문에서 읽은 비율·수량, 나머지는 제목만). 반환: [줄]"""
    import datetime as _d
    import re as _re
    from .collectors import dart_shares
    global EVENT_TITLE
    if EVENT_TITLE is None:
        EVENT_TITLE = _re.compile(r"주식분할|액면분할|주식병합|주식소각|감자|합병|회사분할|분할결정|타법인주식및출자증권(취득|양수)|영업양수|자산양수|"
                                  r"자기주식(취득|처분)|신탁계약|변경상장|매매거래정지해제")
    t0 = (today - _d.timedelta(days=days)).strftime("%Y%m%d")
    tiso = today.isoformat()
    out, seen = [], set()
    for e in db.shev_list(conn, code):
        if (e["rcept_dt"] or "") < t0:
            continue
        seen.add(e["rcept_no"])
        when = e["eff_date"]
        st = ("끝남(날짜 지남)" if when <= tiso else "예정") if when else "날짜 못 읽음"
        if e["kind"] in ("split", "merge") and e["ratio"]:
            what = (f"{dart_shares.KO[e['kind']]} 1주당 가액 {e['ratio']:g}:1 → 주식 수 ×{e['ratio']:g}"
                    + (f"(발행주식 {e['before']:,.0f} → {e['after']:,.0f}주)" if e["before"] and e["after"] else "") + " · 신주 효력발생일")
        elif e["kind"] == "trust" and e["qty"] is not None:
            try:
                td = dart_shares.trust_detail(dart_shares.load(code, e["rcept_no"], allow_fetch=False))
            except Exception:      # noqa: BLE001
                td = {}
            pe = td.get("period_end")
            st = ("진행 중" if pe and pe >= tiso else "계약 기간 끝남") if pe else st
            what = (f"자사주 신탁(계약 {td.get('contract_date') or '–'} ~ {pe or '–'} · 계약금액 {(e['before'] or 0) / 1e8:,.1f}억) "
                    f"신탁 보유 {e['qty']:,.0f}주 · 취득금액 {(e['after'] or 0) / 1e8:,.1f}억({e['ratio'] or 0:.1f}%)"
                    + (f" · 직접 보유 {td['A']:,.0f}주" if td.get("A") is not None else "") + " · 보고 기준일")
        elif e["kind"] == "cancel" and e["qty"]:
            what = f"자사주 보통주 {e['qty']:,.0f}주 소각" + (f"(소각 전 발행 {e['before']:,.0f}주)" if e["before"] else "") + " · 소각 예정일"
        else:
            what = f"{e['title']} — 비율·수량 못 읽음({e['error'] or ', '.join(e['missing']) or '원문 확인'})"
        d = when or f"{(e['rcept_dt'] or '')[:4]}-{(e['rcept_dt'] or '')[4:6]}-{(e['rcept_dt'] or '')[6:8]}"
        out.append((d, f"- {d} {what} [{st}] (공시 원문 · 접수번호 {e['rcept_no']})"))
    for r in conn.execute("SELECT rcept_no, rcept_dt, title FROM events WHERE stock_code=? AND rcept_dt>=? "
                          "UNION SELECT rcept_no, rcept_dt, report_nm FROM disclosures WHERE stock_code=? AND rcept_dt>=?",
                          (code, t0, code, t0)).fetchall():
        if r[0] in seen or not EVENT_TITLE.search(_re.sub(r"\s", "", r[2] or "")):
            continue
        dd = str(r[1] or "")
        d = f"{dd[:4]}-{dd[4:6]}-{dd[6:8]}" if len(dd) == 8 else dd
        out.append((d, f"- {d} 공시: {(r[2] or '').strip()} (접수번호 {r[0]}) — 제목만(앱이 본문을 읽지 않음 · 금액·완료 여부는 원문 확인)"))
    return [t for _, t in sorted(out)]

