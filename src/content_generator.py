"""google-genai SDK(gemini-3.5-flash-lite) 2단계(초안+사람 에디터 윤문) 카드뉴스 생성 모듈."""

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

    slide_number: int = Field(ge=1, le=6, description="슬라이드 순번 (1부터 시작)")
    layout_type: Literal["cover", "body"] = Field(
        description="레이아웃 유형: 첫 장은 cover, 나머지 본문은 모두 body (cta 슬라이드 없음)"
    )
    badge: str = Field(
        default="",
        description="짧은 상단 카테고리/단계 라벨 (예: 오늘의 따뜻한 실화, 01, 마무리)",
    )
    headline: str = Field(
        description="모바일에서 한눈에 읽히는 핵심 제목 (18~34자 권장, \\n이나 /n 없는 평문)"
    )
    subheadline: str = Field(
        default="",
        description="표지/CTA 보조 문장 (1~2문장 이내, 평문)",
    )
    body_lines: list[str] = Field(
        default_factory=list,
        description="본문 문단 또는 핵심 줄 목록 (본문 슬라이드당 2~3줄, 각 줄 48자 이내 평문)",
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
    image_query: str = Field(
        default="",
        description="이 슬라이드 장면을 찾는 짧은 영문 검색 키워드 3~5단어 (예: rescue puppy warm blanket)",
    )
    image_prompt: str = Field(
        default="",
        description="이 슬라이드 분위기에 맞는 간단한 영문 사진 묘사 (텍스트 없는 자연스러운 사진 스타일)",
    )

    @field_validator("badge", "headline", "subheadline", "highlight_quote", "footer_note", mode="before")
    @classmethod
    def sanitize_text_fields(cls, v: object) -> str:
        return clean_display_text("" if v is None else str(v))

    @field_validator("image_query", "image_prompt", mode="before")
    @classmethod
    def sanitize_image_hints(cls, v: object) -> str:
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
    story_anchor_subject: str = Field(
        default="",
        description="전체 이야기의 핵심 주인공·사물·사건을 나타내는 영문 2~4단어 (예: golden retriever rescue, loggerhead sea turtle)",
    )
    story_visual_style: str = Field(
        default="warm natural documentary photography",
        description="전체 카드가 공유할 일관된 사진 톤/분위기 (영문)",
    )
    source_name: str = Field(description="원문 매체/기관명")
    source_url: str = Field(description="원문 기사 URL")
    original_title: str = Field(default="", description="원문 기사 제목")
    published_date: str = Field(default="", description="원문 발행일 (YYYY-MM-DD)")
    source_domain: str = Field(default="", description="원문 기사 도메인")
    category_tag: str = Field(description="짧은 카테고리 태그 (예: 동물 구조, 환경 회복, 오늘의 미담)")
    theme: Literal["dark", "light"] = Field(default="dark", description="카드 테마 (dark 또는 light)")
    accent_color: str = Field(default="#2563EB", description="포인트 컬러 HEX 코드")
    slides: list[SlideContent] = Field(
        min_length=5,
        max_length=6,
        description="총 5~6장 (표지 1장 + 본문 4~5장, cta 슬라이드 없음)",
    )
    caption: str = Field(description="인스타그램 본문 캡션 (따뜻한 톤, 3~5문장 + 출처 표기)")
    hashtags: list[str] = Field(
        min_length=5,
        max_length=12,
        description="#으로 시작하는 한글·영문 해시태그 목록 (공백 없이)",
    )

    @field_validator("topic_title", "story_anchor_subject", "story_visual_style", "source_name", "original_title", "category_tag", mode="before")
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
        # 혹시 구버전 cta 슬라이드가 섞여 들어온 경우 자동 제거
        filtered = [s for s in self.slides if str(s.layout_type) != "cta"]
        if filtered:
            self.slides = filtered
        total = len(self.slides)
        if not (5 <= total <= 6):
            raise ValueError(f"슬라이드는 5~6장(표지 1 + 본문 4~5, CTA 없음)이어야 합니다. (현재: {total}장)")
        self.slides[0].layout_type = "cover"
        for idx, slide in enumerate(self.slides, start=1):
            slide.slide_number = idx
            if idx > 1:
                slide.layout_type = "body"
        if self.source_url and not self.source_domain:
            self.source_domain = extract_domain(self.source_url)
        return self

    def full_caption(self) -> str:
        """인스타그램 업로드용 캡션 + 기사 출처 블록 + 해시태그 문자열을 합칩니다."""
        base = clean_caption_text(self.caption)
        src_name = clean_display_text(self.source_name)
        orig_title = clean_display_text(self.original_title or self.topic_title)
        pub_date = clean_display_text(self.published_date)
        src_line = f"출처: {src_name}" if src_name else ""
        if src_line and orig_title:
            src_line += f" · {orig_title}"
        if src_line and pub_date:
            src_line += f" ({pub_date})"
        if src_line and self.source_url:
            src_block = f"{src_line}\n{self.source_url.strip()}"
        else:
            src_block = src_line or self.source_url.strip()

        parts = [base] if base else []
        if src_block and (not src_name or src_name not in base):
            parts.append(src_block)
        tags_line = " ".join(self.hashtags)
        if tags_line and tags_line not in base:
            parts.append(tags_line)
        return "\n\n".join(parts)


DRAFT_SYSTEM_INSTRUCTION = """당신은 일상에 지친 사람들에게 따뜻하고 무해한 실화 소식을 전하는 인스타그램 카드뉴스 에디터입니다.

[작성 원칙]
1. 사실 기반(Hallucination 금지): 제공된 기사 제목·요약·스니펫에 있는 사실만 바탕으로 작성하세요. 원문에 없는 숫자, 날짜, 인물명, 대사를 지어내지 마세요.
2. 분량 및 구성: 정확히 5~6장으로 구성하세요 (마지막 CTA/출처 슬라이드는 만들지 않습니다).
   - 1번 슬라이드: `cover` (시선을 끄는 담백한 제목 + 짧은 소제목)
   - 2~N번 슬라이드: `body` (핵심 사건과 여운을 담백하게 들려주는 4~5장, 각 장 본문은 2~3줄로 간결하게)
3. 전체 스토리 중심 이미지 매칭 힌트:
   - `story_anchor_subject`에 전체 이야기의 핵심 주인공·사물·사건을 영문 2~4단어로 적으세요 (예: "golden retriever rescue").
   - `story_visual_style`에 전체 카드가 공유할 사진 톤을 영문으로 적으세요 (예: "warm natural documentary photography").
   - 모든 슬라이드의 `image_query`와 `image_prompt`는 **반드시 `story_anchor_subject`를 포함해** 같은 이야기의 흐름(발단→전개→전환→결말) 속 장면을 묘사하세요.
4. 절대 금지 서식: 표지 제목, 본문, 배지, 강조 문구, CTA 문구 안에 `\\n`, `/n`, `\\t`, 마크다운(`**`, `__`, 백틱), HTML 태그를 절대 넣지 말고 사람이 그대로 읽는 자연스러운 평문으로만 작성하세요.
5. 출처 표기: `source_name`과 `source_url`을 정확히 유지하고, 캡션 끝에도 출처를 자연스럽게 밝혀 주세요.
6. 해시태그: `#`으로 시작하는 관련 해시태그 6~10개를 공백 없이 생성하세요.
"""

POLISH_SYSTEM_INSTRUCTION = """당신은 10년 차 한국어 라이프스타일 매거진 에디터입니다.
아래 카드뉴스 초안 JSON을 **AI가 쓴 티가 전혀 나지 않고, 실제 사람이 조용히 건네는 글처럼** 자연스럽게 윤문해 주세요.

[윤문 원칙]
1. 팩트 불변: 기사 속 사실, 숫자, 날짜, 고유명사, 슬라이드 장수, `slide_number`, `layout_type`, `source_name`, `source_url`, `original_title`, `published_date`, `source_domain`, `story_anchor_subject`, `story_visual_style`, `image_query`, `image_prompt`는 절대 바꾸지 마세요.
2. AI 티 제거:
   - 과도한 감탄·미사여구 삭제: "놀랍게도", "마법 같은", "그야말로", "가슴이 뭉클해지는", "따뜻한 기적", "여러분도 ~해 보세요"
   - 번역투 피동·딱딱한 한자어 제거: "~되어졌습니다", "~에 의해", "~함을 보였습니다", "~을 통해"
   - 교과서식 삼단 나열과 기계적인 요약·교훈식 마무리를 담백한 일상 말투로 바꿉니다.
3. 문체 및 리듬:
   - 짧은 문장과 조금 긴 문장을 자연스럽게 섞고, 어미(~요, ~습니다, ~했죠, 명사형 등)를 단조롭지 않게 변주하세요.
   - 감동을 강요하지 말고 장면이 자연스럽게 남도록 절제해 주세요.
4. 절대 금지 서식: `\\n`, `/n`, `\\t`, 마크다운(`**`, `__`, 백틱), HTML 태그를 절대 넣지 말고 순수 평문으로만 반환하세요.
"""


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else stripped


def _lock_immutable_metadata(
    payload: CardNewsPayload,
    topic: TopicCandidate,
    theme: str,
    accent_color: str,
) -> CardNewsPayload:
    payload.theme = theme  # type: ignore[assignment]
    payload.accent_color = accent_color
    payload.source_name = clean_display_text(topic.source_name)
    payload.source_url = topic.url
    payload.original_title = clean_display_text(topic.title)
    payload.published_date = clean_display_text(topic.published_at[:10] if topic.published_at else "")
    payload.source_domain = extract_domain(topic.url)
    return payload


def _call_gemini_structured(
    client: genai.Client,
    model: str,
    system_instruction: str,
    prompt: str,
    temperature: float,
    max_retries: int = 3,
) -> CardNewsPayload:
    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=CardNewsPayload,
        temperature=temperature,
    )
    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            raw_text = response.text or ""
            if not raw_text.strip():
                raise ValueError("Gemini 응답 본문이 비어 있습니다.")
            return CardNewsPayload.model_validate_json(_strip_code_fence(raw_text))
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini 호출 실패 (model=%s, 시도 %d/%d): %s", model, attempt, max_retries, exc)
            if attempt < max_retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Gemini Structured Output 호출 실패: {last_error}") from last_error


