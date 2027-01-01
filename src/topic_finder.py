"""무료 RSS 피드에서 따뜻하고 감동적인 실화 주제를 수집하고 중복을 제거하는 모듈."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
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

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; WarmDailyCardNewsBot/1.0; "
    "+https://github.com/)"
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_url(url: str) -> str:
    """트래킹 쿼리 파라미터를 제거하고 비교용 URL을 정규화합니다."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def normalize_title(title: str) -> str:
    """공백·구두점을 정리해 중복 비교용 제목 문자열을 만듭니다."""
    cleaned = re.sub(r"\s*-\s*[^-]+$", "", title.strip())  # Google News 매체 접미사 제거
    cleaned = re.sub(r"[^\w\s가-힣]", " ", cleaned.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_html_text(raw_html: str) -> str:
    """HTML 태그 및 엔티티를 제거해 순수 텍스트 스니펫을 추출합니다."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(unescape(raw_html), "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def load_history(history_path: Path) -> list[dict[str, Any]]:
    """data/history.json에서 발행 이력을 불러옵니다."""
    if not history_path.exists():
        return []
    import json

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


def _parse_entry_date(entry: Any, tz_name: str) -> str:
    tz = ZoneInfo(tz_name)
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if parsed:
        dt = datetime(*parsed[:6], tzinfo=ZoneInfo("UTC")).astimezone(tz)
        return dt.isoformat()
    return datetime.now(tz).isoformat()


def _score_candidate(title: str, summary: str, source_name: str, lang: str) -> int:
    combined = f"{title} {summary}".lower()
    if any(neg in combined for neg in NEGATIVE_KEYWORDS):
        return -100

    score = 0
    for pos in POSITIVE_KEYWORDS:
        if pos in combined:
            score += 3

    # 요약문이 충실할수록 가점
    if len(summary) >= 120:
        score += 4
    elif len(summary) >= 60:
        score += 2

    # 한국어 원문 또는 신뢰 매체 가점
    if lang == "ko":
        score += 3
    if any(trusted in source_name.lower() for trusted in ("good news network", "reuters", "ap", "national geographic")):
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


def _fetch_article_snippet(url: str, fallback_summary: str, timeout: int = 8) -> str:
    """기사 본문 메타/첫 문단에서 보조 스니펫을 추출합니다 (실패 시 RSS 요약 유지)."""
    if len(fallback_summary) >= 220 or "news.google.com/rss/articles" in url:
        return fallback_summary

    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200 or "text/html" not in resp.headers.get("Content-Type", ""):
            return fallback_summary

        soup = BeautifulSoup(resp.text, "html.parser")
        # Open Graph / meta description 추출
        meta = (
            soup.find("meta", attrs={"property": "og:description"})
            or soup.find("meta", attrs={"name": "description"})
        )
        meta_desc = clean_html_text(str(meta.get("content", ""))) if meta else ""

        # 본문 앞쪽 문단 일부 추출
        paragraphs = [
            clean_html_text(str(p))
            for p in soup.select("article p, main p, p")
            if len(clean_html_text(str(p))) >= 45
        ]
        body_excerpt = " ".join(paragraphs[:4])[:900].strip()

        parts = [p for p in (fallback_summary, meta_desc, body_excerpt) if p]
        merged = " | ".join(dict.fromkeys(parts))
        return merged[:1400]
    except requests.RequestException:
        return fallback_summary


def fetch_candidates(
    history_path: Path,
    exclude_days: int = 30,
    tz_name: str = "Asia/Seoul",
    max_per_feed: int = 12,
    request_timeout: int = 12,
) -> list[TopicCandidate]:
    """모든 RSS 피드를 수집하고 최근 30일 중복을 제외한 후보 목록을 점수순으로 반환합니다."""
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

            raw_summary = (
                getattr(entry, "summary", "")
                or getattr(entry, "description", "")
            )
            if hasattr(entry, "content") and entry.content:
                raw_summary = f"{raw_summary} {entry.content[0].get('value', '')}"

            summary = clean_html_text(str(raw_summary))[:700]
            source_name = _extract_source_name(entry, feed_name)
            score = _score_candidate(title, summary, source_name, feed_lang)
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
                    published_at=_parse_entry_date(entry, tz_name),
                    language=feed_lang,
                    score=score,
                )
            )

    candidates.sort(key=lambda item: (item.score, item.published_at), reverse=True)
    return candidates


def select_best_topic(
    history_path: Path,
    exclude_days: int = 30,
    tz_name: str = "Asia/Seoul",
) -> TopicCandidate:
    """중복 제외 후보 중 가장 적합한 실화 소식 1건을 선정하고 스니펫을 보강합니다."""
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
    top.summary = _fetch_article_snippet(top.url, top.summary)
    logger.info("최종 선정 주제: %s (%s, score=%d)", top.title, top.source_name, top.score)
    return top
