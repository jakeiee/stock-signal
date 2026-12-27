#!/usr/bin/env bash
# 本机 macOS launchd 投研闭环定时调度安装脚本（stock-signal research_loop V1/V2）
#
# 三档调度（默认仅干跑生成模板或打印预览，绝不触碰 ~/Library/LaunchAgents）：
#   1. 工作日早盘前 08:10 (Weekday 1-5)：全链路采集 + 核验 + 提案 + Drift（不推日终摘要卡）
#   2. 工作日晚间   20:30 (Weekday 1-5)：全链路采集 + 核验 + 提案 + Drift + 单张日终摘要卡（--send-digest）
#   3. 每月 28 日   19:30 (Day 28)     ：V2 月度闭环反馈（Stage 5 归因 + 表 3 草案 + SRS 月报 + --send-srs-card）
#
# 用法：
#   bash scripts/install_research_loop_launchd.sh             # 默认 --dry-run：生成模板到 outputs/launchd/
#   bash scripts/install_research_loop_launchd.sh --dry-run   # 同上，绝不写入 ~/Library/LaunchAgents
#   bash scripts/install_research_loop_launchd.sh --print     # 仅将三份 plist XML 打印到 stdout（零文件写入）
#   bash scripts/install_research_loop_launchd.sh --status    # 只读查看当前 launchd 安装与运行状态
#   bash scripts/install_research_loop_launchd.sh --install   # 复制到 ~/Library/LaunchAgents 并 launchctl bootstrap 加载
#   bash scripts/install_research_loop_launchd.sh --uninstall # 卸载已安装的 research-loop 任务

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${ROOT_DIR}/.venv/bin/python}"
OUT_DIR="${ROOT_DIR}/outputs/launchd"
LOG_DIR="${ROOT_DIR}/var/logs"
AGENT_DIR="${HOME}/Library/LaunchAgents"
PREFIX="com.stocksignal.research-loop"

ACTION="dry-run"
case "${1:-}" in
  ""|"--dry-run")
    ACTION="dry-run"
    ;;
  "--print")
    ACTION="print"
    ;;
  "--status")
    ACTION="status"
    ;;
  "--install")
    ACTION="install"
    ;;
  "--uninstall")
    ACTION="uninstall"
    ;;
  *)
    echo "未知参数: $1 (支持 --dry-run | --print | --status | --install | --uninstall)" >&2
    exit 2
    ;;
esac

LABELS=(
  "${PREFIX}.morning"
  "${PREFIX}.evening"
  "${PREFIX}.monthly"
)

if [[ "${ACTION}" == "status" ]]; then
  echo "[status] research-loop launchd 任务状态 (${AGENT_DIR}):"
  for label in "${LABELS[@]}"; do
    plist="${AGENT_DIR}/${label}.plist"
    if [[ -f "${plist}" ]]; then
      loaded="no"
      if launchctl list "${label}" >/dev/null 2>&1; then
        loaded="yes"
      fi
      echo "  - ${label}: installed=yes loaded=${loaded} plist=${plist}"
    else
      echo "  - ${label}: installed=no loaded=no"
    fi
  done
  exit 0
fi

if [[ "${ACTION}" == "uninstall" ]]; then
  for label in "${LABELS[@]}"; do
    plist="${AGENT_DIR}/${label}.plist"
    if [[ -f "${plist}" ]]; then
      launchctl bootout "gui/$(id -u)" "${plist}" 2>/dev/null || true
      rm -f "${plist}"
      echo "✓ 已卸载 ${label}"
    else
      echo "- 未安装 ${label}"
    fi
  done
  exit 0
fi

# 动态探测 lark-cli 与其所在 node bin 目录，确保 launchd 非交互环境可直接定位（零硬编码个人路径）
DETECTED_LARK_CLI="${LARK_CLI_BIN:-$(command -v lark-cli 2>/dev/null || true)}"
if [[ -z "${DETECTED_LARK_CLI}" && -d "${HOME}/.nvm/versions/node" ]]; then
  for cand in $(ls -r "${HOME}/.nvm/versions/node" 2>/dev/null); do
    if [[ -x "${HOME}/.nvm/versions/node/${cand}/bin/lark-cli" ]]; then
      DETECTED_LARK_CLI="${HOME}/.nvm/versions/node/${cand}/bin/lark-cli"
      break
    fi
  done
fi

