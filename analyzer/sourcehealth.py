"""출처 고장 경보(2026-11-26) — 출처가 조용히 고장 나면 바로 알 수 있게

- 수집 기록(fetch_log)을 출처별로 묶어 최근 24시간·7일 성공률을 셈. '자료가 원래 없음'(공시 전·추정치 없음 등)은 실패로 세지 않음.
- 시험 수집(카나리아): 하루 한 번 삼성전자(005930)로 출처마다 받아 보기 — 늘 자료가 있는 회사라 실패하면 '출처 형식이 바뀌었거나 막힘'.
  (FnGuide가 개편돼 모든 회사에서 고장 났는데 WiseReport가 먼저 성공해 드러나지 않았던 일을 막기 위함)
- 경보: 시험 수집 실패, 또는 24시간 안에 시도 3번 이상인데 성공 0, 또는 시도 5번 이상인데 성공률 50% 미만.
  서로 다른 출처를 묶은 줄(시장 온도)은 출처마다 따로 판정하고, 문제인 출처 이름을 적음(2026-12-24).
  인터넷 자체가 끊긴 경우(모든 출처가 동시에 실패)는 '인터넷 연결 확인'으로 따로 안내.
"""
import datetime as dt
import re

from . import db

CANARY = "005930"
# 이름 → (수집 기록 출처, 대상 조건 SQL 또는 None)
SOURCES = [
    ("DART 공시", [("dart_disclosures", None), ("dart_events", None)]),
    ("DART 재무제표", [("dart_report", None), ("dart_xbrl", None), ("dart_capital", None)]),
    ("WiseReport 컨센서스", [("consensus_src", "key LIKE '%:WiseReport'"), ("consensus_hist", None)]),
    ("FnGuide", [("fg_highlight", None), ("consensus_src", "key LIKE '%:FnGuide'")]),
    ("주가(키움·네이버)", [("price", None), ("kiwoom_daily", None)]),
    ("키움 종목정보·수급", [("kiwoom_info", None), ("kiwoom_flows", None)]),
    ("뉴스", [("news", None), ("hj_news", None)]),
    ("네이버 뉴스(보조)", [("news_nv", None)]),
    ("기업개요(WiseReport·DART)", [("profile_wr", None), ("profile_dart", None)]),
    ("시장 온도(ECOS·FnGuide·거래소·공공데이터포털)", [("market_ecos", None), ("market_fg", None), ("market_krxapi", None), ("market_dg", None)]),
]
# 서로 다른 출처를 한 줄로 묶은 것: 시도를 합쳐 세면 한 곳의 재시도 실패가 전체 고장처럼 보이고, 거꾸로 한 곳의 고장이 묻힘
# → 출처마다 따로 판정(2026-12-24). alt = 같은 자료를 대신 줄 수 있는 출처(그쪽이 24시간 안에 성공했으면 경보 안 함)
MARKET = "시장 온도(ECOS·FnGuide·거래소·공공데이터포털)"
PARTS = {MARKET: [("market_ecos", "한국은행 ECOS", None), ("market_fg", "FnGuide", None),
                  ("market_dg", "공공데이터포털", "market_krxapi"), ("market_krxapi", "거래소 Open API(예비)", "market_dg")]}
# 실패로 세지 않을 메모(자료가 원래 없는 경우)
NOT_FAIL = re.compile(r"없음|아직|미공시|추정치|해당 없|공시 전|재무제표가 없는|오늘은|파일이 존재하지 않|조회된 데이타가 없|<status>01[34]</status>|HTTP 429|일시 차단")
THROTTLED = re.compile(r"HTTP 429|일시 차단")
THROTTLE_DAYS = 3        # 일시 차단만 이어지고 이 날수 동안 성공이 한 번도 없으면 그때는 경보(2026-12-07)


def _is_fail(r):
    if not r["ok"] and r.get("src") == "profile_wr" and not r["note"]:
        return False      # 예전 기록: 기업개요 칸이 원래 없는 회사(리츠 등)를 메모 없이 실패로 적었음(2026-11-28 고침)
    return not r["ok"] and not NOT_FAIL.search(str(r["note"] or ""))


