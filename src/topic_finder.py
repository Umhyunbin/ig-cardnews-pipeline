"""무료 RSS 피드에서 최신(48시간/7일 우선)·감동 실화 주제와 본문 이미지를 수집하는 모듈."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# 신뢰할 수 있는 무료 RSS 피드 기본 목록 (한국어·영어 혼합)
DEFAULT_RSS_FEEDS: list[dict[str, str]] = [
    {
        "name": "Good News Network (All)",
        "url": "https://www.goodnewsnetwork.org/feed/",
        "lang": "en",
    },
    {
        "name": "Good News Network (Animals)",
        "url": "https://www.goodnewsnetwork.org/category/news/animals/feed/",
        "lang": "en",
    },
    {
        "name": "Good News Network (Inspiring)",
        "url": "https://www.goodnewsnetwork.org/category/news/inspiring/feed/",
        "lang": "en",
    },
    {
        "name": "Google News KR (따뜻한 미담·동물 구조)",
        "url": (
            "https://news.google.com/rss/search?"
            "q=(%22따뜻한+사연%22+OR+%22감동+실화%22+OR+%22미담%22+OR+%22동물+구조%22)"
            "&hl=ko&gl=KR&ceid=KR:ko"
        ),
        "lang": "ko",
    },
    {
        "name": "Google News EN (Reuters/AP/NatGeo Good News)",
        "url": (
            "https://news.google.com/rss/search?"
            "q=(heartwarming+OR+rescued+OR+%22good+news%22)"
            "+(Reuters+OR+%22AP+News%22+OR+%22National+Geographic%22)"
            "&hl=en-US&gl=US&ceid=US:en"
        ),
        "lang": "en",
    },
    {
        "name": "Google News EN (Wildlife & Environment Recovery)",
        "url": (
            "https://news.google.com/rss/search?"
            "q=(wildlife+conservation+OR+endangered+species+recovery+OR+reforestation)"
            "&hl=en-US&gl=US&ceid=US:en"
        ),
        "lang": "en",
    },
]

# 계정 톤앤매너와 맞지 않는 부정적 키워드 제외 필터
NEGATIVE_KEYWORDS: tuple[str, ...] = (
    "사망",
    "숨져",
    "참사",
    "폭행",
    "살인",
    "성폭행",
    "학대",
    "혐오",
    "테러",
    "전쟁",
    "화재 사망",
    "killed",
    "murder",
    "shooting",
    "terrorist",
    "massacre",
    "fatal",
)

# 긍정/귀여움/환경/미담 가산점 키워드
POSITIVE_KEYWORDS: tuple[str, ...] = (
    "구조",
    "미담",
    "감동",
    "따뜻",
    "선행",
    "기적",
    "회복",
    "복원",
    "동물",
    "강아지",
    "고양이",
    "아기",
    "어르신",
    "rescue",
    "rescued",
    "reunited",
    "heartwarming",
    "saved",
    "inspiring",
    "conservation",
    "recovery",
    "wildlife",
    "whale",
    "puppy",
    "kitten",
    "kindness",
    "volunteer",
    "planted",
    "restored",
)

# 로고/아이콘/출처/작성자/트래킹 픽셀 제외 키워드
BLOCKED_IMAGE_PATTERNS: tuple[str, ...] = (
    "logo",
    "favicon",
    "icon",
    "sprite",
    "badge",
    "avatar",
    "profile",
    "author",
    "byline",
    "banner",
    "ads",
    "advert",
    "share",
    "social",
    "watermark",
    "placeholder",
    "default",
    "brand",
    "footer",
    "header",
    "button",
    "emoji",
    "pixel",
    "tracker",
    "tracking",
    "1x1",
    "spacer",
    "blank.gif",
    "googleusercontent.com/news",
    "news.google.com/api/attachments",
    "doubleclick",
    "adservice",
    "gravatar",
)

EXCLUDED_CONTAINER_TAGS: tuple[str, ...] = ("header", "footer", "nav", "aside")
EXCLUDED_CONTAINER_RE = re.compile(
    r"\b(sidebar|footer|header|author|byline|related|recommended|popular|trending|"
    r"share|social|copyright|source|credit|widget|comment|newsletter|promo|banner|ads|advert)\b",
    re.IGNORECASE,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class TopicCandidate:
    """선정된 RSS 뉴스 후보 데이터."""

    title: str
    url: str
    source_name: str
    summary: str
    published_at: str
    language: str
    score: int = 0
    freshness_tier: int = 0  # 2: 48시간 이내, 1: 7일 이내, 0: 그 외
    published_ts: float = 0.0
    image_urls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_url(url: str) -> str:
    """트래킹 쿼리 파라미터를 제거하고 비교용 URL을 정규화합니다."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def extract_domain(url: str) -> str:
    """URL에서 깔끔한 도메인명을 추출합니다."""
    if not url:
        return ""
    netloc = urlsplit(url.strip()).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def normalize_title(title: str) -> str:
    """공백·구두점을 정리해 중복 비교용 제목 문자열을 만듭니다."""
    cleaned = re.sub(r"\s*-\s*[^-]+$", "", title.strip())
    cleaned = re.sub(r"[^\w\s가-힣]", " ", cleaned.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_html_text(raw_html: str) -> str:
    """HTML 태그 및 엔티티를 제거해 순수 텍스트 스니펫을 추출합니다."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(unescape(raw_html), "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _parse_dim(value: Any) -> int | None:
    if value is None:
        return None
    m = re.match(r"^\s*(\d+)", str(value))
    return int(m.group(1)) if m else None


def is_usable_image_url(
    url: str,
    width: Any = None,
    height: Any = None,
    *,
    alt: str = "",
    css_class: str = "",
    element_id: str = "",
) -> bool:
    """로고/아이콘/출처/작성자/1x1 트래킹 픽셀·극단적 비율 이미지를 제외합니다."""
    if not url:
        return False
    lower = url.strip().lower()
    if not lower.startswith(("http://", "https://")):
        return False
    if lower.startswith("data:"):
        return False
    if lower.split("?", 1)[0].endswith((".svg", ".ico")):
        return False

    meta_blob = f"{lower} {alt} {css_class} {element_id}".lower()
    if any(pat in meta_blob for pat in BLOCKED_IMAGE_PATTERNS):
        return False

    w = _parse_dim(width)
    h = _parse_dim(height)
    if w is not None and w < 200:
        return False
    if h is not None and h < 150:
        return False
    if w and h:
        ratio = max(w / h, h / w)
        if ratio > 3.2:
            return False

    return True


def _is_in_excluded_container(tag: Any) -> bool:
    """<img>가 header/footer/nav/aside/related/author/source 등 비본문 영역 안인지 확인합니다."""
    for parent in tag.parents:
        pname = getattr(parent, "name", "")
        if pname in EXCLUDED_CONTAINER_TAGS:
            return True
        if pname in ("[document]", "html", "body"):
            break
        attrs = getattr(parent, "attrs", {}) or {}
        classes = " ".join(attrs.get("class", [])) if isinstance(attrs.get("class"), list) else str(attrs.get("class", ""))
        el_id = str(attrs.get("id", ""))
        if classes and EXCLUDED_CONTAINER_RE.search(classes):
            return True
        if el_id and EXCLUDED_CONTAINER_RE.search(el_id):
            return True
    return False


def _canonical_image_key(url: str) -> str:
    """크기 쿼리 파라미터가 달라도 동일 이미지로 중복 제거할 정규화 키를 반환합니다."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def _dedupe_urls(urls: list[str], limit: int = 8) -> list[str]:
    result: list[str] = []
    seen_keys: set[str] = set()
    for u in urls:
        u_clean = u.strip()
        if not u_clean:
            continue
        key = _canonical_image_key(u_clean)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        result.append(u_clean)
        if len(result) >= limit:
            break
    return result


def _extract_ld_json_images(soup: BeautifulSoup, page_url: str) -> list[str]:
    """<script type="application/ld+json"> 내부의 image 필드를 재귀적으로 추출합니다."""
    found: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        img_val = node.get("image")
        if isinstance(img_val, str):
            src = urljoin(page_url, img_val.strip())
            if is_usable_image_url(src):
                found.append(src)
        elif isinstance(img_val, dict):
            raw = img_val.get("url") or img_val.get("contentUrl") or ""
            src = urljoin(page_url, str(raw).strip())
            if is_usable_image_url(src, img_val.get("width"), img_val.get("height")):
                found.append(src)
        elif isinstance(img_val, list):
            for entry in img_val:
                if isinstance(entry, str):
                    src = urljoin(page_url, entry.strip())
                    if is_usable_image_url(src):
                        found.append(src)
                elif isinstance(entry, dict):
                    raw = entry.get("url") or entry.get("contentUrl") or ""
                    src = urljoin(page_url, str(raw).strip())
                    if is_usable_image_url(src, entry.get("width"), entry.get("height")):
                        found.append(src)
        if "@graph" in node:
            _walk(node["@graph"])

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.IGNORECASE)}):
        raw_json = script.string or script.get_text() or ""
        if not raw_json.strip():
            continue
        try:
            data = json.loads(raw_json)
            _walk(data)
        except json.JSONDecodeError:
            continue

    return _dedupe_urls(found)


