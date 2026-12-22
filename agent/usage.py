"""モデル呼び出し1回ごとのトークン数と費用を、CloudWatch のメトリクスとして残す。

ログへ EMF（Embedded Metric Format）の1行を出すと、CloudWatch が名前空間 AgentCoreLineChatbot のメトリクスに
取り込む。ランタイムのログは7日で消えるが、メトリクスは15か月残るので、月ごとの費用をあとから数えられる。
出すのは道（claude_api / bedrock）・モデル・トークン数・費用だけで、会話の中身は出さない。

費用は Claude API の定価（100万トークンあたりのドル）で数える。Claude API の分はクレジットで払い、
Bedrock の分は AWS の請求に載る。
"""

import json
import time

NAMESPACE = "AgentCoreLineChatbot"
KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")
NAMES = ("InputTokens", "OutputTokens", "CacheReadTokens", "CacheWriteTokens")
# 入力・出力・キャッシュの読み出し・キャッシュの書き込み（ドル／100万トークン）
RATES = {
    "opus": (4.0, 20.0, 0.20, 5.0),
    "sonnet": (2.0, 10.0, 0.10, 2.50),
    "haiku": (0.10, 0.50, 0.01, 0.125),
}


def usd(model_id, usage):
    """このモデルの呼び出し1回の費用（ドル）。単価の分からないモデルは0"""
    rate = next((r for k, r in RATES.items() if k in (model_id or "")), None)
    if rate is None:
        return 0.0
    return sum((usage.get(k) or 0) * r for k, r in zip(KEYS, rate)) / 1_000_000


def record(route, model_id, usage):
    """呼び出し1回分を EMF の1行で出す"""
    values = {n: int(usage.get(k) or 0) for k, n in zip(KEYS, NAMES)}
    line = {
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": NAMESPACE, "Dimensions": [["Route"], []],
            "Metrics": [{"Name": n, "Unit": "Count"} for n in NAMES]
            + [{"Name": "CostUSD", "Unit": "None"}, {"Name": "ModelCalls", "Unit": "Count"}]}]},
        "Route": route, "Model": model_id, **values,
        "CostUSD": round(usd(model_id, usage), 6), "ModelCalls": 1,
    }
    print(json.dumps(line), flush=True)


async def metered(events, route, model_id):
    """モデルの出来事をそのまま流し、最後の metadata に載った使用量を記録する"""
    async for event in events:
        meta = event.get("metadata") if isinstance(event, dict) else None
        if meta and meta.get("usage"):
            try:
                record(route, model_id, meta["usage"])
            except Exception:  # 記録の失敗で回答を止めない
                pass
        yield event
