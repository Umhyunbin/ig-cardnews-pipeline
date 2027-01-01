"""Jinja2 HTML 렌더링 및 Playwright Chromium 기반 1080x1350 JPEG 캡처 모듈.

실제 기사 이미지를 안전하게 다운로드해 base64 data URI로 삽입하고,
다운로드 실패 시 세련된 내장 SVG/CSS 비주얼로 자동 fallback합니다.
"""

from __future__ import annotations

import base64
import logging
import os
import struct
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.text_utils import clean_display_text

if TYPE_CHECKING:
    from src.content_generator import CardNewsPayload

logger = logging.getLogger(__name__)

SLIDE_WIDTH = 1080
SLIDE_HEIGHT = 1350
MIN_IMAGE_BYTES = 6 * 1024  # 6KB 미만(트래킹 픽셀/아이콘) 제외
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8MB 초과 대용량 제외
MIN_IMAGE_WIDTH = 320
MIN_IMAGE_HEIGHT = 200
MAX_ASPECT_RATIO = 3.2

IMAGE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 동일 대표 이미지를 여러 슬라이드에 활용할 때 단조로움을 줄이는 구도 프리셋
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
    """환경변수(IG_HANDLE/IG_ACCOUNT_HANDLE, CHANNEL_NAME)에서 브랜드 기본값을 해석합니다."""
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
    # PNG
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    # GIF
    if data.startswith((b"GIF87a", b"GIF89a")):
        return struct.unpack("<HH", data[6:10])
    # WebP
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
    # JPEG (SOF 마커 스캔)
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
        return True  # 헤더 파싱 불가 포맷은 바이트/MIME 검증으로 통과
    w, h = dims
    if w < MIN_IMAGE_WIDTH or h < MIN_IMAGE_HEIGHT:
        logger.info("이미지 해상도 미달 제외 (%dx%d): %s", w, h, url)
        return False
    ratio = max(w / h, h / w)
    if ratio > MAX_ASPECT_RATIO:
        logger.info("이미지 극단적 비율 제외 (%dx%d, ratio=%.2f): %s", w, h, ratio, url)
        return False
    return True


def download_image_as_data_uri(url: str, timeout: int = 10) -> str | None:
    """외부 이미지를 안전하게 내려받아 base64 data URI로 변환합니다 (실패 시 None)."""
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
                logger.debug("이미지 용량 초과(%d bytes) 건너뜀: %s", total, url)
                return None
            raw_chunks.append(chunk)

        data = b"".join(raw_chunks)
        if len(data) < MIN_IMAGE_BYTES:
            logger.debug("이미지 용량 미달(%d bytes) 건너뜀: %s", len(data), url)
            return None

        header_type = resp.headers.get("Content-Type", "")
        if header_type and not header_type.lower().startswith("image/") and "octet-stream" not in header_type.lower():
            logger.debug("비이미지 Content-Type(%s) 건너뜀: %s", header_type, url)
            return None

        if not _is_valid_image_dimensions(data, url):
            return None

        mime = _infer_mime_type(url, header_type, data)
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    except requests.RequestException as exc:
        logger.debug("이미지 다운로드 예외 [%s]: %s", url, exc)
        return None


def _fetch_optional_free_stock_urls(query: str) -> list[str]:
    """선택적 무료 스톡 API 키(UNSPLASH_ACCESS_KEY/PEXELS_API_KEY)가 있을 때만 보조 이미지를 찾습니다."""
    urls: list[str] = []
    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "").strip()
    if unsplash_key:
        try:
            resp = requests.get(
                "https://api.unsplash.com/search/photos",
                params={"query": query, "per_page": 3, "orientation": "portrait"},
                headers={"Authorization": f"Client-ID {unsplash_key}"},
                timeout=8,
            )
            if resp.status_code == 200:
                for item in resp.json().get("results", []):
                    regular = (item.get("urls") or {}).get("regular")
                    if regular:
                        urls.append(str(regular))
        except requests.RequestException:
            pass

    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not urls and pexels_key:
        try:
            resp = requests.get(
                "https://api.pexels.com/v1/search",
                params={"query": query, "per_page": 3, "orientation": "portrait"},
                headers={"Authorization": pexels_key},
                timeout=8,
            )
            if resp.status_code == 200:
                for item in resp.json().get("photos", []):
                    large = (item.get("src") or {}).get("large")
                    if large:
                        urls.append(str(large))
        except requests.RequestException:
            pass

    return urls


