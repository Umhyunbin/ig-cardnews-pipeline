"""Jinja2 HTML 렌더링 및 Playwright Chromium 기반 1080x1350 JPEG 캡처 모듈.

슬라이드 내용별 다단계 무료($0) 이미지 매칭:
  - 표지(Slide 1): 기사 대표 이미지 -> Wikimedia Commons -> (선택)Unsplash/Pexels -> Pollinations.ai -> SVG fallback
  - 본문(Slide 2~N-1): 기사 본문 고유 사진 -> (선택)Unsplash/Pexels -> Wikimedia Commons -> Pollinations.ai -> hero recrop -> SVG fallback
  - 마지막 장(CTA/출처): 본문 이미지 풀과 분리된 전용 미니멀 SVG 배경 + .source-card
"""

from __future__ import annotations

import base64
import logging
import os
import struct
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.text_utils import clean_display_text

if TYPE_CHECKING:
    from src.content_generator import CardNewsPayload

logger = logging.getLogger(__name__)

SLIDE_WIDTH = 1080
SLIDE_HEIGHT = 1350
MIN_IMAGE_BYTES = 6 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MIN_IMAGE_WIDTH = 320
MIN_IMAGE_HEIGHT = 200
MAX_ASPECT_RATIO = 3.2

IMAGE_USER_AGENT = (
    "WarmDailyCardNewsBot/1.0 (https://github.com/; free-cardnews-pipeline) "
    "Mozilla/5.0 Chrome/126.0.0.0"
)

WIKIMEDIA_BLOCK_WORDS: tuple[str, ...] = (
    "logo",
    "icon",
    "flag",
    "coat of arms",
    "emblem",
    "seal",
    "map",
    "diagram",
    "chart",
    "svg",
    "symbol",
    "stamp",
    "signature",
    "banner",
)

CROP_PRESETS: tuple[tuple[str, str], ...] = (
    ("center center", "scale(1.02)"),
    ("center 28%", "scale(1.08)"),
    ("30% center", "scale(1.12)"),
    ("72% center", "scale(1.10)"),
    ("center 72%", "scale(1.08)"),
    ("42% 38%", "scale(1.06)"),
    ("center center", "scale(1.04)"),
)


def resolve_brand_settings(
    account_handle: str | None = None,
    channel_name: str | None = None,
) -> tuple[str, str]:
    raw_handle = (
        account_handle
        or os.getenv("IG_HANDLE")
        or os.getenv("IG_ACCOUNT_HANDLE")
        or "@warm.daily.news"
    ).strip()
    if raw_handle and not raw_handle.startswith("@"):
        raw_handle = f"@{raw_handle}"

    raw_channel = (
        channel_name
        or os.getenv("CHANNEL_NAME")
        or "오늘의 따뜻한 소식"
    ).strip()
    return raw_handle, raw_channel


def _canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def _infer_mime_type(url: str, header_type: str, data: bytes) -> str:
    ctype = header_type.split(";", 1)[0].strip().lower()
    if ctype.startswith("image/") and "svg" not in ctype:
        return ctype
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    lower = url.lower()
    if ".png" in lower:
        return "image/png"
    if ".webp" in lower:
        return "image/webp"
    return "image/jpeg"


