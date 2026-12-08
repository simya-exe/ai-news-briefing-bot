# -*- coding: utf-8 -*-
"""
publish.py — briefings/ 에 새로 올라온 브리핑을 텔레그램으로 보낸다.

Claude routine 이 주 1회(일요일) briefings/YYYY-MM-DD.html 을 커밋하면 GitHub Actions 가 이걸 실행한다.
발송에 성공한 파일은 state.json 의 published 에 기록해 두 번 보내지 않는다.
발송이 끝나면 pending 큐를 비운다(그 내용이 브리핑에 반영됐으므로).

사용법:
  python publish.py              # 미발송 브리핑 발송
  python publish.py --dry-run    # 발송/state 갱신 없이 확인만
"""

import json
import os
import sys
from pathlib import Path

from fetch_and_send import STATE_PATH, TELEGRAM_MSG_LIMIT, load_json, log, send_telegram

BASE_DIR = Path(__file__).resolve().parent
BRIEFINGS_DIR = BASE_DIR / "briefings"
MAX_PUBLISHED_MEMORY = 90       # 발송 기록 보관 개수


def split_for_telegram(text: str):
    """문단(빈 줄) 경계로만 쪼갠다 — HTML 태그가 중간에 잘리지 않도록."""
    messages, current = [], ""
    for para in text.split("\n\n"):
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

    if not BRIEFINGS_DIR.exists():
        log("briefings/ 없음. 발송할 것이 없다.")
        return 0

    state = load_json(STATE_PATH, {"seen": {}, "pending": [], "published": []})
    published = state.setdefault("published", [])
    published_set = set(published)

    todo = sorted(
        p for p in BRIEFINGS_DIR.glob("*.html") if p.name not in published_set
    )
    if not todo:
        log("새 브리핑 없음.")
        return 0

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not dry_run and (not bot_token or not chat_id):
        log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 없다.")
        return 1

    for path in todo:
        body = path.read_text(encoding="utf-8").strip()
        if not body:
            log(f"[{path.name}] 내용이 비어 있다 — 건너뜀")
            continue
        messages = split_for_telegram(body)

        if dry_run:
            log(f"[dry-run] {path.name}: {len(messages)}개 메시지 / {len(body)}자")
            print("=" * 60)
            print(body[:2000])
            continue

        for msg in messages:
            try:
                send_telegram(bot_token, chat_id, msg)
            except Exception as e:
                # HTML 파싱 실패로 400 이 나도 브리핑 자체는 살려 보낸다.
                log(f"HTML 발송 실패({e}) — 서식 없이 재시도")
                send_telegram(bot_token, chat_id, msg, parse_mode="")
        log(f"[{path.name}] 발송 완료 — {len(messages)}개 메시지 / {len(body)}자")
        published.append(path.name)

    if dry_run:
        return 0

    # 브리핑에 반영된 항목이므로 큐를 비운다. seen 은 유지(재발송 방지).
    state["pending"] = []
    state["published"] = published[-MAX_PUBLISHED_MEMORY:]
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
