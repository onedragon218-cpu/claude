"""화면 K「컨센서스 추이」의 전체 회사·업종 보기(2026-11-30 사용자 결정 '모두 권장') — 컨센서스가 오르는 회사·내리는 회사를 나누고 업종으로 묶음

- 회사별: **내년 영업이익 컨센서스의 3개월 수정률**(보조: 내년 EPS). 상향 +3% 이상 · 하향 −3% 이하 · 그 사이 유지.
  기준값이 0 이하면 %를 계산하지 않고 흑자전환·적자축소(→상향), 적자전환·적자확대(→하향) 꼬리표로 방향만 셈.
  추정 증권사가 1곳으로 확인된 회사는 '원천 1'로 표시하고 업종 집계에서 뺌(증권사 수를 모르는 회사는 넣되 '미상' 표시).
- 업종: WICS(WiseReport 기업개요) 기본, 없으면 DART 업종코드 2자리.
- 업종마다: 회사 수 n, 상향·하향·유지 수, 확산 지수 = (상향 − 하향) ÷ n, 수정률 가운데값, 한 달 전 대비 변화, 최근 6개월 확산 지수.
  n ≥ 3이고 확산 지수 ≥ +0.5이며 한 달 전보다 좋아지면 '우호 전환', ≤ −0.5이고 나빠지면 '비우호 전환'.
- 과거 시점(1~6개월 전) 값은 컨센서스 월별 기록(월말 값)으로 그때를 다시 계산.
- 값은 증권사 원래 값(보정계수 미적용). 비교 대상은 앱 DB의 회사(시장 전체 아님).
- 단계(2026-12-01 사용자 결정): 내년 영업이익 컨센서스를 한 달 단위로 비교(±1% 안이면 그대로) — 상향 시작·상향 중·상향 멈춤·횡보·
  하향 시작·하향 중·하향 멈춤. 그 흐름이 이어진 달 수와 누계 %를 함께, 멈춤 없이 바로 뒤집히면 '(하향 뒤 바로)' 표시.
  이번 달 값은 달이 끝나기 전까지 바뀔 수 있음(진행 중 표시).
리서치 참고자료이며 투자자문이 아님 · 매수 신호가 아님
"""
import statistics

from . import db

UP, DOWN = 3.0, -3.0          # 상향·하향 기준(%)
MIN_N = 3                     # 업종 최소 회사 수
SHIFT = 0.5                   # 우호·비우호 전환 확산 지수
MONTHS_BACK = 6
TAG_UP = ("흑자전환", "적자축소")
TAG_DOWN = ("적자전환", "적자확대")


def _monthly(points):
    by = {}
    for d, v in points:
        if v is not None:
            by[d[:7]] = (d, v)
    return {m: by[m] for m in sorted(by)}


def _shift(month, k):
    y, m = int(month[:4]), int(month[5:7])
    t = y * 12 + m - 1 - k
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def _rev(base, new):
    from .report import _revision
    return _revision(base, new)


def classify(pct, tag):
    if tag in TAG_UP:
        return "상향"
    if tag in TAG_DOWN:
        return "하향"
    if pct is None:
        return None
    return "상향" if pct >= UP else "하향" if pct <= DOWN else "유지"


STEP = 1.0                    # 한 달 수정률 ±1% 안이면 '그대로'(K탭 '유지'와 같은 기준)
PHASES = ["상향 시작", "상향 중", "상향 멈춤", "횡보", "하향 시작", "하향 중", "하향 멈춤"]
# 화면 막대 순서(2026-12-01 사용자 결정 '가'): 왼쪽 나빠지는 쪽 → 오른쪽 좋아지는 쪽. 상향 멈춤 = 꺾임 신호, 하향 멈춤 = 바닥 신호
BAR = ["하향 중", "하향 시작", "상향 멈춤", "횡보", "하향 멈춤", "상향 시작", "상향 중"]
BAD, GOOD = ("하향 중", "하향 시작", "상향 멈춤"), ("하향 멈춤", "상향 시작", "상향 중")
LEAN = 0.6                    # 한쪽이 60% 이상이면 '우세'
SIGNAL_N = 2                  # 하향 멈춤·상향 멈춤이 2곳 이상이면 바닥·꺾임 신호


