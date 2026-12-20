# 恢复与结果边界

## 可靠性、恢复与有界交付

`recover-export` 的检查模式只回报当前状态；执行 `complete` 或 `rollback` 后，`phase` 分别为 `completed` 或 `rolled_back`，`observedPhase` 保留操作前阶段，目录存在性字段反映操作后状态。

阅读包或保全包的 `packageCreated=true` 只表示已生成文件；`status=partial` 仍代表消息、引用附件或语音 WAV 有缺口，可能以退出码 0 交付。`delivery` 分列消息、引用、媒体出现次数、可读数、缺失 WAV、缺口类别与 `hasMore`；`verify-export` 通过只证明现有文件和关系可核对，不证明本机源历史完整。

源数据库保持只读。数据库快照与表结构探测共用同一个 WAL 校验器：核对格式、页大小、头部与帧累计校验，只接收连续有效的已提交前缀；明文 SQLite 兼容路径同样合并已提交 WAL。检查失败不会执行源库 checkpoint 或修写。

Windows 上的源数据库与 WAL 读取允许共享读取、写入和删除访问，避免普通只读句柄阻止文件重命名；读取器仍只有读权限。该共享方式不保证 Windows 的每一种覆盖替换操作都可在源文件打开期间成功。快照与表结构探测同时核对文件身份、大小和修改时间，源文件被替换时沿既有有界重试处理，不混用两代文件。该兼容措施不保证微信登录状态，也不是屏蔽客户端检测；不能仅凭读库与掉登录先后发生就断定因果。

### 微信异常退出与重新登录：已确认恢复

2026-10-07，用户确认微信不再莫名退出，问题已解决，要求记录处理方法。本次原始症状主要是窗口仍在、退回扫码页并提示重新登录；不将它与程序崩溃混为一谈。

