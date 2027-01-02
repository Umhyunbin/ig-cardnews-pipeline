"""Jinja2 HTML 렌더링 및 Playwright Chromium 기반 1080x1350 JPEG 캡처 모듈.

기본 이미지 엔진: Nano Banana 2.1 (gemini-nano-banana-2.1) + 참조 이미지 체이닝
  - 표지(Slide 1): story_anchor_subject + story_visual_style + image_prompt 로 세로 비주얼 생성
  - 본문(Slide 2~N): Slide 1 원본 바이트를 참조 이미지(Part.from_bytes)로 전달해 주인공·색감·화풍 일관성 유지
  - 안전 fallback: 오류·크레딧 소진·비활성화 시 기존 Story-Cohesive 무료 경로(article_og -> article_body -> hero_recrop -> svg_fallback)
"""

from __future__ import annotations

import base64
import logging
import os
import re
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

TEMPLATE_VERSION = "2027-01-02-fullbleed-v4-nb21"
DEFAULT_IMAGE_MODEL = "gemini-nano-banana-2.1"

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

CROP_PRESETS: tuple[tuple[str, str], ...] = (
    ("center 42%", "scale(1.01)"),
    ("center 28%", "scale(1.08)"),
    ("30% center", "scale(1.12)"),
    ("70% center", "scale(1.10)"),
    ("center 72%", "scale(1.08)"),
    ("42% 38%", "scale(1.14)"),
)


def _str_to_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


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
        return False
    return max(w / h, h / w) <= MAX_ASPECT_RATIO


def download_image_as_data_uri(url: str, timeout: int = 12) -> str | None:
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
    except requests.RequestException:
        return None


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


def _extract_inline_image_bytes(response: Any) -> tuple[bytes, str] | None:
    """google-genai 응답에서 inline_data 이미지 바이트와 MIME 타입을 안전하게 추출합니다."""
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            inline = getattr(part, "inline_data", None)
            if inline is None:
                continue
            raw = getattr(inline, "data", None)
            if not raw:
                continue
            mime = str(getattr(inline, "mime_type", None) or "image/png")
            if isinstance(raw, str):
                return base64.b64decode(raw), mime
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw), mime
    return None


def generate_nb21_image(
    prompt: str,
    *,
    reference_bytes: bytes | None = None,
    reference_mime: str = "image/png",
    api_key: str | None = None,
    model: str | None = None,
) -> tuple[bytes, str] | None:
    """Nano Banana 2.1 (gemini-nano-banana-2.1)로 순수 이미지를 생성합니다 (참조 이미지 체이닝 지원)."""
    resolved_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not resolved_key:
        logger.warning("[NB2.1] GEMINI_API_KEY가 없어 이미지 생성을 건너뜁니다.")
        return None

    resolved_model = (model or os.getenv("IMAGE_MODEL", DEFAULT_IMAGE_MODEL)).strip() or DEFAULT_IMAGE_MODEL

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=resolved_key)
    contents: list[Any] = []
    if reference_bytes:
        contents.append(types.Part.from_bytes(data=reference_bytes, mime_type=reference_mime))
        full_prompt = (
            "Keep the exact same main character(s), lighting, color palette, and artistic style "
            f"as the reference image. Now depict this next scene of the same story: {prompt}. "
            "Vertical 4:5 portrait framing. No text, no words, no letters, no captions, no watermark."
        )
    else:
        full_prompt = (
            f"{prompt}. Vertical 4:5 portrait framing. "
            "Cinematic warm editorial photography. No text, no words, no letters, no captions, no watermark."
        )
    contents.append(full_prompt)

    config = types.GenerateContentConfig(
        response_modalities=["IMAGE"],
        image_config=types.ImageConfig(aspect_ratio="3:4"),
    )

    response = client.models.generate_content(
        model=resolved_model,
        contents=contents,
        config=config,
    )
    extracted = _extract_inline_image_bytes(response)
    if not extracted:
        raise ValueError("응답에 inline_data 이미지가 포함되지 않았습니다.")
    return extracted


