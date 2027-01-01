# group_insight

`group_insight` 通过 WeChatDataAnalysis 本地 API 读取微信消息、构造 LLM 分析流程、生成 JSON/HTML/PNG，并在需要时通过 PC 微信 UI 自动化发送报表图片。

WeChatDataAnalysis 是独立的前置数据源，需要单独下载安装并保持运行。桌面端只判断本地 API 当前是否可用，不根据连接失败推断是否已经安装；用户可从现有使用指南和设置页打开官方项目及 Releases 页面并重新检测。

默认从仓库根目录执行下面的命令。

历史中心的匿名版通过 `anonymization.py` 对正常 Report Schema 做本地确定性派生，复用 HTML / PNG 渲染与 HistoryStore，不构造 AI 客户端。新正常报告只额外保存成员首次发言顺序；旧报告缺失时按原时间范围读取数据源。匿名导出仅保留允许字段，不包含成员映射和成员级统计。

历史重新生成经 `desktop_bridge._regenerate` 取得历史群聊和时间后进入 `_generate` / CLI 主流程，使用当前配置。跨进程任务锁防止同群同日重复提交，完整输出后才创建新 revision。SQLite v4 为正常版与匿名派生版增加关联及独立唯一约束；Report Schema 保持 2.2，旧报告缺失 variant 时视为 normal。

## 配置 `.env`

复制样例文件：

```powershell
Copy-Item .env.example .env
```

填写所选服务的 Key。默认服务为 DeepSeek，使用 Gemini 时传入 `--provider gemini`。

```dotenv
DEEPSEEK_API_KEY=<API_KEY_PLACEHOLDER>
DEEPSEEK_MODEL=deepseek-v4-flash
THINKING=false
THINKING_LEVEL=high
DEEPSEEK_API_URL=https://api.deepseek.com/chat/completions
# Google Gemini 原生接口，使用 --provider gemini
# GEMINI_API_KEY=<API_KEY>
# GEMINI_MODEL=gemini-helium
# GEMINI_API_URL=https://generativelanguage.googleapis.com/v1beta
# 留空跟随模型默认，可选 minimal / low / medium / high / xhigh
# GEMINI_THINKING_LEVEL=
# 通用 OpenAI Compatible Provider（按需启用）
# OPENAI_COMPATIBLE_API_KEY=<API_KEY_PLACEHOLDER>
# OPENAI_COMPATIBLE_MODEL=<MODEL_NAME>
# OPENAI_COMPATIBLE_API_URL=https://example.com/v1
WECHAT_DATA_API_URL=http://127.0.0.1:10392
# 可选：昵称异常时使用本地 WeChatDataAnalysis 修复分支复读
# WECHAT_DATA_LOCAL_SOURCE_DIR=D:\path\to\WeChatDataAnalysis-source
# WECHAT_DATA_LOCAL_SOURCE_PORT=10393
GROUP_INSIGHT_OUTPUT_ROOT=<用户选择的独立报告目录>
```

`.env` 是本机私有文件，不要提交。当前文档口径只支持仓库根目录 `.env` 作为本地配置入口；已经存在于系统环境变量里的同名 Key 不会被覆盖。

验证 `.env` 是否能被日报脚本读到：

```powershell
.\.venv\Scripts\python.exe -c "import os; import group_insight.settings; print(bool(os.environ.get('DEEPSEEK_API_KEY')))"
```

输出 `True` 表示 DeepSeek Key 已进入当前进程环境。检查 Gemini 时把变量名换成 `GEMINI_API_KEY`。

其中：

- `THINKING=false` 表示默认走非思考模式。
- `THINKING_LEVEL` 仅在 `THINKING=true` 时生效，当前支持 `high` / `max`。

## 运行原则

当前推荐用法强调显式配置和 fail-fast：