def _img_candidate_from_tag(img: Any, page_url: str) -> str | None:
    if _is_in_excluded_container(img):
        return None
    raw = str(
        img.get("data-lazy-src")
        or img.get("data-src")
        or img.get("src")
        or ""
    ).strip()
    src = urljoin(page_url, raw)
    cls_attr = img.get("class", [])
    cls_str = " ".join(cls_attr) if isinstance(cls_attr, list) else str(cls_attr)
    if is_usable_image_url(
        src,
        img.get("width"),
        img.get("height"),
        alt=str(img.get("alt", "")),
        css_class=cls_str,
        element_id=str(img.get("id", "")),
    ):
        return src
    return None


def extract_rss_image_urls(entry: Any, base_url: str) -> list[str]:
    """RSS 항목(media_content, media_thumbnail, enclosures, summary 내 img)에서 이미지 URL을 추출합니다."""
    found: list[str] = []

    for media in getattr(entry, "media_content", None) or []:
        if not isinstance(media, dict):
            continue
        src = urljoin(base_url, str(media.get("url", "")).strip())
        mtype = str(media.get("type", "")).lower()
        medium = str(media.get("medium", "")).lower()
        if (mtype.startswith("image/") or medium == "image" or not mtype) and is_usable_image_url(
            src, media.get("width"), media.get("height")
        ):
            found.append(src)

    for thumb in getattr(entry, "media_thumbnail", None) or []:
        if not isinstance(thumb, dict):
            continue
        src = urljoin(base_url, str(thumb.get("url", "")).strip())
        if is_usable_image_url(src, thumb.get("width"), thumb.get("height")):
            found.append(src)

    for enc in getattr(entry, "enclosures", None) or []:
        if not isinstance(enc, dict):
            continue
        enc_type = str(enc.get("type", "")).lower()
        src = urljoin(base_url, str(enc.get("href") or enc.get("url") or "").strip())
        if (enc_type.startswith("image/") or not enc_type) and is_usable_image_url(src):
            found.append(src)

    for link in getattr(entry, "links", None) or []:
        if not isinstance(link, dict):
            continue
        if str(link.get("type", "")).lower().startswith("image/"):
            src = urljoin(base_url, str(link.get("href", "")).strip())
            if is_usable_image_url(src):
                found.append(src)

    html_blobs: list[str] = [
        str(getattr(entry, "summary", "") or ""),
        str(getattr(entry, "description", "") or ""),
    ]
    for content_item in getattr(entry, "content", None) or []:
        if isinstance(content_item, dict):
            html_blobs.append(str(content_item.get("value", "")))

    for blob in html_blobs:
        if "<img" not in blob.lower():
            continue
        soup = BeautifulSoup(unescape(blob), "html.parser")
        for img in soup.find_all("img"):
            cand = _img_candidate_from_tag(img, base_url)
            if cand:
                found.append(cand)

    return _dedupe_urls(found)


