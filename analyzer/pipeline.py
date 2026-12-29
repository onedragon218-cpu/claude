"""수집 계획 → 빠진 것만 수집 → 저장 → 지표 계산 → 검증.

핵심 규칙
- DB에 이미 있는 값은 다시 수집하지 않는다(5-2).
- 확인했는데 자료가 없던 항목은 TTL 동안 다시 묻지 않는다(반복 검색 방지).
- 정정 공시가 새로 보이면 그 연도만 STALE로 바꾸고 그 보고서만 다시 받는다(5-6).
"""
import glob
import json
import os
import re
import statistics

from . import config, db
from .collectors import dart, fnguide, manual, naver, prices, wisereport

CORE_ACC = ["acc_revenue", "acc_op", "acc_ni_owner", "acc_eq_owner", "acc_eq", "acc_liab", "acc_eps_basic"]
XBRL_ONLY_KEYS = ["acc_lease_xbrl"]   # XBRL 주석에서만 나오는 계정
ACC_UNIT = {k: ("원" if k != "acc_eps_basic" else "원/주") for k in dart.ALL_KEYS + XBRL_ONLY_KEYS}
RAW_DIR = os.path.join(config.DATA_DIR, "raw")


class Stats:
    """이번 실행에서 실제로 밖에 요청한 횟수와 재사용 개수를 센다."""

    def __init__(self):
        self.requests = {}
        self.reused = 0
        self.new = 0
        self.changed = 0
        self.notes = []
        self.timing = {}

    def req(self, src):
        self.requests[src] = self.requests.get(src, 0) + 1

    def put(self, res):
        if res == "new":
            self.new += 1
        elif res == "changed":
            self.changed += 1

    def as_dict(self):
        return {"requests": self.requests, "total_requests": sum(self.requests.values()), "reused_facts": self.reused,
                "new_facts": self.new, "changed_facts": self.changed, "notes": self.notes, "timing": self.timing}


# ---------------------------------------------------------------- 저장(ingest)

def ingest_statement(conn, code, d, fs_div="CFS", via="OpenDART API", stats=None):
    """DART 재무제표 응답을 관측값으로 저장하고, 연도별 대표값(facts)을 다시 고른다."""
    p = dart.parse_statement(d, fs_div)
    m = p["meta"]
    if not p["values"]:
        return 0
    # 같은 보고서를 다시 해석하면(해석 규칙 버전이 바뀜) 그 보고서의 예전 해석값을 지우고 새로 넣음(2026-11-28).
    # 예전엔 INSERT OR IGNORE라 잘못 해석된 값(예: 총포괄손익 귀속 줄을 지배순이익으로)이 고쳐지지 않고 남았음. XBRL 주석 값은 그대로 둠
    keys = sorted(dart.ALL_KEYS)
    conn.execute(f"DELETE FROM observations WHERE stock_code=? AND source='DART' AND source_ref=? AND (col IS NULL OR col NOT IN ('XBRL주석','원문주석')) "
                 f"AND metric IN ({','.join('?' * len(keys))})", [code, m["rcept_no"]] + keys)
    for (y, period, key, v, col) in p["values"]:
        db.add_observation(conn, code, y, key, v, period=period, unit=ACC_UNIT[key], basis=fs_div, source="DART",
                           source_ref=m["rcept_no"], report_year=m["bsns_year"], col=col)
    conn.execute("INSERT OR IGNORE INTO disclosures VALUES (?,?,?,?,?,?,?,?)",
                 (m["rcept_no"], code, f"{dart.REPRT_NAME[m['reprt_code']]} ({m['bsns_year']})", m["rcept_no"][:8],
                  m["bsns_year"], m["reprt_code"], 0, db.now()))
    years = sorted({(y, period) for (y, period, *_r) in p["values"]})
    for (y, period) in years:
        select_facts(conn, code, y, period, via=via, stats=stats)
    conn.commit()
    return len(p["values"])


def select_facts(conn, code, y, period, via=None, stats=None):
    """같은 연도·계정의 여러 관측값 중 대표값을 고른다.
    1순위: 그 연도 자신의 보고서(정정 공시가 있으면 가장 최근 접수번호)
    2순위: 그 연도를 처음으로 담은 후속 보고서(원래 숫자에 가장 가까움)"""
    # 2026-11-28 전수 점검 A3·A4: 계정마다 '가장 최근 보고서'를 따로 고르면, 어떤 계정은 그 보고서에 없어서 다른 보고서 값이 섞였음
    # (예: 지배순이익은 2년 뒤 보고서, 당기순이익은 1년 뒤 보고서 → 지배 + 비지배 ≠ 당기순이익). 그 해의 기준 보고서를 하나 정하고
    # (매출·당기순이익·자산이 실린 가장 최근 보고서) 모든 계정을 그 보고서에서 먼저 찾음. 그 보고서에 없는 계정만 계정별로 고름
    # 기준 보고서 = 핵심 계정(매출·당기순이익·자산·부채·자본)이 **가장 많이** 실린 보고서 중 가장 최근 것(2026-11-29: 최근 보고서에 일부만 있으면
    # 나머지가 다른 보고서에서 와서 자산 ≠ 부채 + 자본이 됐음 — SFA 2017)
    CORE = ("acc_revenue", "acc_ni", "acc_assets", "acc_liab", "acc_eq", "acc_ni_owner", "acc_eq_owner")   # 지배 줄도 셈(2026-11-30: 전전기 열처럼 귀속 줄이 빈 보고서를 고르지 않게)
    cnt = {}
    for k in CORE:
        for o in db.observations(conn, code, y, k, period):
            if o["source"] == "DART" and o["report_year"] is not None and (o["col"] or "") not in ("XBRL주석", "원문주석"):
                c = cnt.setdefault(o["source_ref"], [0, o["report_year"]])
                c[0] += 1
    base_ref = max(cnt, key=lambda r: (cnt[r][0], cnt[r][1], r)) if cnt else None
    for key in dart.ALL_KEYS + XBRL_ONLY_KEYS:
        # 대표값은 DART 원본에서만 고른다(WiseReport 등 다른 출처는 교차 검증용 관측값)
        obs = [o for o in db.observations(conn, code, y, key, period) if o["source"] == "DART" and o["report_year"] is not None]
        if not obs:
            cur = db.current_fact(conn, code, y, key, period)
            if cur is not None and cur["source"] == "DART" and cur["value"] is not None and key in dart.ALL_KEYS:
                # 다시 해석해 보니 원본에 그 값이 없음(예전 해석이 잘못 잡은 줄) → 추측하지 않고 결측
                db.put_fact(conn, code, y, key, None, period=period, unit=cur["unit"], basis=cur["basis"], source="DART",
                            source_ref=cur["source_ref"], status="UNVERIFIED",
                            status_note="원본 재해석에서 값을 찾지 못함(예전 값은 다른 줄을 잘못 읽은 것일 수 있어 지움)",
                            change_reason="원본 재해석", clear=True)
            continue
        # 2026-11-28 사용자 결정 '가': 그 해를 담은 **가장 최근 보고서**의 값(나중에 고쳐 실은 숫자 — 중단사업·합병 등을 반영해 다음 해와 같은 기준).
        # 처음 보고한 숫자는 관측값으로 남기고, 다르면 메모에 함께 적음. 예전엔 그해 자신의 보고서(처음 보고한 숫자)를 썼음
        in_base = [o for o in obs if o["source_ref"] == base_ref]
        if in_base:
            best = max(in_base, key=lambda o: {"XBRL주석": 1, "원문주석": 0}.get(o["col"] or "", 2))   # 본문 > XBRL 주석 > 원문 주석 표
        elif key in ("acc_ni_owner", "acc_ni_nci") and base_ref is not None:
            # 지배·비지배 순이익은 당기순이익과 같은 보고서에서만(다른 보고서 값을 섞으면 합이 안 맞음 — 이노션 2020, LX하우시스 2016).
            # 기준 보고서에 없으면 비워 두고, 비지배지분이 없는 회사면 계산 단계에서 당기순이익으로 채움
            cur = db.current_fact(conn, code, y, key, period)
            if cur is not None and cur["value"] is not None and cur["source"] == "DART":
                db.put_fact(conn, code, y, key, None, period=period, unit=cur["unit"], basis=cur["basis"], source="DART", source_ref=base_ref,
                            status="UNVERIFIED", status_note="기준 보고서(당기순이익이 실린 보고서)에 이 줄이 없어 다른 보고서 값을 쓰지 않음",
                            change_reason="한 해는 한 보고서", clear=True)
            continue
        else:
            latest_year = max(o["report_year"] for o in obs)
            best = max([o for o in obs if o["report_year"] == latest_year], key=lambda o: o["source_ref"])
        own = [o for o in obs if o["report_year"] == y]
        first = max(own, key=lambda o: o["source_ref"]) if own else \
            max([o for o in obs if o["report_year"] == min(x["report_year"] for x in obs)], key=lambda o: o["source_ref"])
        note = None
        if best["report_year"] != y:
            note = f"{best['report_year']}년 보고서의 {best['col']} 열(나중에 고쳐 실은 숫자)"
            if first["source_ref"] != best["source_ref"] and best["value"] is not None and first["value"] is not None and \
                    abs(first["value"] - best["value"]) > max(abs(best["value"]) * 0.005, 1):
                note += f" · 처음 보고한 숫자 {first['value']:,.0f}({first['report_year']}년 보고서)"
        cur = db.current_fact(conn, code, y, key, period)
        reason = None
        status = "UNVERIFIED"
        if cur is not None and cur["source_ref"] != best["source_ref"] and cur["value"] is not None:
            same_report = conn.execute("SELECT 1 FROM disclosures WHERE rcept_no=? AND report_year=?",
                                       (cur["source_ref"], best["report_year"])).fetchone()
            if same_report and best["source_ref"] > cur["source_ref"]:
                reason, status = "정정 공시 반영", "CORRECTED"
            else:
                reason = "당해 보고서 원본으로 교체" if best["report_year"] == y else "대표값 출처 변경"
        res = db.put_fact(conn, code, y, key, best["value"], period=period, unit=best["unit"], basis=best["basis"],
                          data_type="ACTUAL" if period == "FY" else "PARTIAL", source="DART",
                          source_ref=best["source_ref"],
                          source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={best['source_ref']}",
                          as_of=_period_end(y, period), status=status,
                          status_note=(note or "") + (f" · 수집 경로: {via}" if via else ""), change_reason=reason)
        if res == "same" and cur is not None and cur["status"] == "STALE":
            db.set_status(conn, cur["id"], "UNVERIFIED", "재수집 결과 기존 값과 같음 → 재검증 대기")
        if stats:
            stats.put(res)


def _period_end(y, period):
    return {"FY": f"{y}-12-31", "H1": f"{y}-06-30", "Q1": f"{y}-03-31", "Q3": f"{y}-09-30"}.get(period)


def ingest_shares(conn, code, year, parsed, stats=None, period="FY"):
    """period='FY'면 연말, 'Q1'·'H1'·'Q3'면 그해 분기말 주식 수(2026-12-07 v4.2 A1: 지금 시가총액은 가장 최근 분기말 주식 수로 — 합병·증자 반영)"""
    ref = parsed.get("rcept_no")
    for k, metric in (("common", "shares_common"), ("pref", "shares_pref"),
                      ("treasury_common", "treasury_common"), ("treasury_pref", "treasury_pref")):
        if k in parsed:
            r = db.put_fact(conn, code, year, metric, parsed[k], period=period, unit="주", basis="-", source="DART", source_ref=ref,
                            source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={ref}", as_of=_period_end(year, period),
                            status_note="DART 주식의 총수 현황" + ("" if period == "FY" else f"({period}말)"))
            if r == "same":
                cur = db.current_fact(conn, code, year, metric, period)
                if cur is not None and cur["status"] == "STALE":
                    db.set_status(conn, cur["id"], "UNVERIFIED", "재수집 결과 기존 값과 같음")
            if stats:
                stats.put(r)
    conn.commit()


def ingest_prices(conn, code, pdata, base_year, stats=None):
    """반환: 이미 있던 연말 수정주가가 0.5% 넘게 바뀐 해 목록 — 새 분할·증자로 과거 수정주가가 바뀐 것(그러면 10년 기록을 다시 받아 기준을 맞춤)"""
    ye = prices.year_end(pdata["rows"])
    changed = []
    for y, (d, c, note) in ye.items():
        date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        if y < base_year:
            if int(d[4:]) < 1220:      # 연말 거래일이 아니면 연말 종가로 쓰지 않는다
                continue
            cur = db.current_fact(conn, code, y, "price_close")
            if cur is not None and cur["value"] and cur["source"] == pdata["source"] and abs(c / cur["value"] - 1) > 0.005:
                changed.append(y)
            r = db.put_fact(conn, code, y, "price_close", c, unit="원", basis=pdata["basis"], source=pdata["source"],
                            source_ref=pdata["ref"], as_of=date, status_note=note)
        elif y == base_year:
            r = db.put_fact(conn, code, y, "price_close", c, period="ASOF", unit="원", basis=pdata["basis"],
                            source=pdata["source"], source_ref=f"{pdata['ref']} @{date}", as_of=date,
                            data_type="PARTIAL", status_note=note or "분석 기준일 주가",
                            change_reason="기준일 주가 갱신")
        else:
            continue
        if stats:
            stats.put(r)
    conn.commit()
    return changed


def ingest_consensus(conn, code, items, provider, as_of, source_ref):
    n = 0
    for it in items:
        n += db.add_consensus(conn, code, it["target_year"], it["metric"], it["value"], provider=provider,
                              as_of=it.get("as_of", as_of), unit=it.get("unit"), broker=it.get("broker", "(평균)"),
                              n_estimates=it.get("n_estimates"), basis=it.get("basis", "연결"),
                              source_ref=it.get("source_ref", source_ref))
    conn.commit()
    return n


def save_raw(code, d):
    """받은 DART 응답 원본을 data/raw/<종목코드>/ 에 보관한다. 해석 규칙이 바뀌면 네트워크 없이 다시 해석한다."""
    lst = d.get("list") or []
    if not lst:
        return
    folder = os.path.join(RAW_DIR, code)
    os.makedirs(folder, exist_ok=True)
    fn = os.path.join(folder, f"dart_{lst[0]['bsns_year']}_{lst[0]['reprt_code']}_CFS_{lst[0]['rcept_no']}.json")
    with open(fn, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))


