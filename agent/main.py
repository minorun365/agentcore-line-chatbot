"""LINE の家族グループで動くアシスタント（Strands Agents on AgentCore Runtime）。

呼び出しごとに会話の控えから直近のやり取りを読み、最終回答の1通だけを返す。
途中経過は返さない（LINE の通数を使わないため）。
"""

import os
from datetime import datetime, timedelta, timezone

from bedrock_agentcore import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel
from strands.models.anthropic import AnthropicModel

import brave
import fallback
import history
import memory
import prompt
import tools

JST = timezone(timedelta(hours=9))
MODEL_ID = os.environ.get("MODEL_ID", "global.anthropic.claude-sonnet-5-5")
MODEL_API = os.environ.get("MODEL_API", "claude-sonnet-5-5")
MAX_TOKENS = 1200

app = BedrockAgentCoreApp()


def build_input(text: str, images: list):
    """質問の文に、考える係が添えた画像（format と base64）を付けて Strands へ渡す形にする。"""
    if not images:
        return text
    labels = [f"{i}枚目: {img['label']}" for i, img in enumerate(images, 1) if img.get("label")]
    note = f"（グループに送られた写真{len(images)}枚を添えます）"
    if labels:  # 15分より前の写真を言葉で指したとき。誰がいつ送ったかを添えて、どれのことかを確かめられるようにする
        note = f"（この発言が指していそうな、グループに送られた写真{len(images)}枚を添えます。{'、'.join(labels)}）"
    return [{"text": f"{text}\n{note}"}, *history.image_blocks(images)]


def build_model():
    """Claude API を先に使い（ID 連携の設定があるときだけ）、使えなければ Bedrock で答える。"""
    make = fallback.anthropic_model(AnthropicModel, MODEL_API, MAX_TOKENS)
    return fallback.FallbackModel(make, BedrockModel(model_id=MODEL_ID, max_tokens=MAX_TOKENS))


@app.entrypoint
def invoke(payload, _context=None):
    question = (payload.get("prompt") or "").strip()
    if not question:
        return {"text": "ご用件を書いてからメンションしてください。"}
    brave.prime()  # 保管庫から Brave のキーを読むには、呼び出しの文脈にある workload token が要る
    speaker = payload.get("speaker") or "家族"
    # 会話から自動で覚えたこと（好み・家族の事実）のうち、今回の質問に近いものを先に思い出す
    remembered = memory.recall(f"{speaker}: {question}", history.names())
    turns, recent = history.recent_context(exclude_message_id=payload.get("messageId"),
                                           history_images=payload.get("historyImages") or {})
    agent = Agent(
        model=build_model(),
        system_prompt=prompt.build(datetime.now(JST), remembered, recent),
        tools=tools.ALL,
        messages=turns,
        callback_handler=None,
    )
    result = agent(build_input(f"{speaker}: {question}", payload.get("images") or []))
    return {"text": prompt.plain(str(result))}


if __name__ == "__main__":
    app.run()