def extract_page_images(soup: BeautifulSoup, page_url: str) -> list[str]:
    """4단계 우선순위로 기사 대표·본문 이미지 URL을 정밀 추출합니다.

    1) og:image, twitter:image
    2) application/ld+json 내 image 필드
    3) <article>/<main> 순수 본문 <img> (비본문·로고 제외)
    4) 앞의 1~3단계가 0장일 때만 비본문 영역 밖 일반 큰 <img>
    """
    found: list[str] = []

    # 1) Open Graph / Twitter 대표 이미지
    meta_selectors = (
        ("property", "og:image:secure_url"),
        ("property", "og:image"),
        ("name", "twitter:image:src"),
        ("name", "twitter:image"),
    )
    for attr_name, attr_val in meta_selectors:
        for tag in soup.find_all("meta", attrs={attr_name: attr_val}):
            raw = str(tag.get("content", "")).strip()
            src = urljoin(page_url, raw)
            if is_usable_image_url(src):
                found.append(src)

    # 2) JSON-LD 구조화 데이터 image 필드
    found.extend(_extract_ld_json_images(soup, page_url))

    # 3) <article>/<main> 내부 본문 이미지
    body_containers = soup.select("article") or soup.select("main")
    for container in body_containers:
        for img in container.find_all("img"):
            cand = _img_candidate_from_tag(img, page_url)
            if cand:
                found.append(cand)
                if len(found) >= 10:
                    break
        if len(found) >= 10:
            break

    deduped = _dedupe_urls(found)
    if deduped:
        return deduped

    # 4) 최후의 안전망: 앞의 1~3단계가 0장일 때만 비본문 제외 일반 영역 큰 사진 허용
    fallback_found: list[str] = []
    for img in soup.find_all("img"):
        cand = _img_candidate_from_tag(img, page_url)
        if cand:
            fallback_found.append(cand)
            if len(fallback_found) >= 6:
                break
    return _dedupe_urls(fallback_found)