def run_canary(conn, force=False):
    """하루 한 번 출처마다 삼성전자로 시험 수집. 결과는 수집 기록(source='canary', key=출처 이름)에 남김"""
    from .collectors import fnguide, kiwoom, news, prices, wisereport
    if force:
        kiwoom.clear_pause()          # [시험 수집 지금 다시]: IP를 등록한 뒤 바로 확인할 수 있게

    def price():
        if kiwoom.find_cli():
            try:
                return kiwoom.daily(CANARY, dt.date.today().strftime("%Y%m%d"))
            except kiwoom.KiwoomPaused:
                pass                  # 키움이 IP 문제로 쉬는 중 → 실제 수집과 같이 네이버로
        return prices.fetch_naver_daily(CANARY, count=30)
    tests = [
        ("WiseReport 컨센서스", lambda: len(wisereport.fetch(CANARY)[1]) > 0),
        ("FnGuide", lambda: len(fnguide.fetch_highlight(CANARY)[1]) > 0 and len(fnguide.fetch(CANARY)[1]) > 0),
        ("주가(키움·네이버)", lambda: len(price()["rows"]) > 0),
        ("뉴스", lambda: len(news.fetch("삼성전자", dt.date.today() - dt.timedelta(days=7))[2]) > 0),
    ]
    if force:
        news._NAVER_BAD.clear()
    if news.naver_key() or news.naver_problem():      # 키가 있을 때만 — 거절되면 바로 알 수 있게(예전에는 조용히 구글로만 받음)
        def nv():
            if news.naver_problem():
                raise news.NaverAuthError(news.naver_problem())
            return len(news.naver("삼성전자", dt.date.today() - dt.timedelta(days=1), max_pages=1)[1]) > 0
        tests.append(("네이버 뉴스(보조)", nv))
    import time
    out = {}
    for name, fn in tests:
        last = db.last_fetch(conn, "canary", name)
        if not force and last is not None:
            age_h = (dt.datetime.now() - dt.datetime.fromisoformat(last["fetched_at"])).total_seconds() / 3600
            if (last["ok"] and age_h < 24) or (not last["ok"] and age_h < 2):    # 성공은 하루 한 번, 실패는 2시간 뒤 다시
                continue
        ok, note = False, None
        for attempt in range(2):            # 순간적인 연결 끊김으로 경보가 뜨지 않게 한 번 더(5초 뒤)
            try:
                ok = bool(fn())
                note = None if ok else "삼성전자인데 값이 비어 있음 — 출처 형식이 바뀌었을 수 있음"
            except Exception as e:      # noqa: BLE001
                ok, note = False, f"{type(e).__name__}: {e}"[:200]
            if ok:
                break
            if attempt == 0:
                time.sleep(5)
        db.log_fetch(conn, "canary", name, CANARY, ok, 1 if ok else 0, note)
        out[name] = ok
    return out


def _sig(note):
    """실패 메모 → 원인 묶음 이름(숫자·종목코드는 빼고)"""
    n = str(note or "")
    if "8050" in n:
        return "키움 8050(IP 미등록으로 거절)"
    if "CERTIFICATE_VERIFY_FAILED" in n or "certificate verify failed" in n:
        return "인증서 검증 실패(SSL)"
    if re.search(r"timed out|시간 초과|timeout", n, re.I):
        return "응답 시간 초과"
    if re.search(r"HTTP Error 5\d\d|HTTP 5\d\d", n):
        return "상대 서버 오류(HTTP 5xx)"
    if re.search(r"getaddrinfo|Name or service|연결|refused|reset|URLError", n, re.I):
        return "접속 실패"
    if "JSON" in n:
        return "응답이 JSON이 아님(서버 점검·일시 오류 가능)"
    if "토큰" in n:
        return "토큰 요청 실패"
    return re.sub(r"\s*\(\s*\d*\s*\)|\d+", "", n).strip()[:60] or "메모 없음"


