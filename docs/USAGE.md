# WeChatDirect

WeChatDirect 供 AI 在 Windows 电脑上查微信。可以跨主副号的群聊和私聊找原话，读取一段聊天或朋友圈上下文，按需生成本机导出或保全文件。退出登录后仍可查本地留存的消息。命令用 JSON 返回消息、读取范围和缺口。

它面向其他项目交付同一份有序消息和真实可读的媒体：保留发送者、引用关系，以及每次图片、表情包和其他附件出现的位置。媒体含义由消费项目和 AI 在实际读取后理解。HTML 只是可选查看方式，不是 AI 的输入要求或运行依赖。

源数据库和缓存始终只读。普通 `context` 只查本机；显式 `export-context`、`media-open` 或表情库的登记和打开可以按选定消息或收藏自带的原生微信 CDN 地址物化表情，并严格核对原生 MD5、声明大小和图片解码结果。`--local-only` 可禁止这一步。读取入口不会改写 WeChat 数据、自动登录、打开远端主页、点赞、评论或启动后台同步，也不会搜索或拼造媒体地址、补抓全账号历史。可选 `helper` 命令通过独立的原生服务执行显式发送或管理动作，见下文。

处理大群中的本人参与时，`context --self-only`在原生发送者归属层筛选，再解码本人消息；归属未确定的消息仍返回，不能当作没有本人发言。分页、固定时间窗口与引用目标保持，`selectionScope`明确其只覆盖本人及待定发送者。需要对方前后回应时，用普通`context --around <时间>`补读；该筛选不声称已读全群或全部必要语境，也不检测已消失历史或所有旧消息修订。

本项目与 Tencent 或 WeChat 没有关联。只应读取本人设备上、本人有权访问的数据；不要用它绕过账号、设备或他人的访问边界。

## 先了解边界

- 主 CLI 只支持 Windows，要求 Python 3.14 或更高版本。
- 账号按配置槽位严格隔离。每次读取都绑定一个账号的本地身份；身份不匹配时直接失败，不会把另一个账号的数据当作答案。
- 聊天和朋友圈范围以当前设备可见的本地数据为准，不等于远端全历史。不可解析的正文、不可打开的媒体、缺少索引或源库在读取期间发生变化时，会作为明确缺口返回。
- 朋友圈读取的是当前本机缓存；缓存中没有目标时，工具会报告未命中，并要求在同一账号中由用户先完成必要的本机操作后再重试。
- 图片通过消息原生 MD5 与 `hardlink.db` 精确定位，使用现有保护配置中的媒体密钥解开 V1/V2 DAT；可读原件优先，缩略图会明确标记。表情保留原 PNG/GIF 等格式及每次出现的位置；本机封装无法读取时，显式物化可尝试同条消息已记录的原生 CDN，原生 MD5/大小不符就保留缺口。
- `VoiceInfo` 语音仍按同消息精确取出，按需派生 WAV；通话状态不是可转写的语音文件。视频、文件仅在消息 MD5 能通过本机原生索引定位到实际文件时交付；本机缺失、封装不可解或来源不一致时不猜内容。
- `WXGF` 图像封装先用进程内的 PyAV（依赖 `av`）解码：静态图不启动外部程序，比启动 `ffmpeg`/`ffprobe` 快得多（本机两者各 227 MB，每启动一次 2.5–4 秒）；动图仍用 PATH 中的 `ffmpeg` 转 GIF，PyAV 缺失或解码失败时退回 `ffprobe` + `ffmpeg`。仅在分区和帧数可证明时转成 PNG 或保留动作的 GIF。复杂多分区/透明度关系未能证明时明确保留缺口，不把第一帧冒充完整动图。

## 安装

