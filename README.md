# AI·소비재 텔레그램 브리핑

AI Labs·CSP부터 GPU/ASIC·메모리·기판·전력·냉각·ESS까지의 변화와, 국내외 소비재 트렌드·업황을 한국어 제목·사실 요약·출처 링크로 받는 개인용 봇입니다. 별도 대화 기능은 없습니다.

## 현재 상태

- 프로그램과 로컬 자동 테스트를 제공한 초기 버전입니다. 사용자 GitHub 저장소에 아직 배포하거나 실제 API 키로 실행한 상태가 아닙니다.
- 이 제작 환경에서는 GitHub 및 뉴스 사이트 직접 네트워크 요청이 제한되어, 실제 RSS·Gemini·텔레그램 연결 성공은 아래 GitHub Actions 시험에서 확인해야 합니다.
- 국내/해외 매체를 후보 목록으로 설정했습니다. 매체별 유료벽·robots 정책·RSS 변경에 따라 기사 접근 수준이 다릅니다. 6개 매체 전체 본문을 확보했다고 전제하지 않습니다.

## 1. 파일 업로드

대상 저장소: https://github.com/ajw231/issue_collection_telegram

ZIP을 풀고 **안쪽의 파일과 폴더 전체**를 저장소 최상위에 올립니다. ZIP 파일 자체를 올리는 것이 아닙니다.

최상위에 `config.json`, `sources.json`, `README.md`, `briefing/`, `tests/`, `.github/workflows/`가 있어야 합니다. `.github` 폴더가 빠지면 Actions가 나타나지 않습니다. 기존 비밀키 설정은 유지합니다.

`Settings → Secrets and variables → Actions → Secrets`에 다음 이름이 정확히 있어야 합니다.

| 이름 | 용도 |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather 발급 토큰 |
| `TELEGRAM_CHAT_ID` | 본인 개인 대화방 번호 |
| `GEMINI_API_KEY` | Gemini API 키 |

코드·README·채팅에 실제 키를 적지 마세요. 키를 과거 파일에 커밋했다면 키를 재발급하고 Secrets를 교체해야 합니다. GitHub Secrets의 값은 이 프로그램 제작자가 조회하지 않습니다.

## 2. 대화방 번호가 없으면 pair부터

`TELEGRAM_CHAT_ID`까지 이미 등록했다면 이 단계는 생략합니다.

1. 텔레그램에서 만든 봇을 열고 시작을 누릅니다.
2. 본인만 쓸 임시 영문·숫자 코드 12자 이상을 정합니다.
3. 봇에 `/setup 본인이정한영문숫자코드` 메시지를 보냅니다. 예시 문구 대신 실제 영문·숫자 코드를 넣습니다.
4. 1시간 안에 GitHub `Actions → AI Consumer Briefing → Run workflow`에서 `mode=pair`, `pair_code=같은 코드`로 실행합니다.
5. 봇이 본인 개인 대화방에 숫자를 보내면 `TELEGRAM_CHAT_ID` Secret으로 등록합니다. 번호는 GitHub 실행 로그에 출력하지 않습니다.

pair는 정확히 일치하는 코드를 보낸 최근 개인 대화가 하나일 때만 작동합니다. 다른 사람의 `/start`만 보고 임의로 수신자를 정하지 않습니다. 실행 시각과 임시 코드는 workflow 입력에서 볼 수 있으므로 코드에 비밀번호를 쓰지 마세요.

## 3. 연결 확인 → 정보원 확인 → 미리보기

같은 `Run workflow`에서 다음 순서로 실행합니다.

| mode | 결과 | 텔레그램 전송 |
|---|---|---|
| `check` | 봇·대화방·Gemini 소량 호출 확인 | 연결 확인 메시지 1개 |
| `sources` | 실제 뉴스 목록 접근·기간 내 후보 수 확인 | 없음 |
| `preview` | 수집·한국어 요약·검수 결과 생성 | 없음 |
| `send` | 지금 브리핑 전송. 해당 집계 기간 중복 발송 방지 | 있음 |