- 群聊、时间窗、API Key、发送目标等关键输入缺失时，优先直接修正参数或仓库根目录 `.env`。
- 主流程固定走 `map -> reduce -> final`，不再暴露 `direct_range` / `topic-first` 这类分支模式。
- LLM 返回 JSON 自动修复按显式开关理解，默认关闭；需要时显式传 `--allow-json-repair`。
- 三种服务均可手动填写任意非空模型标识。Gemini 会去掉开头的 `models/`，保留其余大小写。
- Gemini 使用原生 `generateContent`，默认模型 `gemini-helium`。官方地址和反向代理均可填写基址，缺少版本时补上 `/v1beta`，已有 `/v1` 时保留。密钥由 `x-goog-api-key` 请求头传递。
- `--gemini-thinking-level` 优先于 `GEMINI_THINKING_LEVEL`。传入 `default` 可覆盖环境变量并跟随模型默认，具体可用档位取决于模型。除 `minimal` 和 `low` 外，结构化阶段的输出预算至少为 65536。思考片段不进入报告，遇到 `MAX_TOKENS` 立即中止，不重试、不修复、不归档。
- DeepSeek 默认显式传 `max_tokens` 预算，避免 JSON 输出链路在思考模式或异常情况下失控扩张；本次不提高预算。报告正文在清洗、合并和 Schema 载荷构建时保留完整文本；`finish_reason=length` 明确报错且不自动重试或 JSON 修复，避免把不完整输出当成完整报告或重复计费。
- 通用 OpenAI Compatible Provider 不发送 `thinking` 或 `reasoning_effort`；这些字段和余额接口仅属于 DeepSeek，三种服务均核验实际响应模型，Gemini 也接受所选模型名后接连字符和快照后缀。
- LLM 花费改为按任务前后余额快照对比，不再在每次请求后动态打印 usage 计费估算。
- 文档只保留当前推荐参数，不再展开旧兼容入口。

## 微信数据准备

数据库读取由已安装的 `WeChatDataAnalysis` 提供。第一次运行前确认：

- Windows PC 微信已登录；`WeChatDataAnalysis` 已完成账号数据加载。
- 本地服务可访问，默认地址为 `http://127.0.0.1:10392`。
- 多账号时可在 `.env` 中设置 `WECHAT_DATA_ACCOUNT`；通常留空即可。
- 不需要初始化或运行旧 `wechat-decrypt` 子模块。

## 生成日报

默认运行：

```powershell
.\.venv\Scripts\python.exe -m group_insight
```

指定群聊和时间窗：

```powershell
.\.venv\Scripts\python.exe -m group_insight --chat "群聊完整名称" --start "2026-04-14 23:59" --end "2026-04-15 23:59"
```

只验证读取、分片、渲染链路，不调用模型、不发送：

```powershell
.\.venv\Scripts\python.exe -m group_insight --dry-run --no-image --no-send-after-run
```

生成 HTML 但跳过 PNG：

```powershell
.\.venv\Scripts\python.exe -m group_insight --no-image --no-send-after-run
```

`python -m group_insight` 会在发现仓库 `.venv` 存在时自动切换到 `.venv\Scripts\python.exe`。如果确实要使用当前解释器，可以临时设置：

```powershell
$env:GROUP_INSIGHT_NO_VENV_REDIRECT = "1"
```

输出目录默认在独立报告根目录，并将图片与分析数据分开：

```text
<报告根目录>\<对话名>\
  导出图\YYYY\MM\YYYY-MM-DD报告.png
  报告数据\YYYY-MM-DD报告数据\
    <对话名>_YYYY-MM-DD_群聊总结.json
    <对话名>_YYYY-MM-DD_群聊总结.html
```

每次运行会生成 JSON、HTML、PNG 和派生阶段缓存。同日重复生成使用 `_v2`、
`_v3` 递增版本；多日总结使用 `YYYY-MM-DD_至_YYYY-MM-DD`。map 原始消息输入只在
内存中参与分析，不会写入报告目录。PNG 默认写入 300 DPI 元数据，可通过
`--image-dpi` 调整。
Playwright 保持 2× 设备缩放；超长页按真实高度分段截取并无损拼接，最终 PNG 经尺寸校验后才写入 DPI 元数据并原子替换。历史中心的“重新生成导出图”只从所选报告 JSON 临时渲染 PNG，不改写已有 HTML/JSON 或历史版本。

