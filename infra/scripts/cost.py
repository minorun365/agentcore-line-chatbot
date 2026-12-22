"""LINE エージェントのモデル費用を日ごと・道ごとに数える（agent/usage.py が出すメトリクスを読む）。

使い方：uv run -q --no-project --with boto3 python infra/scripts/cost.py [日数]
既定は30日。日付は JST、円は 1ドル150円で換算する。"""

import datetime
import os
import sys

import boto3

DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 30
YEN = 150
JST = datetime.timezone(datetime.timedelta(hours=9))

cw = boto3.client("cloudwatch", region_name=os.environ.get("AWS_REGION", "ap-northeast-1"))
today = datetime.datetime.now(JST).replace(hour=0, minute=0, second=0, microsecond=0)
start, end = today - datetime.timedelta(days=DAYS - 1), today + datetime.timedelta(days=1)
queries = []
for i, route in enumerate(("claude_api", "bedrock")):
    for j, name in enumerate(("CostUSD", "ModelCalls")):
        queries.append({"Id": f"q{i}{j}", "Label": f"{route}|{name}", "MetricStat": {"Metric": {
            "Namespace": "AgentCoreLineChatbot", "MetricName": name,
            "Dimensions": [{"Name": "Route", "Value": route}]}, "Period": 86400, "Stat": "Sum"}})
res = cw.get_metric_data(MetricDataQueries=queries, StartTime=start, EndTime=end, LabelOptions={"Timezone": "+0900"})

days = {}
for r in res["MetricDataResults"]:
    route, name = r["Label"].split("|")
    for t, v in zip(r["Timestamps"], r["Values"]):
        days.setdefault(t.astimezone(JST).date(), {}).setdefault(route, {})[name] = v

total = 0.0
print("日付            Claude API          Bedrock             計")
for d in sorted(days):
    row = days[d]
    usd = sum(x.get("CostUSD", 0) for x in row.values())
    total += usd
    cells = [f"{row.get(k, {}).get('ModelCalls', 0):>3.0f}回 ${row.get(k, {}).get('CostUSD', 0):6.2f}" for k in ("claude_api", "bedrock")]
    print(f"{d}（{'月火水木金土日'[d.weekday()]}）  {cells[0]}    {cells[1]}    ${usd:6.2f}（約{usd * YEN:,.0f}円）")
n = (today.date() - min(days)).days + 1 if days else 1  # 呼ばれなかった日も数に入れる
print(f"合計 ${total:.2f}（約{total * YEN:,.0f}円）／最初の記録から{n}日の平均 1日約{total * YEN / n:,.0f}円・30日換算 約{total * YEN / n * 30:,.0f}円")
