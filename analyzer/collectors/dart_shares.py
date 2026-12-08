"""주식 수를 바꾸는 공시(주식분할·병합·소각·감자) — 원문 표에서 비율과 수량을 자동으로 읽는다(2026-12-08 사용자 요청 A1).

왜: 분기보고서에 '주식의 총수' 항목이 없으면 앱은 그 전 보고서(반기말 등)의 주식 수를 쓴다. 그 사이 액면분할·소각이 있으면
    주가(분할 뒤)와 주식 수(분할 전)가 섞여 시가총액·적정가가 몇 배씩 틀린다(나이스정보통신 2026-07-31 1:5 분할).

- 목록: 앱이 이미 받은 공시 제목(events: 주요사항·거래소공시 1년치, disclosures)에서 제목으로 고름
- 원문: OpenDART document.xml(접수번호) → 안 되면 DART 뷰어 본문(거래소 공시는 euc-kr HTML). 보관: data/raw/<종목>/shares_<접수번호>.txt.gz
- 읽는 규칙(못 읽은 칸은 비우고 이유를 남김 — 추정하지 않음):
  · 분할·병합: '1주당 가액' 줄의 전/후 숫자 → 비율 = 전 ÷ 후 · '발행주식총수 보통주식' 줄의 전/후 · '신주의 효력발생일'
  · 소각: '소각할 주식의 종류와 수 보통주식' 수량 · '발행주식총수 보통주식'(소각 전) · '소각 예정일'
  · 감자: 제목만 표시(비율 표가 회사마다 달라 이번에는 읽지 않음)
리서치 참고자료이며 투자자문이 아님
"""
import gzip
import os
import re
import time
import urllib.parse
import urllib.request

from .. import config
from . import dart, dart_hybrid as H

VERSION = 1
KINDS = (("split", re.compile(r"주식분할결정|액면분할결정")), ("merge", re.compile(r"주식병합결정")),
         ("cancel", re.compile(r"주식소각결정")), ("reduce", re.compile(r"감자결정")))
KO = {"split": "주식분할", "merge": "주식병합", "cancel": "주식소각", "reduce": "감자"}
VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={}"
VIEWER = "https://dart.fss.or.kr/report/viewer.do?"


def kind_of(title):
    t = H.key(title or "")
    if "철회" in t:
        return None
    for k, rx in KINDS:
        if rx.search(t):
            return k
    return None


def _nums(r):
    return [H._num(c) for c in (r or []) if H._num(c) is not None]


def _row_date(rs, label):
    r = H._last(rs, lambda r: any(H.key(c).replace(".", "").lstrip("0123456789").startswith(label) for c in r))
    if not r:
        return None
    i = next(i for i, c in enumerate(r) if H.key(c).replace(".", "").lstrip("0123456789").startswith(label))
    return next((H._date(c) for c in r[i + 1:] if H._date(c)), None)


def parse(kind, body):
    """원문 → {ratio, before, after, qty, eff_date, missing}  (주식 수는 보통주)"""
    rs = H.rows(body)
    out = {"ratio": None, "before": None, "after": None, "qty": None, "eff_date": None, "missing": []}
    if kind in ("split", "merge"):
        r = H._last(rs, lambda r: H.key(r[0]).startswith("1주당가액"))
        n = _nums(r)
        if len(n) >= 2 and n[1]:
            out["ratio"] = n[0] / n[1]
        r = H._last(rs, lambda r: any(H.key(c).startswith("보통주식") for c in r) and any(H.key(c).startswith("발행주식총수") for c in r))
        n = _nums(r)
        if len(n) >= 2:
            out["before"], out["after"] = n[0], n[1]
        out["eff_date"] = _row_date(rs, "신주의효력발생일")
        for k, nm in (("ratio", "1주당 가액 전/후"), ("after", "분할 뒤 발행주식총수"), ("eff_date", "신주의 효력발생일")):
            if out[k] is None:
                out["missing"].append(nm)
    elif kind == "cancel":
        r = H._last(rs, lambda r: H.key(r[0]).lstrip("0123456789.").startswith("소각할주식의종류와수"))
        n = _nums(r)
        out["qty"] = n[0] if n else None
        r = H._last(rs, lambda r: H.key(r[0]).lstrip("0123456789.").startswith("발행주식총수"))
        n = _nums(r)
        out["before"] = n[0] if n else None
        if out["qty"] is not None and out["before"] is not None:
            out["after"] = out["before"] - out["qty"]
        out["eff_date"] = _row_date(rs, "소각예정일")
        for k, nm in (("qty", "소각할 보통주 수"), ("eff_date", "소각 예정일")):
            if out[k] is None:
                out["missing"].append(nm)
    else:
        out["missing"].append("감자 비율(이번에는 읽지 않음 — 원문 확인)")
    return out


# ---------------------------------------------------------------- 받기·보관
def path_for(code, rcept_no):
    return os.path.join(config.DATA_DIR, "raw", code, f"shares_{rcept_no}.txt.gz")


