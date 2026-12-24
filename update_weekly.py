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
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
USER_AGENT = (
    "Mozilla/5.0 (compatible; GTAWeeklyUpdater/1.0; "
    "+https://github.com/actions)"
)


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


def fetch_reddit_weekly_post() -> tuple[str, str, str] | None:
    endpoints = [
        "https://www.reddit.com/r/gtaonline/hot.json?limit=25",
        "https://www.reddit.com/r/gtaonline/search.json?q=title%3A%22Weekly+Update%22+OR+title%3A%22Bonuses+and+Discounts%22&restrict_sr=1&sort=new&t=month&limit=10",
    ]
    keywords = ("weekly update", "bonuses", "discounts", "gun van", "podium")
    candidates = []

    for endpoint in endpoints:
        try:
            raw = http_get_text(endpoint, accept="application/json")
            data = json.loads(raw)
        except Exception as exc:
            print(f"[warn] Reddit fetch failed ({endpoint}): {exc}", file=sys.stderr)
            continue

        children = data.get("data", {}).get("children", [])
        for child in children:
            post = child.get("data", {})
            title = str(post.get("title", ""))
            selftext = str(post.get("selftext", ""))
            lower_title = title.lower()
            score = 0
            if post.get("stickied"):
                score += 4
            if "weekly" in lower_title and "update" in lower_title:
                score += 5
            if any(k in lower_title for k in keywords):
                score += 3
            if len(selftext) > 250:
                score += 3
            if any(k in selftext.lower() for k in ("gun van", "podium", "discounts", "bonus")):
                score += 3

            if score >= 5 and len(selftext) > 150:
                permalink = post.get("permalink", "")
                post_url = f"https://www.reddit.com{permalink}" if permalink else endpoint
                created = float(post.get("created_utc", 0) or 0)
                candidates.append((score, created, title, post_url, selftext))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, title, post_url, selftext = candidates[0]
    return title, post_url, selftext[:18000]


def fetch_rockstar_newswire_rss() -> tuple[str, str, str] | None:
    rss_urls = [
        "https://www.rockstargames.com/newswire.rss",
    ]
    for rss_url in rss_urls:
        try:
            xml = http_get_text(rss_url, accept="application/rss+xml, application/xml, text/xml")
        except Exception as exc:
            print(f"[warn] Rockstar RSS fetch failed: {exc}", file=sys.stderr)
            continue

        items = re.findall(r"<item>([\s\S]*?)</item>", xml, flags=re.I)
        for item in items:
            title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item, flags=re.I | re.S)
            link_m = re.search(r"<link>(.*?)</link>", item, flags=re.I | re.S)
            desc_m = re.search(r"<description>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?</description>", item, flags=re.I)
            title = html.unescape(title_m.group(1)).strip() if title_m else ""
            link = html.unescape(link_m.group(1)).strip() if link_m else ""
            desc = strip_html(desc_m.group(1)) if desc_m else ""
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
    return None


def collect_weekly_source() -> tuple[str, str, str, str]:
    manual_url = os.environ.get("SOURCE_URL", "").strip()
    if manual_url:
        title, url, text = fetch_source_from_url(manual_url)
        return "직접 지정 링크", title, url, text

    reddit = fetch_reddit_weekly_post()
    if reddit:
        title, url, text = reddit
        return "Reddit r/gtaonline", title, url, text

    rockstar = fetch_rockstar_newswire_rss()
    if rockstar:
        title, url, text = rockstar
        return "Rockstar Newswire", title, url, text

    raise RuntimeError(
        "주간 업데이트 원문을 가져오지 못했습니다. "
        "Actions 수동 실행 시 source_url 입력란에 게시물 주소를 넣어 재시도해 보세요."
    )


def call_gemini(api_key: str, source_name: str, source_title: str, source_text: str) -> dict:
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
4. otherDiscounts: 부동산·차량·무기 밴을 제외한 기타 할인만 포함(예: HSW 업그레이드, 의상, 개조, 무기 일반 할인 등).
5. gunVan: 무기 밴 품목만 최대 6개까지만 포함.
6. weeklyChallenge: 주간 도전 목표 1건(title, description, reward).

