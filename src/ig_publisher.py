"""GitHub Pages URL HTTP 200 폴링 및 Instagram Graph API(v21.0+) Carousel 발행 모듈."""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)


def wait_for_pages_urls(
    urls: list[str],
    *,
    timeout_seconds: int = 120,
    interval_seconds: int = 5,
) -> None:
    """모든 GitHub Pages 이미지 URL이 HTTP 200을 반환할 때까지 폴링합니다 (기본 최대 2분)."""
    if not urls:
        raise ValueError("폴링할 이미지 URL 목록이 비어 있습니다.")

    deadline = time.monotonic() + timeout_seconds
    pending = list(urls)
    attempt = 0

    while pending:
        attempt += 1
        still_pending: list[str] = []

        for url in pending:
            try:
                resp = requests.get(
                    url,
                    timeout=10,
                    stream=True,
                    headers={"Cache-Control": "no-cache"},
                )
                content_type = resp.headers.get("Content-Type", "").lower()
                status_ok = resp.status_code == 200 and ("image/" in content_type or not content_type)
                resp.close()

                if status_ok:
                    logger.info("GitHub Pages 확인 완료 (200 OK): %s", url)
                else:
                    logger.info(
                        "대기 중 (시도 %d, HTTP %s, type=%s): %s",
                        attempt,
                        resp.status_code,
                        content_type,
                        url,
                    )
                    still_pending.append(url)
            except requests.RequestException as exc:
                logger.info("대기 중 (시도 %d, 요청 오류: %s): %s", attempt, exc, url)
                still_pending.append(url)

        pending = still_pending
        if not pending:
            return

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"GitHub Pages URL이 {timeout_seconds}초 내에 HTTP 200을 반환하지 않았습니다: {pending}"
            )

        sleep_for = min(interval_seconds, max(1.0, remaining))
        time.sleep(sleep_for)


