"""인스타그램 카드뉴스 자동 생성·업로드 파이프라인 메인 오케스트레이터.

실행 단계(--phase):
  - generate: 고유 run_id(docs/posts/YYYY-MM-DD-HHMMSS/) 생성 -> RSS 선정 -> Gemini 2단계(초안+윤문)
              -> 스토리 중심 이미지 매칭·렌더링 -> QA 검증 -> latest_run.json 기록
  - publish : latest_run.json 로드 -> 고유 URL HTTP 200 폴링(구버전 캐시 원천 차단) -> IG Carousel 발행 -> history.json 갱신
  - all     : 로컬 통합 실행 (DRY_RUN=true면 generate까지만 수행하고 업로드·이력 갱신 생략)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from src.content_generator import CardNewsPayload, generate_card_news_with_status
from src.ig_publisher import InstagramPublisher, wait_for_pages_urls
from src.image_renderer import render_card_images_with_sources
from src.quality_checker import run_quality_check
from src.topic_finder import extract_domain, load_history, select_best_topic

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
HISTORY_PATH = DATA_DIR / "history.json"
DOCS_POSTS_DIR = ROOT_DIR / "docs" / "posts"
LATEST_RUN_PATH = DOCS_POSTS_DIR / "latest_run.json"
TEMPLATE_PATH = ROOT_DIR / "templates" / "card_template.html"

logger = logging.getLogger(__name__)


def _str_to_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _today_kst(tz_name: str) -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def make_run_id(date_str: str, tz_name: str, explicit_tag: str = "") -> str:
    """동일 날짜 재실행 시에도 GitHub Pages/CDN 캐시 충돌을 막는 고유 폴더 ID를 생성합니다."""
    tag = explicit_tag.strip() or os.getenv("RUN_TAG", "").strip()
    if not tag:
        sha = os.getenv("GITHUB_SHA", "").strip()
        time_part = datetime.now(ZoneInfo(tz_name)).strftime("%H%M%S")
        tag = f"{time_part}-{sha[:7]}" if sha else time_part
    safe_tag = "".join(ch for ch in tag if ch.isalnum() or ch in ("-", "_"))
    return f"{date_str}-{safe_tag}" if safe_tag else date_str


def _append_history(entry: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    history = load_history(HISTORY_PATH)
    history.append(entry)
    HISTORY_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    logger.info("발행 이력 업데이트 완료: %s (누적 %d건)", HISTORY_PATH, len(history))


def _save_latest_run(run_id: str, date_str: str, meta_path: Path) -> None:
    DOCS_POSTS_DIR.mkdir(parents=True, exist_ok=True)
    LATEST_RUN_PATH.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "date": date_str,
                "meta_path": str(meta_path.relative_to(ROOT_DIR)),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _resolve_meta_path(date_str: str, run_id: str) -> tuple[str, Path]:
    if run_id:
        return run_id, DOCS_POSTS_DIR / run_id / "meta.json"
    if LATEST_RUN_PATH.exists():
        latest = json.loads(LATEST_RUN_PATH.read_text(encoding="utf-8"))
        latest_id = str(latest.get("run_id", "")).strip()
        if latest_id and (DOCS_POSTS_DIR / latest_id / "meta.json").exists():
            return latest_id, DOCS_POSTS_DIR / latest_id / "meta.json"
    return date_str, DOCS_POSTS_DIR / date_str / "meta.json"


def run_generate(date_str: str, tz_name: str, explicit_run_id: str = "") -> Path:
    """1단계: 고유 run_id 폴더에 RSS 선정 -> 2단계 윤문 -> 이미지 렌더링 -> QA 검증 -> latest_run.json 기록."""
    run_id = explicit_run_id.strip() or make_run_id(date_str, tz_name)
    output_dir = DOCS_POSTS_DIR / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    topic = select_best_topic(history_path=HISTORY_PATH, exclude_days=30, tz_name=tz_name)
    payload, polished = generate_card_news_with_status(topic)

    # 캡션 및 출처 메타데이터 보강
    payload.original_title = payload.original_title or topic.title
    payload.published_date = payload.published_date or (topic.published_at[:10] if topic.published_at else date_str)
    payload.source_domain = payload.source_domain or extract_domain(topic.url)
    caption_with_source = payload.full_caption()
    payload.caption = caption_with_source

    slide_paths, slide_image_sources = render_card_images_with_sources(
        payload=payload,
        output_dir=output_dir,
        template_path=TEMPLATE_PATH,
        date_str=date_str,
        image_urls=topic.image_urls,
    )

    meta: dict[str, Any] = {
        "run_id": run_id,
        "date": date_str,
        "generated_at": datetime.now(ZoneInfo(tz_name)).isoformat(),
        "polished": polished,
        "story_anchor_subject": payload.story_anchor_subject,
        "story_visual_style": payload.story_visual_style,
        "topic": topic.to_dict(),
        "payload": payload.model_dump(),
        "caption_with_hashtags": caption_with_source,
        "slide_files": [p.name for p in slide_paths],
        "slide_image_sources": slide_image_sources,
    }
    meta_path = output_dir / "meta.json"
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    qa_report = run_quality_check(output_dir=output_dir, meta=meta, tz_name=tz_name)
    meta["qa_status"] = qa_report.status
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    _save_latest_run(run_id=run_id, date_str=date_str, meta_path=meta_path)
    logger.info(
        "생성 단계 완료: run_id=%s | %s (%d장 | polished=%s | QA=%s)",
        run_id,
        output_dir,
        len(slide_paths),
        polished,
        qa_report.status,
    )
    return meta_path


def run_publish(date_str: str, tz_name: str, explicit_run_id: str = "") -> dict[str, Any]:
    """2단계: 고유 run_id URL HTTP 200 폴링 -> QA 게이트 -> Instagram Carousel 발행 -> history.json 갱신."""
    run_id, meta_path = _resolve_meta_path(date_str, explicit_run_id)
    if not meta_path.exists():
        raise FileNotFoundError(
            f"생성 단계 메타 파일을 찾을 수 없습니다: {meta_path}\n"
            "먼저 `--phase generate`를 실행해 주세요."
        )

    output_dir = meta_path.parent
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    run_id = str(meta.get("run_id") or run_id).strip()

    qa_report = run_quality_check(output_dir=output_dir, meta=meta, tz_name=tz_name)
    if qa_report.status == "FAIL":
        raise RuntimeError(
            f"최종 QA 품질 검증 실패(FAIL={qa_report.fail_count}, WARN={qa_report.warn_count})로 "
            f"인스타그램 발행을 중단합니다. 상세 내역: {output_dir / 'qa_report.json'}"
        )
    if qa_report.status == "WARN":
        logger.warning("QA 경고가 %d건 있으나 발행은 정상 진행합니다.", qa_report.warn_count)

    payload = CardNewsPayload.model_validate(meta["payload"])
    slide_files: list[str] = meta.get("slide_files", [])
    if not slide_files:
        raise ValueError("meta.json에 slide_files 목록이 비어 있습니다.")

    base_url = os.getenv("GITHUB_PAGES_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise ValueError("GITHUB_PAGES_BASE_URL 환경변수가 설정되지 않았습니다.")

    image_urls = [f"{base_url}/posts/{run_id}/{filename}" for filename in slide_files]
    timeout_sec = int(os.getenv("PAGES_POLL_TIMEOUT_SECONDS", "120"))
    interval_sec = int(os.getenv("PAGES_POLL_INTERVAL_SECONDS", "5"))

    logger.info("GitHub Pages 신규 배포 반영 대기 중 (run_id=%s, 최대 %d초, %d장)...", run_id, timeout_sec, len(image_urls))
    wait_for_pages_urls(
        image_urls,
        timeout_seconds=timeout_sec,
        interval_seconds=interval_sec,
    )

    publisher = InstagramPublisher()
    publish_result = publisher.publish_carousel(
        image_urls=image_urls,
        caption=meta.get("caption_with_hashtags") or payload.full_caption(),
    )

    topic_info = meta.get("topic", {})
    _append_history(
        {
            "date": date_str,
            "run_id": run_id,
            "published_at": datetime.now(ZoneInfo(tz_name)).isoformat(),
            "topic_title": payload.topic_title,
            "original_title": topic_info.get("title", ""),
            "source_name": payload.source_name,
            "source_url": payload.source_url,
            "slide_count": len(slide_files),
            "polished": meta.get("polished", False),
            "ig_media_id": publish_result.get("id", ""),
            "ig_permalink": publish_result.get("permalink", ""),
        }
    )
    return publish_result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="무료 인스타그램 카드뉴스 자동 생성·발행 파이프라인")
    parser.add_argument(
        "--phase",
        choices=("all", "generate", "publish"),
        default="all",
        help="실행 단계 선택 (all | generate | publish)",
    )
    parser.add_argument(
        "--date",
        default="",
        help="대상 날짜 (YYYY-MM-DD, 미지정 시 Asia/Seoul 오늘 날짜)",
    )
    parser.add_argument(
        "--run-id",
        default="",
        help="고유 실행 폴더 ID (미지정 시 YYYY-MM-DD-HHMMSS 자동 생성)",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    _configure_logging()

    args = parse_args()
    tz_name = os.getenv("TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul"
    date_str = args.date.strip() or _today_kst(tz_name)
    dry_run = _str_to_bool(os.getenv("DRY_RUN"), default=False)
    explicit_run_id = args.run_id.strip()

    logger.info(
        "파이프라인 시작 | phase=%s | date=%s | DRY_RUN=%s",
        args.phase,
        date_str,
        dry_run,
    )

    if args.phase == "generate":
        meta_path = run_generate(date_str=date_str, tz_name=tz_name, explicit_run_id=explicit_run_id)
        logger.info("생성 결과 메타 파일: %s", meta_path)
        return

    if args.phase == "publish":
        if dry_run:
            logger.info("DRY_RUN=true 상태이므로 Instagram 발행을 건너뜁니다.")
            return
        result = run_publish(date_str=date_str, tz_name=tz_name, explicit_run_id=explicit_run_id)
        logger.info("발행 결과: %s", result)
        return

    meta_path = run_generate(date_str=date_str, tz_name=tz_name, explicit_run_id=explicit_run_id)
    if dry_run:
        logger.info(
            "DRY_RUN=true 모드로 완료되었습니다. 이미지·메타 파일(%s)을 확인하세요. "
            "(Instagram 업로드 및 history.json 갱신 건너뜀)",
            meta_path.parent,
        )
        return

    result = run_publish(date_str=date_str, tz_name=tz_name, explicit_run_id=meta_path.parent.name)
    logger.info("전체 파이프라인 완료: %s", result)


if __name__ == "__main__":
    main()
