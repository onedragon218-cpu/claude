"""DART 사업보고서 원문(공시서류원본파일)의 '연결재무제표 주석'에서 현금흐름 조정내역 표의 감가상각비·무형자산상각비를 읽는다.

왜 필요한가(2026-12-06): 주석 XBRL은 자산 2조 이상 비금융사도 2023 사업연도부터라, 그 전 연도는 XBRL 파일에 상각비 항목이 없음.
재무제표 본문에도 상각비 줄이 없는 회사(예: 삼성전자 — 현금흐름표 '조정' 한 줄)는 원문 주석 표에만 값이 있음.

- API: OpenDART '공시서류원본파일' document.xml (rcept_no) → ZIP(본문 XML). 같은 DART 키, 보고서 1건 = 요청 1번.
- 보관: 받은 원문 중 주석 단락(연결·별도)만 gzip으로 data/raw/<종목코드>/notes_<접수번호>.xml.gz 에 둔다(원문 전체보다 작게).
- 읽는 규칙(틀린 값이 들어가지 않게 — 하나라도 어긋나면 값을 내지 않고 이유를 돌려줌):
  ① 단락: 제목이 '연결재무제표 주석'인 단락만(별도 '재무제표 주석'은 연결 재무제표가 아예 없는 회사만)
  ② 표: 첫 칸 이름에 감가상각비(또는 합계 줄)가 있고, 조정 항목(법인세·금융수익·퇴직급여·처분손익 등) 이름이 3개 이상이며,
     앞 글에 '현금흐름'과 '조정'이 있는 표. 비용의 성격별 분류·부문별 정보·유형자산 변동표는 제외
  ③ 그런 표가 2개 이상이고 값이 서로 다르면 쓰지 않음
  ④ 열: 머리줄에서 당기·전기(또는 제 N기·제 N-1기) 순서를 확인. 그 줄의 숫자 칸이 정확히 2개일 때만
  ⑤ 단위: 표 바로 앞(또는 표 머리)의 '(단위 : 백만원/천원/억원/원)'을 찾지 못하면 쓰지 않음
  ⑥ 같은 이름 줄이 한 표에 두 번 나오면 쓰지 않음
- 회사 단위 검증(다른 출처 값과 비교 5%)·연도 간 대조는 pipeline.ensure_doc_da 에서 한다.
"""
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
VERSION = 1          # 읽는 규칙을 바꾸면 올린다 → 보관 원문을 다시 읽음(인터넷 없음)


class DocParseError(Exception):
    """원문은 있지만 규칙에 맞는 값을 확정하지 못함(이유 문구)."""


class NotStored(Exception):
    """보관본이 없고 이번에는 받지 않음."""


UNITS = {"원": 1, "천원": 1e3, "백만원": 1e6, "억원": 1e8}
LABELS = {
    "acc_dep": {"감가상각비", "유형자산감가상각비", "유형자산상각비"},
    "acc_amort": {"무형자산상각비", "무형자산상각"},
    "acc_rou_dep": {"사용권자산상각비", "사용권자산감가상각비"},
    "acc_da_total": {"감가상각비및무형자산상각비", "감가상각비와무형자산상각비", "유무형자산상각비", "감가상각비및상각비", "감가상각비와상각비"},
}
ADJ_MARKS = ["법인세", "금융수익", "금융비용", "금융원가", "이자수익", "이자비용", "퇴직급여", "외화환산", "처분이익", "처분손실",
             "지분법", "대손상각", "평가손실", "배당금수익", "손상차손", "주식보상"]
NOT_ADJ_EXACT = {"급여", "매출액", "매출", "기초", "기말", "취득", "기초장부금액", "기말장부금액", "원재료사용액", "운반비", "광고선전비"}

