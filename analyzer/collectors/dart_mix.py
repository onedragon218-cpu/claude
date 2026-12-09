"""DART 정기보고서 원문에서 지역별·제품별 매출을 읽는다(2026-12-09 묶음 4 · N8·C5·A10).

왜: WiseReport 구성비는 '제품/상품/서비스' 같은 매출 유형 구분이라 핵심 질문 재료가 못 됨(덴티움: 중국 비중이 핵심인데 입력에 없었음).

- 원문: DART 뷰어(키 필요 없음)의 목차에서 두 단락만 받는다.
  ① 연결재무제표 주석 '영업부문' → '지역에 대한 공시' 표(외부고객으로부터의 수익) — DART 표준 주석 형식(머리 칸이 여러 줄로 묶임)
  ② 'II. 사업의 내용 — 주요 제품 및 서비스' 표(품목별 매출액·비중)
- 보관: data/raw/<종목코드>/mix_<접수번호>.json.gz (읽은 표 원문 조각 + 결과). 같은 보고서는 다시 받지 않음.
- 틀린 값이 들어가지 않게(하나라도 어긋나면 그 표는 쓰지 않고 이유를 남김):
  · 단위 문구('(단위 : 천원/백만원/원/억원)')를 표 바로 앞에서 찾지 못하면 안 씀
  · 항목 합 = 표의 합계(0.5% 안), 표의 합계 = 같은 보고서의 누적 매출(1% 안)일 때만 씀
"""
import gzip
import html
import json
import os
import re
import time
import urllib.parse

from .. import config

VERSION = 1
UNIT = {"원": 1.0, "천원": 1e3, "백만원": 1e6, "억원": 1e8}


def plain(x):
    x = re.sub(r"<br\s*/?>", " ", x or "", flags=re.I)
    x = html.unescape(re.sub(r"<[^>]+>", "", x)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", x).strip()


def num(x):
    s = plain(x).replace(",", "").replace(" ", "")
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-") or s.startswith("△")
    s = s.strip("()").lstrip("-△")
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    return -float(s) if neg else float(s)


def lead_num(x):
    """'28,172 (2.8%)'처럼 금액 뒤에 비중이 붙은 칸은 앞 금액만"""
    t = plain(x)
    m = re.match(r"^\s*(\(?[-△]?[\d,]+(\.\d+)?\)?)(\s*\(\s*-?[\d.]+\s*%\s*\))?\s*$", t)
    return num(m.group(1)) if m else None


def grid(table_html):
    """표 → (머리 줄 칸 이름 목록(열마다 가장 아래 머리 칸), 본문 줄 [[칸 글]]). colspan·rowspan을 펼친다"""
    head, body = [], []
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.S | re.I)
    occupied = {}                      # (행, 열) → 글(rowspan으로 내려온 칸)
    out = []
    for ri, r in enumerate(rows):
        cells = re.findall(r"<(t[hd])([^>]*)>(.*?)</t[hd]>", r, re.S | re.I)
        line, ci = [], 0
        for tag, attr, txt in cells:
            while (ri, ci) in occupied:
                line.append(occupied.pop((ri, ci))); ci += 1
            cs = int((re.search(r"colspan=['\"]?(\d+)", attr, re.I) or [0, 1])[1])
            rs = int((re.search(r"rowspan=['\"]?(\d+)", attr, re.I) or [0, 1])[1])
            t = plain(txt)
            for k in range(cs):
                line.append(t)
                for d in range(1, rs):
                    occupied[(ri + d, ci + k)] = t
            ci += cs
        while (ri, ci) in occupied:
            line.append(occupied.pop((ri, ci))); ci += 1
        out.append((tag.lower() == "th" if cells else False, line))
    for is_head, line in out:
        (head if is_head else body).append(line)
    leaf = head[-1] if head else []
    grid.paths = [" / ".join(dict.fromkeys(h[i] for h in head if i < len(h) and h[i])) for i in range(len(leaf))]   # 열마다 위→아래 머리 글
    return leaf, body


def _unit_near(text_before):
    m = list(re.finditer(r"단위\s*[:：]?\s*(천원|백만원|억원|원)", text_before[-400:]))
    return UNIT[m[-1].group(1)] if m else None


def _tables_after(htm, key, limit=4):
    """key 글 뒤에 나오는 표들: [(앞 글, 표 html)]"""
    i = htm.find(key)
    out = []
    while i >= 0 and len(out) < limit:
        j = htm.lower().find("<table", i)
        if j < 0:
            break
        k = htm.lower().find("</table>", j)
        out.append((plain(htm[max(0, j - 1500):j]), htm[j:k + 8]))
        i = k
    return out


