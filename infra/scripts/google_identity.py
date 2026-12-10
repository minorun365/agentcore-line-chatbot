#!/usr/bin/env python3
"""オーナーの Google アカウントへの許可を AgentCore Identity に預ける（エージェントは agent/google_identity.py で鍵を受け取る）。

  uv run --with boto3 python infra/scripts/google_identity.py setup   # 身元と鍵の発行元を作る（作り直しても同じ名前）
  uv run --with boto3 python infra/scripts/google_identity.py auth    # ブラウザで許可して、保管庫へ鍵を入れる
  uv run --with boto3 python infra/scripts/google_identity.py check   # 保管庫の鍵で Gmail とカレンダーが読めるか見る
  uv run --with boto3 python infra/scripts/google_identity.py url     # 待ち受けなしで許可の URL を出す（クラウドのセッション・スマホ向け）
  uv run --with boto3 python infra/scripts/google_identity.py finish  # url で出した許可を、本人が許可したあとに保管庫へ預ける

- url と finish は手元の待ち受けが無くても使える（リモートの環境やスマホから許可するとき向け）。
  本人がスマホで URL を開いて許可すると、最後に localhost へ戻されて「接続できません」と出るが、許可はそこで済んでいる。
  そのあと finish を打つと、url のときの手続き（sessionUri）で保管庫へ預ける

- Google 側の OAuth クライアントは、Google Cloud のプロジェクトで作る「ウェブ アプリケーション」型。
  許可の URL は自分でブラウザに貼る（既定のブラウザを勝手に開くと、別のプロファイルで開いて同じ URL を2つのタブが
  取り合い、片方が Invalid request になることがある）。承認済みのリダイレクト URI に、setup が表示する AgentCore の callback URL を入れる。
  クライアントの JSON は ~/.config/agentcore-line-chatbot/google-web-client.json（Git に入れない）
- 許可の戻り先は、手元の待ち受け（http://localhost:9090/oauth2/callback）。AgentCore が許可の結果を受け取った
  あと、ブラウザをここへ戻すので、待ち受けが「この許可は、この利用者のもの」と AgentCore へ伝えて終わる
- 範囲と Google 独自の指定は agent/google_identity.py の SCOPES・CUSTOM と同じものを頼む（違うと保管庫が手持ちの鍵を返さない）
- 値（client secret・鍵）は画面に出さない。外部ライブラリは boto3 だけ
"""

import http.server
import json
import os
import time
import sys
import urllib.parse
import urllib.request

import boto3

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import google_identity as gi  # noqa: E402

CLIENT_FILE = os.path.expanduser("~/.config/agentcore-line-chatbot/google-web-client.json")
PORT = 9090


def control():
    return boto3.client("bedrock-agentcore-control")


def data():
    return boto3.client("bedrock-agentcore")


def setup() -> int:
    ctl = control()
    try:
        ctl.create_workload_identity(name=gi.WORKLOAD, allowedResourceOauth2ReturnUrls=[gi.RETURN_URL])
        print(f"身元 {gi.WORKLOAD} を作りました")
    except ctl.exceptions.ValidationException as e:
        if "already exists" not in str(e):
            raise
        ctl.update_workload_identity(name=gi.WORKLOAD, allowedResourceOauth2ReturnUrls=[gi.RETURN_URL])
        print(f"身元 {gi.WORKLOAD} はあります（戻り先を {gi.RETURN_URL} にそろえました）")
    client = json.load(open(CLIENT_FILE))
    client = client.get("web") or client
    config = {"googleOauth2ProviderConfig": {"clientId": client["client_id"], "clientSecret": client["client_secret"]}}
    try:
        resp = ctl.create_oauth2_credential_provider(
            name=gi.PROVIDER, credentialProviderVendor="GoogleOauth2", oauth2ProviderConfigInput=config)
        print(f"鍵の発行元 {gi.PROVIDER} を作りました")
    except (ctl.exceptions.ValidationException, ctl.exceptions.ConflictException) as e:
        if "already exists" not in str(e) and "Conflict" not in type(e).__name__:
            raise
        resp = ctl.update_oauth2_credential_provider(
            name=gi.PROVIDER, credentialProviderVendor="GoogleOauth2", oauth2ProviderConfigInput=config)
        print(f"鍵の発行元 {gi.PROVIDER} はあります（client を差し替えました）")
    print(f"Google の OAuth クライアントの「承認済みのリダイレクト URI」に入れる URL:\n{resp['callbackUrl']}")
    return 0