def _polish_draft(
    client: genai.Client,
    model: str,
    draft: CardNewsPayload,
) -> CardNewsPayload:
    """Pass 2: AI 티를 없애고 사람이 쓴 매거진 문체로 다듬는 한국어 에디터 윤문 패스."""
    polish_prompt = f"""다음 카드뉴스 JSON 초안의 문장(headline, subheadline, body_lines, highlight_quote, footer_note, caption, topic_title)을 자연스러운 한국어 에디터 문체로 윤문해 주세요.

반드시 지킬 사항:
- 슬라이드 개수({len(draft.slides)}장), layout_type, image_query, image_prompt, 팩트, 숫자, 출처 정보는 그대로 유지하세요.
- `\\n`, `/n`, `**`, HTML 태그를 절대 넣지 마세요.

초안 JSON:
{draft.model_dump_json(indent=2)}
"""
    polished = _call_gemini_structured(
        client=client,
        model=model,
        system_instruction=POLISH_SYSTEM_INSTRUCTION,
        prompt=polish_prompt,
        temperature=0.72,
        max_retries=2,
    )
    if len(polished.slides) != len(draft.slides):
        raise ValueError(
            f"윤문 결과 슬라이드 수 불일치: 초안={len(draft.slides)}, 윤문={len(polished.slides)}"
        )

    # 스토리 앵커 및 이미지 검색 힌트가 바뀌거나 비어 있으면 초안 값으로 안전하게 복원
    polished.story_anchor_subject = draft.story_anchor_subject or polished.story_anchor_subject
    polished.story_visual_style = draft.story_visual_style or polished.story_visual_style
    for orig_s, pol_s in zip(draft.slides, polished.slides):
        pol_s.image_query = orig_s.image_query or pol_s.image_query
        pol_s.image_prompt = orig_s.image_prompt or pol_s.image_prompt
        pol_s.layout_type = orig_s.layout_type
        pol_s.slide_number = orig_s.slide_number

    return polished


