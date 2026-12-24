"""시장 온도(1단계, 2026-12-17): 코스피 전체가 자기 과거 대비 지금 어디쯤인가 — 냉각 / 적정 / 과열 / 신호 엇갈림.

자료(모두 로그인 없이, 받은 값 그대로 저장 · 계산값은 계산값으로 표시):
- 한국은행 ECOS 901Y014 「주식시장(월,년)」(원자료 한국거래소, 공식): 코스피 PER(1110000)·배당수익률(1100000)·종가(1070000)·
  시가총액(1040000)·거래대금(1060000). 월 자료, 보통 1~1.5개월 늦음. 키는 국고채 금리와 같은 ECOS 키(rates.api_key).
- ECOS 902Y023 「주요국제금리」 장기금리(IRLT) 한국(KOR)(원자료 OECD, 공식) — 이익수익률 − 장기금리 계산용.
- FnGuide 기업정보 '업종 분석'(wcomp.fnguide.com/CompanyInfo/SectorAnalysis?cmp_cd=005930, 정보업체) 의 KOSPI 줄:
  최근 5개 연말 PBR·보통주 시가총액(기말)·지배 순자산·PER·지배 순이익. 화면 정의: PBR = 보통주 시가총액 ÷ 지배 순자산.
  같은 회사 Snapshot(snpSector)의 '코스피' 시가총액(전일자) — 지금 PBR 계산(①)용.
- (선택) 한국거래소 정보데이터시스템에서 사용자가 직접 로그인해 내려받은 '지수 PER/PBR/배당수익률' CSV — 긴 PBR 과거용.
  앱은 로그인하지 않는다. 겹치는 연말 PBR을 FnGuide 값과 대조해 엉뚱한 파일(코스닥 등)은 거부한다.

계산(화면에 '계산' 표시):
- 자국 위치 = 그 지표의 과거 월 값 가운데 지금 값보다 낮은 비율(0~100, 같은 값은 절반). 60개월 미만이면 내지 않음.
- 온도 점수 = '뜨거운 쪽'이 100이 되게 맞춘 위치(배당수익률·이익수익률−금리는 낮을수록 뜨거움 → 100 − 위치).
- 축 점수 = 축 안 지표 점수의 평균. 판정: 80 이상 축 2개 이상(20 이하 없음) 과열 / 20 이하 축 2개 이상(80 이상 없음) 냉각 /
  80 이상과 20 이하가 함께 있으면 신호 엇갈림 / 나머지 적정. 매매 신호가 아니라 '지금 위치' 표시다.
- PER 계단: 지수가 5% 안에서 움직였는데 PER이 25% 넘게 바뀐 달 = 이익 기준(분모) 교체로 보임 → 표시만.
- 지금 PBR ① = FnGuide 전일 시가총액 ÷ 최근 연말 지배 순자산 / ② = 최근 연말 PBR × (ECOS 최근 월 코스피 ÷ 그해 12월 코스피).
"""
import csv
import datetime as dt
import io
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from . import config

VERSION = 1
UA = "corp-analyzer/1.0 (personal research; github.com/onedragon218-cpu/claude)"
FG_SECTOR = "https://wcomp.fnguide.com/CompanyInfo/SectorAnalysis?cmp_cd=005930"
FG_SNAP = "https://wcomp.fnguide.com/CompanyInfo/Snapshot?cmp_cd=005930"
ECOS = "https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/1000/{stat}/M/{start}/{end}/{items}"
SERIES = {   # 이름 → (통계표, 항목 경로, 시작 월, 설명)
    "per": ("901Y014", "1110000", "200401", "코스피 PER(배)"),
    "dy": ("901Y014", "1100000", "200401", "코스피 배당수익률(%)"),
    "close": ("901Y014", "1070000", "200002", "코스피 종가"),
    "cap": ("901Y014", "1040000", "200501", "코스피 시가총액(천원)"),
    "tval": ("901Y014", "1060000", "200501", "코스피 거래대금(천원, 월 합계)"),   # 열기 = 거래대금 ÷ 시가총액(2026-12-17 주식 수 회전율에서 바꿈)
    "rate": ("902Y023", "IRLT/KOR", "199101", "한국 장기금리(%)"),
}
MIN_HIST = 60          # 자국 위치를 내는 최소 월 수
HOT, COLD = 80, 20
RETRY_H = 2            # 받기 실패 뒤 다시 시도까지(시간)
KRX_CLOSE_TOL = 0.001  # 거래소 파일 월말 종가 vs ECOS 월말 종가(같은 거래소 값이라 사실상 같아야 함)
KRX_EXT_M = 3          # 거래소 파일 마지막 달 뒤로 지수 변화로 이어 계산하는 최대 달 수. 12→3(2026-12-23: 10개월 이은 1.84배가 실제 1.43배와 29% 어긋남 — 거래소는 해 중간에도 순자산을 갱신)
KRX_OLD_M = 12         # 그 뒤로도 이 달 수까지는 거래소 값을 보여 주되 위치·점수는 내지 않음(새 파일 필요)
PBR_STEP = 0.05        # PBR 계단: 지수 변화로 설명되지 않는 PBR 변화가 이보다 크면 순자산 기준 교체로 보임
FG_TOL = 0.20          # 거래소 파일 연말 PBR vs FnGuide 연말 PBR 허용 차이(정의가 조금 달라 넉넉히)


_MK_LOCK = threading.RLock()


def path():
    return os.path.join(config.DATA_DIR, "market.json")


def load():
    try:
        with open(path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(d):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    tmp = path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=0)
    os.replace(tmp, path())


def _num(v):
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "-", "N/A", "–"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------- 받기
def fetch_ecos(key, today=None):
    """→ {이름: {YYYYMM: 값}}. 실패는 예외(주소에 키가 있으므로 메시지에 주소를 넣지 않음)"""
    from .rates import _rows
    today = today or dt.date.today()
    end = today.strftime("%Y%m")
    out = {}
    for name, (stat, items, start, _) in SERIES.items():
        rows = _rows(ECOS.format(key=key, stat=stat, start=start, end=end, items=items))
        out[name] = {r["TIME"]: float(r["DATA_VALUE"]) for r in rows
                     if r.get("DATA_VALUE") not in (None, "") and re.fullmatch(r"\d{6}", str(r.get("TIME", "")))}
    return out


def _get(url, referer=None, tries=2):
    import time
    req = urllib.request.Request(url, headers={"User-Agent": UA, **({"Referer": referer} if referer else {})})
    for i in range(tries):           # 접속이 잠깐 끊기는 일이 있어 한 번 더(2026-12-17 개발 환경에서 확인)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(3)


def _js_obj(text, name):
    """페이지 스크립트 안 'name : {...}' JSON 하나"""
    m = re.search(re.escape(name) + r"\s*:\s*", text)
    if not m:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[m.end():])[0]
    except ValueError:
        return None


def parse_fg_sector(text):
    """FnGuide 업종 분석 화면 → {연도: {'pbr','cap','equity','per','ni'}} (KOSPI 줄, 단위 억원·배)"""
    out = {}
    for name, ratio, lv2 in (("secAnal2", "pbr", {"보통주시가총액(기말)": "cap", "순자산": "equity"}),
                             ("secAnal1", "per", {"보통주시가총액(기말)": "cap", "순이익 (지배)": "ni"})):
        d = _js_obj(text, name)
        if not d:
            continue
        years = {}
        for h in d.get("header") or []:
            m = re.match(r"(20\d\d)", str(h.get("NM") or ""))
            if m:
                years[h["ID"]] = int(m.group(1))
        cur = None
        for r in d.get("data") or []:
            nm = str(r.get("NM") or "").strip()
            if str(r.get("LVL")) == "1":
                cur = nm
                if nm.upper() == "KOSPI":
                    for fid, y in years.items():
                        v = _num(r.get(fid))
                        if v is not None:
                            out.setdefault(y, {})[ratio] = v
                continue
            if cur and cur.upper() == "KOSPI" and nm in lv2:
                for fid, y in years.items():
                    v = _num(r.get(fid))
                    if v is not None:
                        out.setdefault(y, {})[lv2[nm]] = v
    return out


def parse_fg_snapshot(text):
    """Snapshot snpSector → 코스피 시가총액(억원, 전일자) 또는 None"""
    d = _js_obj(text, "snpSector")
    if not d:
        return None
    col = next((k for k, v in (d.get("header") or {}).items() if str(v).strip() == "코스피"), None)
    if not col:
        return None
    row = next((r for r in d.get("data") or [] if str(r.get("NAME_S") or "").strip() == "시가총액"), None)
    return _num(row.get(col)) if row else None


def refresh(conn=None, force=False, now=None):
    with _MK_LOCK:                 # 받는 중에 거래소 파일을 넣으면 서로 덮어쓰지 않게 차례로
        return _refresh(conn, force, now)