EXTRA_PATH=""
LARK_ENV_XML=""
if [[ -n "${DETECTED_LARK_CLI}" ]]; then
  EXTRA_PATH="$(dirname "${DETECTED_LARK_CLI}"):"
  LARK_ENV_XML="    <key>LARK_CLI_BIN</key>
    <string>${DETECTED_LARK_CLI}</string>"
fi

render_plist() {
  local label="$1"
  local args_xml="$2"
  local calendar_xml="$3"

  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label}</string>
  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${ROOT_DIR}/scripts/run_research_loop.py</string>
${args_xml}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PYTHONPATH</key>
    <string>${ROOT_DIR}</string>
    <key>PATH</key>
    <string>${EXTRA_PATH}/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin</string>
${LARK_ENV_XML}
  </dict>
  <key>StartCalendarInterval</key>
${calendar_xml}
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/${label}.out.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/${label}.err.log</string>
  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
EOF
}

# 1. 工作日早盘前 08:10 调度（全链路采集与监测，不发日终卡）
MORNING_ARGS="    <string>--stage</string>
    <string>all</string>
    <string>--limit</string>
    <string>10</string>"
MORNING_CALENDAR="  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>10</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>10</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>10</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>10</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>10</integer></dict>
  </array>"

# 2. 工作日晚间 20:30 调度（全链路运行 + 单张日终摘要卡，无新内容严格 0 推送）
EVENING_ARGS="    <string>--stage</string>
    <string>all</string>
    <string>--limit</string>
    <string>10</string>
    <string>--send-digest</string>"
EVENING_CALENDAR="  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
  </array>"

# 3. 每月 28 日 19:30 月度闭环调度（Stage 5 归因 + 表 3 草案 + SRS 月报 + 飞书月报卡）
MONTHLY_ARGS="    <string>--stage</string>
    <string>monthly</string>
    <string>--send-srs-card</string>"
MONTHLY_CALENDAR="  <dict>
    <key>Day</key><integer>28</integer>
    <key>Hour</key><integer>19</integer>
    <key>Minute</key><integer>30</integer>
  </dict>"

if [[ "${ACTION}" == "print" ]]; then
  echo "<!-- === ${PREFIX}.morning (Weekday 08:10) === -->"
  render_plist "${PREFIX}.morning" "${MORNING_ARGS}" "${MORNING_CALENDAR}"
  echo ""
  echo "<!-- === ${PREFIX}.evening (Weekday 20:30) === -->"
  render_plist "${PREFIX}.evening" "${EVENING_ARGS}" "${EVENING_CALENDAR}"
  echo ""
  echo "<!-- === ${PREFIX}.monthly (Day 28 19:30) === -->"
  render_plist "${PREFIX}.monthly" "${MONTHLY_ARGS}" "${MONTHLY_CALENDAR}"
  exit 0
fi

mkdir -p "${OUT_DIR}" "${LOG_DIR}"

render_plist "${PREFIX}.morning" "${MORNING_ARGS}" "${MORNING_CALENDAR}" > "${OUT_DIR}/${PREFIX}.morning.plist"
echo "✓ 生成 plist: ${OUT_DIR}/${PREFIX}.morning.plist"

render_plist "${PREFIX}.evening" "${EVENING_ARGS}" "${EVENING_CALENDAR}" > "${OUT_DIR}/${PREFIX}.evening.plist"
echo "✓ 生成 plist: ${OUT_DIR}/${PREFIX}.evening.plist"

render_plist "${PREFIX}.monthly" "${MONTHLY_ARGS}" "${MONTHLY_CALENDAR}" > "${OUT_DIR}/${PREFIX}.monthly.plist"
echo "✓ 生成 plist: ${OUT_DIR}/${PREFIX}.monthly.plist"

if [[ "${ACTION}" == "dry-run" ]]; then
  echo "[dry-run] 仅生成模板于 ${OUT_DIR}，未触碰 ${AGENT_DIR}。确认验收后再显式运行 --install。"
  exit 0
fi

mkdir -p "${AGENT_DIR}"
for label in "${LABELS[@]}"; do
  src="${OUT_DIR}/${label}.plist"
  dst="${AGENT_DIR}/${label}.plist"
  cp "${src}" "${dst}"
  launchctl bootout "gui/$(id -u)" "${dst}" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "${dst}"
  echo "✓ 已安装并加载 ${label}"
done
