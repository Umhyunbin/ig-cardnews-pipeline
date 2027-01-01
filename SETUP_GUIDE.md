# 무료($0) 인스타그램 카드뉴스 자동화 — 처음부터 따라하기 가이드 (`SETUP_GUIDE.md`)

이 문서는 **코드나 터미널이 익숙하지 않은 분도 위에서 아래로 그대로 클릭·복사만 하면** 매일 아침 8시(KST) 인스타그램 카드뉴스 자동 발행을 켤 수 있도록 작성한 상세 안내서입니다.

> **자동으로 처리되도록 개선된 부분**
> - `GITHUB_PAGES_BASE_URL`은 이제 직접 입력하지 않아도 GitHub Actions가 `https://<사용자명>.github.io/<저장소명>`으로 자동 계산합니다. (커스텀 도메인 등 직접 지정하고 싶을 때만 Secrets/Variables에 추가하면 됩니다.)
> - 카드뉴스 상단 핸들과 채널명은 기본값(`@warm.daily.news` / `오늘의 따뜻한 소식`)이 들어 있어 코드를 건드리지 않고 바로 테스트할 수 있고, 원하시면 GitHub **Variables**에 `IG_HANDLE`, `CHANNEL_NAME`만 추가해 바꿀 수 있습니다.
> - `.github/workflows/daily_post.yml`에 `permissions: contents: write`가 이미 설정돼 있어 이미지 및 `data/history.json` 자동 커밋·푸시가 동작합니다.

---

## 0. 시작 전 준비물 및 무료($0) 주의사항

| 항목 | 필요한 것 | 비용 |
| --- | --- | --- |
| GitHub | 무료 계정 (Public 저장소 권장) | $0 (GitHub Pages 무료 + Actions 월 2,000분 무료) |
| Google AI Studio | 무료 `GEMINI_API_KEY` | $0 (`gemini-2.5-flash` 무료 티어 사용) |
| Meta / Instagram | 인스타그램 프로페셔널 계정 + 연결된 Facebook 페이지 | $0 (Meta Graph API 공식 무료) |

> **보안 주의**: `GEMINI_API_KEY`, `IG_ACCESS_TOKEN`, `APP_SECRET`은 **절대 코드 파일이나 공개 저장소에 붙여넣지 마세요.** 반드시 6단계의 **GitHub Secrets**에만 등록해야 합니다.

---

## 1. GitHub 저장소 생성 및 ZIP 파일 업로드

### 먼저 할 일: 새 저장소 만들기
1. [GitHub](https://github.com/)에 로그인합니다.
2. 오른쪽 상단 **`+` → `New repository`**를 클릭합니다.
3. 아래처럼 입력합니다.
   - **Repository name**: 예) `ig-cardnews-pipeline` (영문 소문자·하이픈 권장)
   - **Visibility**: **`Public`** 선택 *(무료 계정에서 GitHub Pages를 $0으로 쓰려면 Public이 필요합니다.)*
   - `Add a README file` 등은 **체크하지 않은 채**로 둡니다.
4. **`Create repository`**를 클릭합니다.

### 방법 A. 웹 브라우저에서 바로 올리기 (가장 쉬움)
1. 내 PC에서 내려받은 `ig-cardnews-pipeline.zip`의 **압축을 풉니다.**
2. 방금 만든 저장소 화면에서 **`uploading an existing file`** 링크를 클릭합니다.
3. 압축을 푼 `ig-cardnews-pipeline` 폴더 **안의 파일과 폴더들**(`src`, `templates`, `data`, `docs`, `requirements.txt`, `README.md`, `SETUP_GUIDE.md` 등)을 끌어다 놓습니다.
   - **중요**: GitHub 웹 업로더는 `.github/workflows/daily_post.yml` 같은 **점(`.`)으로 시작하는 숨김 폴더**를 누락하는 경우가 많습니다.
   - 따라서 아래 방법으로 `.github/workflows/daily_post.yml`이 올라갔는지 반드시 확인하세요.
     1. 저장소 상단 **`Add file` → `Create new file`** 클릭
     2. 파일명 입력란에 `.github/workflows/daily_post.yml`을 정확히 타이핑 (슬래시 `/`를 입력하면 폴더가 자동 생성됩니다)
     3. 압축 푼 폴더의 `.github/workflows/daily_post.yml` 내용을 전체 복사해 붙여넣고 **`Commit changes...`** 클릭
