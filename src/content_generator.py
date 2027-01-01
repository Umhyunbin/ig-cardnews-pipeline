"""google-genai SDK(gemini-3.5-flash-lite) 기반 카드뉴스 콘텐츠 Structured Output 생성 모듈."""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator, model_validator

from src.text_utils import clean_caption_text, clean_display_text
from src.topic_finder import TopicCandidate, extract_domain

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


class SlideContent(BaseModel):
    """단일 카드뉴스 슬라이드(1080x1350) 콘텐츠 스키마."""

    slide_number: int = Field(ge=1, le=7, description="슬라이드 순번 (1부터 시작)")
    layout_type: Literal["cover", "body", "cta"] = Field(
        description="레이아웃 유형: 첫 장은 cover, 본문은 body, 마지막 장은 cta"
    )
    badge: str = Field(
        default="",
        description="짧은 상단 카테고리/단계 라벨 (예: 오늘의 따뜻한 실화, 01, 마무리)",
    )
    headline: str = Field(
        description="모바일에서 한눈에 읽히는 핵심 제목 (18~36자 권장, \\n이나 /n 없는 자연스러운 평문)"
    )
    subheadline: str = Field(
        default="",
        description="표지/CTA 보조 문장 (1~2문장 이내, 평문)",
    )
    body_lines: list[str] = Field(
        default_factory=list,
        description="본문 문단 또는 핵심 줄 목록 (본문 슬라이드당 2~3줄, 각 줄은 50자 이내 평문)",
    )
    highlight_quote: str = Field(
        default="",
        description="강조 박스 문구 (선택, 한 문장 이내 평문)",
    )
    emoji: str = Field(
        default="",
        description="슬라이드 분위기를 살리는 이모지 1개 (선택)",
    )
    footer_note: str = Field(
        default="",
        description="하단 작은 출처/부연 메모 (선택, 평문)",
    )

    @field_validator("badge", "headline", "subheadline", "highlight_quote", "footer_note", mode="before")
    @classmethod
    def sanitize_text_fields(cls, v: object) -> str:
        return clean_display_text("" if v is None else str(v))

    @field_validator("body_lines", mode="before")
    @classmethod
    def sanitize_body_lines(cls, v: object) -> list[str]:
        if not isinstance(v, list):
            return []
        cleaned = [clean_display_text(str(item)) for item in v if item is not None]
        return [line for line in cleaned if line]


class CardNewsPayload(BaseModel):
    """Gemini가 Structured Output으로 반환하는 전체 카드뉴스 JSON 스키마."""

    topic_title: str = Field(description="카드뉴스 대표 한글 제목 (15~32자, 평문)")
    source_name: str = Field(description="원문 매체/기관명")
    source_url: str = Field(description="원문 기사 URL")
    original_title: str = Field(default="", description="원문 기사 제목")
    published_date: str = Field(default="", description="원문 발행일 (YYYY-MM-DD)")
    source_domain: str = Field(default="", description="원문 기사 도메인")
    category_tag: str = Field(description="짧은 카테고리 태그 (예: 동물 구조, 환경 회복, 오늘의 미담)")
    theme: Literal["dark", "light"] = Field(default="dark", description="카드 테마 (dark 또는 light)")
    accent_color: str = Field(default="#2563EB", description="포인트 컬러 HEX 코드")
    slides: list[SlideContent] = Field(
        min_length=6,
        max_length=7,
        description="총 6~7장 (표지 1장 + 본문 4~5장 + CTA 1장)",
    )
    caption: str = Field(description="인스타그램 본문 캡션 (따뜻한 톤, 3~5문장 + 출처 표기)")
    hashtags: list[str] = Field(
        min_length=5,
        max_length=12,
        description="#으로 시작하는 한글·영문 해시태그 목록 (공백 없이)",
    )

    @field_validator("topic_title", "source_name", "original_title", "category_tag", mode="before")
    @classmethod
    def sanitize_meta_text(cls, v: object) -> str:
        return clean_display_text("" if v is None else str(v))

    @field_validator("caption", mode="before")
    @classmethod
    def sanitize_caption(cls, v: object) -> str:
        return clean_caption_text("" if v is None else str(v))

    @field_validator("hashtags")
    @classmethod
    def normalize_hashtags(cls, tags: list[str]) -> list[str]:
        cleaned: list[str] = []
        for tag in tags:
            t = clean_display_text(tag).replace(" ", "")
            if not t:
                continue
            if not t.startswith("#"):
                t = f"#{t}"
            if t not in cleaned:
                cleaned.append(t)
        return cleaned

    @model_validator(mode="after")
    def validate_slide_structure(self) -> "CardNewsPayload":
        total = len(self.slides)
        if not (6 <= total <= 7):
            raise ValueError(f"슬라이드는 6~7장이어야 합니다. (현재: {total}장)")
        if self.slides[0].layout_type != "cover":
            self.slides[0].layout_type = "cover"
        if self.slides[-1].layout_type != "cta":
            self.slides[-1].layout_type = "cta"
        for idx, slide in enumerate(self.slides, start=1):
            slide.slide_number = idx
            if 1 < idx < total:
                slide.layout_type = "body"
        if self.source_url and not self.source_domain:
            self.source_domain = extract_domain(self.source_url)
        return self

    def full_caption(self) -> str:
        """인스타그램 업로드용 캡션 + 해시태그 문자열을 합칩니다."""
        tags_line = " ".join(self.hashtags)
        base = clean_caption_text(self.caption)
        if tags_line and tags_line not in base:
            return f"{base}\n\n{tags_line}"
        return base


