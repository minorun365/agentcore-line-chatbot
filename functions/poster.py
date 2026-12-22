"""投稿係：受け取った文を一字一句そのままグループへ投稿する（AI を通さない）。

呼び出し元は手元の line-say コマンド（Claude Code からの連絡）と、時刻の予約（リマインド）。
"""

import json
import time
import uuid

import shared


def handler(event, _context):
    text = (event.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "text が空です"}
    values = shared.params()
    group_id = values.get("group-id")
    if not group_id:
        return {"ok": False, "error": "グループIDが未設定です"}
    shared.line_push(values["line-channel-access-token"], group_id, text)
    shared.log_chat("post", event.get("source", "post"), text, int(time.time() * 1000), f"post-{uuid.uuid4().hex[:12]}")
    print(json.dumps({"posted": True, "source": event.get("source", "post"), "chars": len(text)}))
    return {"ok": True, "chars": len(text)}
