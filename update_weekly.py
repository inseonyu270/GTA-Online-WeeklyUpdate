import datetime
import email.utils
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

OUTPUT_FILE = "weekly_data.json"
DEFAULT_MODEL = (
    os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    or "gemini-3.5-flash-lite"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SCHEMA_TEXT = """{
  "weekTitle": "간결한 한국어 제목",
  "period": "기간 (예: 2026년 12월 24일 ~ 12월 30일, 원문 기준)",
  "bonusPayouts": [
    { "title": "", "multiplier": "2X", "note": "GTA$ 및 RP" }
  ],
  "vehicles": [
    {
      "name": "",
      "searchName": "",
      "brand": "",
      "category": "",
      "tag": "할인|포디움|수상 차량|시승|무료",
      "discountPercent": 0,
      "originalPrice": 0,
      "salePrice": 0,
      "note": "",
      "link": ""
    }
  ],
  "propertyDiscounts": [
    { "name": "", "discountPercent": 0, "note": "" }
  ],
  "otherDiscounts": [
    { "name": "", "discountPercent": 0, "note": "" }
  ],
  "gunVan": [
    { "name": "", "discountPercent": 0, "note": "" }
  ],
  "weeklyChallenge": {
    "title": "",
    "description": "",
    "reward": ""
  }
}"""


class GeminiApiError(RuntimeError):
    def __init__(self, code: int, body: str):
        self.code = code
        self.body = body
        super().__init__(f"HTTP {code}: {body[:400]}")


def http_get_text(url: str, timeout: int = 20, accept: str = "*/*") -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def strip_html(raw: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>", " ", raw, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<noscript[\s\S]*?</noscript>", " ", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def is_challenge_page(text: str) -> bool:
    sample = text[:3000].lower()
    markers = (
        "just a moment",
        "checking your browser",
        "cf-browser-verification",
        "enable javascript and cookies",
        "attention required! | cloudflare",
    )
    return any(m in sample for m in markers)


def extract_tag_text(block: str, tag: str) -> str:
    m = re.search(
        rf"<{tag}(?:\s+[^>]*)?>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?</{tag}>",
        block,
        flags=re.I,
    )
    if not m:
        return ""
    return html.unescape(m.group(1).strip()).strip()


def parse_pub_date(date_str: str) -> float:
    if not date_str:
        return 0.0
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def unwrap_bing_url(link: str) -> str:
    try:
        parsed = urllib.parse.urlparse(link)
        if "bing.com" in parsed.netloc.lower():
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("url"):
                return qs["url"][0]
    except Exception:
        pass
    return link


def fetch_source_from_url(url: str) -> tuple[str, str, str]:
    raw = http_get_text(url, timeout=18)
    title = url
    tm = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw, flags=re.I)
    if tm:
        title = html.unescape(re.sub(r"<[^>]+>", "", tm.group(1))).strip()

    if is_challenge_page(raw):
        raise RuntimeError("봇 차단 페이지 응답")

    article_blocks = re.findall(r"<article\b[^>]*>([\s\S]*?)</article>", raw, flags=re.I)
    if article_blocks:
        best = max((strip_html(b) for b in article_blocks), key=len, default="")
        if len(best) >= 500:
            return title, url, best[:16000]

    main_m = re.search(r"<main\b[^>]*>([\s\S]*?)</main>", raw, flags=re.I)
    if main_m:
        best = strip_html(main_m.group(1))
        if len(best) >= 500:
            return title, url, best[:16000]

    return title, url, strip_html(raw)[:16000]


def score_weekly_post(title: str, body: str, stickied: bool = False) -> int:
    lower_title = title.lower()
    lower_body = body.lower()
    score = 4 if stickied else 0
    if "gta" in lower_title or "gta online" in lower_body or "gta 5" in lower_body:
        score += 2
    if "weekly" in lower_title and "update" in lower_title:
        score += 5
    if any(
        k in lower_title
        for k in ("weekly update", "bonuses", "discounts", "gun van", "podium", "prize ride")
    ):
        score += 3
    if len(body) > 250:
        score += 2
    if any(
        k in lower_body
        for k in ("gun van", "podium", "discounts", "bonus", "prize ride", "gta$", "2x", "3x", "4x")
    ):
        score += 3
    return score


def fetch_reddit_weekly_post(errors: list[str]) -> tuple[str, str, str] | None:
    json_endpoints = [
        "https://www.reddit.com/r/gtaonline/hot.json?limit=20",
        "https://old.reddit.com/r/gtaonline/hot.json?limit=20",
    ]
    candidates = []

    for endpoint in json_endpoints:
        try:
            data = json.loads(http_get_text(endpoint, accept="application/json"))
        except Exception as exc:
            errors.append(f"Reddit JSON ({endpoint}): {exc}")
            continue

        for child in data.get("data", {}).get("children", []):
            post = child.get("data", {})
            title = str(post.get("title", ""))
            selftext = str(post.get("selftext", ""))
            score = score_weekly_post(title, selftext, bool(post.get("stickied")))
            if score >= 6 and len(selftext) > 150:
                permalink = post.get("permalink", "")
                post_url = f"https://www.reddit.com{permalink}" if permalink else endpoint
                created = float(post.get("created_utc", 0) or 0)
                candidates.append((score, created, title, post_url, selftext))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, title, post_url, selftext = candidates[0]
        return title, post_url, selftext[:18000]

    for rss_url in (
        "https://www.reddit.com/r/gtaonline/hot/.rss?limit=20",
        "https://www.reddit.com/r/gtaonline/.rss?limit=20",
    ):
        try:
            xml = http_get_text(rss_url, accept="application/atom+xml, application/xml, text/xml")
            entries = re.findall(r"<entry>([\s\S]*?)</entry>", xml, flags=re.I)
            for entry in entries:
                title = strip_html(extract_tag_text(entry, "title"))
                lm = re.search(r'<link[^>]*href="([^"]+)"', entry, flags=re.I)
                link = html.unescape(lm.group(1)).strip() if lm else rss_url
                body = strip_html(extract_tag_text(entry, "content"))
                score = score_weekly_post(title, body, False)
                if score >= 6 and len(body) > 150:
                    candidates.append((score, 0.0, title, link, body))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                _, _, title, post_url, body = candidates[0]
                return title, post_url, body[:18000]
        except Exception as exc:
            errors.append(f"Reddit RSS ({rss_url}): {exc}")

    return None


def fetch_rockstar_newswire_rss(errors: list[str]) -> tuple[str, str, str] | None:
    rss_url = "https://www.rockstargames.com/newswire.rss"
    try:
        xml = http_get_text(rss_url, accept="application/rss+xml, application/xml, text/xml")
    except Exception as exc:
        errors.append(f"Rockstar RSS: {exc}")
        return None

    items = re.findall(r"<item>([\s\S]*?)</item>", xml, flags=re.I)
    if not items:
        errors.append("Rockstar RSS: 항목 없음")
        return None

    for item in items:
        title = strip_html(extract_tag_text(item, "title"))
        link = extract_tag_text(item, "link")
        desc = strip_html(extract_tag_text(item, "description"))
        blob = f"{title} {desc}".lower()
        if "gta online" in blob and any(
            w in blob for w in ("bonus", "discount", "double", "triple", "gta$", "vehicle", "hsw")
        ):
            full_text = f"{title}\n\n{desc}"
            if link.startswith("http"):
                try:
                    _, _, page_text = fetch_source_from_url(link)
                    if len(page_text) > len(full_text):
                        full_text = f"{title}\n\n{page_text}"
                except Exception:
                    pass
            return title, link or rss_url, full_text[:18000]

    errors.append("Rockstar RSS: 최근 GTA 온라인 항목 없음")
    return None


def fetch_news_rss_sources(errors: list[str]) -> tuple[str, str, str, str] | None:
    feeds = [
        (
            "Bing 뉴스",
            "https://www.bing.com/news/search?q=GTA+Online+weekly+update+bonuses+discounts&format=rss",
        ),
        (
            "Google 뉴스",
            "https://news.google.com/rss/search?q=GTA+Online+weekly+update+bonuses+discounts+when:14d&hl=en-US&gl=US&ceid=US:en",
        ),
    ]
    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    entries = []
    seen_urls: set[str] = set()

    for feed_name, feed_url in feeds:
        try:
            xml = http_get_text(
                feed_url,
                timeout=20,
                accept="application/rss+xml, application/xml, text/xml, */*",
            )
        except Exception as exc:
            errors.append(f"{feed_name} RSS: {exc}")
            continue

        items = re.findall(r"<item>([\s\S]*?)</item>", xml, flags=re.I)
        if not items:
            errors.append(f"{feed_name} RSS: 항목 없음")
            continue

        for item in items:
            title = strip_html(extract_tag_text(item, "title"))
            raw_link = extract_tag_text(item, "link")
            link = unwrap_bing_url(raw_link)
            desc = strip_html(extract_tag_text(item, "description"))
            pub_str = extract_tag_text(item, "pubDate")
            pub_ts = parse_pub_date(pub_str)
            if pub_ts > 0 and (now_ts - pub_ts) > 14 * 86400:
                continue

            blob = f"{title} {desc}".lower()
            if "gta" not in blob:
                continue
            if not any(
                k in blob
                for k in (
                    "weekly",
                    "bonus",
                    "discount",
                    "gun van",
                    "podium",
                    "prize ride",
                    "2x",
                    "3x",
                    "4x",
                )
            ):
                continue

            dedup_key = link.lower().split("?")[0] if link else title.lower()
            if dedup_key in seen_urls:
                continue
            seen_urls.add(dedup_key)

            score = score_weekly_post(title, desc, False)
            fresh = 1 if (pub_ts > 0 and (now_ts - pub_ts) <= 10 * 86400) else 0
            entries.append((fresh, score, pub_ts, feed_name, title, link, desc, pub_str))

    if not entries:
        return None

    entries.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

    fetched_articles = []
    for _, _, _, feed_name, title, link, desc, pub_str in entries[:6]:
        if not link.startswith("http") or "news.google.com/rss/articles" in link:
            continue
        try:
            page_title, page_url, page_text = fetch_source_from_url(link)
            low = page_text.lower()
            keyword_hits = sum(
                1
                for k in (
                    "discount",
                    "bonus",
                    "gun van",
                    "podium",
                    "prize ride",
                    "gta$",
                    "2x",
                    "3x",
                    "4x",
                )
                if k in low
            )
            if len(page_text) >= 600 and keyword_hits >= 2:
                fetched_articles.append(
                    (keyword_hits, feed_name, page_title or title, page_url, pub_str, page_text[:8500])
                )
            if len(fetched_articles) >= 2:
                break
        except Exception as exc:
            errors.append(f"기사 접속 실패 ({link[:50]}): {exc}")
            continue

    if fetched_articles:
        fetched_articles.sort(key=lambda x: x[0], reverse=True)
        lead = fetched_articles[0]
        parts = []
        for idx, (_, fn, t, u, pub_str, txt) in enumerate(fetched_articles, start=1):
            parts.append(f"--- 기사 {idx} ({fn}, {pub_str}) ---\n제목: {t}\n링크: {u}\n{txt}")
        return lead[1], lead[2], lead[3], "\n\n".join(parts)[:18000]

    # 개별 기사 본문 접속이 모두 막혔을 때 RSS 제목·요약 조합 사용
    snippets = []
    for _, _, _, feed_name, title, link, desc, pub_str in entries[:8]:
        snippets.append(f"- [{feed_name} | {pub_str}] {title}\n  {desc}\n  {link}")
    combined = "\n".join(snippets)
    if len(combined) >= 250:
        lead = entries[0]
        return f"{lead[3]} RSS 요약", lead[4], lead[5], combined[:18000]

    return None


def collect_weekly_source(errors: list[str]) -> tuple[str | None, str | None, str | None, str | None]:
    manual_url = os.environ.get("SOURCE_URL", "").strip()
    if manual_url:
        title, url, text = fetch_source_from_url(manual_url)
        return "직접 지정 링크", title, url, text

    reddit = fetch_reddit_weekly_post(errors)
    if reddit:
        return "Reddit r/gtaonline", *reddit

    rockstar = fetch_rockstar_newswire_rss(errors)
    if rockstar:
        return "Rockstar Newswire", *rockstar

    news = fetch_news_rss_sources(errors)
    if news:
        return news

    return None, None, None, None


def extract_json_object(text: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", cleaned):
        try:
            obj, _ = decoder.raw_decode(cleaned[m.start() :])
            if isinstance(obj, dict) and (
                "bonusPayouts" in obj or "vehicles" in obj or "weekTitle" in obj
            ):
                return obj
        except Exception:
            continue

    raise RuntimeError(f"JSON 파싱 실패 (응답 앞부분): {cleaned[:400]}")


def list_available_models(api_key: str) -> list[str]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={urllib.parse.quote(api_key)}"
    raw = http_get_text(url, timeout=20, accept="application/json")
    data = json.loads(raw)
    skip_words = (
        "embedding",
        "imagen",
        "veo",
        "tts",
        "audio",
        "live",
        "aqa",
        "learnlm",
        "robotics",
        "computer-use",
        "banana",
        "lyria",
        "research",
        "tuning",
        "vision",
        "gemma",
        "image",
    )
    models = []
    for m in data.get("models") or []:
        if not isinstance(m, dict):
            continue
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = str(m.get("name", "")).strip()
        if name.startswith("models/"):
            name = name[len("models/") :]
        low = name.lower()
        if not low.startswith("gemini-"):
            continue
        if any(w in low for w in skip_words):
            continue
        if low.endswith("-exp"):
            continue
        models.append(name)
    return models


def build_model_candidates(api_key: str) -> list[str]:
    try:
        discovered = list_available_models(api_key)
        print(f"[info] 사용 가능 모델 {len(discovered)}개: {', '.join(discovered[:15])}")
    except Exception as exc:
        print(f"[warn] 모델 목록 조회 실패: {exc}", file=sys.stderr)
        return [DEFAULT_MODEL]

    if not discovered:
        return [DEFAULT_MODEL]

    def sort_key(name: str):
        low = name.lower()
        tier = 0 if "flash-lite" in low else (1 if "flash" in low else 2)
        ver_m = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
        major = int(ver_m.group(1)) if ver_m else 0
        minor = int(ver_m.group(2) or 0) if ver_m else 0
        is_preview = 1 if ("preview" in low or "latest" in low) else 0
        return (tier, -major, -minor, is_preview, low)

    ordered = sorted(dict.fromkeys(discovered), key=sort_key)
    candidates = []
    if os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL in ordered:
        candidates.append(DEFAULT_MODEL)
    for name in ordered:
        if name not in candidates:
            candidates.append(name)
    return candidates[:8]


def call_gemini_request(api_key: str, model: str, payload: dict) -> dict:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=75) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise GeminiApiError(exc.code, err_body) from exc


def shorten_error_body(body: str) -> str:
    try:
        obj = json.loads(body)
        msg = obj.get("error", {}).get("message", "")
        if msg:
            return str(msg).replace("\n", " ")[:180]
    except Exception:
        pass
    return re.sub(r"\s+", " ", body)[:180]


def parse_with_source_fallback(
    api_key: str,
    models: list[str],
    source_name: str,
    source_title: str,
    source_text: str,
) -> tuple[dict, str]:
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    prompt = f"""
오늘 날짜는 {today_str} 입니다.
당신은 GTA 5 온라인 주간 업데이트 데이터를 한국어 대시보드용 JSON으로 정리하는 파서입니다.
아래 원문에 실제로 적힌 내용만 정확히 추출하고, 원문에 없는 가격·할인율·아이템은 추측하지 마세요.

분류 규칙:
1. bonusPayouts: 배수 보상(2X, 3X, 4X 등). 간단하고 짧게 정리.
2. vehicles: 할인 차량, 포디움 차량, 수상 차량, 전시장/시승 차량 등 모든 차량.
   - originalPrice, salePrice는 숫자(USD 정수)만 입력. 모르면 0.
   - discountPercent는 0~100 정수(무료/포디움이면 100 또는 할인율, 모르면 0).
   - searchName: GTA 위키 이미지 검색용 정확한 영문 차명(예: "Pfister Growler").
   - name: 차량 이름(영문 차명 유지 권장, 필요시 괄호 한글 병기).
3. propertyDiscounts: 부동산/건물/사업장/차고/리노베이션 할인만 포함.
4. otherDiscounts: 부동산·차량·무기 밴을 제외한 기타 할인만 포함(예: HSW 업그레이드, 의상, 개조 등). 제조사+모델명 형태의 차량 이름은 가격 정보가 없어도 반드시 vehicles에 넣고 otherDiscounts에 넣지 마세요.
- period는 기사 발행일이 아니라 원문 본문에 적힌 실제 이벤트 기간 기준으로 작성하세요.
5. gunVan: 무기 밴 품목만 최대 6개까지만 포함.
6. weeklyChallenge: 주간 도전 목표 1건(title, description, reward).

설명 없이 반드시 아래 JSON 스키마만 출력하세요:
{SCHEMA_TEXT}

출처: {source_name}
원문 제목: {source_title}
원문 내용:
{source_text}
""".strip()

    failures = []
    for model in models:
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        try:
            try:
                result = call_gemini_request(api_key, model, payload)
            except GeminiApiError as exc:
                low_body = exc.body.lower()
                if exc.code == 400 and ("responsemimetype" in low_body or "json" in low_body):
                    plain_payload = {
                        "contents": payload["contents"],
                        "generationConfig": {"temperature": 0.1},
                    }
                    result = call_gemini_request(api_key, model, plain_payload)
                else:
                    raise

            candidates = result.get("candidates", [])
            if not candidates:
                failures.append(f"{model}: candidates 없음")
                continue
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
            return extract_json_object(text), model
        except GeminiApiError as exc:
            short = shorten_error_body(exc.body)
            print(f"[warn] {model} 실패 (HTTP {exc.code}): {short}", file=sys.stderr)
            failures.append(f"{model}=HTTP {exc.code}({short[:80]})")
            if exc.code in (401, 403):
                raise RuntimeError(f"API 키 인증 오류 ({model} HTTP {exc.code}): {short}") from exc
        except Exception as exc:
            print(f"[warn] {model} 실패: {exc}", file=sys.stderr)
            failures.append(f"{model}={str(exc)[:80]}")

    raise RuntimeError("모든 모델 호출 실패 -> " + " | ".join(failures))


def parse_with_gemini_search_fallback(
    api_key: str, models: list[str]
) -> tuple[dict, str, str, str]:
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    prompt = f"""
오늘 날짜는 {today_str} 입니다.
웹 검색으로 현재 진행 중인 최신 GTA 5 온라인(GTA Online) 주간 업데이트(bonuses, podium vehicle, prize ride, vehicle discounts, property discounts, other discounts, gun van, weekly challenge)를 찾아 한국어 대시보드용 JSON으로 정리하세요.
실제 검색 결과에 확인된 내용만 적고, 모르는 가격·할인율은 0으로 비워두세요. 추측하지 마세요.

분류 규칙:
1. bonusPayouts: 배수 보상(2X, 3X, 4X 등).
2. vehicles: 할인 차량, 포디움 차량, 수상 차량, 시승/전시장 차량 등 모든 차량(searchName은 영문 차명).
3. propertyDiscounts: 부동산/사업장/차고/리노베이션 할인만 포함.
4. otherDiscounts: 부동산·차량·무기 밴 제외 기타 할인만 포함(HSW 업그레이드 등). 제조사+모델명 형태의 차량 이름은 가격 정보가 없어도 반드시 vehicles에 넣고 otherDiscounts에 넣지 마세요.
- period는 기사 발행일이 아니라 원문 본문에 적힌 실제 이벤트 기간 기준으로 작성하세요.
5. gunVan: 무기 밴 품목만 최대 6개까지만 포함.
6. weeklyChallenge: 주간 도전 목표 1건(title, description, reward).

설명 문장 없이 반드시 아래 JSON 객체 하나만 출력하세요:
{SCHEMA_TEXT}
""".strip()

    failures = []
    for model in models:
        try:
            result = call_gemini_request(
                api_key,
                model,
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "tools": [{"google_search": {}}],
                    "generationConfig": {"temperature": 0.1},
                },
            )
            candidates = result.get("candidates", [])
            if not candidates:
                failures.append(f"{model}: candidates 없음")
                continue
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()

            source_name = "Gemini 웹 검색"
            source_url = "https://www.rockstargames.com/newswire"
            gm = candidates[0].get("groundingMetadata") or {}
            for ch in gm.get("groundingChunks") or []:
                web = ch.get("web") if isinstance(ch, dict) else None
                if isinstance(web, dict) and str(web.get("uri", "")).startswith("http"):
                    source_url = str(web["uri"]).strip()
                    if web.get("title"):
                        source_name = f"웹 검색 · {str(web['title']).strip()[:30]}"
                    break
            return extract_json_object(text), source_name, source_url, model
        except GeminiApiError as exc:
            short = shorten_error_body(exc.body)
            print(f"[warn] 웹 검색 {model} 실패 (HTTP {exc.code}): {short}", file=sys.stderr)
            failures.append(f"{model}=HTTP {exc.code}({short[:80]})")
            if exc.code in (401, 403):
                raise RuntimeError(f"API 키 인증 오류 ({model} HTTP {exc.code}): {short}") from exc
        except Exception as exc:
            failures.append(f"{model}={str(exc)[:80]}")

    raise RuntimeError("Gemini 웹 검색 실패 -> " + " | ".join(failures))


