# 산업별 12시간 텔레그램 브리핑 · v5

국내외 산업 이슈를 한국어 제목·사실 요약·출처 링크로 전송합니다. 개인 투자 분석이나 수혜주 추천은 포함하지 않습니다. 메모리·전력기기·이차전지 등은 AI 관련성 없이 독립적으로 수집합니다.

## 이번 변경

- 매일 한국시간 07:00·19:00 수집 시작, 요약·검수 완료 후 전송.
- 오전판: 전날 19:00 이상 ~ 당일 07:00 미만. 저녁판: 당일 07:00 이상 ~ 19:00 미만.
- 산업·테크 6개, 소비재 4개 부문. 기사 없는 부문은 생략하며, 전체가 비었으면 안내 1개를 전송합니다. 실패 부문은 뉴스 없음과 구분합니다.
- RSS 목록에 후보가 있어도 부문별 국내·해외 검색을 추가합니다. 회사명·제품명·산업어로 수집하고 실제 사업 관련성은 요약·검수에서 확인합니다.
- 발송 이력을 오전·저녁으로 분리합니다. 실패 부문은 `retry_failed`로 보충합니다.
- 실행 로그 시작: **`실행 버전: telegram-industry-v5`**.

## 적용 순서

대상: https://github.com/ajw231/issue_collection_telegram

1. `telegram_industry_v5.zip`을 풀고 **내용물 전체**를 저장소 최상위에 교체합니다. ZIP 자체를 올리지 않습니다. `briefing/`, `tests/fixtures/`, `.github/workflows/`, `config.json`, `sources.json` 등이 포함돼야 합니다. 기존 `.state/sent.json`은 삭제하지 않습니다.
2. 등록한 Secrets `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`는 그대로 사용합니다. Repository Variable `GEMINI_MODEL`도 기존의 사용 가능한 모델 설정을 유지합니다.
3. `Actions → Industry Briefing → Run workflow → preview`를 새로 실행합니다. 로그에 v5가 있는지 확인하고 실행 하단 Artifacts의 `telegram-preview.html`, `report.json`을 봅니다.
4. 같은 화면에서 `send`를 새로 실행해 수신합니다. `preview`는 메시지를 보내지 않습니다.
5. `Settings → Secrets and variables → Actions → Variables`의 **`ENABLE_DAILY=true`**가 자동 실행 스위치입니다. 이름은 호환을 위해 유지했으며, v5에서는 하루 두 번 작동합니다. 이미 true라면 파일 반영 즉시 새 예약이 적용됩니다. 중지는 false입니다.

최상위 파일을 `config(1).json`처럼 다른 이름으로 추가하거나 폴더를 한 겹 더 감싸면 적용되지 않습니다. 과거 실패 실행의 화면 대신 **Run workflow로 만든 새 실행**을 확인합니다. 이 제작 환경에서는 GitHub 원격 반영 및 사용자 API를 통한 실제 수신을 시험하지 못했습니다.

## 부문과 기본 정보원

| 부문 | 범위 | 국내 기본 3곳 | 해외 기본 3곳 |
|---|---|---|---|
| AI·클라우드 | AI Labs, CSP, 모델·이용량·수익화·CapEx·실적 | 연합뉴스·전자신문·디일렉 | Reuters·CNBC·TechCrunch |
| 메모리 | DRAM·NAND·HBM·SSD, IDM, 가격·재고·증설 | 연합뉴스·전자신문·디일렉 | Reuters·CNBC·EE Times |
| 비메모리·파운드리 | GPU·ASIC·CPU·모바일·차량용, 공정·수율·수출통제 | 연합뉴스·전자신문·디일렉 | Reuters·CNBC·EE Times |
| 기판·패키징·소부장 | PCB·ABF·후공정·테스트·장비·소재 | 연합뉴스·전자신문·디일렉 | Reuters·CNBC·EE Times |
| 전력기기 | 송배전망·발전, 변압기·차단기·터빈, 수주·납기 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Utility Dive |
| 이차전지 | EV·ESS 셀·소재, 수주·가동률·원재료·정책 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Utility Dive |
| 화장품·뷰티 | 브랜드·판매·수출·채널·신제품 성과 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Retail Dive |
| 음식료 | 식품·음료·외식, 판매·원가·가격·수출 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Retail Dive |
| 패션·유통 | 의류·소매·생활소비재, 판매·재고·점포·해외 진출 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Retail Dive |
| 여행·레저 | 예약·여객·입국자·객실·카지노·노선 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Skift |