def resolve_redirect_url(url: str, timeout: int = 8) -> str:
    """Google News 등 리다이렉트 URL을 가능한 범위에서 최종 원문 URL로 해소합니다."""
    if not url or "news.google.com" not in url:
        return url
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            allow_redirects=True,
            stream=True,
        )
        final_url = resp.url or url
        resp.close()
        if final_url and "news.google.com" not in final_url:
            logger.info("리다이렉트 URL 해소: %s -> %s", url[:60], final_url)
            return final_url
    except requests.RequestException:
        pass
    return url


def load_history(history_path: Path) -> list[dict[str, Any]]:
    """data/history.json에서 발행 이력을 불러옵니다."""
    if not history_path.exists():
        return []
    try:
        raw = json.loads(history_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except json.JSONDecodeError:
        logger.warning("history.json 파싱 실패로 빈 이력으로 처리합니다: %s", history_path)
        return []


def get_recent_exclusions(
    history: list[dict[str, Any]],
    days: int = 30,
    tz_name: str = "Asia/Seoul",
) -> tuple[set[str], set[str]]:
    """최근 N일 내 발행된 URL·제목 집합을 반환합니다."""
    tz = ZoneInfo(tz_name)
    cutoff = datetime.now(tz).date() - timedelta(days=days)
    excluded_urls: set[str] = set()
    excluded_titles: set[str] = set()

    for item in history:
        date_str = str(item.get("date", "")).strip()
        is_recent = True
        if date_str:
            try:
                item_date = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
                is_recent = item_date >= cutoff
            except ValueError:
                is_recent = True

        if not is_recent:
            continue

        if item.get("source_url"):
            excluded_urls.add(normalize_url(str(item["source_url"])))
        if item.get("original_title"):
            excluded_titles.add(normalize_title(str(item["original_title"])))
        if item.get("topic_title"):
            excluded_titles.add(normalize_title(str(item["topic_title"])))

    return excluded_urls, excluded_titles


def _parse_entry_datetime(entry: Any, tz_name: str) -> tuple[str, float, int]:
    """RSS 항목 발행일을 파싱해 (ISO 문자열, epoch 타임스탬프, 신선도 등급)을 반환합니다."""
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if not parsed:
        return now.isoformat(), 0.0, 0

    dt = datetime(*parsed[:6], tzinfo=ZoneInfo("UTC")).astimezone(tz)
    age = now - dt
    if age <= timedelta(hours=48):
        tier = 2
    elif age <= timedelta(days=7):
        tier = 1
    else:
        tier = 0
    return dt.isoformat(), dt.timestamp(), tier


def _score_candidate(title: str, summary: str, source_name: str, lang: str, image_count: int) -> int:
    combined = f"{title} {summary}".lower()
    if any(neg in combined for neg in NEGATIVE_KEYWORDS):
        return -100

    score = 0
    for pos in POSITIVE_KEYWORDS:
        if pos in combined:
            score += 3

    if len(summary) >= 120:
        score += 4
    elif len(summary) >= 60:
        score += 2

    if image_count > 0:
        score += 4

    if lang == "ko":
        score += 3
    if any(
        trusted in source_name.lower()
        for trusted in ("good news network", "reuters", "ap", "national geographic")
    ):
        score += 2

    return score


def _load_feed_configs() -> list[dict[str, str]]:
    """환경변수 RSS_FEEDS(쉼표 구분 URL)가 있으면 우선 사용하고, 없으면 기본 목록을 반환합니다."""
    env_feeds = os.getenv("RSS_FEEDS", "").strip()
    if not env_feeds:
        return DEFAULT_RSS_FEEDS

    configs: list[dict[str, str]] = []
    for idx, url in enumerate(u.strip() for u in env_feeds.split(",") if u.strip()):
        lang = "ko" if "hl=ko" in url or "gl=KR" in url else "en"
        configs.append({"name": f"Custom RSS #{idx + 1}", "url": url, "lang": lang})
    return configs


def _extract_source_name(entry: Any, default_name: str) -> str:
    source = getattr(entry, "source", None)
    if isinstance(source, dict) and source.get("title"):
        return str(source["title"]).strip()
    if hasattr(source, "title") and source.title:
        return str(source.title).strip()
    return default_name


def _enrich_article_details(
    url: str,
    fallback_summary: str,
    existing_images: list[str],
    timeout: int = 10,
) -> tuple[str, str, list[str]]:
    """리다이렉트 URL 해소 후 본문 스니펫과 4단계 우선순위 이미지를 보강합니다."""
    resolved_url = resolve_redirect_url(url, timeout=8)
    need_snippet = len(fallback_summary) < 220
    need_images = len(existing_images) < 4
    if not need_snippet and not need_images:
        return resolved_url, fallback_summary, existing_images

    if "news.google.com/rss/articles" in resolved_url:
        return resolved_url, fallback_summary, existing_images

    try:
        resp = requests.get(
            resolved_url,
            timeout=timeout,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200 or "text/html" not in resp.headers.get("Content-Type", ""):
            return resolved_url, fallback_summary, existing_images

        final_url = resp.url or resolved_url
        soup = BeautifulSoup(resp.text, "html.parser")
        merged_summary = fallback_summary
        if need_snippet:
            meta = (
                soup.find("meta", attrs={"property": "og:description"})
                or soup.find("meta", attrs={"name": "description"})
            )
            meta_desc = clean_html_text(str(meta.get("content", ""))) if meta else ""
            paragraphs = [
                clean_html_text(str(p))
                for p in soup.select("article p, main p, p")
                if len(clean_html_text(str(p))) >= 45
            ]
            body_excerpt = " ".join(paragraphs[:4])[:900].strip()
            parts = [p for p in (fallback_summary, meta_desc, body_excerpt) if p]
            merged_summary = " | ".join(dict.fromkeys(parts))[:1400]

        page_images = extract_page_images(soup, final_url)
        combined_images = _dedupe_urls(existing_images + page_images, limit=8)
        return final_url, merged_summary, combined_images
    except requests.RequestException as exc:
        logger.debug("기사 상세 보강 실패 [%s]: %s", resolved_url, exc)
        return resolved_url, fallback_summary, existing_images


def fetch_candidates(
    history_path: Path,
    exclude_days: int = 30,
    tz_name: str = "Asia/Seoul",
    max_per_feed: int = 12,
    request_timeout: int = 12,
) -> list[TopicCandidate]:
    """모든 RSS 피드를 수집하고 최근 48시간 -> 7일 -> 점수순으로 정렬해 반환합니다."""
    history = load_history(history_path)
    excluded_urls, excluded_titles = get_recent_exclusions(history, days=exclude_days, tz_name=tz_name)

    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    candidates: list[TopicCandidate] = []

    for feed_cfg in _load_feed_configs():
        feed_url = feed_cfg["url"]
        feed_name = feed_cfg["name"]
        feed_lang = feed_cfg["lang"]

        try:
            resp = requests.get(
                feed_url,
                timeout=request_timeout,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except requests.RequestException as exc:
            logger.warning("RSS 수집 실패 [%s]: %s", feed_name, exc)
            continue

        entries = getattr(parsed, "entries", [])[:max_per_feed]
        logger.info("RSS 수집 [%s]: %d건", feed_name, len(entries))

        for entry in entries:
            title = clean_html_text(str(getattr(entry, "title", "")))
            link = str(getattr(entry, "link", "")).strip()
            if not title or not link:
                continue

            norm_url = normalize_url(link)
            norm_title = normalize_title(title)
            if norm_url in excluded_urls or norm_title in excluded_titles:
                continue
            if norm_url in seen_urls or norm_title in seen_titles:
                continue

            raw_summary = getattr(entry, "summary", "") or getattr(entry, "description", "")
            if hasattr(entry, "content") and entry.content:
                raw_summary = f"{raw_summary} {entry.content[0].get('value', '')}"

            summary = clean_html_text(str(raw_summary))[:700]
            source_name = _extract_source_name(entry, feed_name)
            rss_images = extract_rss_image_urls(entry, link)
            published_at, published_ts, freshness_tier = _parse_entry_datetime(entry, tz_name)
            score = _score_candidate(title, summary, source_name, feed_lang, len(rss_images))
            if score < 0:
                continue

            seen_urls.add(norm_url)
            seen_titles.add(norm_title)
            candidates.append(
                TopicCandidate(
                    title=title,
                    url=link,
                    source_name=source_name,
                    summary=summary,
                    published_at=published_at,
                    language=feed_lang,
                    score=score,
                    freshness_tier=freshness_tier,
                    published_ts=published_ts,
                    image_urls=rss_images,
                )
            )

    candidates.sort(
        key=lambda item: (item.freshness_tier, item.score, item.published_ts),
        reverse=True,
    )
    return candidates


def select_best_topic(
    history_path: Path,
    exclude_days: int = 30,
    tz_name: str = "Asia/Seoul",
) -> TopicCandidate:
    """중복 제외 후보 중 최신·적합 실화 1건을 선정하고 스니펫·대표 이미지를 보강합니다."""
    candidates = fetch_candidates(
        history_path=history_path,
        exclude_days=exclude_days,
        tz_name=tz_name,
    )
    if not candidates:
        raise RuntimeError(
            "조건에 맞는 새로운 RSS 기사를 찾지 못했습니다. "
            "네트워크 상태 또는 RSS_FEEDS 설정을 확인해 주세요."
        )

    top = candidates[0]
    top.url, top.summary, top.image_urls = _enrich_article_details(
        top.url,
        top.summary,
        top.image_urls,
    )
    logger.info(
        "최종 선정 주제: %s (%s | tier=%d | score=%d | images=%d)",
        top.title,
        top.source_name,
        top.freshness_tier,
        top.score,
        len(top.image_urls),
    )
    return top
