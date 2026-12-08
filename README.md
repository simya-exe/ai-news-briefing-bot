# ai-news-briefing-bot

> 공개용 정리본이다. 실제 운영은 비공개 저장소에서 하고, 이 저장소에는 코드·워크플로·문서와 예시 브리핑 한 편(`examples/`)만 둔다. 수집 데이터(`state.json`)는 비워 두었고 이 저장소의 Actions는 꺼 두었다.

AI 뉴스 18개 소스를 모아 **매주 일요일 아침 10시(KST) 무렵 텔레그램으로 주간 요약**을 보낸다.
단순 헤드라인 나열이 아니라, 주안님 작업 맥락(`context.md`)에 비춰 지난 7일 가운데
세 계정 작업에 실제로 걸리는 5~7건을 골라 원문을 읽고 "무엇인가 / 주안님한테는" 을
1,500~2,200자로 짧게 쓴다.

**API 비용 0원.** 큐레이션은 Claude Code 클라우드 routine 이 구독 사용량으로 처리한다.

## 구조

```
GitHub Actions (collect.yml)        2시간마다 · 24시간 무인
  └→ 18개 소스 수집 → 짧은 항목은 원문 본문까지 확보(full)
     → state.json 의 pending 큐에 누적 · 커밋

Claude routine (클라우드)            매주 일요일 09:30 KST 시작 · PC 꺼져 있어도 실행
  └→ 레포 clone → pending_view.py --index 로 목록 + context.md 읽고 후보 20건 이내
     → pending_view.py --show 로 후보 본문(수집해 둔 full/summary)만 읽고 5~7건 작성
       (routine 샌드박스는 GitHub 외 호스트가 403 이라 WebFetch 를 쓰지 않는다)
     → briefings/YYYY-MM-DD.html 커밋 · 푸시

GitHub Actions (publish.yml)         briefings/** push 감지 (+ 일요일 10:00 KST cron 안전망)
  └→ 텔레그램 발송 → pending 비우기
```

수집과 발송을 나눈 이유: 하루 한 번만 훑으면 The Decoder처럼 피드 회전이 빠른 소스를 놓친다.
2시간마다 쌓아두고 일주일에 한 번 정리해서 보낸다. 일주일치 pending 은 수백 건·수십만 자라
routine 이 통째로 읽지 않고 `pending_view.py` 로 목록과 본문을 나눠 본다.

## 소스 (18종)

전부 실존 검증 후 채택. `config.json` 의 `sources` 에서 추가·제거(`enabled: false`).

| 카테고리 | 소스 |
|---|---|
| **design** — AI 디자인·비주얼 | r/StableDiffusion, r/comfyui, Creative Bloq AI |
| **llm** — LLM 프론티어 | OpenAI News, Google DeepMind, The Decoder, Simon Willison, 量子位 QbitAI, TechCrunch AI, AI타임스, HuggingNews |
| **tools** — ComfyUI·HF/GitHub | ComfyUI/Manager 릴리스, HF 인기 이미지·영상모델, HF Daily Papers, GitHub ComfyUI 인기레포, HF Blog |

**공식 RSS 가 없어 제외된 것**: Anthropic, xAI, Midjourney (404/403). 해당 소식은
The Decoder·Simon Willison·量子位·r/StableDiffusion 이 대신 커버한다.
Civitai API 는 `nsfw=false` 로도 성인 모델이 상위에 나와 제외했다.

## 소스 타입

| `type` | 설명 |
|---|---|
| `rss` | RSS 2.0 / Atom |
| `huggingnews` | RSS 미제공 → `__data.json` (SvelteKit devalue) 파싱 |
| `hf_papers` | HF Daily Papers API |
| `hf_models` | HF 인기 모델. **`pipeline_tag` 필터 필수** — 없으면 LLM 이 상위를 독식한다 |
| `github_search` | 저장소 검색. `GITHUB_TOKEN` 있으면 rate limit 60/h → 5000/h |

## 셋업

### 1. 텔레그램 봇 (1회)

1. **@BotFather** → `/newbot` → 토큰 복사
2. 만든 봇과 대화방 열고 아무 메시지나 전송 (봇이 먼저 말 걸 수 없음)
3. `https://api.telegram.org/bot<TOKEN>/getUpdates` 접속 → `"chat":{"id":...}` 확인

### 2. GitHub Actions 시크릿

```bash
gh secret set TELEGRAM_BOT_TOKEN --repo simya-exe/ai-news-briefing-bot
gh secret set TELEGRAM_CHAT_ID   --repo simya-exe/ai-news-briefing-bot
```

`GITHUB_TOKEN` 은 Actions 가 자동 제공한다.

### 3. Claude routine 등록

Claude Code 에서 `/schedule` — 매주 일요일 09:30 KST(cron `30 0 * * 0` UTC), 이 저장소 지정.
프롬프트는 `ROUTINE_PROMPT.md` 참조. 그 파일을 고쳐도 서버의 루틴은 바뀌지 않으니 루틴도 같이 갱신한다.

- **`ANTHROPIC_API_KEY` 환경변수가 설정돼 있으면 `/schedule` 이 숨겨진다** (claude.ai 로그인 필요)
- routine 이 `main` 에 직접 push 하도록 "Allow unrestricted branch pushes" 를 켜면
  publish 가 push 트리거로 즉시 돈다. 꺼두면 일요일 10:00 KST cron 안전망이 처리한다.
- 원문 읽기가 막히면(403 `host_not_allowed`) routine 환경 설정에서 도메인을 추가한다.

## 로컬 실행

```powershell
Copy-Item config.example.json config.json   # bot_token / chat_id 채우기

py fetch_and_send.py --dry-run   # 수집 결과만 출력 (발송·저장 없음)
py fetch_and_send.py --collect   # pending 큐에 누적 (기본 동작)
py fetch_and_send.py --send      # 큐레이션 없이 원본 형태로 즉시 발송
py publish.py --dry-run          # 미발송 브리핑 확인

py pending_view.py --index                 # pending 한 줄 목록(번호·수집일·카테고리·출처·제목·full 유무)
py pending_view.py --show 12,45 --limit 2500   # 번호 항목 본문(한 번에 30건, 항목당 글자 상한)
```

## 파일

| 파일 | 역할 |
|---|---|
| `fetch_and_send.py` | 수집 → pending 큐. 소스 파서 전부 여기 |
| `publish.py` | `briefings/*.html` → 텔레그램 발송, pending 비우기 |
| `pending_view.py` | pending 큐 보기(읽기 전용). routine 이 목록·본문을 나눠 읽는 도구 |
| `context.md` | **브리핑 판단 기준.** 작업이 바뀌면 이 파일을 갱신해야 브리핑도 따라간다 |
| `BRIEFING_FORMAT.md` | routine 이 지킬 주간 요약 출력 규칙 |
| `digest.py` | Claude **API** 로 큐레이션하는 대체 경로(월 $8~16). routine 을 못 쓸 때만 |
| `config.json` | 토큰·소스 (git 제외) |
| `state.json` | `seen`(재발송 방지) · `pending`(발송 대기) · `published`(중복 발송 방지) |

## 알려진 것

- Reddit 은 IP당 총량 제한이라 연속 요청 시 429 → `HTTP_RETRIES` + `SOURCE_DELAY_SEC` 로 복구된다
- private 레포 Actions 무료 한도는 2000분/월. 2시간 간격 수집이 ~720분
- 예시 브리핑: `examples/briefing-2026-11-29.html`
- 발송이 실패하면 pending 을 비우지 않는다 — 다음 실행에서 재시도된다
