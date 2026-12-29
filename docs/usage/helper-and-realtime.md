# 原生 `helper` 与实时会话

返回 [使用说明主手册](../USAGE.md#helper原生按次动作与任务内会话) ｜ 后台等新消息见 [wait-new 与按次筛选](wait-new-and-watch.md)

本分册涵盖可选 `helper` 原生接入层的许可与配置、单次发送动作、`send-paced` 分步发送与让路规则、stdio 任务内会话、`--realtime` 15 秒实时上下文要求及 2026-11-15 真机验收、好友申请和回执/清理边界。

## 许可、安装与配置

这是可选接入层，固定适配 Prometheus-first/helper 提交 `0a0cf6e09650fd2838af2042c4d7472c071977ee` 的 `NativeTextService`。上游须单独放置并保留其 `LICENSE`、`THIRD_PARTY_NOTICES.md` 与 MinHook 许可；上游限免费个人非商业使用，并非本项目的 MIT 许可。不要运行上游 `main.py`、`web.py` 或 `PluginManager`：其默认插件包含收到撤回后补发等写动作。这里直接使用原生服务，不启动机器人业务插件、LLM、定时任务或网页端口。

主 CLI 的 64 位 Python 3.14 环境可选安装 `.[helper]`（增加 `pefile`）。helper 缺失不影响现有读取和 `doctor`。本机另建被忽略的 `helper-config.json`，只含两个绝对路径：

```json
{
  "runtime_path": "<absolute-path-to-pinned-helper-runtime>",
  "state_root": "<absolute-path-to-local-helper-media-state>"
}
```

配置优先级为显式 `--helper-config` > `WECHAT_DIRECT_HELPER_CONFIG` > `.wechatdirect.local.json` 的 `helper_config`。安装时在资料存储实际可用期间创建配置的 `state_root`；运行时不存在就明确失败，不从失效或未挂载的逻辑根递归建目录。其下按 primary/secondary 分开保存接收媒体及上游发送快照；使用时解析目录联接到真实绝对路径，配置仍保留稳定逻辑路径，子目录由上游在实际写入时创建。不扫描表情资料库或保存全账号聊天。状态命令只检查依赖与文件，不导入原生模块、不读微信账号、不注入 DLL，也不证明当前微信核心版本或功能已实测：

```powershell
wechat-direct helper status --helper-config "<helper-config.json>"
wechat-direct helper capabilities --helper-config "<helper-config.json>"
```

## 单次发送与群动作

动作必须明确 `--account primary|secondary`，不支持 `auto`；继承原有 `--config` 配置解析。先核来源身份，再将原生登录 ID 的 SHA-256 与该槽位 `expected_moments_author_sha256` 核对；不会与含存储后缀的来源承诺混比。每次动作前再次读原生登录身份，退出或切号立即阻止后续动作。

```powershell
wechat-direct helper send-text --account secondary --target filehelper --text "明确要求发送的文字"
wechat-direct helper send-image --account secondary --target filehelper --path "<absolute-image-path>"
wechat-direct helper send-file --account secondary --target filehelper --path "<absolute-file-path>"
wechat-direct helper send-emoticon --account secondary --target filehelper --path "<absolute-gif-path>"
wechat-direct helper send-voice --account secondary --target filehelper --path "<absolute-silk-path>"
```

发送目标用显式原生 `--target`，或 `--contact` 精确名称/已登记称呼；后者复用原有解析，但拒绝宽松/部分匹配，不猜接收者。查群可加 `--chat-type group`。文本支持 `--text-file` UTF-8 文件，原生单条上限为 1023 UTF-8 字节，中文通常每字 3 字节；空文本、NUL 或超限返回结构化错误，不截断、不自动分段重发。AI 需要分段时自行按字节边界组织，并逐条解释结果。

若已登记称呼失效，`--contact` 不会沿同名联系人继续发送，而在启动原生服务前返回 `helper_stale_alias_requires_resolution`；应先核对并显式指定 `--target`，或修复称呼后再执行。正常精确名称、仍有效的称呼及显式 `--target` 保持可用，不自动修改或删除称呼。

图片与动态 GIF 表情分别对应 `send-image` 和 `send-emoticon`。文件、语音沿用上游 `prepare_file`/`prepare_voice` 的上下文快照和清理，不直接绕过媒体生命周期。语音支持 Tencent SILK；单声道 16-bit PCM WAV 要求上游可选编码器 `pysilk`（发行包 `silk-python`），缺少时明确报错，可先用已有的 Python 3.11/pilk 路线转为 SILK。现有阅读端语音解码配置不会自动变成 helper 的 WAV 编码器。

其他已接入动作是 `send-at-text --target <群ID> --text <文字> --member <成员ID>`（可重复 member，1–8 人）、`group-members --target <群ID>`、`invite-group-members --target <群ID> --member <成员ID>` 和 `create-group --member <成员ID>`（至少两人）。群成员仅是已加载缓存快照，缺失返回 `members=null`，不冒充空群；群艾特、邀请、建群只完成接口接线，未做真实群操作验收。

## 分步发送 `send-paced` 与发送轮次让路

发给真人的文字用 `send-paced`，像打字很快的人那样一条一条发：

```powershell
wechat-direct helper send-paced --account secondary --contact "<称呼>" --since "<读到的最后一条的时间>" --bubble "第一条" --bubble "第二条"
```

不加 `--send` 只打印计划，不连原生服务（约 3 秒）：`now` 是现在几点，`lastFromOther`、`lastFromSelf` 是双方最后一条和过了多少分钟，`plan` 是每条的思考和打字秒数，`firstBubbleAt`、`lastBubbleAt` 是预计发出时间。第一条的思考、打字、等待秒数都是0，通过发送前检查后立即发；之后每条按默认每分钟100字打字，加0.5–2秒思考，微信自带表情（如 `[旺柴]`）每个算1.5秒，每条的打字时间再随机乘0.7–1.3，字数相同也不等时，可用 `--cpm`、`--think` 调整（`--cpm` 是平均速度）。加 `--not-before <时间>` 则到点立即开始首条发送前检查，不再人为等待；本机读取和原生调用仍有实际耗时，要等较久时放后台跑。

确认后加 `--send`。整组共用一次原生连接，发送前和每条之间都读本机记录：`--since` 之后对方有新消息返回 `chat_moved` 和没发的 `unsent`；整组发送前和发送期间本人自己发了新消息同样算，第一条之后按时间顺序用本组已发出的气泡逐条抵消同内容的本人消息，每条气泡只抵消一次，多出的本人消息仍停发，即使内容与后面尚未发送的气泡相同。读不到记录返回 `check_failed`，不盲发。回执不明返回 `send_uncertain`，`uncertain` 是那一条，不自动重发。发完读回，结果在 `readback`、`readbackComplete`，发送期间对方的新消息在 `newAfterSend`。`filehelper` 不做新消息检查，可用来试样子。

对方常秒回时加 `--wait-after`（与 `--send` 一起用，放后台跑）：发完不断开，同一条连接接着等回复，省去一次重连，发送和等待之间没有空档。结果多一个 `wait`，内容与 `wait-new` 的输出相同，但 `new` 不含本组刚发的气泡，`wait.nextSince` 已排在这些气泡之后；可用 `--settle-seconds`、`--max-minutes`、`--include-self`、`--stop-file`，含义同 `wait-new`。`--stop-file` 已存在时返回 `stop_file_exists`，什么都不发；发送途中或 `--not-before` 等待时出现则不再发后面的气泡，返回 `stopped` 和 `unsent`（不加 `--wait-after` 也一样）。没发完（`chat_moved`、`send_uncertain` 等）不进入等待。

**等待挂着也能直接发。** 一个微信进程同时只能有一条原生连接（上游的进程级占用锁 `Local\WxBotBridge.<pid>`；第二条连接若不被拒绝，会把正在用的桥接当遗留物卸载），所以发送和等待不能真的同时连着。发送命令会自己处理：它占住本账号的“发送轮次”，正在等待的 `wait-new` 或 `--wait-after` 在1秒左右看到后断开，等发送结束再重连接着等，同一进程不退出、不叫醒 AI，回报里 `steppedAsideForSend` 记让路次数。使用方不用建停止文件、等退出、再重挂。发送方中途崩溃时系统自动收回轮次，等待不会卡住。让路期间靠发前和每条之间的本机记录检查发现新消息（`chat_moved`），等待重连后也会读记录，3秒后补读一次，所以她这段时间发的不漏；本组刚发的气泡是本人消息，不会叫醒，等她回复时它们和回复一起出现在 `new` 里，`role=self`。实测主号文件传输助手：等待挂着时第一条约 7.3 秒发出，没挂时约 5.5 秒。

加 `--wait-after` 时，这个聊天已有普通等待在挂，发完就返回 `wait.status=existing_waiter`，由原来的等待接着等，`wait.nextSince` 已排在本组气泡之后。只有筛选等待时，发送命令自己等完整回复，没带关键词的回答也会交给 AI。同一聊天的筛选等待等普通等待结束后再重连，从原起点补读，让路期间仍可停止，原截止时间不变。等的是同号另一个聊天时，发完本命令接着占连接，那个等待重连不上，60 秒后报 `connection_lost` 交回 AI。

等发送轮次和重试占用中的连接合计最多等 60 秒。到时仍被占用就返回 `status=bridge_busy`，什么都没发，全部气泡在 `unsent`。排队或重试时收到停止文件就返回 `stopped`。`helper send-text` 等一次性动作同样会请等待让路，连不上时返回 `helper_bridge_busy`。`helper session` 不会让路。

账号已退出登录时不发送（微信升级后读不出账号也会这样报，那时重新登录解决不了），返回 `login_required` 和 `requiredAction=owner_relogin`，`sent` 是已发的，`unsent` 是还没发的；发送途中退出的那条若已调用原生接口，仍按 `send_uncertain` 处理，不自动重发。

## 按需 stdio 会话

需在同一 AI 任务连续收发、获取实时申请再显式同意时，使用按需 stdio（标准输入输出）会话，输入输出均为 UTF-8 JSON Lines（每行一个 JSON）：

```powershell
wechat-direct helper session --account secondary --event-target filehelper
```

```json
{"action":"send-text","target":"filehelper","text":"明确要求发送的文字"}
{"action":"receive","seconds":2,"limit":20}
{"action":"friend-requests"}
{"action":"accept-friend","request_id":"fr_<本会话实际返回的32位十六进制ID>"}
{"action":"close"}
```

每条请求对应一条回执；最后一条示例申请 ID 是占位符，不能直接使用。会话只接受固定动作及原生 ID，不接受任意上游方法名或昵称。来自显式 `--event-target`（默认 filehelper）的事件在当前会话内至多缓冲 200 条，保留最新事件，溢出的最旧事件计入 `dropped`；只留内存，退出即清空。`receive` 按上限 1–100 条取走积累事件，可有界等待 0–60 秒接收新事件，后续调用不会重复交付已取走的事件；`bufferedRemaining` 给出剩余条数，发生溢出返回 partial。原生 Hook 本身仍观察当前账号的全局消息和好友申请，媒体接收白名单只约束允许目标，不能声称已在原生层缩成文件助手专用 Hook；适配层不转交范围外消息、不持久化全账号消息。

媒体回调异步完成，后发 GIF 可能早于先发图片就绪；同一 `native_message_id` 从 pending 变为 ready/failed 是同一消息的状态更新，不是重复消息。用该 ID 对接同账号、同会话的 reader 记录，`sequence` 只辅助当前连接排序，不能把事件抵达顺序当作原生聊天顺序。`.13` 桥接仅带语音元数据而没有音频时，`receive` 可沿现有 reader 按所选账号、会话和服务器消息 ID 精确补取，核对发送者、收发方向与类型后保存到接收账号的媒体目录，成功返回 ready 及 `voice_source=local_database`，源内容缺失仍返回 failed。这只补全已观察到的实时事件，不补接收前历史、不常驻，也不自动重发。

## 实时上下文与 15 秒交付验收

实时上下文须显式开启，普通 session 的行为保持原样：

```powershell
wechat-direct helper session --account secondary --event-target filehelper --realtime --asr-root "<ChineseASR绝对根目录>"
```

启动先准备本地识别并返回就绪回执，再监听消息；读取消息时只使用已就绪模型，不触发冷加载。通过原生消息 ID 读取同一账号、同一对象的精确上下文：

```json
{"action":"read-context","target":"filehelper","native_message_id":"<本会话观察到的消息ID>"}
{"action":"context-results","request_id":"<read-context返回的request_id>"}
```

`read-context` 返回精确消息、引用、原媒体路径、缺口与首个完整的语音转写候选。同一消息已有微信原生转写缓存时直接读取；没有缓存时，已就绪本地模型与云端双路并行，保留来源，后到候选用同一 `request_id` 调 `context-results` 读取，不重新发送云请求；云请求有界完成。

`receive.events[].received_at` 是本机收到该次回调的整数秒 Unix 时间戳，上游未提供发送时间；精确消息的原生发送时间见 `read-context.messages[].createTime`（同为秒级时间戳），不能用收到时刻代替。

实时接收时，从本机首次收到新消息，到该消息、引用及所需媒体组成的完整上下文交给 AI，总计不超过 15 秒。聊天底稿和本地识别在接收前准备。消息到来后不冷启动模型、不串行等长超时。原生、已就绪本地和配置云通道可并行，先交同消息的首个完整结果。后到结果有含义分歧时核对原音。超时、未读图片或动图、媒体缺口必须明示，中途暴露的依赖故障仍修复。

`observedAt` 从原生事件首次观测起计时，`elapsed`、`onTime`、`late` 如实记录；15 秒完整上下文仍须真实链路验收，接口接线与模拟测试不代表已达标。图片和动图的 `materialComplete=true`、`ready_for_vision` 只表示材料齐备可供阅读；`visualRead=false` 时不得声明 `complete` 或 `onTime=true`，AI 必须实际打开内容看过，再判断图意与完整上下文是否按时获得。

2026-11-15 在基线 `57f1365` 上修复并重验，修复提交 `13ee203`、微信 `.13`。两个账号均按原生身份绑定；文字和图片由主号发给副号。实时入口先加载图片解码库及本地识别，监看回调从原生首次到达开始计时；材料读取使用原始起点后的 13 秒预算，实时缓存忙时不再整库 scratch 回落，缩略图明确标不完整。已准备快照的整库完整性检查留待普通读取处理，保留 `checkPending`，源库仍只读。

以下时间为北京时间。“AI 确认”是当前 AI 已读到工具正文或实际打开图片后留下的保守上界，包含取回和确认时间，不能只用 helper 的 `elapsed` 代替。

| 类型 | 首次 `observedAt` | 材料或正文就绪 | AI 确认 | 实际结果 |
|---|---|---|---|---|
| 文字 1 | 18:23:17.794581 | 0.477 秒，完整 | 18:23:23.224676，5.430 秒 | 本次通过 |
| 文字 2 | 18:23:56.397794 | 0.434 秒，完整 | 18:24:02.176291，5.778 秒 | 本次通过 |
| 图片最终 1 | 18:27:55.000465 | 1.190 秒，正常图 | 18:28:02.491665，7.491 秒 | 实际打开正常图，本次通过 |
| 图片最终 2 | 18:28:15.333514 | 1.121 秒，正常图 | 18:28:23.421458，8.088 秒 | 实际打开正常图，本次通过 |
| 引用实收 | 18:34:17.792499 | 0.410 秒，正文、引用 ID 和原文完整，同秒写入会话输出 | 18:34:44.094148，26.302 秒 | 通过。原生漏接已修复；26 秒是测试 AI 当时在等转告消息、事后才读，属测试方读取延迟，不是程序交付用时 |
| 语音前轮 | 17:36:46.144664 | 5.430 秒，本地转写完整 | 17:36:59.259223，13.115 秒 | 前轮通过，本轮未重新发送；后到云结果也成功、含义一致 |

慢点已由实际堆栈定位：消息库快照 `quick_check` 曾占 16.846 秒；首次 WXGF 解码还曾在加载 PyAV 原生模块时停约 11 秒。前者已移出已准备实时快照的读取路径，后者已移到接收前准备；解密、缓存扫描及 SQLite 检查也共用有界截止时间。普通读取仍执行待处理的完整性检查，中断刷新保持 dirty。

实收引用正文为“用户在引用”，引用了本轮“测试 15 秒 #r2-10，文字链路验收。”；按实际原生记录交付，没有把另一条指定测试正文混作同一消息。主持 2026-11-15 复核判定：文字、语音、图片、引用四类都在 15 秒内把完整上下文交到 AI 会话输出（引用 0.41 秒）。“AI 确认”一列另含测试 AI 自己的取回和读图时间，只作上界参考；以后复验仍以原生首次到达到会话输出完整结果的用时为准。

本地识别准备失败时，CLI 的 `realtime_local_prepare_failed` 回执保留 `diagnostic`，其中包含识别进程返回的失败类型和原因，便于定位依赖故障。

只处理显式目标，不做全账号同步或自动回复，不开服务端口；`close` 或 stdin EOF 清理本任务启动的识别及辅助进程。

## 好友申请、卸载与回执边界

好友申请仅来自当前活连接，不补历史、不自动同意。申请票据只留上游内存，不写 JSON 回执、日志或普通配置；用公开 `request_id` 在同一会话显式 `accept-friend`。当前目录已标记 accepted 的申请再次提交时返回 `outcome=previously_accepted`、`nativeInvoked=false`；`wechatAccepted=null` 表示本次没有新的原生完成回执，之前通过的证据来自当前活连接目录，会话仍可继续。close、EOF 或连接结束会清空申请窗口；退出后不能靠旧 ID 恢复票据。按次 CLI 的 `friend-requests`/`accept-friend` 在读取配置或加载原生模块前直接返回 `helper_live_session_required`；应通过 session 内的同名 JSON 动作完成，不能跨进程复用申请 ID。

普通动作执行后在 finally 中 stop；会话 close/EOF 也清理并卸载桥接，EOF 额外输出最终 close 清理回执。会话启动、输入循环或卸载失败时进程退出码非零；可恢复的单条请求失败仍以逐条 JSON 回执为准，不累计为整个连接失败，正常 EOF/close 且卸载成功可退出 0。没有全局 daemon（常驻服务）、HTTP 端口、命令队列或任务结束后保留的服务。当前 `.13` 的主动加好友、完整联系人扫描及 helper 朋友圈读/发/互动明确返回不可用；原有数据库 `moments`/`sync-moments` 保持可用。

回执中 `invocationCompleted` 表示适配调用是否返回，`wechatAccepted` 只在上游原生完成回执明确成功时为 true，`actualReadback=not_checked` 表示还没有从微信数据库或客户端验收实际结果。超时、异常或回执丢失返回 `status=unknown`、`retryable=false`，会话阻止继续发送，应先精确读回目标再决定后续；不自动重试。`cleanup` 单独报告卸载结果，发送已受理但清理失败为 partial，不能当作全成功。失败时上游可能留下其 `.runtime/native_requests` 报告或桥接，应按上游清理流程核实，不能强杀后直接重发。
