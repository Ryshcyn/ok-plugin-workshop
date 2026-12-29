# OK-WW 插件工坊 (`ok_plugin_workshop`)

在 OK-WW 内提供一个统一的「**插件工坊**」侧边栏页面，用来集中管理所有 `ok_import` 插件的 **启动 / 停止、参数配置、实时状态、在线下载、GitHub Release & Git 分支更新，以及侧边栏收纳**。

插件工坊本身也是一个标准的 `ok_import` 插件，**零改动 OK-WW 本体**，升级 OK-WW 后不会丢失。

---

## 界面预览

### 已安装插件（统一启停 & 参数配置 & 自定义页面内嵌）
![插件工坊 - 已安装插件](docs/images/installed-view.png)

### 插件商店（在线清单浏览 & 一键安装/更新）
![插件工坊 - 插件商店](docs/images/store-view.png)

### 工坊设置（侧边栏收纳 & Git 更新通道 & 代理加速 & 工坊自更新）
![插件工坊 - 工坊设置](docs/images/settings-view.png)

---

## 核心功能

- **统一管理已装插件（启动 & 配置）**
  - 左侧列表集中展示所有已安装插件、版本、运行状态、更新提示与待重启状态。
  - 单任务插件支持列表行内一键启停或 Trigger 开关；右侧直接复用 OK-WW 原生 `TaskDetail` / `ConfigForm`（参数配置、子配置联动、重置配置、实时 Info、使用说明）。
  - 纯自定义页面插件（如「队伍工坊」）支持**自动内嵌显示**、一键「展开全宽」专注模式，以及跳转独立页面。
- **侧边栏清爽收纳**
  - 默认收纳任务型插件到「插件工坊」内，保留纯自定义页面插件在侧边栏（可在设置中切换为「全部收纳」或「不收纳」）。
  - 每个插件都可独立切换「固定到侧边栏 / 收纳到工坊」。
  - 不拦截 OK-WW 原生 `finish_plugin_update` 校验，完整保留启动失败自动回滚保护。
- **在线插件清单 (`registry.json`)**
  - 在线清单地址（自动按顺序回退，并附带内置离线兜底）：
    - `https://raw.githubusercontent.com/Ryshcyn/ok-plugin-workshop/main/registry.json`
    - `https://cdn.jsdelivr.net/gh/Ryshcyn/ok-plugin-workshop@main/registry.json`
  - 新装插件通过 OK-WW 原生热加载机制**免重启立即生效**；已有插件更新/卸载走 `ok.core.plugin_staging` 原子暂存，重启安全生效。
- **双通道 Git 更新 + 国内代理加速**
  - **GitHub Release 通道**：检查并下载最新 `.zip` / `.okscript` Release 资产。
  - **Git 分支快照通道（免装本地 Git）**：直接拉取 GitHub 分支源码归档、跟踪最新 commit SHA，并自动定位仓库子目录中的 `manifest.json` 重打包安装。
  - 支持配置 GitHub 代理前缀（内置 `gh-proxy.org`、`ghfast.top` 等预设及自定义前缀），也支持手动输入任意 GitHub 仓库与本地 ZIP 导入。

---

## 安装方式

### 懒人方式：AI Agent 一键安装（Antigravity / Claude Code / Cursor / Codex 等）

如果你正在使用任意桌面/终端 AI Agent，直接把下面这段提示词复制发给它，即可自动查找目录、下载最新 Release 并完成解压校验（装好插件工坊后，其它插件可直接在其「插件商店」内一键安装更新）：

```text
请帮我安装 OK-WW「插件工坊」插件（https://github.com/Ryshcyn/ok-plugin-workshop）：
1. 查找我电脑上的 OK-WW 安装目录（包含 data\apps\ok-ww\working 的路径），若未找到请先向我确认路径；
2. 检查 OK-WW 是否正在运行，若在运行先提醒我退出（含系统托盘）；
3. 从 https://github.com/Ryshcyn/ok-plugin-workshop/releases/latest 下载最新的 ok-plugin-workshop-*.zip；
4. 解压并覆盖安装到 <OK-WW目录>\data\apps\ok-ww\working\ok_import\ok_plugin_workshop\（目录名必须是下划线 ok_plugin_workshop，确保 manifest.json 与 PluginWorkshopTab.py 位于同一层，避免多套一层目录）；
5. 校验 manifest.json 与 bundled_registry.json 完整后，提醒我重新启动 OK-WW，左侧栏出现「插件工坊」即可使用。
```

### 手动安装

1. 从 [Releases](https://github.com/Ryshcyn/ok-plugin-workshop/releases) 下载最新 `ok-plugin-workshop-<版本>.zip`（或源码运行 `python scripts/build_plugin.py --install`）。
2. 解压到 OK-WW 的 `data\apps\ok-ww\working\ok_import\ok_plugin_workshop\` 目录（确认 `manifest.json` 在该目录根下）。
3. 重启 OK-WW，左侧栏出现「**插件工坊**」即可在工坊商店内直接下载与管理其它插件。

---

## 维护在线清单 (`registry.json`)

只需向仓库根目录的 [`registry.json`](registry.json) 追加一条插件记录并推送到 `main` 分支，所有用户的插件工坊刷新清单即可看到新插件：

```json
{
  "file_name": "my_plugin",
  "script_name": "我的插件",
  "author": "YourName",
  "version": "1.0.0",
  "description": "插件简介",
  "repository": "owner/repo",
  "default_branch": "main",
  "subdir": "my_plugin",
  "kind": "task",
  "tags": ["工具"]
}
```
