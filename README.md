# 무료($0) 인스타그램 카드뉴스 자동 생성·발행 파이프라인

전 세계 뉴스와 신뢰할 수 있는 매체(Good News Network, Google News KR/EN, Reuters/AP/NatGeo 검색 피드)에서 **따뜻하고 무해한 실화**를 자동 수집해, **Gemini 2.5 Flash 무료 티어**로 6~7장 카드뉴스를 작성하고 **Playwright(1080×1350 JPEG)**로 렌더링한 뒤 **GitHub Pages → Instagram Graph API(v21.0+)**로 매일 한국시간 오전 8시에 자동 업로드하는 $0 파이프라인입니다.

## 아키텍처

```mermaid
flowchart LR
    A["GitHub Actions (매일 08:00 KST)"] --> B["Phase 1: RSS 수집 + 30일 중복 제외"]
    B --> C["Gemini 2.5 Flash (Structured Output)"]
    C --> D["Jinja2 + Playwright (1080x1350 JPEG)"]
    D --> E["git push docs/posts/YYYY-MM-DD/"]
    E --> F["GitHub Pages 배포"]
    F --> G["Phase 2: HTTP 200 폴링 (최대 2분)"]
    G --> H["Meta Graph API v21.0 Carousel 발행"]
    H --> I["성공 시 data/history.json 커밋"]
```

생성·커밋 단계(`--phase generate`)와 배포 대기·발행 단계(`--phase publish`)를 분리했기 때문에 GitHub Pages 반영이 끝나기 전에 Instagram API가 이미지를 못 불러와 실패하는 문제를 방지합니다.

## 디렉토리 구조

```text
.
├── .github/workflows/daily_post.yml   # 매일 KST 08:00 자동 실행 + 수동 workflow_dispatch
├── data/history.json                  # 발행 이력 저장 (최근 30일 중복 방지)
├── docs/
│   ├── .nojekyll                      # GitHub Pages 정적 파일 서빙 최적화
│   └── posts/YYYY-MM-DD/              # slide_01.jpg ~ slide_07.jpg + meta.json
├── src/
│   ├── topic_finder.py                # RSS 수집, 부정 키워드 필터, 30일 중복 제외
│   ├── content_generator.py           # google-genai SDK + Pydantic Structured Output
│   ├── image_renderer.py              # Jinja2 HTML + Playwright Chromium JPEG 캡처
│   ├── ig_publisher.py                # GitHub Pages 200 폴링 + IG Carousel v21.0+ 발행
│   └── main.py                        # 전체 오케스트레이터 (DRY_RUN 및 --phase 지원)
├── templates/card_template.html       # 1080x1350 Pretendard 카드뉴스 (다크/라이트 CSS 변수)
├── .env.example
└── requirements.txt
```

## 1. GitHub Pages 활성화 (무료 이미지 호스팅)

1. GitHub 저장소 **Settings → Pages**로 이동합니다.
2. **Build and deployment → Source**를 `Deploy from a branch`로 선택합니다.
3. Branch는 `main`, 폴더는 `/docs`로 지정하고 **Save**를 누릅니다.
4. 배포가 완료되면 `https://<사용자명>.github.io/<저장소명>` 주소가 생성됩니다. 이 값을 `GITHUB_PAGES_BASE_URL` 시크릿에 등록하세요 (끝에 `/` 제외).

## 2. GitHub Secrets 및 Variables 설정

저장소 **Settings → Secrets and variables → Actions**에 아래 값을 등록합니다.

### Repository Secrets (필수)

| Secret 이름 | 설명 |
| --- | --- |
| `GEMINI_API_KEY` | Google AI Studio에서 발급한 무료 API 키 |
| `IG_USER_ID` | Instagram 프로페셔널(비즈니스/크리에이터) 계정의 Graph API User ID |
| `IG_ACCESS_TOKEN` | Meta Graph API 장기 액세스 토큰 (60일) |
| `GITHUB_PAGES_BASE_URL` | 예: `https://username.github.io/ig-cardnews-pipeline` |

### Repository Variables (선택)

| Variable 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `IG_ACCOUNT_HANDLE` | `@warm.daily.news` | 카드 상단에 표시될 계정 핸들 |
| `CARD_THEME` | `dark` | `dark` (미니멀 다크) 또는 `light` (화이트 배경) |
| `ACCENT_COLOR` | `#2563EB` | 포인트 컬러 HEX |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini 모델명 |

## 3. Meta Graph API 장기 액세스 토큰(60일) 발급 가이드

1. **계정 준비**: Instagram 계정을 프로페셔널(비즈니스 또는 크리에이터)로 전환하고 Facebook 페이지와 연결합니다.
2. **앱 생성**: [Meta for Developers](https://developers.facebook.com/)에서 앱을 생성하고 **Instagram** / **Facebook Login** 제품을 추가합니다.
3. **권한 부여**: Graph API Explorer에서 아래 권한을 선택해 단기 토큰을 발급받습니다.
   - `instagram_basic`
   - `instagram_content_publish`
   - `pages_show_list`
   - `pages_read_engagement`
4. **IG_USER_ID 확인**:
   ```bash
   curl -G "https://graph.facebook.com/v21.0/me/accounts" \
     -d "fields=id,name,instagram_business_account" \
     -d "access_token=<SHORT_LIVED_TOKEN>"
   ```
   응답의 `instagram_business_account.id`가 `IG_USER_ID`입니다.
5. **장기 토큰(60일) 교환**:
   ```bash
   curl -G "https://graph.facebook.com/v21.0/oauth/access_token" \
     -d "grant_type=fb_exchange_token" \
     -d "client_id=<APP_ID>" \
     -d "client_secret=<APP_SECRET>" \
     -d "fb_exchange_token=<SHORT_LIVED_TOKEN>"
   ```
   반환된 `access_token`을 GitHub Secret `IG_ACCESS_TOKEN`에 등록하세요. (만료 60일 전 동일한 절차로 갱신)

## 4. 로컬 `DRY_RUN=true` 테스트 방법

### macOS / Linux (Bash)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# .env 파일에 GEMINI_API_KEY만 입력하면 DRY_RUN 테스트 가능

DRY_RUN=true python -m src.main --phase all
```

### Windows (PowerShell)

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium

Copy-Item .env.example .env
$env:DRY_RUN="true"
python -m src.main --phase all
```

실행이 끝나면 `docs/posts/YYYY-MM-DD/` 폴더에 `slide_01.jpg` ~ `slide_07.jpg`와 `meta.json`이 생성되며, `DRY_RUN=true` 상태에서는 Instagram 업로드와 `data/history.json` 수정이 모두 건너뛰어집니다.

### 화이트 테마로 테스트하고 싶을 때

```bash
DRY_RUN=true CARD_THEME=light python -m src.main --phase all
```

## 5. RSS 피드 및 디자인 커스터마이징

- **RSS 변경**: `src/topic_finder.py`의 `DEFAULT_RSS_FEEDS`를 수정하거나 `RSS_FEEDS` 환경변수에 쉼표로 구분한 URL을 전달합니다.
- **테마/컬러 변경**: `templates/card_template.html` 상단 `:root` 및 `[data-theme="light"]` CSS 변수만 수정하면 전체 슬라이드에 즉시 반영됩니다.