def get_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """PNG/GIF/JPEG/WebP 바이트 헤더에서 (width, height)를 추출합니다."""
    if len(data) < 24:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    if data.startswith((b"GIF87a", b"GIF89a")):
        return struct.unpack("<HH", data[6:10])
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h)
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
        if chunk == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return (w & 0x3FFF, h & 0x3FFF)
    if data.startswith(b"\xff\xd8"):
        idx = 2
        length = len(data)
        while idx < length - 9:
            if data[idx] != 0xFF:
                idx += 1
                continue
            marker = data[idx + 1]
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                idx += 2
                continue
            if idx + 4 > length:
                break
            seg_len = struct.unpack(">H", data[idx + 2 : idx + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if idx + 9 <= length:
                    h, w = struct.unpack(">HH", data[idx + 5 : idx + 9])
                    return (w, h)
            idx += 2 + seg_len
    return None


def _is_valid_image_dimensions(data: bytes, url: str) -> bool:
    dims = get_image_dimensions(data)
    if dims is None:
        return True
    w, h = dims
    if w < MIN_IMAGE_WIDTH or h < MIN_IMAGE_HEIGHT:
        logger.info("이미지 해상도 미달 제외 (%dx%d): %s", w, h, url)
        return False
    ratio = max(w / h, h / w)
    if ratio > MAX_ASPECT_RATIO:
        logger.info("이미지 극단적 비율 제외 (%dx%d, ratio=%.2f): %s", w, h, ratio, url)
        return False
    return True


def download_image_as_data_uri(url: str, timeout: int = 12) -> str | None:
    """외부 이미지를 내려받아 크기·MIME·해상도 검증 후 base64 data URI로 변환합니다."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={
                "User-Agent": IMAGE_USER_AGENT,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
            stream=True,
        )
        if resp.status_code != 200:
            logger.debug("이미지 다운로드 실패 (HTTP %s): %s", resp.status_code, url)
            return None

        raw_chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                return None
            raw_chunks.append(chunk)

        data = b"".join(raw_chunks)
        if len(data) < MIN_IMAGE_BYTES:
            return None

        header_type = resp.headers.get("Content-Type", "")
        if header_type and not header_type.lower().startswith("image/") and "octet-stream" not in header_type.lower():
            return None

        if not _is_valid_image_dimensions(data, url):
            return None

        mime = _infer_mime_type(url, header_type, data)
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    except requests.RequestException as exc:
        logger.debug("이미지 다운로드 예외 [%s]: %s", url, exc)
        return None


def search_wikimedia_images(query: str, limit: int = 6) -> list[str]:
    """무료·무키 Wikimedia Commons API에서 실제 사진을 검색합니다."""
    q = clean_display_text(query)
    if not q:
        return []
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrnamespace": "6",
                "gsrsearch": f"{q} filetype:bitmap",
                "gsrlimit": str(limit),
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": "1200",
                "format": "json",
            },
            headers={"User-Agent": IMAGE_USER_AGENT},
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        pages = ((resp.json() or {}).get("query") or {}).get("pages") or {}
        urls: list[str] = []
        for page_data in pages.values():
            title = str(page_data.get("title", "")).lower()
            if any(bad in title for bad in WIKIMEDIA_BLOCK_WORDS):
                continue
            info_list = page_data.get("imageinfo") or []
            if not info_list:
                continue
            info = info_list[0]
            mime = str(info.get("mime", "")).lower()
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                continue
            w = int(info.get("width", 0) or 0)
            h = int(info.get("height", 0) or 0)
            if w < 400 or h < 260 or max(w / h, h / w) > 3.0:
                continue
            img_url = str(info.get("thumburl") or info.get("url") or "").strip()
            if img_url.startswith("http"):
                urls.append(img_url)
        return urls
    except requests.RequestException as exc:
        logger.debug("Wikimedia Commons 검색 실패 [%s]: %s", q, exc)
        return []


def search_optional_stock_images(query: str, limit: int = 4) -> list[tuple[str, str]]:
    """선택적 무료 스톡 API 키가 있을 때만 (source_tag, url) 목록을 반환합니다."""
    q = clean_display_text(query)
    if not q:
        return []
    results: list[tuple[str, str]] = []

    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "").strip()
    if unsplash_key:
        try:
            resp = requests.get(
                "https://api.unsplash.com/search/photos",
                params={"query": q, "per_page": str(limit), "orientation": "landscape"},
                headers={"Authorization": f"Client-ID {unsplash_key}"},
                timeout=8,
            )
            if resp.status_code == 200:
                for item in resp.json().get("results", []):
                    u = (item.get("urls") or {}).get("regular")
                    if u:
                        results.append(("unsplash", str(u)))
        except requests.RequestException:
            pass

    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not results and pexels_key:
        try:
            resp = requests.get(
                "https://api.pexels.com/v1/search",
                params={"query": q, "per_page": str(limit), "orientation": "landscape"},
                headers={"Authorization": pexels_key},
                timeout=8,
            )
            if resp.status_code == 200:
                for item in resp.json().get("photos", []):
                    u = (item.get("src") or {}).get("large")
                    if u:
                        results.append(("pexels", str(u)))
        except requests.RequestException:
            pass

    return results


def fetch_pollinations_data_uri(prompt: str, seed: int = 1, timeout: int = 18) -> str | None:
    """무료·무키 Pollinations.ai로 슬라이드 분위기에 맞는 보조 이미지를 생성합니다 (실패 시 None)."""
    clean_prompt = clean_display_text(prompt)
    if not clean_prompt:
        return None
    styled = f"{clean_prompt}, warm editorial documentary photography, natural light, no text, no watermark"
    url = (
        f"https://image.pollinations.ai/prompt/{quote(styled)}"
        f"?width=1080&height=720&nologo=true&seed={seed}"
    )
    return download_image_as_data_uri(url, timeout=timeout)


def _download_first_unique(
    candidates: list[str],
    used_urls: set[str],
) -> tuple[str | None, str | None]:
    for url in candidates:
        key = _canonical_url(url)
        if key in used_urls:
            continue
        data_uri = download_image_as_data_uri(url)
        if data_uri:
            used_urls.add(key)
            return data_uri, url
    return None, None


def _download_article_images(
    candidate_urls: list[str] | None,
    used_urls: set[str],
    max_images: int = 6,
) -> list[str]:
    uris: list[str] = []
    for url in candidate_urls or []:
        key = _canonical_url(url)
        if key in used_urls:
            continue
        data_uri = download_image_as_data_uri(url)
        if data_uri:
            used_urls.add(key)
            uris.append(data_uri)
            if len(uris) >= max_images:
                break
    return uris


def build_fallback_svg_uri(theme: str, accent_color: str, slide_number: int) -> str:
    is_light = theme == "light"
    bg_a = "#EFF6FF" if is_light else "#0F172A"
    bg_b = "#DBEAFE" if is_light else "#1E293B"
    orb_opacity = "0.24" if is_light else "0.34"
    ring_color = "#1D4ED8" if is_light else "#93C5FD"
    shift_x = 180 + (slide_number * 95) % 620
    shift_y = 140 + (slide_number * 70) % 240

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 640" width="1080" height="640">
      <defs>
        <linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stop-color="{bg_a}"/>
          <stop offset="100%" stop-color="{bg_b}"/>
        </linearGradient>
        <radialGradient id="orb1" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="{accent_color}" stop-opacity="{orb_opacity}"/>
          <stop offset="100%" stop-color="{accent_color}" stop-opacity="0"/>
        </radialGradient>
        <radialGradient id="orb2" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="{ring_color}" stop-opacity="0.22"/>
          <stop offset="100%" stop-color="{ring_color}" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <rect width="1080" height="640" fill="url(#g)"/>
      <circle cx="{shift_x}" cy="{shift_y}" r="300" fill="url(#orb1)"/>
      <circle cx="{1080 - shift_x}" cy="{560 - shift_y}" r="260" fill="url(#orb2)"/>
      <circle cx="{shift_x}" cy="{shift_y}" r="120" fill="none" stroke="{ring_color}" stroke-opacity="0.18" stroke-width="2"/>
      <circle cx="{shift_x}" cy="{shift_y}" r="210" fill="none" stroke="{ring_color}" stroke-opacity="0.11" stroke-width="1.5"/>
      <path d="M0,480 Q270,{390 + (slide_number * 17) % 60} 540,470 T1080,450 L1080,640 L0,640 Z" fill="{accent_color}" fill-opacity="0.10"/>
    </svg>"""
    return f"data:image/svg+xml;charset=utf-8,{quote(svg)}"


def build_cta_svg_uri(theme: str, accent_color: str) -> str:
    is_light = theme == "light"
    bg_a = "#EFF6FF" if is_light else "#0F172A"
    bg_b = "#DBEAFE" if is_light else "#1E293B"
    ring = "#2563EB" if is_light else "#60A5FA"
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 320" width="1080" height="320">
      <defs>
        <linearGradient id="cg" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stop-color="{bg_a}"/>
          <stop offset="100%" stop-color="{bg_b}"/>
        </linearGradient>
        <radialGradient id="cr" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="{accent_color}" stop-opacity="0.30"/>
          <stop offset="100%" stop-color="{accent_color}" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <rect width="1080" height="320" fill="url(#cg)"/>
      <circle cx="540" cy="160" r="220" fill="url(#cr)"/>
      <circle cx="540" cy="160" r="95" fill="none" stroke="{ring}" stroke-opacity="0.24" stroke-width="2"/>
      <circle cx="540" cy="160" r="150" fill="none" stroke="{ring}" stroke-opacity="0.14" stroke-width="1.5"/>
    </svg>"""
    return f"data:image/svg+xml;charset=utf-8,{quote(svg)}"


def _sanitize_slide_for_render(slide: object) -> dict[str, Any]:
    body_raw = getattr(slide, "body_lines", None) or []
    return {
        "slide_number": int(getattr(slide, "slide_number", 1)),
        "layout_type": str(getattr(slide, "layout_type", "body")),
        "badge": clean_display_text(getattr(slide, "badge", "")),
        "headline": clean_display_text(getattr(slide, "headline", "")),
        "subheadline": clean_display_text(getattr(slide, "subheadline", "")),
        "body_lines": [line for line in (clean_display_text(x) for x in body_raw) if line],
        "highlight_quote": clean_display_text(getattr(slide, "highlight_quote", "")),
        "emoji": str(getattr(slide, "emoji", "") or "").strip(),
        "footer_note": clean_display_text(getattr(slide, "footer_note", "")),
        "image_query": clean_display_text(getattr(slide, "image_query", "")),
        "image_prompt": clean_display_text(getattr(slide, "image_prompt", "")),
    }


def _sanitize_payload_for_render(payload: object) -> dict[str, Any]:
    return {
        "topic_title": clean_display_text(getattr(payload, "topic_title", "")),
        "source_name": clean_display_text(getattr(payload, "source_name", "")),
        "source_url": str(getattr(payload, "source_url", "") or "").strip(),
        "original_title": clean_display_text(getattr(payload, "original_title", "")),
        "published_date": clean_display_text(getattr(payload, "published_date", "")),
        "source_domain": clean_display_text(getattr(payload, "source_domain", "")),
        "category_tag": clean_display_text(getattr(payload, "category_tag", "")),
        "theme": str(getattr(payload, "theme", "dark") or "dark"),
        "accent_color": str(getattr(payload, "accent_color", "#2563EB") or "#2563EB"),
    }


def resolve_slide_visuals(
    payload: Any,
    article_images: list[str],
    *,
    allow_remote_fallback: bool = True,
    used_urls: set[str] | None = None,
) -> list[tuple[str, bool, str, str, str]]:
    """각 슬라이드별 (image_uri, is_fallback, source_tag, crop_pos, zoom_transform)를 결정합니다."""
    used = used_urls if used_urls is not None else set()
    theme_str = str(getattr(payload, "theme", "dark") or "dark")
    accent_str = str(getattr(payload, "accent_color", "#2563EB") or "#2563EB")
    fallback_topic_q = clean_display_text(getattr(payload, "category_tag", "") or "warm sunlight nature")

    hero_image: str | None = article_images[0] if article_images else None
    body_pool: list[str] = article_images[1:] if len(article_images) >= 2 else []
    body_cursor = 0

    resolved: list[tuple[str, bool, str, str, str]] = []
    for slide in payload.slides:
        layout = str(getattr(slide, "layout_type", "body"))
        slide_no = int(getattr(slide, "slide_number", 1))
        img_query = clean_display_text(getattr(slide, "image_query", "")) or fallback_topic_q
        img_prompt = clean_display_text(getattr(slide, "image_prompt", "")) or img_query

        if layout == "cta":
            uri = build_cta_svg_uri(theme_str, accent_str)
            resolved.append((uri, True, "cta_dedicated_svg", "center center", "scale(1.0)"))
            logger.info("[이미지 매핑] 슬라이드 %d (cta) -> cta_dedicated_svg", slide_no)
            continue

        if layout == "cover":
            if hero_image:
                resolved.append((hero_image, False, "article_og", CROP_PRESETS[0][0], CROP_PRESETS[0][1]))
                logger.info("[이미지 매핑] 슬라이드 %d (cover) -> article_og", slide_no)
                continue

            if allow_remote_fallback:
                wiki_urls = search_wikimedia_images(img_query)
                uri, _ = _download_first_unique(wiki_urls, used)
                if uri:
                    hero_image = uri
                    resolved.append((uri, False, "wikimedia", CROP_PRESETS[0][0], CROP_PRESETS[0][1]))
                    logger.info("[이미지 매핑] 슬라이드 %d (cover) -> wikimedia (%s)", slide_no, img_query)
                    continue

                for stag, surl in search_optional_stock_images(img_query):
                    u_uri, _ = _download_first_unique([surl], used)
                    if u_uri:
                        hero_image = u_uri
                        resolved.append((u_uri, False, stag, CROP_PRESETS[0][0], CROP_PRESETS[0][1]))
                        logger.info("[이미지 매핑] 슬라이드 %d (cover) -> %s (%s)", slide_no, stag, img_query)
                        break
                else:
                    p_uri = fetch_pollinations_data_uri(img_prompt, seed=slide_no)
                    if p_uri:
                        hero_image = p_uri
                        resolved.append((p_uri, False, "pollinations", CROP_PRESETS[0][0], CROP_PRESETS[0][1]))
                        logger.info("[이미지 매핑] 슬라이드 %d (cover) -> pollinations", slide_no)
                        continue
                if hero_image and len(resolved) == slide_no:
                    continue

            uri = build_fallback_svg_uri(theme_str, accent_str, slide_no)
            resolved.append((uri, True, "svg_fallback", "center center", "scale(1.0)"))
            logger.info("[이미지 매핑] 슬라이드 %d (cover) -> svg_fallback", slide_no)
            continue

        # 본문 슬라이드 (Slide 2 ~ N-1)
        crop_pos, zoom = CROP_PRESETS[1 + (body_cursor % (len(CROP_PRESETS) - 1))]
        if body_cursor < len(body_pool):
            uri = body_pool[body_cursor]
            resolved.append((uri, False, "article_body", crop_pos, zoom))
            logger.info("[이미지 매핑] 슬라이드 %d (body) -> article_body[%d]", slide_no, body_cursor)
            body_cursor += 1
            continue

        if allow_remote_fallback:
            matched = False
            for stag, surl in search_optional_stock_images(img_query):
                u_uri, _ = _download_first_unique([surl], used)
                if u_uri:
                    resolved.append((u_uri, False, stag, crop_pos, zoom))
                    logger.info("[이미지 매핑] 슬라이드 %d (body) -> %s (%s)", slide_no, stag, img_query)
                    matched = True
                    break

            if not matched:
                wiki_urls = search_wikimedia_images(img_query)
                w_uri, _ = _download_first_unique(wiki_urls, used)
                if w_uri:
                    resolved.append((w_uri, False, "wikimedia", crop_pos, zoom))
                    logger.info("[이미지 매핑] 슬라이드 %d (body) -> wikimedia (%s)", slide_no, img_query)
                    matched = True

            if not matched:
                p_uri = fetch_pollinations_data_uri(img_prompt, seed=100 + slide_no)
                if p_uri:
                    resolved.append((p_uri, False, "pollinations", crop_pos, zoom))
                    logger.info("[이미지 매핑] 슬라이드 %d (body) -> pollinations", slide_no)
                    matched = True

            if matched:
                body_cursor += 1
                continue

        if hero_image:
            resolved.append((hero_image, False, "hero_recrop", crop_pos, zoom))
            logger.info("[이미지 매핑] 슬라이드 %d (body) -> hero_recrop[%d]", slide_no, body_cursor)
        else:
            uri = build_fallback_svg_uri(theme_str, accent_str, slide_no)
            resolved.append((uri, True, "svg_fallback", "center center", "scale(1.0)"))
            logger.info("[이미지 매핑] 슬라이드 %d (body) -> svg_fallback", slide_no)
        body_cursor += 1

    return resolved


def render_slides_html(
    payload: CardNewsPayload,
    template_path: Path,
    *,
    date_str: str,
    image_data_uris: list[str] | None = None,
    resolved_visuals: list[tuple[str, bool, str, str, str]] | None = None,
    account_handle: str | None = None,
    channel_name: str | None = None,
) -> list[str]:
    if not template_path.exists():
        raise FileNotFoundError(f"카드뉴스 템플릿을 찾을 수 없습니다: {template_path}")

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_path.name)

    handle, channel = resolve_brand_settings(account_handle=account_handle, channel_name=channel_name)
    handle = clean_display_text(handle)
    channel = clean_display_text(channel)
    safe_payload = _sanitize_payload_for_render(payload)
    total_slides = len(payload.slides)

    visuals = resolved_visuals or resolve_slide_visuals(
        payload,
        list(image_data_uris or []),
        allow_remote_fallback=False,
    )

    rendered_pages: list[str] = []
    for idx, slide in enumerate(payload.slides):
        safe_slide = _sanitize_slide_for_render(slide)
        slide_img, is_fallback_img, source_tag, crop_pos, zoom_transform = visuals[idx]
        html = template.render(
            slide=safe_slide,
            payload=safe_payload,
            total_slides=total_slides,
            date_str=date_str,
            account_handle=handle,
            channel_name=channel,
            theme=safe_payload["theme"],
            accent_color=safe_payload["accent_color"],
            slide_image_uri=slide_img,
            is_fallback_image=is_fallback_img,
            image_source_tag=source_tag,
            image_position=crop_pos,
            image_transform=zoom_transform,
        )
        rendered_pages.append(html)

    return rendered_pages


def render_card_images_with_sources(
    payload: CardNewsPayload,
    output_dir: Path,
    template_path: Path,
    *,
    date_str: str,
    image_urls: list[str] | None = None,
    account_handle: str | None = None,
    channel_name: str | None = None,
    jpeg_quality: int = 92,
) -> tuple[list[Path], list[dict[str, Any]]]:
    """각 슬라이드를 1080x1350 JPEG로 캡처하고 (저장 경로 목록, 슬라이드별 이미지 출처 로그)를 반환합니다."""
    from playwright.sync_api import sync_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    used_urls: set[str] = set()
    article_images = _download_article_images(image_urls, used_urls, max_images=6)
    visuals = resolve_slide_visuals(
        payload,
        article_images,
        allow_remote_fallback=True,
        used_urls=used_urls,
    )
    html_pages = render_slides_html(
        payload=payload,
        template_path=template_path,
        date_str=date_str,
        resolved_visuals=visuals,
        account_handle=account_handle,
        channel_name=channel_name,
    )

    saved_paths: list[Path] = []
    source_records: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            viewport={"width": SLIDE_WIDTH, "height": SLIDE_HEIGHT},
            device_scale_factor=1,
        )
        page = context.new_page()

        try:
            for idx, (html, vis) in enumerate(zip(html_pages, visuals), start=1):
                page.set_content(html, wait_until="domcontentloaded", timeout=30000)
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    logger.debug("슬라이드 %d: networkidle 대기 초과 — 기본 폰트 폴백 가능", idx)
                try:
                    page.evaluate("() => document.fonts.ready")
                except Exception:
                    pass
                page.wait_for_timeout(150)

                image_path = output_dir / f"slide_{idx:02d}.jpg"
                page.screenshot(
                    path=str(image_path),
                    type="jpeg",
                    quality=jpeg_quality,
                    clip={"x": 0, "y": 0, "width": SLIDE_WIDTH, "height": SLIDE_HEIGHT},
                )
                saved_paths.append(image_path)
                source_records.append(
                    {
                        "slide_number": idx,
                        "file": image_path.name,
                        "image_source": vis[2],
                        "is_fallback": vis[1],
                    }
                )
                logger.info("슬라이드 이미지 저장 완료: %s (source=%s)", image_path, vis[2])
        finally:
            context.close()
            browser.close()

    return saved_paths, source_records


def render_card_images(
    payload: CardNewsPayload,
    output_dir: Path,
    template_path: Path,
    *,
    date_str: str,
    image_urls: list[str] | None = None,
    account_handle: str | None = None,
    channel_name: str | None = None,
    jpeg_quality: int = 92,
) -> list[Path]:
    paths, _ = render_card_images_with_sources(
        payload=payload,
        output_dir=output_dir,
        template_path=template_path,
        date_str=date_str,
        image_urls=image_urls,
        account_handle=account_handle,
        channel_name=channel_name,
        jpeg_quality=jpeg_quality,
    )
    return paths
