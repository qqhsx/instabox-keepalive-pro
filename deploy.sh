#!/usr/bin/env bash
# instabox-keepalive-pro 一键部署脚本
# 用法: bash deploy.sh            （token 从 ../.deploy-token 读取）
#       INSTABOX_GH_TOKEN=ghp_xxx bash deploy.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOKEN_FILE="$REPO_DIR/../.deploy-token"
GH_USER="qqhsx"
REPO_NAME="instabox-keepalive-pro"

TOKEN="${INSTABOX_GH_TOKEN:-}"
if [ -z "$TOKEN" ] && [ -f "$TOKEN_FILE" ]; then
    TOKEN="$(head -1 "$TOKEN_FILE" | tr -d '[:space:]')"
fi
if [ -z "$TOKEN" ]; then
    echo "错误: 未找到 token（设置 INSTABOX_GH_TOKEN 或写入 $TOKEN_FILE）" >&2
    exit 2
fi
if [[ ! "$TOKEN" =~ ^(ghp_|github_pat_) ]]; then
    echo "错误: token 格式不像 GitHub PAT（应以 ghp_ 或 github_pat_ 开头）" >&2
    exit 2
fi

API="https://api.github.com"
AUTH="Authorization: Bearer $TOKEN"

echo "==> 创建仓库 $GH_USER/$REPO_NAME（已存在则跳过）"
RESP=$(curl -sS -X POST "$API/user/repos" \
    -H "$AUTH" -H "Accept: application/vnd.github+json" \
    -d "{\"name\":\"$REPO_NAME\",\"description\":\"InstaBox cloud machine keepalive - first GitHub Actions native solution (Activity Lease renewal + no-cooldown 8h rotation)\",\"private\":false,\"auto_init\":false}" \
    -w "\n%{http_code}")
CODE=$(echo "$RESP" | tail -n1)
BODY=$(echo "$RESP" | sed '$d')
if [ "$CODE" = "201" ]; then
    echo "    仓库创建成功"
elif [ "$CODE" = "422" ]; then
    echo "    仓库已存在，继续推送"
else
    echo "    创建返回 $CODE: $(echo "$BODY" | head -c 300)"
    echo "    （401=token 无效；403=权限不足，需要 repo 权限）"
    if [ "$CODE" = "401" ]; then exit 2; fi
fi

echo "==> 初始化 git 并推送"
cd "$REPO_DIR"
git init -b main 2>/dev/null || git init >/dev/null
git config user.name "$GH_USER"
git config user.email "$GH_USER@users.noreply.github.com"
git add -A
git commit -m "feat: instabox-keepalive-pro v1.0 - GitHub Actions native keepalive" --allow-empty >/dev/null 2>&1 || true
git remote remove origin 2>/dev/null || true
git remote add origin "https://x-access-token:${TOKEN}@github.com/${GH_USER}/${REPO_NAME}.git"
git push -u origin main --force

echo "==> 清理 remote 中的 token"
git remote set-url origin "https://github.com/${GH_USER}/${REPO_NAME}.git"

echo "==> 删除 token 文件"
rm -f "$TOKEN_FILE"

echo ""
echo "✅ 部署完成: https://github.com/${GH_USER}/${REPO_NAME}"
echo "下一步（网页操作）:"
echo "  1. 添加 Secret: https://github.com/${GH_USER}/${REPO_NAME}/settings/secrets/actions"
echo "     Name: INSTABOX_API_KEY  Value: ibk_你的InstaBox密钥"
echo "  2. 启用 Actions: https://github.com/${GH_USER}/${REPO_NAME}/actions"
echo "  3. 建议删除刚才创建的 GitHub token"
