# -*- coding: utf-8 -*-
"""
ai-news-bot v2 — RSS/API -> 카테고리별 Telegram 발송
표준 라이브러리만 사용 (pip install 불필요). Python 3.10+.

동작:
  1. config.json 로드 (bot_token, chat_id, categories, sources)
  2. 소스별 항목 수집 (RSS/Atom + huggingnews / hf_papers / hf_models / github_search 핸들러)
  3. state.json 의 seen 목록과 대조해 새 항목만 필터
  4. 카테고리별로 텔레그램 sendMessage (HTML, 4096자 청크 분할)
  5. state.json 갱신

v2 여지: send 전에 요약 단계(Claude API 등) 삽입 지점은 build_messages() 직전.
"""

import json
import os
import re
import sys
import html
import time
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = BASE_DIR / "config.example.json"
STATE_PATH = BASE_DIR / "state.json"

MAX_SEEN_PER_SOURCE = 500        # state.json 비대화 방지 캡
MAX_PENDING = 1000               # 발송 전 대기 큐 상한. 주 1회 발송이라 일주일 치 약 700건을 담는다(11-16)
TELEGRAM_MSG_LIMIT = 4000        # 4096 제한에 여유
SUMMARY_LIMIT = 900              # 항목당 본문 저장 상한(자). 브리핑 입력 토큰과 직결
FEED_MAX_AGE_DAYS = 21           # 이보다 오래된 피드 항목은 버린다(뉴스로서 의미 없음)

# ---- 원문 본문 보강 -------------------------------------------------------
# 브리핑을 쓰는 Claude 클라우드 routine 은 샌드박스 안이라 GitHub 외 호스트로 나가지
# 못한다(Reddit·HuggingFace·언론 원문 전부 403). 반면 이 스크립트가 도는 GitHub Actions
# 러너는 네트워크 제한이 없다. 그래서 원문 읽기를 여기로 끌어와 state.json 에 실어 보낸다.
ARTICLE_LIMIT = 2000             # 보강 본문 저장 상한(자). state.json 크기와 직결
ENRICH_MAX_PER_RUN = 40          # 실행당 보강 시도 상한 — 러너 시간·state 크기 억제
ENRICH_MIN_SUMMARY = 600         # 피드 본문이 이보다 짧을 때만 원문을 받으러 간다
ENRICH_TIMEOUT_SEC = 15          # 기사 한 건에 오래 매달리지 않는다(소켓 타임아웃)
ENRICH_DEADLINE_SEC = 240        # 보강 전체 예산. 건수 상한만으로는 시간이 안 잡힌다
ENRICH_DELAY_SEC = 0.5           # 기사 간 간격
ENRICH_MAX_BYTES = 2_000_000     # 응답 본문 상한 — 거대 페이지 방어
# 합성 요약을 쓰는 소스 타입. link 가 기사 원문이 아니라 모델/레포 페이지라 보강 의미 없음.
ENRICH_SKIP_TYPES = ("hf_models", "github_search")
HTTP_RETRIES = 2                 # 429/503 재시도 횟수
RETRY_BACKOFF_SEC = 4            # 재시도 간격(회차마다 배수)
SOURCE_DELAY_SEC = 1.0           # 소스 간 간격 — 같은 호스트 연속 타격 방지
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ai-news-bot/1.0"

# Windows 콘솔(cp949)에서 한국어/이모지 로그 깨짐 방지
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