def build_fallback_svg_uri(theme: str, accent_color: str, slide_number: int) -> str:
    is_light = theme == "light"
    bg_a = "#EFF6FF" if is_light else "#0F172A"
    bg_b = "#DBEAFE" if is_light else "#1E293B"
    orb_opacity = "0.24" if is_light else "0.34"
    ring_color = "#1D4ED8" if is_light else "#93C5FD"
    shift_x = 180 + (slide_number * 95) % 620
    shift_y = 220 + (slide_number * 85) % 320

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 1350" width="1080" height="1350">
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
      <rect width="1080" height="1350" fill="url(#g)"/>
      <circle cx="{shift_x}" cy="{shift_y}" r="360" fill="url(#orb1)"/>
      <circle cx="{1080 - shift_x}" cy="{980 - shift_y}" r="310" fill="url(#orb2)"/>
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
        "story_anchor_subject": clean_display_text(getattr(payload, "story_anchor_subject", "")),
        "story_visual_style": clean_display_text(getattr(payload, "story_visual_style", "")),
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
    enable_image_gen: bool | None = None,
    max_generated_images: int | None = None,
) -> list[tuple[str, bool, str, str, str, str]]:
    """각 슬라이드별 (image_uri, is_fallback, source_tag, crop_pos, zoom, reason)를 반환합니다."""
    theme_str = str(getattr(payload, "theme", "dark") or "dark")
    accent_str = str(getattr(payload, "accent_color", "#2563EB") or "#2563EB")
    anchor_subject = clean_display_text(getattr(payload, "story_anchor_subject", ""))
    visual_style = clean_display_text(getattr(payload, "story_visual_style", "")) or "warm natural documentary photography"

    gen_enabled = (
        enable_image_gen
        if enable_image_gen is not None
        else _str_to_bool(os.getenv("IMAGE_GEN_ENABLED"), default=True)
    )
    max_gen = (
        max_generated_images
        if max_generated_images is not None
        else int(os.getenv("MAX_GENERATED_IMAGES", "6"))
    )

    active_slides = [s for s in payload.slides if str(getattr(s, "layout_type", "body")) != "cta"]
    generated_count = 0
    ref_bytes: bytes | None = None
    ref_mime = "image/png"

    hero_fallback_uri: str | None = article_images[0] if article_images else None
    body_pool: list[str] = article_images[1:] if len(article_images) >= 2 else []
    body_cursor = 0

    resolved: list[tuple[str, bool, str, str, str, str]] = []
    for idx, slide in enumerate(active_slides):
        layout = str(getattr(slide, "layout_type", "body"))
        slide_no = int(getattr(slide, "slide_number", idx + 1))
        slide_prompt = clean_display_text(getattr(slide, "image_prompt", "")) or clean_display_text(
            getattr(slide, "headline", "")
        )
        scene_prompt = ", ".join(p for p in (anchor_subject, slide_prompt, visual_style) if p)

        # 1순위: Nano Banana 2.1 (표지는 원본 생성, 본문은 표지 이미지 참조 체이닝!)
        if gen_enabled and generated_count < max_gen and scene_prompt:
            try:
                is_chained = layout != "cover" and ref_bytes is not None
                result = generate_nb21_image(
                    scene_prompt,
                    reference_bytes=ref_bytes if is_chained else None,
                    reference_mime=ref_mime,
                )
                if result:
                    img_bytes, img_mime = result
                    generated_count += 1
                    data_uri = f"data:{img_mime};base64,{base64.b64encode(img_bytes).decode('ascii')}"
                    if layout == "cover":
                        ref_bytes = img_bytes
                        ref_mime = img_mime
                        hero_fallback_uri = data_uri
                        tag = "nano_banana_2.1"
                        reason = "표지 Nano Banana 2.1 신규 생성 (후속 슬라이드 참조 기준 이미지)"
                    else:
                        tag = "nano_banana_2.1_ref" if is_chained else "nano_banana_2.1"
                        reason = (
                            "Slide 1 참조 이미지 체이닝 기반 Nano Banana 2.1 연속 장면 생성"
                            if is_chained
                            else "Nano Banana 2.1 장면 생성"
                        )
                    resolved.append((data_uri, False, tag, "center 42%", "scale(1.01)", reason))
                    logger.info("[이미지 매핑] 슬라이드 %d (%s) -> %s | %s", slide_no, layout, tag, reason)
                    continue
            except Exception as exc:
                logger.warning(
                    "[이미지 매핑] 슬라이드 %d Nano Banana 2.1 생성 실패 → 무료 fallback 전환: %s",
                    slide_no,
                    exc,
                )

        # 2순위 (무료 안전 fallback): 원문 기사 사진 / hero_recrop / 내장 SVG
        crop_pos, zoom = CROP_PRESETS[idx % len(CROP_PRESETS)]
        if layout == "cover" and hero_fallback_uri:
            reason = "Nano Banana 미사용/실패 → 원문 기사 대표 사진 fallback"
            resolved.append((hero_fallback_uri, False, "article_og", crop_pos, zoom, reason))
            logger.info("[이미지 매핑] 슬라이드 %d (cover) -> article_og | %s", slide_no, reason)
        elif layout != "cover" and body_cursor < len(body_pool):
            uri = body_pool[body_cursor]
            reason = f"Nano Banana 미사용/실패 → 원문 기사 본문 사진[{body_cursor}] fallback"
            resolved.append((uri, False, "article_body", crop_pos, zoom, reason))
            logger.info("[이미지 매핑] 슬라이드 %d (body) -> article_body[%d] | %s", slide_no, body_cursor, reason)
            body_cursor += 1
        elif hero_fallback_uri:
            reason = f"스토리 일관성 유지를 위한 대표 사진 구도 변형(crop={crop_pos}, {zoom}) fallback"
            resolved.append((hero_fallback_uri, False, "hero_recrop", crop_pos, zoom, reason))
            logger.info("[이미지 매핑] 슬라이드 %d (%s) -> hero_recrop | %s", slide_no, layout, reason)
        else:
            uri = build_fallback_svg_uri(theme_str, accent_str, slide_no)
            reason = "사용 가능한 이미지가 없어 내장 SVG 배경 fallback"
            resolved.append((uri, True, "svg_fallback", "center center", "scale(1.0)", reason))
            logger.info("[이미지 매핑] 슬라이드 %d (%s) -> svg_fallback | %s", slide_no, layout, reason)

    return resolved


