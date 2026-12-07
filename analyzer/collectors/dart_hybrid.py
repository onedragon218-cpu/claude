"""신종자본증권(자본으로 인정되는 채무증권) 건별 조건 — DART 주요사항보고서 원문에서 자동으로 읽는다(2026-12-07 사용자 요청).

왜: 사람이 공시를 보고 적으면 틀리기 쉬움. 발행 공시에 회차·권면총액·표면이자율·만기·금리 조정일·조기상환 시점·납입일·
    조달자금 사용 목적(어느 회차를 갚는지)이 표로 들어 있어 그대로 읽을 수 있음.

- 목록: OpenDART list.json(pblntf_ty=B, 주요사항보고서) 중 제목에 '자본으로인정되는채무증권발행결정'이 있는 공시
  (정정 공시가 있으면 같은 회차의 가장 마지막 접수번호만 씀)
- 원문: OpenDART document.xml(접수번호) → ZIP 안 본문 XML을 그대로 gzip 보관: data/raw/<종목코드>/hybrid_<접수번호>.xml.gz
- 읽는 규칙(하나라도 못 읽으면 그 칸은 비우고 이유를 남김 — 추정하지 않음):
  · 회차: '1. 사채의 종류' 줄의 '회차' 다음 칸
  · 권면총액: '2. 사채의 권면(전자등록)총액 (원)' 줄의 숫자
  · 표면이자율: '표면이자율 (%)' 다음 칸
  · 만기: '사채만기일' 줄의 날짜 / 납입일: '납입일' 줄의 날짜
  · 금리 조정일(스텝업): '금리상향조정(Step up)조건' 칸에서 '이자율조정일1'(또는 '최초 이자율조정일') 바로 앞 날짜
  · 조기상환(콜): '조기상환 가능시점' 칸의 '발행일로부터 N년이 경과한 날' → 납입일 + N년(계산값으로 표시), 없으면 칸 안 첫 날짜
  · 상환 대상: '19. 기타 투자판단에 참고할 사항' 뒤 글에서 '제N회 … 상환' 문구의 회차(자기 회차 제외)
- 정정 공시는 앞에 '정정 전/후' 표가 붙으므로 같은 이름 줄이 여럿이면 마지막(본문) 줄을 씀
리서치 참고자료이며 투자자문이 아님
"""
import datetime as _dt
import gzip
import html
import io
import os
import re
import time
import urllib.parse
import urllib.request
import zipfile

from .. import config
from . import dart

API = "https://opendart.fss.or.kr/api/document.xml"
VERSION = 1                    # 읽는 규칙을 바꾸면 올린다 → 보관 원문을 다시 읽음(인터넷 없음)
TITLE_KEY = "자본으로인정되는채무증권발행결정"
GUIDE = [
    "DART(dart.fss.or.kr) → 회사 이름 검색 → 공시 유형 '주요사항보고서' → 제목 '주요사항보고서(자본으로인정되는채무증권발행결정)'",
    "(정정 공시가 있으면 가장 마지막 [기재정정] 문서를 봄)",
    "1. 사채의 종류 → 회차 · 2. 사채의 권면(전자등록)총액(원) → 잔액 · 4. 사채의 이율 → 표면이자율(%)",
    "5. 사채만기일 · 6. 금리상향조정(Step up)조건 → '이자율조정일1' 날짜 = 스텝업 시점",
    "7. 조기상환 가능시점 → '발행일로부터 N년이 경과한 날' = 콜 날짜(납입일 + N년) · 11. 납입일 = 발행일",
    "19. 기타 투자판단에 참고할 사항 → 【조달자금의 구체적 사용 목적】 → '제N회 … 상환' = 이 돈으로 갚는(없어지는) 회차",
]

