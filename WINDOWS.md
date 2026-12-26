# Windows Server 安装与运维

本插件随 AstrBot 启动。已有 AstrBot 的服务器只需重载插件，无需另开端口、安装网易云客户端或设置远程桌面保活。请使用能访问网易云接口的网络。音频由进房的手机播放。

## 安装或更新

1. 在 AstrBot 后台停用旧插件。保留原 AstrBot 数据目录和插件名，不要同时运行两个版本。
2. 下载 [v2.7.0 Windows x64 专用包](https://github.com/taolicx/astrbot_plugin_netease_together/releases/download/v2.7.0/astrbot_plugin_netease_together-v2.7.0-windows-x64.zip) 或 [标准包](https://github.com/taolicx/astrbot_plugin_netease_together/releases/download/v2.7.0/astrbot_plugin_netease_together-v2.7.0.zip)，只安装一个版本。可在 WebUI 上传，或解压到 AstrBot 根目录下的 `data\plugins\astrbot_plugin_netease_together`。确认该目录直接包含 `main.py` 和 `metadata.yaml`，避免多套一层版本目录。
3. 使用启动 AstrBot 的同一个 Python 安装依赖。以下示例假定为源码部署，路径请换成实际目录。整合包用它自带的依赖管理入口或解释器。

```powershell
Set-Location 'D:\AstrBot'
& .\.venv\Scripts\python.exe -m pip install -r .\data\plugins\astrbot_plugin_netease_together\requirements.txt
& .\.venv\Scripts\python.exe -c "import aiohttp, qrcode, PIL; print('OK')"
```

4. 在 WebUI 启用插件。管理员私聊发送 `/ncm 状态`，只有未登录时才需 `/ncm 扫码`。用 `/一起听 诊断` 查看版本、绑定和心跳，当前没有房间时再发 `/一起听 建房`。另一账号用手机进房后播放一首歌，约两轮采样后查 `/一起听 记忆`。升级旧房间的操作见 [README](README.md)。

从 v2.4.x、v2.5.x 或 v2.6.x 升级时保留原数据目录。AstrBotLauncher 沿用已有启动方式。没有开启原生聊天时，插件仍可使用原来的 HTTP 一起听与 QQ 陪听。

### 共享私聊人设与后台记录

推荐 AstrBot 4.29.4。保留原插件名、AstrBot 数据和 KV，升级后检查 `/ncm 状态`，无须覆盖 Cookie 或重新设置启动任务。请先告知听友后台默认会保存房间文字。

1. 管理员在 QQ 私聊发 `/一起听 聊天 自检`、`/一起听 聊天 双通道`，再用 `/一起听 建房` 获取文字链接。用 `/一起听 聊天 状态` 确认双方已连接。
2. 客户在自己的 QQ 私聊发 `/一起听 绑定`。在网易云一起听聊天里发 `绑定 八位码`，用实际收到的 8 位数字替换“八位码”。
3. 客户在原 QQ 发 `/一起听 绑定状态` 核对尾号，再发 `/一起听 确认绑定`。以后换房、重连、重启自动识别。需要解除时在本人 QQ 发 `/一起听 解绑`。
4. 用 QQ 告诉机器人一个称呼，切到网易云问称呼，再回 QQ 询问刚才的话题。换另一位客户后核对会话、记忆与当前房间控制权。

在 WebUI 的「聊天」中查看「网易云一起听 · 听友 …」。切换到双通道不会清除已有会话。只在原生房间回发聊天，配置项 `chat_save_history` 可关闭以后的后台记录副本。人设与工具的可用性取决于原私聊所选模型、人格和权限。详见 [共享说明](README.md#让网易云和-qq-使用同一段对话)。

### 排查 488

若手机提示异常断开，在管理员私聊发 `/一起听 进房检测`，请听友在 30 秒内进房，再发 `/一起听 检测结果`。收到 488 后先查看 `/一起听 诊断`。如果显示「重试中」，无需重复建房。若确认旧房已失效，开启自动重建的实例会在复核后尝试重建并把新链接发给原会话。手机需打开新链接。请勿让本机测试和云端同时使用同一个网易云账号维持房间。

## 验证当前歌词

在原私聊发 `/一起听 诊断` 确认版本为 v2.7.0。选择有同步歌词的歌曲，在网易云房间发「现在唱到哪句了」，播放位置变化后再问一次。可在原私聊通过 `/一起听 歌词` 交叉检查。房间进度可能落后于手机画面。若模型只看到歌曲信息，请检查 `inject_room_context` 和人设工具权限。实时定位使用已有 HTTP 接口，无需在云服务器上配置播放器或声卡。

## 安装网易云原生聊天

**Windows x64 专用包已带运行组件。** 管理员私聊发 `/一起听 聊天 自检`，通过后跳过本节安装脚本。标准包用户按以下步骤安装。

适用于 Windows Server 2019 或以上 x64，使用系统的 PowerShell 5.1 或 PowerShell 7、`tar.exe`。无需另装网易云桌面客户端，无需开放入站端口。首次安装前请先停用旧插件，使用可写入插件目录的账号。

1. 解压或通过 AstrBot 上传插件后，进入插件的 `native_chat` 目录。以该目录为工作目录打开 PowerShell，运行以下两行。

```powershell
.\install-windows.ps1
.\install-windows.ps1 -CheckOnly
```

脚本从 nodejs.org 下载并校验 Node.js 22.24.0 x64 压缩包，用锁定依赖安装 node-nim 10.10.13，再由其官方下载器获取 Windows 原生 SDK。安装位置为当前目录的 `runtime` 和 `node_modules`。已有系统 Node.js、PATH 和开机任务不变。检查成功会显示 `SDK initialized offline`。如网络受限，可在另一台可联网的 Windows x64 机器安装，再复制完整的 `native_chat` 目录。已有对应官方压缩包时可传入 `-NodeArchive 'D:\Downloads\node-v22.24.0-win-x64.zip'`。覆盖升级若丢失组件请重跑安装脚本。

2. 在 AstrBot 启用插件。管理员私聊先发 `/一起听 聊天 自检`，再发 `/一起听 聊天 网易云` 或 `/一起听 聊天 双通道`。默认保持 QQ，插件不会因安装组件就开始读写房间消息。
3. 机器人和手机各用一个网易云账号进同一好友房间。等一次成员检查，再发 `/一起听 聊天 状态`。连接完成后，在 App 聊天框发「状态」「你喜欢这首歌吗」「下一首想听 歌名」。发送状态有回复、模型可以聊天、队列更新分别验证三个环节。
4. 要停用原生聊天，管理员私聊发 `/一起听 聊天 QQ`。卸载、登出与换房也会停止旧进程。

### 排查

- SDK 初始化失败时检查 VC++ x64 运行库、运行账号读写权限和网络，确认能访问 nodejs.org、registry.npmjs.org 和网易云信下载服务。指定可执行文件请用 `chat_node_path`，不要填目录。SDK 使用自己的网络连接。
- 卡在等待状态时，检查两人是否在同一个好友房间、`chat_peer_ids` 是否填了正确的网易云用户 ID，以及 `/一起听 诊断` 是否能检测到聊天室编号。确认系统时间准确。进房失败会退避重试，也可手动发 `/一起听 聊天 重连`。
- 「状态」能回复但闲聊没回复时，检查绑定会话的模型设置、`chat_auto_reply` 和诊断中的消息计数。切换到 QQ 不会自动补发曾经未确认的房间文字。

## 服务账号和字体

- 插件在 AstrBot 的插件数据目录创建 `room.lock` 和 `media`。可在 `data_dir` 设置专用可写绝对路径。多个实例指向同一目录时第二个实例不能启动。锁由操作系统在退出后释放，不需要删文件。不同目录或机器不共享锁，请勿让多个机器人同时登录同一个网易云账号。
- 图片用随机文件名，登录二维码约 10 分钟、邀请卡约 1 小时后清理，清理周期 5 分钟。只清理插件目录中符合命名格式的文件。旧版系统临时目录的文件不自动删除。
- 优先在 `font_path` 指定可用的中文字体文件。默认检测系统的微软雅黑、黑体、宋体和 Noto CJK 等。精简系统无字体时会退回邀请链接。服务账号需要能读到字体和图片。必要时为所有用户安装中文字体。
- `client_path` 留空。代理只在确有需要时填写 `http_proxy`。配置、数据库及备份可能持有登录信息，限制其读取权限。

## 可选的开机启动与崩溃重启

仅用于能够在根目录通过 `python.exe main.py` 启动的 AstrBot 源码部署。已经有 Windows 服务、面板托管或容器重启策略时沿用原方式。此脚本注册的是整个 AstrBot。它不会自动安装，也不会修改现有计划任务。

使用系统内置 Local Service（SID S-1-5-19）运行。先确保该账号可以读取 Python、依赖和项目，可以写入 AstrBot 数据目录、日志和插件数据目录。若当前环境依赖管理员个人目录、用户环境变量、映射盘或桌面 QQ，请使用已有的适配器服务和符合部署环境的运行账号。不要让手动启动的旧进程和任务同时运行。

在管理员 Windows PowerShell 中预览任务，再按需注册。

```powershell
$rootPath = 'D:\AstrBot'
$pythonPath = Join-Path $rootPath '.venv\Scripts\python.exe'
$scriptPath = Join-Path $rootPath 'data\plugins\astrbot_plugin_netease_together\windows-startup.ps1'
& $scriptPath -AstrBotRoot $rootPath -PythonExe $pythonPath
& $scriptPath -AstrBotRoot $rootPath -PythonExe $pythonPath -Install
```

默认任务名为 `AstrBot-Netease`。系统启动时运行，失败后每分钟重试一次，最多 10 次，禁止并发启动，无三天执行时限。任务计划程序只会对进程失败重试，不能检测进程内部卡死。

```powershell
Start-ScheduledTask -TaskName 'AstrBot-Netease'
Get-ScheduledTaskInfo -TaskName 'AstrBot-Netease'
```

若需撤销，先停止该任务再删除注册。

```powershell
Stop-ScheduledTask -TaskName 'AstrBot-Netease'
Unregister-ScheduledTask -TaskName 'AstrBot-Netease'
```

## 验收

检查手机扫码、主动发消息、加入房间、播放控制、连续陪听超过 28 分钟、短时断网后恢复、退出后不会自动重建。重启 AstrBot 后，应只恢复本人账号的有效自建房。没有可用聊天模型时，指令和本地记忆仍可使用。
