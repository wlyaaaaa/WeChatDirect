# 后台等新消息（`wait-new`）与按次筛选

返回 [使用说明主手册](../USAGE.md#后台等新消息) ｜ 原生发送与轮次让路见 [原生 helper 分册](helper-and-realtime.md#分步发送-send-paced-与发送轮次让路)

本分册涵盖 `wait-new` 的完整参数、连接与补读、登录等待、JSON 返回口径、访问门控、停止方式，以及与 `context` 共用的按次关注筛选（`--watch-me`、`--watch-name`、`--watch-topic`）。

## 后台等新消息

AI 需要等指定聊天来消息后再开始处理时，把下面的命令交给宿主的后台执行功能；宿主在命令结束后通知原对话。命令只等待和报告，不思考、不发送，也不自动重挂：

```powershell
wechat-direct wait-new --account secondary --target "<原生ID>" --since "2026-01-01T10:00:00+08:00" --stop-file "<绝对路径>/wait.stop"
```

`--account` 必须明确选 primary 或 secondary；`--target` 和 `--contact` 二选一，称呼只允许精确联系人或已登记别名，可加 `--chat-type group|private`。`--config` 指定账号配置。`--since` 是上次读到的最后一条消息时间，不带时区按北京时间解释。默认 `--settle-seconds 15`：收到对方消息后等连续15秒没有更新再返回，从首条触发起最多等 `max(60, settle_seconds)` 秒。等静默期间本人自己回了，这一轮不叫醒，继续等对方下一条。本人正在自己聊时用 `--settle-seconds 120`，对方说完两分钟本人没接才叫醒。`--max-minutes` 默认 1440 分钟，只管这次命令。到点先看 `status` 和 `new`，是否续等按原任务约定。仍在约定的等待期内时，调用方用 `nextSince` 接续，按剩余时间设置 `--max-minutes`。等待不含发送授权。`--include-self` 也允许本人事件触发，仅用于从手机发到文件传输助手验收。

命令使用一个经过登录身份核对的原生连接，接收范围仅为指定原生ID，不加载语音识别。连接后先读一次本机记录补齐 `--since` 到连上之间的消息，如果还没开始等对方说完，约 3 秒后再补读一次，防止连上前到达、当时还没写进记录的消息漏掉。随后等实时事件，准备叫醒前再读一次，记录最后一条是本人发的就不叫醒（私聊里本人的消息没有实时事件）；已确认聊天对象并进入等待后，中途遇到 `connection_lost` 或 `login_required` 会在关闭连接后尝试补读，失败记在 `finalReadError`。正常收到消息或到点也会在关闭连接后补读，`stopped` 不读。连接失败或补读未成功时，`new` 为空不能证明没有新消息。`nextSince` 未推进就保留原 `--since`，确认账号和聊天对象后再从那里续读，不能凭未确认的称呼查消息。没有定时轮询或断线降级。等待中的延迟补读失败记在 `recheckError`，继续等待。`--since` 按秒比较，与它同一秒的新消息不算新；发完马上等回复请用 `helper send-paced --wait-after`。

首次等连接和中途给发送让路都计入 `--max-minutes`，重连不重新计时。到点返回 `timed_out`，看到停止文件返回 `stopped`，两种情况都不再发起连接。已经开始的原生调用和清理会自然收尾。

账号退出登录时返回 `status=login_required`、`requiredAction=owner_relogin`，这时只有本人能重新登录。若回执里有补读的消息，先核对内容并记下 `nextSince`。调用方通知本人后，加 `--wait-login` 重挂：账号未登录时只读核对登录状态（每5秒一次，不向微信加载任何东西），本人登录后立刻返回 `login_restored` 和期间的新消息，调用方在原任务范围内按 `nextSince` 续等。若有尚未发出的内容，先核对新消息和原发送授权。账号本来就在线时与普通等待相同。到 `--max-minutes` 仍未登录再返回一次 `login_required`，收到 `--stop-file` 返回 `stopped`。

标准输出是一份JSON：`status` 为 `new_messages`、`timed_out`、`stopped`、`login_restored` 时退出码0（正常结束，具体看 `status`），`locked`、`read_failed`、`connection_lost`、`login_required` 时退出码2。`now`、`since`、`nextSince` 和每条 `new[].time` 都是北京时间；`waitedSeconds` 为本次耗时；`new` 列出本次读到的双方新增消息的 `role`、`type`、`content`、`minutesAgo`；带媒体的消息另有 `media[]`（`kind`、`locator` 等），可直接交给 `media-open`，不用再跑 `context` 查编号；语音已有微信自己的转文字时 `content` 是该文字，`contentSource=wechat_native_cache`。`nextSince` 取本次读到的最新发送时间，`new` 为空时保持原时间。`pushAvailable`、`connectedSeconds` 说明连接情况；有事件时附首事件收到时间及与本机记录发送时间的秒差，尚无法匹配时差为null。`cleanup.dllUnloaded` 单独说明原生桥接是否卸载成功。图片和语音仍需原有媒体命令阅读，不把文字投影当完整媒体语境。

可选本机设置 `personal_data_access` 必须是检查模块的绝对路径：`wait-new` 在命令开始、关闭实时连接后最终读记录之前各查一次 `check_access("factor")`，接收事件期间不反复检查；`helper send-paced` 只在命令开始检查一次。只有字典中的 `status=pass` 放行；文件缺失、检查异常、锁定均返回 `locked` 和 `required_action`。最终读取前锁定时不输出消息正文，`new` 为空、`nextSince` 保持原 `since`。不配置时不检查，便于其他使用者使用。本机真实路径不写入仓库。

后台安全停止：在另一个命令中创建 `--stop-file` 指定的文件，等待命令将在下一次接收检查时返回 `stopped` 并关闭连接；该文件由调用方维护，复用前先清理。前台可按Ctrl-C。正常结束、到点结束和Ctrl-C都会调用关闭。上游有独立隐藏清理进程，在持有者被单独强杀后尝试卸载，下一次启动也会清理遗留桥接；清理可能失败，不能保证任意强杀后绝无残留，避免强杀整个进程树而同时杀掉清理进程。

## 只提醒和我或指定话题有关的消息

`wait-new` 和只读的 `context` 共用筛选条件。只在指定账号和聊天内找对方发来的消息。下面用虚构的例会举例。

```powershell
wechat-direct context --account secondary --contact "<群名>" --chat-type group --since 2026-06-01 --watch-me --watch-name "小林" --watch-topic "例会 周三" --watch-topic "会议 改期"
wechat-direct wait-new --account secondary --contact "<群名>" --chat-type group --since "<上次已读时间>" --watch-me --watch-name "小林" --watch-topic "例会 周三" --watch-topic "会议 改期" --max-minutes 30
```

- 任选一项即可，多项命中只列一次。群聊和私聊都要明确选 `primary` 或 `secondary`。不与 `--include-self`、`--self-only`、`--contains`、`--around` 合用。不带筛选条件时仍按原方式等待或阅读。
- `--watch-me` 查群里原生 @ 本人和群聊、私聊中直接引用本人消息的回复。`watch.reasons` 的 `native_at_self` 只认同消息原生 @ 名单里与本账号匹配的身份，`quoted_self` 要能在同一聊天按消息 ID 查回本人发的原话。群里只有 @ 字样、找不到原生名单时，按本群可核实的本人昵称、微信号、备注、显示名或原生 ID 匹配到的（如“@小林在吗”）仅标 `at_text_clue`。看 `atSelf` 区分是、否和无法确认（null），`quoteRole` 为 `unknown` 表示引用归属不明，null 表示没有识别到引用。
- `--watch-name` 匹配指定称呼的文字片段，标 `name_text`。同名、转述都有可能。AI 按话题给出多组 `--watch-topic`，一组内空格分词须在同条文字中全部出现，组间任选。兼容全半角、忽略英文大小写，标 `topic_clue`。这两项可重复。只比对本条可读文字，语音仅含微信已有转写，不看附件内容。相关性和是否要回由 AI 看原话及前后文判断，命中不会自动发送。
- `context` 先在扫描页里找命中，再按 `--return-limit` 取最新几条。即使本页为空，只要 `coverage.hasMore` 为真，就保留账号、聊天和全部筛选条件，带上 `--cursor` 续读。另用不带筛选的 `context --around` 看前后文。检查 `watch.gaps` 的发送者不明、引用归属不明和 @ 字样无法核实的数量，以及 `coverage` 的正文缺口。未知发送者不会触发等待。
- 筛选等待以本机记录为准。首次收到对方事件后等 `--settle-seconds` 再核对，连续闲聊不延长这一轮。本人发言不会触发或取消别人的命中。未命中继续等，重连按原时间补读。到点、断连或登录状态变化时也看 `new` 和 `finalReadError`。`new` 只列命中，带发送者、消息 ID、原文、理由和可读的被引原话。`nextSince` 只推进到最新命中，无命中保持原值，仍按秒排除起点。核对同一秒或迟到记录可用含起点的 `context`，按账号、聊天和消息 ID 去重。