def to_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(round(value)))
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits) if digits else 0


def _is_valid_vehicle_thumb(url: str, title: str = "") -> bool:
    if not url or not url.startswith("https://"):
        return False
    low_url = url.lower().split("/revision/")[0]
    bad_url_markers = ("-logo", "_logo", "logo.", "website", "emblem", "-icon", "_icon")
    if any(m in low_url for m in bad_url_markers):
        return False
    low_title = title.lower()
    bad_title_markers = (
        "legendary motorsport",
        "southern san andreas",
        "warstock",
        "benny's",
        "list of",
        "category:",
    )
    if any(m in low_title for m in bad_title_markers):
        return False
    return True


def lookup_gta_wiki_images(name: str) -> list[str]:
    clean = re.sub(r"\(.*?\)", "", str(name or "")).strip()
    if len(clean) < 2:
        return []

    urls: list[str] = []
    search_candidates = [clean]
    if " " in clean:
        search_candidates.append(clean.split(" ", 1)[1])

    for title in search_candidates:
        try:
            qs = urllib.parse.urlencode(
                {
                    "action": "query",
                    "prop": "pageimages",
                    "format": "json",
                    "piprop": "thumbnail",
                    "pithumbsize": "800",
                    "redirects": "1",
                    "titles": title,
                }
            )
            data = json.loads(http_get_text(f"https://gta.fandom.com/api.php?{qs}", timeout=10))
            for page in data.get("query", {}).get("pages", {}).values():
                page_title = str(page.get("title", ""))
                thumb = page.get("thumbnail", {}).get("source", "")
                if _is_valid_vehicle_thumb(thumb, page_title) and thumb not in urls:
                    urls.append(thumb)
            if urls:
                break
        except Exception:
            continue

    if not urls:
        try:
            qs = urllib.parse.urlencode(
                {"action": "query", "list": "search", "srsearch": clean, "format": "json", "srlimit": "3"}
            )
            sdata = json.loads(http_get_text(f"https://gta.fandom.com/api.php?{qs}", timeout=10))
            hits = [h.get("title", "") for h in sdata.get("query", {}).get("search", []) if h.get("title")]
            if hits:
                pqs = urllib.parse.urlencode(
                    {
                        "action": "query",
                        "prop": "pageimages",
                        "format": "json",
                        "piprop": "thumbnail",
                        "pithumbsize": "800",
                        "redirects": "1",
                        "titles": "|".join(hits),
                    }
                )
                pdata = json.loads(http_get_text(f"https://gta.fandom.com/api.php?{pqs}", timeout=10))
                for page in pdata.get("query", {}).get("pages", {}).values():
                    page_title = str(page.get("title", ""))
                    thumb = page.get("thumbnail", {}).get("source", "")
                    if _is_valid_vehicle_thumb(thumb, page_title) and thumb not in urls:
                        urls.append(thumb)
        except Exception:
            pass

    return urls[:3]

