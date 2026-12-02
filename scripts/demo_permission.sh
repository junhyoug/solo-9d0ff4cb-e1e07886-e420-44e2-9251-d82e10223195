#!/usr/bin/env bash
# 权限场景演示编排（Docker Compose 路径）。
#
# 背景：默认容器以 root 运行，chmod 000 不会阻挡 root 读文件；因此权限
# 演示使用 docker-compose.perm-demo.yml 覆盖，以 uid 1000 运行，并通过
# 独立项目名 vibperm 使用全新卷，不影响默认项目的既有 vibration-data 卷。
#
# 用法：
#   scripts/demo_permission.sh local          # 本地真实进程全流程（自动 chmod/重启）
#   scripts/demo_permission.sh docker-up      # Compose 启动 + 禁用白班/晚班读权限
#   scripts/demo_permission.sh docker-check  # 对运行中的容器跑 HTTP 走查（会完成一次更正）
#   scripts/demo_permission.sh docker-restore# 恢复白班/晚班读权限
#   scripts/demo_permission.sh docker-down    # 停止并删除演示项目及其卷
#
# docker-up 之后，浏览器打开 http://localhost:8000 即可按下面顺序手工演示：
#   1) 更正卡第 1 步选「夜班」（下拉里能看到 day/evening/night 三个段）；
#   2) 记录号输入 R0012，点“读取当前值” → 显示 9.1，且只打开 night.csv；
#   3) 更正值改 9.3，点“确认提交更正” → 发布 v2，提示仅写 night.csv、
#      白班/晚班以 hardlink 沿用 v1 文件；
#   4) 左侧区间查询输入 3 ~ 5 点查询 → 红色错误报出班次「白班」和
#      /data/versions/v000002/day.csv（hardlink 指向被 chmod 的 v1 inode）；
#   5) 区间改 7.5 ~ 10 查询 → 只打开 night.csv，命中 R0011/R0012(9.3)；
#   6) docker-restore 后再查 3~5 → 白班/晚班数据从已发布 v2 正常返回；
#   7) docker compose -p vibperm restart 后刷新页面，R0012 仍为 9.3。
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT="vibperm"
BASE_URL="${BASE_URL:-http://localhost:8000}"
DENY_FILES=(
  "/data/versions/v000001/day.csv"
  "/data/versions/v000001/evening.csv"
)

compose() {
  docker compose -p "$PROJECT" \
    -f docker-compose.yml \
    -f docker-compose.perm-demo.yml "$@"
}

wait_http() {
  local url="$1" tries=60
  echo "等待服务就绪: $url"
  for ((i = 1; i <= tries; i++)); do
    if curl -fsS "$url/api/segments" >/dev/null 2>&1; then
      echo "服务已就绪。"
      return 0
    fi
    sleep 1
  done
  echo "服务在 ${tries}s 内未就绪，请用 'docker compose -p $PROJECT logs' 排查。" >&2
  return 1
}

cmd="${1:-usage}"
case "$cmd" in
  local)
    shift || true
    exec python3 scripts/demo_permission.py "$@"
    ;;
  docker-up)
    command -v docker >/dev/null 2>&1 || { echo "未找到 docker CLI；本环境若有 Docker 守护进程请先安装/启动。" >&2; exit 127; }
    compose up --build -d
    wait_http "$BASE_URL"
    echo "禁用其他班次（白班/晚班）CSV 读权限："
    compose exec -T vibration-review chmod 000 "${DENY_FILES[@]}"
    compose exec -T vibration-review ls -l "${DENY_FILES[@]}" || true
    echo
    echo "现在打开网页 $BASE_URL 按脚本头部 7 步演示；或运行："
    echo "  scripts/demo_permission.sh docker-check"
    echo "恢复权限：scripts/demo_permission.sh docker-restore"
    ;;
  docker-check)
    exec python3 scripts/demo_permission.py --client-only --base-url "$BASE_URL"
    ;;
  docker-restore)
    compose exec -T vibration-review chmod 644 "${DENY_FILES[@]}"
    echo "已恢复白班/晚班 CSV 读权限。"
    ;;
  docker-down)
    compose down -v
    echo "演示项目 $PROJECT 及其卷已删除（默认项目 vibration-data 卷不受影响）。"
    ;;
  usage|*)
    grep -E '^#( |$)' "$0" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
esac