def auth() -> int:
    client = data()
    workload = client.get_workload_access_token_for_user_id(workloadName=gi.WORKLOAD, userId=gi.USER)["workloadAccessToken"]
    resp = client.get_resource_oauth2_token(
        workloadIdentityToken=workload, resourceCredentialProviderName=gi.PROVIDER, scopes=gi.SCOPES,
        oauth2Flow="USER_FEDERATION", resourceOauth2ReturnUrl=gi.RETURN_URL, forceAuthentication=True,
        customParameters=gi.CUSTOM)
    url = resp.get("authorizationUrl")
    if not url:
        print("許可の URL が返りませんでした", file=sys.stderr)
        return 1
    done = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            session = query.get("session_id", [""])[0]
            ok = False
            if session:
                try:
                    client.complete_resource_token_auth(sessionUri=session, userIdentifier={"userId": gi.USER})
                    ok = True
                except Exception as e:  # noqa: BLE001
                    done["error"] = type(e).__name__ + ": " + str(e)[:200]
            done["ok"] = ok
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(("許可を預けました。このタブは閉じて大丈夫です。" if ok else "受け取りに失敗しました。").encode())

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    server.timeout = 600
    print("ブラウザで開いて、エージェントに使わせる Google アカウントで許可してください：\n", flush=True)
    print(url, "\n", flush=True)
    server.handle_request()
    if not done.get("ok"):
        print(f"許可を預けられませんでした（{done.get('error') or '時間切れ'}）", file=sys.stderr)
        return 1
    # 預けた直後は保管庫へ入るまで少しかかるので、同じ許可の手続き（sessionUri）を添えて数回取りに行く
    for _ in range(10):
        got = client.get_resource_oauth2_token(
            workloadIdentityToken=workload, resourceCredentialProviderName=gi.PROVIDER, scopes=gi.SCOPES,
            oauth2Flow="USER_FEDERATION", resourceOauth2ReturnUrl=gi.RETURN_URL, sessionUri=resp["sessionUri"],
            customParameters=gi.CUSTOM)
        if got.get("accessToken"):
            break
        time.sleep(2)
    return check()


SESSION_FILE = os.path.expanduser("~/.cache/agentcore-line-chatbot/google-consent-session.json")


def url() -> int:
    client = data()
    workload = client.get_workload_access_token_for_user_id(workloadName=gi.WORKLOAD, userId=gi.USER)["workloadAccessToken"]
    resp = client.get_resource_oauth2_token(
        workloadIdentityToken=workload, resourceCredentialProviderName=gi.PROVIDER, scopes=gi.SCOPES,
        oauth2Flow="USER_FEDERATION", resourceOauth2ReturnUrl=gi.RETURN_URL, forceAuthentication=True,
        customParameters=gi.CUSTOM)
    if not resp.get("authorizationUrl"):
        print("許可の URL が返りませんでした", file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    with open(SESSION_FILE, "w") as f:
        json.dump({"sessionUri": resp["sessionUri"]}, f)
    print("エージェントに使わせる Google アカウントで許可してから finish を打ってください：\n")
    print(resp["authorizationUrl"])
    return 0


def finish() -> int:
    session = json.load(open(SESSION_FILE))["sessionUri"]
    client = data()
    client.complete_resource_token_auth(sessionUri=session, userIdentifier={"userId": gi.USER})
    workload = client.get_workload_access_token_for_user_id(workloadName=gi.WORKLOAD, userId=gi.USER)["workloadAccessToken"]
    for _ in range(10):
        got = client.get_resource_oauth2_token(
            workloadIdentityToken=workload, resourceCredentialProviderName=gi.PROVIDER, scopes=gi.SCOPES,
            oauth2Flow="USER_FEDERATION", resourceOauth2ReturnUrl=gi.RETURN_URL, sessionUri=session,
            customParameters=gi.CUSTOM)
        if got.get("accessToken"):
            break
        time.sleep(2)
    os.remove(SESSION_FILE)
    return check()


def check() -> int:
    try:
        token = gi.access_token()
    except gi.NeedsConsent:
        print("保管庫に鍵がありません（auth を打ってください）", file=sys.stderr)
        return 1
    for name, url in [("Gmail", "https://gmail.googleapis.com/gmail/v1/users/me/profile"),
                      # calendar.events の範囲で読めるのは予定だけ（カレンダー本体の情報は読めない）
                      ("カレンダー", "https://www.googleapis.com/calendar/v3/calendars/primary/events?maxResults=1")]:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read())
        print(f"{name}: 読めました（{body.get('emailAddress') or body.get('summary')}）")
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"setup": setup, "auth": auth, "check": check, "url": url, "finish": finish}.get(command, lambda: print(__doc__) or 2)())
