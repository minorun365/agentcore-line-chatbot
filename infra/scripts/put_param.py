#!/usr/bin/env python3
"""設定を SSM パラメータストアへ入れる（値は画面に出さない）。

  put_param.py <名前> --value <値>                 # 秘密でない値（group-id, members）
  put_param.py <名前> --secret --from-env <ファイル> <変数名>   # .env 形式のファイルから秘密値を移す
  pbpaste | put_param.py <名前> --secret --stdin   # クリップボードの秘密値を入れる

名前: line-channel-secret / line-channel-access-token / group-id / members / notify-mail / trips
"""

import argparse
import subprocess
import sys

PREFIX = "/agentcore-line-chatbot"
REGION = "ap-northeast-1"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--value")
    ap.add_argument("--secret", action="store_true")
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--from-env", nargs=2, metavar=("FILE", "VAR"))
    ap.add_argument("--profile", help="AWS のプロファイル（省略時は今の認証情報）")
    args = ap.parse_args()

    if args.from_env:
        path, var = args.from_env
        value = None
        for line in open(path, encoding="utf-8"):
            key, _, rest = line.strip().partition("=")
            if key.removeprefix("export ").strip() == var:
                value = rest.strip().strip('"').strip("'")
        if not value:
            print(f"{var} が {path} に見つかりません", file=sys.stderr)
            return 1
    elif args.stdin:
        value = sys.stdin.read().strip()
    else:
        value = args.value
    if not value:
        print("値が空です", file=sys.stderr)
        return 1

    proc = subprocess.run(
        ["aws", "ssm", "put-parameter", "--name", f"{PREFIX}/{args.name}", "--value", value,
         "--type", "SecureString" if args.secret else "String", "--overwrite",
         "--region", REGION, "--query", "Version", "--output", "text",
         *(["--profile", args.profile] if args.profile else [])],
        capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stderr.strip()[-300:], file=sys.stderr)
        return 1
    print(f"{args.name}: 保存しました（{len(value)}文字、版 {proc.stdout.strip()}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