def normalize_data(parsed: dict, source_name: str, source_url: str) -> dict:
    bonus_payouts = [
        {
            "title": str(item.get("title", "")).strip(),
            "multiplier": str(item.get("multiplier", "")).strip() or "BONUS",
            "note": str(item.get("note", "")).strip(),
        }
        for item in (parsed.get("bonusPayouts") or [])
        if isinstance(item, dict) and str(item.get("title", "")).strip()
    ]

    vehicles = []
    for item in parsed.get("vehicles") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        orig = to_int(item.get("originalPrice"))
        sale = to_int(item.get("salePrice"))
        disc = min(100, to_int(item.get("discountPercent")))
        tag = str(item.get("tag", "")).strip()

        if orig > 0 and sale == 0 and 0 < disc < 100:
            sale = int(round(orig * (100 - disc) / 100))
        elif orig > 0 and 0 < sale < orig and disc == 0:
            disc = int(round((orig - sale) * 100 / orig))
        if disc == 100 and orig > 0:
            sale = 0
        if not tag:
            tag = "무료" if (disc == 100 or (orig > 0 and sale == 0)) else ("할인" if disc > 0 else "차량")

        imgs = lookup_gta_wiki_images(str(item.get("searchName") or name).strip())
        raw_link = str(item.get("link", "")).strip()
        safe_link = raw_link if raw_link.startswith(("http://", "https://")) else ""

        vehicles.append(
            {
                "name": name,
                "brand": str(item.get("brand", "")).strip(),
                "category": str(item.get("category", "")).strip(),
                "tag": tag,
                "discountPercent": disc,
                "originalPrice": orig,
                "salePrice": sale,
                "image": imgs[0] if imgs else "",
                "fallbacks": imgs[1:] if len(imgs) > 1 else [],
                "note": str(item.get("note", "")).strip(),
                "link": safe_link,
            }
        )

    def clean_discounts(items) -> list[dict]:
        return [
            {
                "name": str(item.get("name", "")).strip(),
                "discountPercent": min(100, to_int(item.get("discountPercent"))),
                "note": str(item.get("note", "")).strip(),
            }
            for item in (items or [])
            if isinstance(item, dict) and str(item.get("name", "")).strip()
        ]

    wc_raw = parsed.get("weeklyChallenge") if isinstance(parsed.get("weeklyChallenge"), dict) else {}
    return {
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekTitle": str(parsed.get("weekTitle", "")).strip() or "GTA 온라인 주간 업데이트",
        "period": str(parsed.get("period", "")).strip(),
        "source": source_name,
        "sourceUrl": source_url,
        "isSample": False,
        "bonusPayouts": bonus_payouts,
        "vehicles": vehicles,
        "propertyDiscounts": clean_discounts(parsed.get("propertyDiscounts")),
        "otherDiscounts": clean_discounts(parsed.get("otherDiscounts")),
        "gunVan": clean_discounts(parsed.get("gunVan"))[:6],
        "weeklyChallenge": {
            "title": str(wc_raw.get("title", "")).strip(),
            "description": str(wc_raw.get("description", "")).strip(),
            "reward": str(wc_raw.get("reward", "")).strip(),
        },
    }