`sources`, `preview` 결과는 완료한 실행 페이지 하단 **Artifacts → briefing-preview-실행번호**를 내려받아 확인합니다. `source-health.json` 또는 `report.json`에 매체별 상태, 사용량, 실패 원인이 있습니다. `telegram-preview.html`을 열면 메시지 형태를 볼 수 있습니다. 공개 저장소의 실행 결과는 비공개 보관함이 아니므로 개인 자료를 입력하지 마세요.

`check` 성공은 API 호출이 가능하다는 의미입니다. 무료 요금제 여부를 판별하지는 못하므로 AI Studio에서 연결 프로젝트가 Free Tier인지 확인하세요. 결제가 연결된 프로젝트라면 동일 코드도 요금이 발생할 수 있습니다.

## 4. 자동 발송 활성화

실제 미리보기와 `send` 수신이 정상인 다음:

`Settings → Secrets and variables → Actions → Variables → New repository variable`

- Name: `ENABLE_DAILY`
- Value: `true`

이 값을 넣기 전에는 예약 실행이 건너뛰어집니다. Secrets가 아닌 **Variables** 탭입니다. 중지는 `ENABLE_DAILY`를 `false`로 변경합니다.

설정은 **매일 07:10 KST 준비 시작 → 07:30 KST 발송**입니다. 집계는 **전일 07:00 이상~당일 07:00 미만**입니다. 서버 시간은 UTC지만 코드와 안내 시각은 한국시간입니다. 주말에도 실행합니다.

GitHub 예약 실행 지연·누락이나 수집 지연이 있으면 도착이 늦거나 실행되지 않을 수 있습니다. 정각 도착을 보장하는 서비스는 아닙니다. 공개 저장소에서 60일 활동이 없으면 예약 중단 정책이 적용됩니다. 정상 발송은 발송 이력을 실제 커밋하므로 활동이 남지만, 장기 실패 때에는 직접 점검해야 합니다. 실행 실패는 Actions에서 확인하고 GitHub 알림도 켜두세요.

## 출처와 검증 범위

| 분야 | 국내 기본 3곳 | 해외 기본 3곳 |
|---|---|---|
| AI | 연합뉴스·전자신문·디일렉 | Reuters·CNBC·TechCrunch |
| 소비재 | 연합뉴스·한국경제·매일경제 | Reuters·CNBC·Retail Dive |

보완: CosmeticsDesign, FoodNavigator, Skift, OpenAI·NVIDIA·AWS 공식 발표. 기본 매체 수와 출처별 역할은 `sources.json`에서 관리합니다.

- 공식 RSS를 우선 읽습니다. RSS가 없거나 기간 내 후보가 없을 때 일부 매체는 Google News 검색 RSS를 **발견용**으로 사용합니다. 이 보조 경로는 비공식 인터페이스이므로 변경될 수 있습니다.
- 보조 목록에서 본문을 확보하지 못한 기사는 **제목만 확인**으로 표시합니다. 이를 한국어로 번역할 수는 있지만 본문을 읽은 것처럼 요약하거나 교차 확인했다고 표시하지 않습니다.
- 본문은 원문 도메인만 읽고 robots 제한과 명시적 유료벽을 존중합니다. RSS에 실린 짧은 설명은 본문과 별도 구분합니다.
- 요약의 근거 인용문이 실제 확보된 텍스트에 있는지 코드로 검사하고, 별도의 AI 검수 호출로 요약을 다시 점검합니다. 링크는 입력 출처에서만 가져오며 모델이 새 URL을 만들어 넣지 못합니다.
- `복수 출처 대조·자동`은 확보한 텍스트의 공통 사실을 자동 대조한 결과이며 사람의 독립 취재 인증이 아닙니다. 동일 통신사 재인용·동일 보도자료는 독립 확인으로 세지 않도록 규칙과 검수를 적용합니다. 자동 판별 오류 가능성은 남습니다.
- 공식 원문과 기사 내용이 대조되면 `공식 원문 대조·자동`, 근거가 부족하면 `단일 출처` 또는 `관련 보도·독립 확인 미충족`으로 표시합니다.
- 별도의 유료 웹검색·기사 전문 서비스는 사용하지 않습니다. 무료 RSS 목록과 확보한 원문 범위 밖의 사건은 놓칠 수 있으며, 이 버전은 전 세계 뉴스 전체를 완전하게 수집하는 서비스가 아닙니다.
- AI 분야는 AI 투자·수요와 연결되는 하단 산업 뉴스를 선택합니다. 소비재는 실적뿐 아니라 근거가 있는 새 브랜드·제품·소비 방식 변화를 포함합니다. 자체 투자 분석·수혜주 추천은 넣지 않습니다.

