---
name: safe-ship-master
description: stock-signal 安全提交本地 main、隔离 worktree cherry-pick 推送至远端默认分支 origin/master，并用 gh CLI 自动触发验证 GitHub Actions 的标准流程。
---

# 安全发布至 origin/master 与 CI 闭环验证 SOP

## 适用场景
用户要求提交并推送本仓库变更（尤其是涉及 `.github/workflows/` 定时任务或核心闭环代码，需要在默认分支 `origin/master` 生效）时加载。

## 5 步标准流程
1. **逐文件安全暂存（禁 `git add -A`）**：
   - 检查 `git status --short`，显式 `git add` 本次任务文件；确认排除 `.env`、`data/weread_cookie.json`、`data/weread_session.json`、`config/holdings.json`、`*.zip`、`*.docx`、`var/`、`cache_data/`、`outputs/` 及无关未跟踪文件。
   - 扫描 `git diff --cached` 确认 0 密钥/Cookie/本机 `/Users/` 路径，提交到本地 `main`。
2. **洁净检出预验**：
   - 用 `git archive HEAD` 导出临时洁净目录，运行核心单测与 `--check`，确保无本地未跟踪文件隐式依赖。
3. **隔离 worktree Cherry-pick 至 `origin/master`**：
   - `git fetch origin master` → `git worktree add /tmp/stock-signal-ship origin/master` → `git cherry-pick <main_sha>`（解决冲突时保留 `origin/master` 既有模块）。
   - 在临时 worktree 运行 `PYTHONPATH=. .venv/bin/python -m unittest discover -s tests` 确认全绿。
4. **无 `--force` 推送并清理**：
   - `git push origin HEAD:master`；随后立即 `git worktree remove` + `git worktree prune`，保持本地主工作区不动。
5. **自动触发与验证 GitHub Actions**：
   - `PATH="/opt/homebrew/bin:/usr/local/bin:$PATH" gh workflow run <workflow>.yml --ref master ...`
   - 锁定本次 `headSha` 的 `run_id`，`gh run watch <run_id> --exit-status`，下载产物核对真实指标并清理 `/tmp/`，向用户汇报 Run URL 与实测指标。