def geo_mix(seg_html, revenue):
    """영업부문 주석의 '지역에 대한 공시' 첫 표(당기). revenue = 같은 보고서 누적 매출(원). 반환 dict 또는 (None, 이유)"""
    if "지역에 대한 공시" not in seg_html:
        return None, "영업부문 주석에 '지역에 대한 공시' 표가 없음"
    for before, tb in _tables_after(seg_html, "지역에 대한 공시"):
        leaf, body = grid(tb)
        row = next((r for r in body if r and re.sub(r"\s", "", r[0]) in ("외부고객으로부터의수익", "수익", "매출액", "외부매출", "영업수익")), None)
        if not row:
            continue
        unit = _unit_near(before)
        if unit is None:
            return None, "단위 문구를 못 찾음"
        vals = [num(x) for x in row[1:]]
        names = leaf[1:] if len(leaf) == len(row) else None
        if not names:
            return None, "머리 칸 수와 값 칸 수가 다름"
        paths = grid.paths[1:]
        # 열 분류는 위→아래 머리 글 전체로(나이스정보통신: 맨 아래 칸은 '지역 합계'인데 위 칸이 '조정및제거'인 열이 있음)
        items = [(n, v * unit, pth) for n, v, pth in zip(names, vals, paths) if v is not None]
        is_adj = lambda pth: bool(re.search(r"조정|제거", pth))
        adj = [(n, v) for n, v, pth in items if is_adj(pth)]
        tots = [(n, v, pth) for n, v, pth in items if "합계" in n and not is_adj(pth)]
        parts = [(n, v) for n, v, pth in items if "합계" not in n and not is_adj(pth)]
        reg = [v for n, v, pth in tots if "지역" in n] if len(tots) > 1 else [v for _, v, _ in tots]
        if len(reg) > 1:
            reg = reg[:1] if all(abs(x - reg[0]) < 1 for x in reg) else reg
        if len(reg) != 1 or not parts:
            return None, "지역 합계 칸을 하나로 특정하지 못함"
        rt = reg[0]
        final = next((v for n, v, _ in tots[::-1] if "지역" not in n), rt) if adj else rt
        if abs(sum(v for _, v in parts) - rt) > abs(rt) * 0.005:
            return None, f"지역 합 {sum(v for _, v in parts) / 1e8:,.1f}억 ≠ 표 합계 {rt / 1e8:,.1f}억"
        if revenue and abs(final - revenue) > abs(revenue) * 0.01:
            return None, f"표 합계 {final / 1e8:,.1f}억 ≠ 누적 매출 {revenue / 1e8:,.1f}억"
        return {"items": [{"name": n, "value": v, "pct": v / rt * 100} for n, v in parts], "total": rt,
                "note": (f"내부거래 제거 전 지역 합계 {rt / 1e8:,.1f}억 기준 비중(조정·제거 {sum(v for _, v in adj) / 1e8:,.1f}억)" if adj else None)}, None
    return None, "'지역에 대한 공시' 뒤에서 수익 줄이 있는 표를 못 찾음"