def reparse_cached(conn, code, stats=None):
    """해석기 버전이 바뀌었으면 보관된 원본(seed + data/raw)을 다시 해석해 새 계정을 채운다(외부 요청 없음)."""
    key = f"{code}:v{dart.PARSER_VERSION}"
    if db.last_fetch(conn, "parse", key):
        return 0
    files = sorted(glob.glob(os.path.join(config.SEED_DIR, code, "dart_*_CFS*.json")) +
                   glob.glob(os.path.join(RAW_DIR, code, "dart_*_CFS*.json")))
    n = 0
    for f in files:
        with open(f, encoding="utf-8") as fh:
            n += ingest_statement(conn, code, json.load(fh), "CFS", via="보관 원본 재해석", stats=stats)
    db.log_fetch(conn, "parse", key, code, True, n, f"{len(files)}개 원본 재해석")
    return n


def import_seed(conn, code, base_year, stats=None):
    """analyzer/seed/<종목코드>/ 의 저장 원본(DART 응답 JSON, 시세 JSON, 컨센서스 CSV)을 가져온다."""
    folder = os.path.join(config.SEED_DIR, code)
    n = 0
    meta = os.path.join(folder, "company.json")
    if os.path.exists(meta):
        m = json.load(open(meta, encoding="utf-8"))
        db.ensure_company(conn, code, m.get("name"), m.get("corp_code"))
        if m.get("induty_code"):
            db.set_induty(conn, code, m["induty_code"])
    for f in sorted(glob.glob(os.path.join(folder, "dart_*_CFS.json"))):
        n += ingest_statement(conn, code, json.load(open(f, encoding="utf-8")), "CFS",
                              via="OpenDART 응답 저장본(PlayMCP opendart 경유)", stats=stats)
    for f in sorted(glob.glob(os.path.join(folder, "prices_*.json"))):
        ingest_prices(conn, code, prices.import_kis_json(f), base_year, stats=stats)
    for f in sorted(glob.glob(os.path.join(folder, "consensus_*.csv"))):
        n += ingest_consensus(conn, code, manual.read_consensus_csv(f), "manual", None, f)
    db.log_fetch(conn, "seed", code, code, True, n, folder)
    return n


# ---------------------------------------------------------------- 수집 계획
def plan(conn, code, P):
    """분석에 필요한 항목 중 DB에 없는 것만 돌려준다."""
    fm = db.fact_map(conn, code)
    need = {"statement_years": [], "share_years": [], "price_years": [], "interim": False,
            "asof_price": False, "consensus": False}
    years = [P["past"][0] - 1] + P["past"]          # 첫해 ROE 계산용 전년 자본 포함
    for y in years:
        keys = ["acc_eq_owner"] if y == years[0] else CORE_ACC
        if any(fm.get((y, k)) is None or fm[(y, k)]["value"] is None or fm[(y, k)]["status"] == "STALE" for k in keys):
            need["statement_years"].append(y)
    for y in P["past"]:
        if fm.get((y, "shares_common")) is None or fm[(y, "shares_common")]["status"] == "STALE":
            need["share_years"].append(y)
        if fm.get((y, "price_close")) is None:
            need["price_years"].append(y)
    cur = P["current"]
    have_interim = [r["period"] for r in conn.execute(
        "SELECT DISTINCT period FROM facts WHERE stock_code=? AND fiscal_year=? AND period IN ('Q1','H1','Q3') "
        "AND is_current=1", (code, cur))]
    need["interim"] = "Q3" not in have_interim
    have_sh = [r["period"] for r in conn.execute(
        "SELECT DISTINCT period FROM facts WHERE stock_code=? AND fiscal_year=? AND metric='shares_common' AND period IN ('Q1','H1','Q3') "
        "AND is_current=1", (code, cur))]
    need["interim_shares"] = "Q3" not in have_sh       # 올해 분기말 주식 수(지금 시가총액용, v4.2 A1)
    need["asof_price"] = not db.fetched_recently(conn, "price", f"{code}:asof", config.TTL_DAYS["price_asof"], ok_only=True) and \
        _asof_age(conn, code, cur) != 0
    need["consensus"] = not db.fetched_recently(conn, "consensus", code, config.TTL_DAYS["consensus"], ok_only=True) and \
        not db.fetched_recently(conn, "consensus_none", code, config.TTL_DAYS["consensus"], ok_only=True)   # 증권사 추정치가 없는 회사는 7일에 한 번만 다시 확인
    return need


def _asof_age(conn, code, cur):
    import datetime as dt
    r = db.current_fact(conn, code, cur, "price_close", "ASOF")
    if r is None or not r["as_of"]:
        return None
    return (dt.date.today() - dt.date.fromisoformat(r["as_of"])).days