def diagnose(recs, now):
    """최근 7일 실패를 원인별로 묶고, 키움 8050은 성공과의 시간 관계로 원인을 좁힘(2026-12-10). 반환: [문장]"""
    fails = [r for r in recs if _is_fail(r)]
    if not fails:
        return []
    groups = {}
    for r in fails:
        groups.setdefault(_sig(r["note"]), []).append(r["fetched_at"])
    out = [f"{k} {len(v)}건({min(v)[5:16]} ~ {max(v)[5:16]})" for k, v in sorted(groups.items(), key=lambda x: -len(x[1]))[:4]]
    k8 = sorted(groups.get("키움 8050(IP 미등록으로 거절)", []))
    if k8:
        oks = sorted(r["fetched_at"] for r in recs if r["ok"])
        mixed = [t for t in oks if k8[0] < t < k8[-1]]
        after = [t for t in oks if t > k8[-1]]
        hours = sorted({int(t[11:13]) for t in k8})
        if after:
            out.append(f"→ 마지막 8050({k8[-1][5:16]}) 뒤로 성공 {len(after)}건 — 지금 수집하는 장소의 IP는 등록돼 있음")
        if mixed:
            out.append(f"→ 8050 사이사이 성공 {len(mixed)}건이 섞여 있음: 등록된 IP와 다른 IP로 나가는 때가 있다는 뜻 "
                       f"(실패 시각대 {', '.join(f'{h}시' for h in hours[:8])}). 흔한 원인: 공유기·통신사가 공인 IP를 바꿈, IPv6로 나감, VPN·보안 프로그램, "
                       "다른 장소(회사·노트북 이동)에서 수집. 그 시각대의 공인 IPv4·IPv6를 키움 「API 사용신청」의 등록 IP와 비교할 것")
        elif not after:
            out.append(f"→ {k8[0][5:16]}부터 계속 8050: 그때 공인 IP가 바뀐 것 — 지금 IP를 등록해야 함")
    return out


KIWOOM = "키움 종목정보·수급"


def _kiwoom_ip(conn, r1, d1):
    """키움 8050(IP 문제) 판정 → (경보 문구 또는 None, 안내 문구 또는 None, 8050을 뺀 24시간 기록).
    8050 뒤에 성공이 있으면 지금은 되는 것 → 경보하지 않고 안내. 최근 호출이 3번 넘게 이어서 8050이면 막힌 것 → 경보"""
    is_ip = lambda r: not r["ok"] and "8050" in str(r["note"] or "")
    seq = [dict(r) for r in conn.execute("SELECT ok, note, fetched_at FROM fetch_log WHERE source IN ('kiwoom_info','kiwoom_flows','kiwoom_daily') "
                                         "AND fetched_at>=? ORDER BY id", (d1,))]
    ip = [r for r in seq if is_ip(r)]
    if not ip:
        return None, None, r1
    rest = [r for r in r1 if not is_ip(r)]
    tail = 0
    for r in reversed(seq):
        if not is_ip(r):
            break
        tail += 1
    span = f"{ip[0]['fetched_at'][5:16]} ~ {ip[-1]['fetched_at'][5:16]}"
    if tail >= 3:
        return f"{seq[-tail]['fetched_at'][5:16]}부터 IP 문제(8050)로 막힘 — 지금 공인 IP를 키움에 등록해야 함", None, rest
    if tail:
        return None, f"마지막 호출이 IP 문제(8050)로 거절됨({ip[-1]['fetched_at'][5:16]}) — 30분마다 다시 확인", rest
    return None, f"지금은 정상 — 24시간 안 IP 문제(8050) 실패 {len(ip)}건({span}) 뒤 다시 성공", rest


def _parts(name, recs, d1, now):
    """묶음 출처를 하나씩 판정 → [{label, n1, ok1, last_ok, state, alarm, note, diag}]. 기록이 없는 출처는 뺌.
    down = 24시간 안에 3번 이상 시도했는데 성공 없음, failing = 마지막 시도가 실패(24시간 안 성공이 있거나 시도가 적음)"""
    by = {src: sorted((r for r in recs if r["src"] == src), key=lambda r: r["fetched_at"]) for src, _, _ in PARTS[name]}
    fresh = {src: any(r["ok"] and r["fetched_at"] >= d1 for r in rs) for src, rs in by.items()}
    lab = {src: label for src, label, _ in PARTS[name]}
    out = []
    for src, label, alt in PARTS[name]:
        rs = by[src]
        if not rs:
            continue
        r1 = [r for r in rs if r["fetched_at"] >= d1]
        f1 = sum(1 for r in r1 if _is_fail(r))
        state = "ok" if not r1 or not _is_fail(r1[-1]) else ("down" if f1 >= 3 and f1 == len(r1) else "failing")
        # 대신 받는 중 = 그 출처의 마지막 시도가 성공. 경보를 미루는 조건은 24시간 안 성공(자료가 하루 안쪽)
        by_alt = lab[alt] if state != "ok" and alt and fresh.get(alt) and by[alt][-1]["ok"] else None
        out.append({"src": src, "label": label, "n1": len(r1), "ok1": len(r1) - f1, "state": state, "alt": by_alt,
                    "last_ok": max((r["fetched_at"] for r in rs if not _is_fail(r)), default=None),
                    "note": str(r1[-1]["note"] or "")[:160] if state != "ok" else None,
                    "alarm": state == "down" and not (alt and fresh.get(alt)), "diag": diagnose(rs, now)})
    return out