def render_slides_html(
    payload: CardNewsPayload,
    template_path: Path,
    *,
    date_str: str,
    image_data_uris: list[str] | None = None,
    resolved_visuals: list[tuple[str, bool, str, str, str, str]] | None = None,
) -> list[str]:
    if not template_path.exists():
        raise FileNotFoundError(f"카드뉴스 템플릿을 찾을 수 없습니다: {template_path}")

    raw_tpl = template_path.read_text(encoding="utf-8")
    m_ver = re.search(r"TEMPLATE_VERSION:\s*([^\s]+)", raw_tpl)
    detected_ver = m_ver.group(1) if m_ver else "unknown"
    logger.info("[렌더러] 템플릿 버전: %s (expected=%s, path=%s)", detected_ver, TEMPLATE_VERSION, template_path)

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_path.name)

    safe_payload = _sanitize_payload_for_render(payload)
    active_slides = [s for s in payload.slides if str(getattr(s, "layout_type", "body")) != "cta"]

    visuals = resolved_visuals or resolve_slide_visuals(
        payload,
        list(image_data_uris or []),
        enable_image_gen=False,
    )

    rendered_pages: list[str] = []
    for idx, slide in enumerate(active_slides):
        safe_slide = _sanitize_slide_for_render(slide)
        slide_img, is_fallback_img, source_tag, crop_pos, zoom_transform, _reason = visuals[idx]
        html = template.render(
            slide=safe_slide,
            payload=safe_payload,
            date_str=date_str,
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
    jpeg_quality: int = 92,
) -> tuple[list[Path], list[dict[str, Any]]]:
    from playwright.sync_api import sync_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    used_urls: set[str] = set()
    article_images = _download_article_images(image_urls, used_urls, max_images=6)
    visuals = resolve_slide_visuals(payload, article_images)
    html_pages = render_slides_html(
        payload=payload,
        template_path=template_path,
        date_str=date_str,
        resolved_visuals=visuals,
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
                    logger.debug("슬라이드 %d: networkidle 대기 초과", idx)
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
                        "image_reason": vis[5],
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
    jpeg_quality: int = 92,
) -> list[Path]:
    paths, _ = render_card_images_with_sources(
        payload=payload,
        output_dir=output_dir,
        template_path=template_path,
        date_str=date_str,
        image_urls=image_urls,
        jpeg_quality=jpeg_quality,
    )
    return paths