def collect(conn, code, P, stats, offline=False, fresh=False):
    """빠진 항목만 수집한다. offline=True면 바깥 요청 없이 DB만 사용."""
    need = plan(conn, code, P)
    if fresh:   # 사용자가 '지금 새로 받기'를 고른 경우: 컨센서스·기준일 주가는 기한과 관계없이 받는다
        need["consensus"] = True
        need["asof_price"] = True
    stats.notes.append("수집 필요 항목: " + json.dumps({k: v for k, v in need.items() if v}, ensure_ascii=False))
    if offline:
        import_seed_news(conn, code)
        return need
    corp = None
    has_key = dart.has_key()
    if not has_key:
        stats.notes.append("DART_API_KEY 없음 → DART 수집(공시 점검·사업보고서·주식 수·분기 실적) 건너뜀")

    def _corp():
        nonlocal corp
        if corp is None:
            row = conn.execute("SELECT corp_code FROM companies WHERE stock_code=?", (code,)).fetchone()
            if row and row["corp_code"]:
                corp = row["corp_code"]
            else:
                stats.req("DART")
                info = dart.corp_code(code)
                corp = info["corp_code"]
                db.ensure_company(conn, code, info["name"], corp)
        return corp

    # 1) 신규·정정 공시 점검(하루 1번)
    try:
        if has_key and not db.fetched_recently(conn, "dart_disclosures", code, config.TTL_DAYS["dart_disclosures"]):
            stats.req("DART")
            lst = dart.fetch_disclosures(_corp(), f"{P['past'][0]}0101")
            stale_years = check_disclosures(conn, code, lst)
            db.log_fetch(conn, "dart_disclosures", code, code, True, len(lst))
            for y in stale_years:
                if y not in need["statement_years"]:
                    need["statement_years"].append(y)
                stats.notes.append(f"{y}년 정정 공시 발견 → 해당 연도만 다시 수집")
    except dart.DartUnavailable as e:
        stats.notes.append(f"공시 목록 점검 건너뜀: {e}")

    # 1-2) 업종코드(업종 평균 기준선용): DART 기업개황에서 한 번만
    try:
        row = conn.execute("SELECT induty_code FROM companies WHERE stock_code=?", (code,)).fetchone()
        if has_key and (row is None or not row["induty_code"]) and \
                not db.fetched_recently(conn, "dart_company", code, config.TTL_DAYS["dart_report_missing"]):
            stats.req("DART")
            info = dart.get_json("company.json", corp_code=_corp())
            if info.get("induty_code"):
                db.set_induty(conn, code, info["induty_code"])
                db.ensure_company(conn, code, info.get("stock_name") or info.get("corp_name"))
            db.log_fetch(conn, "dart_company", code, code, bool(info.get("induty_code")), 1)
    except dart.DartUnavailable as e:
        stats.notes.append(f"업종코드 미확보: {e}")

    # 2) 빠진 연도의 사업보고서
    for y in (need["statement_years"] if has_key else []):
        key = f"{code}:{y}:11011"
        if db.fetched_recently(conn, "dart_report", key, config.TTL_DAYS["dart_report_missing"]):
            continue
        try:
            stats.req("DART")
            d = dart.fetch_statement(_corp(), y, "11011")
            save_raw(code, d)
            n = ingest_statement(conn, code, d, stats=stats)
            db.log_fetch(conn, "dart_report", key, code, n > 0, n, d.get("message"))
        except dart.DartUnavailable as e:
            db.log_fetch(conn, "dart_report", key, code, False, 0, str(e))
            stats.notes.append(f"{y} 사업보고서 미확보: {e}")
            if "API_KEY" in str(e) or "접속 실패" in str(e):
                break
        except Exception as e:             # noqa: BLE001 — 깨진 보관 파일 등: 그해 이유만 남기고 다음 해 계속(2026-12-05)
            why(y, per, f"XBRL 원본({rc}) 읽기 오류: {type(e).__name__}: {str(e)[:80]}")

    # 3) 연말 주식 수
    for y in (need["share_years"] if has_key else []):
        key = f"{code}:{y}"
        if db.fetched_recently(conn, "dart_shares", key, config.TTL_DAYS["dart_report_missing"]):
            continue
        try:
            stats.req("DART")
            parsed = dart.parse_shares(dart.fetch_shares(_corp(), y))
            if parsed.get("common"):
                ingest_shares(conn, code, y, parsed, stats)
            db.log_fetch(conn, "dart_shares", key, code, bool(parsed.get("common")), len(parsed))
        except dart.DartUnavailable as e:
            db.log_fetch(conn, "dart_shares", key, code, False, 0, str(e))
            stats.notes.append(f"{y} 주식 수 미확보: {e}")
            break

    # 3-2) 올해 분기말 주식 수(최신 보고서부터, 2026-12-07 v4.2 A1) — 지금 시가총액이 지난 연말 주식 수에 머물면 합병·증자 뒤 틀림
    if need.get("interim_shares") and has_key:
        have_sh = {r["period"] for r in conn.execute("SELECT DISTINCT period FROM facts WHERE stock_code=? AND fiscal_year=? AND "
                                                      "metric='shares_common' AND is_current=1", (code, P["current"]))}
        for reprt in ("11014", "11012", "11013"):
            per = dart.REPRT_PERIOD[reprt]
            if per in have_sh:
                break                       # 이미 있는 가장 최근 분기보다 옛 보고서는 받지 않음
            key = f"{code}:{P['current']}:{reprt}"
            if db.fetched_recently(conn, "dart_shares_q", key, config.TTL_DAYS["dart_report_missing"]):
                continue
            try:
                stats.req("DART")
                parsed = dart.parse_shares(dart.fetch_shares(_corp(), P["current"], reprt))
                if parsed.get("common"):
                    ingest_shares(conn, code, P["current"], parsed, stats, period=per)
                db.log_fetch(conn, "dart_shares_q", key, code, bool(parsed.get("common")), len(parsed))
                if parsed.get("common"):
                    break
            except dart.DartUnavailable as e:
                db.log_fetch(conn, "dart_shares_q", key, code, False, 0, str(e))
                stats.notes.append(f"{P['current']} 분기말 주식 수 미확보: {e}")
                break

    # 4) 현재 연도 분기·반기 실적(최신 보고서부터)
    if need["interim"] and has_key:
        for reprt in ("11014", "11012", "11013"):
            key = f"{code}:{P['current']}:{reprt}"
            if db.fetched_recently(conn, "dart_report", key, config.TTL_DAYS["dart_report_missing"]):
                continue
            try:
                stats.req("DART")
                d = dart.fetch_statement(_corp(), P["current"], reprt)
                save_raw(code, d)
                n = ingest_statement(conn, code, d, stats=stats)
                db.log_fetch(conn, "dart_report", key, code, n > 0, n, d.get("message"))
                if n > 0:
                    break
            except dart.DartUnavailable as e:
                db.log_fetch(conn, "dart_report", key, code, False, 0, str(e))
                stats.notes.append(f"{P['current']} {dart.REPRT_NAME[reprt]} 미확보: {e}")
                break

    # 4-2) 감가상각비·무형자산상각비·리스부채: 재무제표 본문에 없는 연도만 XBRL 원본(주석)에서 보충
    if has_key:
        try:
            ensure_xbrl(conn, code, P, stats)
        except dart.DartUnavailable as e:
            stats.notes.append(f"XBRL 원본 미확보: {e}")
        try:                          # XBRL로도 못 채운 과거 연도: 사업보고서 원문 주석 표(2026-12-06)
            ensure_doc_da(conn, code, P, stats, allow_fetch=True)
        except Exception as e:        # noqa: BLE001 — 보조 자료라 실패해도 분석은 계속
            stats.notes.append(f"원문 주석 보충 실패: {type(e).__name__}: {e}")

    # 4-3) 신종자본증권 발행 공시(회차·금리·스텝업·콜·상환 대상) — 재무상태표에 신종자본증권이 있는 회사만(2026-12-07)
    if has_key:
        try:
            ensure_hybrid(conn, code, stats, corp_fn=_corp, allow_fetch=True)
        except Exception as e:        # noqa: BLE001 — 보조 자료라 실패해도 분석은 계속
            stats.notes.append(f"신종자본증권 공시 수집 실패: {type(e).__name__}: {e}")

    # 5-0) 10년 연말 주가 — 키움 한 출처로 수정주가·수정 전 가격을 함께(2026-11-28 전수 점검 C1·C3). 한 달마다, 또는 수정 전 가격이 빠진 해가 있으면
    if not offline and price_history_due(conn, code, P):
        refresh_price_history(conn, code, P, stats)

    # 5) 주가: 빠진 연말 종가 또는 기준일 주가
    if need["price_years"] or need["asof_price"]:
        got = False
        from .collectors import kiwoom
        if not offline and kiwoom.find_cli():      # 1순위: 키움 수정주가 일봉(키움 CLI가 있을 때, 조회만)
            try:
                stats.req("Kiwoom")
                old_years = [y for y in need["price_years"] if y < P["current"] - 2]
                pages = min(6, 2 + (P["current"] - min(old_years)) // 2) if old_years else 1     # 한 쪽 약 600거래일
                import datetime as _d
                pdata = kiwoom.daily(code, _d.date.today().strftime("%Y%m%d"), pages=pages)
                if ingest_prices(conn, code, pdata, P["current"], stats):
                    refresh_price_history(conn, code, P, stats)     # 새 분할·증자로 과거 수정주가가 바뀜 → 10년을 한 기준으로
                db.log_fetch(conn, "price", f"{code}:asof", code, True, len(pdata["rows"]), "키움")
                db.log_fetch(conn, "kiwoom_daily", code, code, True, len(pdata["rows"]))
                got = True
            except kiwoom.KiwoomUnavailable as e:
                if not isinstance(e, kiwoom.KiwoomPaused):
                    db.log_fetch(conn, "kiwoom_daily", code, code, False, 0, str(e)[:200])
                stats.notes.append(f"키움 주가 실패 → 네이버로: {e}")
        if not got:
            try:
                stats.req("Naver")
                pdata = prices.fetch_naver_daily(code, count=260 * (len(P["past"]) + 2))
                ingest_prices(conn, code, pdata, P["current"], stats)
                db.log_fetch(conn, "price", f"{code}:asof", code, True, len(pdata["rows"]))
            except prices.PriceUnavailable as e:
                db.log_fetch(conn, "price", f"{code}:asof", code, False, 0, str(e))
                stats.notes.append(f"주가 미확보: {e}")

    # 6) 컨센서스: OpenDART에는 컨센서스가 없다. WiseReport(네이버 기업정보, 3년) → FnGuide → 네이버 금융 순서로 시도.
    #    성공한 뒤 7일 동안은 다시 받지 않고, 실패하면 다음 실행 때 다시 시도한다. 시점별로 새 스냅숏을 쌓는다.
    if need["consensus"]:
        got, errs = 0, []
        for name, mod in (("WiseReport", wisereport), ("FnGuide", fnguide), ("Naver", naver)):
            try:
                stats.req(name)
                res = mod.fetch(code)
                url, items = res[0], res[1]
                if name == "WiseReport" and len(res) > 2:
                    record_cross_check(conn, code, res[2], url)
                if not items:
                    raise mod.ConsensusUnavailable("표는 읽었지만 추정치(E) 열이 없음")
                n = ingest_consensus(conn, code, items, name, db.today(), url)
                db.log_fetch(conn, "consensus_src", f"{code}:{name}", code, True, len(items), f"새 {n}건")
                got += len(items)
                stats.notes.append(f"컨센서스 {name}: {len(items)}건(새로 저장 {n}건, 대상 연도 "
                                   f"{sorted({i['target_year'] for i in items})})")
                break
            except mod.ConsensusUnavailable as e:
                errs.append(f"{name}: {e}")
                db.log_fetch(conn, "consensus_src", f"{code}:{name}", code, False, 0, str(e))
        no_est = not got and any(e.startswith("WiseReport: 표는 읽었지만 추정치(E)") or e.startswith("FnGuide: 표는 읽었지만 추정치(E)") for e in errs)
        db.log_fetch(conn, "consensus", code, code, got > 0, got, "; ".join(errs) or None)
        if no_est:      # 사이트는 읽혔는데 추정치 열이 없음 = 이 회사를 추정하는 증권사가 없음(실패 아님) → 7일 뒤 다시 확인
            db.log_fetch(conn, "consensus_none", code, code, True, 1, "증권사 추정치 없음(표에 추정치 열·값 없음)")
            stats.notes.append("컨센서스: 이 회사를 추정하는 증권사가 없음(WiseReport·FnGuide 표에 추정치 없음) — 7일 뒤 다시 확인")
        elif not got:
            stats.notes.append("컨센서스 미확보(다음 실행 때 다시 시도): " + " / ".join(errs))

    # 6-2) FnGuide Financial Highlight 연간: ROE·ROA 추정 3년(+실적 ROA·ROE — 앱 계산과 맞춰 보기용). 7일에 한 번(2026-11-25)
    if not db.fetched_recently(conn, "fg_highlight", code, config.TTL_DAYS["consensus"], ok_only=True):
        try:
            stats.req("FnGuide")
            url, est, act = fnguide.fetch_highlight(code)
            n = ingest_consensus(conn, code, est, "FnGuide 하이라이트", db.today(), url) if est else 0
            for y, v in act.items():
                for k, val in v.items():
                    db.add_observation(conn, code, y, f"{k}_fnguide", val, unit="%", basis="연결", source="FnGuide",
                                       source_ref=url, report_year=y, col="Financial Highlight")
            conn.commit()
            db.log_fetch(conn, "fg_highlight", code, code, True, len(est) + len(act), None if est else "추정치 없음(실적만)")
        except fnguide.ConsensusUnavailable as e:
            db.log_fetch(conn, "fg_highlight", code, code, False, 0, str(e)[:200])

    # 7) 컨센서스 추이(상향·하향 확인용): 올해~내후년 매출·영업이익(+EPS·목표주가) 월별 값. 7일에 한 번.
    if not db.fetched_recently(conn, "consensus_hist", code, config.TTL_DAYS["consensus_hist"], ok_only=True):
        try:
            years = [P["current"]] + list(P["future"])
            for _ in range(len(years) * 2):
                stats.req("WiseReport")
            urls, rows = wisereport.history_rows(code, years)
            n = db.add_consensus_history(conn, code, rows, urls[0] if urls else None)
            ok = any(r[3] is not None and r[0] for r in rows)
            db.log_fetch(conn, "consensus_hist", code, code, ok, n, None if ok else "추이 자료 없음")
            stats.notes.append(f"컨센서스 추이: 새로 저장 {n}건(대상 {years})")
        except wisereport.ConsensusUnavailable as e:
            db.log_fetch(conn, "consensus_hist", code, code, False, 0, str(e))
            stats.notes.append(f"컨센서스 추이 미확보(다음 실행 때 다시 시도): {e}")

    # 8) 사업부 분석(화면 L): 주요제품 매출구성 → 공시 제목 → 뉴스 제목
    collect_business(conn, code, stats, has_key, _corp)
    # 9) 가치 5방법(화면 O): 최근 사업보고서 XBRL 주석(토지·건물·이자비용·만기) 보관
    try:
        from . import value5
        value5.collect(conn, code, stats, has_key)
    except Exception as e:      # noqa: BLE001
        stats.notes.append(f"가치 5방법 주석 수집 건너뜀: {e}")
    return need


def import_seed_news(conn, code):
    """analyzer/seed/<코드>/news_titles.tsv (날짜<TAB>제목) → news 표. 이미 있으면 건너뛴다(오프라인에서도 동작)."""
    f = os.path.join(config.SEED_DIR, code, "news_titles.tsv")
    if not os.path.exists(f):
        return 0
    items = []
    with open(f, encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and parts[0][:4].isdigit():
                items.append({"published": parts[0], "title": parts[1]})
    return db.add_news(conn, code, items, "KIS 뉴스 제목(Claude 연결로 수집, 2026-11-05)", "seed")


def collect_business(conn, code, stats, has_key=False, corp_fn=None):
    import datetime as _dt
    from . import segments
    from .collectors import news
    import_seed_news(conn, code)
    if not db.fetched_recently(conn, "segments", code, config.TTL_DAYS["segments"], ok_only=True):
        try:
            stats.req("WiseReport")
            url, as_of, rows = wisereport.products(code)
            n = db.add_segments(conn, code, as_of or db.today()[:7], [(nm, pct, None, "%", None) for nm, pct in rows],
                                "WiseReport 주요제품 매출구성", url)
            db.log_fetch(conn, "segments", code, code, True, n)
        except wisereport.ConsensusUnavailable as e:
            db.log_fetch(conn, "segments", code, code, False, 0, str(e))
            stats.notes.append(f"사업부 구성 미확보: {e}")
    try:                                   # 키움 종목정보·투자자별 순매수(키움 CLI가 있을 때, 하루 1번, 조회만)
        from . import kiwoom_store
        kiwoom_store.collect(conn, code, stats)
    except Exception as e:                 # noqa: BLE001
        stats.notes.append(f"키움 자료 미확보: {type(e).__name__}")
    try:                                   # 회사 정의(WiseReport 기업개요 30일마다 · DART 사업보고서 「사업의 내용」 새 보고서마다)
        from . import profile
        profile.collect(conn, code, has_key, stats)
    except Exception as e:                 # noqa: BLE001
        stats.notes.append(f"회사 정의 미확보: {type(e).__name__}")
    today = _dt.date.today()
    since = today - _dt.timedelta(days=365)
    if has_key and corp_fn and not db.fetched_recently(conn, "dart_events", code, config.TTL_DAYS["dart_events"], ok_only=True):
        try:
            got = 0
            for ty, kind in (("B", "주요사항"), ("I", "거래소공시")):
                stats.req("OpenDART")
                lst = dart.fetch_disclosures(corp_fn(), since.strftime("%Y%m%d"), pblntf_ty=ty, max_pages=3)
                got += db.add_events(conn, code, [{"rcept_no": d["rcept_no"], "rcept_dt": d["rcept_dt"],
                                                   "title": (d.get("report_nm") or "").strip(),
                                                   "link": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + d["rcept_no"]}
                                                  for d in lst], kind)
            db.log_fetch(conn, "dart_events", code, code, True, got)
        except Exception as e:      # 공시 제목은 보조 자료라 실패해도 분석을 멈추지 않는다
            db.log_fetch(conn, "dart_events", code, code, False, 0, str(e)[:200])
    try:                                   # 주식분할·소각 공시 원문(주식 수 보정 · 2026-12-08 A1)
        ensure_share_events(conn, code, stats, allow_fetch=True, corp_fn=corp_fn if has_key else None)
    except Exception as e:                 # noqa: BLE001
        stats.notes.append(f"주식분할·소각 공시 읽기 실패: {type(e).__name__}: {e}")
    try:                                   # 지역별·제품별 매출(최근 정기보고서 원문 · 2026-12-09 N8·A10)
        ensure_sales_mix(conn, code, stats)
    except Exception as e:                 # noqa: BLE001
        stats.notes.append(f"지역별·제품별 매출 읽기 실패: {type(e).__name__}: {e}")
    collect_news(conn, code, stats)


def _news_done(conn, code, q, n):
    """검색어마다 마지막으로 다 받은 때 한 줄만 둠(막혀서 중간에 멈추면 남은 검색어부터 이어 받으려고)"""
    key = f"{code}:{q}"
    conn.execute("DELETE FROM fetch_log WHERE source='news_q' AND key=?", (key,))
    db.log_fetch(conn, "news_q", key, code, True, max(1, n))


def _news_start(conn, code, q, name, since):
    """이 검색어를 어느 날짜부터 받을지: 마지막으로 '다 받은 날' − 7일. 저장된 기사의 가장 늦은 날짜로 정하면
    다른 검색이 넣은 새 기사 때문에 이 검색이 실패했던 기간이 빈 채로 남음(2026-12-28)"""
    import datetime as _dt
    r = conn.execute("SELECT MAX(fetched_at) t FROM fetch_log WHERE source='news_q' AND key=? AND ok=1", (f"{code}:{q}",)).fetchone()["t"] or \
        conn.execute("SELECT MAX(fetched_at) t FROM fetch_log WHERE source='news' AND key=? AND ok=1", (code,)).fetchone()["t"] or \
        conn.execute("SELECT MAX(published) t FROM news WHERE stock_code=? AND query IN (?, 'seed')", (code, name)).fetchone()["t"]
    return max(since, _dt.date.fromisoformat(r[:10]) - _dt.timedelta(days=7)) if r else since


def naver_fill(conn, code, name, since, stats, forced=False):
    """구글이 막힌 동안 네이버로 회사 이름만 검색해 최근 20일을 보충(2026-12-29 사용자 결정). 3일에 한 번, 실패하면 6시간 뒤.
    구글 쪽 '다 받은 때'는 건드리지 않아 구글이 풀리면 같은 기간을 다시 받음. 반환: 'naver' 또는 'paused'"""
    import datetime as _dt
    from .collectors import news
    db.purge_naver(conn, news.NAVER_KEEP_DAYS)
    if not news.naver_ready():
        return "paused"
    if not forced:
        r = db.last_fetch(conn, "news_nv", code)
        if db.fetched_recently(conn, "news_nv", code, config.TTL_DAYS["news"], ok_only=True):
            return "naver"
        if r and _dt.datetime.now() - _dt.datetime.fromisoformat(r["fetched_at"]) < _dt.timedelta(hours=6):
            return "paused"
    start = max(_news_start(conn, code, name, name, since), _dt.date.today() - _dt.timedelta(days=news.NAVER_KEEP_DAYS))
    try:
        n, items = news.naver(name, start)
    except news.NewsUnavailable as e:
        db.log_fetch(conn, "news_nv", code, code, False, 0, str(e)[:300])
        stats.notes.append(f"네이버 뉴스(보조) 실패: {e}")
        return "paused"
    for _ in range(n):
        stats.req(news.NAVER_SRC)
    got = db.add_news(conn, code, items, news.NAVER_SRC, name)
    db.log_fetch(conn, "news_nv", code, code, True, max(1, len(items)), None if got else "새 기사 없음(확인함)")
    stats.notes.append(f"뉴스 제목: 구글이 막혀 네이버로 보충 {got}건(20일 뒤 자동 삭제)")
    return "naver"


def collect_news(conn, code, stats):
    """회사 이름·사업부 키워드로 뉴스 제목을 받음(3일에 한 번, 구글). 구글이 막으면(429) 그 자리에서 멈추고 다음에 남은 검색어부터,
    그동안은 네이버로 보충. 반환: 'fresh'(기한 안) · 'ok' · 'naver'(보조로 채움) · 'paused'(막힘) · 'fail'"""
    import datetime as _dt
    from . import segments
    from .collectors import news
    ttl, forced = config.TTL_DAYS["news"], "news" in db.FORCE
    if db.fetched_recently(conn, "news", code, ttl, ok_only=True):
        return "fresh"
    today = _dt.date.today()
    since = today - _dt.timedelta(days=365)
    row = conn.execute("SELECT name FROM companies WHERE stock_code=?", (code,)).fetchone()
    name = row["name"] if row else code
    if news.google_paused() and not forced:      # 부르지 않으므로 실패로 기록하지 않음
        stats.notes.append(f"뉴스: 구글이 잠시 막아 {news.google_paused():%H:%M} 뒤 이어서 받음")
        return naver_fill(conn, code, name, since, stats)
    _, gs, _ = segments.groups(conn, code)
    queries = list(dict.fromkeys([name] + [f"{name} {kw}" for g in gs for kw in g["keywords"][:2]][:8]))
    got, seen, errs, src_used, blocked, name_ok = 0, 0, [], set(), False, False
    for i, q in enumerate(queries):
        if not forced and db.fetched_recently(conn, "news_q", f"{code}:{q}", ttl, ok_only=True):
            name_ok = name_ok or i == 0
            continue
        start = _news_start(conn, code, q, name, since)
        try:
            if i == 0:
                src, n, items = news.fetch(q, start)
            else:                       # 키워드 검색은 최근 31일만(요청 수를 줄이려고)
                n, items = news.google(q, max(start, today - _dt.timedelta(days=31)))
                src = "구글 뉴스 RSS"
            for _ in range(n):
                stats.req(src)
            got += db.add_news(conn, code, items, src, q)
            seen += len(items)
            _news_done(conn, code, q, len(items))
            name_ok = name_ok or i == 0
            src_used.add(src)
        except news.NewsUnavailable as e:
            errs.append(f"{q}: {e}")
            if e.items:                 # 중간까지 받은 기사는 저장(다음에 이어 받음)
                got += db.add_news(conn, code, e.items, "구글 뉴스 RSS", q)
            blocked = isinstance(e, news.NewsRateLimited)
            if i == 0 or blocked:
                break
    # 성공 = 회사 이름 검색을 끝까지 받았고 막히지 않음. 새 기사가 0건이어도 '확인함'(건수는 1 이상으로 적어 다시 받지 않게)
    ok = name_ok and not blocked
    note = "; ".join(errs)[:300] or (None if got else "새 기사 없음(확인함)")
    db.log_fetch(conn, "news", code, code, ok, max(1, seen) if ok else 0, note)
    stats.notes.append(f"뉴스 제목: 새로 저장 {got}건({', '.join(sorted(src_used)) or '출처 없음'})" +
                       (f" · 실패 {len(errs)}건" if errs else ""))
    if ok:
        return "ok"
    return naver_fill(conn, code, name, since, stats, forced) if blocked else "fail"


def record_cross_check(conn, code, actuals, url):
    """WiseReport의 과거 실적(매출액·영업이익)을 교차 검증용 관측값으로 저장한다(검증 항목 10)."""
    for a in actuals:
        key = {"revenue": "acc_revenue", "op_income": "acc_op", "ebitda": "ebitda_wr"}.get(a["metric"])
        if key:
            db.add_observation(conn, code, a["target_year"], key, a["value"] * 1e8, unit="원",
                               basis=a.get("basis"), source="WiseReport", source_ref=url.split("&sDT")[0],
                               report_year=None, col="실적(억원 반올림)")
    conn.commit()


def _has_da(conn, code, y, per):
    for k in ("acc_da_total", "acc_dep"):
        r = db.current_fact(conn, code, y, k, per)
        if r is not None and r["value"] is not None:
            return True
    return False


def _report_rcept(conn, code, y, reprt):
    """그 연도·보고서 종류의 접수번호(정정 공시가 있으면 가장 최근). 공시 목록 → 이미 받은 재무제표 순으로 찾는다."""
    kind = {"11011": "사업보고서", "11012": "반기보고서", "11013": "분기보고서", "11014": "분기보고서"}[reprt]
    month = {"11011": "12", "11012": "06", "11013": "03", "11014": "09"}[reprt]
    r = conn.execute("SELECT rcept_no FROM disclosures WHERE stock_code=? AND report_nm LIKE ? ORDER BY rcept_no DESC LIMIT 1",
                     (code, f"%{kind}%({y}.{month})%")).fetchone()
    if r:
        return r["rcept_no"]
    per = dart.REPRT_PERIOD[reprt]
    r = conn.execute("SELECT source_ref FROM observations WHERE stock_code=? AND fiscal_year=? AND period=? AND "
                     "report_year=? AND source='DART' ORDER BY source_ref DESC LIMIT 1", (code, y, per, y)).fetchone()
    return r["source_ref"] if r else None


def ingest_xbrl(conn, code, rcept_no, report_year, values, stats=None):
    for (y, per), vals in values.items():
        for k, v in vals.items():
            db.add_observation(conn, code, y, k, v, period=per, unit="원", basis="CFS", source="DART",
                               source_ref=rcept_no, report_year=report_year, col="XBRL주석")
        select_facts(conn, code, y, per, via="DART XBRL 원본(주석)", stats=stats)
    conn.commit()


def ensure_xbrl(conn, code, P, stats):
    """감가상각비가 없는 연도만 그 연도 보고서의 XBRL을 받는다(한 파일에 당기·전기 2개 연도). 받은 파일은 보관."""
    from .collectors import dart_xbrl
    jobs, skipped = [], []
    for y in sorted(P["past"], reverse=True):
        if not _has_da(conn, code, y, "FY"):
            if db.current_fact(conn, code, y, "acc_revenue", "FY") is None:     # 그해 재무제표가 아예 없음(상장 전 등) → 보충할 대상이 없음
                skipped.append(y)
                continue
            jobs.append((y, "11011"))
    if skipped:
        stats.notes.append(f"재무제표가 없는 연도({min(skipped)}~{max(skipped)}, 상장 전 등)는 XBRL 주석을 받지 않음")
    cy = P["current"]
    per = next((p for p in ("Q3", "H1", "Q1") if db.current_fact(conn, code, cy, "acc_revenue", p)), None)
    if per and not _has_da(conn, code, cy, per):
        jobs.append((cy, {"Q3": "11014", "H1": "11012", "Q1": "11013"}[per]))
    def why(y, per, msg):                         # 감가상각비를 끝내 못 채운 이유(화면 O·H에 표시, 2026-12-05)
        if per == "FY":
            db.log_fetch(conn, "da_status", f"{code}:{y}", code, False, 0, msg)
    for y, reprt in jobs:
        per = dart.REPRT_PERIOD[reprt]
        if _has_da(conn, code, y, per):          # 앞서 받은 파일의 전기 값으로 채워졌으면 건너뜀
            continue
        rc = _report_rcept(conn, code, y, reprt)
        if not rc:
            stats.notes.append(f"{y} {dart.REPRT_NAME[reprt]} 접수번호를 몰라 XBRL을 받지 못함(공시 목록 확인 후 다시 시도)")
            why(y, per, "사업보고서 접수번호를 몰라 XBRL 원본을 받지 못함")
            continue
        key = f"{code}:{rc}"
        if db.fetched_recently(conn, "dart_xbrl", key, config.TTL_DAYS["dart_report_missing"]) and \
                not os.path.exists(dart_xbrl.path_for(code, rc)):
            lf = db.last_fetch(conn, "dart_xbrl", key)
            why(y, per, "XBRL 원본 받기 실패(다음 갱신 때 다시 시도)" + (f": {lf['note'][:80]}" if lf and lf["note"] else ""))
            continue
        try:
            if not os.path.exists(dart_xbrl.path_for(code, rc)):
                stats.req("DART")
            vals = dart_xbrl.fetch(code, rc, reprt)
            ingest_xbrl(conn, code, rc, y, vals, stats)
            db.log_fetch(conn, "dart_xbrl", key, code, True, len(vals))
            if not _has_da(conn, code, y, per):
                try:
                    cand = dart_xbrl.da_candidates(code, rc)
                except Exception:          # noqa: BLE001 — 진단용
                    cand = []
                why(y, per, f"XBRL 원본({rc})은 받았지만 감가상각비 항목을 찾지 못함 — " +
                    ("파일 안 비슷한 이름: " + ", ".join(cand) if cand else "이름에 Depreciation·Amortisation이 든 항목이 파일에 없음"))
        except (dart.DartUnavailable, ValueError) as e:
            db.log_fetch(conn, "dart_xbrl", key, code, False, 0, str(e))
            stats.notes.append(f"{y} XBRL 원본 미확보: {e}")
            why(y, per, f"XBRL 원본 받기 실패: {str(e)[:80]}")
            if "API_KEY" in str(e) or "접속 실패" in str(e):
                break
        except Exception as e:             # noqa: BLE001 — 깨진 보관 파일 등: 그해 이유만 남기고 다음 해 계속(2026-12-05)
            why(y, per, f"XBRL 원본({rc}) 읽기 오류: {type(e).__name__}: {str(e)[:80]}")


DOC_COL = "원문주석"
DOC_TOL = 0.05        # 원문 주석 값 검증 허용 차이(다른 출처 비교·두 보고서 대조)


def _doc_sum(v):
    """standards.da_amount와 같은 순서: 합계 줄 → 감가상각 + 무형자산상각 + 사용권자산상각"""
    if v.get("acc_da_total") is not None:
        return v["acc_da_total"]
    if v.get("acc_dep") is not None:
        return v["acc_dep"] + (v.get("acc_amort") or 0) + (v.get("acc_rou_dep") or 0)
    return None


def _da_other(conn, code, y):
    """원문 주석 표가 아닌 출처(재무제표 본문·XBRL 주석, 없으면 WiseReport EBITDA − 영업이익)로 정해진 그해 감가상각 합"""
    from . import standards
    def get(yy, k):
        r = db.current_fact(conn, code, yy, k, "FY")
        if r is None or r["value"] is None:
            return None
        doc = conn.execute("SELECT 1 FROM observations WHERE stock_code=? AND fiscal_year=? AND period='FY' AND metric=? AND col=?",
                           (code, yy, k, DOC_COL)).fetchone()
        other = conn.execute("SELECT 1 FROM observations WHERE stock_code=? AND fiscal_year=? AND period='FY' AND metric=? AND "
                             "source='DART' AND (col IS NULL OR col<>?)", (code, yy, k, DOC_COL)).fetchone()
        return None if (doc and not other) else r["value"]
    op = db.current_fact(conn, code, y, "acc_op", "FY")
    da, _n = standards.da_amount(get, y, standards.wr_ebitda(conn, code, y), op["value"] if op is not None else None)
    return da


def ensure_doc_da(conn, code, P, stats, allow_fetch=True):
    """XBRL로도 감가상각비를 못 채운 과거 연도: 사업보고서 원문 '연결재무제표 주석'의 현금흐름 조정내역 표에서 읽는다(2026-12-06).
    틀린 값이 들어가지 않게:
      ① 회사 검증 — 다른 출처(본문·XBRL·WiseReport) 값이 있는 가장 가까운 연도의 원문을 같은 규칙으로 읽어 5% 안이어야 함. 비교할 연도가 없으면 쓰지 않음
      ② 연도 대조 — 그해 보고서 당기 열과 다음 해 보고서 전기 열이 둘 다 있으면 5% 안이어야 함
      ③ 연결/별도 구분이 검증 연도와 같아야 함
    값은 '그해를 담은 가장 최근 보고서'(다음 해 보고서 전기 열 = 고쳐 실은 숫자) 규칙대로 select_facts가 고른다.
    allow_fetch=False(설치 뒤 자동 재계산): 보관본만 다시 읽고 받지 않음 — 받기는 회사 [갱신] 때."""
    from .collectors import dart_doc
    vkey = f"{code}:v{dart_doc.VERSION}"
    if not db.last_fetch(conn, "doc_da_ver", vkey):        # 읽는 규칙이 바뀜 → 예전 원문 값 지우고 다시 고름
        yrs = [r[0] for r in conn.execute("SELECT DISTINCT fiscal_year FROM observations WHERE stock_code=? AND col=?", (code, DOC_COL))]
        conn.execute("DELETE FROM observations WHERE stock_code=? AND col=?", (code, DOC_COL))
        for y in yrs:
            select_facts(conn, code, y, "FY", via="원문 주석 읽기 규칙 변경으로 다시 고름")
        conn.commit()
        db.log_fetch(conn, "doc_da_ver", vkey, code, True, len(yrs), "원문 주석 값 다시 읽기 준비")
    missing = [y for y in sorted(P["past"]) if not _has_da(conn, code, y, "FY")
               and db.current_fact(conn, code, y, "acc_revenue", "FY") is not None]
    if not missing:
        return

    def why(y, msg):
        db.log_fetch(conn, "da_status", f"{code}:{y}", code, False, 0, msg)

    refs = [y for y in P["past"] if y not in missing and _da_other(conn, code, y) is not None]
    if not refs:
        for y in missing:
            why(y, "XBRL에 상각비 항목이 없고, 원문 주석 값을 검증할 다른 출처 연도가 없어 원문 값을 쓰지 않음")
        return
    later = [r for r in refs if r > max(missing)]
    R = min(later) if later else max(refs)

    parsed, stop = {}, [False]

    def get_doc(y):
        if y in parsed:
            return parsed[y]
        if stop[0]:
            parsed[y] = ("err", "DART 키·접속 문제로 이번에는 받지 않음")
            return parsed[y]
        rc = _report_rcept(conn, code, y, "11011")
        if not rc:
            parsed[y] = ("err", f"{y}년 사업보고서 접수번호를 모름")
            return parsed[y]
        key, fresh = f"{code}:{rc}", False
        try:
            if not os.path.exists(dart_doc.path_for(code, rc)):
                if not allow_fetch:
                    raise dart_doc.NotStored()
                if db.fetched_recently(conn, "dart_doc", key, config.TTL_DAYS["dart_report_missing"]):
                    lf = db.last_fetch(conn, "dart_doc", key)
                    raise dart_doc.DocParseError(f"최근 받기·읽기 실패({(lf['note'] or '')[:80]}) — 7일 뒤 다시 시도")
                stats.req("DART")
                fresh = True
            txt = dart_doc.load(code, rc, allow_fetch)
            if fresh:
                db.log_fetch(conn, "dart_doc", key, code, True, 1, "원문 주석 단락 보관")
            r = dart_doc.parse_notes(txt)
            r["rc"] = rc
            parsed[y] = ("ok", r)
        except dart_doc.NotStored:
            parsed[y] = ("wait", "원문 주석을 아직 받지 않음(이 회사 [갱신] 때 받음)")
        except dart.DartUnavailable as e:
            db.log_fetch(conn, "dart_doc", key, code, False, 0, str(e)[:200])
            parsed[y] = ("err", f"원문({rc}) 받기 실패: {str(e)[:80]}")
            if "API_KEY" in str(e) or "접속 실패" in str(e):
                stop[0] = True
        except dart_doc.DocParseError as e:
            if fresh:
                db.log_fetch(conn, "dart_doc", key, code, False, 0, str(e)[:200])
            parsed[y] = ("err", f"원문({rc}): {e}")
        except Exception as e:                 # noqa: BLE001 — 예상 못 한 형식: 그해 이유만 남기고 계속
            if fresh:
                db.log_fetch(conn, "dart_doc", key, code, False, 0, f"{type(e).__name__}: {e}"[:200])
            parsed[y] = ("err", f"원문({rc}) 읽기 오류: {type(e).__name__}: {str(e)[:80]}")
        return parsed[y]

    # ① 회사 검증
    st, rr = get_doc(R)
    if st != "ok":
        for y in missing:
            why(y, f"XBRL에 상각비 항목이 없음 — 원문 주석 검증용 {R}년 보고서를 읽지 못함: {rr}")
        return
    ref, ds = _da_other(conn, code, R), _doc_sum(rr["cur"])
    if ds is None or not ref or ref <= 0:
        for y in missing:
            why(y, f"XBRL에 상각비 항목이 없음 — {R}년 원문 주석 값 또는 비교 값이 없어 원문 값을 쓰지 않음")
        return
    diff = abs(ds - ref) / ref
    chk = f"{R}년 비교 원문 {ds / 1e8:,.0f}억 vs 기존 {ref / 1e8:,.0f}억(차이 {diff * 100:.1f}%)"
    if diff > DOC_TOL:
        db.log_fetch(conn, "doc_da_check", code, code, False, 0, chk)
        for y in missing:
            why(y, f"원문 주석 값을 쓰지 않음 — {chk}, 5% 초과(다른 표를 읽었을 수 있음)")
        return
    db.log_fetch(conn, "doc_da_check", code, code, True, 1, f"{chk} · {rr['where']}")

    # ② 연도별: 그해 보고서 당기 열 + 다음 해 보고서 전기 열
    for y in sorted(missing, reverse=True):
        get_doc(y)
    for y in sorted(missing, reverse=True):
        own, nxt = parsed.get(y), parsed.get(y + 1)
        cands = []
        if own and own[0] == "ok":
            cands.append((own[1], "cur", y))
        if nxt and nxt[0] == "ok":
            cands.append((nxt[1], "prior", y + 1))
        if not cands:
            why(y, f"XBRL에 상각비 항목이 없음 — 원문 주석: {own[1] if own else '읽지 못함'}")
            continue
        bad = [r["basis"] for r, _c, _ry in cands if r["basis"] != rr["basis"]]
        if bad:
            why(y, f"원문 주석 값을 쓰지 않음 — 연결/별도 구분이 검증 연도({rr['basis']})와 다름({bad[0]})")
            continue
        sums = [(_doc_sum(r[c]), ry) for r, c, ry in cands]
        if any(v is None for v, _ry in sums):
            why(y, "원문 주석 표에서 그해 감가상각 합을 만들지 못함")
            continue
        if len(sums) == 2 and abs(sums[0][0] - sums[1][0]) > DOC_TOL * max(abs(sums[0][0]), abs(sums[1][0])):
            why(y, f"원문 주석 값을 쓰지 않음 — {y}년 보고서 {sums[0][0] / 1e8:,.0f}억 vs {y + 1}년 보고서 전기 열 "
                   f"{sums[1][0] / 1e8:,.0f}억(5% 넘게 다름)")
            continue
        for r, c, ry in cands:
            for k, v in r[c].items():
                db.add_observation(conn, code, y, k, v, period="FY", unit="원", basis=r["basis"], source="DART",
                                   source_ref=r["rc"], report_year=ry, col=DOC_COL)
        select_facts(conn, code, y, "FY", via="DART 사업보고서 원문(주석 표)", stats=stats)
        conn.commit()
        if _has_da(conn, code, y, "FY"):
            used = max(cands, key=lambda t: t[2])
            db.log_fetch(conn, "da_status", f"{code}:{y}", code, True, 1,
                         f"사업보고서 원문({used[0]['rc']}, {used[2]}년 보고서 {'당기' if used[1] == 'cur' else '전기'} 열) "
                         f"{used[0]['where']} · 검증: {chk}" + (" · 두 보고서 값 일치(5% 안)" if len(cands) == 2 else ""))
        else:
            why(y, "원문 주석 값을 넣었지만 대표값으로 고르지 못함")


def has_hybrid_evidence(conn, code):
    """재무상태표 신종자본증권·자본변동표 이익분배금·수동 입력·발행 공시 제목 중 하나라도 있으면 True"""
    from .collectors import dart_hybrid
    if conn.execute("SELECT 1 FROM observations WHERE stock_code=? AND metric IN ('acc_hybrid','acc_hybrid_dist') AND value<>0 LIMIT 1",
                    (code,)).fetchone():
        return True
    if conn.execute("SELECT 1 FROM hybrid_manual WHERE stock_code=? LIMIT 1", (code,)).fetchone():
        return True
    return any(dart_hybrid.is_hybrid_title(r["title"]) for r in conn.execute("SELECT title FROM events WHERE stock_code=?", (code,)))


def ensure_hybrid(conn, code, stats=None, corp_fn=None, allow_fetch=True):
    """신종자본증권 발행 공시 목록(7일마다) → 원문(없을 때만 받음) → 건별 조건 읽기(규칙 버전이 바뀌면 보관본 다시 읽음)"""
    from .collectors import dart_hybrid as H
    if allow_fetch and corp_fn and has_hybrid_evidence(conn, code) and \
            not db.fetched_recently(conn, "dart_hybrid", code, 7, ok_only=True):
        try:
            if stats:
                stats.req("OpenDART")
            lst = dart.fetch_disclosures(corp_fn(), "20100101", pblntf_ty="B", max_pages=10)
            hits = [d for d in lst if H.is_hybrid_title(d.get("report_nm"))]
            for d in hits:
                db.hyiss_add(conn, code, d["rcept_no"], d.get("rcept_dt"), (d.get("report_nm") or "").strip())
            db.log_fetch(conn, "dart_hybrid", code, code, True, len(hits), f"주요사항보고서 {len(lst)}건 중 신종자본증권 발행 {len(hits)}건")
        except dart.DartUnavailable as e:
            db.log_fetch(conn, "dart_hybrid", code, code, False, 0, str(e)[:200])
    for d in db.hyiss_list(conn, code):
        if d["parse_ver"] == H.VERSION and not (d["error"] or "").startswith("원문"):
            continue
        try:
            xml = H.load(code, d["rcept_no"], allow_fetch)
            if stats and allow_fetch:
                stats.req("OpenDART")
            db.hyiss_set(conn, d["rcept_no"], H.parse(xml), H.VERSION)
        except H.NotStored:
            continue
        except dart.DartUnavailable as e:
            db.hyiss_set(conn, d["rcept_no"], None, None, f"원문 받기 실패: {e}"[:200])
        except Exception as e:        # noqa: BLE001 — 한 건이 안 읽혀도 나머지는 계속
            db.hyiss_set(conn, d["rcept_no"], None, H.VERSION, f"읽기 실패: {type(e).__name__}: {e}"[:200])
    conn.commit()


def latest_report(conn, code):
    """가장 최근 정기보고서(접수번호, 연도, 기간, 누적 매출 원) — 매출 사실의 출처. 없으면 None"""
    r = conn.execute("SELECT fiscal_year, period, value, source_ref FROM facts WHERE stock_code=? AND metric='acc_revenue' AND is_current=1 "
                     "AND source='DART' AND source_ref IS NOT NULL AND period IN ('FY','Q1','H1','Q3') "
                     "ORDER BY fiscal_year DESC, CASE period WHEN 'FY' THEN 4 WHEN 'Q3' THEN 3 WHEN 'H1' THEN 2 ELSE 1 END DESC LIMIT 1",
                     (code,)).fetchone()
    return (r["source_ref"], r["fiscal_year"], r["period"], r["value"]) if r and re.fullmatch(r"\d{14}", str(r["source_ref"])) else None


def ensure_sales_mix(conn, code, stats=None):
    """최근 정기보고서 원문(DART 뷰어 · 키 필요 없음)의 영업부문 주석·주요 제품 표를 한 번 받아 보관. 실패하면 7일 뒤 다시"""
    from .collectors import dart_mix
    lr = latest_report(conn, code)
    if not lr:
        return
    rc = lr[0]
    if os.path.exists(dart_mix.path_for(code, rc)) or db.fetched_recently(conn, "dart_mix", rc, 7):
        return
    if stats:
        stats.req("DART 뷰어")
    try:
        dart_mix.load(code, rc, allow_fetch=True)
        db.log_fetch(conn, "dart_mix", rc, code, True, 1)
    except Exception as e:                 # noqa: BLE001
        db.log_fetch(conn, "dart_mix", rc, code, False, 0, f"{type(e).__name__}: {e}"[:200])


def ensure_share_events(conn, code, stats=None, allow_fetch=True, corp_fn=None):
    """주식 수를 바꾸는 공시(분할·병합·소각·감자·자사주 신탁 취득상황): 앱이 받은 공시 제목에서 골라 원문 표를 읽음(2026-12-08 A1, 12-09 N5)"""
    from .collectors import dart_shares as S
    # 자사주 신탁 계약이 있으면 '신탁계약에의한 취득상황보고서'를 모든 공시 유형 목록에서 찾음(7일마다, 1년치)
    if allow_fetch and corp_fn and not db.fetched_recently(conn, "dart_trust", code, 7, ok_only=True) and conn.execute(
            "SELECT 1 FROM events WHERE stock_code=? AND REPLACE(title,' ','') LIKE '%신탁계약%' LIMIT 1", (code,)).fetchone():
        try:
            import datetime as _d
            if stats:
                stats.req("OpenDART")
            lst = dart.fetch_disclosures(corp_fn(), (_d.date.today() - _d.timedelta(days=365)).strftime("%Y%m%d"), pblntf_ty=None, max_pages=3)
            hits = [d for d in lst if S.kind_of(d.get("report_nm")) == "trust"]
            for d in hits:
                db.shev_add(conn, code, d["rcept_no"], d.get("rcept_dt"), (d.get("report_nm") or "").strip(), "trust")
            db.log_fetch(conn, "dart_trust", code, code, True, len(hits), f"전체 공시 {len(lst)}건 중 신탁 취득상황보고서 {len(hits)}건")
        except dart.DartUnavailable as e:
            db.log_fetch(conn, "dart_trust", code, code, False, 0, str(e)[:200])
    for r in conn.execute("SELECT rcept_no, rcept_dt, title FROM events WHERE stock_code=? "
                          "UNION SELECT rcept_no, rcept_dt, report_nm FROM disclosures WHERE stock_code=?", (code, code)).fetchall():
        k = S.kind_of(r[2])
        if k:
            db.shev_add(conn, code, r[0], r[1], (r[2] or "").strip(), k)
    for d in db.shev_list(conn, code):
        if d["parse_ver"] == S.VERSION and not (d["error"] or "").startswith("원문"):
            continue
        try:
            body = S.load(code, d["rcept_no"], allow_fetch)
            if stats and allow_fetch:
                stats.req("OpenDART")
            db.shev_set(conn, d["rcept_no"], S.parse(d["kind"], body), S.VERSION)
        except S.H.NotStored:
            continue
        except dart.DartUnavailable as e:
            db.shev_set(conn, d["rcept_no"], None, None, f"원문 받기 실패: {e}"[:200])
        except Exception as e:        # noqa: BLE001 — 한 건이 안 읽혀도 나머지는 계속
            db.shev_set(conn, d["rcept_no"], None, S.VERSION, f"읽기 실패: {type(e).__name__}: {e}"[:200])
    conn.commit()


def check_disclosures(conn, code, lst):
    """공시 목록을 저장하고, 이미 쓰고 있는 보고서에 대해 새 정정 공시가 있으면 그 연도를 돌려준다."""
    stale = set()
    for it in lst:
        nm = it.get("report_nm", "")
        mt = re.search(r"(사업보고서|반기보고서|분기보고서)\s*\((\d{4})\.(\d{2})\)", nm)
        if not mt:
            continue
        year = int(mt.group(2))
        corr = 1 if re.search(r"\[(기재|첨부)?정정\]", nm) else 0
        new = conn.execute("INSERT OR IGNORE INTO disclosures VALUES (?,?,?,?,?,?,?,?)",
                           (it["rcept_no"], code, nm, it.get("rcept_dt"), year,
                            "11011" if mt.group(1) == "사업보고서" else None, corr, db.now())).rowcount
        if new and corr and mt.group(1) == "사업보고서":
            for r in conn.execute("SELECT id FROM facts WHERE stock_code=? AND fiscal_year=? AND period='FY' AND "
                                  "is_current=1 AND source='DART' AND metric LIKE 'acc_%'", (code, year)):
                db.set_status(conn, r["id"], "STALE", f"정정 공시 {it['rcept_no']} 확인, 재수집 필요")
            conn.execute("DELETE FROM fetch_log WHERE source='dart_report' AND key=?", (f"{code}:{year}:11011",))
            stale.add(year)
    conn.commit()
    return sorted(stale)


# ---------------------------------------------------------------- 지표 계산
def _v(fm, y, k):
    r = fm.get((y, k))
    return None if r is None else r["value"]


def _st(fm, y, k):
    r = fm.get((y, k))
    return None if r is None else r["status"]


def current_shares(conn, code, P):
    """지금 기준 주식 수(가장 최근 보고서의 주식의 총수 현황): 올해 3분기말 → 반기말 → 1분기말 → 가장 최근 연말.
    반환: dict(common, pref, treasury_common, treasury_pref, period, year, label, ref=(year, 'shares_common', period), as_of, rcept_no)"""
    cy = P["current"]
    cands = [(cy, p) for p in ("Q3", "H1", "Q1")] + [(y, "FY") for y in sorted(P["past"], reverse=True)]
    for y, per in cands:
        r = db.current_fact(conn, code, y, "shares_common", per)
        if r is None or not r["value"]:
            continue
        g = lambda k: (db.current_fact(conn, code, y, k, per) or {"value": None})["value"]
        return {"common": r["value"], "pref": g("shares_pref"), "treasury_common": g("treasury_common"), "treasury_pref": g("treasury_pref"),
                "period": per, "year": y, "as_of": r["as_of"], "rcept_no": r["source_ref"], "ref": (y, "shares_common", per),
                "label": f"{y}년말" if per == "FY" else f"{y} {per}말({r['as_of']})"}
    return {"common": None, "pref": None, "treasury_common": None, "treasury_pref": None, "period": None, "year": None,
            "as_of": None, "rcept_no": None, "ref": None, "label": None}


def shares_for_bps(fm, y):
    """BPS용 유통주식수 = (보통주+우선주) − 자기주식. 공식 주식 수가 없으면 None."""
    c = _v(fm, y, "shares_common")
    if c is None:
        return None
    return c + (_v(fm, y, "shares_pref") or 0) - (_v(fm, y, "treasury_common") or 0) - (_v(fm, y, "treasury_pref") or 0)


def fill_owner_ni(conn, code, fm, years):
    """지배순이익 줄이 원본에 없을 때(2026-11-28, 덕산하이메탈 2025 ROE 빈칸): 당기순이익 − 비지배지분, 비지배지분이 없는 회사(자본총계 =
    지배자본)는 당기순이익 = 지배순이익. 둘 다 아니면 비워 둠(추측 금지)"""
    for y in years:
        cur = fm.get((y, "acc_ni_owner"))
        if cur is not None and cur["value"] is not None and cur["source"] != "derived":
            continue
        ni, nci, eq, eqo = _v(fm, y, "acc_ni"), _v(fm, y, "acc_ni_nci"), _v(fm, y, "acc_eq"), _v(fm, y, "acc_eq_owner")
        val = note = None
        if ni is not None and nci is not None:
            val, note = ni - nci, "원본에 지배순이익 줄이 없어 당기순이익 − 비지배지분 순이익으로 계산"
        elif ni is not None and eq and eqo is not None and abs(eq - eqo) <= abs(eq) * 0.005:
            val, note = ni, "원본에 지배순이익 줄이 없고 비지배지분이 없는 회사(자본총계 = 지배자본) → 당기순이익 = 지배순이익"
        if val is not None:
            db.put_fact(conn, code, y, "acc_ni_owner", val, unit="원", basis="CFS", data_type="DERIVED", source="derived",
                        source_ref="acc_ni-acc_ni_nci" if nci is not None else "acc_ni", status="UNVERIFIED", status_note=note)
    conn.commit()


def sign_conflicts(fm, years):
    """지배순이익과 기본 EPS의 부호가 다른 해 → {해: 메모}. 같은 해에 둘 다 맞을 수는 없으므로 '자료 충돌'(2026-11-28)"""
    out = {}
    for y in years:
        ni, eps = _v(fm, y, "acc_ni_owner"), _v(fm, y, "acc_eps_basic")
        if ni is not None and eps is not None and ni != 0 and eps != 0 and (ni > 0) != (eps > 0):
            out[y] = (f"자료 충돌: 지배순이익 {ni / 1e8:,.0f}억원과 EPS {eps:,.0f}원의 부호가 다름 — 어느 쪽이 맞는지 몰라 EPS·ROE를 비우고 "
                      "판정에서 뺌(B탭 [다시 받기] dart_report로 원본을 다시 받아 확인)")
    return out


def eps_needs_adjust(nio, eps, sh, f):
    """보고서 EPS가 아직 옛 주식 수 기준인가(무상증자 뒤 보고서는 과거 EPS를 고쳐 싣기도 함). 순이익 ÷ EPS가 옛 주식 수에 가까우면 보정 필요"""
    if not nio or not eps or not sh:
        return True
    imp = nio / eps
    return abs(imp - sh) <= abs(imp - sh / f)


def ensure_capital(conn):
    db.ensure_tables(conn, "CREATE TABLE IF NOT EXISTS capital_events (stock_code TEXT NOT NULL, ev_date TEXT, kind TEXT, stock_kind TEXT, "
                           "qty REAL, rcept_no TEXT, collected_at TEXT, UNIQUE(stock_code, ev_date, kind, stock_kind, qty))")


ADJ_KIND = re.compile(r"무상증자|주식분할|액면분할")
NO_ADJ_KIND = re.compile(r"감자|병합")


PRICE_HIST_PAGES = 5          # 키움 일봉 한 쪽 약 600거래일 → 5쪽 ≈ 12년
PRICE_HIST_DAYS = 30


def price_history_due(conn, code, P):
    """10년 주가 기록을 다시 받을 때인가: 키움이 있고, 한 달이 지났거나 주식 수가 있는 해 중 수정 전 가격이 없는 해가 있으면"""
    from .collectors import kiwoom
    if not kiwoom.find_cli():
        return False
    if not db.fetched_recently(conn, "price_hist", code, PRICE_HIST_DAYS, ok_only=True):
        return True
    fm = db.fact_map(conn, code)
    return any(fm.get((y, "shares_common")) and not fm.get((y, "price_close_raw")) for y in P["past"][-8:])


def refresh_price_history(conn, code, P, stats=None):
    """키움에서 10년치 수정주가·수정 전 가격 일봉을 받아 연말 종가를 한 출처·한 기준으로 다시 씀.
    price_close = 수정주가(그래프·비교용), price_close_raw = 수정 전 가격(당시 실제 종가 — 시가총액용).
    두 값의 비 = 거래소 수정 계수(분할·무상증자·병합·유상증자 권리락이 모두 반영). 반환: 성공?"""
    import datetime as _d
    from .collectors import kiwoom
    today = _d.date.today().strftime("%Y%m%d")
    try:
        if stats:
            stats.req("Kiwoom")
        adj = kiwoom.daily(code, today, pages=PRICE_HIST_PAGES, adjusted=True)
        if stats:
            stats.req("Kiwoom")
        raw = kiwoom.daily(code, today, pages=PRICE_HIST_PAGES, adjusted=False)
    except kiwoom.KiwoomUnavailable as e:
        if not isinstance(e, kiwoom.KiwoomPaused):
            db.log_fetch(conn, "price_hist", code, code, False, 0, str(e)[:200])
        return False
    ye_a, ye_r = prices.year_end(adj["rows"]), prices.year_end(raw["rows"])
    n = 0
    for y, (d, c, note) in ye_a.items():
        if y >= P["current"] or int(d[4:]) < 1220:
            continue
        date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        db.put_fact(conn, code, y, "price_close", c, unit="원", basis=adj["basis"], source="Kiwoom", source_ref=adj["ref"], as_of=date,
                    status_note="10년 주가 기록(한 출처·수정주가)", change_reason="수정주가 다시 받음(한 출처로 맞춤)")
        r = ye_r.get(y)
        if r and r[0] == d:
            db.put_fact(conn, code, y, "price_close_raw", r[1], unit="원", basis=raw["basis"], source="Kiwoom", source_ref=raw["ref"],
                        as_of=date, status_note="당시 실제 종가(수정 전) — 시가총액 = 이 값 × 그해 보통주 수")
        n += 1
    ingest_prices(conn, code, adj, P["current"], stats)          # 기준일 주가
    db.log_fetch(conn, "price_hist", code, code, n > 0, n, f"연말 {n}개 연도(수정주가·수정 전)")
    conn.commit()
    return n > 0


def share_factors(conn, code, fm):
    """과거 주당 값(EPS·BPS)을 지금 주식 수 기준으로 맞추는 계수 = 그해 연말 수정주가 ÷ 수정 전 가격(거래소 수정 계수, 2026-11-28 사용자 결정 '가').
    반환: {해: (계수, 설명)} — 수정이 없던 해(계수 1)는 넣지 않음. 수정 전 가격이 없으면(키움 없음) 빈 dict"""
    out = {}
    for (y, k), r in fm.items():
        if k != "price_close_raw" or not r["value"]:
            continue
        a = fm.get((y, "price_close"))
        if not a or not a["value"] or a["source"] != "Kiwoom":
            continue
        f = a["value"] / r["value"]
        if abs(f - 1) > 0.002:
            out[y] = (f, f"×{f:.4f} — 거래소 수정 계수({y} 연말 수정주가 {a['value']:,.0f} ÷ 당시 종가 {r['value']:,.0f})")
    return out


def share_factors_capital(conn, code, fm):
    """무상증자·주식분할만으로 과거 주당 값을 지금 주식 수 기준으로 맞추는 계수(2026-11-28 사용자 결정).
    반환: {해: (계수, 설명)} — 계수 = 그해 말 이후 일어난 (증자 전 주식 수 ÷ 증자 후 주식 수)의 곱.
    유상증자·합병·전환권 행사는 새 돈·자산이 들어온 것이라 보정하지 않음. 증자 전 주식 수 = 전년 말 보통주 수(DART 주식 총수)."""
    ensure_capital(conn)
    evs = conn.execute("SELECT ev_date, kind, stock_kind, qty FROM capital_events WHERE stock_code=? ORDER BY ev_date", (code,)).fetchall()
    steps = []
    for e in evs:
        k, sk = e["kind"] or "", e["stock_kind"] or ""
        if not ADJ_KIND.search(k) or NO_ADJ_KIND.search(k) or (sk and "보통" not in sk) or not e["qty"] or not e["ev_date"]:
            continue
        ey = int(e["ev_date"][:4])
        before = _v(fm, ey - 1, "shares_common")
        if not before:
            continue
        r = (before + e["qty"]) / before
        steps.append((ey, r, f"{e['ev_date']} {k} {e['qty']:,.0f}주(전년 말 {before:,.0f}주 → ×{r:.3f})"))
    out = {}
    if not steps:
        return out
    years = sorted({y for (y, k) in fm})
    for y in years:
        f, why = 1.0, []
        for ey, r, w in steps:
            if ey > y:
                f /= r
                why.append(w)
        if f < 0.999:
            out[y] = (f, f"×{f:.4f} — " + "; ".join(why))
    return out


def _pick(it, exact, suffix):
    if exact in it:
        return it.get(exact)
    for k, v in it.items():
        if k.endswith(suffix):
            return v
    return None


def parse_capital(d):
    """OpenDART 증자(감자) 현황(irdsSttus) → [(날짜, 형태, 주식 종류, 수량, 접수번호)]. 항목 이름은 isu_dcrs_* 이 기본이고,
    다르면 끝부분(_de 날짜, _stle 형태, _knd 종류, _qy 수량)으로 찾음. 수량·날짜가 '-'인 줄(내역 없음 표시)은 건너뜀"""
    out = []
    for it in d.get("list") or []:
        ds = re.sub(r"\D", "", str(_pick(it, "isu_dcrs_de", "_de") or ""))
        if len(ds) < 8:
            continue
        q = str(_pick(it, "isu_dcrs_qy", "_qy") or "").replace(",", "").strip()
        try:
            qty = float(q)
        except ValueError:
            continue
        out.append((f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}", str(_pick(it, "isu_dcrs_stle", "_stle") or "").strip(),
                    str(_pick(it, "isu_dcrs_stock_knd", "_knd") or "").strip(), qty, it.get("rcept_no")))
    return out


CAPITAL_KEY = "{code}:v2"     # v2(2026-11-28): 응답을 보관하고 '없음'과 '읽지 못함'을 구분 — v1 기록(모두 '없음'으로 적힘)은 무시하고 다시 받음


def fetch_capital(conn, code, P, stats=None, corp=None):
    """OpenDART 증자(감자) 현황을 받아 capital_events에 저장(30일마다). corp = 회사 고유번호를 돌려주는 함수(없으면 찾음).
    응답은 데이터 폴더 raw/<코드>/capital_<연도>.json에 보관(키는 응답에 들어 있지 않음). 기록 메모:
    · DART가 '조회된 데이터 없음'(013)이거나 줄이 없음 → 성공·0건(응답 상태를 메모에)
    · 줄이 있는데 하나도 못 읽음 → 실패(첫 줄의 항목 이름과 값을 메모에 — 형식 확인용)"""
    key = CAPITAL_KEY.format(code=code)
    if db.fetched_recently(conn, "dart_capital", key, 30):
        return
    y_rep = P["current"] - 1
    try:
        if stats:
            stats.req("DART")
        cc = corp() if corp else dart.corp_code(code)
        tried, y, d = [], y_rep, {}
        for y in (y_rep, y_rep - 1):
            d = dart.get_json("irdsSttus.json", corp_code=cc, bsns_year=str(y), reprt_code="11011")
            tried.append(f"{y}년 보고서 상태 {d.get('status')}")
            if d.get("status") != "013":
                break
        try:
            folder = os.path.join(RAW_DIR, code)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"capital_{y}.json"), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
        except OSError:
            pass
        rows = d.get("list") or []
        evs = parse_capital(d)
        ensure_capital(conn)
        for ev in evs:
            conn.execute("INSERT OR IGNORE INTO capital_events VALUES (?,?,?,?,?,?,?)", (code,) + ev + (db.now(),))
        if not rows:
            db.log_fetch(conn, "dart_capital", key, code, True, 0,
                         f"증자·감자 내역 없음(DART 응답: {', '.join(tried)} · {d.get('message') or ''})"[:200])
        elif not evs:
            r0 = rows[0]
            sample = "; ".join(f"{k}={str(v)[:20]}" for k, v in list(r0.items())[:12] if k not in ("corp_code", "corp_name", "corp_cls"))
            db.log_fetch(conn, "dart_capital", key, code, False, 0, f"응답 {len(rows)}줄을 하나도 읽지 못함(형식 확인 필요) — 첫 줄: {sample}"[:500])
        else:
            adj = sum(1 for e in evs if ADJ_KIND.search(e[1]) and not NO_ADJ_KIND.search(e[1]))
            db.log_fetch(conn, "dart_capital", key, code, True, len(evs),
                         f"{y}년 사업보고서 {len(rows)}줄 중 {len(evs)}건 읽음 · 무상증자·분할 {adj}건"
                         + (f" · 못 읽은 줄 {len(rows) - len(evs)}" if len(rows) > len(evs) else ""))
    except dart.DartUnavailable as e:
        db.log_fetch(conn, "dart_capital", key, code, False, 0, str(e)[:200])


