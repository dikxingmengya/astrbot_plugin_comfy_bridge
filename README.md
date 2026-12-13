# Comfy Bridge 生图插件

当前版本：`v0.4.17`。

在 AstrBot 进程内启动一个独立的 aiohttp TLS 服务，把 QQ 的 `/文生图` 请求交给
本机 Windows 桌面工作器（[`comfy-bridge-desktop`](https://github.com/dikxingmengya/comfy-bridge-desktop)）。
工作器主动连接本服务，复用
本机 ComfyUI 执行工作流并回传 PNG/JPEG；插件把结果发回原会话。工作器还可通过
心跳上报当前采样节点进度，供 `/生图列表` 显示「采样 nn%」。

`allow_offline_queue` 默认 `false`：没有 claim/心跳活跃窗口内的在线桌面工作器时，
`/文生图` 与 `/生图` 直接回复「未受理：桌面工作器离线。请启动并连接桌面端后重试。」，
不会创建任务、计数、受理消息或结果投递。开启后保持旧行为：桌面端离线时也可以先
排队，等启动并连接后由工作器领取；在线但繁忙时仍可正常排队。

`/生图` 是 `/文生图` 的兼容别名，两者默认都是 **V4 + 快速+修手 + 系统质量词**。
`/生图菜单`（别名 `/文生图菜单`）在 QQ 官方适配器上发送极简 Markdown + 按钮
菜单（标题 + 一句补提示词说明 + 用法索引入口）；发送失败时自动降级为同样简短、
可直接复制的纯文本。

参数不再占用菜单正文：`/生图用法`（别名 `/文生图用法`）裸命令或 `?` 列出全部
用户指令索引，`/生图用法 ? 文生图`、`/生图用法 文生图`、`/生图用法 /文生图`
返回单条指令详情；文生图详情直接复用 `GENERATE_PARAM_HELP`。`/生图参数`（别名
`/文生图参数`）保持原有行为，单独返回默认档位、英文长参数/短开关、模型档位、
正负词写法和短/长示例。

已知生成参数错误只回复具体错处（未知/非法参数、缺值、缺提示词、过长、列表非法
页码等），不再附整段参数表。QQ 官方富卡正文也只放错处，同一行附两个
`enter=true` 按钮：「查看用法」发送 `/生图用法 ? 指令名`，「菜单」发送
`/生图菜单`；纯文本回退（非 QQ 或富消息失败）才在错处后追加一条可手动复制的
用法命令。`/生图用法` 自身遇到未知目标时同样只回该错处和这两个按钮（查看用法
指向 `/生图用法 ? 生图用法`），纯文本回退保留可复制入口。服务未就绪、队列/权限
等无关错误保持原文案。

QQ 官方提交成功后的「已受理」不再走普通文本：同一条 Markdown + **任务列表 /
状态** 2 个快捷按钮。配置 `public_result_base_url` 时它们是打开只读状态网页的
URL 按钮（见下节）；未配置或旧调用方仍是指令按钮（点击即发送）。正文按发送前
尽量新的任务快照统一为：

```text
已受理任务 99a16896，图片正在排队，可点击「任务列表」或「状态」按钮查看生成情况。
已受理任务 99a16896，图片正在生成，可点击「任务列表」或「状态」按钮查看生成情况。
```

QQ Markdown、纯文本兜底和 aiocqhttp 使用同一句话，不再展示模型、档位或系统词，
也不再提供「菜单」按钮。富消息失败时退回同样的纯文本，且无论哪种成功路径都只发
一次受理；最终图片仍用原事件的 `message_id` 做被动回复。列表在首个真实采样事件
到来前明确显示「等待采样」，不会按耗时估算百分比。

### 受理状态网页（v0.4.10）

配置 `public_result_base_url` 后，QQ 官方私聊/群聊的「已受理」仍是一条 Markdown
（正文与纯文本兜底不变），但同一行的「任务列表」「状态」两个按钮从“点击发送
`/生图列表`、`/生图状态`”改为打开同一枚只读网页授权下的两个视图：

- **私聊**：只显示当前发送者本人在同一适配器账号下的任务列表、本人任务汇总和
  服务聚合状态；不能查看其他账号、其他用户或跨会话任务。
- **群聊**：两个按钮共用**同一枚只绑定本次受理任务 ID** 的授权；页面明确显示
  「当前任务」，只展示这一条任务和服务聚合状态，不展示该用户其它任务或他人
  任务。链接是用户明确允许的群内可共享任务入口，同群拿到链接的人可以看到这
  一条任务的进度和结果；不要转发到群外。
- **直接发送** `/生图列表`、`/生图状态` 仍回复原有文本，行为完全不变。手动
  `/文生图`/`/生图` 的受理消息提供上述按钮。对话生图由 Agent 自行回复。
- 未配置 `public_result_base_url`、非 QQ 官方适配器、没有 QQ 被动回复目标、
  频道/未知会话或链接构造失败时，保留原有的指令按钮或纯文本回退；不会为了
  网页而阻断受理或生成。

授权与安全：

- 授权码是 43 字符的高熵随机不透明串，只放在 URL **fragment**（`#t=...`），
  不是查询串；页面脚本读取后立即用 `history.replaceState` 从地址栏移除，并
  存入 `sessionStorage` 以便刷新。服务端从不从 URL 接收 token。
- 私聊授权绑定 `owner_scope`（平台 + 适配器实例 ID）与 sender；群聊授权只绑定
  单条任务 ID（记录里同样保留受理时的 owner/sender）。浏览器不能通过 query、
  body 或自定义 owner/scope 参数扩大范围。
- 网页 API 使用**独立的 bearer**（`Authorization: Bearer <网页授权>`），不是
  工作器共享 token。网页 token 不能访问 `/v1/status`、worker/claim、结果上传或
  其它工作器 API；工作器 token 也不能访问网页 API。现有 worker/API 鉴权规则
  没有任何放宽。
- 授权只存在内存中，默认 **30 分钟**有效，最多 512 枚；过期/最旧条目自动回收。
  插件重载或服务停止后旧授权立即失效。结果预览还受队列 `result_ttl_seconds`
  约束，可能早于 30 分钟失效。
- 网页 JSON 只投影短任务 ID、状态、全局排队名次、真实采样百分比、生成耗时和
  有限的图片提示；**不输出**提示词/负面词、OpenID 或用户标识、worker ID、
  文件路径、错误原文或完整私人提示词。完整任务 ID 仅作为服务端查询引用出现在
  JSON 中，不是网页凭据；界面只显示 8 位短 ID。
- 结果预览走同源二进制 API（`fetch` + `blob`，CSP 允许 `img-src 'self' blob:`），
  不提供公开下载、外链或原图路径。每次请求都重新鉴权，并复用队列
  `resolve_download` 与 `result_for_link` 的审核通过门禁；待审、驳回、未完成、
  过期或越权任务返回通用不可用，不返回任何图片字节。
- 页面为浅色精简响应式布局，两个视图（任务列表 / 服务状态），支持页签键盘
  （←/→/Home/End）、空状态与读屏提示；约 5 秒轮询，页面隐藏时暂停，授权过期
  或服务端返回 401 后停止刷新；网络错误保留上次内容并显示重试提示。
- 静态资源使用相对 URL（`./static/app.css`、`./static/app.js`），可随反代前缀
  一起工作；所有 UI 响应 `Cache-Control: no-store`，CSP 为 `default-src 'none'`
  加同源脚本/样式和 `blob:` 图片，无外部资源、无内联脚本、无可信度不足的
  `innerHTML`。

网页只注册以下有限路由（均只接受 GET/HEAD）：

| 路由 | 鉴权 | 说明 |
| :-- | :-- | :-- |
| `/v1/ui/` | 无（仅静态壳） | 页面骨架，不含任何任务数据 |
| `/v1/ui/static/app.css` | 无（仅静态资源） | 样式 |
| `/v1/ui/static/app.js` | 无（仅静态资源） | 原生 JS，读取 fragment 后认证 |
| `/v1/ui/api/view` | 网页 bearer | 当前授权范围的任务/状态 JSON |
| `/v1/ui/api/result/{task_id}` | 网页 bearer | 同源鉴权预览缩略图；严格校验授权任务范围 |

未配置公网前缀时这些路由返回 404，且不会签发任何网页授权。

配置 `public_result_base_url` 后，QQ 官方成功任务优先只发一条被动 Markdown：
完成文案 + 带 QQ 尺寸语法的预览，同一行附「菜单」「原图下载」两个按钮。预览
不再依赖公网 URL：插件用发起事件的同一账号 `event.bot.api._http` 调用 QQ 原生
Markdown 图片素材接口，把现有 512px 缩略图上传为 `qqbot-media://image/v1/`
引用，真实手机端不再出现破图。私聊和群聊的「原图下载」按钮都是 5 分钟签名
HTTPS 直链（`action.type=0`），点击只跳转下载、不自动发送指令。素材上传不可用时只有通过平台
`force_verify_image_resource` 校验的外链才会作为回退；仍失败、富消息不可用、
链接配置缺失或非 QQ 适配器时发送原有的「文字 + 原图」，启用公开链接时再附
手动 `/生图下载 <完整编号>`；失败/超时文案保持旧行为。

可通过 `qq_official_accounts` 为多个官方 Websocket 适配器（例如 `QQBot` /
`DeepSeek`）分别配置启用状态与 OpenID 白名单，任务按适配器 ID + sender 隔离。
可选 `enable_ai_image_tool` 开启内置 Skill + `comfy_bridge_generate_image`
LLM 工具；它只接受白名单用户当前消息中的明确直接生图请求，并复用同一队列与
异步投递。

### 成功卡片与原图下载

启用 `public_result_base_url`（必须 HTTPS，例如
`https://bot.example.com/comfy-bridge`）后，QQ 官方 C2C/群聊的完成结果优先一次
被动 Markdown（沿用原事件 `message_id`，`msg_seq` 撞号自动换号重试）：

```text
生图完成（任务 99a16896）
![预览 #512px #256px](qqbot-media://image/v1/<素材token>)
```

卡片图片走 QQ 原生素材接口，不再把反代预览 URL 直接塞进 Markdown：

1. `POST /v2/media-images/prepare`：提交 `file_name` / `file_size` /
   `content_type` / `md5` / `sha1`，使用发起账号自己的 `event.bot.api._http`；
2. 只向平台返回的腾讯 COS 预签名 HTTPS 地址 PUT 缩略图：要求 443 端口、
   `*.cos.*.myqcloud.com` 主机、无重定向、不携带 QQ token/Cookie、总时限
   20 秒；绝不使用用户提供的 URL；
3. `POST /v2/media-images/complete`：`md5` 使用 PUT 响应 ETag 去掉引号后的值；
4. 校验返回引用以 `qqbot-media://image/v1/` 开头，再按实际缩略图尺寸写入
   Markdown；
5. 发送后（成功、失败或取消）按本次 `image_id` 调用
   `DELETE /v2/media-images/{image_id}/delete`。平台文档确认删除不影响已经
   发送消息的转存副本；只删本次素材，不碰账号里的其它图片。

结果卡片通过 `event.bot.api._http.request(Route(...), json=payload)` 直发，
以便携带顶层 `force_verify_image_resource=true`：平台转存图片失败时直接返回
发送失败，而不是先返回成功、手机端再破图。直发仍保留 `msg_seq` 撞号换号重试。
素材接口不可用时，只有带同一强制校验的外链卡片才会作为回退；仍然失败则回退
原有的「文字 + 原图」消息（启用公开链接时附手动下载命令），不会为了发卡片而
故意发破图。

同一行两个按钮：「菜单」发送 `/生图菜单`；「原图下载」统一是 5 分钟签名
HTTPS 直链（`action.type=0`，私聊/群聊都可直接下载），不会自动发送
`/生图下载` 指令。没有 URL 或旧调用方仍使用 `/生图下载 <完整任务ID>` 授权
指令按钮作为兜底。成功时不再另发图片或文字；预览最长边 512px、按原图宽高比缩放，并重新编码去除
原图元数据，原图下载仍逐字节返回原文件。富消息发不出去、未配置公开链接、当前
不是 QQ 官方或缩略图缺 Pillow/解码失败时，退回原有的「文字 + 原图」消息，
不会出现只有“生图完成”而没有图片的情况。

`/生图下载 <任务ID>` 只处理当前白名单用户的本人任务：

- 任务 ID 可填 `/生图列表` 里的 8 位短 ID 或完整 32 位编号；短 ID 命中多个本人
  任务时明确提示改用完整编号。
- 只在本人已完成、仍在 `result_ttl_seconds` 保留期内且原始文件存在的记录里查找；
  别人的任务、未知任务和过期记录统一回「任务不存在、已过期或无权访问」，不暴露
  是否存在，也不能借短 ID 枚举他人记录。
- 返回 5 分钟有效的 HTTPS 下载链接；QQ 官方可用时发一条 Markdown +
  **真实 URL 跳转键盘按钮**（`action.type=0`，`data` 即签名 HTTPS 地址）——
  私聊和群聊的 `/生图下载` 回复都带这个按钮；富消息/按钮发送失败时仍退回纯
  文本 URL。HTTP 响应带 `Content-Disposition: attachment`，返回原始 PNG/JPEG
  字节，不缩放、不重编码。
- 预览链接 10 分钟、下载链接 5 分钟；两者签名绑定用途和任务编号，不能互换。
  链接由进程内随机密钥签名，插件重载/重启后旧链接自然失效。
- 链接是**短时 bearer 凭证**：任何拿到链接的人在有效期内都能下载原图。私聊
  和群聊的完成卡片都把 5 分钟直链放进「原图下载」按钮；同一张卡片在群里可见
  的成员都能点击下载，5 分钟后过期。手动在群里发 `/生图下载` 后，该回复里的
  跳转按钮和 URL 也对能看到消息的群成员可用。卡片按钮只跳转，不会自动发送
  指令；请不要把链接转发到不可信会话。
- 签名入口先严格校验 43 位 base64url ASCII 与 ASCII 十进制 `exp`，Unicode/超长
  签名统一 403，不会因 `hmac.compare_digest` 的 TypeError 变成 500。
- 预览从全新像素图重编码并清空 `Image.info`，不继承原图 EXIF/ICC/PNG 文本；
  原图下载仍逐字节返回原文件。公开读取/预览解码共用一个小并发闸门，单次读取
  以 `max_upload_bytes` 为上限；HEAD/GET 行为保持一致。

目标 Python 3.12。AstrBot 已自带 `aiohttp`；本插件显式声明 `aiohttp` 与可选缩略图
依赖 `Pillow`（缺包时自动退回原图投递）。

## 支持的平台

| 适配器 | `get_sender_id()` 的含义 | 白名单填写 |
| :-- | :-- | :-- |
| `aiocqhttp`（OneBot v11） | QQ 号 | 例如 `10001` |
| `qq_official`（QQ 官方 API） | `sender.user_id`：C2C/群聊为 **OpenID**；频道为频道用户 ID | 默认填 `qq_whitelist`；多账号按 `qq_official_accounts` 分别填，见下节 |

两种平台可以同时启用、混填白名单；插件用 `event.get_sender_id()` 精确匹配，空白名单
表示功能禁用（不会放行所有人）。QQ 官方适配器的最终图片发送走原始 `event.send()`，
使用收到消息的 `message_id` 做被动回复，避免主动推送权限和“最近一条消息”错绑。

### QQ 官方多账号独立白名单

同时接入多个 QQ 官方 Websocket 适配器时，在 WebUI 的
`qq_official_accounts`（“QQ 官方生图账号”模板列表）按适配器实例 ID 分别配置：

| 字段 | 说明 |
| :-- | :-- |
| `platform_id` | 适配器实例 ID，例如 `QQBot`、`DeepSeek`；不是平台类型 `qq_official` |
| `enable` | 是否允许该账号使用生图 |
| `user_openids` | 该账号自己的用户 OpenID 白名单，每行一个，也支持逗号/空格 |

- **留空 = 兼容旧配置**：不添加任何账号条目时，QQ 官方继续使用 `qq_whitelist`。
- **一旦添加条目**：QQ 官方只允许 `platform_id` 明确匹配、`enable=true` 且
  OpenID 白名单非空的账号；不会回退到 `qq_whitelist`。空 platform_id、重复
  platform_id、禁用条目和空白名单条目都会安全拒绝。插件日志只说明条目序号和
  原因，**不回显任何 OpenID**。
- `aiocqhttp` 始终使用原来的 `qq_whitelist`，不受该模板列表影响。
- 各账号的 OpenID 用 AstrBot 内置 `/sid` 在当前账号会话里获取（UID 即
  `get_sender_id()`）；本插件不新增身份命令。不要复制/复用其它账号的 OpenID。
- 任务所有权按 `适配器 platform_id + sender` 隔离：同一 sender 在 `QQBot` 与
  `DeepSeek` 下的 `/生图列表`、`/生图状态` 计数、`/生图下载` 互不可见；提交、
  下载都校验同账号。全局队列仍共享并有同一个总上限，单用户并发限制按“账号 +
  用户”分别计算。结果仍发回原事件对应的 `event.bot/api`；worker 收到的
  `requester.id` 仍是原始 sender ID，不会加账号前缀，claim 协议不变。

### AI 生图工具与 Skill

插件内置 `skills/comfy-bridge-image/SKILL.md`（frontmatter `name` /
`description`）并注册 `comfy_bridge_generate_image` LLM 工具。默认
`enable_ai_image_tool=false`，确认白名单和意图策略后再在 WebUI 打开：

- 使用支持工具调用的聊天模型。若人格限制可用技能和工具，请启用 `comfy-bridge-image` 和 `comfy_bridge_generate_image`。
- Agent 根据上下文选择技能，例如「给刚才的故事配张图」。技能指导模型保留主体、数量、动作和位置关系，把中文或长句整理成英文标签（动漫）或简短摄影描述（写实）。仅讨论画法时应直接回答。若希望继续按旧版的固定请求句式校验，可开启 `strict_ai_intent`。
- 工具返回任务编号和入队状态，由 Agent 自然回复。完成后插件把图片异步投递到原会话。账号授权、同消息去重、队列上限和图片审核同样适用。
- **提示词必须是英文**：动漫/写实底模只认英文标签，中文留在提示词里会被当成噪声，画出的图与描述无关。工具入队前会先用当前会话模型把中文或长句整理成英文；整理不可用（未配置模型、超时、格式错）时**拒绝入队**并返回「提示词必须是英文标签」，让 Agent 自己改写成英文后重新调用，不会把中文直接交给工作器。英文提示词原样提交，来源标记为「原文 / 已整理」，可在 `/生图状态 详情` 核对实际提交内容。
- 手动 `/文生图` 默认用当前会话的聊天模型整理中文或较长的句式描述，保留模型、档位和正负词分隔。短英文标签直接提交。整理服务不可用、回复格式错误或超长时沿用原文。要逐字提交提示词，在插件设置中关闭 `prepare_command_prompt`。

### 提示词详情、画面文字和续画

在同一个机器人账号的私聊发送 `/生图状态 详情` 查看自己的最近任务，也可附上 8 位或完整任务编号。详情显示提示词来自原文、聊天模型整理、整理失败回退，或 Agent。搭配桌面端 0.2.3，任务完成后还会显示实际种子及含系统词的完整正负提示词。公开状态页和群聊不显示这些详情。

需要招牌或题字时可发送 `/生图 --visible-text 咖啡馆的招牌写着 MOON`。Agent 会按用户意图设置相同选项。此选项只移除系统负面词中的独立 `text` 标签。模型能否准确拼字取决于检查点。

启用 AI 生图后，若人格限制工具，请同时允许 `comfy_bridge_get_edit_source`。对 Agent 说「把刚才那张图里的蓝伞改成红色」即可按相同种子、模型和档位重绘。仅可使用本用户在当前会话、保留期内已完成且通过所需审核的任务。旧工作器没有上报实际种子的历史图无法续画。文字选项及固定种子任务需使用新版桌面端领取。

### 图片审核（默认关闭）

`enable_image_review` 默认 `false`。开启后，AstrBot 管理员（只认可信事件上的
`event.is_admin()`，与 QQ 白名单、模型输出、提示词自称都无关）继续免审；其他
白名单用户的任务在**入队时**就记录 `needs_review`，命令与 AI 工具共用同一个
`_enqueue_generation`，避免 worker 完成到审核状态之间的 TOCTOU。

#### 混合模式与仅软件审核

`desktop_review_only`（默认 `false`）控制是否保留 QQ 审核入口：

| 配置 | 行为 |
| :-- | :-- |
| 总开关 `false` | 不产生审核义务，桌面审核 API 返回 404，QQ 审核命令保持关闭。 |
| 混合模式（总开关 `true` + `desktop_review_only=false`） | 原有 QQ 审核卡、`/生图待审`、`/生图审核` 全部保留，桌面端「审核」页同时可用。没有 `desktop_review_key` 的旧部署保持升级兼容，只走 QQ；独立桌面密钥或有效 QQ 目标任一方可用即可受理任务。 |
| 仅软件审核（总开关 `true` + `desktop_review_only=true`） | 不要求 QQ 收件箱，QQ 审核卡/收件箱消息全部关闭；包括管理员和已知审核人在内，QQ 的 `/生图待审`、`/生图审核` 都只回复“请在桌面端处理”。原生成会话仍收到“正在审核”、通过后的图片或驳回文本，`/生图领取` 仍可用。独立审核密钥缺失/无效时非管理员任务 fail closed；管理员按现有逻辑免审。 |

独立审核密钥 `desktop_review_key` 至少 24 字符，建议用
`python -c "import secrets;print(secrets.token_urlsafe(32))"` 生成。它只用于
桌面审核 API，**不能**与工作器 `bearer_token` 相同；即使误配相同，该值也不会
成为审核凭证（桌面审核 API 停用；仅软件审核模式整体 fail closed）。插件日志
与桌面端配置读取只报告“是否已设置”，不回显完整密钥。

#### QQ 审核目标

审核私聊目标必须显式配置为 AstrBot 内置 `/sid` 返回的完整私聊 UMO：

- `image_review_umo`：主审核目标；
- `image_review_inbox_umo`：可选统一收件箱，非空时覆盖主目标，适合两个生成
  账号（例如 `QQBot` / `DeepSeek`）共用一个 DeepSeek 审核私聊；
- UMO 首段是适配器实例 ID，不一定是平台类型，因此也可能是 `QQBot` /
  `DeepSeek`；只接受 `FriendMessage` 私聊，群聊/频道 UMO 会 fail closed。
- 配置为空或非法时，非管理员新任务直接拒绝，不创建任务；管理员免审不受影响。

生成完成后的投递顺序：

1. 原会话只收到一次文字「图片已生成，正在审核」；这里没有图片、附件、预览
   URL、原图 URL。
2. 再尝试通过审核人的私聊 UMO 推送一张 QQ 原生 Markdown 素材卡：同一张图片 +
   「✅ 通过 / 🚫 驳回」两个按钮，不使用公网预览链接。卡片使用
   `context.platform_manager.platform_insts` 中 `meta().id` 精确匹配审核人 UMO
   且 `meta().name == qq_official` 的平台实例自己的 `client.api`，不会借用原
   生成事件的 bot 发往另一个账号。没有真实被动 `msg_id` 时合法尝试 C2C 私聊
   主动消息（带 `force_verify_image_resource`）；主动卡失败才退回已有的照片 +
   命令通知。
   - **按钮颜色**：`通过` 用 `render_data.style=4`（蓝底白字），`驳回` 用
     `style=3`（白底红字），让危险操作一眼可分；QQ 键盘只有 `0/1/3/4` 四种
     样式，红色是 `3`。
   - **卡片正文**在标题下多两行：`生成人：昵称（QQ 号 <id>）` 与
     `会话：群聊 <群名>（群号 <id>）` 或 `会话：私聊`。QQ 官方适配器的 sender
     id 是 OpenID，因此那里显示 `OpenID` / `群 OpenID`；aiocqhttp 才是真正的
     QQ 号。群名只在事件本身带 `group_name` 时显示，不为每条任务额外调平台
     API。两行都会做 Markdown 转义，昵称/群名超长会被截断。
3. 审核通过前，原会话、`/生图下载`、`/生图领取`、公开预览/下载路由全部拿不到
   图片；待审任务在 `/生图列表` 显示「审核中」。原会话「正在审核」通知尝试
   （成功或失败）完成前，审核人的拉取/决定命令统一提示“正在通知原会话，请稍后
   再试”，避免原会话还没收到审核提示就被抢先出图；通知结束即放开，不会卡住
   任务 timeout。
4. 审核通过后按入队时保存的原平台/原 UMO/原事件路径投递；QQ 官方仍优先复用
   原被动回复，失败再回退原会话主动发送。自动发送失败时结果保留到
   `result_ttl_seconds`，原用户可在**相同 UMO** 发送 `/生图领取 <任务ID>` 补领。
5. 驳回会立即删除结果文件，并给原会话发一条文字通知；通知发送失败也不影响
   列表显示「已驳回」。驳回/待审图片不会进入公开读取。

审核人拉取采用逐项方式：`/生图待审` 只列出已就绪的短 ID 和用法，**不**对列表
里未展示照片的任务提供通过/驳回按钮；发送 `/生图待审 <短ID或完整ID>` 才用审核
人自己的真实私聊事件被动发送该任务的素材图 + 两个按钮。主动审核卡失败时同样
退回该真实事件的「原生图片 + 命令」路径，不依赖会移除缓存 `msg_id` 的主动
`Context.send_message` 来拉图。

审核指令（仅软件审核模式下前两条对包括管理员在内的所有 QQ 用户关闭）：

| 指令 | 说明 |
| :-- | :-- |
| `/生图待审 [短ID或完整ID]` | 只允许配置的审核私聊 UMO 使用；裸命令列出已就绪任务（每条附生成人昵称 + QQ 号/OpenID + 群名/群号），带 ID 时用真实私聊事件发送该任务的照片和「✅ 通过 / 🚫 驳回」按钮。 |
| `/生图审核 <完整ID或唯一短ID> approve\|reject` | 只允许配置的审核私聊 UMO 使用；同一任务并发/重复决定只有第一次生效。 |
| `/生图领取 <完整ID或唯一短ID>` | 审核通过且自动发送失败后，由原用户在同一会话补领；未经通过不能领取。 |

自动投递与 `/生图领取` 共用队列内的 `delivery_state`（`sending` / `delivered` /
`failed`）互斥，避免自动发送成功后又因重试/取消重复投递。审核结果仍受
`result_ttl_seconds` 与现有定期回收约束，待审/待领取图片到期后会随任务一起
清理，不会无限占用磁盘。

示例（占位符不是真实 UID）：

```text
enable_image_review = true
desktop_review_only = false
image_review_umo = aiocqhttp:FriendMessage:<QQ号>
image_review_inbox_umo = DeepSeek:FriendMessage:<OpenID>
desktop_review_key = <本地生成的高熵随机值>
```

#### 桌面审核 API（独立凭证）

服务端只注册以下固定路径/方法；三者都在 handler 内校验独立的
`Authorization: Bearer <desktop_review_key>`，不会因为工作器 bearer 或状态网页
token 相同而放行，也不在通用 bearer 白名单内：

| 方法/路径 | 说明 |
| :-- | :-- |
| `GET /v1/review/pending` | 只读待审列表；返回 `task_id`、`wait_seconds`、`image_available` 与**审核展示用**的 `platform`、`requester_id`、`requester_name`、`chat_type`、`group_id`、`group_name`（昵称/群名 ≤64 字符，ID ≤128 字符）。仍然不含提示词、负面词、原始消息、来源账号凭据或绝对路径。 |
| `GET /v1/review/pending/{task_id}/image` | 受控二进制 PNG/JPEG，按 `max_upload_mb` 与图片魔数限制；不使用公网图片链接。 |
| `POST /v1/review/pending/{task_id}/decision` | JSON `{"decision":"approve"\|"reject"}`；与 QQ 命令共用同一个原子“决定 + 后续投递”方法，只有第一次决定生效。 |

非法任务 ID / JSON / decision 返回 400，未知或已决定任务返回 404，通知还没
完成时返回 409；错误回包只含稳定错误码/简短说明，不包含 Python 异常或路径。
待审列表只在原会话“正在审核”文字通知尝试完成后才出现；仅软件审核模式不会
因为 readiness 而生成任何 QQ 审核窗口。桌面审核通过后必须自动发回原生成会话；
自动投递失败时保留图片，原用户仍可用 `/生图领取`。

桌面端「审核」页复用分页/主题/组件风格：待审列表、受控 base64 预览、通过/
驳回按钮、手动刷新；每 7 秒轮询，窗口隐藏时暂停，刷新不会改变键盘焦点或丢失
仍存在的选中项。待审图片只从 Tauri invoke 的受控二进制读取，不混用本机资产
历史，也不显示源任务提示词。

## 指令

| 指令 | 说明 |
| :-- | :-- |
| `/文生图 [参数] <提示词> [-负面词]` | 提交文生图任务；`allow_offline_queue=false` 时要求在线桌面工作器，否则直接拒绝。QQ 官方先回同一条「已受理」Markdown + 快捷按钮；配置公开链接后完成时优先发预览卡片，否则把图片发回当前会话。 |
| `/生图 ...` | `/文生图` 的兼容别名，默认档位、在线检查与受理/投递行为完全相同。 |
| `/生图菜单` / `/文生图菜单` | 打开极简生图菜单：标题 + 补提示词说明 + `/生图用法` 入口；QQ 官方发 Markdown + 10 个按钮，其它平台/失败时发纯文本。 |
| `/生图用法 [指令\|?]` / `/文生图用法` | 裸命令或 `?` 列出全部用户指令索引；指定指令名（可带前导 `/`，可写成 `? 指令名`）返回该指令的具体用法。文生图详情与 `/生图参数` 一致；未知目标只回错处，同行附「查看用法」「菜单」两个按钮。 |
| `/生图参数` / `/文生图参数` | 查看完整参数说明：默认 `v4 + fast-hands` + 系统质量词、英文长参数/短开关、两个动漫模型三档、`realvisxl` 仅 fast、正负词写法与短/长示例。 |
| `/生图状态` | 查看服务、工作器与本人任务汇总。 |
| `/生图列表 [页码]` | 按页查看本人在保留期内的任务；每条只显示 `[短ID] 状态`，默认第 1 页。 |
| `/生图下载 <任务ID>` | 获取本人已完成任务的短时原图下载链接；支持 8 位短 ID（冲突时用完整编号），需配置 `public_result_base_url`。 |
| `/生图待审 [任务ID]` | 审核人私聊查看待审列表；带短 ID/完整 ID 时用真实私聊事件发送该任务的照片和通过/驳回按钮。仅配置的审核私聊 UMO 可用。 |
| `/生图审核 <任务ID> approve\|reject` | 审核人通过或驳回；支持完整 ID 或待审范围内唯一短 ID，同一任务只决定一次。 |
| `/生图领取 <任务ID>` | 审核通过但自动发送失败后，原用户在同一会话补领图片；未通过审核不能领取。 |
| `/生图授权 [子指令]` / `/生图权限` | 管理员在群里直接授权：`本群` / `成员` / `群` / `我` / `列表` / `移除`。自动读取适配器 ID、群号、群成员与群聊会话，不需要手填 UID；见下节。 |

生成/列表/下载/领取指令共用同一套平台与白名单：只接受 `aiocqhttp` /
`qq_official`。`/生图待审`、`/生图审核` 不要求生成白名单，只认显式配置的
审核私聊 UMO（见上节），避免把审核权限混同于生图白名单。

`aiocqhttp` 和未配置账号列表的 QQ 官方使用 `qq_whitelist`；配置了
`qq_accounts`（aiocqhttp）或 `qq_official_accounts`（QQ 官方）后，只匹配对应
适配器的 `platform_id` 和该账号自己的白名单。空白名单/空账号条目默认禁用。
群白名单 `qq_group_whitelist` 在该群内额外授权，详见「群白名单与 /生图授权」。

### 多 QQ 账号独立白名单（aiocqhttp）

同一台 AstrBot 接入多个 QQ 号（多个 `aiocqhttp` 适配器实例，例如大号 + 小号）时，
在 WebUI 的 `qq_accounts`（“QQ 账号独立白名单”模板列表）里按适配器实例 ID 分别配置：

| 字段 | 说明 |
| :-- | :-- |
| `platform_id` | 适配器实例 ID，例如 `aiocqhttp`、`napcat-2`；不是平台类型 |
| `enable` | 是否允许该账号使用生图 |
| `users` | 该账号自己的 QQ 号白名单，每行一个，也支持逗号/空格 |

- **留空 = 兼容旧配置**：不添加任何账号条目时，aiocqhttp 继续使用 `qq_whitelist`。
- **一旦添加条目**：aiocqhttp 只允许 `platform_id` 明确匹配、`enable=true` 且
  白名单非空的账号；空/重复/缺 ID 的条目安全拒绝，诊断只说明序号与原因。
- 在群里发送 `/生图授权 我` 会自动把你自己写进当前适配器账号的条目（条目不存在
  时自动新建，字段就是上面这三个），不需要手填 QQ 号。
- QQ 官方多账号仍用上一节的 `qq_official_accounts`；两套配置互不影响。

### 群白名单与 `/生图授权`（v0.4.12）

`qq_group_whitelist`（“群聊白名单”模板列表）按 **适配器实例 ID + 群号** 授权一个
群，两种模式：

| 模式 | 含义 |
| :-- | :-- |
| `all`（群内所有人可用） | 该群内任何人（含不在 `qq_whitelist` 里的人）都能用；权限**只在该群内**生效，不会外溢到私聊或其它群。 |
| `members`（仅群内指定成员） | 只有 `members` 名单里的 sender id 能在该群使用；名单为空时该群谁都不能用（安全拒绝）。 |

条目字段：`group_name`（备注/群名，仅展示）、`platform_id`、`group_id`、
`enable`、`mode`、`members`（每行一个 sender id：aiocqhttp 是 QQ 号，QQ 官方是
用户 OpenID）。判定顺序是**群白名单 → 账号独立白名单 → 旧全局白名单**；没列入
群白名单的群仍按用户白名单判定，旧行为完全不变。

`/生图授权`（别名 `/生图权限`）把上面这些都做成指令，**全部 ID 自动读取**：

| 子指令 | 行为 |
| :-- | :-- |
| `/生图授权` | 回显当前会话：平台、适配器 ID、群号/群 OpenID、你的 sender id 与昵称、当前是否可用及授权来源，并附用法。 |
| `/生图授权 本群 [全部\|指定]` | 把当前群写入白名单（群号、适配器 ID 自动读取，群名用 OneBot `get_group_info` 补全）；`指定` = 仅指定成员，并先把你放进名单，避免刚加完谁都不能用。 |
| `/生图授权 成员` | 自动读取本群成员（aiocqhttp 走 `get_group_member_list`），带序号、昵称与是否已在名单；QQ 官方群拿不到成员时退回「最近尝试使用但被拒绝的成员」。 |
| `/生图授权 成员 1 3` / `成员 @某人` / `成员 12345678` | 按列表序号、@ 或直接写 ID 把成员加入本群名单（最多 20 个）；群条目不存在时自动按 `members` 模式创建。 |
| `/生图授权 群` | 从 AstrBot 会话记录里自动列出群聊（只读 `GroupMessage`/频道会话，过滤私聊与非 QQ 平台），带序号。 |
| `/生图授权 群 2 [指定]` | 把列表第 2 个群加进白名单；不需要你人在那个群里。 |
| `/生图授权 我` | 把你自己加入当前 QQ 账号的用户白名单（已配置账号条目则写账号条目，否则写 `qq_whitelist`）。 |
| `/生图授权 列表` | 查看账号白名单、群白名单（带序号）与额外管理员；`移除 群 <序号>` 用的就是这个序号。 |
| `/生图授权 移除 本群` / `移除 我` / `移除 群 <序号>` | 撤销对应授权；从用户白名单移除但仍被群白名单放行时会明确提示。 |

- **谁能用**：AstrBot 管理员（`event.is_admin()`），或 `acl_admins` 里列出的
  额外授权管理员（每行一个 sender id；多账号可写 `适配器ID:sender` 精确到账号）。
- **写到哪里**：直接改写插件配置里的 `qq_group_whitelist` / `qq_accounts` /
  `qq_official_accounts` / `qq_whitelist` 并调用 `save_config()`，随后立即重载
  内存状态，所以在群里发完就生效，WebUI 里也能看到、可继续手动微调。若 WebUI
  页面此时正打开着旧值并点了保存，会以 WebUI 提交的内容为准。
- **隐私**：拒绝提示与日志都不回显白名单内容；被拒绝的 sender 只在内存里缓存
  最近 50 个/群（上限 100 个群），仅用于给管理员挑人，重启即清空。


### 参数

默认 `--model v4 --profile fast-hands`，并开启系统质量词；`/生图` 与
`/文生图` 完全一致。所有参数必须写在正文前。也可以在 QQ 里发送 `/生图参数`
（别名 `/文生图参数`）查看下面这份说明。

| 参数 | 取值 | 说明 |
| :-- | :-- | :-- |
| `--model` | `v4` / `v3.1` / `realvisxl` | 模型；默认 `v4`。`realvisxl` 是写实模型。 |
| `--profile` | `fast` / `fast-hands` / `hd-hands` | 档位；默认 `fast-hands`。 |
| `--size` | 预设名，或 `832x1216` | 出图尺寸；默认沿用工作器设置。见下节。 |
| `--no-system` | 无值 | 关闭系统质量词（bool 传给工作器，由工作器决定不叠加）。 |

短开关可组合（每个都必须写在正文前）：

| 短开关 | 等价于 |
| :-- | :-- |
| `-v4` / `-v31` / `-realvisxl` | `--model v4` / `v3.1` / `realvisxl` |
| `-fast` / `-fast-hands` / `-hd-hands` | 对应 `--profile` |
| `-s` | `--size`（后面跟预设名或 `832x1216`） |
| `-no-system` | `--no-system` |

- `--model` / `--profile` / `--no-system`、短开关及取值只接受英文；不支持
  `--模型`、`--model 写实` 这类中文参数。
- 参数重复、未知的双横线参数、`--model`/`--profile` 缺值/非法值、缺提示词、
  提示词过长，都会只回复具体错处，不会入队。`--model --no-system`、`--model
  --profile ...` 这类长参数后紧跟另一个已知选项会明确报「缺少取值」。
  QQ 官方富卡正文只放错处，同一行附「查看用法」「菜单」两个按钮；其他平台或
  富消息失败时，纯文本才追加 `查看用法：/生图用法 ? 文生图`。服务未就绪、
  队列满、权限不足等错误文案不变。
- `realvisxl` 默认 `fast`，且只支持 `fast`；`realvisxl + fast-hands/hd-hands`
  会直接报用法。
- 示例：`/文生图 --model v3.1 --profile hd-hands --no-system 少女 -模糊`
- 示例：`/生图 -realvisxl -fast 写实少女`

### 出图尺寸（v0.4.17）

`--size`（短写 `-s`）控制**基础出图尺寸**，两种写法都行：预设名，或 `宽x高`
（`x` / `X` / `×` / `*` 都认）。

| 内置预设 | 尺寸 | 英文别名 |
| :-- | :-- | :-- |
| 方图 | 1024×1024 | `square`、`1:1` |
| 竖图 | 832×1216 | `portrait`、`2:3` |
| 横图 | 1216×832 | `landscape`、`3:2` |
| 竖长 | 768×1344 | `tall`、`9:16` |
| 横长 | 1344×768 | `wide`、`16:9` |
| 小方图 | 768×768 | `small` |

- 默认不传 `--size`：沿用桌面端自己配置的尺寸，行为与旧版一致。
- 自定义尺寸必须是 **64 的倍数**，每条边 ≥ `min_image_side`（默认 512）、≤
  `max_image_width` / `max_image_height`（默认 2048），且总像素 ≤
  `max_image_pixels`（默认 4194304，即 2048×2048）。不满足只会回复具体错处
  （哪个边不对、超了哪个上限），不会入队。
- 尺寸是**基础**尺寸：`fast` / `fast-hands` 的最终图就是它；`hd-hands` 会在
  这个基础上按比例放大做高清二采。
- 预设与上限都在 WebUI 里可改（`image_size_presets` / `max_image_*` /
  `min_image_side`），`/生图参数` 显示的就是当前生效值。
- 优先发放：带尺寸的任务只会派给声明 `sizes_v1` 的新桌面端（0.2.4+）；旧工作器
  领不到，队列 FIFO 不会被打乱。
- 示例：`/文生图 --size 竖图 少女坐在窗边`
- 示例：`/生图 -s 1344x768 -fast 横版风景，雪山与湖泊`

### 正负词分隔

在正文后用**一个**连字符分隔负面词，两种写法都支持：

```text
/文生图 少女 -模糊
/文生图 少女 - 模糊
```

也可以只写负面词（正面为空）：

```text
/文生图 -模糊
/文生图 - 模糊,低质量
```

- 连字符前必须是行首或空白，所以 `blue-haired` 这类词内连字符会完整保留。
- 只把**正文开始前**的精确短开关当作参数；`少女 -fast` 里的 `-fast` 是负面词，
  不是档位。
- 分隔后的负面文本原样保存，不二次解析；`模糊 - 低质量` 仍是一段负面文本。
- 正负合计受 `max_prompt_chars` 限制（默认 400 字符）。仅负面任务允许正面为空；
  列表不展示提示词或负面内容。
- 系统质量词由桌面工作器在提交 ComfyUI 前叠加；服务端/队列只保存正面、负面
  原文和 `system_prompt` bool，不做任何提示词拼接。

`/生图列表` 只读取当前发送者自己的任务。每条只显示 `[短ID] 状态`，不显示提示词、
负面词、工作器错误原因、条目序号或“阶段：”前缀：

- 排队中：`排队中（全局第 N 位）`，不显示等待时长；
- 生成中：尚无真实采样数据时显示 `生成中（已 20s，等待采样）`；收到工作器心跳后
  显示 `生成中（已 20s，采样 42%）`。模型加载和首轮采样前可能长时间没有进度，
  这里只保留真实耗时，**绝不按时间估算百分比**；切换采样节点后使用新节点进度；
- 已完成 / 失败 / 超时：只显示 `已完成`、`失败`、`超时`，不显示终态耗时、
  提示词或原因。

采样百分比描述的是**当前采样节点内部**的步数，不是出图完成度。进度到 100% 时
仍显示「生成中」，只有结果上传成功才会变成「已完成」。百分比用整数向下取整，
`value < max` 时最多显示 99%，避免把未完成的采样误读成完成。

单页标题只有「生图任务」，正文每行一任务；多页时标题显示
`生图任务（第 x/y 页）`，存在下一页时附 `下一页：/生图列表 n`，越界时提示正确
页码。列表先展示活动任务，再展示保留期内的终态任务（新完成的在前），每页默认
6 条（可配 1–8），并按 QQ 单条消息长度做截断。

### 菜单与快捷按钮

- 菜单正文只有 3 行：标题、`选择预设后补提示词再发送。`、`用法：/生图用法`。
  不列英文旗标、参数解释、示例、负面规则或模型档位说明；纯文本兜底同样只给
  这几行，并保留 `/生图用法` 作为完整索引入口。
- 菜单共 10 个按钮：7 个预设全部保留（`V4 快速+修手` / `V4 高清+修手` /
  `V3.1 快速+修手` / `V3.1 高清+修手` / `V4 快速` / `V3.1 快速` / `写实 快速`），
  加上列表、状态、用法 3 个导航；按 2 个/行排 5 行，每个标签最多 14 个半角
  单位（以 `_units` 口径计，最长标签即 14），空格只用于分隔模型/档位，不靠
  空格或省略号凑宽度，避免手机端被截断。
- 预设按钮 `enter=false`，只把英文指令模板填入输入框，必须补提示词后手动发送；
  列表/状态/用法 `enter=true`，点击直接发送原指令。
- QQ 官方「已受理」与菜单共用同一套事件解析和发送函数：从原事件取
  `message_id`、群 `group_openid` 或 C2C `user_openid`，用原有发送入口和
  `msg_seq` 规则发一条 Markdown；正文只含 8 位任务号、当前状态和两个按钮入口。
  配置 `public_result_base_url` 时附「任务列表 / 状态」2 个 `action.type=0`
  URL 按钮，共用一枚 30 分钟只读授权；未配置、旧调用方、频道/未知会话或链接
  构造失败时保持原来的 2 个 `enter=true` 指令按钮或纯文本回退。
- 「正在排队」/「正在生成」取自构造 payload 前的任务快照；富消息失败改用纯文本
  前会再刷新一次状态。查询失败按排队中处理，不影响受理和后续图片投递。
- 富消息发送失败时，用同一客户端、同一原消息 ID 发纯文本；不会重复发受理。
  直发成功后 `stop_event`，并以已发送状态安排异步结果投递，避免 LLM 和重复
  回复；投递任务通过显式 `initial_reply_sent` 跳过「等 AstrBot 首次发送」，
  因为直发 botpy API 不会设置 `_has_send_oper`。最终图片仍复用原事件的被动回复
  路径。

## 目录

```
main.py                  插件入口、指令、LLM 工具、账号作用域、共享入队/异步投递、菜单
comfy_bridge_queue.py    有界队列 / 单并发 / 租约 / 结果状态机 / 结构化 generation / owner_scope
comfy_bridge_listing.py  任务列表的纯函数格式化（短 ID/状态、等待采样/真实进度、分页、截断）
comfy_bridge_server.py   aiohttp TLS 服务、流式上传、鉴权、能力协商、公开 GET/HEAD 与 /v1/ui 路由
comfy_bridge_security.py 纯函数安全工具（token、白名单、账号模板、指令/参数解析、下载 ID）
comfy_bridge_acl.py      群/账号授权：白名单解析、授权判定、/生图授权 指令与配置条目改写
comfy_bridge_public.py   公开结果链接签名、短时预览/下载、无元数据有界缩略图
comfy_bridge_ui.py       受理状态网页：内存授权、范围投影、静态 HTML/CSS/JS 与同源预览
comfy_bridge_media.py    QQ 原生 Markdown 图片素材（prepare/PUT/complete/delete）与结果卡片直发
comfy_bridge_review.py   审核配置/指令解析、待审回退与 /生图领取 补领策略（独立易改）
comfy_bridge_intent.py   AI 工具的原消息明确生图意图检测（纯函数）
comfy_bridge_menu.py     QQ 官方菜单、「已受理」、完成卡片/下载链接与错误富消息（含纯文本兜底）
skills/comfy-bridge-image/SKILL.md  AstrBot 原生 Skill（AI 生图触发与参数说明）
tests/                   unittest（队列、服务、公开链接、状态网页、账号作用域、群/账号授权、AI 意图/工具、插件投递、列表）
```

## 安装与启动

1. 把整个 `astrbot_plugin_comfy_bridge` 目录放进 AstrBot 的
   `data/plugins/`（或按你的部署方式安装）。
2. 安装依赖（AstrBot 环境通常已有）：

   ```powershell
   pip install -r requirements.txt
   ```

3. 在 WebUI 插件配置中至少填写：
   - `bearer_token`：至少 24 字符，服务端与桌面端一致；
   - `tls_cert_path` / `tls_key_path`：PEM 证书链与私钥；
   - `qq_whitelist`：按上表填写，供 aiocqhttp / 未配置账号列表的官方账号使用；
   - 可选 `qq_accounts`：多个 aiocqhttp 账号时按适配器 `platform_id` 分别填
     QQ 号白名单；留空保持旧 `qq_whitelist`；
   - 可选 `qq_official_accounts`：多官方账号时按适配器 `platform_id` 分别填
     OpenID 白名单；留空保持旧 `qq_whitelist`；
   - 可选 `qq_group_whitelist` / `acl_admins`：也可以不手填，直接在群里用
     `/生图授权 本群`、`/生图授权 成员`、`/生图授权 群` 让插件自动读取并写入；
   - 可选 `public_result_base_url`：已有 HTTPS 反代前缀，例如
     `https://bot.example.com/comfy-bridge`。留空时保持旧投递、禁用下载和
     受理状态网页；
   - 可选 `enable_ai_image_tool`：默认 `false`，确认后开启 AI 生图工具。

   生成 token：

   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   仅本机联调时可把 `allow_http_localhost` 设为 `true` 并绑定 `127.0.0.1`；
   生产环境必须配置 TLS，禁止明文暴露到网络。

4. 重载插件，日志出现 `服务已启动` 后，桌面端填写服务地址与同一 token。
   健康检查（无需鉴权）：

   ```text
   https://127.0.0.1:8765/v1/health
   ```

## 配置项

| 键 | 默认 | 说明 |
| :-- | :-- | :-- |
| `enable` | `true` | 关闭后不监听端口、不响应指令 |
| `bind_host` | `127.0.0.1` | 绑定地址；局域网使用请配 TLS 并限制防火墙 |
| `port` | `8765` | 服务端口 |
| `tls_cert_path` / `tls_key_path` | 空 | PEM 证书链/私钥，必须同时配置 |
| `allow_http_localhost` | `false` | 仅回环地址允许明文测试 |
| `bearer_token` | 空 | 共享 Bearer Token，24–512 字符，不得含空白 |
| `qq_whitelist` | 空 | aiocqhttp 填 QQ 号；未配置账号列表的 qq_official 填 OpenID |
| `qq_accounts` | `[]` | aiocqhttp 多账号模板列表：按 `platform_id` 独立启用和 QQ 号白名单；留空沿用 `qq_whitelist` |
| `qq_official_accounts` | `[]` | QQ 官方账号模板列表：按 `platform_id` 独立启用和 OpenID 白名单；留空沿用 `qq_whitelist` |
| `qq_group_whitelist` | `[]` | 群白名单模板列表：按 `platform_id + group_id` 授权；`mode=all` 群内所有人可用，`mode=members` 仅 `members` 名单 |
| `acl_admins` | 空 | 额外授权管理员（可用 `/生图授权`）：每行一个 sender id，多账号可写 `适配器ID:sender`；留空时仅 AstrBot 管理员可用 |
| `enable_ai_image_tool` | `false` | 启用 AI 生图 LLM 工具/Skill；默认关闭，启用前请确认白名单与意图策略 |
| `enable_image_review` | `false` | 启用生图人工审核；非管理员结果审核通过前不发原会话图片、不允许下载/公开读取 |
| `desktop_review_only` | `false` | `true` 为仅软件审核：QQ 不提供待审取图/通过/驳回，也不发 QQ 审核消息；必须有有效独立审核密钥 |
| `image_review_umo` | 空 | 审核私聊目标，填 `/sid` 的完整 UMO；必须是 `FriendMessage` 私聊；仅软件审核模式不需要 |
| `image_review_inbox_umo` | 空 | 可选统一审核收件箱，覆盖所有生成账号；适合两个账号共用单一 DeepSeek 审核私聊；仅软件审核模式不需要 |
| `desktop_review_key` | 空 | 桌面审核独立密钥，至少 24 字符高熵值；不能与 `bearer_token` 相同；留空时桌面审核 API 禁用（混合模式仍可只走 QQ） |
| `max_prompt_chars` | 400 | 正面 + 负面提示词合计字符上限 |
| `list_page_size` | 6 | `/生图列表` 每页条数，范围 1–8 |
| `max_queue_size` | 20 | 等待 + 生成中的总上限 |
| `max_pending_per_user` | 2 | 单用户在途任务上限 |
| `task_timeout_seconds` | 300 | 从入队开始的总超时 |
| `lease_seconds` | 90 | 租约时长，桌面端心跳续租 |
| `max_upload_mb` | 15 | 结果图片上限，超限返回 413 |
| `result_ttl_seconds` | 3600 | 结果保留时间。配置公开链接时成功原图保留到该时长；未配置时发送后立即删除；过期自动回收 |
| `public_result_base_url` | 空 | 公开结果链接前缀，必须 HTTPS，例如 `https://bot.example.com/comfy-bridge`；留空关闭完成卡片、`/生图下载` 与受理状态网页（QQ 已受理继续用原指令按钮/纯文本），链接绝不从 HTTP Host 拼 |
| `worker_online_seconds` | 35 | 超过该时长无心跳视为离线 |
| `allow_offline_queue` | `false` | 允许离线排队。默认关闭：没有在线工作器时直接拒绝 `/文生图`、`/生图`；开启后保持旧的可离线入队行为 |

## Caddy：HTTPS + `/comfy-bridge/*` 反代

插件本身在 `8765` 上已经启用 TLS。Caddy 负责对公网提供标准证书，并把路径前缀
`/comfy-bridge/` 去掉后转发给本机 TLS 上游。`/v1/health` 因此通过
`https://bot.example.com/comfy-bridge/v1/health` 访问。

```caddyfile
bot.example.com {
    encode zstd gzip

    handle_path /comfy-bridge/* {
        reverse_proxy https://127.0.0.1:8765 {
            transport http {
                tls
                # 推荐：把插件证书的 CA 交给 Caddy 校验（自签则用自建 CA）
                tls_trusted_ca_certs C:\certs\comfy-bridge-ca.pem
                # 证书里没有 127.0.0.1 时，指定证书里的名字
                tls_server_name comfy-bridge.local
            }
        }
    }

    handle {
        respond "not found" 404
    }
}
```

- 桌面端服务地址填 `https://bot.example.com/comfy-bridge`，它会请求
  `/comfy-bridge/v1/worker/claim` 等接口；Caddy 去掉前缀后正好落到插件的
  `/v1/worker/claim`。
- 如果是完全可信的本机联调、且没有可用的 CA，才使用
  `tls_insecure_skip_verify` 代替 `tls_trusted_ca_certs`；不要对公网开启。
- 健康检查：`curl https://bot.example.com/comfy-bridge/v1/health`，应返回
  `{"ok":true,"service":"comfy-bridge","protocol":1,"tls":true}`。
- 公开预览/下载沿用同一条反代路径：`public_result_base_url` 填
  `https://bot.example.com/comfy-bridge` 后，插件生成
  `/comfy-bridge/v1/public/preview/<任务ID>?...` 与
  `/comfy-bridge/v1/public/download/<任务ID>?...`；Caddy 去前缀后落到插件的
  `/v1/public/...`。这两条路由只接受 GET/HEAD，且必须带进程签发的短时
  `exp`/`sig`；`/v1/status` 等其它接口仍要求 bearer。
- 受理状态网页复用同一反代前缀：按钮地址是
  `https://bot.example.com/comfy-bridge/v1/ui/#t=<30分钟授权>` 与
  `...#t=<同一授权>&v=status`；页面相对的 `./static/...` 与
  `./api/...` 会自动落到 `/comfy-bridge/v1/ui/...`，Caddy 去前缀后命中
  `/v1/ui/...`。fragment 不会发送给 Caddy/插件，页面脚本读取后立即从地址栏移除。
- 不要把 `public_result_base_url` 配成从请求 Host 动态推导的地址；它只作为
  静态前缀使用，避免 Host 头注入到消息链接。

## 协议（桌面工作器）

除 `/v1/health`、两条带签名的 `/v1/public/preview|download/{task_id}` GET/HEAD
路由、五条只读 `/v1/ui/` 路由，以及三条 handler 内单独校验独立审核 bearer 的
`/v1/review/` 路由外，`/v1/status`、worker/claim、任务结果上传等工作器 API 都要
工作器 `Authorization: Bearer <token>`。公开结果路由的签名覆盖用途、完整任务编号
和过期时间，预览签名不能用于下载；无效/过期统一返回不含路径的通用错误。审核
路由不会因为工作器 bearer、网页 token 或误配成相同字符串而自动放行。

`/v1/ui/` 的边界独立且更窄：

- `GET /v1/ui/`、`/v1/ui/static/app.css`、`/v1/ui/static/app.js` 是静态页面壳，
  不需要 bearer，但**不含任何任务数据**；未配置 `public_result_base_url` 时
  三者均 404。
- `GET /v1/ui/api/view` 与 `GET /v1/ui/api/result/{task_id}` 必须带
  **网页授权** `Authorization: Bearer <网页 token>`；网页 token 与工作器
  bearer 互不通用。只有 `/v1/ui/` 前缀下这五条路由会绕过工作器 bearer 中间件，
  其它 `/v1` API（含 `/v1/status`、worker/claim、任务结果上传）完全不变。
- 结果二进制每次重新校验授权范围，并复用队列的审核/完成/TTL 门禁；不提供
  附件下载、公开外链或原图路径。

| 方法/路径 | 说明 |
| :-- | :-- |
| `GET /v1/health` | 公开健康检查 |
| `GET/HEAD /v1/public/preview/{task_id}` | 公开短时预览缩略图；需 `exp`/`sig`，只接受 GET/HEAD |
| `GET/HEAD /v1/public/download/{task_id}` | 公开短时原图下载；需 `exp`/`sig`，`Content-Disposition: attachment`，返回原始字节 |
| `GET /v1/ui/` | 状态网页静态壳；无任务数据、无 bearer，未配置前缀时 404 |
| `GET /v1/ui/static/app.css` | 状态网页样式；无任务数据、无 bearer |
| `GET /v1/ui/static/app.js` | 状态网页原生 JS；无任务数据、无 bearer |
| `GET /v1/ui/api/view` | 网页授权范围的任务/状态 JSON；需网页 bearer，`no-store` |
| `GET /v1/ui/api/result/{task_id}` | 网页授权范围内的预览缩略图；需网页 bearer，审核/完成/TTL 门禁 |
| `GET /v1/review/pending` | 桌面审核只读待审列表；需独立审核 bearer，总开关关闭时 404 |
| `GET /v1/review/pending/{task_id}/image` | 桌面审核受控 PNG/JPEG 字节；需独立审核 bearer，不含路径 |
| `POST /v1/review/pending/{task_id}/decision` | `{"decision":"approve"\|"reject"}`；需独立审核 bearer，与 QQ 共用原子决定 |
| `GET /v1/status` | 队列、工作器、在线状态（仍需工作器 bearer） |
| `POST /v1/worker/heartbeat` | `{"worker_id", "task_id"?, "lease_id"?, "progress"?}`；不带 `progress` 时行为与旧版一致 |
| `POST /v1/worker/claim` | `{"worker_id", "wait_seconds", "capabilities"?}`；无任务/无兼容任务返回 204 |
| `POST /v1/tasks/{task_id}/result` | 头 `X-Lease-Id`、`X-Worker-Id`，body 为 PNG/JPEG 原始字节，`Content-Type` 必须与魔数一致 |
| `POST /v1/tasks/{task_id}/fail` | `{"lease_id", "worker_id", "error"}` |

### 结构化任务与能力协商

新版 claim 请求可带一个可选的字符串数组：

```json
{
  "worker_id": "desktop-01",
  "wait_seconds": 10,
  "capabilities": ["anime_presets_v1"]
}
```

- 只有声明 `anime_presets_v1` 的客户端才会领到结构化任务；不带
  `capabilities` 的老客户端只能领传统任务。
- 队首如果是结构化任务而客户端没有该能力，服务端直接返回 204，**不会跳过
  队首**去领后面的传统任务，FIFO 保持不变，也避免旧工作器用错预设。
- 未知能力值会被忽略；`capabilities` 不是字符串数组、含空值/控制字符或超过
  16 项时返回 400。
- 传统任务的 claim 响应与旧版完全一致，不会多出 `generation` 字段。
- `generation.width` / `height`（可选）只在工作器声明 `sizes_v1` 时出现；
  带尺寸的任务不会派给未声明的客户端，同样保留 FIFO。

结构化 claim 顶层 `prompt` 仍是**正面**文本；新增的 `generation` 只描述档位和
负面词，不包含任何系统质量词：

```json
{
  "task_id": "0123456789abcdef0123456789abcdef",
  "lease_id": "...",
  "prompt": "blue-haired 少女",
  "task_expires_in": 280.0,
  "lease_expires_in": 90.0,
  "generation": {
    "model": "animagine_v31",
    "profile": "hd_hands",
    "negative": "模糊, 低质量",
    "system_prompt": false
  }
}
```

声明 `sizes_v1` 时，`generation` 还可能在有指定尺寸时带上宽高（基础尺寸，
`width`/`height` 成对出现且为 8 的倍数；是否接受由工作器按自己的上限决定）：

```json
{
  "generation": {
    "model": "animagine_v4",
    "profile": "fast_hands",
    "negative": "",
    "system_prompt": true,
    "width": 832,
    "height": 1216
  }
}
```

`model` 线上值：`animagine_v4` / `animagine_v31` / `realvisxl`；
`profile` 线上值：`fast` / `fast_hands` / `hd_hands`。`realvisxl` 在服务端只接受
`fast`。`system_prompt` 为 `true` 时由桌面工作器叠加内置系统质量词，服务端只
保存这个 bool 和正负原文。

旧工作器如果不认识 `generation`，不要声明 `anime_presets_v1`；它不会收到结构化
任务。新版工作器同时也能领取传统任务，此时响应里没有 `generation`。

### 资产库生成人（可选，`asset_history_v1`）

资产库需要记录“谁生成了这张图”时，工作器可在 claim 里额外声明
`asset_history_v1`（与结构化能力相互独立；要同时领结构化任务仍需
`anime_presets_v1`）：

```json
{
  "worker_id": "desktop-01",
  "wait_seconds": 10,
  "capabilities": ["anime_presets_v1", "asset_history_v1"]
}
```

只有**已通过 Bearer token 鉴权**、且声明了 `asset_history_v1` 的那次 claim，
响应才可能附带本任务的 `requester`：

```json
{
  "task_id": "0123456789abcdef0123456789abcdef",
  "lease_id": "...",
  "prompt": "blue-haired 少女",
  "task_expires_in": 280.0,
  "lease_expires_in": 90.0,
  "requester": {"id": "10001", "name": "小明"}
}
```

- `id` 来自任务入队时保存的 `event.get_sender_id()`；`name` 来自
  `event.get_sender_name()` 等平台事件昵称。平台没有昵称时 `name` 为 `null`，
  但 `requester` 仍可随该能力出现。
- 字段有安全长度上限：`id` 最多 128 字符，`name` 最多 64 字符；控制字符会先
  归一为空格再压缩空白，超长部分截断，空昵称归一为 `null`。
- 只给领取**本任务**的该工作器；`/v1/status`、任务列表、任务快照和日志都不
  出现 `requester`。未声明该能力的旧工作器响应与旧协议完全一致，不会多出这个
  字段。
- 入队接口保持兼容：`enqueue(user_id, prompt, generation=None)` 的旧调用不变，
  新代码可用仅关键字参数 `requester_name=` 传入昵称。

### 采样进度（可选）

桌面工作器连接本机 ComfyUI 的 WebSocket（`ws://127.0.0.1:8188/ws?clientId=...`），
按本次任务的 `prompt_id` 过滤 `execution_start` / `executing` / `progress` /
`executed` 等事件，约每秒通过心跳汇报一次当前采样节点：

```json
{
  "worker_id": "desktop-01",
  "task_id": "0123456789abcdef0123456789abcdef",
  "lease_id": "...",
  "progress": {"value": 12, "max": 30, "node": "3"}
}
```

- `progress` 完全可选。旧桌面端不发送时，心跳照常续租，响应结构与旧协议一致。
- 只有 `task_id` / `lease_id` / `worker_id` 与当前 `running` 任务完全匹配才接受；
  排队中、未知任务、别人的任务或过期租约只返回 `heartbeat.ok=false` 与
  `progress_accepted=false`，不会写入任何进度，不能借心跳伪造其它任务。
- 字段校验：`value` / `max` 必须是整数（布尔值不算），`node` 必须是非空字符串；
  `0 <= value <= max`，`1 <= max <= 1000000`，`node` 去首尾空白后 1–64 字符且
  不含控制字符。非法字段返回 HTTP 400（`error=invalid_task`，`detail` 指出具体
  字段和范围）。
- 同一 `node` 内进度单调不减：迟到的低值被忽略并返回
  `progress_reason=stale_progress`，但心跳仍成功续租；`node` 变化视为新的采样
  阶段，允许从头计数。
- 重新领取任务或租约过期重排队会清空旧进度，避免把上一次尝试的百分比展示给用户。
- 终态（已完成/失败/超时）不显示采样百分比；`/生图列表` 只对 `running` 任务显示
  「采样 nn%」。

结果上传先校验 task + lease + worker，再按 `max_upload_mb` 流式读取；同一租约重复
上传返回 `duplicate: true` 且不重复落盘。任务完成、失败、超时、租约过期和迟到结果
都有明确状态；结束后结果文件由投递任务删除，过期未投递的成品由后台回收器清理。

## 测试

从插件目录运行，确保能导入同目录模块：

```powershell
cd H:\Projects\AstrbotPlugins\astrbot_plugin_comfy_bridge
D:\Software\ComfyUI\venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试覆盖：固定时钟下的 `ResultTimeout` 约定、过期结果回收、关闭清理、租约预检、
并发幂等上传、分块超限、aiocqhttp/qq_official 指令鉴权与图片投递路径；以及
`/生图列表` 的活动任务优先顺序、全局等待名次、跨用户隔离、分页/越界页码、
短 ID/状态、终态不显示提示词或原因/耗时、TTL 淘汰、长度截断和平台/白名单权限。
采样进度还覆盖旧心跳兼容、字段边界与错误 400、
同节点不倒退、换节点重计、重排队/重领/终态清空、伪造其它任务被拒绝，以及
百分比取整和非满不显示 100%。

离线排队新增覆盖：`require_online_worker` 在无工作器/工作器超过 claim/心跳窗口
时抛 `WorkerOffline` 且不创建任务、不增加计数，最近 claim/心跳在线时可入队，
在线但正在生成时仍可排队；老配置缺字段默认 `false`，配置 `true` 时离线仍按旧行为入队；
`/文生图` 与 `/生图` 默认离线拒绝时不发受理、不创建结果投递。成功路径测试统一
登记模拟在线工作器。

命令与协议新增覆盖：`/文生图`/`/生图` 默认档位、长短开关组合、重复/未知参数、
`realvisxl` 只允许 fast、正负分隔（`-模糊` / `- 模糊` / 仅负面）、词内连字符、
负面原文不二次解析、正负合计长度；队列的结构化任务、能力协商、FIFO 不被旧
客户端绕过、传统任务无 `generation`；`/生图菜单` 成功 `stop_event`、失败
`build_menu(markdown=False)` 降级；菜单正文固定 3 行且不含参数/旗标/示例、10 个
按钮按 2 个/行排 5 行、标签 ≤14 半角单位、7 个预设只填入而 3 个导航直接发送，
菜单/失败兜底/导航按钮指向 `/生图用法`；`/生图用法` 裸命令与 `?` 索引、`? 指令名`
/ 直接指令名 / 带前导 `/` 指令名解析、文生图详情复用 `GENERATE_PARAM_HELP`、
未知目标简短报错、QQ 官方附同一套「查看用法/菜单」双按钮且不接管未知指令；长参数后紧跟已知
选项报「缺少取值」；全数字超长页码不抛 `ValueError`；真实生成/列表/用法 handler
到 QQ 富卡的正文只含错处，富卡正文转义 Markdown 用户片段且不回显整段提示词，
纯文本回退才附一条手动用法命令；QQ 官方发送成功 `stop_event`、失败/异常/非 QQ
只回一条同文纯文本不重复，服务/权限错误文案不变；状态/菜单多余参数仍按历史
行为忽略。
`/生图参数`（含 `/文生图参数` 别名）返回默认档位、英文长参数/短开关、三档、
`realvisxl` 仅 fast、正负词与短/长示例，并复用平台与白名单；首个采样事件前显示
「等待采样」、收到真实进度后显示当前节点百分比、节点
切换后显示新节点进度；QQ 官方「已受理」同一条 Markdown + 2 个快捷按钮（未配置
前缀时 `enter=true` 指令按钮，配置后 URL 按钮共用一枚网页授权）、排队/生成两套
统一文案在 Markdown/纯文本下完全一致、
发送前/降级前各刷新一次状态、直发成功后跳过 `_wait_initial_reply` 且不重复文本
受理、富消息失败只发一条纯文本受理、异常不回显敏感信息；`asset_history_v1`
只对声明能力的 claim 返回 `requester`、无昵称时为 `null`、id/名称长度与
控制字符边界、旧能力和状态查询都不出现生成人。

公开结果新增覆盖：C2C/群聊完成卡片的真实 builder payload（单条 `msg_type=2`、
原 `message_id`、两行正文、`![预览 #宽px #高px]`、「菜单」指令按钮与
`action.type=0` 的 5 分钟原图直链按钮）、富消息失败不发明文只回退文字+原图、缩略图有界且无
原图元数据、Pillow 缺包/坏图降级、`public_result_base_url` 仅接受 HTTPS 且
拒绝账号密码/查询/片段、预览/下载签名隔离与过期/篡改拒绝、公开路由仅 GET/HEAD、
原图下载字节相等与 `Content-Disposition: attachment`、未知/他人/过期任务不可
枚举、8 位短 ID 冲突提示、公开链接关闭时旧行为与原图发送后释放、启用时状态保留
并由队列关闭/TTL 清理原图，以及其它 `/v1` API 仍要求 bearer。

第二轮复检/新功能覆盖：Unicode/超长签名与 Unicode `exp` 统一 403 不抛 TypeError；
真实 EXIF/ICC/PNG 文本在预览中被剥离而原图下载字节保持不变；公开读取并发闸门、
超限文件拒绝与 HEAD/GET 行为；QQ 官方账号 template_list 的合法/空/重复/缺 ID/
禁用/空白名单解析、诊断不含 OpenID、`platform_id + sender` 的列表/状态/下载隔离、
同一 sender 两账号并发额度独立、`requester.id` 保持原始值；AI 工具默认开关、
未授权、隐式/讨论/引文/否定意图、离线规则、同消息去重、结构化正负词、默认
`v4+fast-hands`、`realvisxl` 默认 fast、单次受理不伪称完成，以及结果回到原
`event.bot/api` 和对应账号会话。

v0.4.8 新增覆盖：素材 prepare 的 `file_name`/`file_size`/`content_type`/
`md5`/`sha1`、腾讯 COS 预签名 URL 白名单（仅 HTTPS/443/`*.cos.*.myqcloud.com`，
拒绝账号密码、片段、非 443、IP、非 COS 主机）、PUT 的 Content-Type 与
ETag 去引号、无 Authorization/Cookie、无重定向、ETag 不一致时不 complete、
非法 `qqbot-media://` 引用时只删除本次 `image_id`；结果卡片优先上传素材并使用
`qqbot-media://` + 实际尺寸、顶层 `force_verify_image_resource=true`、
群聊/C2C 的 `_http.request(Route(...))` 路径、`msg_seq` 撞号重试、发送失败与
取消后仍清理本次素材、素材失败且无外链时回退原生图片、素材失败但有平台校验
外链时使用外链；预签名 URL 以 `yarl.URL(..., encoded=True)` 交给 aiohttp，
`%2F`/`%2B`、重复参数和空值不被 canonicalize；`/生图下载` 的 `action.type=0`
真实 URL 按钮与纯文本失败回退；群聊/C2C 完成卡片统一「原图下载」直链按钮，
不再自动发送 `/生图下载` 指令。

v0.4.9 新增覆盖：审核配置解析（私聊 UMO、群聊/非法实例 ID 拒绝、统一收件箱
覆盖）、管理员 `is_admin()` 免审与“同白名单非管理员仍需审核”、入队即记录
`needs_review`（命令与 AI 入口）、待审期间原会话无图片/URL、公开读取与下载/
领取门禁、审核人照片主动推送失败时保留待审并给原会话安全提示、`/生图待审`
用审核人真实私聊事件渲染按钮、审批通过只投递一次且重复审批/补领不重发、
驳回立即释放图片并通知原会话（列表仍显示已驳回）、自动投递失败后同 UMO
补领、取消投递记为失败而不是已发送、其他账号/其他 UMO/非审核人拒绝，以及
待审结果 TTL 回收。

第二轮复检补充：主动审核卡只使用审核人 UMO 精确匹配的 `qq_official` 平台实例
`client.api`，按 C2C 主动 Markdown 发送素材图 + 通过/驳回按钮（无真实 `msg_id`
时不伪造），并清理本次素材；审核卡失败回退照片/命令。`/生图待审` 改为
`[任务ID]` 逐项拉取：裸命令只列短 ID 和用法、不带按钮，带 ID 时才用审核人真实
私聊事件被动发送该任务卡片或原生图。新增原会话通知 readiness 门（通知尝试期间
审核命令提示稍后，结束后放开，取消/异常也会落定），以及 `/生图领取` 短 ID
先按本人 + 账号 + 严格相同 UMO 过滤再判冲突。

第三轮边界补充：readiness 只包住原会话审核文字的 await，之后即使审核人主动
卡片/素材 cleanup 悬挂，`/生图待审 <ID>` 与 `/生图审核` 仍可继续；两段 await
分别有竞争测试。审核 QQ C2C/群聊结果的原生图片兜底与补领改为真实事件
`upload_group_and_c2c_image` + `media.send_markdown_message` 的 `msg_type=7`
原会话消息，只有 QQ 返回响应才标记 delivered；无回执保留领取，补领使用新的
领取事件而非自动投递旧事件，成功后才锁定。已核验 Markdown 卡路径与非审核/
非官方旧发送逻辑保持不变。

v0.4.10 新增覆盖：状态网页授权的高熵 fragment 单 token 双视图、私聊
`owner_scope+sender` 与群聊单任务绑定、30 分钟过期与 512 枚有界回收；私聊/群聊
HTTP 视图隔离（群授权只含本次任务、不含同用户其它任务/他人任务）、群授权结果
二进制拒绝其它任务、私聊拒绝他人结果；待审/驳回不可取图、审批通过后同源预览
可取且不返回 `Content-Disposition` 下载；未完成/过期/非法/工作器 token 全部
401/404，网页 token 访问 `/v1/status` 与 worker/claim 仍 401；静态壳/资源
`no-store`、严格 CSP、相对 URL、无 `innerHTML`；QQ 受理 payload 有一枚授权时
两个 `action.type=0` 按钮共用 token，无链接/旧调用仍为原指令按钮，富消息失败
纯文本不含 token；手动 ACK 携带授权，AI 工具返回入队状态，未配置前缀时不签发。

v0.4.11 新增覆盖：`desktop_review_only` 仅软件审核下列表/图片/QQ 审核命令均
不产生 QQ 审核投递（管理员和已知审核人同样拒绝），原会话仍收到文字通知；仅
软件模式独立审核密钥缺失/过短 fail closed 且管理员免审不受影响；混合模式无
新密钥继续只走 QQ，有效桌面密钥或原有效 QQ 任一方可用即可受理；桌面审核密钥
与工作器 bearer 相同时不能作为审核凭证；`GET /v1/review/pending`、
`GET /v1/review/pending/{id}/image`、`POST /v1/review/pending/{id}/decision`
的独立 bearer、工作器/网页 token 互不通用、非法 ID/JSON、待审图片受控字节与
不泄露提示词/路径；QQ 与桌面并发决定只有一次获胜、仅获胜方触发后续投递；
桌面通过后自动发回原会话、失败保留 `/生图领取`；待审/驳回仍拒绝原用户下载。
桌面端覆盖审核列表轮询/隐藏暂停/选择保持、密码输入不覆盖既有密钥、旧配置
兼容与密钥 redaction、独立审核调用协议。

## 已知限制

- 队列与任务只在内存中；插件停用/重载后未完成任务不会恢复，关闭时会删除结果文件。
- 默认 `allow_offline_queue=false`，桌面端未启动/未连接时新指令会被直接拒绝；如果
  希望先排队、等桌面端上线后再生成，请显式开启该开关。
- 旧桌面工作器不声明 `anime_presets_v1` 时只能领取传统任务；如果队首是 `/文生图`
  产生的结构化任务，它会持续收到 204，直到新版工作器领走该任务。升级工作器即可。
- `/生图列表` 的采样百分比来自工作器心跳，只代表当前采样节点；首个采样事件前显示
  「等待采样」，不按耗时估算。工作器不上报时一直保持等待采样展示；采样 100% 不等同
  于出图完成，任务仍会保持「生成中」直到结果上传。
- QQ 官方的被动回复依赖收到消息的 `message_id`。默认任务超时 300 秒 + 30 秒投递
  宽限可能接近官方回复窗口；如遇到“关联回复失败”，可把 `task_timeout_seconds`
  调低（例如 240）或按平台实际窗口调整。
- `/生图菜单` 的 Markdown + 按钮、「已受理」快捷按钮、完成卡片和下载链接富消息
  只在 QQ 官方适配器可用；aiocqhttp 或富消息发送失败时自动发纯文本，按钮不可用
  不影响指令本身。`/生图用法` 与 `/生图参数` 是纯文本说明，两个平台都可用。
- 完成卡片与 `/生图下载` 需要管理员配置 `public_result_base_url`，并且外部能通过
  该 HTTPS 前缀访问插件反代；没有配置时不会生成链接，结果图仍按旧行为发送后释放。
- 受理状态网页同样依赖 `public_result_base_url` 和同一条反代路径；只在 QQ 官方
  私聊/群聊的「已受理」富消息里提供 URL 按钮。aiocqhttp、频道/未知会话、没有
  被动回复目标或富消息失败时，仍使用原指令按钮/纯文本，不签发网页授权。
- 网页授权只在进程内存中，默认 30 分钟、最多 512 枚；插件重载/重启或服务停止
  后旧链接立即失效，没有持久化或跨进程共享。群聊链接是**可共享的本次任务入口**，
  同群拿到链接的人在有效期内都能看到这一条任务的进度/结果；不要转发到群外。
  私聊链接只显示该发送者本人在同一适配器账号下的任务。
- 网页预览还受 `result_ttl_seconds` 约束；如果它短于 30 分钟，页面会提前显示
  「结果已过期或暂不可用」，图片不会重新生成。待审/驳回/未完成/越权一律没有
  图片字节，只有通用状态提示。
- 网页授权与工作器 bearer 互不通用：网页 token 不能调用工作器 API，工作器 token
  也不能读取网页；这不会放宽任何现有 worker/API 鉴权。
- 完成卡片的 QQ 素材上传依赖发起账号的 botpy `event.bot.api._http` 与
  `botpy.http.Route`，并且素材归属该机器人账号、最多 100 张。素材接口不可用、
  配额满、COS 上传失败或 `force_verify_image_resource` 校验失败时，会回退原生
  图片消息（保留下载入口），不会只发完成文案或故意发破图。
- 每次卡片发送后都会按本次 `image_id` 清理素材（成功、失败、取消都会尝试），
  不影响已发送消息的平台转存副本；清理失败只记录异常类型，不记录素材 URL。
- 公开链接由进程内随机密钥签名，**插件重载/重启后旧链接立即失效**；预览 10 分钟、
  下载 5 分钟。链接本身是短时凭证，拿到链接的人可在有效期内访问，请只在授权会话
  中转发。私聊和群聊的完成卡片都使用 `action.type=0` 的「原图下载」直链按钮，
  点击只跳转下载，不自动发送指令；群内能看到卡片的人都能在 5 分钟内点击下载。
  手动发送 `/生图下载` 后，回复里的 URL 跳转按钮同样对能看到该消息的群成员可用，
  5 分钟后失效。若把 `result_ttl_seconds` 设得比 600 秒更短，预览链接可能在到期
  前就因为原图回收而返回“不可用”；默认 3600 秒不受影响。
- Pillow 缺失或缩略图解码失败时会退回发送原图，不会只发完成卡片；原图下载不依赖
  Pillow。`result_ttl_seconds` 到期后原图与下载记录一起由后台回收，期间下载命令
  会得到“不存在/已过期”的通用提示。完成卡片上传的是重新编码的 512px 缩略图，
  `/生图下载` 返回的仍是原始 PNG/JPEG 字节，不重编码。
- `qq_official_accounts` 一旦非空就进入独立模式：某个官方适配器没有对应条目、
  条目被禁用或 OpenID 空白名单都会拒绝；不会再回退到 `qq_whitelist`。换账号或
  换机器人后 OpenID 可能变化，请用该账号会话的 `/sid` 重新获取。
- AI 工具默认关闭；开启后由 Agent 判断意图；可开启严格句式校验。模型调用被拒绝时不会创建任务；手动 `/文生图` 始终可用。
- 图片审核默认关闭。混合模式审核私聊目标必须填 `/sid` 的完整私聊 UMO；首段是
  适配器实例 ID，换成 `QQBot`/`DeepSeek` 等实例时不要照抄旧值。审核私聊不可达时
  原会话不会收到图片，待审图片保留到 TTL，审核人可发送 `/生图待审` 查看列表，
  再用 `/生图待审 <任务ID>` 逐项拉取照片与按钮。仅软件审核模式不需要该 UMO，
  但必须配置并同时下发独立 `desktop_review_key`，否则非管理员任务会被拒绝。
- 审核通过后的自动投递复用原平台路径；QQ 官方原被动回复过期/失败时会回退到
  原会话主动发送，仍失败则保留图片，由原用户在相同 UMO 用 `/生图领取` 补领。
  QQ 官方审核结果的原生图片兜底与补领只把 QQ 返回的实际响应视为成功；
  `event.send()`/`context.send_message()` 的“调用过/找到适配器”不再算送达，
  无回执时继续保留领取。补领使用本次领取事件的 `bot.api` 与原会话目标，不会
  跨账号或用自动投递的旧事件代替。
  该补领不允许跨账号、跨 UMO 或未审核通过的任务。
- 待审/已通过未投递的结果都受 `result_ttl_seconds` 约束；到期后图片与任务记录
  一起清理，审核人列表和补领都会返回通用“不存在/已过期”，不会无限保留。
- QQ 官方审核人主动推送依赖平台主动私聊能力；受限时自动退回“原生照片/命令/
  授权私聊拉取”，不会为了发按钮而借用其它会话的 `msg_id`，也不会把待审图片
  放进无鉴权公网预览。
- QQ 官方 C2C/群聊的 OpenID 因机器人而异，换机器人后需要重新获取并更新白名单。