当前使用向后兼容的统一 `report schema 2.2`：PNG 与 HTML 呈现相同的完整信息，按
“今日总览 → 今日速览 → 今日主要话题 → AI 今日观察 → 今日活跃情况 → 报告结尾”组织；
同一语义话题可合并多个不连续时间区间，问题、风险、引用和资源嵌入对应话题；必要进展直接写入讨论脉络，新报告不再另设讨论落点。“相关原话”的署名和日期时间与话题正文共用基础字号，署名保持蓝色粗体、时间保持次级颜色；Playwright PNG 直接复用同一 HTML 样式。
无法可靠关联的补充信息进入 AI 今日观察，未归类资源保留为其他资源；JSON 与 SQLite 历史索引
保存同一套结构。历史中心的成员观察卡片以标题昵称为主要身份标识，标题已显示昵称时不再重复渲染 `name` 字段。较长讨论脉络按发言人、子问题或讨论阶段形成 2–5 个短段，同一成员的连续表达不因长度被拆成两段；今日速览和主要话题中的成员占位符、唯一昵称及已知账号 ID
统一固化为稳定成员占位符并解析为蓝色加粗的完整群昵称；每个主要话题还会按 `evidence_ids` 反查并保留 1–2 位代表成员，避免整段只剩“群友、有人、成员、多人”等泛称；唯一昵称匹配可以忽略空白差异，但最终显示始终恢复原始完整昵称，存在跨成员歧义时不猜测。新报告不提取讨论落点和行动事项，Schema 2.2 的 `outcome` 固定为 `null`、`action_items` 固定为空数组；旧讨论落点保留并继续展示，旧行动事项保留但不展示或索引。链接卡片、普通
URL 与文件元数据会先确定性提取，再由 AI 按当日主题归类；模型遗漏或不可靠归类会本地回退
到相近主题或“其他 / 未归类”。小红书、淘宝 / 天猫、公众号、知乎、京东、抖音、哔哩哔哩、微博等
平台通过 URL 主机名确定性标记；红包消息、疑似红包领取页和红包素材链接在提取阶段过滤。
成员显示名按群昵称、微信网名、账号 ID 的顺序解析，并排除本机联系人备注；名称字段中的
`U+007F`（DEL）占位字符会在匹配前自动移除。同一显示名同时
对应两个及以上不同账号，或显示名精确命中另一成员账号 ID 时，会判定为上游昵称异常。配置
`WECHAT_DATA_LOCAL_SOURCE_DIR` 后，程序会在异常发生时校验上游固定源码运行时、仅监听
`127.0.0.1` 启动临时源码后端，并使用与正式服务相同的数据源复读同一范围；复读结果通过相同
异常校验且消息 ID 与数量完全覆盖正式服务结果后才会采用，读取完成即关闭服务。启动失败、
快照缺失消息或复读仍异常时，程序会按发送者账号逐一读取实时联系人资料并使用微信网名；若
仍只能得到账号 ID，则允许统计和诊断继续，但停止报告生成。确认属于真实同名时，按账号 ID
稳定排序并在当次报告中显示为“昵称（01）”“昵称（02）”。群关键词会合并重复短语，并移除
与高频长词重复的二字切片。

桌面端生成后的人工屏蔽由 `redaction.py` 在本机完成：它读取既有 schema 2.x JSON，将选中
条目替换为只含所属时间和屏蔽提示的占位对象，再通过同一渲染器生成递增新版本。这个流程
不读取聊天、不调用 AI，被屏蔽正文不会进入新版本 JSON、HTML、PNG、SQLite 模块内容或 FTS。
桌面屏蔽列表的预览名称通过报告 `stats.member_aliases` 解析，不暴露 `[[user:...]]` 内部占位符。
HistoryStore 为历史详情的可屏蔽逻辑模块附加派生目标 ID；React 可在报告预览中按整项选择，但
提交后仍由 `redaction.py` 针对当前 JSON 的合法目标集合重新校验。未直接呈现的目标继续通过折叠列表选择。
v1.2.4 增加 `one_line_summary`、`conclusion` 和 `stats.word_cloud` 屏蔽目标。总结支持整段或
`text_redactions` 选区；React 将 UTF-16 选区转换为 Unicode 字符下标，Python 校验目标、边界和
原文一致性，合并重叠范围，并将昵称选区映射回完整成员占位符。局部屏蔽以“■”逐字符替换，按解析后的显示文字计数（emoji 按 Unicode 字符计数，昵称按显示昵称长度计数），预览与导出使用相同规则。屏蔽记录不保存所选原文。
关键词支持逐项和全选，逐项使用原数组下标，屏蔽后不再展示关键词。两类新目标仅用于屏蔽，
不扩展既有内容删除入口。成员观察屏蔽及删除均在全部选中项处理完成后清理统计回退，仍被
可见正文引用的 `member_aliases` 必须保留，以免其他话题、原话和总结退化为“群成员”。
历史索引 schema 6 保存 `parent_report_id`、`redaction_base_version`、`redaction_revision`，
向界面统一返回 `version_label`。正常版 v1 的屏蔽派生版按 v1.1、v1.2 命名；同源分支与连续屏蔽
共用次序，已有编号在重复导入、删除其他派生版后保持稳定。内部 `version` 和文件名继续递增，
`report_variant` 仍保留原有存储语义，匿名版的来源标签可指向具体屏蔽版。升级前自动备份并
执行 `quick_check`，旧 JSON 只读补齐来源；缺失时仅显示“屏蔽版 v<内部版本>”，不推测来源。
新屏蔽 JSON 保存来源版本和屏蔽次序，重建索引可继续识别。关键词编辑仅保留完整列表入口，
`ActivityStatsView` 中的关键词保持只读。
“轻松插曲”已从对外报告结构和渲染中移除，内部 tone 分类仍用于严肃结论过滤。