def http_get(url: str, timeout: int = 30, extra_headers: dict | None = None,
             retries: int | None = None, max_bytes: int | None = None,
             with_charset: bool = False):
    """
    429/503 은 잠깐 쉬고 재시도한다(Reddit 이 연속 요청에 특히 민감).

    max_bytes 를 주면 그만큼만 읽고 끊는다 — 다 받아놓고 자르면 상한이 방어가 못 된다.
    with_charset 는 (bytes, charset|None) 을 돌려준다. 응답 헤더의 charset 이
    meta 태그보다 신뢰도가 높은데, 그냥 버리면 EUC-KR 페이지가 깨진 채 저장된다.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    attempts = HTTP_RETRIES if retries is None else retries
    req = urllib.request.Request(url, headers=headers)
    last_err = None
    for attempt in range(attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes) if max_bytes else resp.read()
                if with_charset:
                    return raw, resp.headers.get_content_charset()
                return raw
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code not in (429, 503) or attempt == attempts:
                raise
            wait = RETRY_BACKOFF_SEC * (attempt + 1)
            log(f"  {e.code} — {wait}s 후 재시도 ({attempt + 1}/{HTTP_RETRIES})")
            time.sleep(wait)
    raise last_err  # 도달하지 않음(위 raise 로 빠져나간다)


def http_get_json(url: str, timeout: int = 30, extra_headers: dict | None = None):
    return json.loads(http_get(url, timeout=timeout, extra_headers=extra_headers))


# ---------------------------------------------------------------- RSS / Atom

def strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def clean_html(raw_text: str, limit: int = SUMMARY_LIMIT) -> str:
    """피드 본문에서 태그/엔티티를 걷어내 한 덩어리 평문으로 만든다."""
    if not raw_text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw_text)
    text = re.sub(r"(?i)<br\s*/?>|</p>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    return text[:limit]


def decode_html(raw: bytes, header_charset: str | None = None) -> str:
    """
    엄격 UTF-8 > HTTP 헤더 charset > meta charset > utf-8(replace) 순으로 시도한다.

    선언을 먼저 믿으면 안 된다. latin-1 계열은 어떤 바이트든 받아버리므로,
    UTF-8 페이지에 iso-8859-1 을 붙여 보내는 흔한 서버 앞에서 조용히 mojibake 가
    만들어지고 대체 문자가 0개라 MOJIBAKE_RATIO 가드도 못 잡는다.
    반대로 진짜 EUC-KR·Shift_JIS 바이트는 엄격 UTF-8 디코딩에 거의 확실히 실패하므로,
    UTF-8 을 먼저 시도해도 그쪽 페이지를 가로채지 않는다.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    head = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r'(?i)charset=["\']?([\w-]+)', head)
    for enc in (header_charset, m.group(1) if m else None):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


# 본문일 가능성이 낮아 통째로 버리는 영역
NOISE_TAGS = ("script", "style", "nav", "header", "footer", "aside", "form", "noscript")
# 디코딩이 틀어졌을 때 나오는 대체 문자 비율 상한. 넘으면 본문으로 쓰지 않는다.
MOJIBAKE_RATIO = 0.02


def find_tag(low: str, pat: str, start: int) -> int:
    """
    pat 바로 뒤가 태그 경계인 위치만 돌려준다.

    단순 find 는 <scriptx> 를 <script> 로, </scriptx> 를 </script> 로 오인한다.
    커스텀 엘리먼트(<nav-menu>, <header-bar>, <form-field>)에서 실제로 걸린다.
    """
    i = low.find(pat, start)
    while i != -1:
        nxt = low[i + len(pat):i + len(pat) + 1]
        if not nxt or nxt in " \t\n\r>/":
            return i
        i = low.find(pat, i + len(pat))
    return -1


def strip_tag_blocks(doc: str, tag: str) -> str:
    """
    <tag>...</tag> 를 통째로 걷어낸다. 정규식 `.*?` 는 닫는 태그가 없는 입력에서
    비선형으로 튀므로(40KB 에 1초) 선형 스캔으로 대체한다.

    출력 커서(kept_from)와 탐색 커서(scan)를 분리해야 한다 — 하나로 쓰면
    태그가 아닌 것을 건너뛸 때 앞 본문이 잘려나간다.
    닫는 태그가 없으면 그 자리만 넘어간다. 나머지를 버리면 미닫힘 <form> 하나에
    기사 전체가 사라진다(원본 정규식은 매치 실패 시 전부 보존했다).
    """
    low = doc.lower()
    open_pat, close_pat = f"<{tag}", f"</{tag}"
    out, kept_from, scan = [], 0, 0
    while True:
        start = find_tag(low, open_pat, scan)
        if start == -1:
            break
        end = find_tag(low, close_pat, start)
        if end == -1:
            scan = start + len(open_pat)
            continue
        tail = low.find(">", end)
        out.append(doc[kept_from:start])
        kept_from = scan = len(doc) if tail == -1 else tail + 1
    out.append(doc[kept_from:])
    return " ".join(out)