def _get(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": dart.UA}), timeout=timeout) as r:
        return r.read()


def _decode_html(b):
    head = b[:3000].decode("ascii", "ignore").lower()
    enc = "cp949" if ("euc-kr" in head or "ks_c_5601" in head) else "utf-8"
    try:
        return b.decode(enc)
    except UnicodeDecodeError:
        return b.decode("cp949" if enc == "utf-8" else "utf-8", "replace")


def fetch_viewer(rcept_no):
    """DART 뷰어 본문(키 필요 없음): main.do의 viewDoc(...) 값으로 viewer.do를 부름"""
    page = _get(VIEW.format(rcept_no)).decode("utf-8", "replace")
    m = re.search(r'viewDoc\(\s*"(\d+)"\s*,\s*"(\d+)"\s*,\s*"(\d*)"\s*,\s*"(\d*)"\s*,\s*"(\d*)"\s*,\s*"([^"]*)"', page)
    if not m:
        raise dart.DartUnavailable("DART 뷰어에서 본문 위치를 못 찾음")
    q = dict(zip(("rcpNo", "dcmNo", "eleId", "offset", "length", "dtd"), m.groups()))
    time.sleep(0.5)
    return _decode_html(_get(VIEWER + urllib.parse.urlencode(q)))


def load(code, rcept_no, allow_fetch=True):
    p = path_for(code, rcept_no)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    if not allow_fetch:
        raise H.NotStored("원문 보관본 없음")
    body, errs = None, []
    if dart.api_key():
        try:
            data = _get(H.API + "?" + urllib.parse.urlencode({"crtfc_key": dart.api_key(), "rcept_no": rcept_no}), 60)
            if data.startswith(b"PK"):
                body = H.body_from_zip(data, rcept_no)
            else:
                errs.append(f"document.xml 응답 {data[:80]!r}")
        except Exception as e:      # noqa: BLE001
            errs.append(f"document.xml {e}")
        time.sleep(0.5)
    if body is None:
        try:
            body = fetch_viewer(rcept_no)
        except Exception as e:      # noqa: BLE001
            errs.append(f"뷰어 {e}")
            raise dart.DartUnavailable("원문 받기 실패: " + " / ".join(errs)) from e
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(body)
    return body


def link(rcept_no):
    return VIEW.format(rcept_no)


def adjust(base, events, as_of, today):
    """base: dict(common, treasury_common) — as_of 기준 주식 수. events: share_events 줄(날짜순).
    as_of 뒤에 효력이 생긴 사건을 차례로 반영. 반환: dict(common, treasury_common, steps=[문장], pending=[문장], unknown=[문장]) 또는 None(바뀐 것 없음)"""
    cm, tc = base.get("common"), base.get("treasury_common") or 0
    if not cm:
        return None
    steps, pending, unknown = [], [], []
    for e in sorted(events, key=lambda e: (e["eff_date"] or e["rcept_dt"] or "")):
        when = e["eff_date"]
        nm = f"{KO.get(e['kind'], e['kind'])}({e['rcept_no']})"
        if not when:
            if (e["rcept_dt"] or "") > (as_of or "").replace("-", ""):
                unknown.append(f"{nm}: 효력 날짜를 못 읽음 — 반영 안 함, 원문 확인")
            continue
        if when <= (as_of or ""):
            continue
        if when > today:
            pending.append(f"{when} {nm} 예정" + (f" · 1:{e['ratio']:g}" if e["kind"] in ("split", "merge") and e["ratio"] else "")
                           + (f" · {e['qty']:,.0f}주" if e["kind"] == "cancel" and e["qty"] else "") + " — 아직 반영 안 함")
            continue
        if e["kind"] == "cancel" and e["qty"]:
            more = e["qty"] > tc
            cm, tc = cm - e["qty"], max(tc - e["qty"], 0)
            steps.append(f"{when} 자사주 {e['qty']:,.0f}주 소각 → 발행 {cm:,.0f}주"
                         + (" (소각 수량이 기준일 자사주보다 많음 — 그 사이 자사주를 더 샀다는 뜻, 지금 자사주 수는 원문 확인)" if more else ""))
        elif e["kind"] in ("split", "merge") and e["ratio"]:
            r = e["ratio"]
            cm2 = cm * r
            note = ""
            if e["after"] and abs(e["after"] - cm2) >= 1:
                note = f" (공시의 분할 뒤 발행주식 {e['after']:,.0f}주와 {cm2 - e['after']:+,.0f}주 다름 — 공시 값을 씀)"
                cm2 = e["after"]
            cm, tc = cm2, tc * r
            steps.append(f"{when} {KO[e['kind']]} {'1:' + format(r, 'g') if r >= 1 else format(1 / r, 'g') + ':1'}"
                         f"(1주당 가액 전÷후) → 발행 {cm:,.0f}주 · 자사주 {tc:,.0f}주{note}")
        else:
            unknown.append(f"{when} {nm}: 비율·수량을 못 읽음 — 반영 안 함, 원문 확인")
    if not steps and not pending and not unknown:
        return None
    return {"common": cm, "treasury_common": tc, "steps": steps, "pending": pending, "unknown": unknown}
