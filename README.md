# astrbot_plugin_netease_together

让 AstrBot 真正走进网易云音乐的「一起听」房间：和你在同一份房间歌单里，加歌、切歌、暂停，
还能准确说出**此刻唱到哪一句**。

移植自 [`zbqbbm/netease-listen-together-mcp`](https://github.com/zbqbbm/netease-listen-together-mcp)（MIT）。

**和上游最大的区别：Linux / Docker / VPS 也能自己建房。**
上游只有 macOS 桌面客户端 CDP 一条建房路径，文档里写「纯 API 建不了可维持的房间」。
那其实不是协议不支持，而是它全程只用了明文 `/api` 通道——房主模式的
`room/create` / `heartbeat` / `sync/list/command/report` / `play/command/report` / `end/v2`
全都要求走 **eapi 加密通道**。本项目把这层用纯标准库实现了（`eapi.py`，无第三方加密依赖），
于是「机器人自己开房 + 心跳保活 + 对方手机点链接进来」在没有声卡、没有客户端、没有桌面的
Linux 服务器上成立了。

---

## 一、和上游比，能力在哪

| 能力 | 上游 MCP | 本插件 · 被邀请方 | 本插件 · 房主模式（自己建房） |
|---|---|---|---|
| 搜索 / 歌曲详情 / 歌词 | ✅ | ✅ | ✅ |
| 读评论 / 发评论 / 私信 | ✅ | ✅ | ✅ |
| 歌单 / 每日推荐 / 排行 / 红心 | ✅ | ✅ | ✅ |
| 接受邀请进别人的房间 | ✅ | ✅ | — |
| **自己创建房间** | ✅ 仅 macOS CDP | ❌ | ✅ **纯 HTTP，任意平台** |
| 房间心跳保活 | ✅ CDP | 跟随房主 | ✅ eapi 每 3 秒 |
| 读歌单 / 切换房间已有歌曲 / 暂停 | ✅ | ✅ | ✅ |
| 添加房间列表外的新歌 | ✅ | ❌ | ✅ eapi |
| 播完自动下一首 | ✅（本机播放器） | 跟随房主 | ✅（房主负责推进） |
| 定位「当前唱到哪一句」 | ✅ macOS Now Playing | ✅ 房间时钟推算 | ✅ 房间时钟推算 |
| 本机出声播放 | ✅ | ❌ 声音在手机 | ❌ 声音在对方手机 |
| 运行环境 | macOS + 客户端 + Node | 任意 Python | **任意 Python（Linux 首选）** |

一句话：**声音永远由房间里那台手机放，机器人负责房间状态、歌单和推进。**
服务器不需要声卡、不需要图形界面、不需要网易云客户端。

## 二、安装

```bash
cd AstrBot/data/plugins
git clone <本插件仓库地址> astrbot_plugin_netease_together
# 或直接把目录丢进 data/plugins/，或 WebUI 上传 zip
```

```bash
pip install -r requirements.txt   # aiohttp 一般已随 AstrBot 装好
```

不需要 `cryptography`、`pycryptodome`——eapi 的 AES-128-ECB 是纯 Python 实现，
跨平台（x86/ARM、glibc/musl、Docker alpine）都一样跑。
要求 AstrBot ≥ 4.9.0（用到插件 KV 存储）。

## 三、先登录

三选一：

```
/ncm cookie MUSIC_U=xxxxx; __csrf=yyyyy    # 最稳，浏览器 F12 抄
/ncm 扫码                                   # 发二维码，手机确认
/ncm 登录 手机号 密码                        # 可能触发风控
```

优先级：**配置项 `cookie` > 插件 KV > 环境变量 `NETEASE_COOKIE`**。
登录态存 KV，重启不丢。设置 Cookie、登录和所有写操作仅管理员可用。

## 四、两种玩法

### A. 机器人建房（Linux / Docker 推荐）

```
/一起听 建房
```

返回房间号 + 一条官方分享链接 `https://st.music.163.com/listen-together/share/?songId=…&roomId=…&inviterId=…`，
发给对方，对方手机点开就进房。也可以 `/一起听 邀请 对方网易云ID` 发原生邀请卡片
（自建房的卡片有时不生效，所以失败时会自动回退成给链接）。

进房之后：

```
/一起听 加 晴天 周杰伦      # 房主搜索、加进房间并切过去
/一起听 暂停 / 继续 / 快进 90 / 下一首 / 上一首
/一起听 歌词               # 此刻唱到哪一句
/一起听 状态 / 房间 / 链接
/一起听 退出               # 走 end/v2，房间结束
```

房主模式下机器人就是房间里的「播放端」：每 3 秒一次心跳上报 `songId/playStatus/progress(ms)`，
播完自动切下一首。**它不发声**，声音在对方手机里。

重启不丢房间：房间状态写进 KV，插件启动时如果房间还活着会自动接管并恢复心跳。

### B. 别人建房，机器人加入

```
/一起听 加入 房间号 邀请人ID
```

这套走明文 `/api` 通道。客人只能匹配并切换房间现有歌曲，找不到时提示房主添加，不会尝试写入新歌。

### 出问题时

```
/一起听 诊断
```

会分层报告：登录态 → eapi 通道 → 当前房间 / 是否房主 → 本地房主状态。
哪一层坏了直接看得见，不用猜。

### 它知道自己在跟谁一起听

房间状态里除了歌，还带**陪听信息**：

```
🎧 一起听房间 68542d22…_1795975900
正在放：晴天 (原唱 周杰伦) — RyaVocal
▬▬▬▬▬▭▭▭▭▭▭▭ 1:56 / 4:30 · 播放中
👥 正在和 桃李晨曦 一起听          ← 有人；没人时显示「就我一个人在房间里」
```

字段：`together`（有没有第二个人）、`partnerId` / `partner.nickname`、`memberCount`、
`roomStatus`（`NOT_CONNECTED` → `CONNECTED`）、`anotherFollowStatus`（对方是否跟随）。

实现上有个细节：房主用的 `sync/playlist/get` **不含成员列表**，只有 `playCommand.anotherUid`；
要昵称得再查一次 `status/get`。所以这一项做成**按需查询**（只在 `/一起听 状态` 和被问到时查），
不塞进 3 秒心跳，否则每 3 秒白多一次请求。

## 五、两种用法：自然对话 / 指令

什么都不用记，直接说话就行。插件会把房间现状注入上下文，模型自己决定调哪个工具：

`你是「放首晴天」            → netease_together_play_song
「暂停一下」              → netease_together_control(pause)
「跳到 1 分 20 秒」        → netease_together_control(seek, 80)
「唱到哪句了」            → netease_together_current_lyric
「现在在听什么」          → netease_together_now
「开个房间一起听歌」      → netease_together_create
（直接甩一条分享链接）    → netease_together_join`

注入块长这样（每轮对话前自动加进系统提示，10 秒缓存）：

``n【网易云一起听·实时状态】
房间：d108e4b8…_1795979123（我是房主）
正在放：晴天 (原唱 周杰伦) — RyaVocal
进度：1:12 / 4:30（播放中）
陪听：桃李晨曦（uid 2138057558）正在和我一起听
房间剩余寿命：约 17 分钟（到期会自动换新房间）
``

不想让模型看到这些就把 inject_room_context 关掉，工具调用照旧。如果就是想打命令，指令表在下面。

## 六、指令表
```
账号
  /ncm cookie MUSIC_U=…; __csrf=…（管理员）
  /ncm 登录 手机号 密码        /ncm 扫码        /ncm 状态（管理员）

听歌
  /ncm 搜 关键字              /点歌 歌名 歌手
  /ncm 歌 ID                  /ncm 词 ID|歌名
  /ncm 评论 ID [页]            /ncm 评歌 ID 内容    （管理员）
  /ncm 歌单 [ID]              /ncm 推荐    /ncm 排行 [all]（管理员）
  /ncm 喜欢 ID                /ncm 私信 用户ID 内容 （管理员）
  /ncm 私信                   看私信会话（管理员）
  /ncm 私信 记录 用户ID       看私信和一起听记录（管理员）
  /ncm 音频 ID

一起听
  /一起听 建房                （纯 HTTP，任意平台）
  /一起听 链接                （自己房间的分享链接）
  /一起听 邀请 网易云ID
  /一起听 加入 房间号 邀请人ID
  /一起听 状态 | 房间 | 歌词
  /一起听 加|切 歌名|ID
  /一起听 删 歌曲ID           从房间歌单里删掉一首
  /一起听 清空                清空房间歌单
  /一起听 拖 歌曲ID 位置      把歌挪到第 N 位
  /一起听 模式 随机|顺序|单曲
  /一起听 红心                红心当前这首
  /一起听 暂停 | 继续 | 下一首 | 上一首 | 快进 秒
  /一起听 订阅 | 退订 | 退出
  /一起听 诊断
  /一起听 接管                （账号已在别的房间里时，强行接手那个房间）
```

## 七、LLM 工具

`enable_llm_tools` 打开后，大模型在正常对话里能自己调：

| 工具 | 作用 |
|---|---|
| `netease_search_music` | 搜歌，返回候选 + ID |
| `netease_get_lyric` | 按歌名/ID 取歌词 |
| `netease_together_now` | 房间现在放什么、放到第几秒、谁在陪听 |
| `netease_together_play_song` | 房主添加新歌；客人只切换房间已有歌曲 |
| `netease_together_control` | pause / resume / next / prev / **seek**（带秒数） |
| `netease_together_join` | 进别人的房间（吃分享链接或房间号+邀请人 ID） |
| `netease_together_create` | 建房并返回链接，可选直接放一首 |
| `netease_together_current_lyric` | 当前这一句 + 后面几句 |

所有网易云账号和房间写操作都固定仅管理员可用。私信、听歌历史、账号歌单、个性化推荐和账号状态也仅管理员可读。房主添加新歌走 eapi，客人点到房间列表外歌曲时会提示房主处理。

## 八、协议实现要点

### 两套通道，别混

| | 明文 `/api` | eapi `/eapi` |
|---|---|---|
| 地址 | `https://music.163.com/api/...` | `https://interface.music.163.com/eapi/...` |
| 表单 | 普通字段 + `csrf_token` | 只有一个 `params=`（AES 密文 hex） |
| 用来干 | 被邀请方进房、搜索、评论、私信、歌单 | **房主模式全部房间操作** |

eapi 报文：

```
path   = /api/listen/together/room/create
text   = json(payload + {header, e_r: true})
digest = md5("nobody" + path + "use" + text + "md5forencrypt")
data   = path + "-36cd479b6b5-" + text + "-36cd479b6b5-" + digest
params = AES-128-ECB(data, key="e82ckenh8dichen8").hex().upper()
```

响应多半也是密文，解出来才是 JSON。`eapi.py` 里就是这么写的，
生成结果与参考实现**逐字节一致**（已用 Node 双向互解验证）。

### 房主模式接口

```
POST /eapi/listen/together/room/create                 {refer?}            → roomInfo{roomId, creatorId, chatRoomId}
POST /eapi/listen/together/sync/playlist/get           {roomId}            → playlist + playCommand
POST /eapi/listen/together/sync/list/command/report    {roomId, playlistParam}
POST /eapi/listen/together/play/command/report         {roomId, commandInfo}
POST /eapi/listen/together/heartbeat                   {roomId, songId, playStatus, progress}
POST /eapi/listen/together/end/v2                      {roomId}
```

### 踩过的坑

1. **`commandInfo` / `playlistParam` 是「表单里塞一段 JSON 字符串」**，字段平铺到外层直接 400。
2. **`version` 语义两人份**：协议中的被邀请方 `ADD` 要把自己账号那项 +1；房主 `REPLACE` 直接用
   毫秒时间戳。复用服务器返回值 → 服务器 200 但另一端列表不动。客人新歌写入在目标服务端不可靠，
   插件不会调用该路径。
3. **先 `REPLACE` 改歌单、再发播放指令**：目标歌不在列表里直接 `GOTO` 是切不过去的。
4. **房主必须心跳**：停 3 秒房间就判失活（心跳响应里 `timeSpan: 30` 就是服务端给的宽限），
   这正是上游「纯 API 建不了可维持房间」的真正原因。
5. **进度单位是毫秒**（`heartbeat.progress`、`playCommand.progress`），内部算歌词按秒，边界在 `_normalize` 里转。
6. **服务端回声不能往回拽时钟**：心跳把 progress 写回服务端，再读快照会拿到「刚才那个值」，
   房主模式下只接受明显更靠后的进度（别人在手机上拖进度条）。

### 真机联调才知道的坑（2026-11 实测）

这几条不是看代码能看出来的，都是拿真号真手机跑出来的，写在这里省下一个人一天的试错：

1. **房间号不是纯数字**。自建房返回的是 `375045eb703eb0e9699ef6c25f764620_1795972160`
   这种 `hex_时间戳`，任何 `isdigit()` 校验都会直接把它判非法。校验要放宽成
   `[A-Za-z0-9_\-]{4,80}`。
2. **`appver` 太老会被 App 挡在门外**。伪装成 `8.10.90` 时，对方手机点链接后 100% 弹
   **「对方当前版本较低，需升级至最新版本才可以一起听歌」**，房间明明 `joinable: true`
   也进不去。改成 App Store 上的当前 iOS 版本（实测 `9.6.32` / `versioncode 906320`）
   立刻放行。UA 也要跟着改，否则 UA 说 9.0.90、header 说 8.10.90，自相矛盾。
   版本号会随官方更新过期，`/一起听 诊断` 里能一眼看到当前用的是哪个。
3. **房间歌单是两边共写的**。对方手机进房时，他本地的播放队列会**整批合进房间**——
   实测一次从 2 首变成 **219 首**。所以「加歌」绝不能拿本地缓存的列表去 `REPLACE`，
   必须**先读服务端最新列表、追加、再写回**，否则会把对方刚加的歌全冲掉。
4. **播放位置只有房主自己知道**。服务端的 `playCommand.progress` 只在发命令那一刻写一次，
   之后不会随时间增长。拿它当「现在播到哪」去发暂停，就会发成
   `PAUSE progress=0`——对方手机上表现为**暂停并跳回 0:00**。必须用房主本地时钟。
5. **`clientSeq` 是发令方的毫秒时间戳**，可以用它反推位置：`已播 ≈ 现在 - clientSeq/1000`。
   对方在手机上自己切歌时，服务端 progress 是 0，但命令已经过去若干秒，用这个反推才不会
   在我们下一次暂停时把他拽回开头。
6. **`anotherUid` 是「指令投递」的探针**。发一条播放指令后，如果这个字段立刻变成对方的
   uid，说明指令真的下发到他那一端了，不是只在服务器上改了个字段。
7. **官方 `share/` 链接和 `multishare/` 链接不是一回事**。`multi/landing/info/get` 查我们
   建的 NORMAL 双人房会返回 `roomStatus: EXPIRED`，那是协议不同，不是房间坏了。
   该发的是 `listen-together/share/?songId=…&roomId=…&inviterId=…`。
8. **原生邀请在房主模式下可用**：`invite/message/send` 返回 `{"result": true}`，
   可以直接把邀请卡片送进对方私信，比让人点链接更稳。

## 九、目录结构

```
astrbot_plugin_netease_together/
├── main.py            # Star 插件：指令路由 + LLM tools
├── ncm_client.py      # 异步 HTTP 客户端（明文 /api + eapi 双通道）
├── eapi.py            # eapi 加密实现（纯标准库 AES-128-ECB）
├── together.py        # 一起听引擎：房主模式 + 被邀请方模式、播放时钟、歌词定位
├── render.py          # 聊天文本渲染
├── cdp_bridge.py      # 可选：本机客户端 CDP（只在装了客户端的机器上用）
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
└── README.md
```

## 十、资源占用（Windows 实测，Python 3.13）

| 状态 | RSS | 说明 |
|---|---|---|
| 空解释器 | 25.1 MB | 基线 |
| 导入插件后 | 41.6 MB | **净增 16.5 MB**（aiohttp + 本插件模块） |
| 房主心跳运行中 | 43.7–44.3 MB | 再 +2 MB 运行态，**90 秒无增长，无泄漏** |
| 退出房间后 | 43.9 MB | 回到基线，内存不还也无所谓，不涨 |

| 指标 | 数值 |
|---|---|
| CPU（心跳中） | 0.47s / 31s ≈ **单核 1.5%**（纯 Python AES 的开销） |
| CPU（不在房间） | ≈ 0，没有轮询、没有定时器 |
| 单条心跳报文 | `params` 896 字节，POST body ≈ 904 字节，加头部约 **1.6 KB 上行 / 0.5 KB 下行** |
| 流量（挂满 24h） | 上行约 **45 MB/天**，下行约 **14 MB/天** |
| 每房间额外状态 | 几 KB（时钟 + 歌单 id 列表），与房间数线性、可忽略 |
| 音频缓冲 | **0**——机器人不播放声音，不下载任何音频 |

结论：1 核 1G 的小机器足够；512 MB 也能跑但贴着上限。AstrBot 本体一般 150–400 MB，
这个插件是其中很小的一块。歌词/歌曲元数据缓存有 300 条上限，长时间挂机不会越跑越大。


## 十、危险操作的权限

写操作固定仅管理员可用。旧配置字段 `write_admin_only` 保留用于配置兼容，不再关闭管理员校验。管理员判定顺序：

1. 平台角色是 admin / owner（群主、机器人管理员）
2. AstrBot 全局配置 `admins_id` 里的人
3. 插件配置 `admins` 里手填的账号 ID（一行一个，省得动全局配置）

这三条任意一条命中即可执行写操作；都不命中就拦下来，并提示如何配置管理员。
`Context.get_config()` 取不到时还会直读 `data/cmd_config.json` 兜底，容器里也能读到。

听歌历史、私信会话与记录、个人歌单、个性化推荐和账号状态在命令及 LLM 工具入口都只允许管理员查询。

> ⚠️ AstrBot 的硬约束：`@filter.llm_tool` 的 `Args` 里类型只能写
> `string / number / object / array / boolean`。写 `integer` 或 `int` 会让
> **整个插件导入失败**（日志：`不支持的参数类型：integer`）。
> `tests/test_tool_contract.py` 把这条钉死了。


### 问现状的三种说法（都直接回状态卡，不经过模型）

```
/一起听 状态
/一起听 现在放什么          ← 以前会被当成搜歌关键词，v1.6.6 起识别为状态
小璃看看一起听现在在听什么   ← 正则直连，不依赖模型是否愿意调工具
```

最后一条是硬需求：实测模型有时压根不调 `netease_together_now`，直接编一句
「刚放完《碎碎念》」。所以「一起听 + 问句」走确定性正则，不赌模型。

### 「我点了但房主没动」是真实状态

一起听里有一条命令会记录 `playCommand`，字段 `userId` 说明**这条命令是谁发的**。
如果是机器人发的、而房主是别人，房主手机不在前台时**不会执行**（实测 22 分钟没动）。
卡片会直接写明：

```
⚠️ 上面这条是我22 分钟前点的，房主端还没确认
　 房主那边应该还在放：曾经是情侣 (Live) — 梁博
　 手机把网易云切到前台，指令才会被执行
```

## 十一、真机验证记录（2026-11，双账号 + 官方 App）
不是 mock，是拿真号建真房、真手机点链接进去、真听：

| 项 | 结果 | 证据 |
|---|---|---|
| 纯 HTTP 建房 | ✅ | `roomId=5e0a96d7…_1795973088`，`creatorId` 是本人 |
| 心跳保活 | ✅ | 响应 `{"result":true,"timeSpan":30}`，`serverSeq` 持续递增 |
| 手机点链接进房 | ✅ | 服务端 `anotherUid` 从创建者翻成对方 uid（`2138057558`），房间人数 = 2 |
| 中途切歌 | ✅ | GOTO 后手机立刻换歌并从 0:00 起播，App 弹出切换提示 |
| 暂停 | ✅ | 手机确实停住（`progress=60870ms`、`PAUSE`） |
| 继续 | ✅ | 从暂停点接着走，不回 0 |
| 快进 | ✅ | `PROGRESS 45000` → 手机进度条跳到 0:45 |
| 往歌单里加歌 | ✅ | 219 首 → 220 首，新歌在列表末尾，随后 GOTO 成功 |
| 歌词定位 | ✅ | 输出当前句 + 后 5 句，带时间戳 |
| 退出房间 | ✅ | `end/v2` 后 `status/get` 里 `inRoom=false` |
| **房间能活过 30 分钟** | ✅ | 2 人在房，03:17:52 建房 → 04:02:54 仍在（45 分钟，`alive=True`）；同条件空房间 30 分钟整必死 |
| **读对方真实暂停位置** | ✅ | `playCommand.userId=2138057558 / PAUSE / progress=39725` → 状态显示「0:39 已暂停」，与手机一致 |
| **按 `serverSeq` 精确推算进度** | ✅ | `serverSeq` 是服务端受理那条命令的毫秒时间戳，播放中用 `progress + (now - serverSeq/1000)` 推算，误差在网络延迟级 |
| 一句话换首歌 | ✅ | 说「放首海阔天空 Beyond」→ 命中 Beyond 本人（翻唱被降权） |
| **真邀请链接进房** | ✅ | `roomId=8143513547…_1795983617`，`inRoom=true`、`CONNECTED`、成员 `[桃李晨曦, 在世界末日前死去]` |
| **进房自动对齐进度** | ✅ | 进房时房间在 15.1 秒，随即发出 `GOTO progress=15130`（`userId` 是机器人），没把对方拽回 0:00 |
| **进房后读进度不卡住** | ✅ | 修掉「guest 的 progress 是毫秒却没换算」的 bug，卡片从 `0:15` 变成跟得上的 `3:51 / 3:56` |
| **陪听识别（进房方视角）** | ✅ | `playlist/get` 没有成员表，合并 `status/get` 后正确显示「正在和 桃李晨曦 一起听」 |
| 指令层 14 项 | ✅ | `/一起听 状态 / 链接 / 歌词 / 诊断 / 暂停 / 继续 / 快进 / 加 / 下一首 / 房间` 全通 |
| 陪听感知 | ✅ | 3 秒内翻状态：`together=False → True`、`NOT_CONNECTED → CONNECTED`、昵称 `桃李晨曦`、人数 1→2 |
| **房间 30 分钟硬上限** | ✅ 已确认 | 从 02:27:28 起心跳 3 秒不断，第 30 分钟（02:57:32）`inRoom=False`，房间消失。心跳救不了 |
| Linux 全链路 | ✅ | WSL Ubuntu 22.04 / Python 3.10.12：AES FIPS-197 向量通过、三套测试 79 项全绿、真建房 + 心跳 + 加歌 + 退房 |

**一条挑不出来是谁干的**：歌放完自动切下一首，手机自己也会这么干，所以这一项无法单独证明是
机器人推的。真正的证据是**中途切歌**和**快进**——这两件手机自己绝不会做。

## 十二、限制与注意

- 声音在对方手机里放，机器人不发声；服务器不需要声卡。
- 官方 App 不会自动弹出你的自建房，要让对方**点你发的分享链接**，或者用 `/一起听 邀请 对方ID`
  发原生邀请卡片。
- 自建房是 NORMAL 双人房；`multishare` 那套多人房链接查它会显示「已过期」，属于协议不同。
- 版权/地区限制的歌拿不到音源，但房间里照样能过——影响的是「谁出声」，不影响房间控制。
  `/一起听 加` 现在会先查一次音源，取不到就在回复前面挂一句警告。
- 网易云对高频请求有风控：自动播报轮询别小于 15 秒；VPS 与常用登录 IP 差异过大可能掉登录。
- 伪装版本号会随官方更新而过期。配置项 `client_appver` / `client_versioncode` / `client_osver`
  可以直接改，不用动代码；`/一起听 诊断` 会显示当前用的值。
- Cookie 是账号凭证：只存本地 KV / 配置文件，别贴群、别提交仓库。
- 扫码登录很可能触发异地风控，机器上第一次登录建议直接用 `cookie` 填 MUSIC_U。

### 已知边界（都做了处理，但要知道）

| 情况 | 现在的行为 |
|---|---|
| **手机端暂停不上报**（已修正认知） | 之前以为手机暂停不上报，实测是**上报的**：`playCommand.userId` 是对方、`playStatus=PAUSE`、`progress` 就是精确暂停位置（例：`39725` = 0:39）。当初读成 `PLAY`，是因为机器人自己的「自动续播」用 PLAY 命令把这条记录覆盖了。现在：①自动续播默认关闭；②状态一律以 `playCommand` 为准 |
| **房间 30 分钟不是上限** | 实测：房间里**有人一起听**时活到 45 分钟仍然正常（`人数=2`、`CONNECTED`）；只有在**没人进房**的空房间里，第 30 分钟整会被服务端清掉，心跳救不了。所以 `room_max_age` 只对空房间生效，有人在听不换房 |
| **一起听房内聊天读不到** | 房间返回里虽然有 `chatRoomId`，但 `listen/together/*` 下十几个聊天路径全 404——房内聊天走的是云信 IM 长连接，不走 eapi。替代方案：私信（`/ncm 私信`）可读可发，一起听的邀请卡和「我们一起听了 X 分钟」记录都在私信里，`/ncm 私信 记录 用户ID` 直接当历史用 |
| 房间被服务端结束（心跳断 > 30 秒 / 被顶掉） | 心跳连续失败 5 次即判定失效；`/一起听 状态` 直说「房间已结束」；`auto_recreate_room` 开会自动重建并把新链接推给订阅者 |
| 同一账号被两个实例同时使用 | `/一起听 建房` 发现账号已在别的房间里会**拒绝接管**，提示用 `/一起听 接管` 显式确认，避免两边互相踢 |
| 对方把进度条往回拖 | 只要出现新的播放命令（`clientSeq` 变化）且偏差 > 3 秒，两个方向都采纳 |
| 两边同时改歌单 | 写入后回读校验，被覆盖会自动补写（最多重试 2 次） |
| 客人点房间外歌曲 | 提示房主添加；客人写入新歌的接口不可靠，因此客人只切换房间已有歌曲 |
| 对方进房 / 离开 | 开了 `/一起听 订阅` 会播报「XX 进来一起听了」/「对方离开了房间」 |
| VIP / 无音源 | 加歌时先查音源，取不到就在回复里提前警告 |

## 十三、许可

上游 `netease-listen-together-mcp` 为 MIT；本插件沿用 MIT，并保留上游能力来源说明。
房主模式（eapi 通道 + 心跳 + 分享链接）的协议细节参考了
[`scp427/lt-cli`](https://github.com/scp427/lt-cli) 与
[`tabidachinokaze/music-party`](https://github.com/tabidachinokaze/music-party) 的实测结论。
