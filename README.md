# SchoolWeb AutoConnect

[![Release](https://img.shields.io/github/v/release/impecme/SchoolWeb-AutoConnect)](https://github.com/impecme/SchoolWeb-AutoConnect/releases/latest)
[![License](https://img.shields.io/github/license/impecme/SchoolWeb-AutoConnect)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)](#)

面向 Windows 10/11 的校园网 ePortal 自动连接工具。登录 Windows 后，程序在后台等待网络就绪，发现学校认证页时自动登录。需要验证码或处理账户问题时，会提示原因并打开一次学校门户。手动完成后，监控会继续检查连接。

本工具针对湖北工业大学校园网开发。安装时可以设置门户地址及运营商。

## 下载与安装

完整解压 Windows ZIP，然后双击 **`install_one_click.cmd`**。`SchoolWebAutoConnect.exe` 会从同一目录读取运行库 `_internal` 和清单 `runtime-manifest.json`。首次安装时选择已开通的线路，填写与网页登录时相同的账号和密码。升级会沿用本机配置，安装成功后可以移动或删除解压目录。已发布版本可从 [GitHub Releases](https://github.com/impecme/SchoolWeb-AutoConnect/releases/latest) 下载。

发布包没有数字签名，Windows 首次运行时可能显示安全提醒。请只从本仓库 Release 下载，并使用同页提供的 SHA-256 文件校验完整性。

有关未签名程序、官方来源、校验值边界和凭据保护的说明，请阅读 [SECURITY.md](SECURITY.md)。

## 使用

### 选择和切换上网线路

首次安装时，湖北工业大学用户可在“门户地址”处按回车，然后按下表输入编号。也可以输入中文名称或服务代码。

| 编号 | 线路 | 学校门户服务代码 |
|---|---|---|
| 1 | 移动 | `YD` |
| 2 | 电信 | `DX` |
| 3 | 联通 | `LT` |
| 4 | 校园网 | `default` |

**已经安装的用户**可以双击解压目录中的 **`switch_service_one_click.cmd`**，选择新线路。程序会保留账号、密码和其他配置，重新加载监控。直接按回车可以取消。当前已联网时不会强制下线，新线路在下次认证时生效。需要同时更换账号时请用 `configure_one_click.cmd` 重新配置，再运行安装脚本。

首次安装时按回车或输入 `0` 代表自动使用登录页预选或默认服务。学校门户目前的默认服务是校园网。自动模式无法从账号判断绑定的运营商，运营商用户请明确选择 1、2 或 3。程序只向门户提交选中的服务，找不到该服务或选项冲突时不会轮流试登。输入 `5` 可指定其他门户的自定义服务。

也可在解压目录运行 `.\SchoolWebAutoConnect.exe install --choose-service` 打开菜单，或用 `.\SchoolWebAutoConnect.exe install --service LT` 直接选择联通。参数可换为表中的任一代码、中文名或 `auto`。

### 托盘状态与手动重连

启动监控后，Windows 通知区域会显示一个带三格信号的图标。悬停查看当前状态，右键打开菜单。如果图标被折叠，可以点任务栏右下角的向上箭头。

- 绿色表示已联网，蓝色表示检查或登录中，橙色表示等待联网确认，灰色表示等待接入或已暂停。紫色提示需要人工处理，红色提示检查或认证遇到问题。
- **立即重连** 会唤醒现有监控并重新检查。已在线时维持当前连接，发现校园网登录页时按需认证。门户要求验证码或账号处理时，点击此项可重新打开登录页。
- **弱信号或故障时自动切换接入点** 可单独勾选或取消，选择在重启后保留。关闭此项不会停止校园网认证。
- **查看日志** 会打开当前监控使用的日志，方便核对连接时间和结果。

### 手动停止或停用

| 目的 | 右键托盘图标 | 解压目录中的脚本 | 命令行 |
| --- | --- | --- | --- |
| 本次停止，保留原开机设置 | 退出监控（下次登录恢复） | `stop_one_click.cmd` | `SchoolWebAutoConnect.exe stop` |
| 停止并取消以后自动启动 | 停用并取消开机启动 | `disable_one_click.cmd` | `SchoolWebAutoConnect.exe disable` |

两种操作都保留程序、配置和日志。退出时已发出的请求可能需要几秒收尾。停止后监控不再探测、登录或重连 Wi-Fi，当前网络保持原状。停用会移除本程序的登录任务及启动文件夹入口。如果取消启动失败，程序会提示原因。要恢复监控和开机启动，可再次双击 `install_one_click.cmd`。

### 已连上 Wi-Fi 但无法上网

虚拟隧道接口或地址新增、移除时，程序会立即复查物理网卡。DNS 查询与建立连接共用超时预算。连续无法判断网络状态时，前几轮分别等待 2、5、10 秒再查，之后最多等待 15 秒。校内外全面不可达时，前 90 秒的额外等待最多为 5 秒。等待间隔不含探测耗时，登录失败的重试策略单独计算。

使用默认湖北工业大学门户和探测地址时，若同一校园 Wi-Fi 连续至少 3 轮、首末两轮相隔至少 20 秒均无法访问校内门户、学校发现入口和主备外网探测地址，监控会优先尝试下方已启用的接入点切换。未启用切换或找不到合适目标时，原有的重连策略仍可生效。程序先复核路由、网卡、网络名称及 Windows 已保存的无线配置。一次持续故障中只尝试一次断开。Windows 未接受连接或首次连接未建立时，程序可在网卡空闲时补发一次连接请求。

校内门户可访问、仅 DNS 失败、已有登录页、等待验证码或有线接入时，不会触发此操作。监控不会修改代理、系统 DNS 或无线配置。若希望关闭无线重连，可在本机配置中设置 `"auto_reconnect_wifi": false` 后重新运行安装脚本，自动认证仍然有效。

从 v0.2.9 起，监控还会核对 IPv4 默认路由、学校发现入口和门户的出站网卡。只要其中一项指向其他网卡（例如代理的 TUN 或 VPN）或无法确认，就跳过强制断开，清零强制重连的故障计数。路由恢复后，程序会重新累积故障轮次。

### 掉线诊断与恢复（v0.2.11）

无线网络、IPv4 地址或隧道发生变化时，监控在当前发现请求结束后丢弃过期结果，重新检查连接。旧页面不会用于登录。无线断开、已联网后失去地址或校内外全面不可达时，恢复联网后依次等待 5、15、30 秒复查，再回到正常间隔。每次等待不超过配置的检查间隔。

日志记录网络变化类型、异常探测各阶段耗时和恢复复核结果。开启弱信号切换时，故障记录还包括可读取的信道、信号及上次样本的时间差。新增记录不保存接入点地址、网页内容或登录参数。日志中的恢复耗时从首次异常探测开始计算，不能当成整个断网时长。TUN 路由提示只说明程序跳过了强制断开，无法据此认定代理造成掉线。

### 弱信号或故障时自动切换接入点（v0.2.12）

首次安装默认关闭，升级沿用原来的弱信号切换开关。右键托盘勾选即可，也可运行 `SchoolWebAutoConnect.exe roam-on`。用 `roam-status` 查看开关，`roam-off` 同时关闭两种接入点切换。偏好单独保存在配置旁的 `config.json.roaming`，不会改写账号、密码或运营商。若需同时关闭强制重连，请将 `auto_reconnect_wifi` 设为 `false` 并重启监控。

仅在默认校园门户和受支持的校园 Wi-Fi 上运行。在线期间约每 10 秒读取一次信号，不增加正常的网页探测频率。

- **弱信号切换**要求同一接入点连续至少 3 次、持续至少 20 秒不高于 −75 dBm，且候选信号改善至少 12 dB。优先选择 5 GHz，已连接 5 GHz 时不会主动降到 2.4 GHz。
- **故障切换**适用于信号较强却无法联网的情况。同一物理网卡、地址和接入点连续至少 3 轮默认校内外探测全部失败，首末轮相隔至少 20 秒后，再通过该 WLAN 的 IPv4 地址直连校园门户的 TCP 端口。只有直连也超时才尝试其他 5 GHz 接入点，此时不要求信号增强。开启 TUN 时也可复核和切换，仍禁止在路由经过其他网卡时强制断开。仅 DNS、代理节点或个别网站失败，已发现登录页、等待认证确认或人工处理时，不会触发故障切换。
- **避让和频率限制**。故障复核超时的接入点在本次监控的内存中避让 30 分钟，两种切换都跳过它。程序不把接入点地址写入文件，也不阻止 Windows 自行漫游。最多每分钟发起一次扫描。候选记录须在 15 秒内出现，信号至少 −67 dBm，并匹配当前校园网名称和加密状态。自动切换请求与强制重连共用 15 分钟冷却，重启后仍有效。

程序通过 Windows 已保存的配置请求指定接入点，不先断开 Wi-Fi。切换可能短暂影响连接，Windows 或驱动也可能忽略请求。请在日志中区分“已请求”和联网复核后的“已确认”。扫描只能确认候选的无线信号，不能保证该接入点能上网。程序不修改无线配置、代理、路由或 DNS。

当目标经过隧道，且物理网卡和隧道都开启了 IPv4 转发时，监控会跳过有回环风险的连接，并在后续检查时复核。程序不会改写系统转发、路由、代理或 DNS 设置。如果退出监控后仍无法上网，可保留系统代理，临时关闭 TUN 做对照。

### 安装和升级

源码运行只依赖 Python 标准库；正式发布包使用 Python 3.13 构建，目标电脑无需安装 Python。

```powershell
cd D:\projectbuilding\SchoolWeb_Autoconnect
python autoconnect.py setup
python autoconnect.py check
python autoconnect.py login
python autoconnect.py install
```

`setup` 把配置保存到当前 Windows 用户的 `%LOCALAPPDATA%\SchoolWebAutoConnect\config.json`，密码由 Windows DPAPI 加密。打包版执行 `install` 时将程序复制到 `%LOCALAPPDATA%\SchoolWebAutoConnect\app\<版本>\SchoolWebAutoConnect.exe`，启动新版监控后注册任务计划或当前用户的“启动”文件夹入口。已有配置可以直接用于升级。

新版监控启动并成功注册开机入口后，安装器会在本机 `app` 目录保留当前版和最近一个可验证的旧版，便于回滚。更早且通过校验的安装目录会移入 Windows 回收站。正在使用、包含额外文件或无法确认来源的目录会跳过，配置和日志保留在原位置。

后台监控使用单实例锁。Windows 登录任务按正常优先级运行。由登录任务启动的监控异常退出时，启动脚本每隔 1 分钟尝试恢复一次，最多重试 3 次。任务启动失败时由 Windows 任务计划程序负责重试。日志保存在 `%LOCALAPPDATA%\SchoolWebAutoConnect\schoolnet_autoconnect.log`，每个文件最大 1 MiB，保留 3 个备份。

Windows 登录后立即检查校园网。程序会在无线网络连接变化、物理网卡或 IPv4 地址变化、系统唤醒时提前复查并重置网络重试间隔。若 Wi-Fi 还在获取地址，默认前 20 秒每秒检查一次链路，之后每 5 秒检查一次。`startup_delay_seconds` 设置快速检查的时长。程序同时保留定时检查，默认间隔 60 秒。若 Windows 拒绝注册任务，安装程序会说明已回退到启动文件夹，该入口由资源管理器启动。

常用命令：

```powershell
python autoconnect.py check       # 只检查网络，不登录
python autoconnect.py login       # 登录一次并验证网络
python autoconnect.py watch       # 前台持续监测
python autoconnect.py uninstall   # 删除程序和开机入口，保留配置与日志
```

## 配置说明

`campus_ssids` 控制 Wi-Fi 名称匹配。有线网络继续按门户与实际联网状态判断。

- 缺省或 `null` 时，湖北工业大学默认门户自动识别 `iHBUT`、`I HBUT` 和 `IHBUT`。其他门户沿用原有探测方式。
- 设置如 `["iHBUT", "校园网"]` 的列表可指定允许的无线网，名称区分大小写和空格。空列表 `[]` 可关闭名称筛选。编辑本机配置后重新运行一键安装以加载设置。
- 接入列表以外的无线网时，监控暂停探测和登录。Windows 无法提供当前 Wi-Fi 名称时，程序会显示提示并等待重试。若持续遇到此提示，可检查 Windows 的位置权限。[微软关于 Wi-Fi 接口权限的说明](https://learn.microsoft.com/en-us/windows/win32/nativewifi/wi-fi-access-location-changes)

`config.example.json` 是不含账号密码的模板。`service` 可填写 `YD`、`DX`、`LT`、`default`、`auto` 或用户所在门户的服务名。程序会读取 `pageInfo`，匹配后使用门户实际返回的内部值。菜单编号仅用于交互选择。如果自动识别不到未登录页面，可以把未登录时浏览器地址栏中的完整地址填入 `login_url`。

`password_encrypt` 支持：

- `auto`：读取登录页的 `passwordEncrypt` 配置；
- `false`：按明文表单字段提交；
- `true`：按 ePortal 页面使用的 RSA 格式加密，必要时填写 `public_key_exponent` 和 `public_key_modulus`。

v0.2.3 按学校网页登录按钮使用的顺序处理密码和接入标识。升级时可直接使用原来的账号和运营商配置。

门户要求验证码、拒绝账号密码或提示运营商问题时，监控会暂停提交并打开一次登录页。门户同时列出多个可能原因时，请按网页提示核对。日志中的“门户已受理认证”和“自动认证成功，联网复核通过”分别记录自动提交获受理和恢复联网。人工提示之后恢复联网会单独记录为“等待人工处理期间检测到网络已在线”。

Windows 连接校园 Wi-Fi 或有线网络后，程序通过物理网卡访问学校发现入口 `http://1.1.1.1/`。发现有效登录页就开始认证，随后经同一网卡复核联网。门户受理后最多等待 30 秒确认，超时后清理会话并重新探测。只有再次从实时发现入口取得可信登录页时才会补交一次。若仍要求登录，程序会提示人工处理。

默认校园配置下，微软联网探测遇到临时故障时，程序会尝试通过同一网卡匿名访问 `http://www.msftncsi.com/ncsi.txt`，核对完整响应正文。`backup_probe_url` 设为空字符串可关闭备用探测。自定义探测地址继续使用原配置，若明确需要 HTTP 204，可将 `probe_expected_body` 设为空字符串。首次无法判断联网状态时，程序会在 2 秒后复查，连续失败后才记录警告并逐步延长重试间隔。

排查开机问题时，在日志中依次查看“开始监测校园网”“校园网探测使用”和“首轮检查完成”。“网络在线（本轮未提交认证）”表示当时已经能上网。自动重连会另有“向配置的门户提交认证”“门户已受理认证”和“自动认证成功，联网复核通过”三条记录。

认证请求直接访问 `portal_base_url` 配置的协议、主机和端口。程序仅对可识别并带有接入参数的用户登录页提交凭据。

## 测试

测试使用本地桩数据，不会访问真实校园网，也不会提交认证请求：

```powershell
python -m unittest discover -s tests -v
```

## 参考项目

实现思路参考了公开的校园网自动认证项目，但没有复制其账号密码或运行配置：

- [cuit-edu-cn/ruijie-auto-login](https://github.com/cuit-edu-cn/ruijie-auto-login)
- [OpenCUMT/AutoPortal](https://github.com/OpenCUMT/AutoPortal)
- [RManLuo/srun_auto_login](https://github.com/RManLuo/srun_auto_login)
- [湖北工业大学 campus-net-auth](https://github.com/Origin-XiChen/campus-net-auth) 提供了短超时探测和登录后联网复核的同校参考。

如需复用第三方代码，应继续核对对应仓库的 `LICENSE` 和当前版本兼容性。

## 构建一键发布包

构建机使用 Python 3.13，并通过 `requirements-build.txt` 固定 PyInstaller 版本：

```powershell
python -m pip install -r .\requirements-build.txt
.\build_release.ps1 -PythonExe (Get-Command python.exe).Source
```

脚本会生成 `release` 目录、对应版本的 Windows ZIP 和 `.sha256` 校验文件。需要修改账号密码时双击 `configure_one_click.cmd`，再运行一键安装让监控载入新配置。卸载时双击 `uninstall_one_click.cmd`。

## 作者与许可证

维护者：[impecme](https://github.com/impecme)

本项目使用 [MIT License](LICENSE)。提交公开 Issue 时请勿附带校园网密码、DPAPI 密文、完整配置文件或包含个人信息的日志。