def prepare_image_data_uris(
    candidate_urls: list[str] | None,
    *,
    fallback_query: str = "warm sunlight nature",
    max_images: int = 5,
) -> list[str]:
    """기사 이미지 후보를 내려받아 base64 data URI 목록을 만듭니다."""
    uris: list[str] = []
    seen_urls: set[str] = set()
    urls = list(candidate_urls or [])

    if not urls:
        urls = _fetch_optional_free_stock_urls(fallback_query)

    for url in urls:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        data_uri = download_image_as_data_uri(url)
        if data_uri:
            uris.append(data_uri)
            logger.info("기사 이미지 임베드 준비 완료 (%d/%d): %s", len(uris), max_images, url)
            if len(uris) >= max_images:
                break

    if not uris:
        stock_urls = _fetch_optional_free_stock_urls(fallback_query)
        for url in stock_urls:
            data_uri = download_image_as_data_uri(url)
            if data_uri:
                uris.append(data_uri)
                if len(uris) >= max_images:
                    break

    if not uris:
        logger.info("사용 가능한 외부 이미지가 없어 내장 SVG 비주얼 fallback을 사용합니다.")

    return uris


def build_fallback_svg_uri(theme: str, accent_color: str, slide_number: int) -> str:
    """이미지 부재·실패 시 깨지지 않는 감성적인 SVG 패턴 배경 data URI를 생성합니다."""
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
    """마지막 CTA/출처 슬라이드 전용 미니멀 배경 SVG (본문 이미지 풀과 완전 분리)."""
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


def _sanitize_slide_for_render(slide: object) -> dict[str, object]:
    """템플릿 렌더링 직전 모든 슬라이드 텍스트에서 \n, /n, 마크다운 등을 한 번 더 제거합니다."""
    body_raw = getattr(slide, "body_lines", None) or []
    return {
        "slide_number": getattr(slide, "slide_number", 1),
        "layout_type": getattr(slide, "layout_type", "body"),
        "badge": clean_display_text(getattr(slide, "badge", "")),
        "headline": clean_display_text(getattr(slide, "headline", "")),
        "subheadline": clean_display_text(getattr(slide, "subheadline", "")),
        "body_lines": [line for line in (clean_display_text(x) for x in body_raw) if line],
        "highlight_quote": clean_display_text(getattr(slide, "highlight_quote", "")),
        "emoji": str(getattr(slide, "emoji", "") or "").strip(),
        "footer_note": clean_display_text(getattr(slide, "footer_note", "")),
    }


def _sanitize_payload_for_render(payload: object) -> dict[str, object]:
    """템플릿 렌더링 직전 payload 메타 텍스트를 이중 정제합니다 (source_url은 보존)."""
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