반드시 아래 JSON 스키마만 출력하세요:
{{
  "weekTitle": "간결한 한국어 제목",
  "period": "기간 (예: 2026년 12월 24일 ~ 12월 30일, 원문 기준)",
  "bonusPayouts": [
    {{ "title": "", "multiplier": "2X", "note": "GTA$ 및 RP" }}
  ],
  "vehicles": [
    {{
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
    }}
  ],
  "propertyDiscounts": [
    {{ "name": "", "discountPercent": 0, "note": "" }}
  ],
  "otherDiscounts": [
    {{ "name": "", "discountPercent": 0, "note": "" }}
  ],
  "gunVan": [
    {{ "name": "", "discountPercent": 0, "note": "" }}
  ],
  "weeklyChallenge": {{
    "title": "",
    "description": "",
    "reward": ""
  }}
}}

출처: {source_name}
원문 제목: {source_title}
원문 내용:
{source_text}
""".strip()

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(DEFAULT_MODEL)}:generateContent?key={urllib.parse.quote(api_key)}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {err_body[:600]}") from exc

    candidates = result.get("candidates", [])
    if not candidates:
        raise RuntimeError(f"Gemini 응답에 candidates가 없습니다: {str(result)[:500]}")

    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(str(p.get("text", "")) for p in parts).strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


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
            pages = data.get("query", {}).get("pages", {})
            for page in pages.values():
                thumb = page.get("thumbnail", {}).get("source", "")
                if thumb and thumb.startswith("https://") and thumb not in urls:
                    urls.append(thumb)
        except Exception:
            continue

    if not urls:
        try:
            qs = urllib.parse.urlencode(
                {
                    "action": "query",
                    "list": "search",
                    "srsearch": clean,
                    "format": "json",
                    "srlimit": "2",
                }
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
    bonus_payouts = []
    for item in parsed.get("bonusPayouts") or []:
        if not isinstance(item, dict) or not str(item.get("title", "")).strip():
            continue
        bonus_payouts.append(
            {
                "title": str(item.get("title", "")).strip(),
                "multiplier": str(item.get("multiplier", "")).strip() or "BONUS",
                "note": str(item.get("note", "")).strip(),
            }
        )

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

        search_key = str(item.get("searchName") or name).strip()
        imgs = lookup_gta_wiki_images(search_key)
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
        out = []
        for item in items or []:
            if not isinstance(item, dict) or not str(item.get("name", "")).strip():
                continue
            out.append(
                {
                    "name": str(item.get("name", "")).strip(),
                    "discountPercent": min(100, to_int(item.get("discountPercent"))),
                    "note": str(item.get("note", "")).strip(),
                }
            )
        return out

    property_discounts = clean_discounts(parsed.get("propertyDiscounts"))
    other_discounts = clean_discounts(parsed.get("otherDiscounts"))
    gun_van = clean_discounts(parsed.get("gunVan"))[:6]

    wc_raw = parsed.get("weeklyChallenge") if isinstance(parsed.get("weeklyChallenge"), dict) else {}
    weekly_challenge = {
        "title": str(wc_raw.get("title", "")).strip(),
        "description": str(wc_raw.get("description", "")).strip(),
        "reward": str(wc_raw.get("reward", "")).strip(),
    }

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "updatedAt": now_iso,
        "weekTitle": str(parsed.get("weekTitle", "")).strip() or "GTA 온라인 주간 업데이트",
        "period": str(parsed.get("period", "")).strip(),
        "source": source_name,
        "sourceUrl": source_url,
        "isSample": False,
        "bonusPayouts": bonus_payouts,
        "vehicles": vehicles,
        "propertyDiscounts": property_discounts,
        "otherDiscounts": other_discounts,
        "gunVan": gun_van,
        "weeklyChallenge": weekly_challenge,
    }


def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 시크릿이 설정되지 않았습니다.")

    source_name, source_title, source_url, source_text = collect_weekly_source()
    print(f"[info] Source: {source_name} | {source_title}")

    parsed = call_gemini(api_key, source_name, source_title, source_text)
    normalized = normalize_data(parsed, source_name, source_url)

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
        f"(bonus={len(normalized['bonusPayouts'])}, "
        f"vehicles={len(normalized['vehicles'])}, "
        f"property={len(normalized['propertyDiscounts'])}, "
        f"other={len(normalized['otherDiscounts'])}, "
        f"gunVan={len(normalized['gunVan'])})"
    )


if __name__ == "__main__":
    main()
