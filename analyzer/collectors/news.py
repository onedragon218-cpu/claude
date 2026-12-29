"""뉴스 제목 수집기. 본문은 받지 않고 제목·날짜·언론사·링크만 저장한다.

주 출처: 구글 뉴스 RSS(news.google.com, 키 불필요). 한 번에 최대 100건이라 한 달씩 나눠 검색한다.
보조: 네이버 뉴스 검색 API — 구글이 막힌 동안 기한이 지난 회사만(2026-12-29 사용자 결정).
   약관(2026년 9월 개정으로 알려진 내용)이 저장 기간과 AI 입력·학습을 제한 → 20일 뒤 삭제(db.purge_naver), 요청문·노드 판정·학습에는 쓰지 않음.
   키: 환경변수 NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 또는 %APPDATA%\\corp-analyzer\\naver_api_key.txt (1줄 Client ID, 2줄 Client Secret)
   네이버 클라우드 NAVER API HUB 키를 먼저 시도하고, 거절되면 예전 개발자센터 키로 시도
로그인·쿠키·브라우저 흉내는 쓰지 않는다.
"""
import datetime as dt
import email.utils
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


UA = "corp-analyzer/1.0 (personal research)"


class NewsUnavailable(Exception):
    items = ()       # 나눠 받다가 중간에 실패했을 때 그때까지 받은 기사(버리지 않고 저장하려고 · 2026-12-28)


class NewsRateLimited(NewsUnavailable):
    """출처가 '요청이 너무 많다'며 잠시 막음(HTTP 429). 출처 고장이 아님 — 쉬었다가 다시 시도(2026-12-07)"""


GOOGLE_GAP = 1.0          # 구글 뉴스 요청 사이 쉬는 초(한꺼번에 몰아 보내면 429로 막힘)
GOOGLE_PAUSE_MIN = 30     # 429를 받으면 이 분 동안 구글 뉴스 요청을 보내지 않음(응답에 Retry-After가 있으면 그 값, 최소 1분·최대 6시간)
_GOOGLE = {"pause_until": None, "last": 0.0}
KST = dt.timezone(dt.timedelta(hours=9))


def _pause_path():
    from .. import config
    return os.path.join(config.DATA_DIR, "google_pause.json")


def _set_pause(until):
    """화면 서버와 백그라운드 수집이 따로 도는 프로그램이라 파일로 함께 봄(다시 켜도 이어서 쉼)"""
    _GOOGLE["pause_until"] = until
    try:
        os.makedirs(os.path.dirname(_pause_path()), exist_ok=True)
        with open(_pause_path(), "w", encoding="utf-8") as f:
            json.dump({"until": until.isoformat(timespec="seconds"), "why": "429"}, f)
    except OSError:
        pass


def google_paused():
    """구글 뉴스를 쉬는 중이면 다시 시도할 시각(datetime), 아니면 None"""
    t = _GOOGLE["pause_until"]
    try:
        with open(_pause_path(), encoding="utf-8") as f:
            t = dt.datetime.fromisoformat(json.load(f)["until"])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    now = dt.datetime.now()
    return t if t and now < t <= now + dt.timedelta(hours=6, minutes=1) else None      # PC 시계가 바뀌어도 6시간보다 오래 쉬지 않음


def _rate_limited_msg(until):
    return (f"구글 뉴스가 요청이 많다며 잠시 막음(HTTP 429, 일시 차단) — 출처 고장 아님, {until:%H:%M} 뒤 자동으로 다시 시도"
            "(못 받은 회사부터 이어서 받음)")


class NaverAuthError(NewsUnavailable):
    """네이버가 키를 거절함(401 인증 실패·403 권한 없음). 이 프로그램이 도는 동안은 네이버를 건너뛰고 구글로."""


NAVER_SRC = "네이버 뉴스(구글이 막힐 때 보조)"      # news 표의 출처 이름 — 이 이름으로 20일 뒤 지움
NAVER_KEEP_DAYS = 20
NAVER_DAILY_MAX = 1000     # 하루 요청 상한(공식 하루 한도 25,000회 — 초과 요금을 확인하지 못해 적게 잡음)
NAVER_GAP = 0.3
_NAVER_BAD = {}       # {키 묶음: (사유, 때)} — 거절된 키는 하루 동안 다시 쓰지 않음(파일이 바뀌면 새 키로 바로 다시 시도)
_NAVER = {"kind": {}, "pause_until": 0.0, "last": 0.0}
NAVER_APIS = {"hub": ("https://naverapihub.apigw.ntruss.com/search/v1/news", "X-NCP-APIGW-API-KEY-ID", "X-NCP-APIGW-API-KEY"),
              "dev": ("https://openapi.naver.com/v1/search/news.json", "X-Naver-Client-Id", "X-Naver-Client-Secret")}


