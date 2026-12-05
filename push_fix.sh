#!/usr/bin/env bash
# 推送 bug 修复到 github.com/qqhsx/instabox-keepalive-pro
# 用法: INSTABOX_GH_TOKEN=ghp_xxx bash push_fix.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GH_USER="qqhsx"
REPO_NAME="instabox-keepalive-pro"
TOKEN="${INSTABOX_GH_TOKEN:-}"

if [ -z "$TOKEN" ]; then
    echo "错误: 请用 INSTABOX_GH_TOKEN=你的token bash push_fix.sh 方式运行" >&2
    exit 2
fi

cd "$REPO_DIR"
git add -A
git commit -m "fix: tolerate empty env vars from Actions vars context; add secret preflight check

- GitHub Actions 中未定义的 vars.X 会变成空字符串环境变量，
  原 int(os.environ.get(...)) 直接崩溃（int(\"\"\)）
- 新增 _env/_env_int：空值视为未设置，回退默认值
- workflow 新增 Secret 检查步骤，缺 INSTABOX_API_KEY 时给出中文提示
- list_machines/wait_state 对非 JSON 响应容错
- main 全局异常兜底，报错信息更友好" >/dev/null 2>&1 || echo "没有新的改动需要提交"

git remote remove origin 2>/dev/null || true
git remote add origin "https://x-access-token:${TOKEN}@github.com/${GH_USER}/${REPO_NAME}.git"
git push origin HEAD:main

echo "==> 清理 remote 中的 token"
git remote set-url origin "https://github.com/${GH_USER}/${REPO_NAME}.git"

echo ""
echo "✅ 修复已推送: https://github.com/${GH_USER}/${REPO_NAME}"
echo "下一步: 到 Actions 页面重新 Run workflow 验证"
