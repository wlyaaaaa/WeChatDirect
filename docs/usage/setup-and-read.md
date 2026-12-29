# 配置、明文缓存与只读查询

返回 [使用说明主手册](../USAGE.md) ｜ 归档事务与故障恢复见 [恢复与结果边界](../RECOVERY.md)

本分册涵盖账号配置与导出位置、明文快照缓存，以及跨聊天搜索、上下文阅读、约定时间线、群聊回复预览、称呼表和增量会话发现的完整参数、返回字段与边界说明。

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

读取加密的本地数据库时，解密后的明文库会长期留在本机缓存中；之后只重新解密主库变化的页，并重新叠加当前 WAL，不再每次整库解密。源文件完好时，结果与逐次整库解密逐字节一致；与旧做法的差别见 [恢复与结果边界](../RECOVERY.md)。

- 位置优先级：环境变量 `WECHAT_DIRECT_CACHE_ROOT` > `.wechatdirect.local.json` 中的 `plaintextCacheRoot` > `%TEMP%\WeChatDirect\plain-cache`。其下按账号身份承诺和数据库相对路径分条目存放。
- 关闭：设置环境变量 `WECHAT_DIRECT_CACHE=0`，即回到每次在任务临时目录整库解密的旧做法。
- 删除：没有读取在进行时，可随时整个删除缓存目录，下次读取自动重建（首次重建耗时与旧做法相当）。缓存不归 `temp-status` 管理，`--clean` 不会碰它。
- 同一数据库的缓存正被另一个读取进程使用时，本次读取对所有被占用的库合计最多等待约 2 秒，仍拿不到就对这些库退回旧做法，结果不变。
- 缓存中的明文不另加密、遮盖或定期清理，按与导出文件同等的敏感本机资料对待，不要提交或分享。

## `search` 跨账号、群聊和私聊找消息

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

## `context`：读取一段聊天上下文