def _bad(k):
    v = _NAVER_BAD.get(k)
    return bool(v and time.time() - v[1] < 86400)


def _use_path():
    from .. import config
    return os.path.join(config.DATA_DIR, "naver_use.json")


def naver_used():
    """오늘 네이버에 보낸 요청 수(화면 서버·백그라운드 공용)"""
    try:
        with open(_use_path(), encoding="utf-8") as f:
            d = json.load(f)
        return int(d["n"]) if d.get("day") == dt.date.today().isoformat() else 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0


def _count_naver():
    n = naver_used() + 1
    try:
        os.makedirs(os.path.dirname(_use_path()), exist_ok=True)
        with open(_use_path(), "w", encoding="utf-8") as f:
            json.dump({"day": dt.date.today().isoformat(), "n": n}, f)
    except OSError:
        pass


def naver_ready():
    """네이버를 지금 보조로 쓸 수 있나: 키가 있고 거절되지 않았고, 오늘 상한 안이고, 막히지 않음"""
    return bool(naver_key()) and naver_used() < NAVER_DAILY_MAX and time.time() >= _NAVER["pause_until"]


def key_file():
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "corp-analyzer", "naver_api_key.txt")


def naver_key():
    cid, sec = os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET")
    if cid and sec:
        k = (cid.strip(), sec.strip())
        return None if _bad(k) else k
    try:
        with open(key_file(), encoding="utf-8-sig") as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        if len(lines) >= 2:
            k = (lines[0], lines[1])
            return None if _bad(k) else k
    except OSError:
        pass
    return None


def naver_problem():
    """거절된 네이버 키 사유(없으면 None) — 화면·기록용, 키 값은 담지 않음"""
    return next((v[0] for k, v in _NAVER_BAD.items() if _bad(k)), None)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


def _date(s):
    try:
        t = email.utils.parsedate_to_datetime(s)
        return (t.astimezone(KST) if t.tzinfo else t).date().isoformat()      # 구글은 세계 표준시로 적음 → 한국 날짜로(오전 9시 전 기사가 하루 전으로 저장되던 오류 · 2026-12-28)
    except (TypeError, ValueError):
        return None