SYSTEM_INSTRUCTION = """당신은 일상에 지친 사람들에게 따뜻하고 무해한 실화 소식을 전하는 인스타그램 카드뉴스 에디터입니다.

[작성 원칙]
1. 사실 기반(Hallucination 금지): 제공된 기사 제목·요약·스니펫에 있는 사실만 바탕으로 작성하세요. 원문에 없는 숫자, 날짜, 인물명, 대사를 지어내지 마세요.
2. 분량 및 구성: 정확히 6~7장으로 구성하세요.
   - 1번 슬라이드: `cover` (시선을 끄는 따뜻하고 담백한 제목 + 짧은 부제)
   - 2~(N-1)번 슬라이드: `body` (핵심 사건을 차근차근 들려주는 4~5장, 이미지가 함께 배치되므로 각 장 본문은 2~3줄로 간결하게)
   - 마지막 N번 슬라이드: `cta` (마음이 편안해지는 한 줄 여운 + 저장·공유·팔로우 유도)
3. 절대 금지 서식: 표지 제목, 본문, 배지, 강조 문구, CTA 문구 안에 `\\n`, `/n`, `\\t`, 마크다운(`**`, `__`, 백틱), HTML 태그를 절대 넣지 말고 사람이 그대로 읽는 자연스러운 평문으로만 작성하세요.
4. 가독성: 1080x1350 모바일 화면에서 이미지와 함께 편안하게 읽히도록 한 문장을 짧게 끊고, 잔잔하고 다정한 한국어 존댓말(~요, ~습니다)을 사용하세요.
5. 출처 표기: `source_name`과 `source_url`을 정확히 유지하고, 캡션 끝에도 출처를 자연스럽게 밝혀 주세요.
6. 해시태그: `#`으로 시작하는 관련 해시태그 6~10개를 공백 없이 생성하세요.
"""


def _strip_code_fence(text: str) -> str:
    """모델 응답에 드물게 포함된 마크다운 코드펜스를 제거합니다."""
    stripped = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else stripped


def generate_card_news(
    topic: TopicCandidate,
    *,
    api_key: str | None = None,
    model: str | None = None,
    theme: str | None = None,
    accent_color: str | None = None,
    max_retries: int = 3,
) -> CardNewsPayload:
    """선정된 뉴스 주제를 기반으로 카드뉴스 JSON을 생성합니다."""
    resolved_key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    if not resolved_key:
        raise ValueError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    resolved_model = (model or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)).strip() or DEFAULT_GEMINI_MODEL
    resolved_theme = (theme or os.getenv("CARD_THEME", "dark")).strip().lower()
    if resolved_theme not in ("dark", "light"):
        resolved_theme = "dark"
    resolved_accent = (accent_color or os.getenv("ACCENT_COLOR", "#2563EB")).strip()

    prompt = f"""아래 실제 뉴스 소식을 바탕으로 한국어 인스타그램 카드뉴스(6~7장)를 제작해 주세요.

- 원문 제목: {topic.title}
- 출처 매체: {topic.source_name}
- 원문 URL: {topic.url}
- 원문 언어: {topic.language}
- 발행 시각: {topic.published_at}
- 기사 요약/스니펫:
{topic.summary or "(요약 없음 - 제목과 출처만으로 담백하게 작성하고 불확실한 세부는 생략)"}

주의:
- 표지 제목, 본문, 배지, CTA 문구에 `\\n`, `/n`, `\\t`, `**`, HTML 태그를 절대 넣지 말고 자연스러운 평문으로만 작성하세요.

요구 설정:
- theme: "{resolved_theme}"
- accent_color: "{resolved_accent}"
- source_name: "{topic.source_name}"
- source_url: "{topic.url}"
"""

    client = genai.Client(api_key=resolved_key)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=CardNewsPayload,
        temperature=0.65,
    )

    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            logger.info("Gemini 호출 중 (%s, 시도 %d/%d)...", resolved_model, attempt, max_retries)
            response = client.models.generate_content(
                model=resolved_model,
                contents=prompt,
                config=config,
            )

            raw_text = response.text or ""
            if not raw_text.strip():
                raise ValueError("Gemini 응답 본문이 비어 있습니다.")

            payload = CardNewsPayload.model_validate_json(_strip_code_fence(raw_text))
            # 테마·포인트 컬러·원문 출처 메타는 실제 수집값으로 고정
            payload.theme = resolved_theme  # type: ignore[assignment]
            payload.accent_color = resolved_accent
            payload.source_name = clean_display_text(topic.source_name)
            payload.source_url = topic.url
            payload.original_title = clean_display_text(topic.title)
            payload.published_date = clean_display_text(topic.published_at[:10] if topic.published_at else "")
            payload.source_domain = extract_domain(topic.url)
            logger.info(
                "카드뉴스 생성 완료: '%s' (%d장)",
                payload.topic_title,
                len(payload.slides),
            )
            return payload
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini 생성 실패 (시도 %d/%d): %s", attempt, max_retries, exc)
            if attempt < max_retries:
                time.sleep(2 * attempt)

    raise RuntimeError(f"Gemini 카드뉴스 생성에 실패했습니다: {last_error}") from last_error


__all__ = [
    "CardNewsPayload",
    "DEFAULT_GEMINI_MODEL",
    "SlideContent",
    "clean_caption_text",
    "clean_display_text",
    "generate_card_news",
]