def _refresh(conn=None, force=False, now=None):
    """하루 한 번 ECOS·FnGuide를 다시 받아 market.json 에 저장. 반환: {'ecos': 결과, 'fnguide': 결과}"""
    from . import db, rates
    now = now or dt.datetime.now()
    today = now.date().isoformat()
    d = load()
    res = {}
    recent = lambda k: (d.get(k) or "") > (now - dt.timedelta(hours=RETRY_H)).isoformat(" ", "seconds")
    missing = any(k not in (d.get("ecos") or {}) for k in SERIES) and d.get("ecos")      # 새 항목이 생기면 그날이라도 다시
    # 판이 바뀌어 처음 보는 항목이 생기면 2시간 기다리지 않고 바로 한 번 받음(2026-12-17: 거래대금 추가 직후 열기 축이 비던 문제)
    new_keys = bool(d.get("ecos")) and bool(set(SERIES) - set(d.get("ecos_keys") or []))
    if force or new_keys or ((missing or d.get("ecos_at", "")[:10] != today) and not recent("ecos_try")):
        d["ecos_try"], d["ecos_keys"] = now.isoformat(" ", "seconds"), sorted(SERIES)
        key = rates.api_key()
        if not key:
            res["ecos"] = "ECOS 키 없음(국고채 금리와 같은 키) — 코스피 PER·배당·금리를 받지 못함"
            d["ecos_note"] = res["ecos"]
        else:
            try:
                e = fetch_ecos(key, now.date())
                n = sum(len(v) for v in e.values())
                if not e.get("per") or not e.get("close"):
                    raise RuntimeError("ECOS 응답에 코스피 PER·종가가 없음")
                d["ecos"], d["ecos_at"], d["ecos_note"] = e, now.isoformat(" ", "seconds"), None
                res["ecos"] = f"성공 {n}건"
                if conn is not None:
                    db.log_fetch(conn, "market_ecos", "KOSPI", None, 1, n)
            except Exception as ex:      # noqa: BLE001
                res["ecos"] = f"실패: {type(ex).__name__}: {str(ex)[:160]}"
                d["ecos_note"] = res["ecos"]
                if conn is not None:
                    db.log_fetch(conn, "market_ecos", "KOSPI", None, 0, 0, res["ecos"])
    if force or (d.get("fg_at", "")[:10] != today and not recent("fg_try")):
        d["fg_try"] = now.isoformat(" ", "seconds")
        try:
            yrs = parse_fg_sector(_get(FG_SECTOR))
            if not any("pbr" in v and "equity" in v for v in yrs.values()):
                raise RuntimeError("FnGuide 업종 분석 화면에 KOSPI PBR·순자산 줄이 없음(화면 형식이 바뀌었을 수 있음)")
            d["fg_years"] = {str(k): v for k, v in sorted(yrs.items())}
            cap = parse_fg_snapshot(_get(FG_SNAP))
            if cap:
                daily = d.setdefault("fg_daily", {})
                daily[today] = cap
                for k in sorted(daily)[:-800]:
                    daily.pop(k)
            d["fg_at"], d["fg_note"] = now.isoformat(" ", "seconds"), None if cap else "Snapshot에서 코스피 시가총액을 못 읽음"
            res["fnguide"] = f"성공 연말 {len(yrs)}개" + (f" · 전일 시가총액 {cap:,.0f}억" if cap else " · 전일 시가총액 없음")
            if conn is not None:
                db.log_fetch(conn, "market_fg", "KOSPI", None, 1, len(yrs))
        except Exception as ex:      # noqa: BLE001
            res["fnguide"] = f"실패: {type(ex).__name__}: {str(ex)[:160]}"
            d["fg_note"] = res["fnguide"]
            if conn is not None:
                db.log_fetch(conn, "market_fg", "KOSPI", None, 0, 0, res["fnguide"])
    xkey = krx_api_key()
    if xkey and today > KRX_API_END:
        d["krx_api"] = {**(d.get("krx_api") or {}), "error": None, "ended": True,
                        "note": f"한국거래소 Open API 서비스 종료({KRX_API_END}) — 부르지 않음(지수 종가는 ECOS·FnGuide로 대신)"}
        res["krx_api"] = "종료"
    elif xkey and not force and "인증 실패" in str((d.get("krx_api") or {}).get("error") or "") \
            and str((d.get("krx_api") or {}).get("error_at") or "")[:10] == today:
        pass          # 키·이용 신청 문제는 2시간 뒤 다시 불러도 같음 → 하루 한 번만([지금 다시 받기]는 바로 부름, 2026-12-24)
    elif xkey and not (datagokr_key() and d.get("dg_daily") and not d.get("dg_note")) and (force or ((d.get("krx_api") or {}).get("at", "")[:10] != today and not recent("krx_try"))):
        d["krx_try"] = now.isoformat(" ", "seconds")
        try:
            res["krx_api"] = refresh_krx_api(d, xkey, now)
            if conn is not None:
                db.log_fetch(conn, "market_krxapi", "KOSPI", None, 1, 1)
        except Exception as ex:      # noqa: BLE001
            res["krx_api"] = f"실패: {type(ex).__name__}: {str(ex)[:160]}"
            d.setdefault("krx_api", {}).update(error=res["krx_api"], error_at=now.isoformat(" ", "seconds"))
            if conn is not None:
                db.log_fetch(conn, "market_krxapi", "KOSPI", None, 0, 0, res["krx_api"])
    gkey = datagokr_key()
    dg_at = d.get("dg_at") or ""
    due = dg_at[:10] != today or (dg_at[11:13] < "13" and now.hour >= 13)     # 전 영업일 자료는 오후 1시 이후 올라옴(활용가이드)
    if gkey and (force or (due and not recent("dg_try"))):
        d["dg_try"] = now.isoformat(" ", "seconds")
        try:
            daily = _dg_rows(dg_fetch(gkey, (now.date() - dt.timedelta(days=DG_DAYS)).strftime("%Y%m%d")))
            if not daily:
                raise DgError("응답에 '코스피' 줄이 없음")
            keep = {**(d.get("dg_daily") or {}), **daily}
            d["dg_daily"] = {k: keep[k] for k in sorted(keep)[-400:]}
            d["dg_at"], d["dg_note"] = now.isoformat(" ", "seconds"), None
            res["datagokr"] = f"성공 {len(daily)}일(최근 {max(daily)})"
            if conn is not None:
                db.log_fetch(conn, "market_dg", "KOSPI", None, 1, len(daily))
        except Exception as ex:      # noqa: BLE001
            res["datagokr"] = f"실패: {type(ex).__name__}: {str(ex)[:160]}"
            d["dg_note"], d["dg_err_at"] = res["datagokr"], now.isoformat(" ", "seconds")
            if conn is not None:
                db.log_fetch(conn, "market_dg", "KOSPI", None, 0, 0, res["datagokr"])
    st = eq_start(now if force else None)     # 과거 PBR(배경 작업, 하루 몫이 끝났으면 바로 끝남)
    if st:
        res["eq"] = st
    if res:
        save(d)
    return res


# ---------------------------------------------------------------- 공공데이터포털(금융위원회_지수시세정보, 2026-12-18, 사용자 인증키)
# 활용가이드: GET, serviceKey 주소에, 응답 JSON(resultType=json), 종가 clpr·거래대금 trPrc(원)·상장시가총액 lstgMrktTotAmt(원). PER·PBR 없음.
# 갱신: 전 영업일 자료가 다음 영업일 오후 1시 이후. 쓰임: ECOS 월 자료(약 1.5개월 늦음)와 지금 사이를 '오늘 기준' 한 줄로 채움 · 판정은 월말 그대로.
# 주의: 이 개발 환경에서는 apis.data.go.kr 접속이 막혀 실제 응답은 PC에서 처음 확인한다(키 설정 t5).
DG_URL = "https://apis.data.go.kr/1160100/GetMarketIndexInfoService_V3/getStockMarketIndex_V3"
DG_DAYS = 100           # 한 번에 받는 기간(ECOS 마지막 달 말일이 들어가야 검산 가능)
DG_TOL_CLOSE, DG_TOL_CAP = 0.005, 0.01


class DgError(Exception):
    pass