def _press(url):
    try:
        h = urllib.parse.urlparse(url).hostname or ""
    except ValueError:
        return None
    return h[4:] if h.startswith("www.") else h or None


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=dict({"User-Agent": UA}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            d = json.loads(e.read().decode("utf-8", "replace") or "{}")
            body = f" {d.get('errorCode', '')} {d.get('errorMessage', '')}".rstrip()
        except Exception:     # noqa: BLE001
            pass
        if ("openapi.naver.com" in url or "naverapihub" in url) and e.code in (401, 403):
            hub = "naverapihub" in url
            why = (f"네이버 키 인증 실패(401{',' + body if body else ''}) — Client ID·Secret이 맞지 않음: 「재무분석 인증키 설정」 3번으로 다시 넣기"
                   if e.code == 401 else
                   f"네이버 뉴스 검색을 쓸 권한이 없습니다(403{',' + body if body else ''}) — " +
                   ("네이버 클라우드 콘솔 NAVER API HUB의 Application에 '뉴스 검색' 추가" if hub else "네이버 개발자센터 내 애플리케이션 → API 설정에 '검색' 추가"))
            err = NaverAuthError(why)
            err.code = e.code
            raise err from None
        if e.code == 429 and "naver" in url:
            _NAVER["pause_until"] = time.time() + 3600
            raise NewsUnavailable("네이버 호출 한도 초과(HTTP 429, 일시 차단) — 1시간 쉼") from None
        if e.code == 429 and "news.google.com" in url:
            try:
                wait = int(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                wait = 0
            wait = max(60, min(6 * 3600, wait)) if wait > 0 else GOOGLE_PAUSE_MIN * 60      # 값이 없으면 30분(예전에는 1분만 쉬는 오류 · 2026-12-28)
            until = dt.datetime.now() + dt.timedelta(seconds=wait)
            _set_pause(until)
            raise NewsRateLimited(_rate_limited_msg(until)) from None
        raise NewsUnavailable(f"뉴스 접속 실패: HTTP {e.code}{body}") from None
    except Exception as e:
        raise NewsUnavailable(f"뉴스 접속 실패: {e}") from e


def _naver_page(key, params):
    """한 쪽 요청. 어느 방식 키인지 처음 한 번만 가림: API HUB → 401이면 개발자센터"""
    kinds = [_NAVER["kind"][key]] if key in _NAVER["kind"] else ["hub", "dev"]
    first = None
    for kind in kinds:
        if naver_used() >= NAVER_DAILY_MAX:
            raise NewsUnavailable(f"네이버 하루 상한 {NAVER_DAILY_MAX}번에 닿음 — 내일 다시")
        url, h_id, h_sec = NAVER_APIS[kind]
        gap = NAVER_GAP - (time.time() - _NAVER["last"])
        if gap > 0:
            time.sleep(gap)
        _NAVER["last"] = time.time()
        _count_naver()
        try:
            txt = _get(url + "?" + urllib.parse.urlencode(params), {h_id: key[0], h_sec: key[1]})
        except NaverAuthError as e:
            first = first or e
            if e.code == 401 and kind != kinds[-1]:
                continue
            why = e if e.code == 403 else first
            _NAVER_BAD[key] = (str(why), time.time())
            raise why
        _NAVER["kind"][key] = kind
        try:
            return json.loads(txt)
        except ValueError as e:
            raise NewsUnavailable("네이버 응답을 읽지 못함") from e


def naver(query, since, key=None, max_pages=5):
    """네이버 뉴스 검색 API, 최신순. since(date) 이전 기사가 나오면 멈춘다. 반환: (요청 수, 기사 목록)"""
    key = key or naver_key()
    if not key:
        raise NewsUnavailable("네이버 API 키 없음")
    out, n = [], 0
    for page in range(max_pages):
        n += 1
        d = _naver_page(tuple(key), {"query": query, "display": 100, "start": page * 100 + 1, "sort": "date"})
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            raise NewsUnavailable("네이버 응답에 기사 목록이 보이지 않음(형식이 바뀌었을 수 있음)")
        old = False
        for it in d["items"]:
            day = _date(it.get("pubDate"))
            if not day:
                continue
            if day < since.isoformat():
                old = True
                continue
            link = it.get("originallink") or it.get("link")
            out.append({"published": day, "title": clean(it.get("title")), "link": it.get("link") or link, "press": _press(link)})
        if old or len(d["items"]) < 100:
            break
    return n, out


def google(query, since, until=None):
    """구글 뉴스 RSS를 한 달씩 나눠 검색. 반환: (요청 수, 기사 목록). 중간에 실패하면 오류의 items에 그때까지 받은 기사를 담음"""
    out = []
    try:
        return _google(query, since, until or dt.date.today(), out)
    except NewsUnavailable as e:
        e.items = list(out)
        raise


def _google(query, since, until, out):
    n, start = 0, since
    while start <= until:
        end = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        q = f"{query} after:{start.isoformat()} before:{min(end, until + dt.timedelta(days=1)).isoformat()}"
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "ko", "gl": "KR", "ceid": "KR:ko"})
        if google_paused():                       # 막힌 동안은 요청을 보내지 않음(계속 보내면 더 오래 막힘)
            raise NewsRateLimited(_rate_limited_msg(google_paused()))
        gap = GOOGLE_GAP - (time.time() - _GOOGLE["last"])
        if gap > 0:
            time.sleep(gap)
        _GOOGLE["last"] = time.time()
        n += 1
        try:
            root = ET.fromstring(_get(url))
        except ET.ParseError as e:
            raise NewsUnavailable("구글 뉴스 응답을 읽지 못함") from e
        for it in root.iter("item"):
            title = clean(it.findtext("title"))
            press = clean(it.findtext("source")) or None
            if press and title.endswith(" - " + press):
                title = title[: -len(press) - 3]
            day = _date(it.findtext("pubDate"))
            if day and title:
                out.append({"published": day, "title": title, "link": it.findtext("link"), "press": press})
        start = end
    return n, out


def search_link(title):
    """링크가 없는 제목(예: 증권사 시세 뉴스 제목)은 네이버 뉴스 제목 검색 주소로 연결한다."""
    return "https://search.naver.com/search.naver?where=news&query=" + urllib.parse.quote(f'"{title}"')


def fetch(query, since):
    """구글 뉴스 RSS. 반환: (출처 이름, 요청 수, 기사 목록). 네이버는 pipeline.naver_fill에서만(보조)"""
    try:
        n, items = google(query, since)
        return "구글 뉴스 RSS", n, items
    except NewsUnavailable as e:
        err = (NewsRateLimited if isinstance(e, NewsRateLimited) else NewsUnavailable)(f"구글: {e}")
        err.items = e.items
        raise err from None