只看指定账号和聊天里 @ 我、引用我、提到称呼或话题的消息，见[按次筛选](wait-new-and-watch.md#只提醒和我或指定话题有关的消息)。同一套条件也能用于 `wait-new`。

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

## `commitment-timeline` 追查约定怎么改了

```powershell
wechat-direct commitment-timeline --account auto --contact "<联系人或群>" --keyword "看场地"
wechat-direct commitment-timeline --account primary --contact "<群名>" --chat-type group --since 2026-10-12 --until 2026-10-14 --limit 300
```

只读一个聊天，账号、称呼、`--chat-type`、北京时间起止和日期整天的规则沿用 `context`。默认从截止时间回看 7 天，`--limit` 限制扫描最近多少条原消息（默认 120，范围 1–500），结果按原生顺序从早到晚列出。不操作微信前台、不建索引、不启动服务或下载附件。

- 省略 `--keyword` 时按时间、地点、价格、改期、确认和取消等常见说法找线索。指定后用不区分大小写的原文子串定位。两种查法都会按原生消息 ID 向前和向后串起扫描段内的引用，保留不重复关键词的回复。未引用的改动、确认和取消也会列作后续候选，短答和普通约定线索只在前一条线索后 10 分钟内补入。
- `summary` 是中文摘要。`initial` 是首条线索，`changes` 收录此后各条，`latest` 是最后一条线索。每条保留 `time`、`sender`、`nativeId`、原文和已有的 `quote`。先看 `basis` 区分关键词、常见说法、引用和推测关联，再核对原话。疑问、否定和不同话题可能命中，不能直接把最后一条当成双方定论。
- `linked_media` 保留同消息媒体引用。除直接命中和引用链内的媒体外，前后 10 分钟的语音、图片、文件按时间邻近列出（`basis=nearby`，`relatedTo` 指向最近线索）。已有微信语音转写随 `content` 和 `voiceTranscription` 返回，尚未逐字核听。图片和文件的内容仍要实际查看。
- `gaps` 列出扫描段内的正文、引用、转写、媒体和时间范围缺口。没有命中时首尾均为 `null`，只代表本次扫描结果。`coverage.hasMore=true` 表示窗口内还有更早消息，可调大 `--limit`、缩小时间窗或按 `continuation` 用 `context` 续读。窗口外的引用目标只提示缺口。

## `reply-context` 核对群里要接哪句话

在 `context` 或 `search` 找到一句话，取同一条结果的账号、聊天原生 ID 和 `nativeId.kind=server` 时的 `nativeId.value`。以下编号和文案均为示例。

```powershell
wechat-direct reply-context --account primary --target "123456@chatroom" --server-id 7654321
wechat-direct reply-context --account primary --target "123456@chatroom" --server-id 7654321 --limit 60 --text "周三下午我能到"
```

只读该账号在本机的这一个聊天。私聊同样传聊天原生 ID，文件传输助手用 `--target filehelper`。账号必须明确，聊天不匹配称呼，消息只认服务器编号。缺原话时会报错，不拿同秒、同名、同内容或本地编号相同的消息顶替。

- `anchor` 是选中的原话，`sender` 标明实际发言人。`evidence.atSelf` 表示原生 @ 是否点到本人，缺证据时为 null。`quoteRole` 表示原话直接引用了谁，`self` 表示本人，`unknown` 表示归属不明，null 表示没有引用。`quotedMessages` 从最近的一层开始，按同聊天的原生引用向前追最多 8 层，可以超出附近时间窗。
- `--limit` 默认扫描 30 条，可选 1–80，取原话前后各一天内最接近的本机消息。`messages` 按时间排列，省去已单列的原话和上游引用。`relation=direct_reply` 直接引用原话，`follow_up` 沿本页引用链继续回复，`nearby` 只供看前后文。没有引用时由 AI 结合内容判断。看 `coverage.nearbyHasMore` 和 `gaps` 核对范围和缺口，附件仍需实际打开。
- `mentionPreview` 只给群里原话发送者的 @ 预览，不会 @ 他引用的人。`member` 是成员原生 ID，`memberDisplayName` 是本机可核实的显示名。`text` 保留输入，`suggestedText` 给出带 `@显示名` 和一个 U+2005 空格的正文，已以该称呼开头时保持原样。缺显示名或未传 `--text` 时建议正文为 null。群 @ 助手只写原生成员名单，不会替你补正文。身份不明、本人消息或私聊等不能预览时看 `mentionUnavailable`。当前原生助手不支持发送微信引用气泡，群 @ 接口也未经实群验收。此命令不连接原生助手、不接受 `--send`，即使带 `--text` 也只预览，`sent=false`。

## 称呼表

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

## `changes`：发现本机当前会话的增量候选

```powershell
wechat-direct changes --account both --since "2026-09-01T00:00:00+08:00"
wechat-direct changes --account both --check-login --since "2026-09-01T00:00:00+08:00"
wechat-direct changes --account primary --since "2026-09-01T00:00:00+08:00" --until "2026-09-08T12:00:00+08:00"
```

这个只读命令为后续阅读选择会话，不读取或返回消息正文，也不会复制数据库。`--account` 必须明确为 `primary`、`secondary` 或 `both`；使用 `both` 时，结果的 `accounts.primary` 与 `accounts.secondary` 完全分列，并各自带现有账号身份承诺。

加 `--check-login` 后，每个账号另有 `loginStatus`。用现有账号绑定只读检查，过程不连接原生桥。`logged_in` 表示已登录，`login_required` 表示绑定账号未就绪，`unknown` 表示无法确认。三种状态都可以继续读取本机已有内容。登录成功后旧消息可能还在补入，后续按阅读位置再查一次会话变化。

调用开始时会固定并回显 `discovery.requestedWindow.untilS`。每个账号返回所有当前 `SessionTable` 中 `lastTimestamp >= since` 的候选，以及所有时间未知的会话；不会以条数截断。隐藏群同样保留。读取期间如果一个会话的当前最后时间已经晚于 `untilS`，它仍会以 `timestampState=observed_after_until` 返回，避免因为扫描后新消息而漏掉可能需要按原时间窗阅读的会话。消费方应继续用该固定 `untilS` 对选中的会话读取正文。

`complete=true` 只表示当前 `SessionTable` 的候选发现已完整返回，`completeScope` 会明确这一主语。它不代表所有历史变化都已检测：已从当前表消失的会话、旧消息后来补入或撤回、正文修改和标签历史都不能由这个命令证明；这些限制写在 `discovery.historicalChangeDetection`。会话项只包含账号、稳定 `nativeId`、当前标签、类型、最后时间、隐藏状态和可读的缺口字段。

月度采集按要求的北京时间截止。首次采集早于当天收尾时，从原截止接续至新的固定截止，另存增量阅读包。会话最近时间只说明有活动，群聊 `--self-only` 取回为空且分页结束时，只说明所查范围内没有本人或发送者未定的消息。[单个会话在本机没有消息表](../RECOVERY.md#会话元数据仍在消息不可读取)时保留旧读位，常规更新不计缺口、不追查。整个账号找不到消息分库时按读取故障处理。