_CELL = re.compile(r"<(TD|TE|TU|TH)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
_ROW = re.compile(r"<TR\b[^>]*>(.*?)</TR\s*>", re.S | re.I)
_TABLE = re.compile(r"<TABLE\b[^>]*>(.*?)</TABLE\s*>", re.S | re.I)
_TITLE = re.compile(r"<TITLE\b[^>]*>(.*?)</TITLE\s*>", re.S | re.I)
_NUMBERING = re.compile(r"^(\(\d+\)|\d+[.)]|[가-하][.)]|[①-⑳]|[ⅰ-ⅹⅠ-Ⅹ]+[.)]?|-)")
_FOOT = re.compile(r"\((\*|주)\d*\)|\*\d*$")


def plain(x):
    """태그를 지우고(사이에 공백 넣지 않음 — '조<SPAN>정내역'처럼 쪼개진 글자를 이어 붙임) 공백까지 뺀 글"""
    x = re.sub(r"&cr;", "", x, flags=re.I)       # DART 원문 XML의 줄바꿈 표시
    return re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]+>", "", x)).replace("\xa0", " "))


def label_key(x):
    t = plain(x)
    for _ in range(3):
        t2 = _NUMBERING.sub("", t)
        if t2 == t:
            break
        t = t2
    return _FOOT.sub("", t)


def num(x):
    """'26,573,816' → 26573816, '(183,380)'·'△1,000'·'-1,000' → 음수, '-' → 0, 숫자가 아니면 None"""
    t = plain(x)
    if t in ("-", "–", "—", "−"):
        return 0.0
    m = re.fullmatch(r"(\()?([△▲\-−])?([\d,]+(?:\.\d+)?)(\))?", t)
    if not m or (m.group(1) is None) != (m.group(4) is None):
        return None
    v = float(m.group(3).replace(",", ""))
    return -v if (m.group(1) or m.group(2)) else v


def _rows(table_xml):
    return [[c[1] for c in _CELL.findall(r)] for r in _ROW.findall(table_xml)]


def regions(xml):
    """{'CFS': 연결재무제표 주석 단락, 'OFS': 재무제표 주석 단락} — 제목(TITLE) 사이 글. 연결 재무제표가 있는 회사면 OFS는 쓰지 않음."""
    allt = [(m.start(), m.end(), plain(m.group(1)), m.group(0)[:m.group(0).find(">")]) for m in _TITLE.finditer(xml)]
    # 목차 제목(ATOC="Y")이 있는 문서면 그것만 단락 경계로 씀(주석 안의 작은 제목에서 단락이 끊기지 않게)
    toc = [t for t in allt if re.search(r'ATOC\s*=\s*"?Y', t[3], re.I)]
    titles = toc if toc else allt
    out, has_cons = {}, False
    for i, (s, e, t, _a) in enumerate(titles):
        t2 = re.sub(r"^[\dⅠ-Ⅹ]+[.)]?", "", t)
        if "연결재무제표" in t2 or "연결감사보고서" in t2:
            has_cons = True
        nxt = titles[i + 1][0] if i + 1 < len(titles) else len(xml)
        if re.fullmatch(r"연결재무제표(에대한)?주석", t2) and "CFS" not in out:
            out["CFS"] = xml[e:nxt]
        elif re.fullmatch(r"재무제표(에대한)?주석", t2) and "OFS" not in out:
            out["OFS"] = xml[e:nxt]
    if has_cons:
        out.pop("OFS", None)
    return out


def _period_order(head_cells):
    """머리줄 칸들 → 숫자 칸 순서가 (당기, 전기)이면 True, (전기, 당기)이면 False, 모르면 None"""
    txt = [plain(c) for c in head_cells]
    cur = [i for i, t in enumerate(txt) if re.fullmatch(r"당기(말)?", t) or t.startswith("당기") and len(t) <= 6]
    pri = [i for i, t in enumerate(txt) if re.fullmatch(r"전기(말)?", t) or t.startswith("전기") and len(t) <= 6]
    if len(cur) == 1 and len(pri) == 1:
        return cur[0] < pri[0]
    ks = [(i, int(m.group(1))) for i, t in enumerate(txt) for m in [re.fullmatch(r"제(\d+)\(?(?:당|전)?\)?기(말)?", t)] if m]
    if len(ks) == 2 and ks[0][1] != ks[1][1]:
        return ks[0][1] > ks[1][1]
    return None