def inner_tag_block(doc: str, tag: str) -> str:
    """
    <tag ...> ... </tag> 의 안쪽을 돌려준다. 없으면 빈 문자열. 선형 스캔.

    첫 후보가 가짜 태그(<articlex>)여도 포기하지 않고 다음 후보를 찾는다.
    """
    low = doc.lower()
    scan = 0
    while True:
        start = find_tag(low, f"<{tag}", scan)
        if start == -1:
            return ""
        open_end = low.find(">", start)
        close = find_tag(low, f"</{tag}", open_end if open_end != -1 else start)
        if open_end != -1 and close != -1:
            return doc[open_end + 1:close]
        scan = start + len(tag) + 1


def extract_article(raw: bytes, header_charset: str | None = None) -> str:
    """
    기사 페이지 HTML 에서 본문으로 쓸 평문을 뽑는다. 외부 의존성 없이 표준 라이브러리만.

    완벽한 추출을 노리지 않는다 — 브리핑을 쓸 근거가 될 정도면 충분하다.
    <article>/<main> 이 있으면 그 안만, 없으면 문서 전체에서 <p> 를 긁는다.
    """
    doc = decode_html(raw, header_charset)
    # 인코딩을 못 맞춘 페이지는 쓰레기를 저장하느니 포기한다.
    if doc and doc.count("�") / len(doc) > MOJIBAKE_RATIO:
        return ""
    for tag in NOISE_TAGS:
        doc = strip_tag_blocks(doc, tag)

    region = doc
    for tag in ("article", "main"):
        inner = inner_tag_block(doc, tag)
        if len(inner) > 200:  # 껍데기만 있는 <main> 에 속지 않는다
            region = inner
            break

    paras = [clean_html(p, ARTICLE_LIMIT) for p in re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", region)]
    body = "\n\n".join(p for p in paras if len(p) > 40)
    if len(body) < 200:  # <p> 를 안 쓰는 페이지 — 영역 전체를 평문화
        body = clean_html(region, ARTICLE_LIMIT)
    return body[:ARTICLE_LIMIT]


def enrich_entries(entries: list) -> None:
    """
    pending 항목의 본문을 원문에서 보강해 'full' 을 채운다(제자리 수정).

    피드 본문이 이미 충분하면 건너뛴다. 실패는 그 항목만 버리고 계속 간다 —
    수집 자체를 실패시키지 않는 게 중요하다.
    """
    targets = [e for e in entries if len(e.get("summary") or "") < ENRICH_MIN_SUMMARY
               and str(e.get("link", "")).startswith(("http://", "https://"))]
    if not targets:
        return

    over = len(targets) - ENRICH_MAX_PER_RUN
    if over > 0:
        log(f"본문 보강 대상 {len(targets)}건 중 상한 {ENRICH_MAX_PER_RUN}건만 시도 — {over}건은 피드 요약만 남는다")
        targets = targets[:ENRICH_MAX_PER_RUN]

    ok = 0
    started = time.monotonic()
    for idx, entry in enumerate(targets):
        if time.monotonic() - started > ENRICH_DEADLINE_SEC:
            log(f"본문 보강 예산 {ENRICH_DEADLINE_SEC}s 소진 — 남은 {len(targets) - idx}건은 피드 요약만 남는다")
            break
        if idx:
            time.sleep(ENRICH_DELAY_SEC)
        try:
            # 재시도 금지: 기사 한 건 때문에 429 백오프를 도는 건 수집 전체를 위태롭게 한다.
            raw, charset = http_get(entry["link"], timeout=ENRICH_TIMEOUT_SEC, retries=0,
                                    max_bytes=ENRICH_MAX_BYTES, with_charset=True)
            body = extract_article(raw, charset)
        except Exception as e:
            log(f"  본문 보강 실패 [{entry.get('source')}] {e}")
            continue
        if len(body) > len(entry.get("summary") or ""):
            entry["full"] = body
            ok += 1
    log(f"본문 보강 완료 — {ok}/{len(targets)}건")


# 피드에서 본문으로 쓸 만한 필드들. 앞쪽이 우선.
BODY_TAGS = ("encoded", "content", "description", "summary", "subtitle")
# 발행 시각 후보. 앞쪽이 우선.
DATE_TAGS = ("published", "pubDate", "updated", "date")


def parse_date(text: str):
    """RSS(RFC822) / Atom(ISO8601) 양쪽을 받아 datetime 으로. 실패하면 None."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return parsedate_to_datetime(text)
    except Exception:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


def sort_by_date(items):
    """
    [(id, title, link, summary, dt)] 를 최신순으로 정렬하고 dt 를 떼어낸다.
    FEED_MAX_AGE_DAYS 보다 오래된 항목은 버린다.

    피드 순서가 최신순이라는 보장이 없다 — Hugging Face Blog 는 831건을 오래된 것부터
    싣는다. 순서만 고쳐서는 부족한데, 최신 글이 이미 seen 에 들어간 뒤에는 남은 "신규"가
    전부 옛글이라 그것들이 올라오기 때문이다. 그래서 나이로도 잘라낸다.
    날짜가 하나도 없는 피드는 원래 순서를 유지한다(자를 근거가 없다).
    """
    if not any(dt for *_rest, dt in items):
        return [tuple(rest) for *rest, _dt in items]

    cutoff = datetime.now(timezone.utc) - timedelta(days=FEED_MAX_AGE_DAYS)
    fallback = datetime.min.replace(tzinfo=timezone.utc)

    def as_utc(dt):
        if dt is None:
            return None
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    # 날짜가 없는 항목은 남긴다 — 같은 피드 안에서 일부만 날짜가 빠진 경우다.
    kept = [it for it in items if (as_utc(it[-1]) or cutoff) >= cutoff]
    ordered = sorted(kept, key=lambda x: as_utc(x[-1]) or fallback, reverse=True)
    return [tuple(rest) for *rest, _dt in ordered]


def parse_feed(raw: bytes):
    """
    RSS 2.0 / Atom 공용 파서. [(id, title, link, summary)] 반환.

    summary 를 같이 걷어오는 게 중요하다 — WebFetch 가 막히는 사이트(Reddit 등)라도
    피드 본문만 있으면 브리핑에서 내용을 확인할 수 있다.
    """
    root = ET.fromstring(raw)
    items = []

    # RSS 2.0: rss > channel > item
    for item in root.iter():
        if strip_ns(item.tag) != "item":
            continue
        title, link, guid = "", "", ""
        bodies, dates = {}, {}
        for child in item:
            t = strip_ns(child.tag)
            if t == "title":
                title = (child.text or "").strip()
            elif t == "link":
                link = (child.text or "").strip()
            elif t == "guid":
                guid = (child.text or "").strip()
            elif t in BODY_TAGS and child.text:
                bodies.setdefault(t, child.text)
            elif t in DATE_TAGS and child.text:
                dates.setdefault(t, child.text)
        if title and link:
            body = next((bodies[t] for t in BODY_TAGS if t in bodies), "")
            dt = next((parse_date(dates[t]) for t in DATE_TAGS if t in dates), None)
            items.append((guid or link, title, link, clean_html(body), dt))

    if items:
        return sort_by_date(items)

    # Atom: feed > entry
    for entry in root.iter():
        if strip_ns(entry.tag) != "entry":
            continue
        title, link, eid = "", "", ""
        bodies, dates = {}, {}
        for child in entry:
            t = strip_ns(child.tag)
            if t == "title":
                title = (child.text or "").strip()
            elif t == "link":
                href = child.get("href", "")
                rel = child.get("rel", "alternate")
                if href and rel == "alternate":
                    link = href
                elif href and not link:
                    link = href
            elif t == "id":
                eid = (child.text or "").strip()
            elif t in BODY_TAGS and child.text:
                bodies.setdefault(t, child.text)
            elif t in DATE_TAGS and child.text:
                dates.setdefault(t, child.text)
        if title and link:
            body = next((bodies[t] for t in BODY_TAGS if t in bodies), "")
            dt = next((parse_date(dates[t]) for t in DATE_TAGS if t in dates), None)
            items.append((eid or link, title, link, clean_html(body), dt))

    return sort_by_date(items)


# ------------------------------------------------------------- HuggingNews

def parse_huggingnews():
    """
    huggingnews.com 은 RSS 미제공(2026-07 확인). SvelteKit 데이터 엔드포인트
    /__data.json 을 파싱한다. 포맷: devalue — 평탄 배열 + 인덱스 참조.
    스토리 객체는 {"title": i, "slug": j, "primaryRoutingTopic": k, ...} 형태이므로
    배열을 훑어 title+slug 를 가진 dict 만 골라 인덱스를 역참조한다.
    URL 패턴: https://huggingnews.com/{topic}/{slug}
    """
    raw = http_get("https://huggingnews.com/__data.json")
    doc = json.loads(raw)

    items = []
    for node in doc.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        arr = node.get("data")
        if not isinstance(arr, list):
            continue
        for el in arr:
            if not (isinstance(el, dict) and "title" in el and "slug" in el):
                continue

            def deref(key, default=None):
                idx = el.get(key)
                if isinstance(idx, int) and 0 <= idx < len(arr):
                    v = arr[idx]
                    if isinstance(v, (str, int, float)):
                        return v
                return default

            title = deref("title")
            slug = deref("slug")
            topic = deref("primaryRoutingTopic", "ai")
            published = deref("publishedAt", 0)  # ms epoch
            if not (isinstance(title, str) and isinstance(slug, str)):
                continue
            link = f"https://huggingnews.com/{topic}/{slug}"
            items.append((published or 0, slug, title, link))

    # 최신순 정렬, slug 중복 제거
    items.sort(key=lambda x: x[0], reverse=True)
    seen_slugs, out = set(), []
    for _, slug, title, link in items:
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        out.append((slug, title, link, ""))  # 본문 미제공
    return out


# ------------------------------------------- Hugging Face / GitHub (JSON API)

def parse_hf_papers(source):
    """HF Daily Papers. 항목: {"paper": {"id", "title", "upvotes"}, ...}"""
    limit = int(source.get("limit", 10))
    docs = http_get_json("https://huggingface.co/api/daily_papers")
    out = []
    for d in docs:
        paper = d.get("paper") or {}
        pid, title = paper.get("id"), paper.get("title") or d.get("title")
        if not (pid and title):
            continue
        up = paper.get("upvotes")
        label = f"{title.strip()} (↑{up})" if isinstance(up, int) else title.strip()
        abstract = (paper.get("summary") or d.get("summary") or "").strip()
        out.append((
            f"paper:{pid}", label, f"https://huggingface.co/papers/{pid}",
            abstract[:SUMMARY_LIMIT],
        ))
    return out[:limit]


def parse_hf_models(source):
    """
    HF 인기 모델. pipeline_tag 로 이미지/영상 생성만 걸러낸다
    (필터 없으면 LLM 이 상위를 전부 차지해 디자인 트렌드가 묻힌다).
    """
    limit = int(source.get("limit", 5))
    params = {"sort": "likes7d", "direction": "-1", "limit": str(limit)}
    tag = source.get("pipeline_tag")
    if tag:
        params["pipeline_tag"] = tag
    url = "https://huggingface.co/api/models?" + urllib.parse.urlencode(params)
    out = []
    for m in http_get_json(url):
        mid = m.get("id") or m.get("modelId")
        if not mid:
            continue
        likes = m.get("likes")
        label = f"{mid} (♥{likes})" if isinstance(likes, int) else mid
        tags = [t for t in (m.get("tags") or []) if not t.startswith(("license:", "region:"))]
        summary = (f"pipeline={m.get('pipeline_tag') or '?'} / "
                   f"downloads={m.get('downloads')} / tags: {', '.join(tags[:12])}")
        # id 에 likes 를 섞지 않는다 — 좋아요가 늘 때마다 재발송되면 곤란하다.
        out.append((f"model:{mid}", label, f"https://huggingface.co/{mid}", summary))
    return out


def parse_github_search(source):
    """
    GitHub 저장소 검색. 최근 N일 내 푸시된 것 중 스타순.
    GITHUB_TOKEN 이 있으면 rate limit 이 60/h -> 5000/h 로 오른다(Actions 권장).
    """
    limit = int(source.get("limit", 5))
    days = int(source.get("days", 30))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    query = f"{source.get('query', 'comfyui')} pushed:>{since}"
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({
        "q": query, "sort": "stars", "order": "desc", "per_page": str(limit),
    })
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    doc = http_get_json(url, extra_headers=headers)
    out = []
    for repo in doc.get("items", []):
        full = repo.get("full_name")
        if not full:
            continue
        stars = repo.get("stargazers_count")
        desc = (repo.get("description") or "").strip()
        label = f"{full} (★{stars})" if isinstance(stars, int) else full
        if desc:
            label += f" — {desc[:80]}"
        summary = (f"★{stars} / 언어={repo.get('language') or '?'} / "
                   f"최근 푸시={(repo.get('pushed_at') or '')[:10]}\n{desc}")
        out.append((
            f"repo:{full}", label,
            repo.get("html_url") or f"https://github.com/{full}",
            summary[:SUMMARY_LIMIT],
        ))
    return out


# ---------------------------------------------------------------- Telegram

def send_telegram(bot_token: str, chat_id: str, text: str, parse_mode: str = "HTML") -> None:
    """parse_mode 를 빈 문자열로 주면 서식 없이 보낸다(HTML 파싱 실패 시 폴백용)."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    fields = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true",
    }
    if parse_mode:
        fields["parse_mode"] = parse_mode
    payload = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read())
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API error: {body}")


