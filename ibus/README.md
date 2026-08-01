# VoCoType IBus 版本

VoCoType 离线语音输入法的 IBus 版本实现。

## 功能特性

- **语音输入** - `Alt+1` 普通输入；`Alt+2` 长句润色；`Alt+3` 识别后自动回车
- **可选自动停录** - 检测到说话结束后的持续静音即可开始识别；默认关闭并保留二次按键手动停止
- **外部状态框** - 录音、识别、润色状态显示在输入框外，切换焦点也不会把状态文字留在正文中
- **语音编辑** - `Ctrl+F9` 读取输入框上下文并执行语音编辑指令（替换/删除/插入/导航/撤销重做）
- **上下文探针** - `Ctrl+Shift+F9` 输出 surrounding 调试信息，便于验证不同应用兼容性
- **Rime 拼音** - 完整版支持 Rime 拼音输入
- **完全离线** - 所有识别在本地完成，零网络依赖
- **轻量高效** - 纯 CPU 推理，仅需 700MB 内存
- **快速响应** - 0.1 秒级识别速度

## 系统要求

- **Linux 发行版**: 支持 IBus 的任何发行版 (Fedora, Ubuntu, Debian, Arch 等)
- **Python**: 3.11-3.12（onnxruntime 暂不支持 3.13+）
- **IBus**: 系统已安装并启用 IBus 输入法框架

### 可选依赖（完整版）

- **librime-devel** - Rime 开发库
- **ibus-rime** - 共享 Rime 配置（如果已安装）
- **rime-ice** - 现代词库和配置方案

## 版本选择

| 版本 | 功能 | 适用场景 |
|------|------|---------|
| **纯语音版** | Alt+1 普通 + Alt+2 润色 + Alt+3 自动发送 | 只需要语音输入，使用其他拼音输入法 |
| **完整版** | Alt+1/Alt+2/Alt+3 语音 + Rime 拼音 | 一个输入法同时支持语音和拼音 |

## 安装

### 纯语音版（推荐新手）

```bash
cd vocotype-cli

# 安装 IBus 引擎
./scripts/install-ibus.sh

# 重启 IBus
ibus restart
```

安装脚本会询问使用的 Python 环境：
- 项目虚拟环境（推荐）
- 用户级虚拟环境 (`~/.local/share/vocotype/.venv`)
- 系统 Python（省空间，需自行安装依赖）
- 手动指定 Python 解释器（例如 conda 环境的 `python`）

安装脚本还会询问是否启用 `Alt+2` 长句 SLM 润色：
- 不启用（默认）：不安装/拉取 SLM 模型，`Alt+2` 不会触发润色
- 启用：写入 `~/.config/vocotype/ibus.json` 的 `slm` 配置，并可选择：
  - 本地模型（`local_ephemeral`）：按下预热，润色后释放
  - 远程 API（`remote`）：配置 `model`、`endpoint`、`api_key`

> **模型下载**：首次运行时，程序会自动下载约 500MB 的模型文件。

### 完整版（语音 + Rime 拼音）

#### 1. 安装系统依赖

```bash
# Fedora / RHEL / CentOS
sudo dnf install librime-devel ibus-rime

# Ubuntu / Debian
sudo apt install librime-dev ibus-rime

# Arch Linux
sudo pacman -S librime ibus-rime
```

#### 2. 安装 VoCoType

```bash
cd vocotype-cli

# 安装 IBus 引擎
./scripts/install-ibus.sh

# 安装 pyrime（根据脚本提示的虚拟环境路径）
# 例如：
~/.local/share/vocotype/.venv/bin/pip install pyrime

# 重启 IBus
ibus restart
```

## 使用方法

### 1. 添加输入法

1. 打开系统设置 → 键盘 → 输入源
2. 点击 "+" 添加输入源
3. 滑到最底下点三个点 (⋮)
4. 搜索 "voco"，选择 "中文"
5. 选择 "VoCoType Voice Input" 并添加

### 2. 开始使用