桌面端可通过 `--progress-file <path>` 读取原子写入的阶段进度 JSON，并通过
`--result-file <path>` 读取版本化的结构化生成结果，不依赖 CLI 中文日志。历史库默认位于
Tauri 解析的 Windows 用户数据目录，只保存报告结构、独立每日统计、资源与文件路径，不复制
完整聊天正文。SQLite database schema version 与 Report Schema 2.2 分开维护；2.0/2.1 历史报告继续兼容读取。
手动生成、软件内定时生成和历史重新生成均经桌面桥接进入同一 `_generate` / CLI 主流水线，并携带
`manual`、`scheduled` 或 `regenerate` 来源。桌面应用级任务上下文在任务开始时固定群聊、日期和来源，
后端进度只更新同一 `task_id`，不得由当前表单选择覆盖。

历史中心通过 JSONL Bridge 调用 `list_history_chats`、`list_history_reports`、
`get_history_report`、`search_history`、`get_report_versions`、`list_history_resources` 和
`refresh_history_state`，React 不直接访问 SQLite。HistoryStore 从 Schema 2.2 派生今日速览、
今日主要话题、AI 今日观察和今日活跃情况；话题内结论、开放问题、风险提示、代表性原话和资源
保留在对应话题中，不在默认详情重复拆卡。历史搜索仍覆盖这些嵌套内容，并保留 FTS5 + 中文子串
回退。报告列表默认显示最新版本，旧版本始终保留。

生成页的“已总结”状态按 WeChatDataAnalysis 返回的 `chat.id` 与 SQLite 有效报告匹配。SQLite 是
唯一事实来源；设置中的 `summarized_chat_ids` 仅为刷新后的缓存。历史库中的旧群不会被强行加入
当前群选择器，但仍会在历史中心显示。

## 本机 MCP Server

MCP Server 与 AI Provider 是两套独立入口：现有 CLI / 桌面生成流程仍调用用户配置的 AI API；
MCP Server 则向外部 MCP Host 暴露受控 tools，由 Host 内的 AI 完成分析。本软件当前不是 MCP Client，
MCP Server 不读取软件内 AI Provider 的 Key。

桌面设置中默认关闭 MCP。用户开启后，Tauri 启动同一安装包内 Python sidecar 的
`--run-mcp-server` 入口，固定绑定 `127.0.0.1`，默认 endpoint 为
`http://127.0.0.1:8765/mcp`，transport 为 Streamable HTTP。桌面进程退出时会终止子进程。
源码调试可直接运行：

```powershell
.\.venv\Scripts\python.exe -m group_insight.desktop_bridge --run-mcp-server --port 8765
```

工具职责如下：

- `list_chats`：列出当前数据源可分析群聊；
- `get_chat_stats` / `get_chat_analysis_context`：临时读取明确范围并返回统计或受控上下文；
- `get_daily_stats`：读取第五阶段每日聚合统计；
- `list_history` / `search_history` / `get_report`：读取历史结构化结果，不返回本机文件路径；
- `submit_report`：严格校验 Schema 2.2 并完成版本、导出和 HistoryStore 闭环；
- `render_report`：只按 `report_id` 恢复受控根目录中的缺失导出，不接受任意路径。

