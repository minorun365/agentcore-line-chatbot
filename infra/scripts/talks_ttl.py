#!/usr/bin/env python3
"""会話のあらすじ（agentcore_line_chatbot_talks の方式 daily）に、消えるまでの日数を設定して確かめる。

  uv run --with boto3 python infra/scripts/talks_ttl.py        # 今の設定を見る
  uv run --with boto3 python infra/scripts/talks_ttl.py 90     # 90日にする（最短31日）

CDK（aws-cdk-lib 2.274.0）ではまだ書けない項目なので、API で設定している。Memory を作り直したら打ち直す。
"""

import os
import sys

import boto3

NAME = "agentcore_line_chatbot_talks"
STRATEGY = "daily"


def main() -> int:
    client = boto3.Session(region_name=os.environ.get("AWS_REGION", "ap-northeast-1")).client("bedrock-agentcore-control")
    memory_id = next(m["id"] for m in client.list_memories()["memories"] if m["id"].startswith(NAME))
    strategy = next(s for s in client.get_memory(memoryId=memory_id)["memory"]["strategies"] if s["name"] == STRATEGY)
    if len(sys.argv) > 1:
        client.update_memory(memoryId=memory_id, memoryStrategies={"modifyMemoryStrategies": [{
            "memoryStrategyId": strategy["strategyId"],
            "recordExpirySpecification": {"recordExpiryDurationDays": int(sys.argv[1])}}]})
        strategy = next(s for s in client.get_memory(memoryId=memory_id)["memory"]["strategies"] if s["name"] == STRATEGY)
    print(memory_id, strategy["strategyId"], strategy.get("status"),
          "期限:", strategy.get("recordExpirySpecification") or strategy.get("recordExpiryDurationDays") or "なし（消えない）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