def datagokr_key():
    k = os.environ.get("DATAGOKR_KEY", "").strip()
    if k:
        return k
    from .rates import key_file
    try:
        with open(os.path.join(os.path.dirname(key_file()), "datagokr_key.txt"), encoding="utf-8-sig") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _dg_get(key, url, params):
    """공공데이터포털 GET 1번 → (줄 목록, 전체 건수). 키가 주소에 들어가므로 예외 문구에 주소·키를 넣지 않는다"""
    import urllib.error
    k = key if "%" in key else urllib.parse.quote(key, safe="")      # Encoding 키는 그대로, Decoding 키는 인코딩
    q = urllib.parse.urlencode({"resultType": "json", **params})
    req = urllib.request.Request(f"{url}?serviceKey={k}&{q}", headers={"User-Agent": UA})
    try:
        for i in range(2):               # 접속이 잠깐 끊기면 3초 뒤 한 번 더(2026-12-24, FnGuide 받기와 같은 방식). HTTP 오류는 다시 부르지 않음
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    text = r.read().decode("utf-8", "replace")
                break
            except urllib.error.HTTPError:
                raise
            except OSError:
                if i:
                    raise
                time.sleep(3)
    except urllib.error.HTTPError as e:
        why = {401: "인증 실패(401 Unauthorized) — 키가 맞지 않음(마이페이지 일반 인증키 확인)",
               403: "거절(403 Forbidden) — 이 API의 활용신청이 확인되지 않음",
               429: "일일 호출 허용량 초과"}.get(e.code, f"HTTP {e.code}")
        raise DgError(why) from None
    except urllib.error.URLError as e:
        raise DgError(f"접속 실패: {type(e.reason).__name__}") from None
    except OSError as e:                     # 응답을 읽다가 끊김·시간 초과(URLError로 감싸이지 않음)
        raise DgError(f"접속 실패: {type(e).__name__}") from None
    if text.lstrip().startswith("<"):        # 인증 오류 등은 XML로 오는 일이 있음
        m = re.search(r"<(?:returnAuthMsg|resultMsg|errMsg)>([^<]*)<", text)
        raise DgError("응답: " + (m.group(1) if m else text[:80]))
    j = json.loads(text)
    hd = (j.get("response") or {}).get("header") or {}
    if str(hd.get("resultCode")) not in ("00", "0"):
        raise DgError(f"응답: {hd.get('resultCode')} {hd.get('resultMsg')}")
    body = j["response"].get("body") or {}
    items = body.get("items") or {}
    it = items.get("item") if isinstance(items, dict) else None
    rows = it if isinstance(it, list) else ([it] if isinstance(it, dict) else [])
    try:
        total = int(body.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = len(rows)
    return rows, total


def dg_fetch(key, begin):
    """코스피 일별 줄 목록(begin 이후)"""
    return _dg_get(key, DG_URL, {"numOfRows": 200, "pageNo": 1, "idxNm": "코스피", "beginBasDt": begin})[0]


def _dg_rows(rows):
    """→ {YYYY-MM-DD: {close, tval(원), cap(원)}} — 지수명이 정확히 '코스피'인 줄만"""
    out = {}
    for r in rows:
        if str(r.get("idxNm") or "").replace(" ", "") != "코스피":
            continue
        b = re.sub(r"\D", "", str(r.get("basDt") or ""))
        c = _num(r.get("clpr"))
        if len(b) != 8 or not c:
            continue
        out[f"{b[:4]}-{b[4:6]}-{b[6:]}"] = {"close": c, "tval": _num(r.get("trPrc")), "cap": _num(r.get("lstgMrktTotAmt"))}
    return out


def _dg_month_ends(dg, before=None):
    """다 끝난 달의 마지막 거래일 값 → {YYYYMM: (날짜, 값)}. before(YYYYMM) 이전 달만(진행 중인 달 제외)"""
    last = max(dg) if dg else ""
    cur = before or (last[:4] + last[5:7])
    out = {}
    for day in sorted(dg):
        m = day[:4] + day[5:7]
        if m < cur:
            out[m] = (day, dg[day])
    return out


def dg_check(d):
    """공공데이터포털 월말 값을 ECOS 같은 달과 맞춰 봄 → {'ok': True/False/None, 'text'}"""
    dg = d.get("dg_daily") or {}
    e = d.get("ecos") or {}
    close, cap = e.get("close") or {}, e.get("cap") or {}
    me = _dg_month_ends(dg)
    both = [m for m in sorted(me) if m in close]
    if not both:
        return {"ok": None, "text": "검산할 달 없음(ECOS 마지막 달과 겹치는 날이 아직 없음)"}
    m = both[-1]
    day, v = me[m]
    dc = v["close"] / close[m] - 1
    bad = abs(dc) > DG_TOL_CLOSE
    txt = f"{m[:4]}-{m[4:]} 말 종가 {v['close']:,.2f} vs ECOS {close[m]:,.2f}({dc * 100:+.2f}%)"
    if v.get("cap") and cap.get(m):
        dk = v["cap"] / (cap[m] * 1000) - 1          # ECOS 시가총액은 천원
        bad = bad or abs(dk) > DG_TOL_CAP
        txt += f" · 시가총액 {dk * 100:+.2f}%"
    return {"ok": not bad, "text": ("검산 맞음: " if not bad else "검산 어긋남(일별 값 쓰지 않음): ") + txt}


def _zone(t):
    return (None if t is None else "충격기 너머" if t < 0 else "충격기 수준" if t <= 25 else "중간" if t < 75
            else "호황 고점 수준" if t <= 100 else "호황 고점 너머")


def today_view(d, S, rs):
    """ECOS 월말 다음부터 지금까지: 공공데이터포털 일별로 '오늘 기준' 가격·열기(계산). 판정에는 쓰지 않음"""
    dg = d.get("dg_daily") or {}
    if not dg:
        return None
    chk = dg_check(d)
    day = max(dg)
    if chk["ok"] is False:
        return {"ok": False, "day": day, "why": chk["text"]}
    v, cur = dg[day], day[:4] + day[5:7]
    c = v["close"]
    merged = {m: x for m, x in ((d.get("ecos") or {}).get("close") or {}).items() if m < cur}
    for m, (_, x) in _dg_month_ends(dg).items():
        merged.setdefault(m, x["close"])
    ms = sorted(merged)
    out = {"ok": True, "day": day, "close": c, "check": chk["text"], "src": "공공데이터포털(금융위원회_지수시세정보) 일별 · 계산: 앱"}
    RS = {r["key"]: r for r in rs if r.get("shock") is not None}

    def put(key, val, label):
        r = RS.get(key)
        t = None if not r or r["boom"] == r["shock"] else round((val - r["shock"]) / (r["boom"] - r["shock"]) * 100)
        out[key] = {"value": round(val, 2), "label": label, "t": t, "zone": _zone(t),
                    "pos": position(list((S.get(key) or {}).values()), val)}
    if len(ms) >= 59:
        win = ms[-59:]
        pk = max(win, key=lambda m: merged[m])
        put("dd5y", (c / max(merged[pk], c) - 1) * 100, f"고점({pk[:4]}-{pk[4:]} 월말) 대비")
    m12 = _add_months(cur, -12)
    if m12 in merged:
        put("ret12", (c / merged[m12] - 1) * 100, f"1년 등락({m12[:4]}-{m12[4:]} 월말 대비)")
    mtd = [dg[x] for x in dg if x[:7] == day[:7]]
    if v.get("cap") and all(x.get("tval") is not None for x in mtd):
        out["mtd_turn"] = {"value": round(sum(x["tval"] for x in mtd) / v["cap"] * 100, 2), "days": len(mtd),
                           "month": day[:7]}
    first = min(dg)[:4] + min(dg)[5:7]          # 받은 기간 첫 달은 중간부터일 수 있어 빼고(달 전체가 있어야 회전율이 맞음)
    full = [(m, dd_, x) for m, (dd_, x) in _dg_month_ends(dg).items() if m > max((S.get("vturn") or {"0": 0})) and m > first]
    if full:
        m, _, x = full[-1]
        mm = [dg[k] for k in dg if k[:4] + k[5:7] == m]
        if x.get("cap") and all(y.get("tval") is not None for y in mm):
            tv = sum(y["tval"] for y in mm) / x["cap"] * 100
            out["last_turn"] = {"month": f"{m[:4]}-{m[4:]}", "value": round(tv, 2), "days": len(mm),
                                "pos": position(list((S.get("vturn") or {}).values()), tv)}
    return out


# ---------------------------------------------------------------- 과거 PBR(2026-12-18 2차): 코스피 상장사 지배주주 자본 합계
# 1차(기업재무정보 요약) 진단: 금융회사(은행지주·보험·증권·카드)가 빠지고, 총자본에 소수주주 몫이 섞여 FnGuide와 어긋남 → DART로 바꿈.
# 상장 목록: 공공데이터포털 KRX상장종목정보(그해 마지막 거래일, mrktCtg=KOSPI, 법인등록번호·단축코드)
# 자본: DART 단일회사 전체 재무제표(사업보고서) '지배기업 소유주지분'(연결 없으면 별도 자본총계). 한 번 부르면 당기·전기·전전기 3개 연도.
# PBR(계산) = ECOS 월말 코스피 시가총액(우선주 포함) ÷ 결산 지배주주 자본 합계(1~11월 전년 말, 12월 그해 말).
# 검산: 이미 받은 FnGuide 연말 '지배 순자산'과 ±3% — 추가 호출 없음. 어긋나면 더 받지 않음.
# 받기: 배경 작업, DART 하루 EQ_DART_PER_DAY번(1초 간격), 최근 3개 연도(검산)부터, 받은 값은 다시 안 받음. 진행은 market_eq.json.
LISTED_URL = "https://apis.data.go.kr/1160100/GetKrxListedInfoService_V3/getItemInfo_V3"
EQ_TOL = 0.03
EQ_FROM = 2013              # DART 재무 API는 2015 사업연도부터(전전기로 2013까지)
EQ_DART_FROM = 2015
EQ_DART_PER_DAY = 5000      # DART 하루 한도(20,000)의 25% — 2026-12-22 사용자 요청으로 400에서 올림(1초 간격은 그대로)
EQ_FIX_MAX = 5              # 상장폐지 회사: 이름이 같은 DART 회사 후보를 법인등록번호로 확인하는 최대 수
EQ_GAP_DART = 1.0
EQ_COVER = 0.95             # 그해 코스피 법인 중 자본을 찾은 비율이 이보다 낮으면 그해는 쓰지 않음
EQ_SAVE_EVERY = 25
_EQ_RUN = {"on": False}


def eq_path():
    return os.path.join(config.DATA_DIR, "market_eq.json")


def eq_load():
    try:
        with open(eq_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"lists": {}, "dart": {}, "tried": {}, "calls": {}}


def eq_save(E):
    os.makedirs(os.path.dirname(eq_path()), exist_ok=True)
    tmp = eq_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(E, f, ensure_ascii=False)
    os.replace(tmp, eq_path())


def _kospi_list(key, y):
    """y년 마지막 거래일 코스피 상장 법인 → (기준일, {crno: {'code': 보통주 6자리, 'name'}}). 12-31은 휴장이라 30일부터 거꾸로"""
    for dd in range(30, 20, -1):
        day = f"{y}12{dd:02d}"
        if dt.date(y, 12, dd).weekday() >= 5:
            continue
        rows, _ = _dg_get(key, LISTED_URL, {"numOfRows": 10000, "pageNo": 1, "basDt": day})
        if rows:
            out = {}
            for r in rows:
                c = re.sub(r"\D", "", str(r.get("crno") or ""))
                code = str(r.get("srtnCd") or "").strip().lstrip("A")
                if str(r.get("mrktCtg") or "").upper() != "KOSPI" or len(c) != 13 or len(code) != 6:
                    continue
                old = out.get(c)
                if old is None or (code.endswith("0") and not old["code"].endswith("0")):    # 보통주 코드(끝자리 0) 우선
                    out[c] = {"code": code, "name": str(r.get("corpNm") or r.get("itmsNm") or "")}
            return day, out
    return None, {}


def _windows(last):
    """DART 부를 사업연도(한 번에 W, W-1, W-2): last, last-3, … 그리고 EQ_FROM을 덮는 마지막 창"""
    ws, w = [], last
    while w - 2 >= EQ_FROM and w >= EQ_DART_FROM:
        ws.append(w)
        w -= 3
    if ws and ws[-1] - 2 > EQ_FROM and EQ_FROM + 2 >= EQ_DART_FROM:
        ws.append(EQ_FROM + 2)
    return ws


def _eq_last(now):
    return now.year - 1 if now.month >= 5 else now.year - 2      # 사업보고서(3월 말) 반영 뒤


def _dart_equity(corp, w, call):
    """DART 사업보고서 W → ({연도: (지배주주 자본, 기준)}, 부른 횟수). 연결에 지배기업 소유주지분이 없으면 별도 자본총계"""
    from .collectors import dart
    n, out = 0, {}
    for fs in ("CFS", "OFS"):
        d = call(corp, w, fs)
        n += 1
        vals = dart.parse_statement(d, fs)["values"]
        got = {}
        for y, _, k, v, _c in vals:
            if fs == "CFS" and k == "acc_eq_owner":
                got[y] = (v, "연결 지배")
            elif fs == "OFS" and k == "acc_eq":
                got[y] = (v, "별도")
        if got:
            out = got
            break
    return out, n


def eq_work(now, key, call=None, sleep=None, budget=EQ_DART_PER_DAY, jurir=None):
    """하루 몫 배경 작업. 반환: 결과 문구. call(corp, year, fs) = DART 단일회사 전체 재무제표 JSON"""
    import time
    from .collectors import dart
    call = call or (lambda corp, y, fs: dart.fetch_statement(corp, y, "11011", fs))
    jurir = jurir or dart.company_jurir
    sleep = time.sleep if sleep is None else sleep
    E = eq_load()
    for k in ("lists", "dart", "tried", "calls"):
        E.setdefault(k, {})
    today = now.date().isoformat()
    used = E["calls"].get(today, 0)
    chk = eq_check_E(E)
    if chk["ok"] is False:
        E["note"] = "검산 어긋남 — 더 받지 않음"
        eq_save(E)
        return E["note"]
    last = _eq_last(now)
    corp_map = dart.corp_list()
    fix = E.setdefault("corp_fix", {})        # 지금 상장 목록에 없는 종목코드 → 법인등록번호로 확인한 DART 고유번호('' = 못 찾음)
    names = {}
    info = {}

    def load_info():                          # 종목코드 → (법인등록번호, 그해 이름). 창마다 목록을 받은 뒤 다시
        for y, L in sorted((E.get("lists") or {}).items()):
            for crno, f in (L.get("firms") or {}).items():
                info[f["code"]] = (crno, f.get("name") or "")
        E["unmapped"] = sorted(c for c in info if c not in corp_map)
    done_calls, msgs = 0, []

    def resolve(code):
        """종목코드 → (DART 고유번호 또는 None, 부른 횟수). 상장폐지 회사는 이름 후보 중 법인등록번호가 정확히 같은 것만"""
        cc = (corp_map.get(code) or {}).get("corp_code")
        if cc:
            return cc, 0
        if code in fix:
            return fix[code] or None, 0
        if not names:
            names.update(dart.corp_names() or {"": []})
        crno, nm = info.get(code, ("", ""))
        n, hit = 0, ""
        for cand in (names.get(dart.norm_name(nm)) or [])[:EQ_FIX_MAX]:
            j = jurir(cand)
            n += 1
            sleep(EQ_GAP_DART)
            if crno and j == crno:
                hit = cand
                break
        fix[code] = hit
        if hit:
            E["tried"][code] = []      # 고유번호가 없던 동안의 '부름' 기록은 실제로 부르지 않은 것 → 지우고 창마다 다시
        return hit or None, n

    for w in _windows(last):
        years = [y for y in (w, w - 1, w - 2) if y >= EQ_FROM]
        for y in years:                                      # 이 창의 상장 목록(공공데이터포털, 연도당 1~3번)
            if str(y) not in E["lists"]:
                day, lst = _kospi_list(key, y)
                E["lists"][str(y)] = {"day": day, "firms": lst}
                eq_save(E)
        load_info()
        for _pass in range(4):                 # 같은 창 안에서 빠진 해를 대체 보고서로 다시(최대 4번)
            todo, direct = [], []
            for y in years:
                for crno, f in (E["lists"][str(y)].get("firms") or {}).items():
                    code = f["code"]
                    if str(y) in (E["dart"].get(code) or {}):
                        continue
                    tried = E["tried"].get(code) or []
                    if w not in tried or (code not in corp_map and code not in fix):   # 예전에 고유번호가 없어 건너뛴 곳도 다시
                        todo.append((code, w))
                    else:   # 3년치 응답에 그해가 없으면 그해 → 다음 해(전기) → 그다음 해(전전기) 보고서로 한 번씩
                        for ry in (y, y + 1, y + 2):      # 금융회사는 2022년 보고서까지 API에 없고 2023년 보고서의 전기·전전기로만 받음(12-22 확인)
                            if ry not in tried and EQ_DART_FROM <= ry <= last:
                                direct.append((code, ry))
                                break
            tasks = list(dict.fromkeys(todo + direct))
            if not tasks:
                break
            for code, wy in tasks:
                if used >= budget:
                    E["note"] = f"오늘 DART {used}번 다 씀 — 내일 이어서(창 {w}: 남은 {len(tasks)}건)"
                    eq_save(E)
                    return E["note"]
                try:
                    cc, nf = resolve(code)
                    used += nf
                    done_calls += nf
                    E["calls"][today] = used
                    if wy not in (E["tried"].get(code) or []):
                        E["tried"].setdefault(code, []).append(wy)
                    if not cc:
                        continue                               # 법인등록번호가 같은 DART 회사를 못 찾음 → 못 찾은 곳으로 남음
                    got, n = _dart_equity(cc, wy, call)
                except dart.DartUnavailable as ex:
                    if wy in (E["tried"].get(code) or []):
                        E["tried"][code].remove(wy)
                    E["note"] = f"DART 멈춤: {str(ex)[:120]} — 다음에 이어서"
                    eq_save(E)
                    return E["note"]
                used += n
                done_calls += n
                E["calls"][today] = used
                for y, (v, basis) in got.items():
                    E["dart"].setdefault(code, {}).setdefault(str(y), [v, basis])     # 먼저 받은 값 유지(대체 보고서로 덮지 않음)
                if done_calls % EQ_SAVE_EVERY < n:
                    eq_save(E)
                sleep(EQ_GAP_DART)
        eq_save(E)
        chk = eq_check_E(E)
        if chk["ok"] is False:
            E["note"] = "검산 어긋남 — 더 받지 않음"
            eq_save(E)
            return E["note"]
        msgs.append(f"창 {w}({w - 2}~{w}) 끝")
    E["note"] = (" · ".join(msgs) + " — 모두 받음") if msgs else "할 일 없음"
    E["done_at"] = now.isoformat(" ", "seconds")
    eq_save(E)
    return E["note"]


def eq_start(now=None):
    """배경에서 eq_work 하루 몫(이미 도는 중이면 그대로). 화면·새로 받기 요청을 막지 않음"""
    import threading
    from .collectors import dart
    key = datagokr_key()
    if not key or not dart.has_key():
        return None
    if _EQ_RUN["on"]:
        return "과거 PBR: 배경에서 받는 중"
    _EQ_RUN["on"] = True

    def run():
        try:
            eq_work(now or dt.datetime.now(), key)
        except Exception as ex:      # noqa: BLE001
            E = eq_load()
            E["note"] = f"실패: {type(ex).__name__}: {str(ex)[:160]}"
            eq_save(E)
        finally:
            _EQ_RUN["on"] = False
    threading.Thread(target=run, name="market-eq", daemon=True).start()
    return "과거 PBR: 배경에서 시작"


def eq_years(E):
    """연도별 합계 → {연도: {'equity', 'n_list', 'n_hit', 'cover', 'missing', 'n_sep'}}"""
    out = {}
    for y, L in (E.get("lists") or {}).items():
        firms = L.get("firms") or {}
        if not firms:
            continue
        tot, hit, sep, miss = 0.0, 0, 0, []
        for crno, f in firms.items():
            v = (E.get("dart") or {}).get(f["code"], {}).get(y)
            if v:
                tot += v[0]
                hit += 1
                sep += v[1] == "별도"
            else:
                miss.append(f["name"])
        out[y] = {"equity": tot, "n_list": len(firms), "n_hit": hit, "cover": hit / len(firms), "n_sep": sep,
                  "missing": sorted(miss)[:30], "n_miss": len(miss)}
    return out


def eq_check_E(E, fg=None):
    """자본 합계(찾은 비율 EQ_COVER 이상인 해)와 FnGuide 연말 지배 순자산(억원) 비교 → {'ok', 'text'}. 추가 호출 없음"""
    if fg is None:
        fg = {k: v.get("equity") for k, v in (load().get("fg_years") or {}).items()}
    ys = eq_years(E)
    both = [(y, v) for y, v in sorted(ys.items()) if fg.get(y) and v["cover"] >= EQ_COVER]
    if not both:
        return {"ok": None, "text": "검산 전(FnGuide와 겹치는 연도의 자본을 아직 다 못 받음)"}
    rows = [(y, v["equity"] / (fg[y] * 1e8) - 1, v) for y, v in both]
    txt = " · ".join(f"{y} {v['equity'] / 1e12:,.0f}조 vs {fg[y] / 1e4:,.0f}조({r * 100:+.1f}%)" for y, r, v in rows)
    bad = [y for y, r, v in rows if abs(r) > EQ_TOL]
    core = [y for y, r, v in rows][-3:]           # 가장 최근 3개 연도(지금 PBR의 분모) — 여기가 어긋나면 전체를 쓰지 않음
    if any(y in core for y in bad):
        return {"ok": False, "bad": bad, "text": f"검산 어긋남(지배주주 자본 합계 vs FnGuide 지배 순자산 ±{EQ_TOL * 100:.0f}% 밖, 쓰지 않음): {txt}"}
    if bad:     # 더 오래된 해만 어긋나면 그해만 빼고 씀(2026-12-22: 금융회사 2021·2022를 대체 보고서로 받으면서)
        return {"ok": True, "bad": bad, "text": f"검산 맞음(최근 3개 연도 ±{EQ_TOL * 100:.0f}% 안) · {'·'.join(bad)}는 어긋나 그해만 쓰지 않음: {txt}"}
    return {"ok": True, "bad": [], "text": f"검산 맞음(지배주주 자본 합계 vs FnGuide ±{EQ_TOL * 100:.0f}% 안): {txt}"}


def eq_pbr_series(d, E=None):
    """검산 통과 때만 월별 PBR(계산) {YYYYMM: 값}. 찾은 비율 EQ_COVER 미만인 해의 자본은 쓰지 않음"""
    E = eq_load() if E is None else E
    fg = {k: v.get("equity") for k, v in (d.get("fg_years") or {}).items()}
    chk = eq_check_E(E, fg)
    if chk["ok"] is not True:
        return {}
    ys = {int(y): v["equity"] for y, v in eq_years(E).items() if v["cover"] >= EQ_COVER and v["equity"] > 0 and y not in chk["bad"]}
    cap = ((d.get("ecos") or {}).get("cap") or {})
    out = {}
    for m, c in cap.items():
        y = int(m[:4])
        base = y if m[4:] == "12" and y in ys else y - 1
        if base in ys:
            out[m] = round(c * 1000 / ys[base], 3)
    return out


def eq_pending(E, now=None):
    """연도별 3년치 창을 아직 부르지 않은 회사 수 → {연도: n}. 0이면 그해 목록은 한 번씩 다 부름"""
    now = now or dt.datetime.now()
    win = {}
    for w in _windows(_eq_last(now)):
        for y in (w, w - 1, w - 2):
            win.setdefault(y, w)
    out = {}
    unm, fix = set(E.get("unmapped") or []), E.get("corp_fix") or {}
    for y, L in (E.get("lists") or {}).items():
        n, w = 0, win.get(int(y))
        for crno, f in (L.get("firms") or {}).items():
            code = f["code"]
            if y in ((E.get("dart") or {}).get(code) or {}):
                continue
            tried = (E.get("tried") or {}).get(code) or []
            if w is not None and (w not in tried or (code in unm and code not in fix)):   # 창을 아직 안 부름, 또는 상장폐지 회사 확인 전
                n += 1
        out[y] = n
    return out


def _eq_status(d):
    E = eq_load()
    if not E.get("lists") and not E.get("note"):
        return None
    fg = {k: v.get("equity") for k, v in (d.get("fg_years") or {}).items()}
    ys = eq_years(E)
    today = dt.date.today().isoformat()
    bad = eq_check_E(E, fg).get("bad") or []
    return {"years": sorted(y for y, v in ys.items() if v["cover"] >= EQ_COVER and y not in bad), "note": E.get("note"),
            "running": _EQ_RUN["on"], "calls_today": (E.get("calls") or {}).get(today, 0), "per_day": EQ_DART_PER_DAY,
            "check": eq_check_E(E, fg)["text"],
            "cover": {y: f"{v['n_hit']}/{v['n_list']}" for y, v in ys.items()},
            "missing": {y: v["missing"] for y, v in ys.items()},
            "pending": eq_pending(E),
            "nolist": sorted((y for y, L in (E.get("lists") or {}).items() if not (L.get("firms") or {})), reverse=True)}


def _pbr_why(d):
    from .collectors import dart
    st = _eq_status(d)
    if not datagokr_key() or not dart.has_key():
        return "공공데이터포털·DART 키가 있으면 과거 PBR을 배경에서 계산(또는 거래소 파일 가져오기)"
    if not st:
        return f"과거 PBR 채우기 시작 전(배경 작업, DART 하루 {EQ_DART_PER_DAY:,}번까지)"
    return (f"과거 PBR 채우는 중: {', '.join(st['years']) or '아직 없음'} 완료 · 오늘 DART {st['calls_today']}/{st['per_day']}번"
            f" · {st.get('check') or ''} · 최근: {st.get('note') or ''}")


def _dg_status(d):
    if not datagokr_key():
        return {"note": "공공데이터포털 인증키 없음(설치할 때나 '재무분석 인증키 설정' 5번에서 넣을 수 있음)"}
    return {"at": d.get("dg_at"), "error": d.get("dg_note"), "error_at": d.get("dg_err_at") if d.get("dg_note") else None,
            "last_day": max(d["dg_daily"]) if d.get("dg_daily") else None,
            "check": dg_check(d)["text"] if d.get("dg_daily") else None}


# ---------------------------------------------------------------- 한국거래소 Open API(2026-12-17, 사용자 인증키)
# openapi.krx.co.kr 인증키 + '지수' 서비스 이용 신청이 필요. 요청은 키를 머리글(AUTH_KEY)에 넣어 data-dbg.krx.co.kr 로.
# 주의: 이 개발 환경에서는 접속이 막혀 실제 응답 항목(PER·PBR이 있는지)은 확인하지 못했다 → 받은 항목 이름을 그대로 저장해 화면에 보여 준다.
KRX_URL = "https://data-dbg.krx.co.kr/svc/apis/idx/kospi_dd_trd?basDd={day}"
KRX_API_END = "2027-01-29"      # 거래소 공지(2026-12 회원제 변경): Open API는 이날까지, 12-25부터 신규 발급·연장 중단
KRX_BACKFILL_FROM = "201001"      # Open API 자료 시작(2010년)
KRX_BACKFILL_PER_RUN = 60         # 하루에 채우는 달 수(약 200개월 → 4일쯤, 하루 호출 한도를 넉넉히 남김)


def krx_api_key():
    k = os.environ.get("KRX_API_KEY", "").strip()
    if k:
        return k
    from .rates import key_file
    try:
        with open(os.path.join(os.path.dirname(key_file()), "krx_api_key.txt"), encoding="utf-8-sig") as f:
            return f.read().strip() or None
    except OSError:
        return None


class KrxApiError(Exception):
    pass


_KRX_MODE = {"m": None}      # 성공한 요청 방식을 기억("get"/"post")


def _krx_call(key, day, mode):
    """한 번 요청. mode get: 주소에 ?basDd=, post: 명세서 요청 예시처럼 JSON 본문 {"basDd": ...}. 실패는 (코드, 거래소 이유) 예외"""
    import urllib.error
    if mode == "post":
        req = urllib.request.Request(KRX_URL.split("?")[0], data=json.dumps({"basDd": day}).encode(), method="POST",
                                     headers={"AUTH_KEY": key, "User-Agent": UA, "Content-Type": "application/json"})
    else:
        req = urllib.request.Request(KRX_URL.format(day=day), headers={"AUTH_KEY": key, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        msg = ""
        try:      # 거래소가 돌려준 이유(respMsg 등)를 그대로 — 키 값은 응답에 없음
            body = e.read().decode("utf-8", "replace")[:300]
            j = json.loads(body) if body.strip().startswith("{") else {}
            msg = str(j.get("respMsg") or j.get("message") or body).strip()[:120]
        except Exception:      # noqa: BLE001
            pass
        e.krx_msg = msg
        raise


def krx_api_day(key, day):
    """하루치 코스피 시리즈 → 줄 목록(휴장일은 빈 목록). 인증 실패는 KrxApiError(키 값은 메시지에 넣지 않음).
    주소 방식(GET)이 401이면 명세서 예시대로 JSON 본문(POST)으로 한 번 더(2026-12-17: 사이트 샘플 테스트는 되는데 앱은 401)"""
    import urllib.error
    modes = [_KRX_MODE["m"]] if _KRX_MODE["m"] else ["get", "post"]
    tried = []
    for mode in modes:
        try:
            d = _krx_call(key, day, mode)
            _KRX_MODE["m"] = mode
            break
        except urllib.error.HTTPError as e:
            tried.append(f"{mode.upper()} {e.code}" + (f" {e.krx_msg}" if getattr(e, "krx_msg", "") else ""))
            if e.code not in (401, 403) or mode == modes[-1]:
                why = " · 거래소 응답: " + " / ".join(tried)
                if e.code in (401, 403):
                    raise KrxApiError(f"인증 실패({e.code}) — 키가 맞지 않거나 'KOSPI 시리즈 일별시세정보' 이용 신청이 아직 승인되지 않음{why}") from None
                raise KrxApiError(f"HTTP {e.code}{why}") from None
    if not isinstance(d, dict) or "OutBlock_1" not in d:
        raise KrxApiError("응답 형식이 예상과 다름: " + str(d)[:120])
    return d.get("OutBlock_1") or []


def _kospi_row(rows):
    return next((r for r in rows if str(r.get("IDX_NM") or "").replace(" ", "") == "코스피"), None)


def _field(row, *names):
    for k, v in row.items():
        ku = k.upper()
        if ku in names or any(ku.endswith("_" + n) for n in names):
            return _num(v)
    return None


def _krx_vals(row):
    return {"close": _field(row, "CLSPRC_IDX"), "cap": _field(row, "MKTCAP"),
            "per": _field(row, "PER"), "pbr": _field(row, "PBR"), "dy": _field(row, "DVD_YLD", "DIV_YLD", "DVD_YD")}


def _latest_rows(key, today, back=10):
    for i in range(back):
        day = (today - dt.timedelta(days=i)).strftime("%Y%m%d")
        rows = krx_api_day(key, day)
        if rows:
            return day, rows
    return None, []


def refresh_krx_api(d, key, now):
    """오늘 자료 1번 + (PBR 항목이 있으면) 과거 월말 PBR을 조금씩 채움. 반환: 결과 문구"""
    day, rows = _latest_rows(key, now.date())
    if not rows:
        raise KrxApiError("최근 10일 자료가 비어 있음(이용 신청 승인 전일 수 있음)")
    row = _kospi_row(rows)
    if not row:
        raise KrxApiError("응답에 '코스피' 줄이 없음")
    v = _krx_vals(row)
    fields = list(row.keys())
    has_pbr = v["pbr"] is not None
    d["krx_api"] = {"fields": fields, "has_pbr": has_pbr, "at": now.isoformat(" ", "seconds"), "day": day,
                    "note": ("PBR 항목 있음 — 과거 월말 PBR을 자동으로 채움" if has_pbr else
                             "PBR 항목 없음 — 지수 종가·시가총액만 씀(과거 PBR은 거래소 파일 1번 또는 FnGuide 연말 값)")}
    daily = d.setdefault("krx_api_daily", {})
    daily[f"{day[:4]}-{day[4:6]}-{day[6:]}"] = v
    for k in sorted(daily)[:-800]:
        daily.pop(k)
    msg = f"성공 {day} · 항목 {len(fields)}개 · {'PBR 있음' if has_pbr else 'PBR 없음'}"
    if has_pbr:
        msg += " · " + _backfill_krx(d, key, now)
    return msg


def _backfill_krx(d, key, now):
    """월말 PBR 채우기: 아직 없는 달을 오래된 달부터 한 번에 KRX_BACKFILL_PER_RUN개. FnGuide 연말 PBR과 20% 넘게 다르면 멈춤"""
    import calendar
    have = {k[:4] + k[5:7] for k in (d.get("krx") or {})}
    fy = {int(y): v.get("pbr") for y, v in (d.get("fg_years") or {}).items()}
    m, last = KRX_BACKFILL_FROM, now.strftime("%Y%m")
    todo = []
    while m < last:
        if m not in have:
            todo.append(m)
        m = _add_months(m, 1)
    done = 0
    for m in todo[:KRX_BACKFILL_PER_RUN]:
        y, mo = int(m[:4]), int(m[4:])
        end = dt.date(y, mo, calendar.monthrange(y, mo)[1])
        day, rows = None, []
        for i in range(10):
            dd = end - dt.timedelta(days=i)
            if dd.weekday() >= 5:
                continue
            rows = krx_api_day(key, dd.strftime("%Y%m%d"))
            if rows:
                day = dd
                break
        row = _kospi_row(rows) if rows else None
        if not row:
            continue
        v = _krx_vals(row)
        if v["pbr"] is None:
            continue
        if mo == 12 and fy.get(y) and abs(v["pbr"] / fy[y] - 1) > FG_TOL:
            d["krx_api"]["note"] = f"{y}년 말 PBR이 FnGuide와 20% 넘게 다름(거래소 {v['pbr']:.2f} / FnGuide {fy[y]:.2f}) — 채우기를 멈춤"
            return f"멈춤: {y}년 말 PBR 대조 불일치"
        d.setdefault("krx", {})[day.isoformat()] = {"pbr": v["pbr"], "per": v["per"], "dy": v["dy"], "src": "Open API"}
        done += 1
    left = max(0, len(todo) - KRX_BACKFILL_PER_RUN)
    d["krx_meta"] = {"file": "한국거래소 Open API", "at": now.isoformat(" ", "seconds"), "checked": True,
                     "check": [f"월말 PBR {len(d.get('krx') or {})}개 · 남은 달 {left}개(하루에 {KRX_BACKFILL_PER_RUN}개씩)"]}
    return f"과거 월말 PBR {done}개 채움, 남은 달 {left}개"


# ---------------------------------------------------------------- 거래소 파일(사용자가 직접 내려받은 것)
def _decode(raw):
    for enc in ("utf-8-sig", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def parse_krx_csv(raw):
    """→ {YYYY-MM-DD: {'per','pbr','dy'}}. 머리글에 PBR이 있는 줄을 찾고, 날짜 칸은 '일자' 또는 날짜 모양"""
    if isinstance(raw, bytes) and raw[:2] in (b"PK", b"\xd0\xcf"):
        raise ValueError("엑셀 파일임 — 거래소 화면의 내려받기에서 CSV를 골라 다시 받아야 함")
    text = _decode(raw) if isinstance(raw, bytes) else raw
    rows = list(csv.reader(io.StringIO(text)))
    hi = next((i for i, r in enumerate(rows) if any(c.strip().upper() == "PBR" for c in r)), None)
    if hi is None:
        raise ValueError("파일에 'PBR' 칸이 없음 — 지수 PER/PBR/배당수익률 화면에서 받은 CSV인지 확인")
    head = [c.strip() for c in rows[hi]]
    col = lambda *names: next((i for i, c in enumerate(head) if c.replace(" ", "") in names), None)
    ci, cpbr, cper, cdy, ccl = col("일자", "날짜", "기준일"), col("PBR"), col("PER"), col("배당수익률"), col("종가")
    out = {}
    for r in rows[hi + 1:]:
        if not r:
            continue
        ds = r[ci].strip() if ci is not None and ci < len(r) else next((c for c in r if re.match(r"\d{4}[./-]\d{1,2}[./-]\d{1,2}", c.strip())), "")
        m = re.match(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", ds.strip())
        if not m:
            continue
        day = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        g = lambda i: _num(r[i]) if i is not None and i < len(r) else None
        if g(cpbr) is None:
            continue
        out[day] = {"pbr": g(cpbr), "per": g(cper), "dy": g(cdy)}
        if g(ccl) is not None:
            out[day]["close"] = g(ccl)
    if not out:
        raise ValueError("PBR 값이 있는 날짜 줄을 하나도 못 읽음")
    return out


def import_krx(raw, filename="", d=None, now=None):
    with _MK_LOCK:
        return _import_krx(raw, filename, d, now)


def _import_krx(raw, filename="", d=None, now=None):
    """거래소 CSV → 검산 후 market.json 'krx' 에 합침. 반환: {'ok', 'n', 'months', 'check', 'why'}"""
    d = load() if d is None else d
    try:
        rows = parse_krx_csv(raw)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    fy = {int(y): v for y, v in (d.get("fg_years") or {}).items() if v.get("pbr")}
    checks, bad = [], []
    for y, v in sorted(fy.items()):
        dec = [k for k in rows if k.startswith(f"{y}-12-")]
        if not dec:
            continue
        k = max(dec)
        a, b = rows[k]["pbr"], v["pbr"]
        ok = abs(a / b - 1) <= FG_TOL
        checks.append(f"{y}년 말 거래소 {a:.2f} / FnGuide {b:.2f} {'맞음' if ok else '다름'}")
        if not ok:
            bad.append(y)
    if bad:
        return {"ok": False, "check": checks,
                "why": f"연말 PBR이 FnGuide 코스피 값과 {int(FG_TOL * 100)}% 넘게 다름({', '.join(map(str, bad))}년) — 코스피 파일이 아니거나 다른 지수일 수 있어 넣지 않음"}
    # ECOS 월말 종가와 대조(2026-12-23): FnGuide가 없는 2020년 이전 파일도 코스피가 맞는지 확인. 파일의 마지막 달은 도중일 수 있어 뺌
    ec = (d.get("ecos") or {}).get("close") or {}
    fm = _monthly(rows)
    full = [m for m in sorted(fm)[:-1] if fm[m].get("close") and ec.get(m)]
    lm = max(fm)
    if fm[lm].get("close") and ec.get(lm) and abs(fm[lm]["close"] / ec[lm] - 1) <= KRX_CLOSE_TOL:
        full.append(lm)
    off = [m for m in full if abs(fm[m]["close"] / ec[m] - 1) > KRX_CLOSE_TOL]
    if off:
        return {"ok": False, "check": checks,
                "why": f"월말 종가가 ECOS 코스피와 다름({len(off)}/{len(full)}개월, 예: {off[0][:4]}-{off[0][4:]} 파일 {fm[off[0]]['close']:,.2f} / ECOS {ec[off[0]]:,.2f}) — 코스피 파일이 아닐 수 있어 넣지 않음"}
    if full:
        checks.append(f"월말 종가 {len(full)}개월 ECOS와 맞음({full[0][:4]}-{full[0][4:]}~{full[-1][:4]}-{full[-1][4:]})")
    if not checks:
        return {"ok": False, "why": "코스피 파일이 맞는지 대조할 값이 없음(ECOS 월말 종가·FnGuide 연말 PBR과 겹치는 달이 없음) — 넣지 않음"}
    k = d.setdefault("krx", {})
    k.update(rows)
    keep = {}
    for day in sorted(k):                      # 월말만 씀 → 달마다 가장 늦은 날 하나만 보관
        keep[day[:7]] = day
    k = d["krx"] = {day: k[day] for day in keep.values()}
    d["krx_meta"] = {"file": os.path.basename(filename or "")[:120], "at": (now or dt.datetime.now()).isoformat(" ", "seconds"),
                     "check": checks, "checked": True}
    save(d)
    return {"ok": True, "n": len(rows), "months": len(_monthly(k)), "check": d["krx_meta"]["check"]}


# ---------------------------------------------------------------- 계산
def _monthly(daily):
    """{YYYY-MM-DD: {...}} → {YYYYMM: 그달 마지막 날 값}"""
    out = {}
    for day in sorted(daily):
        out[day[:4] + day[5:7]] = daily[day]
    return out


EQ_SRC = "계산: ECOS 월말 시가총액 ÷ 코스피 상장사 지배주주 자본 합계(DART 사업보고서, 연결 없으면 별도 · 상장 목록: 공공데이터포털 KRX상장종목정보)"


def krx_pbr_series(d):
    """거래소 파일 월말 PBR → ({YYYYMM: 값}, 이어 계산한 달 목록). 종가가 있으면 ECOS 월말 종가와 같은 달만(달 도중 값 제외).
    마지막 달 뒤는 그 PBR × 코스피 변화(순자산은 그대로 둔 계산)로 최대 KRX_EXT_M개월"""
    ec = (d.get("ecos") or {}).get("close") or {}
    mon = _monthly(d.get("krx") or {})
    last = max(mon, default=None)
    out = {}
    for m, v in mon.items():
        if v.get("pbr") is None:
            continue
        if v.get("close"):
            if ec.get(m) and abs(v["close"] / ec[m] - 1) <= KRX_CLOSE_TOL:
                out[m] = v["pbr"]
        elif m < last or v.get("src"):
            out[m] = v["pbr"]
    ext = []
    if out:
        lm = max(out)
        for m in sorted(x for x in ec if x > lm):
            if not ec.get(lm) or (int(m[:4]) - int(lm[:4])) * 12 + int(m[4:]) - int(lm[4:]) > KRX_EXT_M:
                break
            out[m] = round(out[lm] * ec[m] / ec[lm], 3)
            ext.append(m)
    return out, ext


def pbr_steps(d):
    """거래소 파일 최근 24개월에서 PBR 변화가 지수 변화와 크게 어긋난 달 → ['2026-06: 2.10→1.80(지수 +0.0%)']"""
    krx, ext = krx_pbr_series(d)
    ec = (d.get("ecos") or {}).get("close") or {}
    ms = [m for m in sorted(krx) if m not in ext and ec.get(m)][-25:]
    out = []
    for a, b in zip(ms, ms[1:]):
        if (int(b[:4]) - int(a[:4])) * 12 + int(b[4:]) - int(a[4:]) != 1 or not krx[a]:
            continue
        idx = ec[b] / ec[a]
        if abs(krx[b] / krx[a] / idx - 1) > PBR_STEP:
            out.append(f"{b[:4]}-{b[4:]}: {krx[a]:.2f}→{krx[b]:.2f}(지수 {(idx - 1) * 100:+.1f}%)")
    return out


def krx_pbr_now(d):
    """거래소 파일의 가장 최근 날 PBR(그날 종가가 공공데이터포털 일별 또는 ECOS 월말과 같을 때만). 그 뒤 날은 지수 변화로 이음(KRX_EXT_M개월 안)"""
    k = {day: v for day, v in (d.get("krx") or {}).items() if v.get("pbr") and v.get("close")}
    if not k:
        return None
    dg = d.get("dg_daily") or {} if dg_check(d)["ok"] is not False else {}
    ec = (d.get("ecos") or {}).get("close") or {}
    same = lambda a, b: bool(b) and abs(a / b - 1) <= KRX_CLOSE_TOL
    day = max((x for x, v in k.items() if same(v["close"], (dg.get(x) or {}).get("close")) or same(v["close"], ec.get(x[:4] + x[5:7]))), default=None)
    if day is None:
        return None
    v = k[day]
    now = max([x for x in dg if x > day], default=None)
    if not now:
        lm = max(ec, default="")
        if lm and (int(lm[:4]) - int(day[:4])) * 12 + int(lm[4:]) - int(day[5:7]) > KRX_EXT_M:
            return None
        return {"value": v["pbr"], "asof": day, "formula": "거래소 파일 값 그대로", "base": day}
    if (int(now[:4]) - int(day[:4])) * 12 + int(now[5:7]) - int(day[5:7]) > KRX_EXT_M:
        return None
    c = dg[now]["close"]
    return {"value": round(v["pbr"] * c / v["close"], 3), "asof": now, "base": day,
            "formula": f"거래소 {day} PBR {v['pbr']:.2f} × (코스피 {now} {c:,.2f} ÷ {day} {v['close']:,.2f})"}


def pbr_series(d):
    """화면에 쓸 PBR 과거 → (값, 출처 문구, 거래소 파일 상태). 우선순위: 거래소 파일(최근까지 이어지고 60개월 이상이며 앱 계산보다 길 때) → 앱 계산"""
    krx, ext = krx_pbr_series(d)
    eqs = eq_pbr_series(d)
    if not krx:
        return eqs, EQ_SRC if eqs else None, None
    asof = max((d.get("ecos") or {}).get("close") or krx)
    real = sorted(set(krx) - set(ext))
    f = lambda m: f"{m[:4]}-{m[4:]}"
    a, b = int(real[0][:4]) * 12 + int(real[0][4:]), int(real[-1][:4]) * 12 + int(real[-1][4:])
    gap = b - a + 1 - len(real)
    st = {"months": len(real), "since": f(real[0]), "until": f(real[-1]), "gap": gap, "ext": len(ext), "used": True}
    why = None
    late = (int(asof[:4]) - int(real[-1][:4])) * 12 + int(asof[4:]) - int(real[-1][4:])
    if max(krx) < asof and late <= KRX_OLD_M and not gap and len(real) >= max(MIN_HIST, len(eqs)):
        st["stale"] = f"거래소 파일이 {st['until']}까지뿐 — 새 파일을 넣어야 위치를 냄"      # 낡은 값으로 점수를 내지 않음
        st["why"] = st["stale"]
        return {m: krx[m] for m in real}, f"거래소 파일 월말({f(real[0])}~{f(real[-1])})", st
    if max(krx) < asof:
        why = f"{st['until']}까지뿐이라 최근 달과 이어지지 않음 — 그 뒤 기간 파일도 넣으면 씀"
    elif gap:
        why = f"중간에 빈 달 {gap}개 — 빠진 기간 파일도 넣으면 씀"
    elif len(krx) < max(MIN_HIST, len(eqs)):
        why = f"{len(krx)}개월로 짧음 — 더 앞 기간 파일을 넣으면 씀"
    if why and eqs:
        st.update(used=False, why=why)
        return eqs, EQ_SRC, st
    st["why"] = why
    src = f"거래소 파일 월말({f(real[0])}~{f(real[-1])})"
    if ext:
        src += f" · {f(ext[0])}부터는 계산: {f(real[-1])} PBR × 코스피 변화(순자산 갱신 전까지, 최대 {KRX_EXT_M}개월)"
    return krx, src, st


def position(hist, x):
    """과거 값 목록에서 x보다 낮은 비율(0~100, 같은 값은 절반)"""
    if x is None or len(hist) < MIN_HIST:
        return None
    lo = sum(1 for v in hist if v < x)
    eq = sum(1 for v in hist if v == x)
    return round(100 * (lo + 0.5 * eq) / len(hist), 1)


def _derived(e):
    """ECOS 월 자료 → 지표별 {YYYYMM: 값}"""
    per, dy, close, rate, tv, cap = (e.get(k) or {} for k in ("per", "dy", "close", "rate", "tval", "cap"))
    months = sorted(close)
    out = {"per": dict(per), "dy": dict(dy)}
    out["vturn"] = {m: round(tv[m] / cap[m] * 100, 2) for m in tv if cap.get(m)}      # 금액 회전율(%) = 그달 거래대금 ÷ 월말 시가총액
    out["erp"] = {m: round(100 / per[m] - rate[m], 3) for m in per if m in rate and per[m] > 0}
    g12, r12, dd = {}, {}, {}
    for i, m in enumerate(months):
        c = close[m]
        if i >= 11:
            avg = sum(close[x] for x in months[i - 11:i + 1]) / 12
            g12[m] = round((c / avg - 1) * 100, 2)
        if i >= 12:
            r12[m] = round((c / close[months[i - 12]] - 1) * 100, 2)
        if i >= 59:
            dd[m] = round((c / max(close[x] for x in months[i - 59:i + 1]) - 1) * 100, 2)
    out.update(gap12=g12, ret12=r12, dd5y=dd)
    return out


IND = [  # 키, 이름, 축, 뜨거운 쪽(높을수록=True), 단위, 설명
    ("per", "PER", "가치", True, "배", "ECOS(한국거래소) 월말"),
    ("pbr", "PBR", "가치", True, "배", "거래소 파일(사용자 가져오기) 월말"),
    ("dy", "배당수익률", "가치", False, "%", "ECOS(한국거래소) 월말"),
    ("erp", "이익수익률 − 장기금리", "가치", False, "%p", "계산: 100 ÷ PER − 장기금리(ECOS·OECD)"),
    ("gap12", "12개월 평균 대비", "가격", True, "%", "계산: 종가 ÷ 최근 12개월 종가 평균 − 1"),
    ("ret12", "1년 상승률", "가격", True, "%", "계산: 종가 ÷ 12개월 전 종가 − 1"),
    ("dd5y", "5년 고점 대비", "가격", True, "%", "계산: 종가 ÷ 최근 60개월 최고 종가 − 1"),
    ("vturn", "거래대금 회전율", "열기", True, "%", "계산: 그달 거래대금 ÷ 월말 시가총액(ECOS·한국거래소)"),
]


def per_steps(e, last=24):
    """지수는 5% 안인데 PER이 25% 넘게 바뀐 달(최근 last개월) → ['2026-09: 18.64→11.40(지수 +0.3%)']"""
    per, close = e.get("per") or {}, e.get("close") or {}
    ms = [m for m in sorted(per) if m in close]
    cut = ms[-last] if len(ms) >= last else (ms[0] if ms else "")
    out = []
    for a, b in zip(ms, ms[1:]):
        dp, dc = per[b] / per[a] - 1, close[b] / close[a] - 1
        if b >= cut and abs(dp) > 0.25 and abs(dc) < 0.05:
            out.append(f"{b[:4]}-{b[4:]}: {per[a]:.2f}→{per[b]:.2f}(지수 {dc * 100:+.1f}%)")
    return out[-3:]


def pbr_now(d):
    """지금 PBR 두 방법(계산). → {'a': {...}|None, 'b': {...}|None, 'years': [(연도, PBR)]}"""
    fy = {int(y): v for y, v in (d.get("fg_years") or {}).items()}
    years = [(y, v["pbr"]) for y, v in sorted(fy.items()) if v.get("pbr") is not None]
    ly = max((y for y, v in fy.items() if v.get("pbr") and v.get("equity")), default=None)
    out = {"years": years, "a": None, "b": None, "c": krx_pbr_now(d), "base_year": ly}
    if ly is None:
        return out
    eq, pb = fy[ly]["equity"], fy[ly]["pbr"]
    daily = d.get("fg_daily") or {}
    if daily:
        day = max(daily)
        cap = daily[day]
        out["a"] = {"value": round(cap / eq, 3), "asof": f"{day} 받음·전일 기준", "cap": cap, "equity": eq,
                    "formula": f"FnGuide 전일 코스피 시가총액 {cap:,.0f}억 ÷ {ly}년 말 지배 순자산 {eq:,.0f}억",
                    "note": "받은 날의 전일 시가총액(보통주만인지 화면에 표시 없음 — ②와 함께 볼 것)"}
    close = ((d.get("ecos") or {}).get("close") or {})
    dec = close.get(f"{ly}12")
    lm = max(close) if close else None
    api = {k: v for k, v in (d.get("krx_api_daily") or {}).items() if v.get("close")}
    dg = d.get("dg_daily") or {}
    if dec and dg and max(dg) > f"{ly}-12-31" and dg_check(d)["ok"] is not False:   # 공공데이터포털 일별 종가(검산 통과)
        day = max(dg)
        c = dg[day]["close"]
        out["b"] = {"value": round(pb * c / dec, 3), "asof": day,
                    "formula": f"{ly}년 말 PBR {pb:.2f} × (코스피 {day} {c:,.2f}(공공데이터포털) ÷ {ly}-12 {dec:,.2f}(ECOS))",
                    "note": "지수 비율만큼 시가총액이 움직였다고 본 근사(신규 상장·증자는 무시)"}
    elif dec and api and max(api) > f"{ly}-12-31":           # 한국거래소 Open API 일별 종가가 있으면 그날 기준(더 최근)
        day = max(api)
        c = api[day]["close"]
        out["b"] = {"value": round(pb * c / dec, 3), "asof": day,
                    "formula": f"{ly}년 말 PBR {pb:.2f} × (코스피 {day} {c:,.2f}(거래소 Open API) ÷ {ly}-12 {dec:,.2f}(ECOS))",
                    "note": "지수 비율만큼 시가총액이 움직였다고 본 근사(신규 상장·증자는 무시)"}
    elif dec and lm and lm > f"{ly}12":
        out["b"] = {"value": round(pb * close[lm] / dec, 3), "asof": f"{lm[:4]}-{lm[4:]}",
                    "formula": f"{ly}년 말 PBR {pb:.2f} × (코스피 {lm[:4]}-{lm[4:]} {close[lm]:,.2f} ÷ {ly}-12 {dec:,.2f})",
                    "note": "지수 비율만큼 시가총액이 움직였다고 본 근사(신규 상장·증자는 무시)"}
    out["c"] = krx_pbr_now(d)
    if out["c"]:
        out["stale_note"] = (f"참고 값은 {ly}년 말 순자산을 그대로 나눈 것이라 올해 순자산 변화가 빠짐 — 거래소 값과 다르면 거래소 값을 볼 것")
        return out
    out["stale_note"] = f"분모는 {ly}년 말 순자산 — 해가 지날수록 실제보다 조금 높게 나옴(올해 이익만큼 순자산이 늘기 때문)"
    return out


# ---------------------------------------------------------------- 과거 사건과 견주기(2026-12-17 2차)
# 월말 기준(장중 바닥·꼭대기보다 덜 빠지고 덜 올라 보임). 이름은 널리 쓰는 명칭, 원인이 확인 안 된 때는 '최근 고점'처럼 성격만.
EPISODES = [
    ("200710", "호황", "중국 펀드 열풍 고점"),
    ("200810", "충격", "글로벌 금융위기"),
    ("201104", "호황", "자동차·화학·정유 랠리 고점"),
    ("201109", "충격", "유럽 재정위기·미국 신용등급 강등"),
    ("201801", "호황", "반도체 호황 고점"),
    ("201810", "충격", "미중 무역분쟁"),
    ("202003", "충격", "코로나19"),
    ("202106", "호황", "유동성 고점"),
    ("202209", "충격", "긴축·금리 급등"),
    ("202606", "호황", "최근 고점"),
]
RULER = [  # 키, 이름, 표시 형식, '가깝다' 폭(사건표 칸 색칠)
    ("dd5y", "고점 대비", "{:+.0f}%", 5.0),
    ("ret12", "1년 등락", "{:+.0f}%", 10.0),
    ("per", "PER", "{:.1f}배", 1.5),
    ("dy", "배당수익률", "{:.2f}%", 0.2),
]


def _ym(m):
    return f"{m[:4]}-{m[4:]}"


def _add_months(m, k):
    y, mo = int(m[:4]), int(m[4:]) + k
    y, mo = y + (mo - 1) // 12, (mo - 1) % 12 + 1
    return f"{y}{mo:02d}"


def episodes(e, S, asof):
    """사건표: [{month, kind, name, vals{키: 값}, fwd12, now}] — 마지막 줄이 지금"""
    close = e.get("close") or {}
    out = []
    for m, kind, name in EPISODES:
        if m > asof or m not in close:
            continue
        f = _add_months(m, 12)
        out.append({"month": _ym(m), "kind": kind, "name": name, "vals": {k: (S.get(k) or {}).get(m) for k, *_ in RULER},
                    "fwd12": round((close[f] / close[m] - 1) * 100, 1) if f in close else None, "now": False})
    out.append({"month": _ym(asof), "kind": "지금", "name": "지금", "vals": {k: (S.get(k) or {}).get(asof) for k, *_ in RULER},
                "fwd12": None, "now": True})
    return out


def rulers(eps):
    """눈금자: 충격 사건 중간값(0) ↔ 호황 사건 중간값(100) 사이 지금 위치. 중간값을 쓰는 까닭: 사건이 5개뿐이라 한 사건(예: 1년 +176%)에 끌려가지 않게"""
    import statistics
    now = eps[-1]["vals"]
    out = []
    for k, name, fmt, _ in RULER:
        sh = [x["vals"][k] for x in eps if x["kind"] == "충격" and x["vals"].get(k) is not None]
        bo = [x["vals"][k] for x in eps if x["kind"] == "호황" and x["vals"].get(k) is not None]
        v = now.get(k)
        if v is None or len(sh) < 2 or len(bo) < 2:
            out.append({"key": k, "name": name, "value": v, "t": None, "why": "자료 부족"})
            continue
        s, b = statistics.median(sh), statistics.median(bo)
        t = None if b == s else round((v - s) / (b - s) * 100)
        zone = (None if t is None else "충격기 너머" if t < 0 else "충격기 수준" if t <= 25 else "중간" if t < 75
                else "호황 고점 수준" if t <= 100 else "호황 고점 너머")
        out.append({"key": k, "name": name, "value": v, "shock": s, "boom": b, "t": t, "zone": zone,
                    "text": fmt.format(v), "shock_text": fmt.format(s), "boom_text": fmt.format(b), "n": [len(sh), len(bo)]})
    return out


def headline(rs, asof):
    """한 문장: 어느 지표가 충격 쪽이고 어느 지표가 호황 쪽인지(값 포함)"""
    sh = [f"{r['name']} {r['text']}" for r in rs if r.get("t") is not None and r["t"] <= 25]
    bo = [f"{r['name']} {r['text']}" for r in rs if r.get("t") is not None and r["t"] >= 75]
    mid = [f"{r['name']} {r['text']}" for r in rs if r.get("t") is not None and 25 < r["t"] < 75]
    head = f"코스피 {_ym(asof)} 월말"
    if sh and bo:
        return f"{head} — 충격기 수준: {'·'.join(sh)} / 호황 고점 수준: {'·'.join(bo)} → 신호 엇갈림"
    if sh and len(sh) >= len(rs) - 1:
        return f"{head} — 과거 충격기와 닮음: {'·'.join(sh)}" + (f" (중간: {'·'.join(mid)})" if mid else "")
    if bo and len(bo) >= len(rs) - 1:
        return f"{head} — 과거 호황 고점과 닮음: {'·'.join(bo)}" + (f" (중간: {'·'.join(mid)})" if mid else "")
    parts = ([f"충격기 쪽: {'·'.join(sh)}"] if sh else []) + ([f"호황 쪽: {'·'.join(bo)}"] if bo else []) + ([f"중간: {'·'.join(mid)}"] if mid else [])
    return f"{head} — 충격과 호황 사이 " + " / ".join(parts) if parts else f"{head} — 비교할 자료 부족"


def _krx_status(d):
    if krx_api_key() and datagokr_key() and d.get("dg_daily") and not d.get("dg_note"):
        return {"note": "쉬는 중 — 공공데이터포털이 받는 동안은 부르지 않음(우선순위: 공공데이터포털 → 거래소 Open API)", "end": KRX_API_END}
    if not krx_api_key():
        return {"note": "한국거래소 Open API 키 없음(설치할 때나 '재무분석 인증키 설정'에서 넣을 수 있음)"}
    st = d.get("krx_api") or {"note": "키 있음 · 아직 받기 전(하루 한 번 배경에서 받음, [지금 다시 받기]로 바로)"}
    return {**st, "end": KRX_API_END}


def summary(d=None, now=None):
    """화면·프롬프트용 시장 온도. 자료가 없으면 {'ok': False, 'why'}"""
    d = load() if d is None else d
    e = d.get("ecos") or {}
    if not e.get("per") or not e.get("close"):
        return {"ok": False, "why": d.get("ecos_note") or "아직 코스피 월 자료(ECOS)를 받지 못함", "pbr": pbr_now(d),
                "fg_note": d.get("fg_note"), "krx_meta": d.get("krx_meta"), "krx_api": _krx_status(d), "datagokr": _dg_status(d)}
    S = _derived(e)
    S["pbr"], pbr_src, krx_st = pbr_series(d)
    asof = max(e["close"])
    rows, axes = [], {}
    for key, name, axis, hot_high, unit, src in IND:
        if key == "pbr" and pbr_src:
            src = pbr_src
        ser = S.get(key) or {}
        cur_m = max((m for m in ser if m <= asof), default=None)
        if cur_m is None:
            rows.append({"key": key, "name": name, "axis": axis, "value": None, "unit": unit, "src": src,
                         "why": "자료 없음" + (" — " + _pbr_why(d) if key == "pbr" else
                                             " — ECOS에서 아직 안 받음, [지금 다시 받기]를 누르면 채워짐" if key == "vturn" else "")})
            continue
        x = ser[cur_m]
        hist = [v for m, v in ser.items() if m <= cur_m]
        h10 = [v for m, v in ser.items() if m <= cur_m and m > f"{int(cur_m[:4]) - 10}{cur_m[4:]}"]
        p_all, p_10 = position(hist, x), position(h10, x)
        old_pbr = (krx_st or {}).get("stale") if key == "pbr" else None
        if old_pbr:
            p_all = p_10 = None
        score = None if p_all is None else (p_all if hot_high else round(100 - p_all, 1))
        first = min(ser)
        rows.append({"key": key, "name": name, "axis": axis, "value": x, "unit": unit, "src": src,
                     "asof": f"{cur_m[:4]}-{cur_m[4:]}", "pos_all": p_all, "pos_10y": p_10, "score": score,
                     "hot_high": hot_high, "n": len(hist), "since": f"{first[:4]}-{first[4:]}",
                     "why": None if p_all is not None else old_pbr or f"과거 {len(hist)}개월뿐(60개월 미만) — 위치를 내지 않음",
                     "stale": cur_m < asof})
        if score is not None:
            axes.setdefault(axis, []).append(score)
    ax = {k: round(sum(v) / len(v), 1) for k, v in axes.items()}
    hot = [k for k, v in ax.items() if v >= HOT]
    cold = [k for k, v in ax.items() if v <= COLD]
    if hot and cold:
        verdict = "신호 엇갈림"
    elif len(hot) >= 2:
        verdict = "과열"
    elif len(cold) >= 2:
        verdict = "냉각"
    else:
        verdict = "적정"
    notes = []
    vs = [(r["name"], r["score"]) for r in rows if r["axis"] == "가치" and r.get("score") is not None]
    if vs and max(s for _, s in vs) - min(s for _, s in vs) >= 60:
        hi_, lo_ = max(vs, key=lambda t: t[1]), min(vs, key=lambda t: t[1])
        notes.append(f"가치 축 안에서도 엇갈림: 뜨거운 쪽 {hi_[0]}({hi_[1]:.0f}), 차가운 쪽 {lo_[0]}({lo_[1]:.0f}) — 이익이나 배당 한쪽만 크게 바뀐 때 생김")
        if verdict == "적정":
            verdict = "신호 엇갈림"
    steps = per_steps(e)
    if steps:
        notes.append("PER 계단(지수는 거의 그대로인데 PER만 크게 바뀐 달 — 이익 기준 교체로 보임): " + " · ".join(steps))
    psteps = pbr_steps(d) if (krx_st or {}).get("used") else []
    if psteps:
        notes.append("PBR 계단(지수 변화로 설명되지 않게 PBR이 바뀐 달 — 거래소의 순자산 기준 교체로 보임): " + " · ".join(psteps))
    if len(ax) < 3:
        notes.append(f"축 {len(ax)}개로만 판정(빠진 축: {', '.join(k for k in ('가치', '가격', '열기') if k not in ax)})")
    eps = episodes(e, S, asof)
    rs = rulers(eps)
    for x in eps:                     # 사건표 칸: 지금 값과 가까우면 표시
        x["near"] = {k: (x["vals"].get(k) is not None and eps[-1]["vals"].get(k) is not None
                         and abs(x["vals"][k] - eps[-1]["vals"][k]) <= w) for k, _, _, w in RULER}
    return {"ok": True, "market": "코스피", "asof": f"{asof[:4]}-{asof[4:]}", "verdict": verdict, "axes": ax,
            "headline": headline(rs, asof), "rulers": rs, "episodes": eps,
            "rows": rows, "notes": notes, "krx_file": krx_st, "pbr": pbr_now(d), "ecos_at": d.get("ecos_at"), "fg_at": d.get("fg_at"),
            "ecos_note": d.get("ecos_note"), "fg_note": d.get("fg_note"), "krx_meta": d.get("krx_meta"),
            "krx_api": _krx_status(d), "datagokr": _dg_status(d), "today": today_view(d, S, rs), "eq": _eq_status(d),
            "rule": f"축 점수 = 지표 '자국 위치'(뜨거운 쪽 100)의 평균 · {HOT} 이상 축 2개 이상 과열 · {COLD} 이하 축 2개 이상 냉각 · "
                    f"{HOT} 이상 축과 {COLD} 이하 축이 함께 있으면 신호 엇갈림(나머지 '적정'이어도 가치 축 안 지표 차이가 60 이상이면 신호 엇갈림) · 매매 신호가 아님"}


def prompt_lines(d=None):
    """조사 요청(v4.3) '자료 3' 줄들 — 참고만(판정에 쓰지 않음)"""
    s = summary(d)
    if not s.get("ok"):
        return [f"- [미수집] {s.get('why')}"]
    sh = [x["month"] for x in s["episodes"] if x["kind"] == "충격"]
    bo = [x["month"] for x in s["episodes"] if x["kind"] == "호황"]
    L = [f"- {s['headline']} (출처 ECOS·한국거래소 월말 · 계산: 앱)",
         f"- 비교 기준: 충격 사건 {len(sh)}개({', '.join(sh)}) 중간값 ↔ 호황 고점 {len(bo)}개({', '.join(bo)}) 중간값"]
    for r in s["rulers"]:
        if r.get("t") is not None:
            L.append(f"  · {r['name']}: 지금 {r['text']} / 충격 {r['shock_text']} / 호황 {r['boom_text']} → {r['zone']}")
    t = s.get("today") or {}
    if t.get("ok"):
        parts = [f"{t[k]['label']} {t[k]['value']:+.1f}%" + (f"({t[k]['zone']})" if t[k].get("zone") else "") for k in ("dd5y", "ret12") if t.get(k)]
        L.append(f"- 오늘 기준({t['day']} 종가 {t['close']:,.2f}, 공공데이터포털 일별·계산): " + " · ".join(parts))
    p = s["pbr"]
    if p.get("c"):
        L.append(f"- 지금 PBR(한국거래소): {p['c']['value']:.2f}배({p['c']['asof']} · {p['c']['formula']})")
    elif p.get("b") or p.get("a"):
        L.append("- 지금 PBR(계산): " + " / ".join(f"{x['value']:.2f}배({x['asof']})" for x in (p.get("b"), p.get("a")) if x))
    L += [f"- {n}" for n in s["notes"] if n.startswith("PER 계단")]
    L.append("- 이 절은 시장 배경 참고용. 회사 판정·적정가 계산에 쓰지 말 것.")
    return L
