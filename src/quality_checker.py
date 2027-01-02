"""카드뉴스 텍스트·이미지 최종 자동 품질 검증(QA) 게이트 모듈 ($0, 표준 라이브러리 기반)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from src.image_renderer import get_image_dimensions

logger = logging.getLogger(__name__)

EXPECTED_WIDTH = 1080
EXPECTED_HEIGHT = 1350
MIN_JPEG_BYTES = 15 * 1024  # 15KB 미만 손상/빈 이미지 차단
MAX_CAPTION_LENGTH = 2200

_LITERAL_SLASH_N_RE = re.compile(r"(?<![A-Za-z0-9])/n(?![A-Za-z0-9])", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[a-zA-Z/][^>]*>")
_HTML_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|nbsp|quot|apos|#\d+|#x[0-9a-fA-F]+);", re.IGNORECASE)
_MD_RE = re.compile(r"(\*\*|__|`)")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")

AI_CLICHE_PATTERNS: tuple[str, ...] = (
    "놀랍게도",
    "마법 같은",
    "그야말로",
    "가슴이 뭉클해지는",
    "되어졌습니다",
    "에 의해",
    "따뜻한 기적",
    "여러분도",
    "함을 보였습니다",
)


@dataclass(slots=True)
class QAIssue:
    level: Literal["WARN", "FAIL"]
    category: str
    slide: int | None
    message: str


@dataclass(slots=True)
class QAReport:
    status: Literal["PASS", "WARN", "FAIL"]
    date: str
    checked_at: str
    fail_count: int
    warn_count: int
    slide_count: int
    polished: bool
    issues: list[QAIssue] = field(default_factory=list)
    slide_stats: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "date": self.date,
            "checked_at": self.checked_at,
            "summary": {
                "fail_count": self.fail_count,
                "warn_count": self.warn_count,
                "slide_count": self.slide_count,
                "polished": self.polished,
            },
            "issues": [asdict(i) for i in self.issues],
            "slide_stats": self.slide_stats,
        }


def _str_to_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def _find_forbidden_tokens(text: str, *, allow_real_newline: bool = False) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    if "\\n" in text or "\\r" in text or "\\t" in text:
        found.append("리터럴 이스케이프(\\n/\\r/\\t)")
    if not allow_real_newline and any(ch in text for ch in ("\n", "\r", "\t")):
        found.append("제어 개행/탭 문자")
    if allow_real_newline and any(ch in text for ch in ("\r", "\t")):
        found.append("캐리지리턴/탭 문자")
    if _LITERAL_SLASH_N_RE.search(text):
        found.append("리터럴 /n")
    if _HTML_TAG_RE.search(text):
        found.append("HTML 태그")
    if _HTML_ENTITY_RE.search(text):
        found.append("HTML 엔티티")
    if _MD_RE.search(text):
        found.append("마크다운 기호(**/__/` )")
    ctrl_re = _CTRL_KEEP_NL_RE if allow_real_newline else _CTRL_ALL_RE
    if ctrl_re.search(text):
        found.append("보이지 않는 제어문자")
    return found


def _check_text_quality(payload: dict[str, Any], issues: list[QAIssue]) -> None:
    slides = payload.get("slides") or []
    total = len(slides)
    if not (5 <= total <= 6):
        issues.append(QAIssue("FAIL", "structure", None, f"슬라이드 장수가 5~6장(표지 1 + 본문 4~5, CTA 없음) 범위를 벗어났습니다 (현재: {total}장)"))

    if slides:
        if slides[0].get("layout_type") != "cover":
            issues.append(QAIssue("FAIL", "structure", 1, "첫 번째 슬라이드는 layout_type='cover'여야 합니다."))
        for idx in range(1, total):
            layout_val = slides[idx].get("layout_type")
            if layout_val == "cta":
                issues.append(QAIssue("FAIL", "structure", idx + 1, "CTA/출처 전용 슬라이드는 허용되지 않습니다 (제거 필요)."))
            elif layout_val != "body":
                issues.append(QAIssue("FAIL", "structure", idx + 1, "표지 외 슬라이드는 모두 layout_type='body'여야 합니다."))

    # 메타 텍스트 금지 토큰 검사
    for meta_key in ("topic_title", "source_name", "original_title", "published_date", "source_domain"):
        val = str(payload.get(meta_key, "") or "")
        bad = _find_forbidden_tokens(val)
        if bad:
            issues.append(QAIssue("FAIL", "text_sanitize", None, f"{meta_key}에 금지 토큰 잔여: {', '.join(bad)}"))

    # 출처 표기 검사: 인스타그램 caption 내 source_name 포함 여부 확인
    src_name = str(payload.get("source_name", "") or "").strip()
    caption_check = str(payload.get("caption", "") or "")
    if not src_name:
        issues.append(QAIssue("FAIL", "source_attribution", None, "메타데이터에 source_name이 비어 있습니다."))
    elif src_name not in caption_check:
        issues.append(QAIssue("FAIL", "source_attribution", None, f"인스타그램 caption에 출처명('{src_name}')이 포함되어 있지 않습니다."))

    # 슬라이드별 텍스트 검사
    ai_hits_seen: set[str] = set()
    for idx, slide in enumerate(slides, start=1):
        layout = str(slide.get("layout_type", "body"))
        headline = str(slide.get("headline", "") or "")
        subheadline = str(slide.get("subheadline", "") or "")
        badge = str(slide.get("badge", "") or "")
        quote = str(slide.get("highlight_quote", "") or "")
        footer_note = str(slide.get("footer_note", "") or "")
        body_lines = [str(x) for x in (slide.get("body_lines") or [])]

        if not headline.strip():
            issues.append(QAIssue("FAIL", "text_empty", idx, "제목(headline)이 비어 있습니다."))
        elif len(headline.strip()) < 4:
            issues.append(QAIssue("WARN", "text_length", idx, f"제목이 지나치게 짧습니다 ({len(headline.strip())}자)"))
        elif len(headline.strip()) > 65:
            issues.append(QAIssue("WARN", "text_overflow", idx, f"제목이 길어 레이아웃 넘침 위험 ({len(headline.strip())}자 > 65자)"))

        if layout == "body" and not any(line.strip() for line in body_lines):
            issues.append(QAIssue("FAIL", "text_empty", idx, "본문 슬라이드의 body_lines가 비어 있습니다."))

        if len(subheadline.strip()) > 110:
            issues.append(QAIssue("WARN", "text_overflow", idx, f"subheadline 길이 초과 위험 ({len(subheadline.strip())}자 > 110자)"))

        for li, line in enumerate(body_lines, start=1):
            if len(line.strip()) > 95:
                issues.append(QAIssue("WARN", "text_overflow", idx, f"본문 {li}번째 줄이 깁니다 ({len(line.strip())}자 > 95자)"))

        combined_fields = [
            ("badge", badge),
            ("headline", headline),
            ("subheadline", subheadline),
            ("highlight_quote", quote),
            ("footer_note", footer_note),
            *[("body_lines", bl) for bl in body_lines],
        ]
        for fname, fval in combined_fields:
            bad = _find_forbidden_tokens(fval)
            if bad:
                issues.append(QAIssue("FAIL", "text_sanitize", idx, f"{fname} 금지 토큰 잔여: {', '.join(bad)}"))
            for cliche in AI_CLICHE_PATTERNS:
                if cliche in fval and cliche not in ai_hits_seen:
                    ai_hits_seen.add(cliche)
                    issues.append(QAIssue("WARN", "style_ai_tone", idx, f"AI 티 표현 감지: '{cliche}'"))

    # 캡션 검사
    caption = str(payload.get("caption", "") or "")
    if not caption.strip():
        issues.append(QAIssue("WARN", "caption", None, "인스타그램 캡션이 비어 있습니다."))
    elif len(caption) > MAX_CAPTION_LENGTH:
        issues.append(QAIssue("FAIL", "caption", None, f"캡션이 인스타그램 2,200자 제한을 초과했습니다 ({len(caption)}자)"))

    bad_cap = _find_forbidden_tokens(caption, allow_real_newline=True)
    if bad_cap:
        issues.append(QAIssue("FAIL", "caption_sanitize", None, f"캡션 금지 토큰 잔여: {', '.join(bad_cap)}"))


def _check_images(
    output_dir: Path,
    meta: dict[str, Any],
    issues: list[QAIssue],
    strict_images: bool,
) -> list[dict[str, Any]]:
    payload = meta.get("payload") or {}
    slides = payload.get("slides") or []
    slide_files: list[str] = list(meta.get("slide_files") or [])
    src_records: list[dict[str, Any]] = list(meta.get("slide_image_sources") or [])
    src_by_slide = {int(r.get("slide_number", 0)): r for r in src_records}

    stats: list[dict[str, Any]] = []
    body_hashes: dict[str, int] = {}
    non_cta_total = 0
    non_cta_svg_fallback = 0

    if len(slide_files) != len(slides):
        issues.append(
            QAIssue("FAIL", "image_count", None, f"슬라이드 수({len(slides)})와 이미지 파일 수({len(slide_files)}) 불일치")
        )

    for idx, slide in enumerate(slides, start=1):
        layout = str(slide.get("layout_type", "body"))
        filename = slide_files[idx - 1] if idx - 1 < len(slide_files) else f"slide_{idx:02d}.jpg"
        img_path = output_dir / filename
        src_meta = src_by_slide.get(idx, {})
        img_source = str(src_meta.get("image_source", "unknown"))

        if layout in ("cover", "body"):
            non_cta_total += 1
            if img_source == "cta_dedicated_svg":
                issues.append(QAIssue("FAIL", "image_mapping", idx, f"{layout} 슬라이드에 cta_dedicated_svg가 잘못 매핑되었습니다."))
            if img_source == "svg_fallback":
                non_cta_svg_fallback += 1

        img_reason = str(src_meta.get("image_reason", ""))
        stat: dict[str, Any] = {
            "slide_number": idx,
            "layout": layout,
            "file": filename,
            "image_source": img_source,
            "image_reason": img_reason,
            "exists": img_path.exists(),
            "size_bytes": 0,
            "dimensions": "",
            "sha256_short": "",
        }

        if not img_path.exists():
            issues.append(QAIssue("FAIL", "image_missing", idx, f"이미지 파일 없음: {filename}"))
            stats.append(stat)
            continue

        data = img_path.read_bytes()
        stat["size_bytes"] = len(data)
        digest = hashlib.sha256(data).hexdigest()
        stat["sha256_short"] = digest[:10]

        if len(data) < MIN_JPEG_BYTES:
            issues.append(QAIssue("FAIL", "image_corrupt", idx, f"파일 용량이 너무 작습니다 ({len(data):,} bytes < 15KB)"))

        if not data.startswith(b"\xff\xd8\xff"):
            issues.append(QAIssue("FAIL", "image_format", idx, f"유효한 JPEG 시그니처(FF D8 FF)가 아닙니다: {filename}"))
        else:
            dims = get_image_dimensions(data)
            if dims is None:
                issues.append(QAIssue("WARN", "image_dims", idx, f"JPEG 해상도 헤더를 파싱하지 못했습니다: {filename}"))
            else:
                w, h = dims
                stat["dimensions"] = f"{w}x{h}"
                if (w, h) != (EXPECTED_WIDTH, EXPECTED_HEIGHT):
                    issues.append(
                        QAIssue("FAIL", "image_dims", idx, f"해상도 불일치: {w}x{h} (필수: {EXPECTED_WIDTH}x{EXPECTED_HEIGHT})")
                    )

        if layout == "body" and img_source != "hero_recrop":
            if digest in body_hashes:
                issues.append(
                    QAIssue("WARN", "image_duplicate", idx, f"본문 슬라이드 {body_hashes[digest]}번과 완전히 동일한 이미지 파일 해시 중복")
                )
            else:
                body_hashes[digest] = idx

        stats.append(stat)

    if non_cta_total > 0 and non_cta_svg_fallback == non_cta_total:
        level: Literal["WARN", "FAIL"] = "FAIL" if strict_images else "WARN"
        issues.append(
            QAIssue(level, "image_fallback_all", None, "모든 표지/본문 슬라이드가 svg_fallback으로 생성되었습니다.")
        )

    return stats


def _format_summary_table(report: QAReport) -> str:
    lines = [
        "",
        "======================================================================",
        f"[QA 최종 품질 검증] 상태: {report.status} | FAIL={report.fail_count} | WARN={report.warn_count} | 윤문={report.polished}",
        "----------------------------------------------------------------------",
        "번호 | 역할   | 파일          | 해상도    | 크기(KB) | 이미지 소스",
        "----------------------------------------------------------------------",
    ]
    for s in report.slide_stats:
        kb = s["size_bytes"] / 1024 if s["size_bytes"] else 0.0
        dims = s["dimensions"] or "N/A"
        lines.append(
            f" {s['slide_number']:02d}  | {s['layout']:<6} | {s['file']:<13} | {dims:<9} | {kb:7.1f}  | {s['image_source']}"
        )
    if report.issues:
        lines.append("----------------------------------------------------------------------")
        for issue in report.issues:
            slide_label = f"S{issue.slide:02d}" if issue.slide else "ALL"
            lines.append(f"[{issue.level}] ({slide_label}/{issue.category}) {issue.message}")
    lines.append("======================================================================")
    return "\n".join(lines)


def run_quality_check(
    output_dir: Path,
    meta: dict[str, Any],
    *,
    tz_name: str = "Asia/Seoul",
    strict_images: bool | None = None,
    save_report: bool = True,
) -> QAReport:
    """텍스트·이미지 최종 품질 검증을 실행하고 qa_report.json을 저장한 뒤 리포트를 반환합니다."""
    resolved_strict = (
        strict_images
        if strict_images is not None
        else _str_to_bool(os.getenv("QA_STRICT_IMAGES"), default=False)
    )
    payload = meta.get("payload") or {}
    issues: list[QAIssue] = []

    _check_text_quality(payload, issues)
    slide_stats = _check_images(output_dir, meta, issues, strict_images=resolved_strict)

    fail_count = sum(1 for i in issues if i.level == "FAIL")
    warn_count = sum(1 for i in issues if i.level == "WARN")
    status: Literal["PASS", "WARN", "FAIL"] = (
        "FAIL" if fail_count > 0 else ("WARN" if warn_count > 0 else "PASS")
    )

    report = QAReport(
        status=status,
        date=str(meta.get("date", output_dir.name)),
        checked_at=datetime.now(ZoneInfo(tz_name)).isoformat(),
        fail_count=fail_count,
        warn_count=warn_count,
        slide_count=len(payload.get("slides") or []),
        polished=bool(meta.get("polished", False)),
        issues=issues,
        slide_stats=slide_stats,
    )

    if save_report:
        output_dir.mkdir(parents=True, exist_ok=True)
        report_path = output_dir / "qa_report.json"
        report_path.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        logger.info("QA 리포트 저장 완료: %s", report_path)

    logger.info("%s", _format_summary_table(report))
    return report