def _unit_before(text_before, rows):
    for src in [plain(text_before)] + [plain("".join(r)) for r in rows[:2]]:
        ms = list(re.finditer(r"단위[:：]?(백만원|천원|억원|원)", src))
        if ms:
            return ms[-1].group(1)
    return None


def find_adjustments(region):
    """주석 단락 → {'cur': {metric: 원}, 'prior': {...}, 'unit', 'where', 'evidence'} 또는 DocParseError"""
    tabs = list(_TABLE.finditer(region))
    cands, notes, last_end = [], [], 0
    for m in tabs:
        rows = _rows(m.group(1))
        ncell = sum(len(r) for r in rows)
        before = region[last_end:m.start()]
        is_unit_only = ncell <= 2 and "단위" in plain(m.group(1))
        if not is_unit_only:
            last_end = m.end()
        labels = [label_key(r[0]) if r else "" for r in rows]
        hit = [(k, i) for i, lb in enumerate(labels) for k, names in LABELS.items() if lb in names]
        if not hit or not any(k in ("acc_dep", "acc_da_total") for k, _ in hit):
            continue
        marks = {mk for lb in labels for mk in ADJ_MARKS if mk in lb}
        if len(marks) < 3 or any(lb in NOT_ADJ_EXACT for lb in labels):
            continue
        ctx = plain(region[max(0, m.start() - 3000):m.start()])
        # 앞 글에 '현금흐름'이 있고, 앞 글의 '조정' 또는 표 안의 '조정'·'당기순이익' 줄(영업에서 창출된 현금 표: 순이익 + 조정)이 있어야 함
        # (2026-12-06 SK하이닉스 2019: '36. 현금흐름표 (1) 영업으로부터 창출된 현금흐름' 표 — 앞 글에 '조정'이 없음)
        # (카카오 2016: '34. 영업으로부터 창출된 현금' — '현금흐름'이라는 말 없이 '창출된 현금', 표 안에 '법인세비용차감전순이익'·'조정' 줄)
        in_tab = any(lb.startswith("조정") or re.fullmatch(r"(당기순(이익|손실|손익)|법인세(비용)?차감전순(이익|손실|손익))(\(손실\))?", lb)
                     for lb in labels)
        cf = "현금흐름" in ctx or "창출된현금" in ctx or "창출한현금" in ctx
        if not cf or ("조정" not in ctx[-1500:] and not in_tab):
            notes.append("조정 항목 표처럼 보이지만 앞 글에 '현금흐름'·'조정'이 없어 제외")
            continue
        unit = _unit_before(region[max(0, m.start() - 1500):m.start()] if not before else before[-1500:], rows)
        if unit is None:
            raise DocParseError("현금흐름 조정내역 표의 단위를 찾지 못함")
        first = min(i for _, i in hit)
        order = None
        for r in rows[:first]:
            order = _period_order(r[1:] if len(r) > 1 else r)
            if order is not None:
                break
        if order is None:
            raise DocParseError("현금흐름 조정내역 표의 열 이름(당기·전기)을 확인하지 못함")
        vals, ev = {"cur": {}, "prior": {}}, []
        for k, i in hit:
            ns = [num(c) for c in rows[i][1:]]
            ns = [v for v in ns if v is not None]
            if len(ns) != 2:
                raise DocParseError(f"'{plain(rows[i][0])}' 줄의 숫자 칸이 2개가 아님({len(ns)}개)")
            if k in vals["cur"]:
                raise DocParseError(f"'{plain(rows[i][0])}' 같은 항목 줄이 한 표에 두 번 있음")
            c, p = (ns[0], ns[1]) if order else (ns[1], ns[0])
            vals["cur"][k], vals["prior"][k] = abs(c) * UNITS[unit], abs(p) * UNITS[unit]
            ev.append(f"{plain(rows[i][0])} {plain(rows[i][1 if order else 2]) if len(rows[i]) > 2 else ''}")
        hd = re.findall(r"(\d{1,2})\.([^0-9:：.]{0,15}(?:현금흐름|창출된현금|창출한현금)[^0-9:：.(]{0,6})", ctx)
        where = (f"{hd[-1][0]}. {hd[-1][1]} — " if hd else "") + "조정내역 표"
        cands.append({**vals, "unit": unit, "where": where, "evidence": " · ".join(ev) + f" (단위 {unit}, 당기 열)"})
    if not cands:
        raise DocParseError("현금흐름 조정내역 표에서 감가상각비 줄을 찾지 못함" + (f"({notes[0]})" if notes else ""))
    if len(cands) > 1 and any(c["cur"] != cands[0]["cur"] for c in cands[1:]):
        raise DocParseError(f"감가상각비가 든 조정내역 표가 {len(cands)}개이고 값이 서로 다름")
    return cands[0]