def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 시크릿이 설정되지 않았습니다.")

    errors: list[str] = []
    source_name, source_title, source_url, source_text = collect_weekly_source(errors)
    models = build_model_candidates(api_key)

    if source_text:
        print(f"[info] 수집 성공: {source_name} | {source_title} ({len(source_text)}자)")
        if errors:
            print(f"[info] 건너뛴 경로: {' | '.join(errors[:5])}")
        parsed, used_model = parse_with_source_fallback(
            api_key, models, source_name or "직접 수집", source_title or "", source_text
        )
        print(f"[info] 파싱 성공 모델: {used_model}")
    else:
        print("[warn] 직접 수집 모두 실패 -> Gemini 웹 검색 모드로 전환합니다.", file=sys.stderr)
        try:
            parsed, source_name, source_url, used_model = parse_with_gemini_search_fallback(
                api_key, models
            )
            print(f"[info] 웹 검색 파싱 성공 모델: {used_model}")
        except Exception as exc:
            detail = " | ".join(errors[:6]) if errors else "수집 내역 없음"
            raise RuntimeError(f"직접 수집 실패({detail}) / {exc}") from exc

    normalized = normalize_data(parsed, source_name or "업데이트", source_url or "")
    total_items = (
        len(normalized["bonusPayouts"])
        + len(normalized["vehicles"])
        + len(normalized["propertyDiscounts"])
        + len(normalized["otherDiscounts"])
        + len(normalized["gunVan"])
        + (1 if normalized["weeklyChallenge"]["title"] else 0)
    )
    if total_items == 0:
        raise RuntimeError("추출된 업데이트 항목이 없어 기존 weekly_data.json을 유지합니다.")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)

    print(
        f"[ok] Saved {OUTPUT_FILE} "
        f"(model={used_model}, source={normalized['source']}, "
        f"bonus={len(normalized['bonusPayouts'])}, "
        f"vehicles={len(normalized['vehicles'])}, "
        f"property={len(normalized['propertyDiscounts'])}, "
        f"other={len(normalized['otherDiscounts'])}, "
        f"gunVan={len(normalized['gunVan'])})"
    )


if __name__ == "__main__":
    main()