보완 출처: CosmeticsDesign, FoodNavigator, OpenAI·NVIDIA·AWS 공식 발표. 각 부문의 제품어·회사명·국내외 검색어는 `config.json`, 매체 URL·역할은 `sources.json`에서 관리합니다. 기본 3곳은 정보원 구성이지 모든 이슈가 반드시 3곳에서 확인됐다는 의미가 아닙니다.

## 선정과 대조

1. 공식 RSS 및 지정 매체 대상 Google News 검색 RSS에서 시간 범위에 맞는 후보를 모읍니다. 검색 RSS는 발견용 비공식 인터페이스로, 접근 실패·색인 지연·누락 가능성이 있습니다.
2. 부문마다 기본 매체와 국내·해외를 나눠 최대 8개 후보를 고릅니다. 전체 최대 80개, 중복 기사는 합칩니다. 원문 도메인과 robots·명시적 유료벽을 존중해 공개 본문을 확인합니다.
3. 산업·테크 / 소비재 두 묶음으로 AI 선정을 수행합니다. 실적·가이던스·수요·공급·가격·투자·제도 변화와 확인 가능한 소비 트렌드에 우선순위를 둡니다. 단순 수상·행사·CSR·주가 등락과 금융소비자 분쟁은 제외하도록 지시합니다.
4. 선정 사건에 대해 다른 지정 매체의 관련 보도를 추가 검색하고 별도 AI 호출로 근거·번역·같은 사건 여부를 검수합니다. 근거 인용문이 실제 입력 텍스트에 있는지 코드로 재확인합니다. URL은 모델이 생성하지 않고 입력 기사에서만 가져옵니다.
5. 부문당 0~3개, 산업·테크 최대 10개 / 소비재 최대 8개. 숫자를 강제로 채우지 않습니다. 같은 기사를 인용한 부문 중복은 제거하고 동일 사건은 한 번만 묶도록 지시합니다. 서로 다른 보도의 동일 사건 판별에는 자동 분류의 한계가 있습니다.

`복수 출처 대조·자동` / `공식 원문 대조·자동` / `단일 출처` / `관련 보도·독립 확인 미충족` / `제목만 확인`을 구분합니다. 통신사 재전재·보도자료 반복을 독립 확인으로 세지 않도록 검사하지만 자동 판별 오류 가능성은 남습니다. 제목만 확보하면 한국어 제목과 링크를 제공하고 본문 요약·독립 대조 성공으로 표시하지 않습니다. 현재 Google News 경유 기사 링크는 원문 연결용 링크이며, 전문을 우회 추출하지 않습니다.

무료 공개 자료만으로 모든 뉴스나 모든 원문을 확보하는 서비스는 아닙니다. 주요 회사가 목록에 있어도 해당 시간에 수집·선정 가능한 기사가 없으면 나오지 않습니다. 한 매체 편중이나 해외 이슈 미선정은 메시지와 진단에 표시합니다.

## 일정·무료 사용

GitHub cron `0 10,22 * * *`는 한국시간 19:00·다음 날 07:00입니다. 주말도 실행하며 미국 서머타임에도 한국시간은 고정합니다. 일반적인 미국·한국 정규장 마감 후 시각입니다. GitHub 실행 지연·누락 및 뉴스 수집·검수 시간 때문에 정각 수신은 보장하지 않습니다. 지연 실행도 가장 최근에 닫힌 12시간 구간을 사용하고, 누락 회차를 자동으로 소급하지는 않습니다. 수동 `send`도 최근 닫힌 구간을 보냅니다.