def render_slides_html(
    payload: CardNewsPayload,
    template_path: Path,
    *,
    date_str: str,
    image_data_uris: list[str] | None = None,
    account_handle: str | None = None,
    channel_name: str | None = None,
) -> list[str]:
    """카드뉴스 payload + 이미지 data URI를 Jinja2 템플릿에 주입해 슬라이드별 HTML을 반환합니다."""
    if not template_path.exists():
        raise FileNotFoundError(f"카드뉴스 템플릿을 찾을 수 없습니다: {template_path}")

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_path.name)

    handle, channel = resolve_brand_settings(
        account_handle=account_handle,
        channel_name=channel_name,
    )
    handle = clean_display_text(handle)
    channel = clean_display_text(channel)
    safe_payload = _sanitize_payload_for_render(payload)
    total_slides = len(payload.slides)
    available_images = list(image_data_uris or [])
    rendered_pages: list[str] = []

    hero_image = available_images[0] if available_images else None
    body_pool = available_images[1:] if len(available_images) >= 2 else []
    body_cursor = 0

    for idx, slide in enumerate(payload.slides):
        safe_slide = _sanitize_slide_for_render(slide)
        layout = str(safe_slide["layout_type"])
        slide_no = int(safe_slide["slide_number"])
        theme_str = str(safe_payload["theme"])
        accent_str = str(safe_payload["accent_color"])

        if layout == "cover":
            if hero_image:
                slide_img = hero_image
                is_fallback_img = False
                mapping_label = "hero_image (표지 대표)"
            else:
                slide_img = build_fallback_svg_uri(theme_str, accent_str, slide_no)
                is_fallback_img = True
                mapping_label = "svg_fallback (표지)"
            crop_pos, zoom_transform = CROP_PRESETS[0]
        elif layout == "cta":
            # 마지막 장(CTA/출처)은 본문 이미지 풀과 완전히 분리된 전용 미니멀 배경 사용
            slide_img = build_cta_svg_uri(theme_str, accent_str)
            is_fallback_img = True
            crop_pos, zoom_transform = ("center center", "scale(1.0)")
            mapping_label = "cta_dedicated_svg (출처 슬라이드 전용)"
        else:
            # 본문 슬라이드: 검증된 본문 사진 우선 -> 부족 시 대표 사진의 다른 크롭/줌 프리셋 사용
            if body_cursor < len(body_pool):
                slide_img = body_pool[body_cursor]
                is_fallback_img = False
                mapping_label = f"body_image[{body_cursor}]"
                crop_pos, zoom_transform = CROP_PRESETS[1 + (body_cursor % (len(CROP_PRESETS) - 1))]
            elif hero_image:
                slide_img = hero_image
                is_fallback_img = False
                mapping_label = f"hero_image_recrop[{body_cursor}]"
                crop_pos, zoom_transform = CROP_PRESETS[1 + (body_cursor % (len(CROP_PRESETS) - 1))]
            else:
                slide_img = build_fallback_svg_uri(theme_str, accent_str, slide_no)
                is_fallback_img = True
                mapping_label = f"svg_fallback (본문 {body_cursor + 1})"
                crop_pos, zoom_transform = CROP_PRESETS[0]
            body_cursor += 1

        logger.info("[이미지 매핑] 슬라이드 %d (%s) -> %s", slide_no, layout, mapping_label)
        html = template.render(
            slide=safe_slide,
            payload=safe_payload,
            total_slides=total_slides,
            date_str=date_str,
            account_handle=handle,
            channel_name=channel,
            theme=payload.theme,
            accent_color=payload.accent_color,
            slide_image_uri=slide_img,
            is_fallback_image=is_fallback_img,
            image_position=crop_pos,
            image_transform=zoom_transform,
        )
        rendered_pages.append(html)

    return rendered_pages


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
    """각 슬라이드를 Playwright Chromium으로 1080x1350 JPEG 이미지로 저장합니다."""
    from playwright.sync_api import sync_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    image_data_uris = prepare_image_data_uris(
        image_urls,
        fallback_query=payload.category_tag or "warm sunlight nature",
    )

    html_pages = render_slides_html(
        payload=payload,
        template_path=template_path,
        date_str=date_str,
        image_data_uris=image_data_uris,
        account_handle=account_handle,
        channel_name=channel_name,
    )

    saved_paths: list[Path] = []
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
            for idx, html in enumerate(html_pages, start=1):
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
                logger.info("슬라이드 이미지 저장 완료: %s", image_path)
        finally:
            context.close()
            browser.close()

    return saved_paths