RECALC_KEY = "recalc"        # 새 계산 규칙을 설치한 뒤 회사마다 한 번(키 = 해석 규칙 버전 + 계산 판)
RECALC_VER = 10              # 10: 신종자본증권·1년 내 만기·단기금융자산 계정, 지금 시가총액·BPS는 분기말 주식 수(2026-12-07 v4.2), 9: 원문 주석 표 감가상각(2026-12-06), 8: XBRL 읽기 오류·후보 이름 기록(2026-12-05-5), 7: 감가상각비 없는 해 XBRL 다시 해석(2026-12-05), 3: 고쳐 실은 숫자·10년 주가·수정 계수, 4: 한 해는 한 보고서·중단영업 귀속 줄, 5: 기준 보고서·허용 오차, 6: 지배 줄 포함 기준 보고서·계산값 비우기(2026-11-30)


def recalc_todo(conn):
    """새 해석·계산 규칙(지배순이익 줄·자료 충돌·무상증자 보정 등, 2026-11-28)이 아직 적용되지 않은 회사"""
    done = {r[0] for r in conn.execute("SELECT DISTINCT stock_code FROM fetch_log WHERE source=? AND key LIKE ?",
                                       (RECALC_KEY, f"%:v{dart.PARSER_VERSION}.{RECALC_VER}"))}
    return [r["stock_code"] for r in conn.execute(
        "SELECT c.stock_code FROM companies c WHERE EXISTS (SELECT 1 FROM facts f WHERE f.stock_code=c.stock_code) ORDER BY c.stock_code")
        if r["stock_code"] not in done]