- Gemini는 회차당 최대 4개 논리 작업(두 묶음의 선정·검수), 502/503/504 재시도는 실행 전체 최대 2회입니다. 정기 실행만 하루 최대 8개 작업, 재시도 포함 최대 12회 HTTP 요청입니다. 수동 시험·보충 실행은 별도 사용량입니다.
- 입력은 호출당 62,000자 이내, 출력은 최대 8,000토큰입니다. 입력 크기 제한 시 부문을 통째로 빼지 않고 기사 발췌를 줄입니다. 기본 모델은 `gemini-3.5-flash-lite`입니다.
- API 키가 연결된 프로젝트의 Free Tier와 모델별 실제 한도를 확인해야 합니다. 코드가 과금 상태를 판별하거나 요금 0원을 강제하지는 못합니다. 결제가 연결된 프로젝트에서는 과금될 수 있습니다. 유료 검색·grounding 기능이나 자동 유료 모델 전환은 없습니다.
- 429 한도 오류는 자동 재시도하지 않습니다. 502/503/504만 같은 모델로 약 20초·40초 후 재시도합니다. 오류를 숨기거나 다른 키로 한도를 우회하지 않습니다.
- Python 3.12 표준 라이브러리만 사용합니다. 공개 저장소 표준 GitHub runner를 기준으로 설계했습니다. 비공개 저장소는 계정의 Actions 포함 사용량·저장 공간을 확인합니다.
- `ENABLE_DAILY=false`로 정지할 수 있습니다. 장기간 활동 없는 공개 저장소의 예약 중단 등 GitHub 정책도 확인하세요.

## 실행 모드와 오류 확인

| mode | 동작 |
|---|---|
| `preview` | 수집·요약·검수 결과 생성, 전송 없음 |
| `send` | 최근 완료된 12시간 구간 발송 |
| `retry_failed` | 가장 최근 부분 발송 회차의 실패 부문만 보충. 원래 시간 구간 유지 |
| `sources` | 정보원 접근·부문별 검색 상태 확인, AI 호출 없음 |
| `check` | 봇·대화방·Gemini 연결 소량 시험, 확인 메시지 1개 |
| `pair` | 초기 대화방 번호 확인. 이미 연결됐다면 불필요 |

`report.json`의 `sector_errors`는 실패 부문과 이유, `input_source_stats`는 부문별 입력 매체·본문 확보 수준, `crosschecks`는 추가 대조 탐색, `quality_warnings`는 최종 편중·대조 미충족입니다. `model_calls` / `model_attempts` / `model_retries`는 작업·HTTP 요청·재시도 수입니다.

일부 부문만 실패하면 성공한 내용과 실패 안내를 보내고 Actions는 **부분 실패**로 표시합니다. `retry_failed`로 실패 부문만 보충하면 이미 받은 부문은 다시 보내지 않습니다. 전체 실패로 전송 전에 중단했다면 `send`로 재시도합니다. 예전 v4 회차는 새로운 부문 구성과 달라 v5에서 보충하지 않습니다. 구형 `retry_ai` / `retry_consumer`는 새 구성에서 사용하지 않습니다.

## 발송 이력·권한

`.state/sent.json`은 날짜·회차·내용 해시·발송 상태·실패 부문·기사 식별자만 저장합니다. 키·대화방 번호·기사 본문은 저장하지 않습니다. 기존 이력을 삭제하지 말고 유지합니다.

전송 전후 상태를 GitHub 기본 브랜치에 커밋하므로 `contents: write`와 브랜치 쓰기 허용이 필요합니다. 정책이 막으면 전송 전에 중단합니다. 전송 응답이 끊겨 수신 여부를 알 수 없으면 pending 상태로 남겨 자동 재전송을 막습니다. 이때는 실제 수신과 실행 로그를 확인해 이력을 복구해야 합니다.

연결 초기화가 필요할 때만 봇의 개인 대화에 `/setup 임시영문숫자코드12자이상`을 보내고 1시간 안에 `pair`와 동일한 `pair_code`로 실행합니다. 번호는 봇이 해당 개인 대화에 보내며 GitHub 로그에 출력하지 않습니다.

## 로컬 검사

```text
python -m unittest discover -s tests -v
python -m briefing sources
python -m briefing preview
```

API 키는 환경변수로 전달합니다. `.env`를 자동으로 읽지 않습니다. 테스트에는 실제 키가 필요하지 않으며 외부 메시지를 보내지 않습니다. `tests/fixtures/legacy_*`는 기존 동작의 회귀 검사용 자료로 운영 설정이 아닙니다.

## 공식 문서

- GitHub 예약 실행: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule
- GitHub Actions 요금: https://docs.github.com/en/billing/concepts/product-billing/github-actions
- Gemini 요금: https://ai.google.dev/gemini-api/docs/pricing
- Gemini 한도: https://ai.google.dev/gemini-api/docs/rate-limits
- Telegram Bot API: https://core.telegram.org/bots/api
