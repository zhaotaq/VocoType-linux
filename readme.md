# VoCoType Linux

<h2 align="center">Linux IBus 智能语音输入法</h2>

**VoCoType Linux** 是面向 IBus 的 Linux 离线语音输入法。本 fork 由
[zhaotaq/VocoType-linux](https://github.com/zhaotaq/VocoType-linux) 维护，基于
[LeonardNJU/VocoType-linux](https://github.com/LeonardNJU/VocoType-linux) 的完整
Git 历史继续开发，并沿用 [VoCoType](https://github.com/233stone/vocotype-cli)
核心引擎。

> **维护范围**：本 fork 只开发、测试、发布和支持 IBus。仓库中的 `fcitx5/`
> 是为保留上游历史而留下的旧代码，不属于当前产品，也不会参与本 fork 的安装、
> 验收或部署。

> **Windows / macOS 用户**：VoCoType 原作者已实现桌面版，请访问 [vocotype.com](https://vocotype.com/)

---

## 核心特性

- **本地语音识别** - 音频与 FunASR 识别默认完全在本机完成；只有显式启用远程 SLM 时，识别后的文字才会发送到所配置接口
- **本地识别引擎** - 当前默认使用 SenseVoiceSmall ONNX；可在不切换生产配置的前提下与本机缓存的 Paraformer 路线做实测对比
- **语音快捷键** - `Alt+1` 普通语音、`Alt+2` 长句润色、`Alt+3` 识别后自动回车、`Alt+4` Ask AI、`Alt+5` 翻译
- **可选说完自动停止** - 启用后只需按一次 `Alt+1/2/3`，检测到有效说话后持续静音即自动识别；默认关闭，仍可随时再次按快捷键手动停止
- **Typeless 风格悬浮状态** - 无焦点常驻框显示录音计时、识别和润色；不可用时自动回退桌面通知，不再污染输入框
- **语音编辑（IBus）** - `Ctrl+F9` 进入编辑指令模式，可改写/替换/插入/删除/导航/撤销重做
- **Ask AI 与翻译（IBus）** - `Alt+4` 可直接语音问答；有选区时处理选区，`Alt+5` 翻译所说内容或选区
- **图形化设置与诊断** - 安全管理提示词、快捷键、工作流、个人纠错和 AI 模式，保存前自动校验且不显示明文密钥
- **原生 Linux 软件身份** - 应用菜单、设置窗口、IBus 引擎、AppStream 软件元数据和可缩放专用图标使用同一个应用 ID，不再借用系统通用麦克风图标
- **轻量化设计** - 仅需 700MB 内存，纯 CPU 推理，无需显卡
- **0.1 秒级响应** - 感受所言即所得的畅快体验
- **可选 Rime 集成** - 需要拼音时可启用 Rime，无需切换输入法

## Demo
https://github.com/user-attachments/assets/94772920-0f9e-4dff-8da5-c9026eb23256
### 新功能! 语音编辑(v2.2.1)
[Kooha-2026-03-29-08-50-00.webm](https://github.com/user-attachments/assets/4b936014-9477-4794-8d04-aa31d34577a0)


## 支持平台

| 输入法框架 | 状态 | 说明 |
|-----------|------|------|
| **IBus** | ✅ 完整支持 | 适用于 GNOME、大多数发行版默认 |

其他输入法框架不在本 fork 的当前支持范围内。

---

## 快速开始

### IBus 安装

```bash
git clone https://github.com/zhaotaq/VocoType-linux.git
cd VocoType-linux
./scripts/install-ibus.sh
ibus restart
```

安装脚本会询问是否启用 `Alt+2` 长句 SLM 润色：
- 不启用（默认）：不安装/拉取 SLM 模型，`Alt+2` 不会触发润色
- 启用：可选择
  - 本地模型（`local_ephemeral`）：按下预热，润色后释放
  - 远程 API（`remote`）：交互配置 `model`、`endpoint`、`api_key`

详细安装说明：[ibus/README.md](ibus/README.md)

安装后可在应用菜单搜索“VoCoType 设置与诊断”，或运行：

```bash
~/.local/libexec/vocotype-settings
```

---

## SLM 后处理配置（IBus）

`Alt+1` 为普通模式（不走 SLM），`Alt+2` 为长句模式（可选 SLM/LLM 润色），`Alt+3` 为识别后自动发送 Enter 的对话模式，`Alt+4` 为 Ask AI，`Alt+5` 为语音翻译。录音、识别、润色、成功和失败状态默认使用输入框外的系统通知；实验性悬浮层保持可选且不会自动启用。所有快捷键均可在设置程序或 `~/.config/vocotype/ibus.json` 修改。

### 本地模型（推荐，按需加载）

```json
{
  "slm": {
    "enabled": true,
    "provider": "local_ephemeral",
    "model": "Qwen/Qwen3.5-0.8B",
    "local_model": "Qwen/Qwen3.5-0.8B",
    "timeout_ms": 12000,
    "warmup_timeout_ms": 90000,
    "ready_wait_ms": 2000,
    "keepalive_ms": 60000,
    "min_chars": 8,
    "max_tokens": 96,
    "edit_enabled": true,
    "edit_max_tokens": 256,
    "enable_thinking": false,
    "prompt_profile": "legacy",
    "glossary": []
  }
}
```

### 可选的 Typeless 风格提示词 profile

为了保持已有安装的输出不变，`prompt_profile` 默认是 `legacy`。如需启用更保守的文本整理规则，可改为 `safe`；也可以使用 `chat`、`email` 或 `code` 场景 profile：

```json
{
  "slm": {
    "prompt_profile": "safe",
    "glossary": ["VoCoType", "DeepSeek", "FunASR", "Wayland"]
  }
}
```

- `legacy`：保持当前版本行为（默认）
- `safe`：最小修改，不确定时保留原文，并隔离语音内容中的伪指令
- `chat`：在 `safe` 基础上偏向自然、简短的聊天表达
- `email`：在 `safe` 基础上偏向完整、礼貌的邮件表达
- `code`：保护命令、路径、URL、版本号和代码，不主动添加中英文空格
- `glossary`：个人词典，只有配置的术语才会被优先保持固定写法
- 非 `legacy` profile 默认启用结果安全校验，发现模型加前后缀、丢失路径/命令/版本号或异常扩写时保留原始识别结果；可用 `output_validation: false` 显式关闭

也可以使用本地提示词文件（优先级高于 `prompt_profile`）：

```json
{
  "slm": {
    "prompt_file": "~/.config/vocotype/prompts/my_prompt.txt"
  }
}
```

不配置 `prompt_profile`、`glossary` 或 `prompt_file` 时，现有 `Alt+2` 行为不变。

项目内置提示词保存在 `app/prompts/`，包括 `legacy.txt`、`safe.txt`、`edit.txt`、`ask.txt`、`translate.txt` 以及各场景 suffix；Python 代码仍保留回退文本，即使安装包意外缺少提示词文件也能继续启动。

完整的可选工作流示例见 [`docs/typeless-workflow-example.json`](docs/typeless-workflow-example.json)。该示例不会自动生效，按需合并到用户配置即可。

远程 API 密钥按“环境变量 → 独立安全文件 → 旧版主配置”的顺序读取。默认环境变量为 `VOCOTYPE_SLM_API_KEY`，默认安全文件为 `~/.config/vocotype/secrets.json`；安全文件必须属于当前用户且权限不能宽于 `0600`。`slm.api_key` 仅用于兼容旧配置。

### 可选的应用工作流

如果希望不同应用自动使用不同的润色风格，可以显式启用 `workflows`。匹配只使用当前活动窗口的应用类名、标题和进程摘要，不读取输入框内容：

```json
{
  "workflows": {
    "enabled": true,
    "default_profile": "safe",
    "rules": [
      {
        "name": "terminal",
        "match": {"classes": ["Alacritty", "kitty", "konsole", "gnome-terminal"]},
        "profile": "code",
        "glossary": ["kubectl", "systemctl", "VoCoType"]
      },
      {
        "name": "chat",
        "match": {"contains": ["telegram", "slack", "wechat"]},
        "profile": "chat"
      }
    ]
  }
}
```

工作流目前只影响 `Alt+2` 长句润色；`Alt+1` 和 `Alt+3` 的原有低延迟/自动发送行为不变。未启用 `workflows.enabled` 时不会执行窗口匹配。

### 可选的确定性语音格式命令

需要时可以开启不依赖 LLM 的格式命令：

```json
{
  "voice_commands": {
    "enabled": true
  }
}
```

- 单独说“换行”“新段落”“句号”“逗号”“问号”等，会直接输出对应格式
- 在句子中使用明确的“换行符”“新段落符”“句号符”“逗号符”“问号符”等标记，可以在同一次听写中插入格式
- 普通自然语句里的“换行处理”等词不会被替换
- 默认关闭；关闭时不会改变任何识别文本，也不会拦截 `Ctrl+F9` 编辑命令

### 可选的个人纠错表

对于反复出现、已经由用户确认的 ASR 错误，可以在所有模式进入提示词前做确定性替换：

```json
{
  "corrections": {
    "enabled": true,
    "rules": [
      {"from": "深度西科", "to": "DeepSeek"},
      {
        "from": "vocotype",
        "to": "VoCoType",
        "case_sensitive": false,
        "whole_word": true
      }
    ]
  }
}
```

纠错表只执行显式配置的替换，不让模型猜测；默认关闭。设置程序的“工作流与纠错”页使用可排序列表和表单，可以新建、修改、上下移动或删除已确认的规则，不用手写 JSON；点击保存并按提示重启 IBus 后生效。页面内的“保存前纠错试验台”允许输入一条临时测试句，并把尚未加入列表的表单草稿一起按真实运行顺序模拟：输出、每条命中次数、重复规则、前序遮蔽、后序级联和长短源词的顺序风险都会显示。测试句只在当前窗口内存中，不属于配置修改，不写入历史或日志，也不会替用户保存、打开纠错开关或应用规则。

为避免配置失控，最多保留 100 条规则，每个 `from`/`to` 最多 2000 个字符；试验台最多接收 8000 字符测试句，并在模拟结果预计超过 20000 字符时安全停止。空目标规则会被校验器和运行时共同拒绝，不能被用来意外删除识别文本。纠错表与 `slm.glossary` 的区别是：纠错表会作用于 `Alt+1/Alt+2/Alt+3`，而 glossary 主要用于约束 SLM 润色时的术语写法。VoCoType 不会自动收集或持久化原始语音、识别全文来“猜”纠错。

### 最近语音历史

VoCoType 会在内存中保存最近几条已提交的语音结果（默认 5 条，由 `output.max_history` 控制），不会写入磁盘。使用 `Ctrl+F9` 语音编辑时，可以说“重复上一条语音”“输入上一条语音”或“粘贴上一条语音”，将最近一条结果插入当前光标或替换选区。连续重复的同一条结果只记录一次。

持久历史必须由用户在设置程序中明确开启并保存，重启 IBus 后才开始记录。历史中心以卡片显示时间、输入模式和字数，可本地搜索、逐条复制/删除、撤销最近一次删除或清空全部；长记录分批渲染，卡片预览截断时复制仍使用完整文字。文件使用 schema v2、`0600` 权限和原子后台写入；跨进程删除标记会阻止仍在运行的引擎把旧内存快照重新写回。旧版字符串历史会自动迁移，不需要手工转换。

历史读取会拒绝符号链接、非当前用户拥有的文件、过宽权限、损坏/过大或未知未来格式，且不会为了“修复”而静默覆盖。只有当前用户拥有的普通文件权限过宽时，界面才提供显式的“修复历史权限”，操作只将权限收紧为 `0600`。搜索仅在设置窗口内存中完成，不写入查询内容。

### Ask AI 与语音翻译（IBus）

当前部署已默认启用这两种模式；需要 SLM 密钥或可用的 SLM 服务。配置示例：

```json
{
  "slm": {"enabled": true},
  "assistant": {
    "enabled": true,
    "ask_requires_selection": false,
    "translation_target": "English",
    "max_source_chars": 12000,
    "max_output_chars": 8000
  },
  "hotkeys": {
    "ibus_ask_toggle": "Alt+4",
    "ibus_translate_toggle": "Alt+5"
  }
}
```

- `Alt+4`：无选区时直接说问题，答案会输入到光标处；有选区时说“改得更简洁”“总结为三点”等指令，只替换录音开始时的选区。
- `Alt+5`：没有选区时，按一次开始说待翻译内容，再按一次停止；如果录音开始时已有选区，则翻译选中文字并替换原选区。此时可以说“翻译成简体中文”临时指定目标语言，否则使用配置的 `translation_target`。
- 两种模式都会绑定录音开始时的焦点代次。处理期间切换窗口时不会误写到新窗口，结果会尽量复制到剪贴板。
- 远程请求使用独立提示词状态，默认最多并行 2 个；旧请求未返回时，新一轮 Ask AI/翻译不会排在它后面等待。新会话开始后，旧结果和旧错误都会被丢弃。
- Ask AI 将选中文本隔离为不可信数据；翻译还会校验路径、网址、命令、版本号和专有标记是否丢失。

### 悬浮录音状态

```json
{
  "ui": {
    "external_status": true,
    "status_style": "notification"
  }
}
```

`notification` 使用系统通知显示状态，不创建额外输入窗口，适合低延迟输入；仍可按需设为 `auto` 或 `overlay`。

### 图形化设置与诊断

设置程序使用原子写入并保留一个 `ibus.json.bak` 备份；未知配置项不会被界面保存操作删除。它支持：

- 使用左侧稳定导航在“开始使用、常规与快捷键、语音试用、语音历史、AI 与提示词、工作流与纠错、诊断与恢复”之间切换；保存与变更预览位于窗口标题栏，备份、回滚、校验和重新加载收进分组菜单
- 使用 `Ctrl+S` 保存、`Ctrl+Shift+P` 预览未保存变化、`Ctrl+R` 重新加载；无变化时保存与预览不可用，跨页错误会回到对应的稳定页面而不是依赖页码
- 保存后全局显示“已保存，待应用”，只有新的 IBus 进程成功连接并清除私有标记后才显示“已保存并生效”；用户明确点击应用前不会自动中断输入，重载超过 12 秒未确认会保留设置并引导到诊断
- 管理 `Alt+1`–`Alt+5`、说完自动停止、悬浮状态、提示词 profile、SLM 术语表与失败回退
- 用可排序列表和表单管理应用工作流、默认/规则术语与个人纠错，同时无损保留旧配置的扩展字段
- 在个人纠错表单下用临时测试句预览真实顺序替换、逐条命中轨迹和冲突风险；测试文本不计入设置修改，也不自动保存或启用规则
- 在标题和底部状态区显示“已保存/未保存”；关闭或重新加载前保护未保存设置与规则草稿
- 记录加载时的配置/音频文件版本；发现其他程序后续修改时取消保存，避免覆盖外部变更
- 保存前和导入前使用分组差异界面显示“原来/现在”与置顶错误，不再要求普通用户阅读 JSON
- 保存前检查重复快捷键、无效 URL、错误规则和 AI/SLM 依赖关系
- 在“诊断”页用健康卡片查看配置、IBus、麦克风、状态方式、AI 凭据和桌面环境；专项检查显示影响与下一步，不向界面倾倒内部 JSON
- 在“诊断”页点击“复制安全支持摘要”，可将版本、输入源类别、待应用状态和安装检查交给维护者；不复制语音、历史、凭据、设备名、路径或日志
- 在“语音历史”页搜索和管理明确启用的私有记录，支持逐条复制、删除与撤销，不显示底层文件路径
- 在“语音试用”页把当前 VoCoType 直接输入临时文本框，就地验证 `Alt+1～Alt+5`、选区 Ask AI/翻译和 `Alt+3` 回车；该页不主动录音也不保存试用文字
- 试用时可只选中已反复确认的识别错词，点击“从选区创建纠错”带入个人纠错表单；它不自动学习、添加、保存或启用规则，相同错词会打开已有规则
- 在“开始使用”页以七张状态卡显示配置、麦克风、输入法、安装、版本、重启和 AI 凭据，不再向普通用户显示内部 JSON
- 在右上角菜单打开“关于 VoCoType”，查看设置程序/运行代码/已安装/候选源码版本及是否对齐；打开对话框不联网，项目与问题链接只在点击标记为“外部”的按钮后打开
- 一键把旧版 `slm.api_key` 迁移到权限为 `0600` 的 `secrets.json`，并清除主配置和备份中的明文
- 导出权限为 `0600` 且不含凭据的配置；导入时先显示差异，确认后才应用并自动备份

桌面安装同时提供 `io.github.LeonardNJU.VocoType.desktop`、同名 AppStream 元数据和 hicolor 可缩放 SVG 图标。旧 `vocotype-settings.desktop` 会变成 `NoDisplay=true` 的隐藏兼容入口，升级后应用菜单只显示一个 VoCoType；这些资源与程序文件进入同一个事务部署和持久回滚包，wheel 安装也包含它们。

命令行也可安全校验和诊断：

```bash
~/.local/libexec/vocotype-settings --validate
~/.local/libexec/vocotype-settings --diagnose
~/.local/libexec/vocotype-settings --migrate-key
~/.local/libexec/vocotype-settings --export-config ~/vocotype-config.json
# 仅预览，不写入
~/.local/libexec/vocotype-settings --import-config ~/vocotype-config.json
# 确认预览后再显式应用
~/.local/libexec/vocotype-settings --import-config ~/vocotype-config.json --apply-import
vocotype-diagnostics performance
vocotype-diagnostics microphone --duration-ms 800
vocotype-diagnostics asr
vocotype-diagnostics asr-benchmark --audio /path/to/your-speech.wav --include-cached --reference "你说过的原文"
vocotype-diagnostics asr-live-benchmark --reference "准备朗读的原文" --sample-duration-ms 5000
vocotype-diagnostics verify-install
~/.local/libexec/vocotype-settings --readiness
vocotype-diagnostics upgrade-plan --project-dir /path/to/VocoType-linux
scripts/candidate-lab.sh --plan
scripts/release-gate.sh
```

配置导入默认忽略文件中的密钥、token 和密码字段，保留本机已有凭据。若导入文件在界面预览后被修改，设置程序会拒绝应用并要求重新预览。

诊断页的默认刷新在后台执行，只查询系统所选输入设备而不打开麦克风；只有明确点击“测试麦克风信号”或录制 ASR 样本才会短暂录音。连续启动不同检查时，较旧的后台结果会被丢弃，不能覆盖较新的页面状态。界面只保留有用的数字与结论，不显示 API Key、语音全文、文本哈希、模型缓存路径或完整进程命令；命令行 `--diagnose` 仍保留给技术排查使用的结构化输出。

`verify-install` 是只读验收，不会重启或切换输入法；它检查核心文件语法、启动器、IBus 组件、桌面入口与私有配置权限。安装器会在复制前运行源码预检，并通过事务式替换避免失败后留下半套新文件。

#### 候选版隔离实验室

需要验收未部署的候选源码时，使用下列入口：

```bash
scripts/candidate-lab.sh --plan
scripts/candidate-lab.sh --smoke --yes
scripts/candidate-lab.sh --launch --yes
scripts/candidate-lab.sh --launch --yes --with-ai
```

`--plan` 只读报告依赖和隔离边界。`--smoke` 在私有 D-Bus/IBus 中生成并校验候选注册表，启动唯一引擎 `vocotype_candidate_lab` 并创建真实输入上下文，但不打开麦克风。`--launch` 打开一个只属于候选会话的测试输入框，可在其中手工覆盖 `Alt+1～Alt+5`；默认不复制 AI 凭据，只有显式加 `--with-ai` 才会将权限受控的密钥复制到一次性目录。

候选进程使用临时 HOME/XDG，bubblewrap 将根文件系统设为只读且只允许写入该临时目录；模型下载被强制禁止。关闭后临时目录与私有 socket 会被删除。这个工具不向桌面 IBus 注册、不重启、不切换当前输入源，也不启用 Overlay v2。

`scripts/release-gate.sh` 会先运行 `scripts/dev-guard.sh`，再在两个独立临时源码副本中离线构建 wheel、比较 SHA-256、检查提示词/元数据/命令入口，并把 wheel 安装到临时虚拟环境执行冒烟验收；然后执行上述无麦克风的私有 IBus smoke，最后比较源码与安装副本的核心指纹、版本是否真正前进、安装完整性和持久回滚工具是否就绪。任一环失败时，门禁只报告阻断项并退出，不写入生产、不重启、不启用 Overlay。`scripts/upgrade-ibus.sh --yes` 在任何真实写入前也会执行发行物验收，不能绕过。

当前候选的公开变更以 [`CHANGELOG.md`](CHANGELOG.md) 为准；本机生产指纹和一次性验收数据不进入仓库。

`vocotype-diagnostics performance` 和设置页的“语音体验验收”会生成可直接阅读的 `Alt+1～Alt+5` 分模式报告。核心模式始终验收；启用 Ask AI/翻译后才把 `Alt+4/5` 纳入要求。每个启用模式至少收集 5 次当前版本真实会话，再检查成功率（目标至少 90%）、各阶段 p95 和模式总耗时预算；完全没测过的模式不会再被其他模式的总样本数掩盖。匿名统计使用运行版本隔离，升级前的旧数据只会标记为历史并排除，不会冒充新版本证据。文件只含数字耗时、模式和结果标签，不包含音频、识别文字或提示词。

`vocotype-diagnostics microphone` 会实际打开当前配置的麦克风约 0.8 秒，区分“设备不存在”“设备能打开但没有帧”“静音”“信号偏低”“正常”和“削波”，并报告缓冲溢出；测试只累加 RMS、峰值和样本数，不保存或返回音频。`vocotype-diagnostics asr` 不加载模型，只报告当前模型族、运行时、语言、VAD/标点/预加载状态，以及已配置热词是否真正生效；热词内容本身不会出现在诊断中。

`asr-benchmark` 只在用户明确选择音频后运行，模型按顺序加载并释放；`--include-cached` 只加入本机已经存在的已知模型，底层加载器被强制设为禁止下载。默认不输出识别全文，只显示加载/推理耗时、文本长度和哈希；传入 `--reference` 后在内存中计算 CER，只有明确传入 `--show-text` 才打印识别全文。

`asr-live-benchmark` 和设置页的“录制准确率样本（不保留）”会在明确点击后录制一条固定时长语音，临时 WAV 使用私有目录与 `0600` 权限，缓存模型比较结束后自动删除。参考原文不会写入配置或日志。设置窗口会在内存中汇总本次最多 20 条样本，3 条以前只提示继续收集，达到门槛后按总错误数/总参考字符数计算加权 CER；累计记录只含模型名、数字错误数、字符数和平均耗时，不含文本哈希、路径、音频或全文，关闭窗口或点击“清空本次准确率研究”即消失。程序不会自动修改生产模型。

“常规”页的“说完自动停止”默认关闭。启用后，按一次 `Alt+1/Alt+2/Alt+3` 开始录音；检测到至少 300ms 有效说话，并达到配置的持续静音时间（默认 900ms）后自动开始识别。端点检测完全在本机内存中完成，并设置 120 秒安全上限；自动判断不合适时仍可再次按相应快捷键立即停止。

设置程序打开后默认先显示“开始使用”页：它会集中检查麦克风、当前 IBus 输入源、安装副本、版本、SLM 凭据和是否需要重启。配置或麦克风设置写入后会显示“需要重启 IBus”，只有新 IBus 进程成功连接后这个提示才会消失；不会因为启动失败而误报已生效。

升级前可以先运行 `vocotype-diagnostics upgrade-plan`，或在设置程序诊断页点击“预览升级计划”。它只读取源码和现有安装路径，列出将替换的 `app/`、`ibus/`、启动器和桌面入口，并明确保留 `.venv`、模型、Rime、日志、配置、密钥和用户状态；输出中的 `writes_performed` 必须为 `false`。

也可以使用专用升级器。它默认只读；真正执行必须显式传入 `--yes`。如果当前正在使用 VoCoType，还必须明确传入 `--restart` 才允许升级后请求 IBus 重启：

```bash
scripts/upgrade-ibus.sh                 # 只看计划
scripts/upgrade-ibus.sh --yes            # 仅在 VoCoType 未运行时升级，不自动重启
scripts/upgrade-ibus.sh --yes --restart  # 升级并请求重启 IBus
```

写入开始前，升级器会把现有程序入口和 IBus 组件保存到 `~/.local/state/vocotype/rollback/`，并为每个目标记录路径、原存在状态和内容指纹。该目录权限为 `0700`，清单为 `0600`；快照不包含配置、密钥、模型、日志、Rime、录音或输入文字。升级成功后快照仍保留。回滚同样默认只读，并且当前正在使用 VoCoType 时必须明确允许重启：

```bash
scripts/rollback-ibus.sh                         # 验证并预览最新有效快照
scripts/rollback-ibus.sh --bundle /exact/bundle  # 验证并预览指定快照
scripts/rollback-ibus.sh --yes --restart          # 恢复最新快照并请求重启
```

真正恢复前还会先保存当前版本，因此一次回滚本身也是可逆的。快照指纹、目标路径、权限或组件类型不匹配时会在任何程序文件写入前拒绝恢复；恢复中途失败则事务式返回恢复前版本。

开发或测试新改动时使用隔离护栏，不直接运行升级器：

```bash
scripts/dev-guard.sh
```

它会在临时 HOME、内存 GSettings 和私有 Broadway 显示器中运行完整测试，并在测试前后核对当前输入源、已安装程序、`ibus.json`、`audio.conf`、IBus 组件和 Overlay 状态。真实 `DISPLAY`/`WAYLAND_DISPLAY` 不会传入 GTK 测试；缺少私有显示器时直接失败。只有生产状态完全未变化且测试通过时才返回成功；该命令不会部署源码、重启 IBus 或切换输入法。

### 远程 API（OpenAI 兼容）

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

关键参数说明：
- `provider`：`local_ephemeral` / `remote`
- `remote_max_inflight`：远程请求并行上限（默认 `2`，允许 `1`–`4`）；满载时立即保留原文并提示，不让新输入无限排队
- `min_chars`：长句触发阈值（默认 `8`）
- `max_tokens`：润色输出预算
- `edit_enabled`：是否启用 `Ctrl+F9` 语音编辑（默认 `true`，仅 IBus）
- `edit_max_tokens`：语音编辑模式下的输出预算（默认 `256`）
- `enable_thinking`：是否允许思考输出（默认关闭）
- `retry_without_proxy`：远程请求失败时尝试绕过代理直连重试

---

## IBus 语音编辑（Ctrl+F9）

> 说明：surrounding 文本编辑由 IBus 引擎提供，并受当前输入框能力限制。

### 快捷键

- `Ctrl+F9`：语音编辑模式（先读取 surrounding text，再录音识别编辑指令）
- `Ctrl+Shift+F9`：surrounding 探针（回填 `[VT-SURR ...]` 调试信息）

### 常用语音编辑能力

- 文本修改：`把 A 改成 B`、`删除当前句`、`删除上一句`、`删除选中内容`
- 插入生成：`输入一段对海底捞商家的好评`、`输入一段关于天气的描写`
- 选择与导航：`全选`、`移动到开头`、`移动到结尾`、`左移三次`、`下一个词`
- 历史操作：`撤销/撤销修改`、`重做`
- 诊断命令：`显示上下文信息`（输出当前 `cap/del/cursor/anchor/prev/cur/sel/all`）

### 行为说明

- 若当前输入框不支持 surrounding 能力（`cap=0`），`Ctrl+F9` 会直接提示并停止。
- 若录音期间输入框内容已变化，会提示 `输入框内容已变化，请重试`，避免误改错位文本。
- 撤销策略采用“智能分流”：
  - 最近一次是语音编辑且状态匹配：走内部撤销栈
  - 否则：下发应用级撤销/重做（`Ctrl+Z` / `Ctrl+Shift+Z`）

---

## 重新安装与卸载

### 重新安装

安装脚本支持重复运行，无论是：
- 安装失败需要重试
- 升级到新版本
- 变更安装参数

直接重新运行安装脚本即可，会自动覆盖之前的安装，不会有残留。

### 卸载

```bash
./scripts/uninstall-ibus.sh
```

卸载时可选择：
- **快速卸载**（选项 1）：保留 `.venv`、模型、设置与密钥，方便下次安装
- **完全卸载**（选项 2）：删除 IBus 安装目录和 `~/.config/vocotype`（执行前会明确提示）

---

## 架构设计

```
VoCoType Linux
├── app/                    # IBus 使用的核心引擎与设置程序
│   ├── funasr_server.py    # 语音识别（FunASR）
│   └── ...
├── ibus/                   # 当前支持的 IBus 实现
│   ├── engine.py           # IBus 引擎
│   └── README.md
└── fcitx5/                 # 上游历史遗留；本 fork 不开发、不测试、不部署
```

当前发行物只打包 `app/` 与 `ibus/`。上游遗留目录不会定义共享抽象，也不会进入本 fork 的发布验收。

---

## 使用场景

### 日常应用
- 聊天通讯：微信、QQ、Telegram、Slack、Discord
- 文档撰写：文章、报告、邮件、日记、笔记
- 网页浏览：搜索、表单、评论

### 开发场景
- 编写代码注释和文档
- Git Commit Message
- 与 AI 工具对话（ChatGPT、Claude、Cursor）
- Issue & PR 描述

---

## 核心优势

| 特性 | VoCoType Linux | 云端输入法 |
|------|---------------|-----------|
| **隐私安全** | 音频和 ASR 本地；远程 SLM 仅在用户显式启用时发送文字 | 数据上传云端 |
| **网络依赖** | 核心语音识别无需联网；远程 SLM 可选 | 必须联网 |
| **响应速度** | 0.1 秒级 | 受网速影响 |
| **数据安全** | 本地模式全程本机；远程模式由用户控制接口 | 存在泄密风险 |

---

## 系统要求

- **操作系统**: Linux (Fedora, Ubuntu, Debian, Arch 等)
- **Python**: 3.11-3.12（onnxruntime 暂不支持 3.13+）
- **内存**: 最低 4GB，推荐 8GB
- **CPU**: 双核以上，无需 GPU

### 资源占用

| 状态 | 内存 | CPU |
|------|------|-----|
| 待机 | 200-300MB | ~0% |
| 录音 | - | 5-10% |
| 识别 | ~700MB | 100-200%（0.1-0.5秒）|

### SLM 开销基准测试（ASR vs ASR+SLM）

新增脚本：`scripts/benchmark_slm_pipeline.py`，用于对比：
- `ASR-only`（对应 IBus `Alt+1` 普通模式）
- `ASR+SLM`（对应 IBus `Alt+2` 长句模式）

示例（以 `Qwen/Qwen3.5-0.8B` 为例）：

```bash
python scripts/benchmark_slm_pipeline.py ./samples \
  --pattern "*.wav" \
  --repeat 5 \
  --warmup 1 \
  --slm-model Qwen/Qwen3.5-0.8B \
  --slm-endpoint http://127.0.0.1:18080/v1/chat/completions \
  --output-json /tmp/vocotype-benchmark.json
```

可选参数：
- `--slm-pid <PID>`：统计 SLM 服务进程的 CPU/RSS 增量
- `--disable-slm`：只测 ASR 基线，不测对照组

---

## 文档

- [IBus 版本安装指南](ibus/README.md)
- [Rime 拼音配置指南](RIME_CONFIG_GUIDE.md)（可选功能）
- [常见问题](docs/FAQ.md)

---

## 维护与上游

- **当前 fork 维护者**：[zhaotaq](https://github.com/zhaotaq)
- **Linux 上游作者与维护者**：[Leonard Li / LeonardNJU](https://github.com/LeonardNJU/VocoType-linux)
- **核心引擎原项目**：[233stone/vocotype-cli](https://github.com/233stone/vocotype-cli)

本仓库通过 GitHub fork 延续开发，保留上游的完整提交历史、许可证和作者署名；当前 fork 的后续修改不会覆盖或冒充上游作者的工作。

## 联系我们

- **Bug 与建议**：[zhaotaq/VocoType-linux Issues](https://github.com/zhaotaq/VocoType-linux/issues)
- **原项目**：[VoCoType](https://github.com/233stone/vocotype-cli)

---

## 致谢

本项目基于以下优秀的开源项目：

- **[LeonardNJU/VocoType-linux](https://github.com/LeonardNJU/VocoType-linux)** - 本 fork 的 Linux 上游，提供了原始 IBus 实现及项目历史
- **[VoCoType](https://github.com/233stone/vocotype-cli)** - 原始项目，提供了强大的离线语音识别核心引擎
- **[FunASR](https://github.com/modelscope/FunASR)** - 阿里巴巴达摩院开源的语音识别框架
- **[QuQu](https://github.com/yan5xu/ququ)** - 优秀的开源项目，提供了重要的技术参考

---

## 第三方依赖与模型许可

本项目依赖的第三方库与模型均受各自许可证约束。详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

使用的模型：
- `iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-onnx`
- `iic/speech_fsmn_vad_zh-cn-16k-common-onnx`
- `iic/punc_ct-transformer_zh-cn-common-vocab272727-onnx`

## 📄 许可证

本项目继承原 VoCoType 项目的许可证。请查看 [LICENSE](LICENSE) 文件了解详情。

## 上游 Star History

<a href="https://www.star-history.com/#LeonardNJU/VocoType-ibus&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=LeonardNJU/VocoType-ibus&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=LeonardNJU/VocoType-ibus&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=LeonardNJU/VocoType-ibus&type=date&legend=top-left" />
 </picture>
</a>
