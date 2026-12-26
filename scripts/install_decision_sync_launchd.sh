#!/usr/bin/env bash
# 本机 macOS launchd 可选定时任务脚本（stock-signal <-> 飞书决策双向同步）
#
# 注意：默认日常定时调度已切换至 GitHub Actions 云端运行（.github/workflows/decision-sync.yml）。
# 本脚本保留为本机可选工具（例如断网离线调试或无云端应用权限时走本机 lark-cli）。
#
# 默认仅干跑生成 plist 到 outputs/launchd/（不触碰 ~/Library/LaunchAgents）；
# 确认需本机调度后再显式传入 --install 复制并 launchctl bootstrap 加载。
#
# 用法：
#   bash scripts/install_decision_sync_launchd.sh             # 仅生成模板（dry-run）
#   bash scripts/install_decision_sync_launchd.sh --install   # 安装并加载到 launchd
#   bash scripts/install_decision_sync_launchd.sh --uninstall # 卸载已安装任务

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${ROOT_DIR}/.venv/bin/python}"
OUT_DIR="${ROOT_DIR}/outputs/launchd"
LOG_DIR="${ROOT_DIR}/var/logs"
AGENT_DIR="${HOME}/Library/LaunchAgents"
PREFIX="com.stocksignal.decision-sync"

ACTION="dry-run"
if [[ "${1:-}" == "--install" ]]; then
  ACTION="install"
elif [[ "${1:-}" == "--uninstall" ]]; then
  ACTION="uninstall"
elif [[ "${1:-}" == "--dry-run" || -z "${1:-}" ]]; then
  ACTION="dry-run"
else
  echo "未知参数: $1 (支持 --dry-run | --install | --uninstall)" >&2
  exit 2
fi

LABELS=(
  "${PREFIX}.daily-cn"
  "${PREFIX}.daily-us"
  "${PREFIX}.weekly-settle"
  "${PREFIX}.monthly-kpi"
)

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

mkdir -p "${OUT_DIR}" "${LOG_DIR}"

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

write_plist() {
  local label="$1"
  local mode="$2"
  local calendar_xml="$3"
  local target="${OUT_DIR}/${label}.plist"

  cat > "${target}" <<EOF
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
    <string>${ROOT_DIR}/scripts/sync_feishu_decisions.py</string>
    <string>--mode</string>
    <string>${mode}</string>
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
  echo "✓ 生成 plist: ${target}"
}

# 1. 工作日 A/港收盘后 16:40 失效监控
write_plist "${PREFIX}.daily-cn" "daily-monitor" "  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>40</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>40</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>40</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>40</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>40</integer></dict>
  </array>"

# 2. 工作日次日美股/美债收盘后 08:30 失效监控
write_plist "${PREFIX}.daily-us" "daily-monitor" "  <array>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>6</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>30</integer></dict>
  </array>"

# 3. 每周日 18:00 到期自动结算
write_plist "${PREFIX}.weekly-settle" "settle" "  <dict>
    <key>Weekday</key><integer>0</integer>
    <key>Hour</key><integer>18</integer>
    <key>Minute</key><integer>0</integer>
  </dict>"

# 4. 每月 28 日 19:00 月度双轨 KPI 聚合 + Canary 抽样（季末含 FNR）
write_plist "${PREFIX}.monthly-kpi" "kpi-rollup" "  <dict>
    <key>Day</key><integer>28</integer>
    <key>Hour</key><integer>19</integer>
    <key>Minute</key><integer>0</integer>
  </dict>"

if [[ "${ACTION}" == "dry-run" ]]; then
  echo "[dry-run] 仅生成模板于 ${OUT_DIR}，未加载到 launchd。验收后可运行 --install 安装。"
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
