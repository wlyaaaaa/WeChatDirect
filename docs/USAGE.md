# WeChatDirect

WeChatDirect 供 AI 在 Windows 电脑上查微信。可以跨主副号的群聊和私聊找原话，读取一段聊天或朋友圈上下文，按需生成本机导出或保全文件。退出登录后仍可查本地留存的消息。命令用 JSON 返回消息、读取范围和缺口。

它面向其他项目交付同一份有序消息和真实可读的媒体：保留发送者、引用关系，以及每次图片、表情包和其他附件出现的位置。媒体含义由消费项目和 AI 在实际读取后理解。HTML 只是可选查看方式，不是 AI 的输入要求或运行依赖。

源数据库和缓存始终只读。普通 `context` 只查本机；显式 `export-context`、`media-open` 或表情库的登记和打开可以按选定消息或收藏自带的原生微信 CDN 地址物化表情，并严格核对原生 MD5、声明大小和图片解码结果，`--local-only` 可禁止这一步。读取入口不改写 WeChat 数据、不自动登录或启动后台同步。可选 `helper` 命令通过独立原生服务执行显式发送或管理动作，见下文。

处理大群中的本人参与时，`context --self-only` 在原生发送者归属层筛选，再解码本人消息；归属未确定的消息仍返回，`selectionScope` 明确其只覆盖本人及待定发送者。需要对方前后回应时，用普通 `context --around <时间>` 补读；该筛选不声称已读全群或全部必要语境。本项目与 Tencent 或 WeChat 没有关联，只应读取本人设备上、本人有权访问的数据。

**按场景分册（完整参数、返回字段与边界细则）：**

| 场景 | 分册 |
| --- | --- |
| 账号配置、身份承诺、明文快照缓存、`search`/`context`/`commitment-timeline`/`reply-context`/`alias`/`changes` | [配置、明文缓存与只读查询](usage/setup-and-read.md) |
| `media-open`、`sticker`、`export-context`、`sync-contact`、`moments`/`sync-moments`、`preserve`、`live-snapshot`、`doctor`/`verify-export`、输出文件 | [媒体打开、表情库、朋友圈与导出归档](usage/media-and-archives.md) |
| `helper` 安装配置、单次发送、群动作、`send-paced` 与轮次让路、`session`、`--realtime` 15 秒交付与 11-15 真机验收、好友申请与回执边界 | [原生 helper 与实时会话](usage/helper-and-realtime.md) |
| `wait-new` 后台等新消息、`--wait-login`、访问门控、停止方式及 `--watch-me`/`--watch-name`/`--watch-topic` 筛选 | [后台等新消息与按次筛选](usage/wait-new-and-watch.md) |
| 归档事务、`recover-export`、`repair-media`、`message-part`、`temp-status` 与异常边界 | [恢复与结果边界](RECOVERY.md) |
| 给 Codex 等 AI 宿主使用的脱敏 Skill 模板（含 `agents/openai.yaml`） | [WeChatDirect Skill 示例](examples/wechat-direct/SKILL.md) |

## 先了解边界

- 主 CLI 只支持 Windows，要求 Python 3.14 或更高版本。
- 账号按配置槽位严格隔离，每次读取绑定本地身份，身份不匹配直接失败。
- 聊天和朋友圈范围以本机可见数据为准，不等于远端全历史；不可解析正文、不可打开媒体、缺索引或源库并发变化均作为明确缺口返回。
- 朋友圈读取当前本机缓存；缓存未命中时报告缺口，不访问远端主页。
- 图片通过消息原生 MD5 与 `hardlink.db` 精确定位，用保护配置中的媒体密钥解开 V1/V2 DAT，可读原件优先，缩略图明确标记；表情保留原格式及出现位置，本机无法读取时显式物化可按同条消息原生 CDN 补取并核对 MD5/大小。
- `VoiceInfo` 语音按同消息精确取出，按需派生 WAV；通话状态不是可转写语音。视频、文件仅在原生索引定位到实际文件时交付，缺失或来源不一致不猜内容。
- `WXGF` 图像先用进程内 PyAV（`av`）解码，动图或 PyAV 失败退回 `ffprobe` + `ffmpeg`；仅在分区和帧数可证明时转 PNG/GIF，未证明的多分区/透明度保留缺口。

## 安装