原始消息单次最多读取 31 天、2000 条和 100 万字符，不长期持久化。`submit_report` 的输入上限为
2 MiB；旧 2.1 顶层 `decisions`、`action_items`、`open_questions`、`risk_flags`、`quotes` 不能作为
新报告主存储结构。新报告只能使用 `content.topics[*]` 下的 `discussion_flow`、
`open_questions`、`risk_flags`、`quotes` 与 `resource_ids`；其中 Schema 2.2 要求的 `outcome`
仅作为兼容字段保留并固定为 `null`，`action_items` 仅作为兼容字段保留并固定为空数组。

桌面端的“定时总结管理”使用软件内置定时器，可按稳定 `chat_id` 为多个群聊分别保存一项当日或昨日任务，
支持独立增删改和启停；旧单群配置会幂等迁移。多个到期任务按 `chat_id + report_date` 去重并串行执行，
单项失败不阻断后续任务。主窗口关闭后缩小到托盘，定时继续生效；从托盘菜单退出后不执行，重新打开只等待下一个正常定时，不补跑关闭期间错过的任务，并与本文件后文供 CLI/RPA 场景使用的 Windows 任务计划
注册模块相互独立。

## RPA 发送前预热

自动发送 PNG 依赖 Windows 桌面会话、微信主窗口和 UI Automation 控件树。定时任务或首次启动前，建议先做一次交互式预热。

1. 关闭微信。
2. 打开讲述人模式，保持至少 5 分钟。
3. 打开微信，测试是否可获取相关控件树。

预热成功后，建议再打开一次发送目标会话，确认名称能被自动化库找到：

```powershell
$env:PYTHONPATH = "$PWD\pywechat;$env:PYTHONPATH"
@'
from pyweixin.WeChatTools import Navigator

target = "文件传输助手"
Navigator.open_dialog_window(friend=target, is_maximize=False, search_pages=0)
print("RPA target opened:", target)
'@ | python -
```

如果目标群不在最近会话列表里，可以把 `search_pages=0` 保持为顶部搜索，或先手动在微信里打开目标会话。

执行一次真实发送测试：

```powershell
.\.venv\Scripts\python.exe -m group_insight --dry-run --send-after-run --send-target "文件传输助手"
```

常见问题：

- 报 `微信未运行`：先手动启动并登录 PC 微信，再运行预热。
- 报找不到窗口或控件：确认没有锁屏、远程桌面没有断开、微信没有最小化到托盘。
- 报找不到会话：确认 `--send-target` 是微信里可搜索到的完整备注、好友名或群名。
- 定时任务能生成报表但不能发送：任务必须在用户已登录的交互式桌面会话中运行，不能依赖无人登录的后台会话。

## 自动发送

生成后发送到默认目标：

```powershell
.\.venv\Scripts\python.exe -m group_insight --send-after-run
```

指定一个或多个目标：

```powershell
.\.venv\Scripts\python.exe -m group_insight --send-after-run --send-target "文件传输助手" --send-target "群聊完整名称"
```

## 任务计划

注册每日任务：

```powershell
python -m group_insight.scheduler --time 23:50
```

调度模块默认把任务动作注册为 `python -m group_insight`，并优先把 Python 可执行文件指向仓库 `.venv\Scripts\python.exe`。如果任务曾经用全局 Python 注册过，重新运行一次注册脚本即可更新。

任务计划文档按模块入口收口，不再说明旧的脚本路径兼容入口；缺少模块名、Python 路径或交互式桌面条件时，优先直接修正配置并重新注册。

先预览不写入任务计划：

```powershell
python -m group_insight.scheduler --time 23:50 --args "--no-image" --dry-run
```

传递日报参数：

```powershell
python -m group_insight.scheduler --time 23:50 --args "--chat 群聊完整名称 --send-after-run"
```

使用最高权限注册：

```powershell
python -m group_insight.scheduler --time 23:50 --highest
```

任务计划维护命令：

