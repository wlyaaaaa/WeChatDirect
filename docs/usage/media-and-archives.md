# 媒体打开、表情库、朋友圈与导出归档

返回 [使用说明主手册](../USAGE.md) ｜ 归档事务与故障恢复见 [恢复与结果边界](../RECOVERY.md)

本分册涵盖 `media-open`、`sticker`、`export-context`、`sync-contact`、`moments`、`sync-moments`、`preserve`、实况项目结果（`live-snapshot`）、`doctor`、`verify-export` 与输出目录结构的完整细则。

## `export-context`：给 AI 和其他项目的阅读包

```powershell
wechat-direct export-context --account primary --contact "<contact-or-group>" --lookback-days 7 --output "<new-directory>"
wechat-direct export-context --account primary --contact "<contact-or-group>" --cursor "<continuation.cursor>" --output "<next-page-directory>"
```

该命令与 `context` 使用相同的范围、锚点和分页参数，默认生成：

- `conversation.json`：完整的本次消息页、发送者、引用、媒体清单、读取缺口和后续游标。消息数组是阅读顺序的依据。
- `media/`：本次能够精确打开的媒体文件。媒体项中的 `exportedPath` 相对于阅读包目录，`sha256` 和 `bytes` 描述实际导出的字节；相同文件可以复用，每次消息中的出现位置仍保留。`materializationSource` 区分 `local`、`native_helper_download`、`native_helper_on_demand` 与 `remote`，`quality` 标记 `original`（原图）、`standard`（正常图）、`thumbnail`（缩略图），`mimeType`、尺寸和 `frameCount` 说明实际可读格式。阅读包不需要源数据库 locator、私有 URL 或解密参数。
- `ai-context.md`：按顺序阅读的入口摘要及媒体引用。摘要不是完整历史，完整本次结果在 `conversation.json`；图片和表情包需要实际交给视觉能力查看，不能由文件名或占位文本推断内容。

输出目录必须是新目录；已有目录和同名 `.incomplete` 均会保留并返回错误。部分消息或媒体不可读取时仍交付可用内容，并报告 `partial` 与具体缺口。`coverage.hasMore` 表示还可继续读取；后续页应使用其游标保持同一账号、聊天和时间窗。

需要人工查看时，可追加 `--html` 生成引用同一批媒体文件的 `conversation.html`。复制阅读包时应一起复制整个目录，以保留相对媒体路径。默认 AI 阅读流程不需要 HTML、浏览器或服务。

## `sync-contact`：一个对象的首次导出与完成态增量刷新

```powershell
wechat-direct sync-contact --account primary --contact "<contact-or-group>"
wechat-direct sync-contact --account primary --contact "<contact-or-group>" --full-reconcile
```

