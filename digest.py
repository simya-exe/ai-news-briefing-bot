# -*- coding: utf-8 -*-
"""
digest.py — pending 큐를 Claude 로 큐레이션해서 하루 한 번 텔레그램으로 보낸다.

fetch_and_send.py 가 2시간마다 수집해 state.json 의 pending 에 쌓아두면,
이 스크립트가 하루 한 번 그걸 전부 읽고:
  1. 주안님 작업 맥락(context.md)에 비춰 중요한 것을 고르고
  2. 상위 항목은 web_fetch 로 원문을 실제로 읽어서
  3. "왜 중요한가 / 주안님한테는" 까지 쓴 브리핑을 만든다
발송에 성공하면 pending 을 비운다(실패하면 다음 실행에서 재시도된다).

사용법:
  python digest.py              # 큐레이션 + 발송
  python digest.py --dry-run    # 발송/큐 비우기 없이 결과만 출력
"""

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import anthropic

from fetch_and_send import (
    CONFIG_PATH,
    EXAMPLE_CONFIG_PATH,
    STATE_PATH,
    TELEGRAM_MSG_LIMIT,
    load_json,
    log,
    send_telegram,
)

BASE_DIR = Path(__file__).resolve().parent
CONTEXT_PATH = BASE_DIR / "context.md"

MODEL = "claude-opus-5"
MAX_TOKENS = 8000
MAX_FETCHES = 12          # web_fetch 호출 상한 — 비용/시간 통제
MAX_PAUSE_RESUMES = 4     # 서버 도구 루프가 pause_turn 으로 끊길 때 재개 횟수
KST = timezone(timedelta(hours=9))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


SYSTEM_TEMPLATE = """\
너는 주안님 전용 AI 뉴스 브리핑 편집자다. 매일 아침 하나의 브리핑을 쓴다.

아래는 주안님이 지금 하고 있는 일이다. 항목의 중요도는 전부 이 맥락 기준으로 판단한다.

{context}

# 작성 규칙

## 선별
- 받은 항목 전체를 훑고, 그중 **{deep_dive}개**만 심층으로 다룬다.
- 선별 기준은 화제성이 아니라 **주안님 작업에 실제로 영향을 주는가**다.
  범용 AI 업계 뉴스(투자, 채용, 규제)는 판도가 바뀌는 수준이 아니면 제외한다.
- 심층으로 고른 항목은 **반드시 web_fetch 로 원문을 읽고 쓴다.** 제목만 보고
  내용을 추측해서 쓰면 안 된다. 원문을 읽을 수 없으면 그 항목은 심층에서 빼고
  다음 후보로 넘어간다.

## 심층 항목 형식 (항목당 3문단, 각 문단 2~4문장)
1. **무엇인가** — 원문에서 확인한 사실만. 수치·모델명·라이선스처럼 구체적인 것.
2. **왜 중요한가** — 이 분야 맥락에서 무엇이 달라지는가.
3. **주안님한테는** — 위 작업 맥락과 연결. 어디에 쓸 수 있는지, 무엇을 대체하는지,
   기존 환경(4070 SUPER 12GB / 런팟 / ComfyUI)에서 돌아가는지, 걸림돌은 무엇인지.
   억지로 엮지 말 것. 정말 관련이 없으면 "직접 관련은 없지만 알아둘 것" 으로 짧게 쓴다.

## 나머지
- 심층에 들지 못한 항목 중 볼 만한 것만 카테고리별로 한 줄씩. 최대 8개.
- 나머지는 마지막에 "(선별 제외 N건)" 으로 숫자만 남긴다.

## 문체
- 한국어. 단정적이고 짧은 문장. 과장·감탄·이모지 금지.
- 확인 못 한 건 쓰지 않는다. 추측이면 추측이라고 밝힌다.
- 기술 용어·모델명·수치는 원문 그대로.

## 출력 형식 — 텔레그램 HTML
- **허용 태그는 <b>, <i>, <a href="URL"> 뿐이다.** 마크다운(**, ##, -)은 쓰지 않는다.
- 태그 밖의 &, <, > 는 각각 &amp;, &lt;, &gt; 로 이스케이프한다.
- 하나의 태그가 빈 줄(문단 경계)을 넘지 않게 한다. 긴 글은 문단 단위로 쪼개 보낸다.
- 링크는 각 항목 끝에 <a href="원문URL">원문</a> 형태로 하나씩.
- 구분선은 ━ 문자를 쓴다.
- 전체 분량 2500~3500자.

첫 줄은 다음 형식으로 시작한다:
<b>심야 브리핑 — {date}</b>
"""

