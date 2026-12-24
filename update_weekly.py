import datetime
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

OUTPUT_FILE = "weekly_data.json"
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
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
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def fetch_source_from_url(url: str) -> tuple[str, str, str]:
    body = http_get_text(url)
    title = url
    m = re.search(r"<title[^>]*>(.*?)</title>", body, flags=re.I | re.S)
    if m:
        title = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
    return title, url, strip_html(body)[:18000]


def score_weekly_post(title: str, body: str, stickied: bool = False) -> int:
    lower_title = title.lower()
    lower_body = body.lower()
    score = 4 if stickied else 0
    if "weekly" in lower_title and "update" in lower_title:
        score += 5
    if any(k in lower_title for k in ("weekly update", "bonuses", "discounts", "gun van", "podium")):
        score += 3
    if len(body) > 250:
        score += 3
    if any(k in lower_body for k in ("gun van", "podium", "discounts", "bonus")):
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
            if score >= 5 and len(selftext) > 150:
                permalink = post.get("permalink", "")
                post_url = f"https://www.reddit.com{permalink}" if permalink else endpoint
                created = float(post.get("created_utc", 0) or 0)
                candidates.append((score, created, title, post_url, selftext))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, title, post_url, selftext = candidates[0]
        return title, post_url, selftext[:18000]

    rss_url = "https://www.reddit.com/r/gtaonline/.rss?limit=20"
    try:
        xml = http_get_text(rss_url, accept="application/atom+xml, application/xml, text/xml")
        entries = re.findall(r"<entry>([\s\S]*?)</entry>", xml, flags=re.I)
        for entry in entries:
            tm = re.search(r"<title[^>]*>([\s\S]*?)</title>", entry, flags=re.I)
            lm = re.search(r'<link[^>]*href="([^"]+)"', entry, flags=re.I)
            cm = re.search(r"<content[^>]*>([\s\S]*?)</content>", entry, flags=re.I)
            title = html.unescape(tm.group(1)).strip() if tm else ""
            link = html.unescape(lm.group(1)).strip() if lm else rss_url
            body = strip_html(html.unescape(cm.group(1))) if cm else ""
            score = score_weekly_post(title, body, False)
            if score >= 5 and len(body) > 150:
                candidates.append((score, 0.0, title, link, body))
    except Exception as exc:
        errors.append(f"Reddit RSS: {exc}")

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, _, title, post_url, body = candidates[0]
        return title, post_url, body[:18000]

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
        errors.append("Rockstar RSS: <item> 항목 없음")
        return None

    for item in items:
        tm = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item, flags=re.I | re.S)
        lm = re.search(r"<link>(.*?)</link>", item, flags=re.I | re.S)
        dm = re.search(r"<description>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?</description>", item, flags=re.I)
        title = html.unescape(tm.group(1)).strip() if tm else ""
        link = html.unescape(lm.group(1)).strip() if lm else ""
        desc = strip_html(dm.group(1)) if dm else ""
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

    errors.append("Rockstar RSS: 최근 GTA 온라인 주간 업데이트 항목 없음")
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
            obj, _ = decoder.raw_decode(cleaned[m.start():])
            if isinstance(obj, dict) and (
                "bonusPayouts" in obj or "vehicles" in obj or "weekTitle" in obj
            ):
                return obj
        except Exception:
            continue

    raise RuntimeError(f"JSON 파싱 실패 (응답 앞부분): {cleaned[:400]}")


def call_gemini_request(api_key: str, payload: dict) -> dict:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(DEFAULT_MODEL)}:generateContent?key={urllib.parse.quote(api_key)}"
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
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {err_body[:800]}") from exc