def product_mix(prod_html, revenue):
    """'주요 제품 및 서비스' 단락의 첫 품목 표에서 가장 왼쪽(최근 기간) 매출액 열. 합계 줄이 누적 매출과 맞을 때만"""
    for before, tb in _tables_after(prod_html, "주요 제품", 3):
        leaf, body = grid(tb)
        unit = _unit_near(before + " " + plain(tb[:600]))
        if unit is None:
            continue
        hcol = lambda h: re.sub(r"\s", "", h) in ("매출액", "매출", "금액") or re.sub(r"\s", "", h).startswith("매출액")
        if not leaf and body and any(hcol(c) for c in body[0]):      # 머리 칸을 <td>로 적은 표(나이스정보통신)
            leaf, body = body[0], body[1:]
        # 열 찾기: 머리에 '매출액'이 처음 나오는 열(가장 최근 기간) — 머리 마지막 줄 기준
        try:
            col = next(i for i, h in enumerate(leaf) if hcol(h))
        except StopIteration:
            continue
        ci = next((i for i, h in enumerate(leaf[:col]) if re.sub(r"\s", "", h) in ("회사", "회사명", "법인", "법인명")), None)
        pi = next((i for i, h in enumerate(leaf[:col]) if "품목" in re.sub(r"\s", "", h)), None)
        rows, total = [], None
        for r in body:
            if len(r) <= col:
                continue
            v = lead_num(r[col])
            label_cells = [c for c in r[:col] if c and num(c) is None]
            if v is None or not label_cells:
                continue
            if any(re.sub(r"\s", "", c) in ("합계", "총계", "계", "매출합계") for c in label_cells):
                total = v * unit
                continue
            if pi is not None:
                nm = (r[ci] + " " if ci is not None and r[ci] else "") + r[pi]
            else:                          # 품목 이름: 앞 칸 중 매출유형(제품/상품/기타)을 뺀 첫 칸
                nm = next((c for c in label_cells if c not in ("제품", "상품", "용역", "서비스", "기타", "제품 등", "상품 등")), label_cells[-1])
            rows.append((nm, v * unit, " · ".join(dict.fromkeys(label_cells))))
        if not rows or total is None:
            continue
        s = sum(v for _, v, _ in rows)
        if abs(s - total) > abs(total) * 0.005:
            return None, f"품목 합 {s / 1e8:,.1f}억 ≠ 표 합계 {total / 1e8:,.1f}억(표 모양을 확실히 못 읽음)"
        if revenue and abs(total - revenue) > abs(revenue) * 0.01:
            return None, f"표 합계 {total / 1e8:,.1f}억 ≠ 누적 매출 {revenue / 1e8:,.1f}억(기간·기준이 다른 표)"
        return {"items": [{"name": n, "value": v, "pct": v / total * 100, "path": p} for n, v, p in rows], "total": total,
                "period": leaf[col] if leaf[col] != "매출액" else None}, None
    return None, "'주요 제품' 표에서 매출액 열·합계 줄을 못 찾음"


# ---------------------------------------------------------------- 받기·보관
def path_for(code, rcept_no):
    return os.path.join(config.DATA_DIR, "raw", code, f"mix_{rcept_no}.json.gz")


def toc(rcept_no):
    from . import dart_shares as S
    page = S._get(S.VIEW.format(rcept_no)).decode("utf-8", "replace")
    return re.findall(r"node\d+\['text'\]\s*=\s*\"([^\"]*)\";\s*node\d+\['id'\]\s*=\s*\"\d+\";\s*node\d+\['rcpNo'\]\s*=\s*\"\d+\";\s*"
                      r"node\d+\['dcmNo'\]\s*=\s*\"(\d+)\";\s*node\d+\['eleId'\]\s*=\s*\"(\d+)\";\s*node\d+\['offset'\]\s*=\s*\"(\d+)\";\s*"
                      r"node\d+\['length'\]\s*=\s*\"(\d+)\";\s*node\d+\['dtd'\]\s*=\s*\"([^\"]*)\"", page)


def _part(rcept_no, node):
    from . import dart_shares as S
    _, dcm, ele, off, ln, dtd = node
    q = {"rcpNo": rcept_no, "dcmNo": dcm, "eleId": ele, "offset": off, "length": ln, "dtd": dtd}
    for k in range(3):
        try:
            time.sleep(0.5)
            return S._decode_html(S._get(S.VIEWER + urllib.parse.urlencode(q)))
        except Exception:          # noqa: BLE001
            if k == 2:
                raise
            time.sleep(2 ** k)


def fetch(rcept_no):
    """원문 두 단락(html). 반환 dict(seg=..., prod=...) — 못 찾은 단락은 빈 글"""
    nodes = toc(rcept_no)
    seg = next((n for n in nodes if re.search(r"영업부문", n[0]) and "(연결)" in n[0]), None) or \
        next((n for n in nodes if re.search(r"영업부문", n[0])), None)
    prod = next((n for n in nodes if re.sub(r"\s", "", n[0]).endswith("주요제품및서비스")), None)
    return {"seg": _part(rcept_no, seg) if seg else "", "prod": _part(rcept_no, prod) if prod else "",
            "seg_title": seg[0] if seg else None}


def load(code, rcept_no, allow_fetch=True):
    p = path_for(code, rcept_no)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)
    if not allow_fetch:
        return None
    d = fetch(rcept_no)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    return d


def read(code, rcept_no, revenue, allow_fetch=False):
    """반환 dict(geo, geo_why, prod, prod_why, rcept_no) 또는 None(보관본 없음)"""
    d = load(code, rcept_no, allow_fetch)
    if d is None:
        return None
    g, gw = geo_mix(d.get("seg") or "", revenue) if d.get("seg") else (None, "영업부문 주석 단락을 못 찾음")
    pr, pw = product_mix(d.get("prod") or "", revenue) if d.get("prod") else (None, "'주요 제품 및 서비스' 단락을 못 찾음")
    return {"geo": g, "geo_why": gw, "prod": pr, "prod_why": pw, "rcept_no": rcept_no}
