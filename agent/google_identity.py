"""Google の鍵を AgentCore Identity のトークン保管庫から受け取る。

オーナーの Google アカウントへの許可（メールの読み取りと予定の読み書き）は、手元で1回だけ
`infra/scripts/google_identity.py auth` を打って取る。更新用トークンは保管庫が持ち、期限が来たら保管庫が
新しい鍵に替えて返すので、エージェントは秘密の値を持たない。

- 身元（ワークロード ID）: GOOGLE_WORKLOAD。エージェントの実行環境に自動で付くものとは別に、名前を決めて作ってある
- 利用者: GOOGLE_USER（オーナー1人。家族の誰が聞いても、オーナーのアカウントを読む）
- 鍵の発行元（資格情報プロバイダー）: GOOGLE_PROVIDER

範囲（SCOPES）と Google 独自の指定（CUSTOM）は手元で許可したときと同じものを毎回そろえて頼む。違うと保管庫は手持ちの鍵を返さず、
許可のやり直しを求めてくるため。新しい範囲を足すときは、ここを変えてから auth を打ち直す。
"""

import json
import os
import time

import boto3

WORKLOAD = os.environ.get("GOOGLE_WORKLOAD", "agentcore-line-chatbot")
USER = os.environ.get("GOOGLE_USER", "owner")
PROVIDER = os.environ.get("GOOGLE_PROVIDER", "agentcore-line-chatbot-google")
RETURN_URL = os.environ.get("GOOGLE_RETURN_URL", "http://localhost:9090/oauth2/callback")
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]
# Google 独自の指定。access_type=offline は更新用トークンを返してもらうため（AgentCore の文書どおり）、prompt=consent は
# 前に許可したことがあっても更新用トークンを必ず返してもらうため、login_hint は使うアカウントを選ばせるため（GOOGLE_LOGIN_HINT。空なら付けない）。
# 保管庫は範囲だけでなくこの指定まで同じ頼み方にしか鍵を返さないので、手元の許可とエージェントで同じものを使う
LOGIN_HINT = os.environ.get("GOOGLE_LOGIN_HINT", "")
CUSTOM = {"access_type": "offline", "prompt": "consent", **({"login_hint": LOGIN_HINT} if LOGIN_HINT else {})}
_cache = {"token": "", "until": 0.0}


class NeedsConsent(Exception):
    """保管庫に鍵が無い（まだ許可していない、または取り消された）。"""


def access_token() -> str:
    """Google API に渡す鍵。保管庫に無ければ NeedsConsent。"""
    if _cache["token"] and time.time() < _cache["until"]:
        return _cache["token"]
    client = boto3.client("bedrock-agentcore")
    workload = client.get_workload_access_token_for_user_id(workloadName=WORKLOAD, userId=USER)["workloadAccessToken"]
    resp = client.get_resource_oauth2_token(
        workloadIdentityToken=workload, resourceCredentialProviderName=PROVIDER, scopes=SCOPES,
        oauth2Flow="USER_FEDERATION", resourceOauth2ReturnUrl=RETURN_URL, customParameters=CUSTOM)
    token = resp.get("accessToken")
    if not token:
        print(json.dumps({"event": "google_consent_needed"}))
        raise NeedsConsent()
    # Google の鍵は1時間もつ。期限の手前で取り直す
    _cache.update(token=token, until=time.time() + 40 * 60)
    return token


def forget() -> None:
    """Google に断られた鍵を手元から捨てる（次は保管庫から取り直す）。"""
    _cache.update(token="", until=0.0)
