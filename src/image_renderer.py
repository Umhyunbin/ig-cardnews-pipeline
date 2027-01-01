"""Jinja2 HTML 렌더링 및 Playwright Chromium 기반 1080x1350 JPEG 캡처 모듈."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, FileSystemLoader, select_autoescape

if TYPE_CHECKING:
    from src.content_generator import CardNewsPayload

logger = logging.getLogger(__name__)

SLIDE_WIDTH = 1080
SLIDE_HEIGHT = 1350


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


def render_slides_html(
    payload: CardNewsPayload,
    template_path: Path,
    *,
    date_str: str,
    account_handle: str | None = None,
    channel_name: str | None = None,
) -> list[str]:
    """카드뉴스 payload를 Jinja2 템플릿에 주입해 슬라이드별 HTML 문자열 리스트를 반환합니다."""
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
    total_slides = len(payload.slides)
    rendered_pages: list[str] = []

    for slide in payload.slides:
        html = template.render(
            slide=slide,
            payload=payload,
            total_slides=total_slides,
            date_str=date_str,
            account_handle=handle,
            channel_name=channel,
            theme=payload.theme,
            accent_color=payload.accent_color,
        )
        rendered_pages.append(html)

    return rendered_pages


def render_card_images(
    payload: CardNewsPayload,
    output_dir: Path,
    template_path: Path,
    *,
    date_str: str,
    account_handle: str | None = None,
    channel_name: str | None = None,
    jpeg_quality: int = 92,
) -> list[Path]:
    """각 슬라이드를 Playwright Chromium으로 1080x1350 JPEG 이미지로 저장합니다."""
    from playwright.sync_api import sync_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    html_pages = render_slides_html(
        payload=payload,
        template_path=template_path,
        date_str=date_str,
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
                # 폰트 CDN 로드 완료까지 대기 (오프라인/지연 시에도 타임아웃 후 시스템 폰트로 안전하게 렌더)
                page.set_content(html, wait_until="domcontentloaded", timeout=30000)
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    logger.debug("슬라이드 %d: networkidle 대기 초과 — 기본 폰트 폴백 가능", idx)

                try:
                    page.evaluate("() => document.fonts.ready")
                except Exception:
                    pass

                # 레이아웃 안정화를 위한 짧은 대기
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