在 PowerShell 中使用主 CLI 的 Python 3.14 环境：

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -c constraints-verified.txt -e .
```

可编辑安装让 `wechat-direct` 直接使用仓库源码，修复源码后无需重装；本地设置也从源码目录发现，无需在 `site-packages` 维护链接。移动项目或换机后重建虚拟环境即可。开发依赖（含未固定版本的 `ruff`）可安装为：

```powershell
python -m pip install -e ".[dev]"
```

安装自带 `cryptography`、`Pillow` 和 `tzdata`，完成后可用 console script 或直接运行脚本：

```powershell
wechat-direct --help
py -3.14 wechat_cli.py --help
```

语音解码走独立 Python 3.11 路径，默认调用 `py -3.11`，需先在该环境安装 `pilk`：

```powershell
py -3.11 -m pip install pilk
```

如需指定其他 Python 3.11 解释器，可设置 `WECHAT_DIRECT_VOICE_PYTHON` 为完整路径；`media-open --voice-wav`、阅读包、联系人档案、定点修复与保全的 WAV 派生均使用该解释器。

## 配置与导出位置

- **配置优先级**：显式 `--config` > `WECHAT_DIRECT_CONFIG` > 脚本同目录被忽略的 `.wechatdirect.local.json` 中 `config` > `%LOCALAPPDATA%\WeChatDirect\accounts.json`。
- **导出根优先级**：显式 `--output` > `WECHAT_DIRECT_EXPORT_ROOT` > `.wechatdirect.local.json` 中 `export_root` > `%LOCALAPPDATA%\WeChatDirect\exports`。
- `.wechatdirect.local.json` 允许 `config`、`export_root`、`aliases`、`plaintextCacheRoot`、`helper_config` 和 `personal_data_access`，仅留本机不提交。
- `accounts.json` 只允许 `primary`、`secondary` 槽位，每槽必填 `config_path`、`local_state_path`、`expected_source_identity_sha256`、`expected_moments_author_sha256`。缺槽显式点名返回 `wechat_account_not_configured`。
- 从已有 `config_path` + `local_state_path` 派生身份承诺（只输出两个 SHA-256）：

```powershell
wechat-direct identity-commitments --config-path "<source-config.json>" --local-state-path "<Local State>"
```

载体结构、图片密钥（`wxidConfigs`）解封与安全注意详见 [配置与导出位置分册](usage/setup-and-read.md#配置与导出位置)。

### 明文快照缓存

解密后的明文库默认长期留在本机缓存，之后仅增量重解变化页并叠加当前 WAL；与整库解密的差别见 [恢复与结果边界](RECOVERY.md)。

- **位置优先级**：`WECHAT_DIRECT_CACHE_ROOT` > `.wechatdirect.local.json` 的 `plaintextCacheRoot` > `%TEMP%\WeChatDirect\plain-cache`。
- **开关与清理**：设 `WECHAT_DIRECT_CACHE=0` 回到任务临时目录整库解密；无读取时可随时整目录删除并自动重建，不归 `temp-status --clean` 管理。缓存忙时合计最多等约 2 秒后自动退回旧做法；缓存按敏感本机资料对待。详见 [明文快照缓存细则](usage/setup-and-read.md#明文快照缓存)。

## 命令

下文 `primary`/`secondary` 为示例槽位名，`<contact>`/`<group>`/`<locator>`/`<output>` 均须替换为实际值。除 `--help` 外，正常完成与可捕获失败均在 stdout 输出单份 JSON。

### `search` 跨账号、群聊和私聊找消息

```powershell
wechat-direct search --account both --since 2026-06-01 --until 2026-06-30 --keyword "例会 周三" --keyword "开会 星期三" --by-chat
wechat-direct search --account primary --chat-type private --keyword "会议" --self-only
```

默认并行查已配置主副号（`both`）近 7 天群聊和私聊（含隐藏会话，不含公众号），可限 `--chat-type group|private` 和 `--self-only`。同一 `--keyword` 内空格分词全命中，重复 `--keyword` 任一组命中即可；`--limit` 1–80（默认 20），`--by-chat` 按聊汇总，用 `nextOffset` 传 `--offset` 翻页。只匹配可读文字及微信已有语音转写；完整字段与缺口见 [search 细则](usage/setup-and-read.md#search-跨账号群聊和私聊找消息)。

### `context`：读取一段聊天上下文

只看指定账号和聊天里 @ 我、引用我、提到称呼或话题的消息，见[按次筛选](#只提醒和我或指定话题有关的消息)。

```powershell
wechat-direct context --account primary --contact "<contact-or-group>" --lookback-days 7
wechat-direct context --account auto --contact "<contact-or-group>" --contains "<keyword>"
wechat-direct context --account primary --contact "<contact-or-group>" --cursor "<continuation.cursor>"
wechat-direct context --account primary --contact "<contact-or-group>" --around "2026-08-01T12:00:00+08:00"
```

有界读取，包含起止两端（未写时区按 `+08:00` 北京时间，`messages[].time` 仅供展示）。联系人依次按称呼表、完整名/原生 ID、宽松等名、部分名、群成员匹配，重名返回 `status=needs_choice`。调用方须检查 `coverage.hasMore`、`continuation`、`search.status`、`coverage.returnedAllScanned` 和 `coverage.snapshotScope`。长文本按字节分页见 [RECOVERY.md](RECOVERY.md#按字节分页与长文本)，完整说明见 [context 细则](usage/setup-and-read.md#context读取一段聊天上下文)。

### `commitment-timeline` 追查约定怎么改了

```powershell
wechat-direct commitment-timeline --account auto --contact "<联系人或群>" --keyword "看场地"
wechat-direct commitment-timeline --account primary --contact "<群名>" --chat-type group --since 2026-10-12 --until 2026-10-14 --limit 300
```

只读一个聊天（默认近 7 天、`--limit` 1–500 默认 120），省略 `--keyword` 按时间/地点/价格/改期/确认/取消等常见说法找线索，并沿原生引用串起前后文，输出 `summary`、`initial`、`changes`、`latest`、`linked_media` 与 `gaps`。详见 [commitment-timeline 细则](usage/setup-and-read.md#commitment-timeline-追查约定怎么改了)。

### `reply-context` 核对群里要接哪句话

```powershell
wechat-direct reply-context --account primary --target "123456@chatroom" --server-id 7654321 --limit 60 --text "周三下午我能到"
```

只读显式账号、聊天原生 ID（文件传输助手用 `filehelper`）和 `nativeId.kind=server` 对应的精确消息；向前追最多 8 层引用链（`quotedMessages`），扫描前后各一天内最多 `--limit`（1–80 默认 30）条消息，并只为群里原话发送者生成 `mentionPreview`（含 `memberDisplayName` 与 `suggestedText`）。仅预览不连接助手、`sent=false`，不支持发送原生引用气泡。详见 [reply-context 细则](usage/setup-and-read.md#reply-context-核对群里要接哪句话)。

### 称呼表

```powershell
wechat-direct alias add --name "<称呼>" --contact "<private-native-id>" --account primary --chat-type private
wechat-direct alias list --name "<称呼>" --account auto
wechat-direct alias remove --name "<称呼>" --account primary --native-id "<native-id>"
```

称呼表为联系人解析第一层（存于 `.wechatdirect.local.json` 的 `aliases` 或生效 `accounts.json` 同目录 `aliases.json`），同一称呼可绑定一个私聊和多个群，未传 `--chat-type` 且恰有一个有效私聊时默认选私聊。`alias list` 标明当前名 `current` 与是否失效 `stale`，只读联系人/会话库。详见 [称呼表细则](usage/setup-and-read.md#称呼表)。

### `changes`：发现本机当前会话的增量候选

```powershell
wechat-direct changes --account both --since "2026-09-01T00:00:00+08:00"
wechat-direct changes --account both --check-login --since "2026-09-01T00:00:00+08:00"
```

只读筛选 `SessionTable` 中 `lastTimestamp >= since` 及时间未知的会话（含隐藏群，不读正文、不截断），固定回显 `discovery.requestedWindow.untilS`；`--check-login` 只读检查登录状态（`logged_in`/`login_required`/`unknown`）。`complete=true` 仅指当前会话表完整发现；[单个会话在本机没有消息表](RECOVERY.md#会话元数据仍在消息不可读取)时保留旧读位。详见 [changes 细则](usage/setup-and-read.md#changes发现本机当前会话的增量候选)。

### `export-context`：给 AI 和其他项目的阅读包

```powershell
wechat-direct export-context --account primary --contact "<contact-or-group>" --lookback-days 7 --output "<new-directory>"
```

使用与 `context` 相同的范围与游标参数，在新目录生成 `conversation.json`、`media/` 与 `ai-context.md`（可选 `--html` 生成 `conversation.html`）。媒体记录 `exportedPath`、`sha256`、`bytes`、`materializationSource`（`local`/`native_helper_download`/`native_helper_on_demand`/`remote`）与 `quality`（`original`/`standard`/`thumbnail`）。详见 [export-context 细则](usage/media-and-archives.md#export-context给-ai-和其他项目的阅读包)。

### `sync-contact`：一个对象的首次导出与完成态增量刷新

```powershell
wechat-direct sync-contact --account primary --contact "<contact-or-group>"
wechat-direct sync-contact --account primary --contact "<contact-or-group>" --full-reconcile
```

首次在新空目录建档，已有匹配 `manifest.json` 与 `state.json` 的完成态档案时增量刷新，来源未变走校验快路径，有变化在同级事务目录验证后发布。未传 `--output` 默认落盘 `exports/contacts/<账号>/contact-<原生 ID SHA-256 前 16 位>` 并自动复用既有同绑定完成态档案（`existingArchiveReused: true`）。旧版说话人身份档案自动执行 `sender_identity_reconcile`。详见 [sync-contact 细则](usage/media-and-archives.md#sync-contact一个对象的首次导出与完成态增量刷新)。

### `moments`：读取当前本机朋友圈缓存

```powershell
wechat-direct moments --account primary --self --lookback-days 30 --limit 20
wechat-direct moments --account primary --contact "<contact>" --lookback-days 30 --limit 20
```

显式指定账号读取本机朋友圈缓存，不访问远端主页；区分窗口外已缓存（`target_cached_outside_requested_window`）与缓存未命中（`target_not_in_current_local_cache`）。详见 [moments 细则](usage/media-and-archives.md#moments读取当前本机朋友圈缓存)。

### `sync-moments`：导出当前缓存快照

```powershell
wechat-direct sync-moments --account primary --self
wechat-direct sync-moments --account primary --contact "<contact>"
```

建立或增量刷新当前设备可见的朋友圈缓存快照，账号、对象与输出目录严格隔离。详见 [sync-moments 细则](usage/media-and-archives.md#sync-moments导出当前缓存快照)。

### `media-open`：打开一条精确绑定的媒体

```powershell
wechat-direct media-open --account primary --locator "<voice-locator>" --output "<output.wav>" --voice-wav
wechat-direct media-open --account primary --locator "<media-locator>" --output "<output-file>" --local-only
```

按同账号、同消息 `locator` 精确打开，目标文件必须不存在。图片按本机原图 → 本机正常图 → 助手索引 → 显式按需临时下载（隐藏短命子进程占发送轮次，前台约 13.5 秒 / 15 秒内返回，超时保留后台续下并先交缩略图）→ 缩略图顺序交付，`--local-only` 禁止联网和按需下载；视频仅找到本机缩略图时返回 `status=partial`、`reason=only_video_thumbnail_local`。后缀跟实际内容走，直接打开 `view.path`（静态图即原文件，单帧/静图 `.still.png`，动图拼图 `.frames.png`）。语音普通导出 SILK，`--voice-wav` 派生 WAV。完整诊断、按需下载重试、helper 语音读回与加密表情/WXGF 规则见 [media-open 细则](usage/media-and-archives.md#media-open打开一条精确绑定的媒体)。

### `sticker` 私人表情库

```powershell
wechat-direct sticker favorites --account primary --limit 20 --offset 0
wechat-direct sticker add --account primary --from-favorites --limit 10 --offset 0
wechat-direct sticker find --account primary --untagged
wechat-direct sticker open --account primary --id "<id>" --output "<任务临时目录>/chosen"
wechat-direct sticker tag --account primary --id "<id>" --add-tag "点头" --note "适合确认安排"
wechat-direct sticker remove --account primary --id "<id>"
```

默认空库，按账号分页查看微信收藏（`favorites`）并按页/`--md5`、本机文件/目录或同号聊天 `--locator` 显式登记（`--local-only` 禁联网，跳过 `.frames.png`/`.still.png` 预览）。相同字节去重，`open` 校验 SHA-256 并仅对 ≤1 MiB 且宽高均 ≤1024 px 的真实 GIF 建议 `send-emoticon`（只交付不自动发送）。索引随 `accounts.json` 同目录仅留本机，`remove` 保留原件。详见 [sticker 细则](usage/media-and-archives.md#sticker-私人表情库)。

### `preserve`：保全一个明确的聊天窗口

```powershell
wechat-direct preserve --account primary --contact "<contact-or-group>" --lookback-days 1 --output "<preserve-directory>"
```

生成自包含保全目录，复制窗口内本机可精确打开的媒体与可用派生 WAV，不自动请求远端表情，缺失项保留明确缺口。详见 [preserve 细则](usage/media-and-archives.md#preserve保全一个明确的聊天窗口)。

### 实况项目结果（离线、按需）

`docs/live.contract.json` 为接入单，`docs/live.snapshot.json` 保存按需更新的规模、依赖检查与历史实测。初次接入运行 `wechat-direct live-snapshot --exports "<默认导出根>" --verify --owner-output "<私有配套目录>/runtime/live.owner.json" --companion-doc "<已映射的私有配套文档>" --public-copy docs/live.snapshot.json`，不打开微信、不补拉媒体。初始化后 `sync-contact`/`repair-media` 事务出口自动刷新默认导出根汇总。详见 [实况项目结果细则](usage/media-and-archives.md#实况项目结果离线按需)。

### `doctor` 与 `verify-export`

```powershell
wechat-direct doctor --config "<path-to-accounts.json>"
wechat-direct verify-export --output "<export-directory>"
```

查不到新消息先跑不带 `--environment-only` 的 `doctor`，看 `configuration.filesPresentByAccount` 核对主副号载体是否在位（不读内容）。`verify-export` 只读核验档案、快照、阅读包和保全包的哈希、大小、绑定与媒体关系，不修复文件。详见 [doctor 与 verify-export 细则](usage/media-and-archives.md#doctor-与-verify-export)。

### `helper`：原生按次动作与任务内会话

可选接入层，固定适配 Prometheus-first/helper 提交 `0a0cf6e09650fd2838af2042c4d7472c071977ee` 的 `NativeTextService`（上游仅限个人非商业使用，禁止运行其 `main.py`/`web.py`/`PluginManager`）。可选安装 `.[helper]`，配置优先级：`--helper-config` > `WECHAT_DIRECT_HELPER_CONFIG` > `.wechatdirect.local.json` 的 `helper_config`。所有动作必须明确 `--account primary|secondary`（禁用 `auto`），每次动作前核对原生登录 ID 与 `expected_moments_author_sha256`：

```powershell
wechat-direct helper status --helper-config "<helper-config.json>"
wechat-direct helper send-text --account secondary --target filehelper --text "明确要求发送的文字"
wechat-direct helper send-image --account secondary --target filehelper --path "<absolute-image-path>"
wechat-direct helper send-file --account secondary --target filehelper --path "<absolute-file-path>"
wechat-direct helper send-emoticon --account secondary --target filehelper --path "<absolute-gif-path>"
wechat-direct helper send-voice --account secondary --target filehelper --path "<absolute-silk-path>"
wechat-direct helper send-paced --account secondary --contact "<称呼>" --since "<读到的最后一条的时间>" --bubble "第一条" --bubble "第二条"
wechat-direct helper session --account secondary --event-target filehelper --realtime --asr-root "<ChineseASR绝对根目录>"
```

- **单次发送与群动作**：支持显式 `--target` 或精确/有效称呼 `--contact`（失效称呼报 `helper_stale_alias_requires_resolution`），文本单条上限 1023 UTF-8 字节；另接入 `send-at-text`、`group-members`、`invite-group-members`、`create-group`（群操作未实群验收）。
- **分步发送 `send-paced`**：默认只打印计划不连原生服务，加 `--send` 才发；发送前与每条间读本机记录，遇新消息停发（`chat_moved`），回执不明返回 `send_uncertain` 不重发。可加 `--wait-after` 共用连接接着等回复；发送会通过账号“发送轮次”请正在挂着的 `wait-new` 自动让路并在发完后重连。账号退出返回 `login_required`。
- **任务内 stdio 会话与实时接收要求**：按需 JSON Lines 会话缓冲显式 `--event-target` 至多 200 条事件，好友申请票据仅活在当前连接内存，退出或 EOF 必须 `stop` 并卸载桥接。开启 `--realtime` 后，从本机首次收到新消息到完整上下文（正文、引用与所需媒体）交付 AI 总计不超过 15 秒，接收前预热解码与本地识别，超时、未读图片/动图（`visualRead=false`）和媒体缺口必须明示；2026-11-15 真机验收文字（0.43–0.48s）、图片（1.12–1.19s 正常图）、引用（0.41s）、语音（前轮 5.43s）四类全部通过。
- **回执与版本缺口**：`wechatAccepted=true` 不等于 `actualReadback`，`status=unknown` 禁自动重发，`cleanup` 失败标 `partial`；`.13` 主动加好友、完整联系人扫描及 helper 朋友圈接口明确不可用。完整参数、发送轮次让路细节、JSON 会话协议与 11-15 逐次验收表见 [原生 helper 与实时会话分册](usage/helper-and-realtime.md)。

## 后台等新消息

```powershell
wechat-direct wait-new --account secondary --target "<原生ID>" --since "2026-01-01T10:00:00+08:00" --stop-file "<绝对路径>/wait.stop"
```

交给宿主后台运行，只等待并报告不思考不发送不自动重挂；明确 `--account primary|secondary` 与 `--target`/`--contact`，默认 `--settle-seconds 15`（本人正在聊用 `120`）、`--max-minutes 1440`。持有单条原生连接，收发让路不退出，关闭前补读本机记录；账号退出返回 `login_required`（退出码 2），加 `--wait-login` 可只读每 5 秒轮询登录并在恢复后返回 `login_restored`（退出码 0）。正常结束（`new_messages`/`timed_out`/`stopped`/`login_restored`）退出码 0，故障（`locked`/`read_failed`/`connection_lost`/`login_required`）退出码 2；可配置 `personal_data_access` 门控并通过创建 `--stop-file` 安全停止。详见 [后台等新消息分册](usage/wait-new-and-watch.md#后台等新消息)。

### 只提醒和我或指定话题有关的消息

`wait-new` 与只读 `context` 共用筛选条件，只在显式账号与聊天中找对方发来的消息：

```powershell
wechat-direct context --account secondary --contact "<群名>" --chat-type group --since 2026-06-01 --watch-me --watch-name "小林" --watch-topic "例会 周三" --watch-topic "会议 改期"
wechat-direct wait-new --account secondary --contact "<群名>" --chat-type group --since "<上次已读时间>" --watch-me --watch-name "小林" --watch-topic "例会 周三" --watch-topic "会议 改期" --max-minutes 30
```

任选一项，不与 `--include-self`/`--self-only`/`--contains`/`--around` 合用。`--watch-me` 区分原生 @（`native_at_self`）、引用本人（`quoted_self`）与纯文字线索（`at_text_clue`）；`--watch-name` 与可重复的 `--watch-topic` 仅匹配可读文字及已有语音转写。完整筛选与续读口径见 [按次筛选细则](usage/wait-new-and-watch.md#只提醒和我或指定话题有关的消息)。

## 故障与恢复边界

- 完成态档案再次运行可增量刷新或 `--full-reconcile` 重核；`sync-contact` 在普通增量、完整重核与 `noChange` 返回前都会重新核对 manifest 自身哈希、manifest/state 绑定与全部正文、记录及声明媒体/WAV，任一不一致精确失败并保留原文件。
- 新版中断未发布构建留在 `<output>.wechat-transaction`；旧版无事务元数据的半成品报 `sync_output_not_initialized`，遗留 `.sync.lock` 报 `sync_already_running_or_stale_lock`，均不自动删除。
- `verify-export` 是只读验证，不会修复归档；本项目不提供 restore/import（恢复/导入）回微信的能力。
- 失败 JSON 保留稳定 `error`、`retryable` 与 `nextAction`，保留已有 `.incomplete` 输出。

## 输出文件

- **`sync-contact`**：`ai-context.md`、`context.md`、`messages.jsonl`、`manifest.json`、`state.json`、`last-run.json` 与 `media/`（含派生 WAV，不自动补抓全历史远端表情）。
- **`sync-moments`**：同上目录结构，记录文件为 `moments.jsonl`。
- **`preserve`**：`messages.json`、`manifest.json` 与按消息关系组织的 `media/`；`media-open` 只产出指定的单个文件。详情见 [输出文件说明](usage/media-and-archives.md#输出文件)。

## 许可证

本项目使用 MIT License，见 [LICENSE](../LICENSE)。

归档事务、定点修复与诊断细节见 [恢复与结果边界](RECOVERY.md)。
