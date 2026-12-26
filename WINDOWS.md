# Windows Server 安装与运维

本插件随 AstrBot 启动。已有 AstrBot 的服务器只需重载插件，无需另开端口、安装网易云客户端或设置远程桌面保活。请使用能访问网易云接口的网络。音频由进房的手机播放。

## 安装或更新

1. 在 AstrBot 后台停用旧插件。保留原 AstrBot 数据目录和插件名，不要同时运行两个版本。
2. 下载 [v2.4.1 源码 ZIP](https://github.com/taolicx/astrbot_plugin_netease_together/archive/refs/tags/v2.4.1.zip)，私有仓库需要先登录。可在 WebUI 上传，或解压到 AstrBot 根目录下的 `data\plugins\astrbot_plugin_netease_together`。确认该目录直接包含 `main.py` 和 `metadata.yaml`，避免多套一层版本目录。
3. 使用启动 AstrBot 的同一个 Python 安装依赖。以下示例假定为源码部署，路径请换成实际目录。整合包用它自带的依赖管理入口或解释器。

```powershell
Set-Location 'D:\AstrBot'
& .\.venv\Scripts\python.exe -m pip install -r .\data\plugins\astrbot_plugin_netease_together\requirements.txt
& .\.venv\Scripts\python.exe -c "import aiohttp, qrcode, PIL; print('OK')"
```

4. 在 WebUI 启用插件。管理员私聊依次发送 `/ncm 扫码`、`/ncm 状态`、`/一起听 诊断`、`/一起听 建房`。另一账号用手机进房后播放一首歌，约两轮采样后查 `/一起听 记忆`。升级旧房间的操作见 [README](README.md)。

从 v2.4.0 升级时继续使用原数据目录。若使用 AstrBotLauncher，保留启动器的现有启动方式，避免重复注册任务。管理员私聊的 `/一起听 诊断` 会报告是否检测到聊天室编号。当前版本的 AI 陪听消息仍在绑定会话中发送，无需安装聊天 SDK。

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