def recalc_one(conn, code, P, has_key=None):
    """보관 원본 다시 해석(인터넷 없음) → 대표값 다시 고르기(나중에 고쳐 실은 숫자) → 10년 주가 기록(키움 2번) → 지표·검증 다시 계산"""
    from . import validate
    if has_key is None:
        has_key = dart.has_key()
    reparse_cached(conn, code)
    for r in conn.execute("SELECT DISTINCT fiscal_year, period FROM observations WHERE stock_code=? AND source='DART'", (code,)).fetchall():
        select_facts(conn, code, r["fiscal_year"], r["period"], via="새 기준으로 대표값 다시 고름")   # 나중에 고쳐 실은 숫자 우선(2026-11-28)
    conn.commit()
    if has_key:                       # 감가상각비 없는 해: 보관한 XBRL은 새 해석 규칙으로 다시 읽고, 없으면 받음(DART만, 2026-12-05)
        try:
            ensure_xbrl(conn, code, P, Stats())
        except Exception:             # noqa: BLE001 — 보조 자료라 실패해도 재계산은 계속
            pass
        try:                          # 원문 주석: 보관본만 다시 읽음(받기는 회사 [갱신] 때)
            ensure_doc_da(conn, code, P, Stats(), allow_fetch=False)
        except Exception:             # noqa: BLE001
            pass
    try:                              # 신종자본증권 공시: 보관 원문만 새 규칙으로 다시 읽음(인터넷 없음)
        ensure_hybrid(conn, code, None, allow_fetch=False)
    except Exception:                 # noqa: BLE001
        pass
    try:                              # 주식분할·소각 공시: 보관 원문만 다시 읽음
        ensure_share_events(conn, code, None, allow_fetch=False)
    except Exception:                 # noqa: BLE001
        pass
    if price_history_due(conn, code, P):
        refresh_price_history(conn, code, P)
    validate.validate_accounts(conn, code, P)
    compute(conn, code, P)
    validate.run(conn, code, P)
    db.log_fetch(conn, RECALC_KEY, f"{code}:v{dart.PARSER_VERSION}.{RECALC_VER}", code, True, 1, "새 계산 규칙 적용")
    conn.commit()