def generate_card_news_with_status(
    topic: TopicCandidate,
    *,
    api_key: str | None = None,
    model: str | None = None,
    theme: str | None = None,
    accent_color: str | None = None,
    enable_polish: bool = True,
) -> tuple[CardNewsPayload, bool]:
    """2단계(초안 + 윤문)로 카드뉴스를 생성하고 (payload, polished_여부)를 반환합니다."""
    resolved_key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    if not resolved_key:
        raise ValueError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    resolved_model = (model or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)).strip() or DEFAULT_GEMINI_MODEL
    resolved_theme = (theme or os.getenv("CARD_THEME", "dark")).strip().lower()
    if resolved_theme not in ("dark", "light"):
        resolved_theme = "dark"
    resolved_accent = (accent_color or os.getenv("ACCENT_COLOR", "#2563EB")).strip()

    draft_prompt = f"""아래 실제 뉴스 소식을 바탕으로 한국어 인스타그램 카드뉴스(5~6장, CTA 슬라이드 없음)를 제작해 주세요.

- 원문 제목: {topic.title}
- 출처 매체: {topic.source_name}
- 원문 URL: {topic.url}
- 원문 언어: {topic.language}
- 발행 시각: {topic.published_at}
- 기사 요약/스니펫:
{topic.summary or "(요약 없음 - 제목과 출처만으로 담백하게 작성하고 불확실한 세부는 생략)"}

주의:
- 표지 제목, 소제목, 본문 문구에 `\\n`, `/n`, `\\t`, `**`, HTML 태그를 절대 넣지 말고 자연스러운 평문으로만 작성하세요.
- 각 슬라이드마다 장면에 어울리는 영문 `image_query`(3~5단어)와 `image_prompt`를 반드시 작성하세요.

요구 설정:
- theme: "{resolved_theme}"
- accent_color: "{resolved_accent}"
- source_name: "{topic.source_name}"
- source_url: "{topic.url}"
"""

    client = genai.Client(api_key=resolved_key)
    logger.info("Pass 1 - 카드뉴스 초안 생성 중 (%s)...", resolved_model)
    draft = _call_gemini_structured(
        client=client,
        model=resolved_model,
        system_instruction=DRAFT_SYSTEM_INSTRUCTION,
        prompt=draft_prompt,
        temperature=0.62,
        max_retries=3,
    )
    draft = _lock_immutable_metadata(draft, topic, resolved_theme, resolved_accent)

    if not enable_polish:
        return draft, False

    try:
        logger.info("Pass 2 - 한국어 에디터 윤문 패스 실행 중 (%s)...", resolved_model)
        polished = _polish_draft(client=client, model=resolved_model, draft=draft)
        polished = _lock_immutable_metadata(polished, topic, resolved_theme, resolved_accent)
        logger.info("윤문 완료: '%s' (%d장)", polished.topic_title, len(polished.slides))
        return polished, True
    except Exception as exc:
        logger.warning("윤문 패스 실패로 검증된 Pass 1 초안을 그대로 사용합니다: %s", exc)
        return draft, False


def generate_card_news(
    topic: TopicCandidate,
    *,
    api_key: str | None = None,
    model: str | None = None,
    theme: str | None = None,
    accent_color: str | None = None,
    enable_polish: bool = True,
) -> CardNewsPayload:
    """기존 인터페이스 호환용 wrapper."""
    payload, _ = generate_card_news_with_status(
        topic,
        api_key=api_key,
        model=model,
        theme=theme,
        accent_color=accent_color,
        enable_polish=enable_polish,
    )
    return payload


__all__ = [
    "CardNewsPayload",
    "DEFAULT_GEMINI_MODEL",
    "SlideContent",
    "clean_caption_text",
    "clean_display_text",
    "generate_card_news",
    "generate_card_news_with_status",
]
