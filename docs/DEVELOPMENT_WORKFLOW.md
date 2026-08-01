# VoCoType 开发和审查流程

VoCoType 当前只开发 IBus 版本。`fcitx5/` 是原仓库留下的历史目录，新功能、修复和发布验收都不应修改或依赖它。

## 每次修改怎么走

1. 用户提出需求。
2. AI 从 `master` 创建 `agent/*` 隔离分支，只在这个分支修改。
3. AI 提交 Pull Request，用大白话说明改了什么、有什么风险、应重点检查什么。
4. GitHub 对候选分支运行全部 IBus 范围内的自动检查。
5. 用户阅读 PR；不满意就继续在同一个 `agent/*` 分支修改。
6. 只有用户明确接受、必需检查全绿时，才合并到 `master`。

GitHub 不允许 PR 作者正式“批准自己的 PR”。这个仓库用 PR 模板中的“您的合并决定”记录用户自己的审查结果，不把第三方 reviewer 设为必需条件。

## GitHub 自动检查做什么

`.github/workflows/pr-gate.yml` 只在目标为 `master` 的 PR 上运行：

- **IBus-only 范围检查**：PR 必须来自 `agent/*`，不允许修改 `fcitx5/`。
- **Ubuntu 隔离验收**：在临时 HOME 和私有 Broadway 显示中运行全量 IBus pytest，再进行两次 wheel 构建与临时安装验收。
- **私有候选引擎烟雾测试**：使用一次性 HOME、私有 D-Bus 和私有 IBus daemon，不注册、不重启、不切换真实桌面输入源。
- **Fedora 兼容性验收**：用 Fedora 容器和 Python 3.12 运行同一套隔离 IBus 测试。

已有的 Fcitx5 专用测试不属于当前产品验收范围，CI 会排除这些测试。

## CI 明确不做什么

CI 不会：

- 运行 `scripts/install-ibus.sh` 或 `scripts/upgrade-ibus.sh`；
- 调用 `ibus restart`、切换真实输入源或改动用户的 IBus 注册；
- 打开麦克风、下载语音模型、读取 GitHub 密钥或调用远程 AI；
- 启用 Overlay v2；
- 把 PR 自动合并或自动部署到用户电脑。

`scripts/release-gate.sh` 的最后一步会对比候选源码和本机已安装版本。GitHub Runner 没有用户的现有安装，所以 CI 不会原样运行这一步；它会改为检查源码发布输入、可复现 wheel 和私有候选引擎。

## 合并和部署是两件事

合并 PR 只会更新 GitHub 上 `master` 分支的源码，不会更新 `~/.local/share/vocotype`，也不会影响当前正在运行的输入法。

如果用户之后希望更新本机版本，必须另外提出明确的部署指令。在部署前，应先生成只读升级计划和回滚准备；不能因为 PR 已合并就默认获得部署授权。

## 建议的 `master` 仓库规则

在 GitHub Ruleset 中建议设置：

1. `master` 只能通过 Pull Request 更新。
2. 禁止 force push 和删除 `master`。
3. 必须通过 `IBus-only scope`、`Ubuntu isolated release checks` 和 `Fedora isolated IBus tests`。
4. 合并前必须使候选分支与 `master` 保持最新。
5. 不给自动化账号或管理员配置绕过规则的权限。