def chunk_blocks(blocks):
    """블록 목록 -> 텔레그램 길이 제한에 맞춘 메시지 목록."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) + 1 > TELEGRAM_MSG_LIMIT:
            messages.append(current)
            current = block
        else:
            current = (current + "\n" + block) if current else block
    if current:
        messages.append(current)
    return messages


def build_messages(new_by_category, categories):
    """
    카테고리별 새 항목 -> 텔레그램 메시지 목록.
    카테고리마다 메시지를 나눠 보낸다(한 덩어리로 뭉치면 읽히지 않는다).
    """
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    messages = []
    for cat in categories:
        by_source = new_by_category.get(cat["key"]) or {}
        blocks = []
        for source_name, entries in by_source.items():
            if not entries:
                continue
            lines = [f"\n<b>[{html.escape(source_name)}]</b>"]
            for _id, title, link, _summary in entries:
                safe_title = html.escape(title)
                safe_link = html.escape(link, quote=True)
                lines.append(f"• <a href=\"{safe_link}\">{safe_title}</a>")
            blocks.append("\n".join(lines))
        if not blocks:
            continue
        header = f"<b>{html.escape(cat['label'])}</b> — {now}\n"
        messages.extend(chunk_blocks([header] + blocks))
    return messages


# --------------------------------------------------------------------- main

def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def main() -> int:
    # 모드:
    #   (기본) --collect : 수집해서 state.json 의 pending 큐에 쌓기만 한다.
    #                      발송은 digest.py 가 하루 한 번 담당한다.
    #   --send            : 수집 즉시 카테고리별로 텔레그램 발송(요약 없는 원본 형태).
    #   --dry-run         : 발송/저장 없이 수집 결과만 출력.
    dry_run = "--dry-run" in sys.argv
    send_now = "--send" in sys.argv
    # config.json 이 없으면 config.example.json 으로 폴백한다(CI 실행 경로).
    # 자격증명은 환경변수가 파일값보다 우선한다.
    config_path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    if not config_path.exists():
        log("config.json 없음. config.example.json 을 복사해 config.json 을 만들고 "
            "bot_token / chat_id 를 채우세요.")
        return 1

    config = load_json(config_path, {})
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or config.get("bot_token", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or config.get("chat_id", "")
    if send_now and (not bot_token or "REPLACE" in bot_token or not chat_id):
        log("bot_token / chat_id 없음. config.json 을 채우거나 "
            "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 환경변수를 설정하세요.")
        return 1

    default_max = int(config.get("max_items_per_source", 8))
    categories = config.get("categories") or [{"key": "all", "label": "AI News"}]
    known_cats = {c["key"] for c in categories}
    state = load_json(STATE_PATH, {"seen": {}})
    seen = state.setdefault("seen", {})
    pending = state.setdefault("pending", [])
    pending_links = {p.get("link") for p in pending}

    new_by_category = {c["key"]: {} for c in categories}
    # 소스 이름 -> 타입. 본문 보강에서 합성 요약 소스를 걸러내는 데 쓴다.
    source_types = {s.get("name", "unknown"): s.get("type", "rss")
                    for s in config.get("sources", [])}
    for idx, source in enumerate(config.get("sources", [])):
        if not source.get("enabled", True):
            continue
        if idx:
            time.sleep(SOURCE_DELAY_SEC)
        name = source.get("name", "unknown")
        stype = source.get("type", "rss")
        cat = source.get("category") or categories[0]["key"]
        if cat not in known_cats:  # 오타로 소스가 조용히 사라지는 것을 막는다
            log(f"[{name}] 알 수 없는 category '{cat}' -> '{categories[0]['key']}' 로 처리")
            cat = categories[0]["key"]
        try:
            if stype == "huggingnews":
                fetched = parse_huggingnews()
            elif stype == "hf_papers":
                fetched = parse_hf_papers(source)
            elif stype == "hf_models":
                fetched = parse_hf_models(source)
            elif stype == "github_search":
                fetched = parse_github_search(source)
            else:
                fetched = parse_feed(http_get(source["url"]))
        except Exception as e:  # 소스 하나 실패해도 나머지는 발송
            log(f"[{name}] 수집 실패: {e}")
            continue

        max_items = int(source.get("max_items", default_max))
        source_seen = set(seen.get(name, []))
        fresh = [item for item in fetched if item[0] not in source_seen]
        new_by_category[cat][name] = fresh[:max_items]  # 첫 실행 폭주 방지 캡

        # 이번에 본 항목 전부 seen 처리 (보내지 않은 초과분 포함 — 재발송 방지)
        merged = [item[0] for item in fetched] + list(seen.get(name, []))
        deduped = list(dict.fromkeys(merged))
        seen[name] = deduped[:MAX_SEEN_PER_SOURCE]
        log(f"[{name}/{cat}] 전체 {len(fetched)}건 / 신규 {len(fresh)}건 "
            f"/ 발송 {len(new_by_category[cat][name])}건")

    # ---- 수집 결과를 pending 큐로 (기본 동작) --------------------------------
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    added = 0
    to_enrich = []
    for cat in categories:
        for source_name, entries in (new_by_category.get(cat["key"]) or {}).items():
            for _id, title, link, summary in entries:
                if link in pending_links:  # 같은 링크가 두 소스에 걸치는 경우
                    continue
                pending_links.add(link)
                item = {
                    "source": source_name,
                    "category": cat["key"],
                    "title": title,
                    "link": link,
                    # 피드가 실어 보낸 본문. WebFetch 가 막히는 사이트라도
                    # 브리핑에서 내용을 확인할 수 있게 하는 안전장치다.
                    "summary": summary,
                    "collected_at": now_iso,
                }
                pending.append(item)
                if source_types.get(source_name, "rss") not in ENRICH_SKIP_TYPES:
                    to_enrich.append(item)
                added += 1

    # 발송이 며칠 밀려도 state.json 이 무한정 커지지 않도록 최신 것부터 남긴다.
    if len(pending) > MAX_PENDING:
        dropped = len(pending) - MAX_PENDING
        log(f"pending {dropped}건 초과 — 오래된 것부터 버림")
        del pending[:dropped]

    # 브리핑을 쓰는 routine 은 GitHub 밖으로 못 나간다. 원문 읽기는 여기서 끝내 둔다.
    # 트림 뒤에 돌린다 — 곧 버려질 항목을 보강하는 건 낭비다.
    kept = {id(p) for p in pending}
    enrich_entries([e for e in to_enrich if id(e) in kept])

    if dry_run:
        messages = build_messages(new_by_category, categories)
        log(f"[dry-run] 신규 {added}건 / 메시지 {len(messages)}개 — 발송/state 갱신 생략")
        for msg in messages:
            print("-" * 60)
            print(msg[:1200])
        return 0

    if send_now:
        messages = build_messages(new_by_category, categories)
        if messages:
            for msg in messages:
                send_telegram(bot_token, chat_id, msg)
            log(f"텔레그램 발송 완료 ({len(messages)}개 메시지).")
        else:
            log("새 항목 없음. 발송 생략.")

    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"수집 완료 — 신규 {added}건 / pending 누적 {len(pending)}건")

    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