def status(conn, now=None):
    """출처별 상태. 반환: {'rows': [...], 'alarms': [...], 'offline': bool}"""
    now = now or dt.datetime.now()
    d1, d7 = (now - dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"), (now - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    rows, alarms = [], []
    canary = {r["key"]: r for r in conn.execute(
        "SELECT key, ok, note, fetched_at FROM fetch_log WHERE id IN (SELECT MAX(id) FROM fetch_log WHERE source='canary' GROUP BY key)")}
    for name, parts in SOURCES:
        recs = []
        for src, cond in parts:
            recs += [dict(r) for r in conn.execute(
                f"SELECT ok, note, fetched_at, source src FROM fetch_log WHERE source=? AND fetched_at>=? {('AND ' + cond) if cond else ''}", (src, d7))]
        r1 = [r for r in recs if r["fetched_at"] >= d1]
        f1 = sum(1 for r in r1 if _is_fail(r))
        f7 = sum(1 for r in recs if _is_fail(r))
        ok1, ok7 = len(r1) - f1, len(recs) - f7
        last_fail = next((r for r in sorted(recs, key=lambda r: r["fetched_at"], reverse=True) if _is_fail(r)), None)
        last_ok = max((r["fetched_at"] for r in recs if not _is_fail(r)), default=None)
        can = canary.get(name)
        row = {"name": name, "n1": len(r1), "ok1": ok1, "n7": len(recs), "ok7": ok7,
               "rate7": round(ok7 / len(recs) * 100) if recs else None, "last_ok": last_ok,
               "last_fail": last_fail["note"][:160] if last_fail and last_fail.get("note") else None,
               "canary": None if not can else {"ok": bool(can["ok"]), "at": can["fetched_at"], "note": can["note"]}}
        parts_v = _parts(name, recs, d1, now) if name in PARTS else None
        if parts_v is not None:
            row["parts"] = [{k: v for k, v in p.items() if k != "diag"} for p in parts_v]
        why = None
        thr = [r for r in recs if not r["ok"] and THROTTLED.search(str(r["note"] or ""))]
        can_thr = bool(can and not can["ok"] and THROTTLED.search(str(can["note"] or "")))
        row["throttled"] = (can["note"] if can_thr else (thr[-1]["note"] if thr and thr[-1]["fetched_at"] >= d1 else None))
        d3 = (now - dt.timedelta(days=THROTTLE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        real_ok = max((r["fetched_at"] for r in recs if r["ok"]), default=None)
        if (thr or can_thr) and not (real_ok and real_ok >= d3) and min([r["fetched_at"] for r in thr] + ([can["fetched_at"]] if can_thr else [])) < d3:
            why = f"{THROTTLE_DAYS}일 넘게 일시 차단(HTTP 429)만 이어지고 성공이 없음 — 요청을 줄이거나 다른 뉴스 출처가 필요함"
        elif can_thr:
            why = None                              # 일시 차단: 고장 아님 → 경보 대신 '출처 상태'에 표시만
        elif can and not can["ok"] and can["fetched_at"] >= d1:
            why = f"시험 수집(삼성전자) 실패 — {can['note'] or ''}"[:200]
        elif parts_v is not None:
            down = [p for p in parts_v if p["alarm"]]
            if down:
                why = " · ".join(f"{p['label']} 최근 24시간 {p['n1']}번 모두 실패" for p in down)
                row["last_fail"] = " / ".join(f"{p['label']}: {p['note']}" for p in down)[:300]
        elif name == KIWOOM:
            why, row["info"], rest = _kiwoom_ip(conn, r1, d1)
            bad = sum(1 for r in rest if _is_fail(r))
            if not why and len(rest) >= 3 and bad == len(rest):
                why = f"최근 24시간 {len(rest)}번 모두 실패" + (" (IP 문제 제외)" if len(rest) != len(r1) else "")
            elif not why and len(rest) >= 5 and (len(rest) - bad) / len(rest) < 0.5:
                why = f"최근 24시간 성공 {len(rest) - bad}/{len(rest)}" + (" (IP 문제 제외)" if len(rest) != len(r1) else "")
            from .collectors import kiwoom
            until = kiwoom.paused_until()
            if until and not why:
                row["info"] = f"IP 문제(8050)로 {dt.datetime.fromtimestamp(until):%H:%M}까지 쉬는 중 — 주가는 네이버에서 받음"
        elif len(r1) >= 3 and ok1 == 0:
            why = f"최근 24시간 {len(r1)}번 모두 실패"
        elif len(r1) >= 5 and ok1 / len(r1) < 0.5:
            why = f"최근 24시간 성공 {ok1}/{len(r1)}"
        row["alarm"] = why
        row["diag"] = diagnose(recs, now) if parts_v is None else [f"{p['label']}: {x}" for p in parts_v for x in p["diag"]]
        row["_recs"] = recs
        rows.append(row)
    # 시험 수집이 인증서 오류로 실패: 같은 시각(±30분)에 다른 출처는 성공했는지 → 한 사이트만의 문제인지 이 PC 쪽 문제인지
    for row in rows:
        can = row["canary"]
        if can and not can["ok"] and re.search(r"CERTIFICATE_VERIFY_FAILED|certificate verify failed", str(can["note"] or "")):
            t = dt.datetime.fromisoformat(can["at"])
            lo, hi = (t - dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"), (t + dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
            near = {o["name"]: (sum(1 for r in o["_recs"] if lo <= r["fetched_at"] <= hi and r["ok"]),
                                sum(1 for r in o["_recs"] if lo <= r["fetched_at"] <= hi and _is_fail(r))) for o in rows if o is not row}
            okn = [f"{k} 성공 {a}" for k, (a, b) in near.items() if a]
            badn = [f"{k} 실패 {b}" for k, (a, b) in near.items() if b]
            row["diag"].append("→ 인증서 검증 실패: 받은 인증서 묶음 끝이 이 PC가 믿지 않는 자체 서명 인증서라는 뜻. "
                               + (f"같은 시각(±30분) 다른 출처는 정상({', '.join(okn[:4])}) → 이 사이트 쪽 인증서 교체 또는 이 사이트만 가로채는 보안 프로그램·통신사 차단 페이지일 가능성"
                                  if okn and not badn else
                                  f"같은 시각 다른 출처도 실패({', '.join(badn[:4])}) → 이 PC·공유기 쪽(백신 HTTPS 검사, 공유기 점검, 공용 와이파이 로그인 화면) 가능성"
                                  if badn else "같은 시각에 다른 출처 기록이 없어 어느 쪽인지 가리지 못함")
                               + " · 브라우저로 그 사이트를 열어 인증서가 정상(공인 인증기관 발급)이면, Windows가 그 인증기관의 최상위 인증서를 아직 내려받지 않아 "
                               "파이썬만 못 믿었을 수 있음(브라우저로 한 번 열면 Windows가 내려받음) → B탭 '시험 수집 지금 다시'로 확인")
    for row in rows:
        row.pop("_recs", None)
    bad = [r for r in rows if r["alarm"]]
    tried = [r for r in rows if r["n1"] or r["canary"]]
    offline = len(tried) >= 3 and len(bad) == len(tried)          # 모든 출처가 같이 실패 → 인터넷 연결 문제일 가능성
    for r in bad:
        alarms.append({"name": r["name"], "why": r["alarm"], "last_fail": r["last_fail"]})
    return {"rows": rows, "alarms": alarms, "offline": offline, "at": now.strftime("%Y-%m-%d %H:%M")}