4. 저장소 메인 화면에 `src/`, `templates/`, `data/`, `docs/`, `.github/workflows/daily_post.yml`이 모두 보이면 성공입니다.

### 방법 B. 터미널(Git)로 한 번에 올리기 (숨김 파일까지 누락 없음, 권장)
압축을 푼 `ig-cardnews-pipeline` 폴더에서 터미널을 열고 아래 명령어를 순서대로 실행합니다. (`<내아이디>`, `<저장소명>`만 본인 값으로 변경)

```bash
git init
git add .
git commit -m "chore: initial cardnews pipeline"
git branch -M main
git remote add origin https://github.com/<내아이디>/<저장소명>.git
git push -u origin main
```

---

## 2. GitHub Pages 활성화 (무료 이미지 호스팅)

Instagram API는 공개 HTTPS 이미지 URL이 필요하므로 GitHub Pages를 켭니다.

1. 저장소 상단 탭에서 **`Settings`** 클릭
2. 왼쪽 메뉴에서 **`Pages`** 클릭
3. **Build and deployment** 아래 항목을 아래처럼 설정합니다.
   - **Source**: `Deploy from a branch`
   - **Branch**: `main` 선택, 옆 폴더 드롭다운에서 **`/docs`** 선택
4. **`Save`** 클릭
5. 1~2분 뒤 페이지를 새로고침하면 상단에 **`Your site is live at https://<내아이디>.github.io/<저장소명>/`** 문구가 표시됩니다.

> `docs/.nojekyll` 파일이 이미 포함돼 있어 이미지 파일이 별도 변환 없이 그대로 빠르게 서빙됩니다.  
> **참고**: `GITHUB_PAGES_BASE_URL`은 워크플로우가 자동 계산하므로 따로 등록하지 않아도 됩니다.

---

## 3. `GEMINI_API_KEY` 무료 발급 (Google AI Studio)