1. 切换到 VoCoType 输入法 (通常是 `Super + Space` 或 `Ctrl + Space`)
2. **语音输入**:
   - 按 `Alt+1`：开始普通模式；再按一次 `Alt+1` 停止并转写
   - 按 `Alt+2`：开始长句润色模式；再按一次 `Alt+2` 停止、识别并润色
   - 按 `Alt+3`：开始对话模式；再按一次 `Alt+3` 停止、识别、上屏并自动回车
   - 按住 `Ctrl+F9`：语音编辑模式（读取 surrounding + 识别编辑指令）
   - 按 `Ctrl+Shift+F9`：输出 surrounding 探针信息
   - 录音、识别、润色过程显示为桌面外部状态框，不会占用输入框的预编辑文字
3. **拼音输入**（完整版）: 直接打字，Rime 处理并显示候选词

## Rime 配置

完整版使用以下配置目录：

```
~/.config/ibus/rime/
```

这意味着：
- 与 ibus-rime 共享配置目录
- 推荐使用 [rime-ice（雾凇拼音）](https://github.com/iDvel/rime-ice) 获得更好体验
- 所有 Rime 自定义配置都适用

> 提示：安装脚本会把选择的方案记录在 `~/.config/vocotype/rime/user.yaml`，
> 启动时优先使用该方案。

详见：[RIME_CONFIG_GUIDE.md](../RIME_CONFIG_GUIDE.md)

## 高级配置

### 重新配置音频设备

```bash
.venv/bin/python scripts/setup-audio.py
```

### 自定义快捷键

默认使用 `Alt+1`–`Alt+5` 作为点按开关。`Alt+4` 无选区时直接语音问答，有选区时处理选区；`Alt+5` 翻译所说内容或选区。如需避开应用菜单栏快捷键，可在图形化设置或 `~/.config/vocotype/ibus.json` 中修改：

```json
{
  "hotkeys": {
    "ibus_normal_toggle": "Ctrl+1",
    "ibus_long_toggle": "Ctrl+2",
    "ibus_submit_toggle": "Ctrl+3",
    "ibus_ask_toggle": "Ctrl+4",
    "ibus_translate_toggle": "Ctrl+5"
  },
  "output": {
    "auto_submit_delay_ms": 120
  },
  "ui": {
    "external_status": true,
    "status_style": "notification"
  }
}
```

`Ctrl+F9` / `Ctrl+Shift+F9` 仍由 `PTT_KEYVAL = IBus.KEY_F9` 控制。

`Alt+3` 只会在原输入框仍然保持激活时发送 Enter；如果录音期间焦点已改变，VoCoType 会保留识别文字但取消自动回车，避免误操作其他窗口。

录音启动时会先验证选定设备确实拥有输入通道、支持当前采样设置并能在短时间内返回首帧；设备失联时会立即提示设备名和检查方向，不会把空音频交给 ASR 猜测。每次录音还带有独立会话序号，旧会话延迟返回的识别/状态不会覆盖新会话。

采集线程也按录音会话隔离。停止时如果旧线程仍在收尾，输入法会保留线程引用并暂时拒绝下一次录音，避免旧音频混入新会话；引擎禁用或销毁时会再次回收残留线程。共享 FunASR 初始化带有代际校验，IBus 退出期间完成的旧初始化会主动清理，不会复活已关闭的模型服务。

`ui.status_style` 可设为 `notification`（当前推荐）、`auto` 或 `overlay`。`notification` 不创建额外 GTK 窗口，停止录音后的输入链路更轻；`auto`/`overlay` 适合希望显示计时悬浮框的场景。

#### Overlay v2（实验性，默认不启用）

仓库内的 `ibus/status_overlay_service.py` 是 Overlay v2 的常驻独立进程实现：输入法只向用户私有的 Unix datagram socket 发送最新状态，不等待 GTK 启动、绘制或回复；服务端在一次事件循环中合并积压状态，只绘制最后一条。窗口使用通知类型、禁止取得焦点并尽可能启用点击穿透，因此不会改变当前激活输入框。

`data/vocotype-overlay-v2.service.in` 是可选的 systemd 用户服务模板。正常 IBus 安装不会安装、启动或切换这个服务；只有在单独部署并确认性能后，才应由用户显式启用。服务不存在、socket 不可达或发送队列拥塞时，IBus 会自动退回当前系统通知路径，`ui.status_style=notification` 的生产配置不受影响。

可以使用只读诊断程序检查当前环境（不会切换输入法、安装服务或修改配置）：

```bash
vocotype-diagnostics status
vocotype-diagnostics doctor
vocotype-diagnostics benchmark --count 200
vocotype-diagnostics performance
vocotype-diagnostics microphone --duration-ms 800
vocotype-diagnostics asr
vocotype-diagnostics asr-benchmark --audio /path/to/your-speech.wav --include-cached --reference "你说过的原文"
vocotype-diagnostics asr-live-benchmark --reference "准备朗读的原文" --sample-duration-ms 5000
vocotype-diagnostics verify-install
vocotype-settings --readiness
vocotype-diagnostics upgrade-plan --project-dir /path/to/VocoType-linux
scripts/candidate-lab.sh --plan
scripts/release-gate.sh
```

`verify-install` 只读取已安装文件，检查核心源码语法、启动器、IBus 组件、设置入口和私有配置权限，不会启动、重启或切换输入法。新安装器会先暂存和校验所有用户级程序文件，再事务式替换；中途失败时恢复本轮已替换的旧目标。

#### 候选版隔离实验室

```bash
scripts/candidate-lab.sh --plan
scripts/candidate-lab.sh --smoke --yes
scripts/candidate-lab.sh --launch --yes
scripts/candidate-lab.sh --launch --yes --with-ai
```

`--plan` 只读显示依赖和隔离边界。`--smoke` 仅在私有 D-Bus/IBus 中验证候选注册表、`vocotype_candidate_lab` 引擎和真实输入上下文，不开麦克风。`--launch` 打开临时候选输入框，用来手工覆盖 `Alt+1～Alt+5`；只有显式加 `--with-ai` 才会把权限受控的凭据复制到一次性目录。

实验室使用临时 HOME/XDG、唯一组件名和私有 socket；bubblewrap 将根文件系统设为只读且只允许写一次性目录，并强制禁止模型下载。结束后临时目录会被删除。它不向桌面 IBus 注册、不重启、不切换当前输入源，也不启用 Overlay v2。

`scripts/release-gate.sh` 是部署前的生产只读门禁：先用隔离 HOME 跑全量测试，再在两个临时源码副本中离线构建 wheel 并比较哈希，检查 8 个提示词、SPDX 元数据和 4 个命令入口，随后在临时虚拟环境安装冒烟；然后执行无麦克风的私有 IBus smoke，最后比较源码/安装副本指纹、版本是否真正前进、安装完整性和持久回滚工具是否就绪。任何阻断只生成报告，不会写生产文件、重启 IBus 或启用 Overlay；升级器在写入前也会执行发行物验收。

`performance` 只读取 `~/.local/state/vocotype/latency.json` 中的匿名数字统计，并输出可直接阅读的五模式体验报告。它按当前配置启用的每个模式分别要求至少 5 次当前版本真实会话，再检查至少 90% 成功率、各阶段 p95 和模式总耗时预算；`Alt+3` 没有样本时，即使其他模式已有很多次也不会误报“就绪”。schema v4 会记录运行版本，升级前的旧统计明确隔离，不混入新版本结论。文件不保存音频、识别文字或提示词内容。

`microphone` 会实际打开所选麦克风约 0.8 秒，只累计 RMS、峰值、样本数和缓冲状态，用来区分设备打开失败、无音频帧、静音、低电平、正常和削波；不会保存或返回音频。`asr` 不加载模型，且只报告热词数量与是否有效，不输出热词内容。当前 SenseVoice ONNX 路径会明确显示热词不生效，避免把 SLM 术语表误当作 ASR 热词。

`asr-benchmark` 是显式的一次性基准：仅处理用户选定的音频，最多顺序比较 3 个本地缓存模型；底层加载器强制禁止下载，不切换生产配置或写入延迟状态。默认只输出数字耗时、文本长度和哈希；`--reference` 仅用于内存中的 CER，`--show-text` 才会输出识别全文。

`asr-live-benchmark` 与设置页的“录制准确率样本（不保留）”要求用户先输入准备朗读的参考原文，再明确开始单次录音。临时 WAV 权限为 `0600`，模型比较完成后自动删除；参考原文不落配置和日志。设置窗口会在内存中累计最多 20 条样本，少于 3 条时只提示继续收集，达到门槛后按总错误数/总字符数计算加权 CER。研究记录仅保留模型名和数字统计，不含文本哈希、缓存路径、音频或全文；关闭窗口或点击清空即消失，工具本身绝不修改当前模型。

设置程序的“开始使用”页会集中显示麦克风、当前 IBus 输入源、安装完整性、版本、SLM 凭据和待重启状态。保存配置后如果仍在运行旧 IBus 进程，会明确提示重启；只有新进程成功连接后才清除提示。首次设置完成状态按软件版本保存，升级到新版本会再次提供检查入口。

候选版使用统一的 `io.github.LeonardNJU.VocoType` 桌面身份：GTK Application ID、桌面文件、AppStream 元数据、hicolor SVG 图标和 IBus 引擎图标一致。桌面资源由事务部署器与程序一起替换和回滚；旧 `vocotype-settings.desktop` 仅作为隐藏兼容入口，不会在应用菜单重复显示。

就绪中心现在以七张人类可读状态卡展示结果，不再直接暴露内部 JSON；它会区分“正常”、“提示”、“需留意”和“需处理”，并在有阻断项时禁用“完成首次设置”。页面不显示 API Key、语音文字或完整日志。

真正升级前可先运行 `upgrade-plan` 或点击设置程序诊断页的“预览升级计划”。该命令只读，不创建备份、不写暂存目录、不重启 IBus；它会列出待替换的程序文件和明确保留的模型、Rime、日志、配置与密钥。

专用升级器 `scripts/upgrade-ibus.sh` 同样默认只读；只有 `--yes` 且发布门禁通过才执行写入。如果当前活动引擎是 `vocotype`，还必须显式加 `--restart`，避免在正在运行的输入法进程上悄悄替换文件。写入前会在 `~/.local/state/vocotype/rollback/` 建立权限受控、带逐目标指纹的持久快照；它不包含配置、密钥、模型、日志、Rime、录音或输入文字，升级成功后也不会删除。

`scripts/rollback-ibus.sh` 默认只验证并预览最新有效快照。只有 `--yes` 才恢复；正在使用 VoCoType 时还需要 `--restart`。恢复前会反向保存当前版本，目标路径或指纹不匹配时拒绝写入，恢复中途失败则事务返回恢复前状态。可用 `--bundle /exact/path` 选择升级器报告的指定快照。

日常开发应使用 `scripts/dev-guard.sh`。它把测试 HOME、配置目录、状态目录和缓存目录隔离到临时位置，并在命令前后比较生产输入源、安装副本、用户配置、IBus 组件和 Overlay 状态。任一生产状态变化都会让检查失败；该脚本本身不部署、不重启、不切换输入法。

如果系统安装了 `gtk-layer-shell`，Wayland 下 Overlay 会交给 compositor 锚定在顶部中央；没有该可选依赖时自动回退到普通 GTK 定位。

设置程序的“常规”页也可以列出输入设备、选择麦克风和采样率，并可开启“说完自动停止”和调整静音时长。该功能默认关闭；开启后只对点按开关式录音生效，语音编辑仍保持按住 `Ctrl+F9`、松开执行。保存后不会自动重启 IBus，确认没有未保存输入后再点击“重启 IBus 使设置生效”。

“语音历史”页默认关闭持久化，以免语音内容意外落盘。启用、保存并重启 IBus 后，历史会异步写入 `0600` 私有文件；设置程序提供本地搜索、时间/模式卡片、逐条复制、删除、撤销和清空。schema v2 的跨进程删除标记会阻止运行中的引擎把已删旧快照重新写回，因此不再要求为了清空历史额外重启；旧版字符串历史会在下一次写入时自动迁移。

Overlay v2 的 service 生命周期由 `scripts/manage-overlay-v2.sh` 管理。`--install` 只写入用户级 unit，不会自动启用；只有明确执行 `--enable --yes` 才会启动 Overlay。`--rollback --yes` 和 `--uninstall --yes` 会保留回收副本，方便恢复。

### Ask AI 与翻译（Alt+4 / Alt+5）

当前部署默认启用 `Alt+4` / `Alt+5`，确保按下快捷键一定有外部状态反馈；需要关闭时，将 `assistant.enabled` 设为 `false`。配置示例：

```json
{
  "slm": {"enabled": true},
  "assistant": {
    "enabled": true,
    "ask_requires_selection": false,
    "translation_target": "English",
    "max_source_chars": 12000,
    "max_output_chars": 8000
  }
}
```

- Ask AI：无选区时直接提问并在光标处输入答案；有选区时说出处理要求，结果只替换原选区。
- 语音翻译：无选区时翻译所说内容；有选区时翻译录音开始时的选中文字并替换原选区。选区模式可以说“翻译成简体中文”临时指定语言，否则使用 `translation_target`。
- 处理期间若焦点或输入框内容变化，结果不会写入错误窗口，并尽量复制到剪贴板。

### 设置与诊断程序

安装后在应用菜单打开“VoCoType 设置与诊断”，或运行：

```bash
~/.local/libexec/vocotype-settings
```

保存采用原子替换并生成 `~/.config/vocotype/ibus.json.bak`；界面不会显示 API Key，并提供按钮把旧版主配置密钥迁移到权限为 `0600` 的独立安全文件。程序还提供快捷键、提示词、工作流、纠错、AI 模式和诊断管理，且保存不会自动重启输入法。

诊断页可以导出权限为 `0600` 且不含密钥/token/密码的配置，也可以先预览差异再确认导入。导入默认保留本机现有凭据，并会在写入前创建备份；若文件在预览后被修改，程序会拒绝应用。对应命令行入口为：

```bash
vocotype-settings --export-config ~/vocotype-config.json
vocotype-settings --import-config ~/vocotype-config.json
vocotype-settings --import-config ~/vocotype-config.json --apply-import
```

第二条命令只输出预览，不写入；第三条才显式应用。

### 长句模式（Alt+2）配置

在 `~/.config/vocotype/ibus.json` 中配置 `slm`（默认关闭）。

提示词默认使用 `legacy` profile，以保证升级后现有输出不变。可以按需选择更保守的 Typeless 风格 profile，并配置个人词典：

```json
{
  "slm": {
    "prompt_profile": "safe",
    "glossary": ["VoCoType", "DeepSeek", "FunASR", "Wayland"]
  }
}
```

可用 profile：`legacy`（默认）、`safe`、`chat`、`email`、`code`。也可以通过 `prompt_file` 指向本地 UTF-8 提示词文件；配置了 `prompt_file` 后优先使用该文件。未配置这些字段时，原有长句润色链路不变。

非 `legacy` profile 默认会校验模型输出：若模型添加解释前缀、丢失路径/命令/版本号或异常扩写，则保留原始识别文本；可在 `slm` 中设置 `output_validation: false` 关闭。

还可以按当前应用启用工作流（默认关闭）：

```json
{
  "workflows": {
    "enabled": true,
    "default_profile": "safe",
    "rules": [
      {
        "name": "terminal",
        "match": {"classes": ["Alacritty", "kitty"]},
        "profile": "code",
        "glossary": ["kubectl", "systemctl"]
      },
      {
        "name": "chat",
        "match": {"contains": ["telegram", "slack"]},
        "profile": "chat"
      }
    ]
  }
}
```

工作流只在 `Alt+2` 长句模式使用，并且只根据活动窗口摘要匹配，不读取输入框正文。`workflows.enabled` 未开启时，默认提示词和现有行为不变。

可选的确定性语音格式命令默认关闭。启用后，单独说“换行/新段落/句号/逗号/问号”，或在同一句中说“换行符/新段落符/句号符”等明确标记，会在上屏前转换成对应格式：

```json
{
  "voice_commands": {
    "enabled": true
  }
}
```

该功能不依赖 LLM，并且不会拦截 `Ctrl+F9` 语音编辑模式。

反复出现并已确认的 ASR 错误可以配置为个人纠错表，作用于 `Alt+1/Alt+2/Alt+3`，默认关闭：

```json
{
  "corrections": {
    "enabled": true,
    "rules": [
      {"from": "深度西科", "to": "DeepSeek"},
      {"from": "vocotype", "to": "VoCoType", "case_sensitive": false, "whole_word": true}
    ]
  }
}
```

设置程序的“工作流与纠错”页提供“识别错词/正确词”快捷添加，不必手写 JSON；保存并按提示重启 IBus 后生效。为保证输入线程稳定，最多支持 100 条规则，每个 `from`/`to` 最多 2000 个字符。规则只使用用户明确确认的替换，不自动保存原始语音或识别全文。

最近提交的语音结果会按 `output.max_history` 保存在当前进程内存中，不写入磁盘。使用 `Ctrl+F9` 说“重复上一条语音/输入上一条语音/粘贴上一条语音”，可以把最近一条结果插入光标或替换选区。

推荐使用本地一次性加载（按下 `Alt+2` 开始录音时预加载，润色后立即释放）：

```json
{
  "slm": {
    "enabled": true,
    "provider": "local_ephemeral",
    "model": "Qwen/Qwen3.5-0.8B",
    "local_model": "Qwen/Qwen3.5-0.8B",
    "warmup_timeout_ms": 90000,
    "keepalive_ms": 60000,
    "ready_wait_ms": 2000,
    "timeout_ms": 12000,
    "min_chars": 8,
    "max_tokens": 96,
    "edit_enabled": true,
    "edit_max_tokens": 256,
    "enable_thinking": false
  }
}
```

- `Alt+1` 不会触发 SLM，保持低延迟
- `Alt+2` 才会触发 SLM
- `local_ephemeral` 会在每次长句流程结束后释放模型内存
- 若 SLM 调用失败，默认显示非阻塞提示并提交原始 ASR 文本，避免本次语音丢失；设置 `slm.fallback_to_original: false` 可恢复为失败时不提交

远程 API（OpenAI 兼容）示例：

```json
{
  "slm": {
    "enabled": true,
    "provider": "remote",
    "model": "gpt-4o",
    "endpoint": "http://<host>:<port>/v1/chat/completions",
    "api_key_env": "VOCOTYPE_SLM_API_KEY",
    "api_key_file": "~/.config/vocotype/secrets.json",
    "timeout_ms": 20000,
    "remote_max_inflight": 2,
    "min_chars": 8,
    "max_tokens": 128,
    "edit_enabled": true,
    "edit_max_tokens": 256,
    "retry_without_proxy": true
  }
}
```

远程密钥优先读取环境变量 `VOCOTYPE_SLM_API_KEY`，其次读取权限受控的 `~/.config/vocotype/secrets.json`，最后才兼容旧版 `slm.api_key`。可以使用 `slm.api_key_env` 和 `slm.api_key_file` 更改位置。不安全权限、错误所有者或非普通文件会被拒绝读取。

常用参数：
- `provider`：`local_ephemeral` / `remote`
- `remote_max_inflight`：远程请求并行上限（默认 `2`，范围 `1`–`4`）；满载时不等待，立即安全返回
- `min_chars`：长句触发阈值（默认 `8`）
- `max_tokens`：润色输出预算
- `enable_thinking`：是否允许思考输出（默认 `false`）
- `retry_without_proxy`：远程请求失败时绕过代理直连重试（默认 `true`）
- `edit_enabled`：是否启用 `Ctrl+F9` 语音编辑（默认 `true`）
- `edit_max_tokens`：编辑模式输出预算（默认 `256`）

### 语音编辑（Ctrl+F9）详解

#### 触发流程

1. 按下 `Ctrl+F9` 后先检测 surrounding 能力。
2. 若不支持（`cap=0`），立即提示并结束，不启动录音。
3. 若支持，录音并识别编辑指令。
4. 优先执行确定性命令；未命中时交给 SLM 根据上下文完成整段编辑。

#### 常用指令示例

- 替换/删除：`把刚才那句话改成更正式一点`、`删除当前句`、`删除上一句`
- 插入生成：`输入一段对海底捞商家的好评`、`输入一段关于天气的描写`
- 导航/选择：`移动到开头`、`左移三次`、`下一个词`、`选中下一个词`、`全选`
- 历史操作：`撤销`、`撤销修改`、`重做`
- 诊断：`显示上下文信息`（输出 `[VT-SURR ...]`）

#### 撤销与重做策略

- 如果最近一次改动来自语音编辑，且文本状态匹配内部记录，执行内部撤销/重做。
- 否则自动下发应用级快捷键：
  - 撤销：`Ctrl+Z`
  - 重做：`Ctrl+Shift+Z`

#### 兼容性说明

- 文本替换依赖 `delete_surrounding_text` 能力，状态会显示为 `del=ok/no/?`。
- 导航命令通过 `forward_key_event` 下发；不同应用/Wayland 客户端可能有拦截差异。
- 为避免错位编辑，录音结束执行前会校验输入框内容是否仍与快照一致；不一致会报 `输入框内容已变化，请重试`。

### surrounding 探针脚本

仓库提供 `scripts/test-surrounding-probe.sh`，用于快速验证不同应用中的 surrounding 抽取能力：

```bash
bash scripts/test-surrounding-probe.sh
```

## 常见问题 (FAQ)

### Q: 我的数据安全吗？

音频采集和 FunASR 识别均在本地完成。若选择本地 SLM，整个处理链不需要上传；若显式配置远程 SLM/LLM，识别后的文字会发送到该接口，但音频仍不会发送。建议使用可信接口并通过环境变量提供 API Key。

### Q: 需要 GPU/显卡吗？资源占用如何？

**不需要 GPU，只使用 CPU**。资源占用非常轻量：

| 状态 | 内存 | CPU |
|------|------|-----|
| 待机 | 200-300MB | ~0% |
| 录音 | - | 5-10%（单核）|
| 识别 | ~700MB | 100-200%（多核，0.1-0.5秒）|

**推荐配置**：
- 最低：4GB RAM + 双核 CPU
- 推荐：8GB RAM + 四核 CPU

### Q: 识别准确率如何？

当前默认 ASR 是 SenseVoiceSmall ONNX。不同麦克风、口音、噪声和词汇会显著影响准确率，因此项目不再给出未经本机样本验证的固定百分比；请使用单次准确率样本与 CER 对比评估本机表现。

### Q: 可以在哪些应用中使用？

任何支持文本输入的应用：
- 终端、代码编辑器 (VS Code, Vim, Emacs)
- 浏览器 (Chrome, Firefox)
- 办公软件 (LibreOffice, WPS)
- 聊天工具 (Telegram, Slack, Discord)

## 卸载

```bash
./scripts/uninstall-ibus.sh
```

快速卸载会保留 `.venv`、模型、设置与密钥；完全卸载才会删除
`~/.config/vocotype`，且会在执行前列出范围并再次确认。脚本不会自动重启
IBus，请在方便时手动执行 `ibus restart`。

## 与 Fcitx 5 版本的区别

| 特性 | IBus 版本 | Fcitx 5 版本 |
|-----|----------|-------------|
| 输入法框架 | IBus | Fcitx 5 |
| 实现语言 | 纯 Python | C++ + Python (IPC) |
| Rime 配置 | `~/.config/ibus/rime/` | `~/.local/share/fcitx5/rime/` |
| 安装位置 | `~/.local/share/vocotype/` | `~/.local/share/vocotype-fcitx5/` |

两个版本**可以同时安装**，互不干扰。

---

**相关文档**:
- [项目主页](../readme.md)
- [Fcitx 5 版本](../fcitx5/README.md)
- [Rime 配置指南](../RIME_CONFIG_GUIDE.md)