def parse_with_source(api_key: str, source_name: str, source_title: str, source_text: str) -> dict:
    prompt = f"""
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
4. otherDiscounts: 부동산·차량·무기 밴을 제외한 기타 할인만 포함(예: HSW 업그레이드, 의상, 개조 등).
5. gunVan: 무기 밴 품목만 최대 6개까지만 포함.
6. weeklyChallenge: 주간 도전 목표 1건(title, description, reward).

반드시 아래 JSON 스키마만 출력하세요:
{SCHEMA_TEXT}

출처: {source_name}
원문 제목: {source_title}
원문 내용:
{source_text}
""".strip()

    result = call_gemini_request(
        api_key,
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        },
    )
    candidates = result.get("candidates", [])
    if not candidates:
        raise RuntimeError(f"Gemini 응답에 candidates가 없습니다: {str(result)[:500]}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    return extract_json_object(text)


def parse_with_gemini_search(api_key: str) -> tuple[dict, str, str]:
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    prompt = f"""
오늘 날짜는 {today_str} 입니다.
웹 검색으로 현재 진행 중인 최신 GTA 5 온라인(GTA Online) 주간 업데이트(bonuses, podium vehicle, prize ride, vehicle discounts, property discounts, other discounts, gun van, weekly challenge)를 찾아 한국어 대시보드용 JSON으로 정리하세요.
실제 검색 결과에 확인된 내용만 적고, 모르는 가격·할인율은 0으로 비워두세요. 추측하지 마세요.

분류 규칙:
1. bonusPayouts: 배수 보상(2X, 3X, 4X 등).
2. vehicles: 할인 차량, 포디움 차량, 수상 차량, 시승/전시장 차량 등 모든 차량(searchName은 영문 차명).
3. propertyDiscounts: 부동산/사업장/차고/리노베이션 할인만 포함.
4. otherDiscounts: 부동산·차량·무기 밴 제외 기타 할인만 포함(HSW 업그레이드 등).
5. gunVan: 무기 밴 품목만 최대 6개까지만 포함.
6. weeklyChallenge: 주간 도전 목표 1건(title, description, reward).

설명 문장 없이 반드시 아래 JSON 객체 하나만 출력하세요:
{SCHEMA_TEXT}
""".strip()

    result = call_gemini_request(
        api_key,
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.1},
        },
    )
    candidates = result.get("candidates", [])
    if not candidates:
        raise RuntimeError(f"Gemini 검색 응답에 candidates가 없습니다: {str(result)[:500]}")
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

    return extract_json_object(text), source_name, source_url


def to_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(round(value)))
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits) if digits else 0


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
                thumb = page.get("thumbnail", {}).get("source", "")
                if thumb and thumb.startswith("https://") and thumb not in urls:
                    urls.append(thumb)
        except Exception:
            continue

    if not urls:
        try:
            qs = urllib.parse.urlencode(
                {"action": "query", "list": "search", "srsearch": clean, "format": "json", "srlimit": "2"}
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
                    thumb = page.get("thumbnail", {}).get("source", "")
                    if thumb and thumb.startswith("https://") and thumb not in urls:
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

    if source_text:
        print(f"[info] Source: {source_name} | {source_title}")
        parsed = parse_with_source(api_key, source_name or "직접 수집", source_title or "", source_text)
    else:
        print("[warn] 직접 수집 실패 -> Gemini 웹 검색 모드로 전환합니다.", file=sys.stderr)
        for err in errors:
            print(f"[warn] {err}", file=sys.stderr)
        try:
            parsed, source_name, source_url = parse_with_gemini_search(api_key)
        except Exception as exc:
            detail = " | ".join(errors) if errors else "수집 내역 없음"
            raise RuntimeError(f"직접 수집 실패({detail}) / Gemini 웹 검색 실패({exc})") from exc

    normalized = normalize_data(parsed, source_name or "업데이트", source_url or "")
    total_items = (
        len(normalized["bonusPayouts"])
        + len(normalized["vehicles"])
        + len(normalized["propertyDiscounts"])
        + len(normalized["otherDiscounts"])
        + len(normalized["gunVan"])
    )
    if total_items == 0:
        raise RuntimeError("추출된 업데이트 항목이 없어 기존 weekly_data.json을 유지합니다.")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)

    print(
        f"[ok] Saved {OUTPUT_FILE} "
        f"(source={normalized['source']}, "
        f"bonus={len(normalized['bonusPayouts'])}, "
        f"vehicles={len(normalized['vehicles'])}, "
        f"property={len(normalized['propertyDiscounts'])}, "
        f"other={len(normalized['otherDiscounts'])}, "
        f"gunVan={len(normalized['gunVan'])})"
    )


if __name__ == "__main__":
    main()
