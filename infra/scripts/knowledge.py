"""家族ノートをナレッジベースへ取り込む。

  KNOWLEDGE_DIR=~/family-notes uv run --with boto3 python infra/scripts/knowledge.py sync  # 置き場へ写して取り込み、終わるまで待つ
  uv run --with boto3 python infra/scripts/knowledge.py ask "質問"                          # 検索の結果を見る

元の文書は KNOWLEDGE_DIR のフォルダの *.md（家族の情報なので、このリポジトリへは入れない）。
README.md はフォルダの説明として取り込まない。
"""

import json
import os
import sys
import time
from pathlib import Path

import boto3

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
NAME = "agentcore-line-chatbot"
NOTES = Path(os.environ.get("KNOWLEDGE_DIR", "family-notes")).expanduser()
session = boto3.Session(region_name=REGION)
agent = session.client("bedrock-agent")
runtime = session.client("bedrock-agent-runtime")
s3 = session.client("s3")


def ids():
    # cdkd は CloudFormation のスタックを作らないので、出力値は名前から引く
    kb = next(k for k in agent.list_knowledge_bases()["knowledgeBaseSummaries"] if k["name"] == f"{NAME}-kb")
    ds = next(d for d in agent.list_data_sources(knowledgeBaseId=kb["knowledgeBaseId"])["dataSourceSummaries"]
              if d["name"] == f"{NAME}-kb-s3")
    return kb["knowledgeBaseId"], ds["dataSourceId"]


def sync():
    bucket = f"{NAME}-knowledge-{session.client('sts').get_caller_identity()['Account']}"
    files = sorted(p for p in NOTES.glob("*.md") if p.name != "README.md")
    keep = {f"kb/{p.name}" for p in files}
    for p in files:
        s3.put_object(Bucket=bucket, Key=f"kb/{p.name}", Body=p.read_bytes(), ContentType="text/markdown; charset=utf-8")
    for obj in s3.list_objects_v2(Bucket=bucket, Prefix="kb/").get("Contents", []):
        if obj["Key"] not in keep:  # ノートから消したファイルは置き場からも消す
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
    kb, ds = ids()
    job = agent.start_ingestion_job(knowledgeBaseId=kb, dataSourceId=ds)["ingestionJob"]
    started = time.time()
    while job["status"] not in ("COMPLETE", "FAILED", "STOPPED"):
        time.sleep(10)
        job = agent.get_ingestion_job(knowledgeBaseId=kb, dataSourceId=ds,
                                      ingestionJobId=job["ingestionJobId"])["ingestionJob"]
    print(json.dumps({"files": [p.name for p in files], "status": job["status"],
                      "seconds": round(time.time() - started), "statistics": job.get("statistics"),
                      "failureReasons": job.get("failureReasons")}, ensure_ascii=False, default=str, indent=1))
    if job["status"] != "COMPLETE":
        raise SystemExit(1)


def ask(text):
    kb, _ = ids()
    res = runtime.retrieve(knowledgeBaseId=kb, retrievalQuery={"text": text},
                           retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": 5}})
    for r in res["retrievalResults"]:
        print(round(r.get("score", 0), 3), r["content"]["text"].replace("\n", " ")[:160])


if __name__ == "__main__":
    {"sync": sync, "ask": lambda: ask(sys.argv[2])}[sys.argv[1]]()