```powershell
# 查看任务是否存在
Get-ScheduledTask -TaskName GroupInsightReportDaily -ErrorAction SilentlyContinue

# 查看上次运行、下次运行、结果码
Get-ScheduledTaskInfo -TaskName GroupInsightReportDaily

# 查看详细信息
schtasks /Query /TN GroupInsightReportDaily /V /FO LIST

# 立刻手动运行一次
Start-ScheduledTask -TaskName GroupInsightReportDaily

# 禁用任务
Disable-ScheduledTask -TaskName GroupInsightReportDaily

# 重新启用任务
Enable-ScheduledTask -TaskName GroupInsightReportDaily

# 删除任务
Unregister-ScheduledTask -TaskName GroupInsightReportDaily -Confirm:$false
```

重新运行 `python -m group_insight.scheduler` 会 create-or-update 同名任务；修改任务名等于注册新任务，旧任务需要单独删除。

## 常见依赖问题

如果看到下面的错误：

```text
ImportError: cannot import name 'Sentinel' from 'typing_extensions'
```

通常说明当前使用的是全局 Python，里面的 `typing_extensions` 太旧，和 `mcp/pydantic_core` 不兼容。优先使用仓库 `.venv`：

```powershell
.\.venv\Scripts\python.exe -m group_insight --dry-run --no-image --no-send-after-run
```

也可以重新安装根目录依赖：

```powershell
uv pip install -r requirements.txt
```

如果必须修全局 Python：

```powershell
python -m pip install -U typing-extensions
```

## 目录速查

- `group_insight/__main__.py`：`python -m group_insight` 模块入口。
- `group_insight/runtime.py`：`.venv` 重定向等运行时辅助逻辑。
- `group_insight/cli.py`：命令行参数和主流程装配。
- `group_insight/settings.py`：默认值、路径和 `.env` 加载。
- `group_insight/models.py`：领域数据模型（`StructuredMessage`、`MessageChunk` 等）。
- `group_insight/common.py`：跨模块通用工具（文本归一化、slugify、主题相似度、文件读写等）。
- `group_insight/conversation.py`：消息清洗、发言人归一和消息分类。
- `group_insight/fetching.py`：微信消息拉取与成员身份解析。
- `group_insight/rich_content.py`：富媒体消息解析（appmsg XML、链接卡片、合并聊天、回复、拍一拍、红包等）。
- `group_insight/chunking.py`：消息分片策略（数量、字符数、时间跨度、话题连续性）与 prompt 载荷构造。
- `group_insight/stats.py`：本地统计与词云（发言排行、互动榜单、时段分布、词频）。
- `group_insight/llm.py`：LLM 协议、原生 Gemini 客户端、通用 OpenAI Compatible 客户端、DeepSeek 专属扩展、余额快照和 prompt 构造。
- `group_insight/pipeline.py`：固定 `map/reduce/final` 分析流水线。
- `group_insight/report_model.py`：最终日报结构修复、去重和 fallback 生成。
- `group_insight/report_schema.py`：统一 report schema 2.2 与 2.0/2.1 旧报告只读适配。
- `group_insight/resources.py`：URL、链接卡片、文件资源提取与主题归类。
- `group_insight/redaction.py`：报告条目枚举、无正文屏蔽占位和新版本文档生成。
- `group_insight/history_store.py`：SQLite 历史迁移、Schema 2.2 逻辑模块、版本/资源查询、日统计和 FTS 索引。
- `group_insight/progress.py`：跨进程阶段进度文件。
- `group_insight/rendering.py`：信息量一致的移动端 HTML 与 PNG 完整长图渲染；视觉参考上游渐变背景和圆形序号讨论脉络。
- `group_insight/transport.py`：PNG 导出和 RPA 发送。
- `group_insight/report_paths.py`：报告目录分层、日期标签和历史版本分配。
- `group_insight/desktop_bridge.py`：桌面端 JSONL 桥接命令。
- `group_insight/desktop_config.py`：桌面端本机配置和私有 Key 存储。
- `group_insight/mcp_service.py`：MCP tools 的参数校验、数据访问、Schema 2.2 提交与报告闭环。
- `group_insight/mcp_server.py`：本机 Streamable HTTP MCP transport 和工具注册。
- `group_insight/alerts.py`：异常告警邮件发送（可选）。
- `group_insight/cache_utils.py`：map/reduce/final 阶段缓存工具。
- `group_insight/scheduler.py`：Windows 任务计划注册模块。
