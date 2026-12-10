#!/bin/bash
# エージェントのコードと依存を、AgentCore Runtime へ直接載せる zip にまとめる（Docker 不要）。
# Runtime は arm64 だけなので、依存は arm64 Linux 向けの配布物を取る。
set -euo pipefail
cd "$(dirname "$0")/../.."
rm -rf build/agent_pkg build/agent.zip
mkdir -p build/agent_pkg
uv pip install -q \
  --python-platform aarch64-manylinux2014 \
  --python-version 3.13 \
  --target build/agent_pkg \
  --only-binary=:all: \
  -r agent/requirements.txt
cp agent/*.py build/agent_pkg/
find build/agent_pkg -name '__pycache__' -type d -prune -exec rm -rf {} +
chmod -R u=rwX,go=rX build/agent_pkg
(cd build/agent_pkg && zip -q -r -X ../agent.zip .)
du -h build/agent.zip