_ROW = re.compile(r"<TR\b[^>]*>(.*?)</TR\s*>", re.S | re.I)
_CELL = re.compile(r"<(TD|TE|TU|TH)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
_DATE = re.compile(r"(\d{4})\s*[년.\-]\s*(\d{1,2})\s*[월.\-]\s*(\d{1,2})\s*일?")


class NotStored(Exception):
    """보관본이 없고 이번에는 받지 않음."""


def text(x):
    """태그 지우고 공백을 한 칸으로"""
    x = re.sub(r"&cr;", " ", x, flags=re.I)
    x = re.sub(r"<br\s*/?>", " ", x, flags=re.I)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", x)).replace("\xa0", " ").split())


def key(x):
    return re.sub(r"\s", "", x)


def rows(xml):
    return [[text(c[1]) for c in _CELL.findall(r)] for r in _ROW.findall(xml)]


def _date(s):
    m = _DATE.search(s or "")
    if not m:
        return None
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _num(s):
    t = key(s or "").replace(",", "")
    return float(t) if re.fullmatch(r"\d+(\.\d+)?", t) else None


def _last(rs, pred):
    hit = [r for r in rs if r and pred(r)]
    return hit[-1] if hit else None


def _after(r, label):
    """줄 r에서 이름이 label(공백 무시, 앞부분 일치)인 칸 다음 칸"""
    for i, c in enumerate(r[:-1]):
        if key(c).startswith(label):
            return r[i + 1]
    return None


def _add_years(iso, n):
    d = _dt.date.fromisoformat(iso)
    try:
        return d.replace(year=d.year + n).isoformat()
    except ValueError:              # 2월 29일
        return d.replace(year=d.year + n, day=28).isoformat()


def parse(xml):
    """원문 → {round, kind, face_won, coupon, maturity, stepup, call_years, call_date, call_basis, pay_date, redeems, purpose, missing}"""
    rs = rows(xml)
    out = {"missing": []}
    r = _last(rs, lambda r: key(r[0]).startswith("1.사채의종류"))
    rnd = _after(r, "회차") if r else None
    out["round"] = re.sub(r"[^\d\-]", "", rnd or "") or None
    out["kind"] = _after(r, "종류") if r else None
    r = _last(rs, lambda r: key(r[0]).startswith("2.사채의권면"))
    out["face_won"] = next((_num(c) for c in (r or [])[1:] if _num(c) is not None), None)
    r = _last(rs, lambda r: any(key(c).startswith("표면이자율") for c in r))
    out["coupon"] = _num(_after(r, "표면이자율")) if r else None
    r = _last(rs, lambda r: re.match(r"^\d+\.사채만기일", key(r[0])))
    out["maturity"] = next((_date(c) for c in (r or [])[1:] if _date(c)), None)
    r = _last(rs, lambda r: re.sub(r"^\d+(-\d+)?\.", "", key(r[0])) == "납입일")
    out["pay_date"] = _date(r[1]) if r and len(r) > 1 else None
    r = _last(rs, lambda r: any(key(c).startswith("금리상향조정") for c in r))
    su = _after(r, "금리상향조정") if r else None
    out["stepup"] = None
    if su:
        m = re.search(r"(\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일)[^()]{0,6}\(\s*이하\s*[\"“”'‘’]?\s*(이자율조정일\s*1|최초\s*이자율조정일)", su)
        out["stepup"] = _date(m.group(1)) if m else None
    r = _last(rs, lambda r: any(key(c).startswith("조기상환가능시점") for c in r))
    cl = _after(r, "조기상환가능시점") if r else None
    out["call_years"], out["call_date"], out["call_basis"] = None, None, None
    if cl:
        m = re.search(r"발행일로부터\s*(\d+)\s*년이?\s*경과한\s*날", cl)
        if m:
            out["call_years"] = int(m.group(1))
            if out["pay_date"]:
                out["call_date"] = _add_years(out["pay_date"], out["call_years"])
                out["call_basis"] = f"납입일 + {out['call_years']}년(공시 문구 '발행일로부터 {out['call_years']}년이 경과한 날')"
        elif _date(cl):
            out["call_date"], out["call_basis"] = _date(cl), "공시에 적힌 날짜"
    # 19. 기타 투자판단 → 조달자금 사용 목적(상환 대상 회차)
    body = text(xml)
    i = max(body.rfind("기타 투자판단에 참고할 사항"), body.rfind("기타 투자판단에 참고할사항"))
    tail = body[i:] if i >= 0 else ""
    j = tail.find("구체적 사용 목적")
    purpose = tail[j:j + 400] if j >= 0 else ""
    out["purpose"] = purpose or None
    red = []
    for m in re.finditer(r"제\s*(\d+)\s*회(?:(?!제\s*\d+\s*회|다\.|。).){0,120}?상환", tail):
        n = m.group(1)
        if n != out["round"] and n not in red:
            red.append(n)
    out["redeems"] = red
    for k, nm in (("round", "회차"), ("face_won", "권면총액"), ("coupon", "표면이자율"), ("maturity", "만기"), ("pay_date", "납입일"),
                  ("stepup", "스텝업(이자율조정일1)"), ("call_date", "조기상환 시점")):
        if out.get(k) is None:
            out["missing"].append(nm)
    return out


# ---------------------------------------------------------------- 받기·보관
def path_for(code, rcept_no):
    return os.path.join(config.DATA_DIR, "raw", code, f"hybrid_{rcept_no}.xml.gz")


def _decode(b):
    head = b[:200].decode("ascii", "ignore")
    m = re.search(r'encoding="([\w-]+)"', head)
    enc = (m.group(1) if m else "utf-8").lower()
    try:
        return b.decode(enc)
    except (LookupError, UnicodeDecodeError):
        return b.decode("cp949" if enc.startswith("utf") else "utf-8", "replace")


def body_from_zip(data, rcept_no):
    z = zipfile.ZipFile(io.BytesIO(data))
    names = sorted((n for n in z.namelist() if n.lower().endswith(".xml")),
                   key=lambda n: (os.path.basename(n) != f"{rcept_no}.xml", n))
    if not names:
        raise ValueError("원문 ZIP에 XML 없음")
    return _decode(z.read(names[0]))


def load(code, rcept_no, allow_fetch=True):
    p = path_for(code, rcept_no)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    if not allow_fetch:
        raise NotStored("원문 보관본 없음")
    url = API + "?" + urllib.parse.urlencode({"crtfc_key": dart.api_key(), "rcept_no": rcept_no})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": dart.UA}), timeout=60) as r:
            data = r.read()
    except Exception as e:
        raise dart.DartUnavailable(f"원문 접속 실패: {e}") from e
    finally:
        time.sleep(0.5)
    if not data.startswith(b"PK"):
        raise dart.DartUnavailable(f"원문 ZIP이 아님(응답: {data[:120]!r})")
    xml = body_from_zip(data, rcept_no)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(xml)
    return xml


def is_hybrid_title(t):
    return TITLE_KEY in key(t or "")


def link(rcept_no):
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"


# ---------------------------------------------------------------- 잔액 대조(어느 회차가 남아 있는지)
def outstanding(issues, balance_eok, bal_date, today):
    """issues: 회차별 최신 공시 1건씩(parse 결과 + rcept_no). balance_eok: 재무상태표 신종자본증권(bal_date 시점, 없으면 None).

    1) 상환 확정: 뒤 공시가 '제N회 … 상환'이라고 적었고 그 뒤 공시의 납입일이 지남 · 만기 지남
    2) bal_date 시점에 있던 회차의 권면 합이 재무상태표 잔액과 3% 안이면 '대조 일치'
    3) 안 맞으면: 콜 시점이 지난 회차 중 일부를 빼서 맞는 조합이 딱 하나일 때만 그 회차를 '상환된 것으로 봄(잔액 대조)'
       — 조합이 없거나 둘 이상이면 '대조 불일치'로 두고 연 배당을 계산하지 않음
    돌려줌: {rows:[...각 회차 + status], ok, note, face_sum, annual, annual_note}
    """
    today = today if isinstance(today, str) else today.isoformat()
    bal_date = bal_date if (bal_date is None or isinstance(bal_date, str)) else bal_date.isoformat()
    rows_ = [dict(x) for x in issues if x.get("round") and x.get("face_won")]
    by_round = {x["round"]: x for x in rows_}
    for x in rows_:
        x["status"], x["why"] = "남음", ""
    for x in rows_:
        for n in x.get("redeems") or []:
            t = by_round.get(n)
            if t and x.get("pay_date") and x["pay_date"] <= today:
                t["status"], t["why"] = "상환", f"제{x['round']}회 공시({x['rcept_no']}) '조달자금 사용 목적'에 상환 대상으로 적힘 · 납입일 {x['pay_date']}"
                t["gone_on"] = x["pay_date"]
    for x in rows_:
        if x["status"] == "남음" and x.get("maturity") and x["maturity"] <= today:
            x["status"], x["why"], x["gone_on"] = "상환", f"만기 {x['maturity']} 지남", x["maturity"]
    note, ok = "", None

    def alive_at(x, d):
        return (x.get("pay_date") or "9999") <= d and (x.get("gone_on") is None or x["gone_on"] > d)

    if balance_eok is not None and bal_date:
        at = [x for x in rows_ if alive_at(x, bal_date)]
        s = sum(x["face_won"] for x in at) / 1e8
        if balance_eok > 0 and abs(s - balance_eok) <= 0.03 * balance_eok:
            ok, note = True, f"{bal_date} 시점 권면 합 {s:,.0f}억 ≈ 재무상태표 {balance_eok:,.0f}억(차이 {s - balance_eok:+,.0f}억 — 발행비용 차감분) → 대조 일치"
        else:
            cand = [x for x in at if x.get("call_date") and x["call_date"] <= bal_date]
            fits = []
            from itertools import combinations
            for k in range(1, len(cand) + 1):
                for sub in combinations(cand, k):
                    s2 = s - sum(x["face_won"] for x in sub) / 1e8
                    if balance_eok > 0 and abs(s2 - balance_eok) <= 0.03 * balance_eok:
                        fits.append(sub)
            if len(fits) == 1:
                for x in fits[0]:
                    x["status"], x["why"] = "상환(잔액 대조)", (f"상환 공시는 못 찾았지만 콜 시점 {x['call_date']}이 지났고, 이 회차를 빼야 "
                                                             f"재무상태표 잔액 {balance_eok:,.0f}억과 맞음")
                    x["gone_on"] = bal_date
                s2 = s - sum(x["face_won"] for x in fits[0]) / 1e8
                ok, note = True, f"{bal_date} 시점 권면 합 {s2:,.0f}억 ≈ 재무상태표 {balance_eok:,.0f}억(일부 회차를 잔액 대조로 상환 처리)"
            else:
                ok = False
                note = (f"{bal_date} 시점 공시 권면 합 {s:,.0f}억 ≠ 재무상태표 {balance_eok:,.0f}억 — "
                        + ("맞는 조합이 여럿이라 어느 회차가 남았는지 정할 수 없음" if fits else
                           "공시 목록에 없는 발행(공모·해외 발행·2010년 이전)이나 일부 상환이 있을 수 있음") + " → 원문 확인 필요")
    elif balance_eok is None:
        note = "재무상태표 신종자본증권 잔액이 없어 대조하지 못함"
    now = [x for x in rows_ if x["status"] == "남음" and (x.get("pay_date") or "9999") <= today]
    for x in rows_:
        x["annual_eok"] = x["face_won"] * x["coupon"] / 100 / 1e8 if x.get("coupon") is not None else None
        x["stepped"] = bool(x["status"] == "남음" and x.get("stepup") and x["stepup"] <= today)
    annual, an = None, ""
    if not now:
        an = "지금 남은 회차 없음"
    elif ok is False:
        an = "잔액 대조 불일치라 계산하지 않음"
    elif any(x.get("coupon") is None for x in now):
        an = "남은 회차 중 표면이자율을 못 읽은 것이 있어 계산하지 않음"
    elif any(x["stepped"] for x in now):
        an = "금리 조정일(스텝업)이 지난 회차가 있어 바뀐 금리를 확인해야 함 — 계산하지 않음"
    else:
        annual = sum(x["annual_eok"] for x in now)
        an = " + ".join(f"제{x['round']}회 {x['face_won'] / 1e8:,.0f}억×{x['coupon']:.3f}%" for x in now) + f" = {annual:,.1f}억"
    return {"rows": sorted(rows_, key=lambda x: (x.get("pay_date") or "", x["round"])), "ok": ok, "note": note,
            "face_sum": sum(x["face_won"] for x in now) / 1e8 if now else 0.0, "annual": annual, "annual_note": an}