在 PowerShell 中使用主 CLI 的 Python 3.14 环境：

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -c constraints-verified.txt -e .
```

可编辑安装让 `wechat-direct` 直接使用仓库源码，修复源码后无需重装；本地设置也从源码目录发现，无需在 `site-packages` 维护链接。移动项目或换机后重建虚拟环境，再执行上述安装命令。

开发依赖（包含未固定版本的 `ruff`）可安装为：

```powershell
python -m pip install -e ".[dev]"
```

安装会带上主 CLI 需要的 `cryptography`、验证图片和帧信息的 `Pillow`，以及 Windows Python 读取 `Asia/Shanghai` 时区所需的 `tzdata`。安装完成后可使用 console script，或直接运行脚本：

```powershell
wechat-direct --help
py -3.14 wechat_cli.py --help
```

语音解码是独立的 Python 路径。默认调用 `py -3.11`，并需要在该环境安装 `pilk`：

```powershell
py -3.11 -m pip install pilk
```

如需指定其他 Python 3.11 解释器，可设置 `WECHAT_DIRECT_VOICE_PYTHON` 为该解释器的完整路径。主 CLI 仍使用 Python 3.14 或更高版本；`media-open --voice-wav`、阅读包、联系人档案、定点媒体修复和保全中的语音派生 WAV 会使用语音解释器。

## 配置与导出位置

配置文件的优先级从高到低为：

1. 命令行显式 `--config`。
2. 环境变量 `WECHAT_DIRECT_CONFIG`。
3. CLI 脚本同目录、被 Git 忽略的 `.wechatdirect.local.json` 中的 `config`。
4. `%LOCALAPPDATA%\WeChatDirect\accounts.json`。

导出根的优先级从高到低为：命令的显式 `--output`（该命令支持时） > `WECHAT_DIRECT_EXPORT_ROOT` > `.wechatdirect.local.json` 中的 `export_root` > `%LOCALAPPDATA%\WeChatDirect\exports`。

`.wechatdirect.local.json` 允许 `config`、`export_root`，以及可选的 `aliases`（称呼表路径）、`plaintextCacheRoot`（见下文明文快照缓存）、`helper_config`（原生 helper 本机配置）和 `personal_data_access`（本机访问检查模块的绝对路径）。可复制 `local-settings.example.json` 后填入本机值。该文件只应留在本机，不要提交或分享。

`accounts.example.json` 只展示结构和占位符。真实配置至少填写一个槽位；键名只允许 `primary`、`secondary`，两者均可配置。`auto` 和 `changes --account both` 只检查已配置槽位，显式点名缺失槽位返回 `wechat_account_not_configured`，不会转到另一账号。每个已配置槽位须填写：

- `config_path`：加密账号配置载体的位置；
- `local_state_path`：该账号的本地状态位置；
- `expected_source_identity_sha256`：来源身份承诺；
- `expected_moments_author_sha256`：朋友圈作者身份承诺。

示例中的路径和 `sha256:<...>` 都不是可用值，必须替换为自己的实际值。配置不保存微信密钥明文；仍应使用仅当前 Windows 用户可读的 ACL，并把本地配置、数据库路径、身份承诺、消息和媒体视为敏感资料。不要把真实配置、导出目录或终端回执发布到公开仓库。

`config_path` 指向已有的本地来源配置 JSON，而不是 `accounts.json`。它至少含 `dbPath`（账号目录或其父目录）、`decryptKey`（64 位十六进制数据库主密钥）和 `myWxid`（原生账号 ID）；可选的 `wxidConfigs.<myWxid>.imageAesKey/imageXorKey` 用于图片。上述字符串可为明文或 `safe:` 加 base64 封装；封装内容为 `v10`、12 字节 nonce 和 AES-GCM 密文。`local_state_path` 指向同一来源配置使用的 Chromium 风格 `Local State` JSON，其 `os_crypt.encrypted_key` 是 base64 编码、以 `DPAPI` 开头的受 Windows 当前用户保护的密钥。两份载体必须属于同一账号与 Windows 用户。WeChatDirect 读取已有载体，不生成数据库密钥或这些载体；项目没有核实可公开指定的生成程序及版本，因此不要用昵称、其他账号文件或任意导出工具的相似字段替代。

已有这两份载体时，可在原本有权读取它们的 Windows 用户下计算配置承诺；命令只输出两个 SHA-256 值，不输出原生 ID 或密钥：

```powershell
wechat-direct identity-commitments --config-path "<source-config.json>" --local-state-path "<Local State>"
```

把输出的 `expected_source_identity_sha256` 和 `expected_moments_author_sha256` 分别填入该槽位。前者是 UTF-8 编码 `myWxid` 的 SHA-256；后者先严格去掉原生 ID 末尾的 `_` 加四位十六进制存储后缀（若存在），再取 UTF-8 SHA-256。运行时仍会独立校验来源身份，不会因能计算承诺就自动信任或改写配置。

图片解码按当前来源身份从同一配置载体的 `wxidConfigs` 读取 `imageAesKey`、`imageXorKey`，缺少账号专属项时才使用身份一致的当前顶层项；沿用原有 DPAPI/safe 解封流程，仅在进程内使用。不会从昵称或配置目录名猜账号，不要求重新粘贴已保存的密钥，也不把密钥写入阅读包、终端或 Git。媒体字段缺失不影响普通文字读取。

### 明文快照缓存

读取加密的本地数据库时，解密后的明文库会长期留在本机缓存中；之后只重新解密主库变化的页，并重新叠加当前 WAL，不再每次整库解密。源文件完好时，结果与逐次整库解密逐字节一致；与旧做法的差别见 [恢复与结果边界](RECOVERY.md)。

- 位置优先级：环境变量 `WECHAT_DIRECT_CACHE_ROOT` > `.wechatdirect.local.json` 中的 `plaintextCacheRoot` > `%TEMP%\WeChatDirect\plain-cache`。其下按账号身份承诺和数据库相对路径分条目存放。
- 关闭：设置环境变量 `WECHAT_DIRECT_CACHE=0`，即回到每次在任务临时目录整库解密的旧做法。
- 删除：没有读取在进行时，可随时整个删除缓存目录，下次读取自动重建（首次重建耗时与旧做法相当）。缓存不归 `temp-status` 管理，`--clean` 不会碰它。
- 同一数据库的缓存正被另一个读取进程使用时，本次读取对所有被占用的库合计最多等待约 2 秒，仍拿不到就对这些库退回旧做法，结果不变。
- 缓存中的明文不另加密、遮盖或定期清理，按与导出文件同等的敏感本机资料对待，不要提交或分享。

## 命令

下面的 `primary`、`secondary` 是示例配置中的隔离槽位名，不代表真实账号；`<contact>`、`<group>`、`<locator>` 和 `<output>` 都必须替换为当前结果中的值。除 `--help` 的帮助文本外，正常完成和可由 Python 捕获的命令/参数失败会在 stdout 输出一份 JSON 回执或结果；进程被强制终止时不能保证回执。

### `search` 跨账号、群聊和私聊找消息

忘记在哪儿说过时，先找可能的聊天，再回到原话。以下使用虚构的例会安排。

```powershell
wechat-direct search --account both --since 2026-06-01 --until 2026-06-30 --keyword "例会 周三" --keyword "开会 星期三" --by-chat
wechat-direct search --account primary --chat-type private --keyword "会议" --self-only
wechat-direct context --account <命中的账号> --contact "<命中的 contact>" --around "<命中的 time>" --return-limit 15
```

- 默认查已配置的主副号（`both`），可限定 `primary` 或 `secondary`。两个账号来源不同时并行读取，合并排序后再分页。默认一起查群聊和私聊，含隐藏会话。限定类型用 `--chat-type group` 或 `--chat-type private`。公众号会话不在其中。`--self-only` 保留本人和归属待定的消息。
- 默认从查询截止时间向前查 7 天。`--since` 和 `--until` 含两端，未写时区按北京时间，截止只写日期时含当天，最晚查到调用时。按次读本机当前会话表中最近活动不早于起点或活动时间不明的聊天，分批读完时间窗。不会建立常驻索引、发消息或下载附件。搜索在数据库与写入日志均能核实时复用明文快照查表，仍逐条解码压缩正文、XML 和微信已有的语音转写。命中、重复编号或筛选本人时才进一步核对发送者等信息。
- 同一个 `--keyword` 内用空格隔开的词须在同一条消息出现，顺序不限。重复给出 `--keyword` 表示任一组命中即可。忽略英文大小写、兼容全半角，同一条只计一次。只记得大意时由 AI 拆词、换说法。分散在几条里的话可先搜一个特征词，再读前后文。
- 默认从新到旧返回 20 条，`--limit` 可选 1–80。`--by-chat` 每个聊天列最新一条和该聊天的命中数 `chatMatches`。总数见 `totalMatches` 和 `matchingChats`。同名聊天、同一群在两个号的记录分开。继续读时沿用原条件和返回的 `since`、`until`，把 `nextOffset` 传给 `--offset`，为 null 时读完。每次重新查询，期间补入或撤回的旧消息会影响排序。
- `hits` 含账号、聊天、发送者、北京时间、消息定位和原文片段。用同一项的 `account`、`contact`、`time` 交给 `context`，核对 `nativeId`。有服务器编号时可直接用 `reply-context` 追引用，把 `contact` 传给 `--target`，把 `nativeId.value` 传给 `--server-id`。查约定后续变化还可使用 `commitment-timeline`。
- 只匹配可读文字，包括微信已缓存的语音转写，转写未经逐字核听。图片文字、未转写的语音和附件内部不参与检索。按账号查看 `loginStatus`、候选聊天的最近活动时间 `latestSessionTime`、本机缺消息表的会话数 `noLocalHistory`、无文字条数 `withoutText`、正文解析缺口 `unreadableContent` 和读取失败 `failedChats`。部分失败保留其余结果。未命中仅说明所查本机可读文字里没找到，不能推断手机、已移除的会话或未同步记录也没有。

### `context`：读取一段聊天上下文

只看指定账号和聊天里 @ 我、引用我、提到称呼或话题的消息，见[按次筛选](#只提醒和我或指定话题有关的消息)。同一套条件也能用于 `wait-new`。

```powershell
wechat-direct context --account primary --contact "<contact-or-group>" --lookback-days 7
wechat-direct context --account auto --contact "<contact-or-group>" --contains "<keyword>"
```

这是有界读取，不会先做全账号同步。`auto` 合并已配置账号的匹配，无法唯一定位时会停止并返回候选；称呼表有下节所述的默认私聊规则。结果包含消息、发送者方向、可影响含义的媒体关系和缺口。

`messages[]` 每条消息的 `time` 是固定 `+08:00` 的 ISO 北京时间（缺少原生时间时为 `null`），原始 Unix 秒 `createTime` 保留；`time` 仅供展示，不参与消息或清单哈希，也不写入 `sync-contact` 存档。

已知要找群时加 `--chat-type group`，只找私聊则加 `--chat-type private`（包含文件传输助手，不含公众号）。`context`、`export-context` 和 `preserve` 先查称呼表，再依次尝试完整名称或原生 ID、忽略空白和标点符号后的相等名称、不少于两字的部分名称、群成员称呼；每一层会合并所选账号的命中，有有效命中便停止。`sync-contact` 也接受称呼表和 `--chat-type`，之后只用完整名称或原生 ID、宽松相等名称两层，已有档案仍核对原绑定。

非精确选中的 `contact.resolution` 会说明 `matchKind` 和原查询，按成员选群时还有 `matchedMembers`。重名会返回 `status=needs_choice` 和按最近时间排序的 `candidates`，最多列 20 个，更多时看 `candidateTotal`；群成员候选的 `memberCount` 是该群当前可见成员数。没找到时，`suggestions` 最多提供 5 个相似名称供重新选择，`similarity` 越接近 1 越相似，工具不会自动替你选。

AI 读取结果时还应检查这些字段：

- `coverage.hasMore` 和 `continuation`：有下一批可读内容时，把返回的 `account`、`contact` 和 `cursor` 用于下一次 `context` 调用。游标固定账号身份、联系人、时间窗和搜索条件；不要自行构造或修改游标。扫描上限和返回上限可以调整。
- `search.status`：关键词只匹配本次解码得到的消息文字。`not_found_in_page` 表示这一页未命中，通常同时返回 `status=partial` 和续查信息；只有读尽当前查询范围才能报告 `not_found_in_requested_window`。续查末页的 `not_found_in_remaining_window` 只描述剩余范围。`indeterminate_content_gaps` 表示存在无法解析的正文，不能据此断言从未说过。
- `coverage.returnedAllScanned`：本次展示的上下文是否包含所有扫描消息。关键词命中会返回其附近的小窗口，不能把该窗口当作完整历史；`continuation.purpose` 区分继续找匹配上下文和普通翻页。
- `coverage.snapshotScope`：每次调用读取独立的本地快照。续查固定查询时间上界，不承诺不同调用之间本地历史永远不变。

```powershell
wechat-direct context --account primary --contact "<contact-or-group>" --cursor "<continuation.cursor>"
wechat-direct context --account primary --contact "<contact-or-group>" --around "2026-08-01T12:00:00+08:00"
```

`--around` 在允许的时间窗中优先读取离目标时间最近的消息，再按时间顺序返回。未指定起止时间时，窗口默认围绕目标时间前后各 `--lookback-days` 天，截止时间不晚于本次读取时间。显式时间窗不包含目标时间时返回参数错误。`--since`、`--until` 和 `--around` 接受 ISO 日期/时间；未写时区时按 `Asia/Shanghai` 解释。

`context` 包含起止两端。`--since 2026-10-14 --until 2026-10-14` 覆盖北京时间当天 00:00:00 至 23:59:59。明确写到时间就按该时刻截止，`--around` 只写日期仍以当天零点为中心。导出或保全时请写明截止时刻。

`context` 同时传 `--around` 和 `--contains` 时，按离目标时刻由近到远扫描，最多查 `--scan-limit` 条。每次返回第一处命中所在的一页，最多 `--return-limit` 条，按时间顺序显示。若有后续页，沿用返回的游标继续读。

### `commitment-timeline` 追查约定怎么改了

```powershell
wechat-direct commitment-timeline --account auto --contact "<联系人或群>" --keyword "看场地"
wechat-direct commitment-timeline --account primary --contact "<群名>" --chat-type group --since 2026-10-12 --until 2026-10-14 --limit 300
```

只读一个聊天，账号、称呼、`--chat-type`、北京时间起止和日期整天的规则沿用 `context`。默认从截止时间回看 7 天，`--limit` 限制扫描最近多少条原消息（默认 120，范围 1–500），结果按原生顺序从早到晚列出。不操作微信前台、不建索引、不启动服务或下载附件。

- 省略 `--keyword` 时按时间、地点、价格、改期、确认和取消等常见说法找线索。指定后用不区分大小写的原文子串定位。两种查法都会按原生消息 ID 向前和向后串起扫描段内的引用，保留不重复关键词的回复。未引用的改动、确认和取消也会列作后续候选，短答和普通约定线索只在前一条线索后 10 分钟内补入。
- `summary` 是中文摘要。`initial` 是首条线索，`changes` 收录此后各条，`latest` 是最后一条线索。每条保留 `time`、`sender`、`nativeId`、原文和已有的 `quote`。先看 `basis` 区分关键词、常见说法、引用和推测关联，再核对原话。疑问、否定和不同话题可能命中，不能直接把最后一条当成双方定论。
- `linked_media` 保留同消息媒体引用。除直接命中和引用链内的媒体外，前后 10 分钟的语音、图片、文件按时间邻近列出（`basis=nearby`，`relatedTo` 指向最近线索）。已有微信语音转写随 `content` 和 `voiceTranscription` 返回，尚未逐字核听。图片和文件的内容仍要实际查看。
- `gaps` 列出扫描段内的正文、引用、转写、媒体和时间范围缺口。没有命中时首尾均为 `null`，只代表本次扫描结果。`coverage.hasMore=true` 表示窗口内还有更早消息，可调大 `--limit`、缩小时间窗或按 `continuation` 用 `context` 续读。窗口外的引用目标只提示缺口。

### `reply-context` 核对群里要接哪句话

在 `context` 或 `search` 找到一句话，取同一条结果的账号、聊天原生 ID 和 `nativeId.kind=server` 时的 `nativeId.value`。以下编号和文案均为示例。

```powershell
wechat-direct reply-context --account primary --target "123456@chatroom" --server-id 7654321
wechat-direct reply-context --account primary --target "123456@chatroom" --server-id 7654321 --limit 60 --text "周三下午我能到"
```

只读该账号在本机的这一个聊天。私聊同样传聊天原生 ID，文件传输助手用 `--target filehelper`。账号必须明确，聊天不匹配称呼，消息只认服务器编号。缺原话时会报错，不拿同秒、同名、同内容或本地编号相同的消息顶替。

- `anchor` 是选中的原话，`sender` 标明实际发言人。`evidence.atSelf` 表示原生 @ 是否点到本人，缺证据时为 null。`quoteRole` 表示原话直接引用了谁，`self` 表示本人，`unknown` 表示归属不明，null 表示没有引用。`quotedMessages` 从最近的一层开始，按同聊天的原生引用向前追最多 8 层，可以超出附近时间窗。
- `--limit` 默认扫描 30 条，可选 1–80，取原话前后各一天内最接近的本机消息。`messages` 按时间排列，省去已单列的原话和上游引用。`relation=direct_reply` 直接引用原话，`follow_up` 沿本页引用链继续回复，`nearby` 只供看前后文。没有引用时由 AI 结合内容判断。看 `coverage.nearbyHasMore` 和 `gaps` 核对范围和缺口，附件仍需实际打开。
- `mentionPreview` 只给群里原话发送者的 @ 预览，不会 @ 他引用的人。`member` 是成员原生 ID，`memberDisplayName` 是本机可核实的显示名。`text` 保留输入，`suggestedText` 给出带 `@显示名` 和一个 U+2005 空格的正文，已以该称呼开头时保持原样。缺显示名或未传 `--text` 时建议正文为 null。群 @ 助手只写原生成员名单，不会替你补正文。身份不明、本人消息或私聊等不能预览时看 `mentionUnavailable`。当前原生助手不支持发送微信引用气泡，群 @ 接口也未经实群验收。此命令不连接原生助手、不接受 `--send`，即使带 `--text` 也只预览，`sent=false`。

### 称呼表

微信备注、昵称或群名里找不到本人常用的称呼时，AI 先跟本人确认对应的私聊或群，再用 `alias add` 记下来；以后直接用这个称呼。登记时的 `--contact` 可以填完整名称或原生 ID，仍有歧义时会返回 `needs_choice`，找不到时返回 `contact_not_found`，由 AI 用确认后的原生 ID 重试。登记目标时不会用旧称呼去解析新称呼。

```powershell
wechat-direct alias add --name "<称呼>" --contact "<private-native-id>" --account primary --chat-type private
wechat-direct alias add --name "<称呼>" --contact "<group-native-id>" --account primary --chat-type group
wechat-direct context --contact "<称呼>"
wechat-direct context --contact "<称呼>" --chat-type group
```

同一个称呼可以对应一个人的私聊和多个群。没加 `--chat-type` 时，若有效命中中恰好有一个私聊，就默认选私聊；要找群时加 `--chat-type group`，多个群仍会返回候选。可用 `--account auto|primary|secondary` 限定账号，`auto` 只查已配置账号；称呼比较会忽略空白和标点符号。称呼表是匹配的第一层，优先于微信里的同名标签；`context`、`export-context`、`preserve`、`sync-contact` 都支持，朋友圈作者也可用该账号登记的私聊称呼。

称呼表保存在 `.wechatdirect.local.json` 的可选 `aliases` 路径指定的 UTF-8 JSON 文件中；没有这个键时，使用当前生效的 `accounts.json` 所在目录下的 `aliases.json`。表内的称呼、账号和原生 ID 都是私人资料，文件只留在本机，不要提交到公开仓库。重复登记同一宽松称呼、账号和原生 ID 会更新显示名与登记时间，不会新增重复条目。

`alias list` 会为每条登记附上当前显示名 `current` 和是否失效的 `stale`。已登记的原生 ID 不在该账号当前会话列表里时，该条称呼失效，不会被选中；解析结果的 `staleAliases` 会列出称呼、账号和登记时显示名，并继续尝试后面的匹配层。失效登记仍保留，确认不用后可以删除：

```powershell
wechat-direct alias list --name "<称呼>" --account auto
wechat-direct alias remove --name "<称呼>" --account primary --native-id "<native-id>"
```

`list` 可省略 `--name` 以列出所选账号的全部登记；`remove` 必须给 `--name`，省略 `--native-id` 会删除该称呼在所选账号中的全部登记，一条都没匹配到会明确报错。这几个命令只读联系人和会话库，不读取消息分库。文件损坏时会报错并保留原文件。

### `changes`：发现本机当前会话的增量候选

```powershell
wechat-direct changes --account both --since "2026-09-01T00:00:00+08:00"
wechat-direct changes --account both --check-login --since "2026-09-01T00:00:00+08:00"
wechat-direct changes --account primary --since "2026-09-01T00:00:00+08:00" --until "2026-09-08T12:00:00+08:00"
```

这个只读命令为后续阅读选择会话，不读取或返回消息正文，也不会复制数据库。`--account` 必须明确为 `primary`、`secondary` 或 `both`；使用 `both` 时，结果的 `accounts.primary` 与 `accounts.secondary` 完全分列，并各自带现有账号身份承诺。

加 `--check-login` 后，每个账号另有 `loginStatus`。用现有账号绑定只读检查，过程不连接原生桥。`logged_in` 表示已登录，`login_required` 表示绑定账号未就绪，`unknown` 表示无法确认。三种状态都可以继续读取本机已有内容。登录成功后旧消息可能还在补入，后续按阅读位置再查一次会话变化。

调用开始时会固定并回显 `discovery.requestedWindow.untilS`。每个账号返回所有当前 `SessionTable` 中 `lastTimestamp >= since` 的候选，以及所有时间未知的会话；不会以条数截断。隐藏群同样保留。读取期间如果一个会话的当前最后时间已经晚于 `untilS`，它仍会以 `timestampState=observed_after_until` 返回，避免因为扫描后新消息而漏掉可能需要按原时间窗阅读的会话。消费方应继续用该固定 `untilS` 对选中的会话读取正文。

`complete=true` 只表示当前 `SessionTable` 的候选发现已完整返回，`completeScope` 会明确这一主语。它不代表所有历史变化都已检测：已从当前表消失的会话、旧消息后来补入或撤回、正文修改和标签历史都不能由这个命令证明；这些限制写在 `discovery.historicalChangeDetection`。会话项只包含账号、稳定 `nativeId`、当前标签、类型、最后时间、隐藏状态和可读的缺口字段。

月度采集按要求的北京时间截止。首次采集早于当天收尾时，从原截止接续至新的固定截止，另存增量阅读包。会话最近时间只说明有活动，群聊 `--self-only` 取回为空且分页结束时，只说明所查范围内没有本人或发送者未定的消息。[单个会话在本机没有消息表](RECOVERY.md#会话元数据仍在消息不可读取)时保留旧读位，常规更新不计缺口、不追查。整个账号找不到消息分库时按读取故障处理。

### `export-context`：给 AI 和其他项目的阅读包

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

### `sync-contact`：一个对象的首次导出与完成态增量刷新

```powershell
wechat-direct sync-contact --account primary --contact "<contact-or-group>"
wechat-direct sync-contact --account primary --contact "<contact-or-group>" --full-reconcile
```

第一次只在全新空目录中为点名对象建立本机可见档案。已有匹配 `manifest.json` 和 `state.json` 的完成态档案时，重复同一命令才会使用来源指纹、游标和有界重叠窗口增量刷新；需要重新核对全部本地历史时，可再次显式使用 `--full-reconcile`。来源未变时仍核验已有档案、媒体和并发变化，但跳过整树复制、暂存副本验证和目录改名；有变化时先在同级事务目录完成构建和校验，再发布。正常失败保留原档案；硬中断使用下文 `recover-export` 检查和恢复。它不是逐消息断点续跑，也不是全账号同步或常驻任务。

未指定 `--output` 时，默认目录为 `exports/contacts/<解析后的账号>/contact-<原生 ID 的 SHA-256 前 16 位>`，同一个联系人换微信名称或登记称呼仍用同一目录。默认目录不存在时，先查该账号目录及旧版 `auto` 目录下完成态档案的 `manifest.json`，沿用清单账号相同且 `contact.nativeId` 相同的目录；多个匹配时选 `messageCount` 最大的，并在结果中返回 `existingArchiveReused: true`；没有匹配才新建。显式 `--output` 的行为不变，沿用档案仍执行原有账号、身份绑定和完整性校验。

说话人编号只在消息所在分片的 `Name2Id` 中解释；本人原生用户名按该账号既有用户名承诺匹配，不从账号目录后缀、昵称或其他数据库推断。主副账号、私聊和群聊共用此规则，消息 `serverId` 与 `nativeId.value` 始终以字符串返回，避免长整数精度丢失。

旧版档案在下次运行同一对象的 `sync-contact` 时，先校验原档案，再自动重核该对象当前本机可见的全部历史，回执模式为 `sender_identity_reconcile`；完成后恢复普通增量。源中已不存在的旧消息保留正文和原归属证据，但现行说话人显示“身份未重核”，数量见 `senderIdentityUnrecheckedRetainedCount`。升级不会主动扫描或修改其他聊天档案。

### `moments`：读取当前本机朋友圈缓存

```powershell
wechat-direct moments --account primary --self --lookback-days 30 --limit 20
wechat-direct moments --account primary --contact "<contact>" --lookback-days 30 --limit 20
```

必须显式指定账号，可读取该账号自己的缓存或按一个精确联系人筛选。它不会访问远端主页；当前缓存没有目标时会返回可行动的缺口。

`targetCacheStatus=target_cached_outside_requested_window` 表示该人的内容已缓存，但本次日期范围内没有命中；`targetCachedWindow` 给出已缓存内容的时间范围。这种情况不会要求重新打开资料页。只有确认目标不在当前缓存中时，才返回 `target_not_in_current_local_cache` 及相应操作提示。

### `sync-moments`：导出当前缓存快照

```powershell
wechat-direct sync-moments --account primary --self
wechat-direct sync-moments --account primary --contact "<contact>"
```

该命令建立或刷新当前设备可见的朋友圈缓存快照，不承诺远端全历史。只有完成态快照才能安全重复刷新；账号、对象和输出范围始终保持隔离。

### `media-open`：打开一条精确绑定的媒体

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

目标输出必须不存在，包括发布前被另一进程创建的情况。图片会交付标准可读格式，表情保留静态或动画；语音普通调用保留 SILK，`--voice-wav` 使用上文的 Python 3.11 + `pilk` 派生 WAV。stdout 回执给出实际类型、质量、来源、字节数和 SHA-256。

图片和表情的文件后缀跟实际内容走：`--output emo` 或 `--output emo.jpg` 而内容是 GIF 时，实际写成 `emo.gif`，以回执的 `output` 为准。回执的 `view.path` 是该打开的那一个文件，不用自己抽帧、改后缀：

- 静态 PNG/JPEG/WebP：就是原文件。单帧 GIF 或每帧都一样的“动图”：同目录的 `<名字>.still.png`，`animated=false`。
- 真动图：同目录的 `<名字>.frames.png`，一张拼图，不同的帧按时间排好并标出帧号和秒数，透明背景铺白。`distinctFrames` 是不同的帧数，`framesShown` 是拼进去的帧数（最多 25，首尾都在），`complete=false` 表示有帧没拼进去。
- `view=null` 和 `viewError` 表示没做出来，原文件仍已交付，按原文件处理。

准确优先、速度其次：图片/表情必须实际打开让当前 AI 看见内容，文件存在或解码成功不代表已经看过含义；动图看 `view.path` 的拼图，`complete=false` 且动作/文字快变或结尾反转处看不清时，再按需从保留动画的原文件补密，不能用首帧代表完整动作，未覆盖的片段如实说明。语音先用 `media-open --voice-wav` 取得 WAV，再按 `chinese-asr` 当前云优先配置取得真实转写，复用同段音频已有有效结果省时，转写疑点仍保留不确定，不能把提示音或静音当成语音转写成功。

helper 新发的语音也可按同一消息精确读回。优先匹配原生服务器 ID；语音记录尚无服务器 ID 时，只补查当前账号中同聊天、本地消息 ID 与时间的唯一记录，不改源库。仍须实际读取媒体验收，发送回执的 `wechatAccepted` 本身不代表已读回。

本机加密表情依次查同账号的 Persist 和月缓存，`media-open`、导出或保全可显式读取。原图核对 MD5 和已知长度。微信转码的 WXGF 按同一 MD5 路径定位，能解码时标为正常图（`standard`），转换后的字节与原图可能不同。这条补充读取路线需要已安装 helper，且所选账号当前登录；它只读校验实际微信核心与前后账号身份，缓存密钥仅留内存，不注入 DLL、不启动原生服务或会话。普通 `context` 仅报告可物化，不读取微信进程；条件不满足就保留真实缺口，原有标准缓存读取和原生 CDN 规则不变。

### `sticker` 私人表情库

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
- 另有发送授权并核对目标后，才将 `send.account`、`send.path` 交给下文的 `helper`。真实 GIF 在文件不超过 1 MiB（1,048,576 字节）且宽、高各不超过 1024 像素时才建议 `send-emoticon`。超限原因见 `sendUnavailable`，单帧改建议 `send-image`，多帧为 `send=null`。其他静态图片用 `send-image`。其他多帧格式仅供查看，`send=null`。不要把预览帧表当原件发出去。`open` 只交付文件，用完清理临时原件和预览。
- 索引随 `accounts.json` 放在同目录，按槽位和来源身份分开，沿用本机 `personal_data_access` 检查。只存本机引用、文件特征、标签和备注，不复制整库。索引和回执含私人信息，仅留本机。`remove` 只移除这张图的索引和全部引用，保留原文件和微信记录。

### `preserve`：保全一个明确的聊天窗口

```powershell
wechat-direct preserve --account primary --contact "<contact-or-group>" --lookback-days 1 --output "<preserve-directory>"
```

该命令生成一个自包含保全目录，复制点名窗口内当前本机能精确打开的媒体。原始语音保留 SILK，可用时派生 WAV；其他媒体保留可读格式及与消息的关系。保全不会自动请求远端表情；无法打开的内容仍保留明确缺口。

### 实况项目结果（离线、按需）

`docs/live.contract.json` 是项目页接入单，`docs/live.snapshot.json` 只保存按需更新的规模、依赖检查和历史实测；内容相同不改文件。初次接入时运行 `wechat-direct live-snapshot --exports "<默认导出根>" --verify --owner-output "<私有配套目录>/runtime/live.owner.json" --companion-doc "<已映射的私有配套文档>" --public-copy docs/live.snapshot.json`；不打开微信、不补拉媒体、不新增计划任务。本人份的完整接入单留在私有配套目录，实时快照在该目录被 Git 忽略的 runtime 内，来源登记只放在 PCConfig。

本人份档案产物使用 `wechat.contacts` 目录别名，`open.path` 为 `contacts` 内以正斜杠分隔的相对路径，指向该档案的 `context.md`；新档案沿用同一目录登记。没有完成记录的旧档案仍不填归档完成时间；核对成功后可列入最近产物，日期采用实际核对时刻并明确标为核对时间。产物仍为 `public:"owner"`，公开静态结果不含联系人路径。

命令在导出根生成可公开的小结果 `live.snapshot.json`，并建立 `live.owner.json` 到私人快照的符号链接；重写时跟随链接，不把私人文件搬回导出根。初始化后，原有 `sync-contact`／`repair-media` 的事务完成出口会更新默认导出根的汇总，回执的 `liveSnapshot` 单独报告结果；未初始化时不启用。显式输出到其他根的档案不计入。说话人覆盖按档案登记的当前版本区分已核对和待下次点名同步重核的份数；未核对就保留的消息数只合计已按当前版本核对的档案，缺计数时省略该合计。外部手改文件后需按需重取，`--verify` 才重新检查完整性；未重查或文件变动的档案不沿用旧的“全过”，也不因此改动档案原件。仅文件完好不代表缺失媒体齐全；缩略图质量缺口不与未保存总数相加。

新真机验收后更新快照 `performance`／`metrics.measurements` 的实际结果和源时刻；现有文字、图片、引用和前轮语音均取自本节后面的 11-15 表，不把维护时间当实测时间。本机夜间实况刷新重算源码规模，可只读统计主副号在本机微信库中的消息并写出计数文件；不重测设备或重新核对导出档案。按需重取规模时仍传入同一私有配套文档，私有文档只计一次，第三方及生成物不计。没有累计读发使用账本，不从这些档案推算读发次数、在线状态或日常成功率。

### `doctor` 与 `verify-export`

查不到新消息时，先用不带 `--environment-only` 的 `doctor`。`configuration.status=valid` 只说明账号清单格式正确。看 `configuration.filesPresentByAccount` 分清主号（`primary`）和副号（`secondary`）各自的来源配置（`sourceConfig`）与本机状态（`localState`）是否在位。两项都在也不代表能查到消息。这里只核对文件是否存在，不读取文件内容。缺件不说明聊天已丢失。

这两个命令用于安装后的环境/配置检查和导出完整性检查。典型调用为：

```powershell
wechat-direct doctor --config "<path-to-accounts.json>"
wechat-direct verify-export --output "<export-directory>"
```

需要更多选项时先运行 `wechat-direct doctor --help` 或 `wechat-direct verify-export --help`。`doctor` 应用于确认 Windows、Python、配置入口和所需本地依赖；`verify-export` 只读检查联系人档案、朋友圈快照、阅读包和保全包，验证文件哈希、大小、账号绑定及媒体关系。旧阅读包没有总清单时只报告其实际可验证范围，不把较弱的旧格式当成新格式完整验证。它不会重写、补齐或修复任何文件。它们都只报告检查结果，不代替用户决定账号、对象或公开分享范围。

### `helper`：原生按次动作与任务内会话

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

动作必须明确 `--account primary|secondary`，不支持 `auto`；继承原有 `--config` 配置解析。先核来源身份，再将原生登录 ID 的 SHA-256 与该槽位 `expected_moments_author_sha256` 核对；不会与含存储后缀的来源承诺混比。每次动作前再次读原生登录身份，退出或切号立即阻止后续动作。

```powershell
wechat-direct helper send-text --account secondary --target filehelper --text "明确要求发送的文字"
wechat-direct helper send-image --account secondary --target filehelper --path "<absolute-image-path>"
wechat-direct helper send-file --account secondary --target filehelper --path "<absolute-file-path>"
wechat-direct helper send-emoticon --account secondary --target filehelper --path "<absolute-gif-path>"
wechat-direct helper send-voice --account secondary --target filehelper --path "<absolute-silk-path>"
```

发送目标用显式原生 `--target`，或 `--contact` 精确名称/已登记称呼；后者复用原有解析，但拒绝宽松/部分匹配，不猜接收者。查群可加 `--chat-type group`。文本支持 `--text-file` UTF-8 文件，原生单条上限为 1023 UTF-8 字节，中文通常每字 3 字节；空文本、NUL 或超限返回结构化错误，不截断、不自动分段重发。AI 需要分段时自行按字节边界组织，并逐条解释结果。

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

若已登记称呼失效，`--contact` 不会沿同名联系人继续发送，而在启动原生服务前返回 `helper_stale_alias_requires_resolution`；应先核对并显式指定 `--target`，或修复称呼后再执行。正常精确名称、仍有效的称呼及显式 `--target` 保持可用，不自动修改或删除称呼。

图片与动态 GIF 表情分别对应 `send-image` 和 `send-emoticon`。文件、语音沿用上游 `prepare_file`/`prepare_voice` 的上下文快照和清理，不直接绕过媒体生命周期。语音支持 Tencent SILK；单声道 16-bit PCM WAV 要求上游可选编码器 `pysilk`（发行包 `silk-python`），缺少时明确报错，可先用已有的 Python 3.11/pilk 路线转为 SILK。现有阅读端语音解码配置不会自动变成 helper 的 WAV 编码器。

其他已接入动作是 `send-at-text --target <群ID> --text <文字> --member <成员ID>`（可重复 member，1–8 人）、`group-members --target <群ID>`、`invite-group-members --target <群ID> --member <成员ID>` 和 `create-group --member <成员ID>`（至少两人）。群成员仅是已加载缓存快照，缺失返回 `members=null`，不冒充空群；群艾特、邀请、建群只完成接口接线，未做真实群操作验收。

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

好友申请仅来自当前活连接，不补历史、不自动同意。申请票据只留上游内存，不写 JSON 回执、日志或普通配置；用公开 `request_id` 在同一会话显式 `accept-friend`。当前目录已标记 accepted 的申请再次提交时返回 `outcome=previously_accepted`、`nativeInvoked=false`；`wechatAccepted=null` 表示本次没有新的原生完成回执，之前通过的证据来自当前活连接目录，会话仍可继续。close、EOF 或连接结束会清空申请窗口；退出后不能靠旧 ID 恢复票据。按次 CLI 的 `friend-requests`/`accept-friend` 在读取配置或加载原生模块前直接返回 `helper_live_session_required`；应通过 session 内的同名 JSON 动作完成，不能跨进程复用申请 ID。

普通动作执行后在 finally 中 stop；会话 close/EOF 也清理并卸载桥接，EOF 额外输出最终 close 清理回执。会话启动、输入循环或卸载失败时进程退出码非零；可恢复的单条请求失败仍以逐条 JSON 回执为准，不累计为整个连接失败，正常 EOF/close 且卸载成功可退出 0。没有全局 daemon（常驻服务）、HTTP 端口、命令队列或任务结束后保留的服务。当前 `.13` 的主动加好友、完整联系人扫描及 helper 朋友圈读/发/互动明确返回不可用；原有数据库 `moments`/`sync-moments` 保持可用。

回执中 `invocationCompleted` 表示适配调用是否返回，`wechatAccepted` 只在上游原生完成回执明确成功时为 true，`actualReadback=not_checked` 表示还没有从微信数据库或客户端验收实际结果。超时、异常或回执丢失返回 `status=unknown`、`retryable=false`，会话阻止继续发送，应先精确读回目标再决定后续；不自动重试。`cleanup` 单独报告卸载结果，发送已受理但清理失败为 partial，不能当作全成功。失败时上游可能留下其 `.runtime/native_requests` 报告或桥接，应按上游清理流程核实，不能强杀后直接重发。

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

### 只提醒和我或指定话题有关的消息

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

## 故障与恢复边界

- 完成态档案可以再次运行同一命令做增量刷新，或显式使用 `--full-reconcile` 重核当前本机可见历史。`sync-contact` 在普通增量、完整重核与 `noChange` 返回前都会重新核对 manifest 自身哈希、manifest/state 绑定，以及 `context.md`、`ai-context.md`、`messages.jsonl`、已声明导出媒体与派生 WAV 的哈希、大小或记录数；任一不一致都会精确失败并保留原文件，不会静默覆盖未知内容。
- 新版本运行中断时，未发布构建保留在精确同级 `<output>.wechat-transaction` 目录。旧版本留下、没有事务元数据的半成品仍以 `sync_output_not_initialized` 失败；不能借新恢复命令自动接管未知旧内容。
- 遗留 `.sync.lock` 会以 `sync_already_running_or_stale_lock` 失败。工具无法仅凭锁文件证明原进程已结束，因此不会自动删除它。
- `verify-export` 是只读验证，不会修复归档；本项目也不提供 restore/import（恢复/导入）回微信的能力。
- 命令执行失败时，JSON 保留稳定的 `error`，并提供 `retryable` 与 `nextAction`。`retryable` 只说明原命令是否适合重试，不代表可以扩大账号、聊天或写入范围；已有 `.incomplete` 输出会保留，调用者可检查原文件或选择新的明确输出位置。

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

## 许可证

本项目使用 MIT License，见 [LICENSE](../LICENSE)。

归档事务、定点修复与诊断细节见 [恢复与结果边界](RECOVERY.md)。