def summarize(ph):
    """업종의 단계별 회사 수 → 한 단어 요약 + 신호"""
    n = sum(ph.values())
    if not n:
        return None
    bad, good = sum(ph.get(k, 0) for k in BAD), sum(ph.get(k, 0) for k in GOOD)
    flat = ph.get("횡보", 0)
    label = ("좋아지는 쪽 우세" if good / n >= LEAN else "나빠지는 쪽 우세" if bad / n >= LEAN else
             "변화 적음(횡보 우세)" if flat / n >= LEAN else "엇갈림")
    if label == "엇갈림" and good != bad:
        label += f"({'좋아지는' if good > bad else '나빠지는'} 쪽 약간 우세)"
    sig = []
    if ph.get("하향 멈춤", 0) >= SIGNAL_N:
        sig.append("바닥 신호")
    if ph.get("상향 멈춤", 0) >= SIGNAL_N:
        sig.append("꺾임 신호")
    return {"label": label, "signals": sig, "bad": bad, "good": good, "flat": ph.get("횡보", 0), "n": n,
            "score": round((good - bad) / n, 2)}


def _step(pct, tag):
    if tag in TAG_UP:
        return "up"
    if tag in TAG_DOWN:
        return "down"
    if pct is None:
        return None
    return "up" if pct >= STEP else "down" if pct <= -STEP else "flat"


def phase(series, months):
    """한 달 단위 수정 방향으로 단계(2026-12-01 사용자 결정). series = {달: 값}, months = 오래된 달 → 지금.
    반환: {"phase", "months"(그 흐름이 이어진 달 수), "cum"(그 흐름 동안 누계 %), "after"(바로 뒤집힌 경우 직전 흐름)} 또는 None"""
    steps = []
    for i in range(1, len(months)):
        a, b = series.get(months[i - 1]), series.get(months[i])
        if a is None or b is None:
            steps.append((None, None))
            continue
        pct, tag = _rev(a[1], b[1])
        steps.append((_step(pct, tag), (a[1], b[1])))
    if not steps or steps[-1][0] is None:
        return None
    cur = steps[-1][0]
    prev = steps[-2][0] if len(steps) >= 2 else None

    def run(kind, end):
        """end 위치까지 kind가 이어진 달 수와 그 동안의 누계(%)"""
        n, j = 0, end
        while j >= 0 and steps[j][0] == kind:
            n += 1
            j -= 1
        if n == 0:
            return 0, None
        start, last = steps[j + 1][1][0], steps[end][1][1]
        return n, ((last / start - 1) * 100 if start and start > 0 else None)
    if cur in ("up", "down"):
        name = "상향" if cur == "up" else "하향"
        n, cum = run(cur, len(steps) - 1)
        out = {"phase": f"{name} {'중' if prev == cur else '시작'}", "months": n, "cum": cum}
        if prev and prev != cur and prev != "flat":
            pn, pc = run(prev, len(steps) - 2)
            out["after"] = {"phase": "하향" if prev == "down" else "상향", "months": pn, "cum": pc}
        return out
    if prev in ("up", "down"):
        n, cum = run(prev, len(steps) - 2)
        return {"phase": f"{'상향' if prev == 'up' else '하향'} 멈춤", "months": n, "cum": cum}
    n = 0
    j = len(steps) - 1
    while j >= 0 and steps[j][0] == "flat":
        n += 1
        j -= 1
    return {"phase": "횡보", "months": n, "cum": None}


def industry_of(conn, code, induty):
    """(업종 이름, 기준) — WICS 우선, 없으면 DART 업종코드 2자리"""
    r = conn.execute("SELECT wics FROM company_profile WHERE stock_code=?", (code,)).fetchone() if _has_profile(conn) else None
    if r and r["wics"]:
        return r["wics"].strip(), "WICS"
    from .peerrank import _levels
    lv = _levels(induty)
    if len(lv) > 1:
        return lv[1][1], "DART"
    if lv:
        return lv[0][1], "DART"
    return "업종 미상", "-"