def compute(conn, code, P, stats=None):
    """원천 계정으로 7개 지표를 계산해 facts(source='derived')로 저장한다."""
    fm = db.fact_map(conn, code)
    fill_owner_ni(conn, code, fm, [P["past"][0] - 1] + P["past"])
    fm = db.fact_map(conn, code)
    conflict = sign_conflicts(fm, [P["past"][0] - 1] + P["past"])
    factor = share_factors(conn, code, fm)
    # 역산 주식수(참고용): 지배순이익 / 기본 EPS
    derived_shares = {}
    for y in [P["past"][0] - 1] + P["past"]:
        ni, eps = _v(fm, y, "acc_ni_owner"), _v(fm, y, "acc_eps_basic")
        if ni is not None and eps and y not in conflict:
            derived_shares[y] = ni / eps
            db.put_fact(conn, code, y, "shares_derived", round(ni / eps), unit="주", basis="-", data_type="DERIVED",
                        source="derived", source_ref="acc_ni_owner/acc_eps_basic",
                        status_note="공식 주식 수가 없을 때만 쓰는 참고값. 우선주·가중평균 영향으로 오차 있음")
    conn.commit()
    fm = db.fact_map(conn, code)
    # 역산 주식수: EPS 절댓값이 300원 이상인 해는 그해 값, 작은 해는 반올림 오차가 커서 신뢰 연도 중앙값을 쓴다
    reliable = [derived_shares[y] for y in derived_shares if abs(_v(fm, y, "acc_eps_basic")) >= 300]
    med_all = statistics.median(reliable or list(derived_shares.values())) if derived_shares else None

    def dshares(y):
        if y in derived_shares and abs(_v(fm, y, "acc_eps_basic")) >= 300:
            return derived_shares[y], f"{y}년 역산 주식수 {derived_shares[y]:,.0f}주"
        return med_all, f"역산 주식수 중앙값 {med_all:,.0f}주" if med_all else None
    med = med_all

    def put(y, metric, value, inputs, period="FY", data_type="ACTUAL", extra_note=None, clear=False, conflict=False):
        # 계산값은 지금 입력을 그대로 따라야 함: 입력이 없어지면 예전 계산값을 지움(2026-11-30 전수 점검 B1 — 예전엔 '없음'으로 덮어쓰지 않아
        # 지배순이익이 비워진 해에도 옛 ROE가 남았음)
        clear = True
        sts = [(_st(fmp, y2, k) if per == "FY" else _stp(y2, k, per)) for (y2, k, per) in inputs]
        if value is None and conflict:
            status, note = "CONFLICT", None
        elif value is None:
            status, note = "MISSING", "입력값 없음: " + ", ".join(f"{y2}:{k}" for (y2, k, per), s in zip(inputs, sts) if s is None)
        elif all(s == "VERIFIED" for s in sts):
            status, note = "VERIFIED", None
        elif any(s == "CONFLICT" for s in sts):
            status, note = "CONFLICT", "입력값 불일치"
        else:
            status, note = "UNVERIFIED", "입력값 일부 미검증"
        if extra_note:
            note = (note + " · " if note else "") + extra_note
        unit = config.METRIC_UNIT[metric]
        r = db.put_fact(conn, code, y, metric, None if value is None else round(value, 4), period=period, unit=unit,
                        basis="CFS", data_type=data_type, source="derived",
                        source_ref="; ".join(f"{y2}:{k}" for (y2, k, per) in inputs), status=status,
                        status_note=note, change_reason="입력값 변경으로 재계산", clear=clear)
        if r == "same":
            cur = db.current_fact(conn, code, y, metric, period)
            if cur and (cur["status"] != status or cur["status_note"] != note) and cur["value"] is not None:
                db.set_status(conn, cur["id"], status, note)
        if stats:
            stats.put(r)

    fmp = fm
    interim = {(r["fiscal_year"], r["metric"], r["period"]): r for r in conn.execute(
        "SELECT * FROM facts WHERE stock_code=? AND period IN ('Q1','H1','Q3','ASOF') AND is_current=1", (code,))}

    def _stp(y, k, per):
        r = interim.get((y, k, per))
        return None if r is None else r["status"]

    def _vp(y, k, per):
        r = interim.get((y, k, per))
        return None if r is None else r["value"]

    for y in P["past"]:
        rev, op = _v(fm, y, "acc_revenue"), _v(fm, y, "acc_op")
        put(y, "revenue", rev / 1e8 if rev is not None else None, [(y, "acc_revenue", "FY")])
        put(y, "op_margin", op / rev * 100 if rev and op is not None else None,
            [(y, "acc_op", "FY"), (y, "acc_revenue", "FY")])
        f, f_note = factor.get(y, (1.0, None))
        eqo, liab, eq = _v(fm, y, "acc_eq_owner"), _v(fm, y, "acc_liab"), _v(fm, y, "acc_eq")
        sh = shares_for_bps(fm, y)
        eps0 = _v(fm, y, "acc_eps_basic")
        if y in conflict:                  # 지배순이익과 EPS 부호가 다름 → 어느 쪽이 맞는지 모르므로 EPS·ROE를 비우고 판정에서 뺌
            put(y, "eps", None, [(y, "acc_eps_basic", "FY")], extra_note=conflict[y], conflict=True)
        elif eps0 is not None and f < 0.999 and eps_needs_adjust(_v(fm, y, "acc_ni_owner"), eps0, sh, f):
            put(y, "eps", eps0 * f, [(y, "acc_eps_basic", "FY")], extra_note=f"주식 수 보정: {f_note}")
        else:
            put(y, "eps", eps0, [(y, "acc_eps_basic", "FY")],
                extra_note=(f"주식 수 보정 불필요(보고서가 이미 지금 주식 수 기준으로 고쳐 실음 · {f_note})" if eps0 is not None and f < 0.999 else None))
        if sh:
            put(y, "bps", eqo / sh * f if eqo is not None else None, [(y, "acc_eq_owner", "FY"), (y, "shares_common", "FY")],
                extra_note=f"주식 수 보정: {f_note}" if f < 0.999 else None)
        elif eqo is not None and med:
            ds, dn = dshares(y)
            put(y, "bps", eqo / ds, [(y, "acc_eq_owner", "FY"), (y, "shares_derived", "FY")],
                extra_note=f"주식 수 미확보로 {dn} 사용(주의)")
        else:
            put(y, "bps", None, [(y, "acc_eq_owner", "FY"), (y, "shares_common", "FY")])
        prev = _v(fm, y - 1, "acc_eq_owner")
        nio = _v(fm, y, "acc_ni_owner")
        if y in conflict:
            put(y, "roe", None, [(y, "acc_ni_owner", "FY"), (y, "acc_eq_owner", "FY")], extra_note=conflict[y], conflict=True)
        elif prev is not None and eqo is not None and nio is not None:
            put(y, "roe", nio / ((prev + eqo) / 2) * 100,
                [(y, "acc_ni_owner", "FY"), (y, "acc_eq_owner", "FY"), (y - 1, "acc_eq_owner", "FY")])
        elif eqo and nio is not None:
            put(y, "roe", nio / eqo * 100, [(y, "acc_ni_owner", "FY"), (y, "acc_eq_owner", "FY")],
                extra_note="전년 자본이 없어 기말 자본으로 계산(평균 아님)")
        else:
            put(y, "roe", None, [(y, "acc_ni_owner", "FY"), (y, "acc_eq_owner", "FY")])
        asset, passet, ni = _v(fm, y, "acc_assets"), _v(fm, y - 1, "acc_assets"), _v(fm, y, "acc_ni")
        if ni is not None and asset and passet:          # ROA = 당기순이익 ÷ 평균 자산총계(FnGuide·WiseReport와 같은 정의)
            put(y, "roa", ni / ((asset + passet) / 2) * 100, [(y, "acc_ni", "FY"), (y, "acc_assets", "FY"), (y - 1, "acc_assets", "FY")])
        elif ni is not None and asset:
            put(y, "roa", ni / asset * 100, [(y, "acc_ni", "FY"), (y, "acc_assets", "FY")], extra_note="전년 자산이 없어 기말 자산으로 계산(평균 아님)")
        else:
            put(y, "roa", None, [(y, "acc_ni", "FY"), (y, "acc_assets", "FY")])
        put(y, "debt_ratio", liab / eq * 100 if eq and liab is not None else None,
            [(y, "acc_liab", "FY"), (y, "acc_eq", "FY")])
        px = _v(fm, y, "price_close")
        pxr = _v(fm, y, "price_close_raw")
        c = _v(fm, y, "shares_common")
        if pxr is not None and c:
            # 시가총액 = 당시 실제 종가(수정 전) × 그해 보통주 수 — 보정 계수 없이 정확(2026-11-28). 예전엔 수정주가 × 그때 주식 수라
            # 분할·증자 전 해의 시가총액·연말 PBR(화면 N·U의 10년 최저 PBR)이 어긋났음
            put(y, "market_cap", pxr * c / 1e8, [(y, "price_close_raw", "FY"), (y, "shares_common", "FY")],
                extra_note="당시 실제 종가 × 그해 보통주 수(우선주 제외)", clear=False)
        elif px is not None and c:
            put(y, "market_cap", px * c / 1e8, [(y, "price_close", "FY"), (y, "shares_common", "FY")],
                extra_note="보통주 기준(우선주 제외) · 당시 실제 종가가 없어 수정주가로 계산 — 그 뒤 분할·증자가 있었으면 어긋남")
        elif px is not None and med:
            ds, dn = dshares(y)
            put(y, "market_cap", px * ds / 1e8, [(y, "price_close", "FY"), (y, "shares_derived", "FY")],
                extra_note=f"주식 수 미확보로 {dn} 사용(주의, 우선주 포함 가능)")
        else:
            put(y, "market_cap", None, [(y, "price_close", "FY"), (y, "shares_common", "FY")])

    # 현재 연도: 가장 최근 분기·반기 누적 실적(PARTIAL)
    cy = P["current"]
    per = next((p for p in ("Q3", "H1", "Q1") if (cy, "acc_revenue", p) in interim), None)
    if per:
        rev, op = _vp(cy, "acc_revenue", per), _vp(cy, "acc_op", per)
        put(cy, "revenue", rev / 1e8 if rev else None, [(cy, "acc_revenue", per)], period=per, data_type="PARTIAL",
            extra_note=f"{per} 누적(연간 아님)")
        put(cy, "op_margin", op / rev * 100 if rev and op is not None else None,
            [(cy, "acc_op", per), (cy, "acc_revenue", per)], period=per, data_type="PARTIAL", extra_note=f"{per} 누적")
        put(cy, "eps", _vp(cy, "acc_eps_basic", per), [(cy, "acc_eps_basic", per)], period=per, data_type="PARTIAL",
            extra_note=f"{per} 누적(연간 아님)")
        liab, eq, eqo = _vp(cy, "acc_liab", per), _vp(cy, "acc_eq", per), _vp(cy, "acc_eq_owner", per)
        put(cy, "debt_ratio", liab / eq * 100 if eq and liab is not None else None,
            [(cy, "acc_liab", per), (cy, "acc_eq", per)], period=per, data_type="PARTIAL", extra_note=f"{per}말")
        last = max([y for y in P["past"] if shares_for_bps(fm, y)] or [None], key=lambda v: v or 0)
        sh = shares_for_bps(fm, last) if last else None
        sref, slab = (last or cy - 1, "shares_common" if sh else "shares_derived", "FY"), f"{last}년말 주식 수"
        q = current_shares(conn, code, P)          # 올해 분기말 주식 수가 있으면 그것(v4.2 A1: 주식 수 한 표로 통일)
        if q["period"] in ("Q1", "H1", "Q3") and q["common"]:
            sh = q["common"] + (q["pref"] or 0) - (q["treasury_common"] or 0) - (q["treasury_pref"] or 0)
            sref, slab = q["ref"], f"{q['label']} 유통주식 수(보통+우선−자사주)"
        if eqo is not None and (sh or med):
            put(cy, "bps", eqo / (sh or med), [(cy, "acc_eq_owner", per), sref if sh else (cy - 1, "shares_derived", "FY")],
                period=per, data_type="PARTIAL",
                extra_note=f"{per}말 자본 / " + (slab if sh else f"역산 주식수 중앙값(주의)"))
    px = _vp(cy, "price_close", "ASOF")
    if px is not None:
        # 지금 시가총액 = 기준일 보통주 종가 × 가장 최근 보통주 **발행** 주식 수(자사주 포함, 우선주 제외 — 거래소 시가총액과 같은 기준).
        # 2026-12-07 v4.2 A1: 예전엔 지난 연말 주식 수를 써서 그 뒤 합병·증자 신주가 빠졌음(코오롱인더 2026-04 ENP 합병 신주)
        sh_now = current_shares(conn, code, P)
        c, c_ref = sh_now["common"], sh_now["ref"]
        asof = interim[(cy, 'price_close', 'ASOF')]['as_of']
        if c:
            note = f"기준일 {asof} 주가 × {sh_now['label']} 보통주 발행주식 {c:,.0f}주(자사주 포함·우선주 제외)"
            if sh_now["period"] == "FY":
                note += " — 올해 분기말 주식 수를 아직 못 받아 지난 연말 주식 수 사용: 그 뒤 합병·증자·소각이 있었으면 어긋남(주의)"
            put(cy, "market_cap", px * c / 1e8, [(cy, "price_close", "ASOF"), c_ref], period="ASOF", data_type="PARTIAL", extra_note=note)
        else:
            put(cy, "market_cap", px * med / 1e8 if med else None, [(cy, "price_close", "ASOF"), (cy - 1, "shares_derived", "FY")],
                period="ASOF", data_type="PARTIAL",
                extra_note=f"기준일 {asof} 주가 × 역산 주식수 기간 중앙값(지배순이익 ÷ EPS — 공식 주식 수가 없어 대신 씀, 우선주 포함·연도 혼합이라 "
                           "틀릴 수 있음: 주의)")
    conn.commit()