class InstagramPublisher:
    """Meta Instagram Graph API v21.0+ Carousel 발행 클라이언트."""

    def __init__(
        self,
        ig_user_id: str | None = None,
        access_token: str | None = None,
        api_version: str | None = None,
    ) -> None:
        self.ig_user_id = (ig_user_id or os.getenv("IG_USER_ID", "")).strip()
        self.access_token = (access_token or os.getenv("IG_ACCESS_TOKEN", "")).strip()
        self.api_version = (api_version or os.getenv("IG_GRAPH_API_VERSION", "v21.0")).strip()

        if not self.ig_user_id or not self.access_token:
            raise ValueError("IG_USER_ID 및 IG_ACCESS_TOKEN 환경변수가 필요합니다.")

        self.base_url = f"https://graph.facebook.com/{self.api_version}"

    def _raise_for_graph_error(self, resp: requests.Response, context: str) -> None:
        if resp.status_code < 400:
            return
        try:
            body = resp.json()
            err = body.get("error", body)
            message = f"{err.get('message', err)} (code={err.get('code')}, subcode={err.get('error_subcode')})"
        except ValueError:
            message = resp.text[:400]
        raise RuntimeError(f"Instagram Graph API 오류 [{context}] (HTTP {resp.status_code}): {message}")

    def _post(self, endpoint: str, data: dict[str, Any], context: str) -> dict[str, Any]:
        payload = {**data, "access_token": self.access_token}
        resp = requests.post(f"{self.base_url}/{endpoint}", data=payload, timeout=30)
        self._raise_for_graph_error(resp, context)
        return resp.json()

    def _get(self, endpoint: str, params: dict[str, Any], context: str) -> dict[str, Any]:
        query = {**params, "access_token": self.access_token}
        resp = requests.get(f"{self.base_url}/{endpoint}", params=query, timeout=30)
        self._raise_for_graph_error(resp, context)
        return resp.json()

    def create_carousel_item(self, image_url: str) -> str:
        """개별 슬라이드 이미지 컨테이너를 생성합니다."""
        result = self._post(
            f"{self.ig_user_id}/media",
            data={
                "image_url": image_url,
                "is_carousel_item": "true",
            },
            context="개별 이미지 컨테이너 생성",
        )
        container_id = str(result.get("id", "")).strip()
        if not container_id:
            raise RuntimeError(f"이미지 컨테이너 ID를 받지 못했습니다: {result}")
        logger.info("개별 컨테이너 생성 완료: %s", container_id)
        return container_id

    def wait_for_container(
        self,
        container_id: str,
        *,
        timeout_seconds: int = 90,
        interval_seconds: int = 3,
    ) -> str:
        """컨테이너 status_code가 FINISHED가 될 때까지 확인합니다."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            result = self._get(
                container_id,
                params={"fields": "status_code,status"},
                context=f"컨테이너 상태 확인 ({container_id})",
            )
            status_code = str(result.get("status_code", "")).upper()
            if status_code in ("FINISHED", "PUBLISHED"):
                return status_code
            if status_code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"컨테이너 처리 실패 ({container_id}): {result}")

            if time.monotonic() >= deadline:
                raise TimeoutError(f"컨테이너 {container_id} 처리가 {timeout_seconds}초 내 완료되지 않았습니다.")
            time.sleep(interval_seconds)

    def create_carousel_container(self, child_ids: list[str], caption: str) -> str:
        """개별 컨테이너들을 묶어 Carousel 부모 컨테이너를 생성합니다."""
        if not (2 <= len(child_ids) <= 10):
            raise ValueError(f"Instagram Carousel은 2~10장의 이미지가 필요합니다. (현재: {len(child_ids)}장)")

        result = self._post(
            f"{self.ig_user_id}/media",
            data={
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption,
            },
            context="캐러셀 컨테이너 생성",
        )
        container_id = str(result.get("id", "")).strip()
        if not container_id:
            raise RuntimeError(f"캐러셀 컨테이너 ID를 받지 못했습니다: {result}")
        logger.info("캐러셀 부모 컨테이너 생성 완료: %s", container_id)
        return container_id

    def publish_container(self, creation_id: str) -> str:
        """캐러셀 컨테이너를 최종 게시합니다."""
        result = self._post(
            f"{self.ig_user_id}/media_publish",
            data={"creation_id": creation_id},
            context="캐러셀 게시",
        )
        media_id = str(result.get("id", "")).strip()
        if not media_id:
            raise RuntimeError(f"게시된 미디어 ID를 받지 못했습니다: {result}")
        logger.info("Instagram 게시 완료! media_id=%s", media_id)
        return media_id

    def get_media_info(self, media_id: str) -> dict[str, Any]:
        """게시된 미디어의 permalink 등 최종 상태를 확인합니다."""
        return self._get(
            media_id,
            params={"fields": "id,media_type,permalink,timestamp"},
            context="게시 결과 확인",
        )

    def publish_carousel(self, image_urls: list[str], caption: str) -> dict[str, Any]:
        """개별 컨테이너 생성 -> 상태 확인 -> 캐러셀 생성 -> 게시 -> 결과 확인 전 과정을 실행합니다."""
        # 1) 각 이미지 컨테이너 생성
        child_ids = [self.create_carousel_item(url) for url in image_urls]

        # 2) 각 이미지 컨테이너 FINISHED 대기
        for cid in child_ids:
            self.wait_for_container(cid)

        # 3) 캐러셀 부모 컨테이너 생성 및 상태 확인
        carousel_id = self.create_carousel_container(child_ids, caption)
        self.wait_for_container(carousel_id)

        # 4) 최종 게시
        media_id = self.publish_container(carousel_id)

        # 5) 최종 게시 정보 조회 (실패해도 이미 게시 완료 상태이므로 경고만 출력)
        try:
            return self.get_media_info(media_id)
        except Exception as exc:
            logger.warning("게시 결과 상세 조회 실패 (게시는 완료됨): %s", exc)
            return {"id": media_id}
