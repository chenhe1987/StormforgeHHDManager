# 疾风知硬盘柜管理程序 (JiFengZhi HDD Manager)

[![Gitee Release](https://img.shields.io/badge/Gitee-Download-red)](https://gitee.com/stormforge/JiFengZhiHDDManager/releases)
[![GitHub Release](https://img.shields.io/badge/GitHub-Download-blue)](https://github.com/chenhe1987/StormforgeHHDManager/releases)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

## 📥 下载与安装 (Download & Install)

**方式一：直接下载成品 (推荐)**

两个站点同步发布，内容一致，就近选择：

- Gitee（主站）：<https://gitee.com/stormforge/JiFengZhiHDDManager/releases>
- GitHub（镜像）：<https://github.com/chenhe1987/StormforgeHHDManager/releases>

1.  打开上面任一发行版页面（Releases）。
2.  下载 `Stormforge_DiskManager_v1.3.93.zip`。
3.  完整解压到内置硬盘的固定目录，保留 `_internal` 文件夹。
4.  退出旧版，右键以**管理员身份运行** `Stormforge_DiskManager_v1.3.93.exe`，勾选需要“纳入管理”的硬盘。

v1.3.93 新增**「重新识别盘位」**按钮：安全弹出后把硬盘**插回同一盘位**，Windows 因为已卸载该盘位
的 USB 桥节点、又检测不到总线变化，所以既不重建设备也不发设备事件——表现为"插了盘却认不到"。
点这个按钮会定位该盘位所属的 USB 集线器并做同步深度重枚举（失败时回退到全局总线扫描），
随后自动解除"已弹出/隔离"屏蔽并刷新列表。只做设备重枚举，不读盘、不唤醒休眠盘。
技术原则见 `docs/TECH_NOTES_弹出休眠机制.md` §17 与修改红线 16–30 条。

**方式二：源码运行**
```bash
git clone https://gitee.com/stormforge/JiFengZhiHDDManager.git
cd JiFengZhiHDDManager
pip install -r requirements.txt
python main.py
```

---

## 1. 项目概述 (Project Overview)
本项目是一个专为 Windows 平台设计的硬盘柜管理工具，专门针对 **ASM2074 (USB 3.0 Hub)** + **ASM1153E (USB-SATA Bridge)** 芯片方案的硬盘柜。
主要功能包括硬盘健康监控 (SMART)、系统文件系统错误监控、异常弹窗报警、硬盘休眠管理以及**安全停转弹出 (Safe Spin-down & Eject)** 功能。

### 1.1 核心目标
- **数据安全**: 在断电/拔出前确保磁头归位并停止盘片旋转。
- **静默守护**: 极低频次的 SMART 检测，避免打扰硬盘休眠。
- **实时监控**: 通过系统日志及时发现 NTFS/ReFS 文件系统错误。
- **用户友好**: 托盘运行，异常时弹窗打断，可视化管理。

---

## 2. 技术栈 (Tech Stack)

为了兼顾底层硬件操作和 UI 开发效率，推荐使用以下技术栈：

- **编程语言**: Python 3.10+ (或 C# .NET 6+)
  - *注：本文档以 Python 方案为例，因其 ctypes 调用 Win32 API 灵活且开发迅速。*
- **GUI 框架**: PySide6 (Qt for Python) - 现代化界面，支持系统托盘。
- **底层交互**: 
  - `ctypes` / `pywin32`: 调用 Windows API (`DeviceIoControl`, `CreateFile`, `EventLog`).
  - `wmi`: 获取基础磁盘信息。
- **打包工具**: Nuitka 或 PyInstaller (生成单文件 exe)。

---

## 3. 系统架构 (Architecture)

程序分为三层架构：

1.  **硬件抽象层 (HAL - Hardware Abstraction Layer)**
    - 负责与 ASM1153E 通信。
    - 封装 SCSI Pass-Through (SAT) 指令。
    - 实现 SMART 数据读取、电源管理指令发送。
2.  **核心服务层 (Core Service)**
    - **MonitorService**: 负责定时任务调度。
      - **SMART Monitor**: 低频任务 (24h/次)，读取物理磁盘健康数据。
      - **EventLog Monitor**: 高频任务 (5min/次)，读取系统日志中的磁盘错误。
    - **DeviceManager**: 维护当前在线磁盘列表，处理热插拔事件 (`WM_DEVICECHANGE`)。
    - **ConfigManager**: 管理休眠时间设置、报警阈值。
3.  **用户界面层 (UI Layer)**
    - **TrayIcon**: 系统托盘图标，右键菜单（打开主界面、安全弹出）。
    - **Dashboard**: 显示硬盘列表、温度、健康度、日志。
    - **Notification**: 异常弹窗 (Toast 或 MessageBox)。

---

## 4. 核心功能实现细节 (Implementation Details)

### 4.1 硬盘识别与 SMART 监控
由于经过了 USB Hub (ASM2074) 和 Bridge (ASM1153E)，直接读取 SMART 需要使用 **SCSI ATA Translation (SAT)**。

- **API**: `CreateFile` (打开物理驱动器 `\\.\PhysicalDriveX`), `DeviceIoControl`.
- **IOCTL Code**: `IOCTL_SCSI_PASS_THROUGH_DIRECT` (推荐) 或 `IOCTL_ATA_PASS_THROUGH`.
- **监控策略 (关键更新)**:
  - **SMART 检测频率**: **每 24 小时一次**。
  - **设计考量**: 频繁读取 SMART 指令会强制唤醒硬盘，导致休眠失效，长期频繁启停会缩短硬盘寿命。
  - **触发机制**: 仅在以下情况读取 SMART：
    1. 程序启动时（如果距离上次检测超过24小时）。
    2. 到达定时周期（24小时）。
    3. 用户手动点击“刷新健康度”。
    4. 系统日志检测到严重磁盘错误时（触发一次紧急检查）。

### 4.2 系统内核日志监控
监控 Windows 记录的文件系统错误，这通常比 SMART 更早发现逻辑坏道或连接不稳定。

- **API**: Windows Event Log API (`EvtQuery`, `EvtNext`).
- **优势**: 读取 Event Log 是查询操作系统自身的数据库，**不会产生物理磁盘 I/O**，因此**不会唤醒休眠的硬盘**。
- **监控频率**: **每 5 分钟** (高频)。
- **过滤条件**:
  - **Log Name**: `System`
  - **Sources**: `Disk`, `Ntfs`, `ReFS`, `btrfs` (如果安装了驱动).
  - **Level**: `Error` (1), `Warning` (2).
- **逻辑**: 轮询最近产生的日志，匹配盘符或物理磁盘号，发现新错误即报警。

### 4.3 硬盘休眠管理 (Hibernation)
管理硬盘的电源与休眠状态。管理页提供 **「深度休眠」按钮**（紫色）：

- **深度休眠（ATA SLEEP 0xE6）**：发送 `FLUSH CACHE (0xE7)` + `SLEEP (0xE6)`，硬盘进入
  最低功耗、停止转动，并**进入本程序黑名单**——任何程序（包括本程序）都无法访问它，
  桥接芯片对后续访问立即回 sense 3A/00（无介质），不会把盘唤醒。
- **唤醒 = 解除黑名单**：深度休眠后按钮变为「唤醒并解除黑名单」，点击后发送 ATA IDLE
  唤醒并把盘移出黑名单，之后才能正常访问。
- **空闲休眠时间**：通过 ATA `IDLE (0xE3)` / `SET FEATURES (0xEF)` 设置硬件级空闲休眠
  倒计时（需硬盘固件支持）。
- **Windows 休眠调整说明**：管理页常驻提示——Windows 不会自动停转 USB 硬盘柜中的硬盘，
  可在「控制面板 → 电源选项 → 更改计划设置 → 更改高级电源设置 → 硬盘 →
  在此时间后关闭硬盘」中把对应项设为 10-20 分钟（不要设为「从不」，否则 Windows 可能
  周期性唤醒已休眠的硬盘）。

### 4.4 安全停转弹出 (Spin Down & Eject)
这是本程序的特色功能。针对部分 USB-SATA 桥接芯片上“安全弹出”可能长时间卡住的问题，
当前版本采用与 Windows 原生“安全删除硬件”一致的策略，同时保留硬盘停转增强。

- **当前策略**:
  1. 用户在软件界面点击绿色 **“安全弹出设备”** 按钮。
  2. 程序先识别当前物理磁盘对应的 Windows 设备实例 ID，并记录该磁盘关联的卷信息。
  3. **策略 A（优先）**：Shell Eject 弹出卷——与 Windows 原生安全删除硬件相同路径。
  4. **策略 B（备选）**：锁定并卸载卷（若卷被占用会报告具体占用程序），
     然后沿设备父链调用 `CM_Request_Device_Eject` 移除设备节点。
  5. 停转交给设备移除的 QUERYREMOVE 阶段完成（SafeRemovalPatcher 拦截
     `DBT_DEVICEQUERYREMOVE`，在盘还转时发送停转命令）——**先卸载、后停转**，
     避免“先 SLEEP 深睡再卸载”导致 I/O 挂起。
  6. 程序将每一步写入 `operations.log`，便于分析“卡在哪一步”。

- **设计要点**:
  - 弹出前先冻结本程序对目标盘的一切访问（SMART 检测、重新枚举），
    避免程序自身持有卷句柄导致 `error=5` 锁卷失败。
  - 停转逻辑保留在 QUERYREMOVE 阶段，作为“增强项”，不拖慢整个弹出流程。

### 4.5 关机保护 (Shutdown Protection)
当前版本的关机保护策略已定稿（十一轮真实关机实测通过）：**关机时对所有外置硬盘
无条件深度休眠并移入黑名单**，让外置盘在断电前处于停转状态，不安全关机数（SMART 0xC0）
增量与 Windows 自己管理的内置盘完全一致。

- **固定技术原则**（详见 `docs/TECH_NOTES_弹出休眠机制.md` §8.38）:
  1. **深睡就是黑名单**：`FLUSH CACHE + ATA SLEEP (0xE6)` 后硬盘不响应任何程序，
     关机流程中不会再有任何 I/O 把它唤醒；“无法卸载 ≠ 无法休眠”，
     **深睡无条件执行**，不依赖锁卷/卸载/离线是否成功。
  2. **离线只是可选加速**：先尽力把盘设为 Windows 离线（盘还转时卷同步卸载，
     消除内核关机阶段 flush 深睡盘导致的 UASPStor 复位卡顿），失败则直接跳过。
  3. **执行载体**：唯一可靠的钩子是关机停转服务的 `SERVICE_CONTROL_PRESHUTDOWN`
     （应用退出之后、断电之前，可推迟关机约 125 秒；GUI 进程在 QES 后约 38ms 就被
     结束，其他方案都不可靠）。服务 `JiFengZhiShutdownSvc` 为 LocalSystem 自动启动，
     与主程序同 exe（`--shutdown-service` 模式），通过 `shutdown_disks.json`
     共享磁盘清单。
  4. **内置盘绝不干预**（由 Windows 自己管理，作为对照组）。
  5. **验证判据**：每次开机对比 SMART **0xC0 不安全关机数**增量，
     外置盘增量与内置对照盘相等即达标（第 10 轮 Δ+0；第 11 轮三块盘全部 Δ+1，
     与内置对照盘完全一致，判据达标，用户确认成功）。

- **设计要点**:
  - 重点是防止机械盘在断电前仍处于活跃状态。
  - 不把关机流程设计成“逐盘安全弹出”，避免 Windows 关机超时。
  - 通过“关机静默模式”减少程序自身在最后几秒重新触碰硬盘的概率。

### 4.6 日志反馈与远程调取 (Log Report Upload)
一键把本地日志报告上传到自托管云主机固定目录，随时可通过网页/密钥调取，
并按「版本 + 时间」自动判断报告有效性（取代旧的邮件发送方式）。

- **一键上传**：错误报告对话框 → 「一键上传服务器」→ 输入问题描述（可留空）→
  自动打包 `app.log / operations.log / smart_history.json / config.json / 系统信息`
  上传（POST 原始字节流，请求头 `X-Upload-Token` 密钥 + `X-Version` 版本）。
- **服务器**：自托管云主机（nginx 反代 `/logs/` 路径 → 内网 Python 接收服务，
  systemd 托管），报告固定存放于 `…/reports/{版本}/{时间_文件名}`；
  服务端实现与部署配置保存在本地私有资料中（`venv/私有资料/`，不进入公开仓库）。
- **客户端配置**：云端地址与访问密钥由程序目录下的 `report_server.json` 提供
  （随发行包分发，不写入公开源码）。
- **随时调取**：浏览器打开 `<browse_url>?key=<密钥>` 即可按版本过滤、
  按时间倒序浏览；本地调试直接下载：`<download_url>?file=<文件名>&key=<密钥>`
  （具体地址见本地配置）。
- **有效性判定（版本 + 时间）**：上传 7 天内且为最新版本 → **有效**；
  7 天内但低于最新版本 → **旧版本**；超过 7 天 → **过期**。
- **访问控制**：上传/浏览/下载共用同一密钥（请求头 / `?key=` 参数），错误密钥一律 403。

---

## 5. 版本历史 (Version History)

### v1.3.93
- **新增「重新识别盘位」按钮** —— 修复"安全弹出后把盘插回同一盘位，系统认不到":
  - 原因：安全弹出 `CM_Request_Device_EjectW` 卸载的是该盘位的 **USB 桥节点**。桥芯片本身
    一直在总线上、没有任何变化，所以盘插回来时 Windows **不会重建节点、也不发
    `WM_DEVICECHANGE`** —— v1.3.89 起的自动重扫在这里没有任何事件可收，只能重启柜子/系统。
  - 现在：点按钮 → 定位该盘位所属的**最近 USB 集线器** → 同步深度重枚举
    （`CM_Reenumerate_DevNode`）→ 被卸载的桥/磁盘节点被重新创建；失败逐级回退到
    根节点重枚举 + `pnputil /scan-devices`，最后才是重启异常设备/控制器；
    完成后自动解除"已弹出/隔离"屏蔽并刷新侧栏，弹窗告知恢复了几块盘。
  - 弹出事务现在会记录被卸载的盘位桥节点（`reactivation_targets`，去重/上限32），
    即使柜子里只剩一块盘也能精确恢复。
  - 只做 PnP 重枚举：不打开磁盘句柄、不读 SMART、不发 ATA（不唤醒休眠盘）；只碰最近的
    集线器，避免波及共用的键盘鼠标；慢操作在后台线程。
- 测试：新增 [tools/test_bay_reactivation.py](tools/test_bay_reactivation.py)（19 项，全离线）。
- 真机只读验证：4 个 ASMT 盘位锚点均正确归集到同一父集线器；内置盘/NVMe/根集线器/xHCI 均为空。

### v1.3.92
- **修复：健康度误报（用户上报）** —— 一块 0 重映射/0 待处理的 10TB 机械盘 3 小时内被弹 8 次
  "硬盘健康异常!":
  - 原因：`0xE7(231)` 是"SSD 剩余寿命"语义，旧逻辑对所有盘生效；机械盘上该属性是**厂商私有
    含义**（实测 HGST HUH721010ALE6xx 恒为 0）→ 被判成"寿命仅剩 0%" → Warning。
  - 现在：该判据**只对固态盘生效**，媒体类型按 NVMe → Windows 存储层
    `MediaType/SpindleSpeed` → 型号特征 → SMART 属性特征（0x03/0x04=机械盘）判定并缓存；
    机械盘/未知媒体的 0 值按厂商私有含义处理，1~9 的"接近耗尽"值仍告警。
  - 真机 A/B：用户上报那块盘 `Warning → Healthy`；9/23 报告里的真警报（待处理 2992）仍为 `Warning`。
- **修复：休眠盘不再刷 ERROR 日志** —— `Sense 3A(MEDIUM NOT PRESENT)` 意为"盘在休眠/停转、
  无介质可读"，是正常状态，却以 ERROR 记录（单份报告 104~115 条）。现在按 sense 分类：
  `NOT READY(0x02)` 系列降为 INFO 并写明原因，`MEDIUM/HARDWARE ERROR` 仍记 ERROR。
- **修复：同一告警重复推送** —— 按 `(状态, 重映射, 待处理, CRC, 寿命)` 签名去重，
  数值不变且 6 小时内已提醒过则只写日志。
- **改进：未纳入管理的外置盘在侧栏醒目提示** —— 本机实测换了柜子后白名单全部失效，
  关机时 10 个设备一个都不匹配、一块盘也没停转，却只在关机服务日志留一行 WARNING。
  现在明确提示"关机时不会为它们停转"，并在集合变化时弹一次托盘提示。
- 测试：新增 `tools/test_report_fixes.py`（25 项），全量 111 项中新增全绿。

### v1.3.91
- **修复：弹出后换到另一个盘位插入 → 先能看到、随后又消失**:
  - 日志证据：`12:36:11 将硬盘标记为已弹出: YC20160507A000000221`（**真实 ATA 序列号**进黑名单）
    → `12:36:27 补行=[5]`（能看到）→ `12:36:32` 读到真实序列号 → `12:36:34 合并后 5 条`（消失）。
  - 原因：`ejected_disks` 按序列号字符串记；换盘位后新盘位的**桥接**序列号不同（所以先显示），
    但读出的**真实序列号**与黑名单相同 → `_merge_ui_data` 下一轮把该行当"已弹出的盘"丢掉。
  - 修复：**读到真实序列号 = 该盘在位** → 调用 `_heal_serial_exclusion()` 解除屏蔽
    （真正被弹出的盘不在总线上、读不出来，不会被误解除）；并给"合并时丢弃已弹出记录"
    的分支补日志（这次就是它静默丢行）。
- 测试：`tools/test_device_arrival.py` 20 项（新增 `MovedDiskTests` 4 项，用日志里的真实序列号）。
- 注：v1.3.90 未发布到 Gitee，本版是它的修正版。

### v1.3.90
- **修复 v1.3.89 引入的回归：已管理盘 SMART 信息被冲成"待检测"**:
  - 原因：热插拔重扫用 `(index, serial)` 精确匹配"沿用旧行"后整表替换列表，但 UI 行的
    `serial` 是 **SATA IDENTIFY 的真实序列号**、设备缓存里是**桥接序列号**
    （如 `3740BBBBAAAA`）→ 匹配必然失败 → 全表变占位行，温度/待处理扇区等数据丢失。
  - 现在：**只增量补行，绝不整表重建**；已有行原样保留（SMART 数据不丢）。
    回归测试 `test_smart_row_survives_when_ui_serial_is_ata_serial`。
- **补上"同一盘位换盘"识别**:
  - 桥接柜的序列号按盘位分配，换盘后 pnp_id/序列号都不变，`disk_id` 也不变 → 之前
    列表里该盘位"已有行"就不会补 → 界面一直显示旧盘型号（实测盘位3 已变成
    `HGST HUS728T8TALE6L4` 但界面没更新）。
  - 现在按"盘位指纹"(pnp_id+序列号+型号) 识别换盘：丢旧行 → 补占位 → 清掉该盘位的
    检测时间（新盘立即到期，≤1 秒被读取）→ 界面很快显示新盘真实型号与健康数据。
- 解除"已弹出/隔离"屏蔽改到过滤之前，刚重新插入的盘当轮即出现在列表。
- 注：v1.3.89 未发布到 Gitee，本版是它的修正版。

### v1.3.89
- **修复：程序启动后新插入硬盘不显示（热插拔即时发现）**:
  - 缺陷 1：物理盘清单只在超过 300 秒后才重新枚举，且 `WM_DEVICECHANGE` 分支不使缓存失效
    → 插入后最长 5 分钟才被发现。
  - 缺陷 2（主因）：侧栏完整列表只在启动 / 手动刷新（`target_disks=None`）时生成；
    每 10 秒的定时路径对非白名单盘直接 `continue`，`_merge_ui_data` 只从增量追加新条目
    → **新插入且未勾选"纳入管理"的盘永远进不了侧栏**。
  - 现在：`DBT_DEVICEARRIVAL` / `DBT_DEVICEREMOVECOMPLETE` / `DBT_DEVNODES_CHANGED`
    去抖 1.5 秒后立即重扫，并用设备缓存**重建完整列表**（重建时不发 SMART，避免把空闲
    停转的盘唤醒）；新增 `device_inventory_interval_seconds` 兜底轮询
    （默认 120 秒，0 = 只靠事件）。返回值语义不变（QUERYREMOVE 仍返回 1）。
  - 屏蔽自愈：同 pnp_id 的盘重新出现时自动解除"已弹出/隔离"，无需重启程序。
  - 实测：一次全量枚举 0.44 秒、零句柄残留、无磁盘 I/O；与弹出事务串行化，
    **不会**导致其他盘"被占用而弹不出去"。技术原则见 §17 与修改红线 16–19 条。

### v1.3.88
- **修复：外置盘弹不出去（ReFS/exFAT 锁卷失败被当成致命错误）**:
  - `FSCTL_LOCK_VOLUME` 对 ReFS/exFAT 卷恒返回 `ERROR_ACCESS_DENIED(5)`，与是否被占用无关
    （实测：GUI 完全退出、只剩关机服务时同样返回 5；Restart Manager 查不到占用者；
    本程序自身持有该盘句柄 0 个）。
  - v1.3.78～v1.3.87 把 error 5 一律当致命错误，导致 E:（ReFS）永远弹不出去；
    现在对 ReFS/exFAT 跳过锁定、直接 `FSCTL_DISMOUNT_VOLUME`（与 Windows 资源管理器同款），
    **卸载失败仍然立即中止**（不发 SLEEP、不离线）。
  - 新增开关 `eject_dismount_without_lock`（默认 true）。
- **新增：无分区表（RAW）硬盘整盘直接弹出**:
  - 旧预检里 `Get-Partition` 对 RAW 盘直接抛异常，整块盘永远弹不出去；
    现在 `PartitionStyle=RAW` 且无卷 → 判定"没有卷需要隔离"，整盘停转 + 弹出
    （记 `volume_less_disk`）；有分区表却枚举不到卷仍 fail closed。
- **提示可读化**：新增 `src/utils/volume_diag.py`，失败时给出卷/文件系统/错误码中文解释/
  占用者（Restart Manager）/本程序自身持有句柄数/处理建议，不再只回一个 `error=5`。
- **关机停转不再静默空转**：没有命中目标时写明原因（清单为空/白名单为空/盘都已休眠/
  清单里没有白名单外置盘）。
- 实机验收（本机 ASMT105x 双盘）：磁盘 4（GPT+ReFS）与磁盘 3（RAW）均
  `ejected_sleep_accepted` + PnP `cr=0 veto=0`。技术原则见
  `docs/TECH_NOTES_弹出休眠机制.md` §8.41 与修改红线第 10–15 条。

### v1.3.74
- **关机保护策略定稿（PRESHUTDOWN 服务 + 无条件深度休眠）**:
  - 新增关机停转服务 `JiFengZhiShutdownSvc`（LocalSystem 自动启动，与主程序同 exe），
    在 `SERVICE_CONTROL_PRESHUTDOWN` 阶段（应用退出后、断电前）执行关机停转。
  - 铁律：对外置盘**无条件发送 `FLUSH CACHE + ATA SLEEP(0xE6)` 深度休眠并移入黑名单**——
    不依赖锁卷/卸载/离线是否成功（“无法卸载 ≠ 无法休眠”）。
  - Windows 离线只作为可选加速（消除关机卡顿），失败直接跳过；深睡失败自动重试 3 次。
  - 十一轮真实关机实测通过：外置盘 0xC0 不安全关机数增量与内置对照盘完全一致，
    关机不再卡顿，用户确认成功。固定技术原则见
    `docs/TECH_NOTES_弹出休眠机制.md` §8.38。
- **管理页交互更新**:
  - 「立即休眠硬盘」更名为 **「深度休眠」**（紫色按钮，可点击时为紫、禁用/执行中为灰），
    明确表示 ATA SLEEP 深睡语义。
  - 深度休眠后硬盘进入黑名单：确认/成功弹窗与状态栏都会提醒用户，
    需点击 **「唤醒并解除黑名单」** 才能再次访问硬盘。
  - 管理页新增常驻说明：Windows 系统休眠机制调整方法（控制面板 → 电源选项 →
    高级电源设置 → 硬盘 → 在此时间后关闭硬盘）。
  - 恢复绿色 **「安全弹出设备」** 按钮（Shell Eject + PnP 移除策略）。
- **日志反馈改为一键上传云主机**:
  - 取代邮件发送：错误报告对话框新增绿色 **「一键上传服务器」**，自动打包日志
    上传到自托管云主机固定目录（nginx `/logs/` 反代，systemd 托管）。
  - 网页随时调取、密钥直接下载，按「版本 + 时间」自动判定报告有效性
    （7 天内+最新版本=有效，否则旧版本/过期）。
  - 云端地址/密钥由程序目录 `report_server.json` 提供，服务端源码与部署文档
    保存在本地私有资料，**不进入公开仓库**。
- **文档更新**: README、使用指南、TECH_NOTES（§8.38 技术原则定稿 + 十一轮实测史）。
- **安全弹出流程重构**:
  - 弹出策略改为 Shell Eject 优先（与 Windows 原生安全删除硬件路径一致）+ PnP 移除备选，大幅提高 2074+1153E 组合的弹出成功率。
  - 弹出前先发送 `FLUSH CACHE + SLEEP` 确保磁头归位并停转（使用 `ATA SLEEP (0xE6)`，非 `STANDBY IMMEDIATE`）。
- **系统弹出停转补丁 (SafeRemovalPatcher)**:
  - 新增补丁机制：拦截系统托盘的 `DBT_DEVICEQUERYREMOVE` 消息，在外置硬盘被移除前自动发送停转命令。
  - 弥补 Windows 在 Hub+桥接拓扑下不下达停转命令的缺陷。
  - 可在左侧设置栏通过「系统弹出时附加硬盘停转」复选框开启/关闭，默认开启。
- **托盘双击唤醒**: 系统托盘图标双击即可弹出主界面。
- **关机保护增强**: 修复关机保护后 `closeEvent` 仍然拦截窗口关闭的问题，确保正常关机流程。

### v1.3.59
- **关机保护修复**:
  - 修复了部分环境下“关机前硬盘被程序后台再次唤醒”的问题。
  - 新增关机静默模式：收到关机信号后，后台 SMART 监控与磁盘重新枚举会立即停止。
  - 关机阶段严格只使用当前磁盘缓存，不再回退到在线扫描，避免为了找盘而重新唤醒硬盘。
  - 在发送休眠命令前，先将目标外置盘加入休眠保护名单，降低后台线程再次访问的概率。

### v1.3.58
- **弹出稳定性修复**:
  - 在安全弹出前释放 WMI/COM 查询对象，缓解程序自身持有卷句柄导致的 `error=5` 锁卷失败问题。
  - 适度延长卷预处理超时，提升部分磁盘在短时间内完成锁卷与卸载的成功率。

### v1.3.46
- **安全弹出优化**:
  - 将安全弹出流程调整为更接近 Windows 原生“安全删除硬件”的设备节点移除策略，优先对独立 USB-SATA 芯片执行原生 eject。
  - 移除了手动锁卷 / 手动卸载卷作为主流程步骤，降低无实际读写时仍长时间阻塞的问题。
  - 保留硬盘 `SLEEP` 停转能力，但改为短超时增强步骤，避免停转逻辑拖慢整体弹出。
- **日志增强**:
  - 新增更详细的操作日志记录，安全弹出关键步骤会写入 `operations.log`。
  - 日志打包功能现在会包含操作日志，便于回收现场日志分析超时或 veto 问题。

### v1.3.45
- **修复**:
  - 修复了版本升级后“随系统启动”失效的问题。程序现在会在启动时自动校验注册表启动项，如果发现仍指向旧版本 EXE 或路径不存在，会自动修复为当前版本路径。
  - 优化了“立即休眠硬盘”后的后台监控逻辑。只要用户手动休眠硬盘，程序就不再自动重新枚举该硬盘，直到用户手动唤醒或点击刷新，避免程序自身再次唤醒硬盘。

### v1.3.44
- **修复**:
  - 修复了手动“刷新设备列表”时，程序会错误地扫描并尝试恢复所有曾经连接过但当前已拔出的设备（Phantom 设备），导致长时间卡顿（约 30 秒）并报大量 `CM_PROB_PHANTOM` 错误的问题。

### v1.3.43
- **功能增强**:
  - 提高了程序在系统关机时的优先级，确保在系统强制终止进程前有足够时间完成硬盘弹出。
  - 优化了关机信号处理逻辑，同时支持 `WM_QUERYENDSESSION` 和 `WM_ENDSESSION`，提升关机保护的可靠性。
  - 修复了配置管理器（ConfigManager）的多实例冲突问题，改用单例模式确保所有设置同步更新。
  - 修正了“关机自动弹出”选项在某些情况下无法记忆的问题。

### v1.3.42
- **优化**: 
  - 重构了关机自动弹出逻辑，采用多线程并发执行所有硬盘的安全弹出和马达停转指令。
  - 解决了多硬盘环境下，因顺序执行导致超时被 Windows 强制关机而未能成功停转的问题。
  - 严格限制了关机等待时间（最高 4 秒），确保不影响系统的正常关机速度。

### v1.3.41
- 优化：
  - 将配置文件保存位置迁移至用户目录（%LOCALAPPDATA%/StormForgeDiskManager），确保如“关机时自动弹出硬盘”等选项为持久记忆，重启后保持勾选状态。

### v1.3.40
- **修复**: 
  - 修复了因为程序路径中包含空格导致注册表开机自启动失效的问题，现在路径会自动使用双引号包裹。

### v1.3.39
- **修复与优化**:
  - 彻底移除了程序对内置及外接 NVMe 硬盘的显示和 SMART 检查，避免因驱动不兼容导致的 Error 误报和无效请求。
  - 优化了底层 WMI/PowerShell 兜底机制，增强了对空值数据的容错处理。

### v1.3.37
- **关机保护**: 新增关机时自动弹出所有移动硬盘的功能，防止强制断电导致磁头未归位。
- **自启动优化**: 将开机自启动方式从计划任务迁移至注册表，提升稳定性并方便管理。
- **反馈优化**: 移除对本地邮件客户端的强制调用，改为弹窗引导手动发送错误报告。

### v1.3.36
- **功能修复**: 修复了点击“检查软件更新”按钮后无法自动打开浏览器的问题。
- **兼容性增强**: 引入 `os.startfile` 作为备选方案，提升管理员权限下的跳转成功率。
- **交互优化**: 即使是最新版本，也提供前往项目主页的快捷链接。

### v1.3.35
- **重要修复**: 修复了 SMART 属性 9 (通电时间) 解析异常的问题（曾导致显示 169 亿年使用时间）。
- **解析优化**: 增加了通电时间原始值的合理性校验，自动屏蔽厂商自定义的高位数据。

### v1.3.34
- **布局优化**: 将功能按钮（刷新、更新、日志、自启动）移动至左侧侧边栏底部，解决按钮遮挡问题。
- **界面修正**: 修正了 USB 硬盘接口显示，由 "IDE" 改为 "USB (SATA)"。

### v1.3.33 (及以前)
- 初始版本，支持 ASM2074+ASM1153E 芯片组的硬盘柜管理。
- 支持 SMART 监控、休眠管理和安全弹出。

---

## 6. 开发与编译 (Development & Build)

### Phase 1: 基础框架与硬件通信 (Week 1)
- [ ] 搭建 Python/PySide6 项目结构。
- [ ] 实现 `DiskInfo` 类：获取物理磁盘号、Model、Serial Number。
- [ ] **关键**: 实现 `ASM1153E_Commander` 类，封装 `DeviceIoControl` 发送 SCSI/ATA 命令。
- [ ] 验证：能够读取到 USB 硬盘的 SMART 原始数据。

### Phase 2: 监控与报警服务 (Week 2)
- [ ] 实现 SMART 解析器，将原始数据转换为人类可读格式。
- [ ] 实现 Event Log 监听器 (每5分钟)。
- [ ] **关键**: 实现定时任务调度器，确保 SMART 检测仅每24小时执行一次。
- [ ] 实现异常弹窗逻辑 (PySide6 Dialog)。

### Phase 3: 电源管理与弹出 (Week 3)
- [ ] 实现“休眠时间设置”功能 (发送 ATA IDLE 指令)。
- [ ] 实现“安全停转”逻辑 (`START STOP UNIT` -> `Eject`)。
- [ ] 绑定 UI 上的“安全移除”按钮。

### Phase 4: UI 完善与打包 (Week 4)
- [ ] 美化 Dashboard，显示硬盘温度曲线。
- [ ] 实现系统托盘最小化、开机自启。
- [ ] 使用 Nuitka 打包为 EXE。

---

## 7. 关键代码片段参考 (Reference)

### SMART 监控周期逻辑 (Python)
```python
import time

class SmartMonitor:
    def __init__(self):
        self.last_check_time = {} # {disk_serial: timestamp}
        self.check_interval = 24 * 3600 # 24 hours

    def should_check(self, disk_serial):
        current_time = time.time()
        last_time = self.last_check_time.get(disk_serial, 0)
        
        # 如果从未检测过，或者距离上次检测超过24小时
        if (current_time - last_time) > self.check_interval:
            return True
        return False
        
    def check_smart(self, disk):
        if not self.should_check(disk.serial):
            return
            
        # 执行 SMART 读取 IOCTL
        # ...
        
        self.last_check_time[disk.serial] = time.time()
```

### SCSI Start/Stop Unit Command Structure
```python
# 伪代码结构，用于发送停转指令
scsi_cdb = [
    0x1B, # Operation Code: START STOP UNIT
    0x01, # Immed=1 (不等待) 或 0x00 (等待)
    0x00, # Reserved
    0x00, # Reserved
    0x02, # LoEj=1, Start=0 (Eject and Stop) -> 0x02 | Start=0
    0x00  # Control
]
```