def parse_notes(xml):
    """주석 단락 글(보관본 또는 원문) → find_adjustments 결과 + basis"""
    reg = regions(xml)
    if not reg:
        raise DocParseError("원문에 '연결재무제표 주석' 단락이 없음(주석이 첨부 감사보고서에만 있는 형식일 수 있음)")
    basis = "CFS" if "CFS" in reg else "OFS"
    r = find_adjustments(reg[basis])
    r["basis"] = basis
    return r


def _decode(b):
    head = b[:200].decode("ascii", "ignore")
    m = re.search(r'encoding="([\w-]+)"', head)
    enc = (m.group(1) if m else "utf-8").lower()
    try:
        return b.decode(enc)
    except (LookupError, UnicodeDecodeError):
        return b.decode("cp949" if enc.startswith("utf") else "utf-8", "replace")


def notes_from_zip(data, rcept_no):
    """원문 ZIP → 주석 단락만 이어 붙인 작은 글(보관용). 본문 파일(<접수번호>.xml)을 먼저 봄."""
    z = zipfile.ZipFile(io.BytesIO(data))
    names = sorted(z.namelist(), key=lambda n: (os.path.basename(n) != f"{rcept_no}.xml", n))
    for n in names:
        if not n.lower().endswith(".xml"):
            continue
        reg = regions(_decode(z.read(n)))
        if reg:
            return "".join(f"<TITLE ATOC=\"Y\">{'연결재무제표 주석' if k == 'CFS' else '재무제표 주석'}</TITLE>{v}" for k, v in reg.items())
    raise DocParseError("원문에 '연결재무제표 주석' 단락이 없음(주석이 첨부 감사보고서에만 있는 형식일 수 있음)")


def path_for(code, rcept_no):
    return os.path.join(config.DATA_DIR, "raw", code, f"notes_{rcept_no}.xml.gz")


def load(code, rcept_no, allow_fetch=True):
    """보관본(주석 단락)이 있으면 그것을, 없으면 DART에서 원문을 받아 주석 단락만 보관한 뒤 그 글을 돌려준다."""
    p = path_for(code, rcept_no)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    if not allow_fetch:
        raise NotStored("원문 주석 보관본 없음")
    url = API + "?" + urllib.parse.urlencode({"crtfc_key": dart.api_key(), "rcept_no": rcept_no})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": dart.UA}), timeout=120) as r:
            data = r.read()
    except Exception as e:
        raise dart.DartUnavailable(f"원문 접속 실패: {e}") from e
    finally:
        time.sleep(0.5)          # 원문 파일은 커서 요청 사이를 조금 띄움
    if not data.startswith(b"PK"):
        raise dart.DartUnavailable(f"원문 ZIP이 아님(응답: {data[:120]!r})")
    txt = notes_from_zip(data, rcept_no)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(txt)
    return txt