USER_TEMPLATE = """\
오늘 수집된 항목 {count}건이다. 규칙대로 브리핑을 작성해라.

{items}
"""


def build_items_block(pending, categories):
    """카테고리별로 묶어서 모델에 넘길 항목 목록 텍스트를 만든다."""
    label_of = {c["key"]: c["label"] for c in categories}
    grouped = {}
    for p in pending:
        grouped.setdefault(p.get("category", "etc"), []).append(p)

    lines = []
    for key, items in grouped.items():
        lines.append(f"\n## {label_of.get(key, key)}")
        for p in items:
            lines.append(f"- [{p.get('source','?')}] {p.get('title','')}\n  {p.get('link','')}")
    return "\n".join(lines)


def curate(system_prompt: str, user_prompt: str) -> str:
    """Claude 호출. 서버 도구(web_fetch) 때문에 pause_turn 이 오면 이어서 재개한다."""
    client = anthropic.Anthropic(timeout=900.0)
    messages = [{"role": "user", "content": user_prompt}]
    tools = [{
        "type": "web_fetch_20260209",
        "name": "web_fetch",
        "max_uses": MAX_FETCHES,
    }]

    response = None
    for attempt in range(MAX_PAUSE_RESUMES + 1):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            tools=tools,
            messages=messages,
        )
        if response.stop_reason != "pause_turn":
            break
        # 서버 도구 반복 상한에 걸린 것 — 대화를 이어붙여 재개한다.
        log(f"pause_turn — 재개 ({attempt + 1}/{MAX_PAUSE_RESUMES})")
        messages.append({"role": "assistant", "content": response.content})

    if response.stop_reason == "refusal":
        raise RuntimeError(f"모델이 응답을 거부했다: {response.stop_details}")

    usage = response.usage
    log(f"입력 {usage.input_tokens} / 출력 {usage.output_tokens} 토큰 "
        f"(stop_reason={response.stop_reason})")
    if response.stop_reason == "max_tokens":
        log("경고: max_tokens 로 잘렸다. MAX_TOKENS 를 올려야 한다.")

    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise RuntimeError("모델 응답에 텍스트가 없다.")
    return text


def split_for_telegram(text: str):
    """문단(빈 줄) 경계로만 쪼갠다 — HTML 태그가 잘리지 않도록."""
    paragraphs = text.split("\n\n")
    messages, current = [], ""
    for para in paragraphs:
        candidate = (current + "\n\n" + para) if current else para
        if len(candidate) > TELEGRAM_MSG_LIMIT and current:
            messages.append(current)
            current = para
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


def main() -> int:
    dry_run = "--dry-run" in sys.argv

    config_path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    config = load_json(config_path, {})
    categories = config.get("categories") or []
    deep_dive = int(config.get("deep_dive_count", 3))

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or config.get("bot_token", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or config.get("chat_id", "")
    if not dry_run and (not bot_token or not chat_id):
        log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 없다.")
        return 1
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("ANTHROPIC_API_KEY 가 없다.")
        return 1

    state = load_json(STATE_PATH, {"seen": {}, "pending": []})
    pending = state.get("pending") or []
    if not pending:
        log("pending 큐가 비어 있다. 발송 생략.")
        return 0

    if not CONTEXT_PATH.exists():
        log("context.md 가 없다 — 이 파일이 브리핑의 판단 기준이다.")
        return 1
    context = CONTEXT_PATH.read_text(encoding="utf-8").strip()

    today = datetime.now(KST).strftime("%Y-%m-%d (%a)")
    system_prompt = SYSTEM_TEMPLATE.format(
        context=context, deep_dive=deep_dive, date=today,
    )
    user_prompt = USER_TEMPLATE.format(
        count=len(pending), items=build_items_block(pending, categories),
    )

    log(f"큐레이션 시작 — pending {len(pending)}건, 모델 {MODEL}")
    briefing = curate(system_prompt, user_prompt)
    messages = split_for_telegram(briefing)

    if dry_run:
        log(f"[dry-run] 메시지 {len(messages)}개 / 총 {len(briefing)}자 — 발송 생략")
        print("=" * 60)
        print(briefing)
        return 0

    for msg in messages:
        try:
            send_telegram(bot_token, chat_id, msg)
        except Exception as e:
            # HTML 파싱 실패로 400 이 나도 브리핑 자체는 살려서 보낸다.
            log(f"HTML 발송 실패({e}) — 서식 없이 재시도")
            send_telegram(bot_token, chat_id, msg, parse_mode="")
    log(f"브리핑 발송 완료 ({len(messages)}개 메시지 / {len(briefing)}자)")

    # 발송에 성공했을 때만 큐를 비운다.
    state["pending"] = []
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