## 무료 사용과 기본 상한

- Python 3.12 표준 라이브러리만 사용해 패키지 설치가 없습니다.
- Gemini 기본 모델은 `gemini-2.5-flash-lite`이며, 실행당 최대 4회(분야별 요약·검수) 호출합니다. 무료 한도·모델 제공 여부는 계정과 시점에 따라 다릅니다.
- 기본 후보는 분야당 최대 36개, 최종 이슈는 최대 8개입니다. 숫자를 채우지 않으며 기준에 맞는 이슈가 없으면 생략합니다. `config.json`에서 조절합니다.
- quota/429 오류 시 다른 유료 모델로 전환하지 않습니다. 모든 요약이 실패하면 정상 브리핑으로 가장해 보내지 않고 실행 실패로 남깁니다. 한 분야만 실패하면 그 분야에 실패 사실을 표시합니다.
- `GEMINI_MODEL` Repository Variable로 모델을 지정할 수 있습니다. 다른 모델을 지정하기 전에 공식 요금표와 자신의 Free Tier 제공 여부를 확인해야 합니다.
- 공개 저장소의 표준 GitHub runner를 전제로 합니다. 비공개 저장소라면 계정 전체 무료 실행 사용량·저장 공간을 별도로 확인해야 합니다. 요약 준비 후 대기 시간도 runner 실행 시간에 포함됩니다.

## 중복 발송·쓰기 권한

발송 이력은 `.state/sent.json`에 날짜·내용 해시·전송 상태만 저장합니다. 키, 대화방 번호, 기사 전문은 저장하지 않습니다. 하루 동일 집계 기간의 `send` 재실행은 완료한 메시지를 재전송하지 않습니다.

전송 직전에 상태를 커밋하고, 성공 후 완료 상태를 커밋합니다. 따라서 GitHub Actions의 `contents: write` 권한 및 기본 브랜치 쓰기가 필요합니다. 조직 정책·브랜치 보호가 이를 막으면 첫 전송 전에 중단합니다. 필요하면 저장소 `Settings → Actions → General → Workflow permissions`에서 허용 상태를 확인합니다.

전송 응답이 끊겨 수신 여부가 불명확하면 `pending`을 남기고 자동 재전송하지 않습니다. 이 경우 텔레그램 수신 여부와 Actions 오류를 확인한 뒤 이력을 복구해야 합니다. 무작정 이력 파일을 지우면 중복 발송될 수 있습니다.

## 로컬 검사

```text
python -m unittest discover -s tests -v
python -m briefing sources
python -m briefing preview
```

API 키는 실행 환경변수로 전달합니다. `.env` 파일을 자동으로 읽지 않습니다. `preview`는 봇 토큰 없이도 가능하지만 Gemini 키는 필요합니다. 이 버전의 전달 시 로컬 테스트 통과 여부와 실제 외부 연결 시험 여부는 별도로 안내합니다.

## 공식 참고 문서

- Telegram 봇 생성: https://core.telegram.org/bots/tutorial
- Telegram Bot API: https://core.telegram.org/bots/api
- GitHub Secrets: https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets
- GitHub 예약 실행 제약: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule
- GitHub Actions 요금: https://docs.github.com/en/billing/concepts/product-billing/github-actions
- Gemini 요금: https://ai.google.dev/gemini-api/docs/pricing
- Gemini API 키: https://ai.google.dev/gemini-api/docs/api-key