# ---------------------------------------------------------------- 전체 실행
def analyze(code, base_year=None, offline=False, conn=None, use_seed=True, fresh=False):
    from . import validate
    P = config.periods(base_year)
    own = conn is None
    conn = conn or db.connect()
    stats = Stats()
    db.timing_start()                      # 단계별 시간(갱신 결과에 '오래 걸린 단계'로 표시)
    existed = conn.execute("SELECT COUNT(*) FROM facts WHERE stock_code=?", (code,)).fetchone()[0]
    db.ensure_company(conn, code)
    if use_seed and not db.last_fetch(conn, "seed", code) and os.path.isdir(os.path.join(config.SEED_DIR, code)):
        import_seed(conn, code, P["current"], stats)
        stats.notes.append("저장 원본(seed) 가져오기 완료")
    meta = os.path.join(config.SEED_DIR, code, "company.json")
    row = conn.execute("SELECT induty_code FROM companies WHERE stock_code=?", (code,)).fetchone()
    if os.path.exists(meta) and (row is None or not row["induty_code"]):
        with open(meta, encoding="utf-8") as f:
            m = json.load(f)
        db.ensure_company(conn, code, m.get("name"), m.get("corp_code"))
        if m.get("induty_code"):
            db.set_induty(conn, code, m["induty_code"])
    if reparse_cached(conn, code, stats):
        stats.notes.append(f"해석 규칙 v{dart.PARSER_VERSION}로 보관 원본 재해석(외부 요청 없음)")
    stats.reused = existed
    db.timing_mark("준비")
    need = collect(conn, code, P, stats, offline=offline, fresh=fresh)
    db.timing_mark("수집(기타)")
    validate.validate_accounts(conn, code, P)
    compute(conn, code, P, stats)
    report = validate.run(conn, code, P)
    db.timing_mark("계산·검증")
    from . import valuation, rates
    rates.maybe_fetch(conn, offline=offline)
    val = valuation.run(conn, code, P)
    db.timing_mark("가치평가")
    try:                                   # 화면 R 판정을 하루 한 번 기록(나중에 실제 실적과 맞춰 보는 검증용)
        from . import nodeview
        nodeview.log_today(conn, code, P)
    except Exception as e:                 # noqa: BLE001  판정 기록이 실패해도 분석은 계속
        stats.notes.append(f"사업부 우호 판정 기록 실패: {type(e).__name__}")
    db.timing_mark("R탭 판정 기록")
    try:                                   # 화면 T 앱 판정(규칙) — 갱신 때마다 다시 계산
        from . import hanjang
        rep = hanjang.sync_folder(conn)          # 작업 폴더(한장조사)에서 바뀐 파일만 읽기(파일 날짜·크기만 비교라 빠름)
        if rep.get("changed"):
            stats.notes.append(f"작업 폴더에서 Claude 조사 {rep['changed']}개 파일 읽음")
        from .collectors import news as _nw     # 네이버 키가 있으면 노드별 뉴스도 매일 갱신 때 함께(노드마다 7일에 한 번)
        hanjang.run_app(conn, code, P, collect_news=bool(not offline and (_nw.naver_key() or _nw.naver_problem())))  # 키가 거절돼도 구글로
    except Exception as e:                 # noqa: BLE001
        stats.notes.append(f"노드 판정(앱) 실패: {type(e).__name__}")
    db.timing_mark("T탭 앱 판정")
    stats.timing = db.timing_end()
    report["items"] += val["checks"]
    for c in val["checks"]:
        report["summary"][c["level"]] = report["summary"].get(c["level"], 0) + 1
    if own:
        conn.close()
    return {"periods": P, "stats": stats.as_dict(), "need": need, "validation": report, "had_data": existed > 0}