- **阅读工具兼容修复**：按上文调整数据库与 WAL 的共享读取方式，并补上文件身份校验；实现见提交 [`71eaec3`](https://github.com/wlyaaaaa/WeChatDirect/commit/71eaec394168cbb6666af7b24c33a0d383cfe426)。当时已安装到实际命令入口，224 项模拟测试、安装后的 4 项专项验证和模块一致性检查通过。
- **同时做过的环境调整**：在 RivaTuner（RTSS）中排除微信主程序 `Weixin.exe`，减少无关监控挂钩，保留游戏监控；具体配置与撤回方法由 PCConfig 的 `docs/recovery/runtime_restore_order.md`“RTSS 与微信主程序”维护。

结案依据是用户后续正常使用的确认；恢复前实施了上述两项调整，未做单变量对照，不将其中某一项或“微信检测读库”写成已证实的唯一根因。无需继续排查或追加改动。

### 会话元数据仍在，消息不可读取

`changes` 仍能列出会话、同账号同会话的 `context` 首次取页返回不可重试的 `SessionMessageDatabaseMissingError` 时，当前本机消息分库里没有该会话的消息表。保留原读位和回执，常规更新不计缺口、不反复追查，也不登记为已读。后续有新消息或明确要求查这段历史时，按实际取得的正文和分页说明覆盖范围。

整个账号找不到消息分库会返回 `DirectSchemaError` 和 `reason=message_database_unavailable`，应检查该账号的本地数据库。登录异常、读取失败、分页中断和已有正文漏取仍单独处理。

### 完整重核与定点媒体修复

`--full-reconcile` 会先验证旧档案，再重新生成当前源中存在的消息和媒体；不会用记录自带的旧哈希重新认证被修改的正文。损坏档案保持原样；确认需要重新导出时，使用明确的新空目录，不覆盖旧内容。源中已消失的旧消息仍按既有档案语义保留，不声称已重新证明来源。

只补齐一个已点名档案里的本地附件或 WAV 时使用：

```powershell
wechat-direct repair-media --account primary --contact "<contact-or-group>" --output "<archive-directory>"
wechat-direct repair-media --account primary --contact "<contact-or-group>" --output "<archive-directory>" --message-id "<native-id>" --kind voice
```

它按原消息绑定重新定位旧媒体，不沿用旧的“不可打开”结论，不重扫聊天历史、不访问远端 CDN，不改变已读游标；可复用已验证的 SILK 派生 WAV。回执和清单的 `mediaGapCounts` 区分未请求远端、本机缺失或读取失败，缩略图仍计入不完整。语音解码超时、解释器失效、非法 WAV 均转为可解释缺口；原 SILK 与其他消息继续保留。

文字档案和 `verify-export` 通过只证明现有包完整，不表示附件已全部保存。旧清单也可能尚未用当前程序定位，应先对点名档案运行 `repair-media`。重试后本机仍缺失，只能说明当前无可用副本，不能区分从未下载、已清理或服务器已过期；有原生远端地址但未请求的表情会单独说明，不冒充取不回。

本机只有同消息绑定的视频缩略图时，原件缺口记为 `only_video_thumbnail_local`。摘要注明只见缩略图，完整播放仍需原件；若客户端后来缓存了可播放文件，可用同一条定位重新打开。只有一个没有原生消息定位的日期时，先核账号、消息类型与原生消息编号，再对照失败回执重开。

月缓存的 WXGF 表情按同账号、同消息的原生 MD5 文件名绑定，解密后沿现有转换器读取；结果标 `materializationSource=local_wxgf_cache`、`quality=standard`，其输出哈希属于转换后的文件，不冒充消息声明的原始 GIF/PNG 字节。无法完整转换的多分区缓存保留 `local_wxgf_conversion_unavailable` 缺口，不取首帧代替完整动画。

### 按字节分页与长文本

`context --byte-limit 65536` 可把 stdout JSON 控制在 32–512 KiB 范围内。结果过大时先缩小消息页并保留续查游标；单条长文本使用 `segmentedFields` 明确指出预览长度、总长度、原文哈希和续读入口，不静默删字：

```powershell
wechat-direct message-part --account primary --contact "<same-contact>" --cursor "<segmentedFields.cursor>"
```

按 `offset`、`nextOffset` 接续，直到 `continuation=null`。分段按 Unicode 字符边界切分，整体 SHA-256 可核对；源内容变化时明确拒绝旧分段，不拼接两个版本。阅读包和保全文件保留完整选定消息，字节预算只控制终端传输。极端大元数据无法放入预算时，提示改用明确的新目录 `export-context`，不会把缺页说成全部读完。

### 归档事务与显式恢复

联系人同步、朋友圈快照和定点媒体修复均在独立同级事务目录构建完整新版本，通过离线验证后再发布，最后才输出成功回执。原档案在普通构建失败后保持可用。该做法需要容纳一个暂存副本的磁盘空间；没有常驻服务或新中央数据库。事务期间用文件大小、修改时间和文件系统变更时间判断档案是否被并发改动，不再为此整树读取和哈希；复制、校验、改名或清理时档案文件被其他程序占用，统一返回可重试的 `archive_output_in_use`，关闭占用程序后对同一输出重试即可（若已发布、仅清理受阻，重试会提示先用 `recover-export` 完成清理）。

发布使用两次目录改名，并非跨多个路径的全局原子操作。极端硬中断发生在两次改名之间时，原档案仍保存在该事务目录的 `previous` 中，可检查后恢复：

```powershell
wechat-direct recover-export --output "<exact-archive-directory>"
wechat-direct recover-export --output "<exact-archive-directory>" --action rollback
wechat-direct recover-export --output "<exact-archive-directory>" --action complete
```

默认只检查；`rollback` 撤销未发布的本次构建或恢复原版本，`complete` 只发布已经完成且重新验证通过的暂存版本，或清理已发布事务。正在运行的事务由操作系统锁保护；旧版未知 `.sync.lock`、不匹配目录、未知半成品不会自动删除。已发布新版本不能通过 rollback 偷偷删除，需先验证后用 complete 结束清理。恢复不导入微信、不重新读取账号内容。

### 分能力诊断与临时明文

```powershell
wechat-direct doctor --environment-only
wechat-direct temp-status --root "<task-temp-parent>"
wechat-direct temp-status --root "<task-temp-parent>" --session "<exact-session>" --clean
```

`--environment-only` 不打开本地设置或账号配置；分别报告文本、普通图片、WXGF、语音 WAV、离线验证，以及 ffmpeg/ffprobe 和执行身份。`sourceAccess=not_tested` 不等于真实账号读取通过。SYSTEM 与登录用户的 PATH/解释器配置必须分别判断；不通过更换账号绕过来源权限。

临时目录来自 `WECHAT_DIRECT_TEMP_ROOT`，否则使用调用方的 TEMP/TMP 设置。音频中间文件，以及缓存关闭、缓存条目被占用或刷新失败时的解密快照，进入其下的 `wechat-direct-scratch`，带无正文的可重建标记与操作系统占用锁；正常退出删除。硬中断残留由精确 session 检查和显式清理，不能批量清理其他任务或未识别原件。它是临时明文生命周期管理，不承诺安全擦除或替代磁盘加密。

加密数据库的解密快照默认长期保存在独立的明文快照缓存中（位置与开关见 [使用说明](USAGE.md)），不在上述临时目录里，`temp-status` 不检查也不清理它。每个条目由操作系统锁保护，锁一直持有到该次读取结束，进程退出或崩溃时由系统释放。刷新前先把条目标记为未完成（原地写入并落盘），全部写入并落盘、通过检查后才标记完成；硬中断、断电、校验失败或 `PRAGMA quick_check` 失败都会留下未完成标记或无法解析的元数据，下次读取整库重建，本次读取改走临时目录。源库在三轮有界重试内仍在变化时，照旧报出原有错误。主库未变时的增量刷新只恢复上次 WAL 覆盖过的页并重新叠加当前 WAL；主库签名变化或 WAL 换了一代（说明发生过 checkpoint）时，按每页随加密写入更新的 IV 与认证标签找出改动页。

与每次整库解密相比有两处差别：未改动的主库页不再逐次重做认证校验，磁盘上未动认证区的位损坏不会被增量刷新发现；只有 WAL 变化时不跑 `PRAGMA quick_check`，若叠加结果有结构损坏，会在查询时而不是准备阶段报错。怀疑缓存有问题时直接删除整个缓存目录，下次自动重建。

### 安装与验证

`constraints-verified.txt` 记录已验证的主要依赖组合，便于复现，不禁止未来兼容版本。静态检查规则由 `pyproject.toml` 显式固定为项目既有的 E4/E7/E9/F 正确性检查，不依赖 Ruff 版本的默认规则集合；新工具默认风格要求不自动变成业务验收要求。本机测试使用合成消息、完整加密 SQLite 数据库及加密 WAL、真实 SQLite WAL、人工加密页和故障注入，不携带真实账号、聊天、密钥或导出。每个测试模块先导入 `tests/isolation.py`，统一屏蔽本机 `.wechatdirect.local.json`、真实 `%LOCALAPPDATA%`、TEMP 下的真实明文快照缓存和全部 `WECHAT_DIRECT_*` 环境变量，测试结果不随开发机设置变化。主程序环境中的 `tools/smoke_runtime.py --require-voice --require-wxgf` 可用合成音频与图像验证真实解码链。本机运行环境采用 venv 可编辑安装；源码目录外的 smoke 用于验证入口与编解码依赖。
