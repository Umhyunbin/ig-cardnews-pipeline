"""카드뉴스 표시 텍스트 및 인스타그램 캡션 정제 유틸리티.

리터럴 \\n, /n, \\r, \\t, 마크다운 기호, HTML 태그/엔티티, 보이지 않는 제어문자를 제거하되
URL 및 정상 단어(/news, 24/7, A/B, and/or 등)는 안전하게 보호합니다.
"""

from __future__ import annotations

import html
import re

# URL 보호용 패턴
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
# HTML 태그 제거용 패턴
_HTML_TAG_RE = re.compile(r"<[^>]+>")
# 영문/숫자 경계가 아닌 리터럴 /n (예: '오늘의 /n 따뜻한', '끝./n다음' 제거, '/news' 보호)
_LITERAL_SLASH_N_RE = re.compile(r"(?<![A-Za-z0-9])/n(?![A-Za-z0-9])", re.IGNORECASE)
# 보이지 않는 제어문자 (\n 제외 / 포함)
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
# 마크다운 강조 기호 (**, __, `)
_MD_RE = re.compile(r"(\*\*|__|`)")


def _protect_urls(text: str) -> tuple[str, list[str]]:
    urls: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        idx = len(urls)
        urls.append(match.group(0))
        return f"⟪URLPLACEHOLDER{idx}⟫"

    return _URL_RE.sub(_repl, text), urls


def _restore_urls(text: str, urls: list[str]) -> str:
    for idx, url in enumerate(urls):
        text = text.replace(f"⟪URLPLACEHOLDER{idx}⟫", url)
    return text


def clean_display_text(value: str | None) -> str:
    """카드뉴스 슬라이드 표시용 평문 정제 (줄바꿈/이스케이프/마크다운/HTML 모두 정리)."""
    if not value:
        return ""

    text = str(value)
    text, urls = _protect_urls(text)

    # 1) HTML 엔티티 디코딩 + NBSP 치환 + HTML 태그 제거
    text = html.unescape(text).replace("\xa0", " ")
    text = _HTML_TAG_RE.sub(" ", text)

    # 2) 리터럴 이스케이프(\n, \r, \t) 및 실제 개행/탭 치환
    text = (
        text.replace("\\r\\n", " ")
        .replace("\\n", " ")
        .replace("\\r", " ")
        .replace("\\t", " ")
        .replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("\t", " ")
    )

    # 3) 리터럴 /n 정밀 제거 (/news, 24/7 등은 보호)
    text = _LITERAL_SLASH_N_RE.sub(" ", text)

    # 4) 마크다운 강조/백틱 및 제어문자 제거
    text = _MD_RE.sub("", text)
    text = _CTRL_ALL_RE.sub("", text)

    # 5) URL 복원 및 연속 공백 정리
    text = _restore_urls(text, urls)
    return re.sub(r"[ \t\f\v]+", " ", text).strip()


def clean_caption_text(value: str | None) -> str:
    """인스타그램 캡션 정제 (실제 줄바꿈은 유지하고, \\n·/n·마크다운·제어문자만 제거)."""
    if not value:
        return ""

    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text, urls = _protect_urls(text)

    text = html.unescape(text).replace("\xa0", " ")
    text = _HTML_TAG_RE.sub(" ", text)

    text = (
        text.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\r", " ")
        .replace("\\t", " ")
        .replace("\t", " ")
    )
    text = _LITERAL_SLASH_N_RE.sub("\n", text)

    text = _MD_RE.sub("", text)
    text = _CTRL_KEEP_NL_RE.sub("", text)

    # 줄별 공백 정리 및 3줄 이상 연속 빈 줄 -> 2줄로 축소
    lines = [re.sub(r" {2,}", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)

    text = _restore_urls(text, urls)
    return text.strip()