第一次只在全新空目录中为点名对象建立本机可见档案。已有匹配 `manifest.json` 和 `state.json` 的完成态档案时，重复同一命令才会使用来源指纹、游标和有界重叠窗口增量刷新；需要重新核对全部本地历史时，可再次显式使用 `--full-reconcile`。来源未变时仍核验已有档案、媒体和并发变化，但跳过整树复制、暂存副本验证和目录改名；有变化时先在同级事务目录完成构建和校验，再发布。正常失败保留原档案；硬中断使用 [恢复与结果边界](../RECOVERY.md#归档事务与显式恢复) 中的 `recover-export` 检查和恢复。它不是逐消息断点续跑，也不是全账号同步或常驻任务。

未指定 `--output` 时，默认目录为 `exports/contacts/<解析后的账号>/contact-<原生 ID 的 SHA-256 前 16 位>`，同一个联系人换微信名称或登记称呼仍用同一目录。默认目录不存在时，先查该账号目录及旧版 `auto` 目录下完成态档案的 `manifest.json`，沿用清单账号相同且 `contact.nativeId` 相同的目录；多个匹配时选 `messageCount` 最大的，并在结果中返回 `existingArchiveReused: true`；没有匹配才新建。显式 `--output` 的行为不变，沿用档案仍执行原有账号、身份绑定和完整性校验。

说话人编号只在消息所在分片的 `Name2Id` 中解释；本人原生用户名按该账号既有用户名承诺匹配，不从账号目录后缀、昵称或其他数据库推断。主副账号、私聊和群聊共用此规则，消息 `serverId` 与 `nativeId.value` 始终以字符串返回，避免长整数精度丢失。

旧版档案在下次运行同一对象的 `sync-contact` 时，先校验原档案，再自动重核该对象当前本机可见的全部历史，回执模式为 `sender_identity_reconcile`；完成后恢复普通增量。源中已不存在的旧消息保留正文和原归属证据，但现行说话人显示“身份未重核”，数量见 `senderIdentityUnrecheckedRetainedCount`。升级不会主动扫描或修改其他聊天档案。

## `moments`：读取当前本机朋友圈缓存

```powershell
wechat-direct moments --account primary --self --lookback-days 30 --limit 20
wechat-direct moments --account primary --contact "<contact>" --lookback-days 30 --limit 20
```

必须显式指定账号，可读取该账号自己的缓存或按一个精确联系人筛选。它不会访问远端主页；当前缓存没有目标时会返回可行动的缺口。

`targetCacheStatus=target_cached_outside_requested_window` 表示该人的内容已缓存，但本次日期范围内没有命中；`targetCachedWindow` 给出已缓存内容的时间范围。这种情况不会要求重新打开资料页。只有确认目标不在当前缓存中时，才返回 `target_not_in_current_local_cache` 及相应操作提示。

## `sync-moments`：导出当前缓存快照

```powershell
wechat-direct sync-moments --account primary --self
wechat-direct sync-moments --account primary --contact "<contact>"
```

该命令建立或刷新当前设备可见的朋友圈缓存快照，不承诺远端全历史。只有完成态快照才能安全重复刷新；账号、对象和输出范围始终保持隔离。

## `media-open`：打开一条精确绑定的媒体

定位值必须来自同一账号、同一消息结果中的 `locator`。图片、文件或视频仅找到原生路径时，返回 `openable=null`、`materializable=true`，实际打开成功后才标记可读；`requiresNetwork` 区分本地待读取与需要请求原生表情来源。不会根据模糊文件名扫描目录或猜图。示例：

```powershell
wechat-direct media-open --account primary --locator "<voice-locator>" --output "<output.silk>"
wechat-direct media-open --account primary --locator "<voice-locator>" --output "<output.wav>" --voice-wav
wechat-direct media-open --account primary --locator "<media-locator>" --output "<output-file>" --local-only
```

图片无需先点开：依次交付本机原图、本机正常图、助手索引中已有的正常图；显式 `media-open` 还会临时连接所选账号，按这条消息下载正常图，最后才退回缩略图。存在单独原图时，本机 `.dat` 标 `quality=standard`；没有单独原图时标 `original`。已有助手图来源为 `native_helper_download`，临时下载为 `native_helper_on_demand`，完成回执中的下载耗时见 `imageDownload.downloadElapsedSeconds`。临时下载需要该账号在电脑上登录，由隐藏的短命子进程占用发送轮次、连接、下载、写索引、关闭连接并归还轮次；不发消息。前台从命令开始只等到约 13.5 秒，留出写文件和输出的余量，15 秒内交回。第一次下载明确失败或报错、收尾完成且尚未到第 10 秒时，自动重试一次；未登录或助手不可用立即退回。

到截止仍未下载完时，`imageDownload.reason=native_image_download_timeout`、`backgroundPending=true`，先交缩略图；原生任务留在子进程内按上游保护完成或放弃，不强行掐断或卸载。同账号、同聊天、同消息已有后台下载时共用它，不重复下载。后台完成后正常图写入现有索引，稍后再读这张图直接命中；后台失败则下次显式读取可重新尝试。正常图已写入、只是连接收尾还在进行时，仍交正常图，附 `cleanup.status=pending`。子进程无常驻服务、端口或队列，正常收尾后自行退出；上游原生调用或收尾异常卡住时，前台仍按截止返回。

图片下载报告 `imageDownload.reason=bound_account_not_logged_in` 表示账号未登录。`native_image_worker_exited` 表示进程退出前没交回结果，不能据此判断登录状态。启动进程的调用方收到诊断时，回执还会列出 `stage`（读取请求、解析参数、下载、写入临时文件或替换结果文件）、`exceptionType` 及系统提供的 `errno`、`winerror`。诊断不保存异常原文、路径或媒体参数。

`--local-only` 只读本机和已有助手索引，不触发临时下载。`context`、导出及实时会话 reader 也不触发这次下载：只有缩略图时，`context` 标 `only_thumbnail_local` 并给出需要登录的 `standardDownload` 提示；实时会话继续用自己的连接下载。最终只能交缩略图时，`media-open` 回执为 `status=partial`、`quality=thumbnail`，说明只能看出大致内容、看不清小字和细节；`nextAction=use_thumbnail_for_gist_and_tell_owner` 要求 AI 用缩略图判断大意，并在回复中告诉本人这次看的是缩略图。后台仍在下载时，警示另说明“下完后再读这张图就是正常图”，`imageDownload.nextAction` 提示稍后再读。连缩略图都未取得时保留 `image_not_stored_locally`。

对于视频，优先用 `hardlink.db` 和原生 MD5 核对可播放的完整文件。只能按同一条视频的原生文件名找到本机 JPEG 缩略图时，`media-open` 交付 JPEG，返回 `status=partial`、`kind=video`、`reason=only_video_thumbnail_local`，`view.path` 指向实际画面。内容摘要限于这帧可见的画面，动作、声音和时序仍有缺口。临时下载入口只支持图片，缩略图回执不会触发视频下载。阅读包或保全包里的缩略图计入已保存文件，包状态仍为 `partial`，`delivery.gapKinds.media_thumbnail_only` 另计缺原件的条目。

目标输出必须不存在，包括发布前被另一进程创建的情况。图片会交付标准可读格式，表情保留静态或动画；语音普通调用保留 SILK，`--voice-wav` 使用 [主手册安装节](../USAGE.md#安装) 中的 Python 3.11 + `pilk` 派生 WAV。stdout 回执给出实际类型、质量、来源、字节数和 SHA-256。

图片和表情的文件后缀跟实际内容走：`--output emo` 或 `--output emo.jpg` 而内容是 GIF 时，实际写成 `emo.gif`，以回执的 `output` 为准。回执的 `view.path` 是该打开的那一个文件，不用自己抽帧、改后缀：

- 静态 PNG/JPEG/WebP：就是原文件。单帧 GIF 或每帧都一样的“动图”：同目录的 `<名字>.still.png`，`animated=false`。
- 真动图：同目录的 `<名字>.frames.png`，一张拼图，不同的帧按时间排好并标出帧号和秒数，透明背景铺白。`distinctFrames` 是不同的帧数，`framesShown` 是拼进去的帧数（最多 25，首尾都在），`complete=false` 表示有帧没拼进去。
- `view=null` 和 `viewError` 表示没做出来，原文件仍已交付，按原文件处理。

准确优先、速度其次：图片/表情必须实际打开让当前 AI 看见内容，文件存在或解码成功不代表已经看过含义；动图看 `view.path` 的拼图，`complete=false` 且动作/文字快变或结尾反转处看不清时，再按需从保留动画的原文件补密，不能用首帧代表完整动作，未覆盖的片段如实说明。语音先用 `media-open --voice-wav` 取得 WAV，再按 `chinese-asr` 当前云优先配置取得真实转写，复用同段音频已有有效结果省时，转写疑点仍保留不确定，不能把提示音或静音当成语音转写成功。

helper 新发的语音也可按同一消息精确读回。优先匹配原生服务器 ID；语音记录尚无服务器 ID 时，只补查当前账号中同聊天、本地消息 ID 与时间的唯一记录，不改源库。仍须实际读取媒体验收，发送回执的 `wechatAccepted` 本身不代表已读回。

本机加密表情依次查同账号的 Persist 和月缓存，`media-open`、导出或保全可显式读取。原图核对 MD5 和已知长度。微信转码的 WXGF 按同一 MD5 路径定位，能解码时标为正常图（`standard`），转换后的字节与原图可能不同。这条补充读取路线需要已安装 helper，且所选账号当前登录；它只读校验实际微信核心与前后账号身份，缓存密钥仅留内存，不注入 DLL、不启动原生服务或会话。普通 `context` 仅报告可物化，不读取微信进程；条件不满足就保留真实缺口，原有标准缓存读取和原生 CDN 规则不变。

## `sticker` 私人表情库

默认空库。按账号查看微信收藏面板，选定后才登记。也可登记本机文件、目录或同号聊天表情。不会自动扫聊天、同步收藏、监控目录或发送消息。

```powershell
wechat-direct sticker favorites --account primary --limit 20 --offset 0
wechat-direct sticker add --account primary --from-favorites --limit 10 --offset 0
wechat-direct sticker add --account primary --from-favorites --md5 "<收藏条目的 md5>" --local-only
wechat-direct sticker add --account primary --path "<收藏目录>" --note "平常聊天"
wechat-direct sticker add --account primary --path "<收藏文件.gif>" --tag "收到" --tag "点头"
wechat-direct sticker add --account primary --locator "<同号聊天表情的 locator>" --note "周三群聊里发来的点头"
wechat-direct sticker find --account primary --untagged
wechat-direct sticker find --account primary --query "点头"
wechat-direct sticker open --account primary --id "<items 中的 id>" --output "<任务临时目录>/chosen"
wechat-direct sticker tag --account primary --id "<id>" --tag "收到" --tag "轻松"
wechat-direct sticker tag --account primary --id "<id>" --add-tag "点头" --remove-tag "轻松" --note "适合确认安排"
wechat-direct sticker remove --account primary --id "<id>"
```

- `favorites` 只读本账号本机收藏顺序表，按原顺序返回 `items`、总数 `total` 和下一页 `nextOffset`。`localAvailable` 表示同 MD5 的本机文件存在，`cdnAvailable` 表示有微信原生地址，能否解码或下载以实际打开为准。不会下载或建立索引。
- `add --from-favorites` 登记指定页（默认第一页 20 条），或单独用 `--md5` 选择一张。自带的 `caption` 可搜索。聊天的 `--locator` 可重复。两种来源在登记和打开时先查本机，必要时从同条记录的原生 CDN 补取并核对 MD5 和图片格式。`add`、`open` 加 `--local-only` 禁止联网。多项登记有缺口时查 `gapCount` 和 `gaps`。
- `add` 对目录只读当前层的 GIF、PNG、JPEG 和 WebP 文件。再运行一次可登记新增或替换的文件。聊天来源取同号 `context` 或 `wait-new` 的 `kind=emoji` 定位值，拒绝缩略图。想记住哪天、哪个聊天或谁发来的，把已核实的信息写在该来源的 `--note` 里。
- `.frames.png` 和 `.still.png` 是上文 `media-open` 及 `sticker open` 的预览专用后缀。登记目录时跳过这两类文件并计入 `skippedPreviews`，单独登记会返回 `sticker_preview_not_original`。请选原文件，普通 PNG 可直接登记。
- 聊天表情原位置只剩缩略图时，显式打开会再查同一条消息对应的本机 Persist 和月缓存。若仍只有缩略图，`media-open` 保留可看的缩略图，表情库则尝试这张表情的其他已登记来源。普通消息列表不会为此额外打开缓存。
- 相同字节只算一张，保留多个来源，重复登记会合并标签。目录回执列出前 20 个不同的 `ids` 和前 20 个读取缺口，完整计数看 `distinctItems` 和 `gapCount`。`find` 按标签、备注和文件名查找，空格分词全部匹配。省略 `--query` 可浏览，`--locator` 可从原消息反查。用 `--untagged` 只看没有标签的条目，`sourceKinds` 列出 `favorite`、`locator`、`path` 中实际登记的来源。分页默认 20 条，`--limit` 可设 1–80，沿用原条件把 `nextOffset` 传给 `--offset` 续查。
- `tag --tag` 替换全部标签，不能和增删标签混用。`--add-tag` 与 `--remove-tag` 可同时使用、分别重复。`--note` 更新条目备注，单独用时保留标签，空字符串清空条目备注。只传账号和 ID 的 `tag` 仍清空标签。
- `open` 逐一核对来源与登记时的 SHA-256。文件移动、被替换或聊天缓存消失时，只有其他来源仍匹配才能交付。新输出以后缀匹配实际格式，`quality=standard` 表示微信本机缓存提供的正常图。AI 实际打开 `view.path` 再判断用途和语气，动图按上文 `media-open` 的帧表和完整性说明查看。
- 另有发送授权并核对目标后，才将 `send.account`、`send.path` 交给 [原生 helper 分册](helper-and-realtime.md)。真实 GIF 在文件不超过 1 MiB（1,048,576 字节）且宽、高各不超过 1024 像素时才建议 `send-emoticon`。超限原因见 `sendUnavailable`，单帧改建议 `send-image`，多帧为 `send=null`。其他静态图片用 `send-image`。其他多帧格式仅供查看，`send=null`。不要把预览帧表当原件发出去。`open` 只交付文件，用完清理临时原件和预览。
- 索引随 `accounts.json` 放在同目录，按槽位和来源身份分开，沿用本机 `personal_data_access` 检查。只存本机引用、文件特征、标签和备注，不复制整库。索引和回执含私人信息，仅留本机。`remove` 只移除这张图的索引和全部引用，保留原文件和微信记录。

## `preserve`：保全一个明确的聊天窗口

```powershell
wechat-direct preserve --account primary --contact "<contact-or-group>" --lookback-days 1 --output "<preserve-directory>"
```

该命令生成一个自包含保全目录，复制点名窗口内当前本机能精确打开的媒体。原始语音保留 SILK，可用时派生 WAV；其他媒体保留可读格式及与消息的关系。保全不会自动请求远端表情；无法打开的内容仍保留明确缺口。

## 实况项目结果（离线、按需）

`docs/live.contract.json` 是项目页接入单，`docs/live.snapshot.json` 只保存按需更新的规模、依赖检查和历史实测；内容相同不改文件。初次接入时运行 `wechat-direct live-snapshot --exports "<默认导出根>" --verify --owner-output "<私有配套目录>/runtime/live.owner.json" --companion-doc "<已映射的私有配套文档>" --public-copy docs/live.snapshot.json`；不打开微信、不补拉媒体、不新增计划任务。本人份的完整接入单留在私有配套目录，实时快照在该目录被 Git 忽略的 runtime 内，来源登记只放在 PCConfig。

本人份档案产物使用 `wechat.contacts` 目录别名，`open.path` 为 `contacts` 内以正斜杠分隔的相对路径，指向该档案的 `context.md`；新档案沿用同一目录登记。没有完成记录的旧档案仍不填归档完成时间；核对成功后可列入最近产物，日期采用实际核对时刻并明确标为核对时间。产物仍为 `public:"owner"`，公开静态结果不含联系人路径。

命令在导出根生成可公开的小结果 `live.snapshot.json`，并建立 `live.owner.json` 到私人快照的符号链接；重写时跟随链接，不把私人文件搬回导出根。初始化后，原有 `sync-contact`／`repair-media` 的事务完成出口会更新默认导出根的汇总，回执的 `liveSnapshot` 单独报告结果；未初始化时不启用。显式输出到其他根的档案不计入。说话人覆盖按档案登记的当前版本区分已核对和待下次点名同步重核的份数；未核对就保留的消息数只合计已按当前版本核对的档案，缺计数时省略该合计。外部手改文件后需按需重取，`--verify` 才重新检查完整性；未重查或文件变动的档案不沿用旧的“全过”，也不因此改动档案原件。仅文件完好不代表缺失媒体齐全；缩略图质量缺口不与未保存总数相加。

新真机验收后更新快照 `performance`／`metrics.measurements` 的实际结果和源时刻；现有文字、图片、引用和前轮语音均取自 [原生 helper 分册中的 11-15 验收表](helper-and-realtime.md#实时上下文与-15-秒交付验收)，不把维护时间当实测时间。本机夜间实况刷新重算源码规模，可只读统计主副号在本机微信库中的消息并写出计数文件；不重测设备或重新核对导出档案。按需重取规模时仍传入同一私有配套文档，私有文档只计一次，第三方及生成物不计。没有累计读发使用账本，不从这些档案推算读发次数、在线状态或日常成功率。

## `doctor` 与 `verify-export`

查不到新消息时，先用不带 `--environment-only` 的 `doctor`。`configuration.status=valid` 只说明账号清单格式正确。看 `configuration.filesPresentByAccount` 分清主号（`primary`）和副号（`secondary`）各自的来源配置（`sourceConfig`）与本机状态（`localState`）是否在位。两项都在也不代表能查到消息。这里只核对文件是否存在，不读取文件内容。缺件不说明聊天已丢失。

这两个命令用于安装后的环境/配置检查和导出完整性检查。典型调用为：

```powershell
wechat-direct doctor --config "<path-to-accounts.json>"
wechat-direct verify-export --output "<export-directory>"
```

需要更多选项时先运行 `wechat-direct doctor --help` 或 `wechat-direct verify-export --help`。`doctor` 应用于确认 Windows、Python、配置入口和所需本地依赖；`verify-export` 只读检查联系人档案、朋友圈快照、阅读包和保全包，验证文件哈希、大小、账号绑定及媒体关系。旧阅读包没有总清单时只报告其实际可验证范围，不把较弱的旧格式当成新格式完整验证。它不会重写、补齐或修复任何文件。它们都只报告检查结果，不代替用户决定账号、对象或公开分享范围。

## 输出文件

`sync-contact` 的默认联系人导出目录包含：

- `ai-context.md`：面向 AI 的近期小上下文；
- `context.md`：完整的人类可读档案，查早期内容时只读取命中附近；
- `messages.jsonl`：完整结构记录，供精确检索、去重和增量合并；
- `manifest.json`：范围、完整性和文件哈希；
- `state.json`：增量游标与来源状态；
- `last-run.json`：最近一次运行的回执、缺口和耗时；
- `media/`：能精确绑定并在本机打开的图片、表情、语音、视频和文件，以及可用的派生 WAV。`sync-contact` 不会自动向远端补取整份历史的表情；后来可用的本地媒体可通过 `--full-reconcile` 重新核对。

`sync-moments` 使用相同的 `ai-context.md`、`context.md`、`manifest.json`、`state.json` 和 `last-run.json`，并以 `moments.jsonl` 保存朋友圈结构记录。

`preserve` 目录包含 `messages.json`、`manifest.json` 和按消息关系组织的 `media/`；语音 WAV 从同一 SILK 派生。`media-open` 只创建用户指定的单个媒体文件，并返回来源与输出哈希。