1. [Google AI Studio](https://aistudio.google.com/)에 접속해 Google 계정으로 로그인합니다.
2. 왼쪽 메뉴(또는 상단)의 **`Get API key`** 클릭
3. **`Create API key`** 클릭 → 새 프로젝트(또는 기존 프로젝트) 선택 후 키 생성
4. 생성된 `AIza...`로 시작하는 키를 복사해 안전한 메모장에 잠시 보관합니다.

> **무료($0) 확인 팁**: 결제 계정(Cloud Billing)을 연결하지 않은 상태의 무료 티어를 사용하면 과금이 발생하지 않습니다. 본 파이프라인은 무료 티어 호출량에 여유가 있는 **`gemini-2.5-flash`** 모델을 사용하며 하루 1회만 호출합니다.

---

## 4. Instagram 프로페셔널 계정 전환 및 Facebook 페이지 연결

Meta Graph API는 일반 개인 계정에서는 동작하지 않습니다.

1. **Instagram 앱** → 프로필 → 오른쪽 상단 메뉴(≡) → **`설정 및 활동`**
2. **`계정 유형 및 도구`** → **`프로페셔널 계정으로 전환`** 선택
   - **크리에이터** 또는 **비즈니스** 중 선택 (둘 다 API 게시 가능)
3. 같은 메뉴(또는 **`프로필 편집` → `페이지`**)에서 본인 소유의 **Facebook 페이지**를 연결합니다.
   - Facebook 페이지가 없다면 같은 화면에서 **`새 Facebook 페이지 만들기`**로 1분 만에 무료 생성 후 연결할 수 있습니다.

---

## 5. Meta for Developers 앱 생성, `IG_USER_ID` 및 장기 토큰 발급

### 5-1. Meta 앱 만들기
1. [Meta for Developers](https://developers.facebook.com/) 로그인 → 오른쪽 상단 **`내 앱` → `앱 만들기`** 클릭
2. 사용 사례: **`기타(Other)`** → **`다음`**
3. 앱 유형: **`비즈니스(Business)`** → **`다음`**
4. 앱 이름(예: `WarmDailyCardNews`), 이메일 입력 → **`앱 만들기`**
5. 왼쪽 **`앱 설정` → `기본 설정`**에서 **`앱 ID`**와 **`앱 시크릿 코드(보기)`**를 복사해 둡니다. *(앱 시크릿 코드는 절대 공개 금지)*

### 5-2. 단기 토큰 발급 및 필수 권한 선택
1. 상단 메뉴 **`도구` → `Graph API 탐색기(Graph API Explorer)`**로 이동합니다.
2. 오른쪽 패널에서:
   - **Meta 앱**: 방금 만든 앱 선택
   - **사용자 또는 페이지**: `사용자 토큰 받기`
   - **권한(Permissions)**에 아래 4개 추가:
     - `instagram_basic`
     - `instagram_content_publish`
     - `pages_show_list`
     - `pages_read_engagement`
3. 파란색 **`Generate Access Token`** 버튼 클릭 → 팝업에서 연결한 **Facebook 페이지**와 **Instagram 계정**을 모두 체크하고 허용합니다.
4. 상단 입력란에 표시된 긴 문자열(`EAA...`)이 **단기 토큰(약 1시간 유효)**입니다. 복사해 둡니다.

### 5-3. `IG_USER_ID` 확인하기
Graph API 탐색기 요청 URL 칸에 아래를 입력하고 **`제출`**을 누릅니다.

```text
me/accounts?fields=id,name,instagram_business_account
```

응답 JSON에서 아래와 같이 나온 **`instagram_business_account.id`** 숫자(예: `17841400000000000`)가 바로 **`IG_USER_ID`**입니다.

```json
{
  "data": [
    {
      "id": "1234567890",
      "name": "내 페이지 이름",
      "instagram_business_account": {
        "id": "17841400000000000"
      }
    }
  ]
}
```

> `instagram_business_account` 항목이 안 보인다면 4단계(Facebook 페이지 연결)가 완료됐는지, 그리고 5-2 토큰 허용 팝업에서 해당 페이지를 체크했는지 다시 확인하세요.

### 5-4. 장기 액세스 토큰(60일 유효)으로 교환하기
터미널(또는 브라우저 주소창)에서 아래 요청을 실행합니다.

```bash
curl -G "https://graph.facebook.com/v21.0/oauth/access_token" \
  -d "grant_type=fb_exchange_token" \
  -d "client_id=<앱_ID>" \
  -d "client_secret=<앱_시크릿_코드>" \
  -d "fb_exchange_token=<방금_받은_단기_토큰>"
```

응답으로 돌아오는 `access_token`이 **약 60일간 유효한 `IG_ACCESS_TOKEN`**입니다.

```json
{
  "access_token": "EAA...장기토큰...",
  "token_type": "bearer",
  "expires_in": 5183944
}
```

### 5-5. 60일 만료 갱신 팁
- 장기 토큰은 발급 후 **60일이 지나면 만료**됩니다.
- 캘린더에 **발급일 + 55일** 알림을 등록해 두고, 만료 전에 5-2 → 5-4 절차로 새 토큰을 받아 6단계의 `IG_ACCESS_TOKEN` Secret 값만 교체(Update)하면 계속 무료로 운영할 수 있습니다.
- 현재 토큰 만료일은 [Meta 액세스 토큰 디버거](https://developers.facebook.com/tools/debug/accesstoken/)에 붙여넣어 언제든 확인할 수 있습니다.

---

## 6. GitHub Secrets 및 선택 Variables 등록

저장소 **`Settings` → 왼쪽 `Secrets and variables` → `Actions`**로 이동합니다.

### 6-1. Secrets 탭 (`New repository secret` 클릭해 하나씩 추가)

| Name | Secret 값 | 필수 여부 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 3단계에서 발급한 Google AI Studio 키 (`AIza...`) | **필수** (`dry_run` 포함) |
| `IG_USER_ID` | 5-3에서 확인한 `instagram_business_account.id` 숫자 | 실제 발행 시 필수 |
| `IG_ACCESS_TOKEN` | 5-4에서 교환한 60일 장기 토큰 (`EAA...`) | 실제 발행 시 필수 |
| `GITHUB_PAGES_BASE_URL` | 커스텀 도메인 쓸 때만 입력 (예: `https://news.mydomain.com`) | 선택 (미입력 시 자동 계산) |

### 6-2. Variables 탭 (선택 — 코드 수정 없이 문구/테마 변경)

| Name | 기본값 | 설명 |
| --- | --- | --- |
| `IG_HANDLE` | `@warm.daily.news` | 카드뉴스 상단에 표시되는 인스타그램 아이디 |
| `CHANNEL_NAME` | `오늘의 따뜻한 소식` | 카드뉴스 상단/하단에 표시되는 채널 이름 |
| `CARD_THEME` | `dark` | `dark` (미니멀 다크) 또는 `light` (화이트 배경) |
| `ACCENT_COLOR` | `#2563EB` | 포인트 컬러 HEX 코드 |

---

## 7. GitHub Actions 수동 테스트 (`dry_run` → 실제 발행)

### 7-1. 먼저 `dry_run`으로 이미지 생성만 안전하게 테스트
1. 저장소 상단 **`Actions`** 탭 클릭
2. 왼쪽 워크플로우 목록에서 **`Daily Warm Card News Pipeline`** 클릭
3. 오른쪽 **`Run workflow`** 드롭다운 클릭
   - **Branch**: `main`
   - **DRY_RUN 모드**: **`체크 (true)`**
   - **카드뉴스 테마 선택**: `dark` 또는 `light`
4. 초록색 **`Run workflow`** 클릭 후 1~2분 대기
5. 실행이 초록색 체크(✅)로 끝나면 해당 실행을 클릭하고 맨 아래 **`Artifacts`** 영역의 **`cardnews-preview-YYYY-MM-DD`**를 다운로드해 `slide_01.jpg` ~ `slide_07.jpg` 디자인과 `meta.json` 캡션을 눈으로 확인합니다.

### 7-2. 첫 실제 발행 테스트
1. 이미지가 마음에 들면 다시 **`Actions` → `Daily Warm Card News Pipeline` → `Run workflow`** 클릭
2. 이번에는 **DRY_RUN 모드 체크를 해제(`false`)**하고 실행합니다.
3. 성공 후 아래 3곳을 확인합니다.
   - 저장소 **`docs/posts/YYYY-MM-DD/`** 폴더에 이미지 파일들이 자동 커밋됐는지
   - 저장소 **`data/history.json`**에 방금 발행한 주제 기록이 추가됐는지
   - **내 인스타그램 계정**에 6~7장 캐러셀 게시물이 정상 업로드됐는지
4. 이제부터는 **매일 한국시간 오전 8시(UTC 23:00)**에 자동으로 실행됩니다.

---

## 8. 자주 발생하는 오류 체크리스트

| 증상 / 오류 메시지 | 원인 | 해결 방법 |
| --- | --- | --- |
| `remote: Permission to ... denied` / **HTTP 403** | Actions 기본 토큰 쓰기 권한 차단 | 저장소 **`Settings` → `Actions` → `General` → `Workflow permissions`**에서 **`Read and write permissions`** 선택 후 **Save** |
| `GitHub Pages URL이 120초 내에 HTTP 200을 반환하지 않았습니다` | GitHub Pages 미활성화 또는 첫 배포 지연 | 2단계(`main` + `/docs` 저장)를 다시 확인하고, 브라우저에서 `https://<내아이디>.github.io/<저장소명>/posts/<날짜>/slide_01.jpg`가 열리는지 확인. 일시 지연이면 `Actions`에서 **`Re-run failed jobs`** 실행 |
| `Instagram Graph API 오류` (`OAuthException`, code `190`) | `IG_ACCESS_TOKEN` 만료 또는 복사 오류 | 5-2 ~ 5-4 절차로 새 장기 토큰을 발급해 `IG_ACCESS_TOKEN` Secret 업데이트 |
| `Instagram Graph API 오류` (code `10` / permission) | 토큰 권한 누락 | `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement` 4개 권한 모두 부여 후 토큰 재발급 |
| `GEMINI_API_KEY 환경변수가 설정되지 않았습니다` | Secret 이름 오타 | GitHub **Secrets** 이름이 정확히 대문자 `GEMINI_API_KEY`인지 확인 |
| `Actions` 탭에 워크플로우가 안 보임 | `.github/workflows/daily_post.yml` 업로드 누락 | 1단계의 방법 A 주의사항 또는 방법 B(Git 푸시)로 `.github/workflows/daily_post.yml` 존재 여부 확인 |
| cron(오전 8시)이 정확히 08:00에 안 돔 | GitHub Actions 공용 러너 큐 지연 | 무료 티어 정상 현상으로 보통 5~30분 내외로 실행됩니다 |