def _has_profile(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_profile'").fetchone() is not None


def compute(conn, P):
    target = P["current"] + 1                 # 내년(올해 값은 연말·연초에 흔들림)
    comps = conn.execute("SELECT stock_code, name, induty_code FROM companies ORDER BY name").fetchall()
    hist = {}
    for r in conn.execute("SELECT stock_code, metric, as_of, value FROM consensus_history WHERE target_year=? AND metric IN ('op_income','eps') "
                          "ORDER BY stock_code, metric, as_of", (target,)):
        hist.setdefault((r["stock_code"], r["metric"]), []).append((r["as_of"], r["value"]))
    nest = {r["stock_code"]: r["n"] for r in conn.execute(
        "SELECT stock_code, MAX(n_estimates) n FROM consensus WHERE target_year=? AND metric IN ('op_income','eps','revenue') "
        "AND broker='(평균)' GROUP BY stock_code", (target,))}
    last_month = max((p[0][:7] for pts in hist.values() for p in pts), default=None)
    if not last_month:
        return {"available": False, "why": "컨센서스 월별 기록이 없음", "target_year": target}
    months = [_shift(last_month, k) for k in range(MONTHS_BACK, -1, -1)]     # 오래된 달 → 지금
    companies = []
    for c in comps:
        code = c["stock_code"]
        op, ep = _monthly(hist.get((code, "op_income"), [])), _monthly(hist.get((code, "eps"), []))
        if not op and not ep:
            continue
        ind, basis = industry_of(conn, code, c["induty_code"])
        row = {"code": code, "name": c["name"] or code, "industry": ind, "ind_basis": basis, "n_est": nest.get(code),
               "single": nest.get(code) == 1, "by_month": {}}
        for m in months:
            o_now, o_old = op.get(m), op.get(_shift(m, 3))
            e_now, e_old = ep.get(m), ep.get(_shift(m, 3))
            op_pct, op_tag = _rev(o_old[1] if o_old else None, o_now[1] if o_now else None)
            ep_pct, ep_tag = _rev(e_old[1] if e_old else None, e_now[1] if e_now else None)
            row["by_month"][m] = {"op": None if o_now is None else o_now[1], "op_pct": op_pct, "op_tag": op_tag,
                                  "eps_pct": ep_pct, "eps_tag": ep_tag, "dir": classify(op_pct, op_tag)}
        cur = row["by_month"][last_month]
        if cur["op"] is None and cur["eps_pct"] is None:
            continue
        row["phase"] = phase(op, months)            # 한 달 단위 단계(내년 영업이익)
        row.update(cur)
        row["as_of"] = (op.get(last_month) or ep.get(last_month) or (None,))[0]
        companies.append(row)
    # 업종 집계
    groups = {}
    for r in companies:
        groups.setdefault(r["industry"], []).append(r)
    industries = []
    for ind, rs in groups.items():
        use = [r for r in rs if not r["single"]]
        trend = []
        for m in months:
            ds = [r["by_month"][m]["dir"] for r in use if r["by_month"][m]["dir"]]
            trend.append(None if len(ds) < MIN_N else round((ds.count("상향") - ds.count("하향")) / len(ds), 2))
        ds = [r["dir"] for r in use if r["dir"]]
        n = len(ds)
        pcts = [r["op_pct"] for r in use if r["op_pct"] is not None]
        breadth = (ds.count("상향") - ds.count("하향")) / n if n else None
        prev = trend[-2] if len(trend) >= 2 else None
        change = None if breadth is None or prev is None else round(breadth - prev, 2)
        signal = None
        if n >= MIN_N and breadth is not None:
            if breadth >= SHIFT and (change is None or change > 0):
                signal = "우호 전환" if change is not None else "우호"
            elif breadth <= -SHIFT and (change is None or change < 0):
                signal = "비우호 전환" if change is not None else "비우호"
        ph = {}
        for r in use:
            if r.get("phase"):
                ph[r["phase"]["phase"]] = ph.get(r["phase"]["phase"], 0) + 1
        industries.append({"industry": ind, "basis": rs[0]["ind_basis"], "n": n, "n_all": len(rs), "single": len(rs) - len(use),
                           "phases": {k: ph[k] for k in PHASES if k in ph}, "phase_sum": summarize(ph),
                           "up": ds.count("상향"), "down": ds.count("하향"), "flat": ds.count("유지"),
                           "breadth": None if breadth is None else round(breadth, 2),
                           "median": round(statistics.median(pcts), 1) if pcts else None, "change": change, "trend": trend,
                           "signal": signal, "enough": n >= MIN_N, "codes": [r["code"] for r in rs]})
    industries.sort(key=lambda x: (not x["enough"], -(x["breadth"] if x["breadth"] is not None else -9), -x["n"]))
    for r in companies:
        r.pop("by_month", None)
    import datetime as _dt
    partial = last_month == _dt.date.today().strftime("%Y-%m")
    return {"available": True, "target_year": target, "months": months, "last_month": last_month, "partial": partial,
            "phases": PHASES, "bar": BAR, "step": STEP, "lean": LEAN, "signal_n": SIGNAL_N,
            "params": {"up": UP, "down": DOWN, "min_n": MIN_N, "shift": SHIFT},
            "companies": companies, "industries": industries,
            "note": (f"{target}E 영업이익 컨센서스 3개월 수정률(월말 기준, 원래 값) · 상향 +{UP:g}% 이상 · 하향 {DOWN:g}% 이하 · "
                     f"업종 확산 지수 = (상향 − 하향) ÷ 회사 수 · {MIN_N}곳 미만 업종은 참고만 · 앱 DB 회사끼리(시장 전체 아님)")}