# B탭 [다시 받기]: 수집 기록의 출처 이름 → 기다리는 기간을 무시할 출처(fetched_recently에 쓰는 이름)
REFETCH = {"fg_highlight": ["fg_highlight"], "news": ["news"], "price": ["price"], "kiwoom_daily": ["price"], "consensus": ["consensus"], "consensus_src": ["consensus"],
           "consensus_hist": ["consensus_hist"], "segments": ["segments"], "dart_events": ["dart_events"], "dart_disclosures": ["dart_disclosures"],
           "dart_company": ["dart_company"], "dart_report": ["dart_report"], "dart_shares": ["dart_shares"], "dart_xbrl": ["dart_xbrl"], "dart_capital": ["dart_capital"],
           "kiwoom_info": ["kiwoom_info"], "kiwoom_flows": ["kiwoom_flows"], "profile_wr": ["profile_wr"], "profile_dart": ["profile_dart"],
           "hj_news": ["hj_news"], "ecos_rf": ["ecos_rf"], "value5_xbrl": ["value5_xbrl"]}


def refetch(code, sources, base_year=None, conn=None):
    """고른 출처만 기다리는 기간을 무시하고 지금 다시 받기(나머지는 평소대로). 반환: {출처: 새 기록 요약}"""
    force = {f for s in sources for f in REFETCH.get(s, [])}
    if not force:
        raise ValueError("다시 받을 수 있는 출처가 없습니다")
    own = conn is None
    conn = conn or db.connect()
    start = conn.execute("SELECT COALESCE(MAX(id), 0) FROM fetch_log").fetchone()[0]
    db.FORCE.update(force)
    try:
        analyze(code, base_year, conn=conn)
    finally:
        db.FORCE.difference_update(force)
    res = {}
    for r in conn.execute("SELECT source, key, ok, n_items, note FROM fetch_log WHERE id>? AND stock_code=? ORDER BY id", (start, code)):
        if r["source"] in sources:
            res[r["source"]] = {"ok": bool(r["ok"]), "n": r["n_items"], "note": (r["note"] or "")[:150]}
    if own:
        conn.close()
    return res


PREP = {"running": False, "done": 0, "total": 0, "current": None, "finished_at": None}


def prepare_roa(base_year=None, wait=None):
    """새 버전 설치 뒤 한 번: 새 해석·계산 규칙이 아직 적용 안 된 회사는 원본 재해석·증자 내역·다시 계산(2026-11-28),
    ROA가 아직 없는 회사의 파생값을 다시 계산(인터넷 없이)하고, FnGuide ROE·ROA 추정을 받음.
    백그라운드 수집과 겹치지 않게 수집 잠금을 잡고, 잠금이 있으면 기다림. 반환: 처리한 회사 수"""
    import time
    from . import collectlock
    P = config.periods(base_year)
    conn = db.connect()
    try:
        todo = [r["stock_code"] for r in conn.execute(
            "SELECT c.stock_code FROM companies c WHERE EXISTS (SELECT 1 FROM facts f WHERE f.stock_code=c.stock_code AND f.metric='acc_assets') "
            "AND NOT EXISTS (SELECT 1 FROM facts f WHERE f.stock_code=c.stock_code AND f.metric='roa' AND f.value IS NOT NULL)")]
        have_new = {r[0] for r in conn.execute("SELECT DISTINCT stock_code FROM consensus WHERE metric='revenue_fg'")}
        need_fg = [r["stock_code"] for r in conn.execute("SELECT stock_code FROM companies")
                   if not db.fetched_recently(conn, "fg_highlight", r["stock_code"], config.TTL_DAYS["consensus"])
                   or r["stock_code"] not in have_new]      # 2026-11-26: 매출·영업이익·EPS 추정도 받는 판 — 아직 없는 회사는 한 번 더(추정치 없는 회사는 기록으로 판단)
        none_ok = {r[0] for r in conn.execute("SELECT DISTINCT key FROM fetch_log WHERE source='fg_highlight' AND ok=1 AND note LIKE '추정치 없음%' "
                                              "AND fetched_at >= '2026-11-26'")}
        need_fg = [c for c in need_fg if c not in none_ok or not db.fetched_recently(conn, "fg_highlight", c, config.TTL_DAYS["consensus"])]
    finally:
        pass
    try:
        recalc = recalc_todo(conn)
    except Exception:          # noqa: BLE001
        recalc = []
    finally:
        conn.close()
    codes = list(dict.fromkeys(recalc + todo + need_fg))
    if not codes:
        return 0
    t0 = time.time()
    while not collectlock.acquire("server", kind="새 버전 준비(다시 계산·ROA)", total=len(codes)):
        if wait is not None and time.time() - t0 > wait:
            return 0
        time.sleep(30)
    PREP.update(running=True, done=0, total=len(codes), current=None, finished_at=None)
    has_key = dart.has_key()
    n = 0
    ka = collectlock.keepalive().__enter__()
    try:
        conn = db.connect()
        for i, code in enumerate(codes):
            if not collectlock.heartbeat(current=code, done=i, total=len(codes), kind="새 버전 준비(다시 계산·ROA)"):
                break
            PREP.update(done=i, current=code)
            try:
                if code in recalc:                               # 새 해석·계산 규칙(2026-11-28): 원본 재해석 + 증자 내역 + 다시 계산
                    recalc_one(conn, code, P, has_key)
                elif code in todo:
                    compute(conn, code, P)                       # ROA 실적(인터넷 없이)
                if code in need_fg:
                    try:
                        url, est, act = fnguide.fetch_highlight(code)
                        if est:
                            ingest_consensus(conn, code, est, "FnGuide 하이라이트", db.today(), url)
                        for y, v in act.items():
                            for k, val in v.items():
                                db.add_observation(conn, code, y, f"{k}_fnguide", val, unit="%", basis="연결", source="FnGuide",
                                                   source_ref=url, report_year=y, col="Financial Highlight")
                        conn.commit()
                        db.log_fetch(conn, "fg_highlight", code, code, True, len(est) + len(act), None if est else "추정치 없음(실적만)")
                    except fnguide.ConsensusUnavailable as e:
                        db.log_fetch(conn, "fg_highlight", code, code, False, 0, str(e)[:200])
                n += 1
            except Exception:      # noqa: BLE001  한 회사가 실패해도 다음 회사
                continue
        conn.close()
    finally:
        PREP.update(running=False, done=n, current=None, finished_at=db.now())
        ka.__exit__()
        collectlock.release()
    return n


def update_price(code, base_year=None, conn=None):
    """A탭 [주가만 새로 받기]: 기준일 주가(키움 수정주가 일봉 1순위, 실패하면 네이버)만 받고 시가총액 등 파생값만 다시 계산.
    공시·컨센서스·뉴스·판정은 건너뜀(빠르게). 반환: {"stats": ...}"""
    P = config.periods(base_year)
    own = conn is None
    conn = conn or db.connect()
    stats = Stats()
    db.timing_start()
    from .collectors import kiwoom
    import datetime as _d
    got = False
    try:
        if kiwoom.find_cli():
            try:
                stats.req("Kiwoom")
                pdata = kiwoom.daily(code, _d.date.today().strftime("%Y%m%d"), pages=1)
                if ingest_prices(conn, code, pdata, P["current"], stats):
                    refresh_price_history(conn, code, P, stats)     # 새 분할·증자로 과거 수정주가가 바뀜 → 10년을 한 기준으로
                db.log_fetch(conn, "price", f"{code}:asof", code, True, len(pdata["rows"]), "키움(주가만)")
                db.log_fetch(conn, "kiwoom_daily", code, code, True, len(pdata["rows"]))
                got = True
            except kiwoom.KiwoomUnavailable as e:
                if not isinstance(e, kiwoom.KiwoomPaused):
                    db.log_fetch(conn, "kiwoom_daily", code, code, False, 0, str(e)[:200])
                stats.notes.append(f"키움 주가 실패 → 네이버로: {e}")
        if not got:
            try:
                stats.req("Naver")
                pdata = prices.fetch_naver_daily(code, count=520)
                ingest_prices(conn, code, pdata, P["current"], stats)
                db.log_fetch(conn, "price", f"{code}:asof", code, True, len(pdata["rows"]), "네이버(주가만)")
                got = True
            except prices.PriceUnavailable as e:
                db.log_fetch(conn, "price", f"{code}:asof", code, False, 0, str(e))
                stats.notes.append(f"주가 미확보: {e}")
        if got:
            compute(conn, code, P, stats)          # 시가총액·PER·PBR 같은 파생값(인터넷 없이)
            db.timing_mark("계산")
        stats.timing = db.timing_end()
        return {"stats": stats.as_dict(), "ok": got}
    finally:
        if own:
            conn.close()
