# Release 1.3.92

主题：**修复用户上报的「健康度误报」+ 清理误导性报错 + 告警去重 + 未管理盘可见性**

来源：报告服务器上 2026-10 的两份真实用户报告（v1.3.91），以及本机日志（见 §5 证据）。

---

## 1. 修复：健康度误报（用户上报，最高优先）

**现象**：一块 `HUH721010ALE601`（10TB 机械盘）在 3 小时内被弹了 **8 次**"硬盘 SMART 预警 -
硬盘健康异常!"，而告警内容里 **重映射扇区 = 0、待处理扇区 = 0** —— 用户看到的就是"什么都没坏却报异常"。

**根因**：`SmartParser.get_summary()` 把 SMART **0xE7(231)** 当作"SSD 剩余寿命"，
只要 `< 10` 就判 `Warning`：

```python
if summary["ssd_life_left"] is not None and summary["ssd_life_left"] < 10:
    status = "Warning"
```

而 **0xE7 在机械盘上是厂商私有含义** —— 该盘恒为 0，于是被判成"SSD 寿命仅剩 0%"。

**修复**：0xE7/0xE9 这类"SSD 寿命"语义的属性**只对固态盘作为判级依据**。

- 新增媒体类型判定 `MonitorService._detect_media_is_ssd()`，顺序：
  **NVMe → Windows 存储层 `MSFT_PhysicalDisk.MediaType/SpindleSpeed` → 型号特征 →
  SMART 属性特征（0x03 起转时间 / 0x04 启停计数 = 机械盘）**，结果按盘缓存（不重复查 WMI）。
- `get_summary(attributes, history_entry, is_ssd=...)`：
  - `is_ssd=False`（机械盘）→ 0xE7 不作为判据，只在建议里写一行说明；
  - `is_ssd=None`（查不到）且 0xE7 == 0 → 同样按厂商私有含义处理（实测机械盘如此）；
  - `is_ssd=None` 且 0xE7 为 1~9（确实接近耗尽）→ 保守起见仍然告警；
  - `is_ssd=True` → 行为不变，继续告警。

**真机 A/B（用报告里的原始属性数据）**：

| 盘 | 属性 | 修复前 | 修复后 |
| --- | --- | --- | --- |
| `7JJLH50C` HUH721010ALE601（用户上报的盘） | 5=0, 197=0, **231=0** | ❌ `Warning`（弹 8 次） | ✅ `Healthy` + 说明"0xE7 为厂商私有含义，不作判据" |
| `4JG1AKBZ` WUH721816ALE6L4（9/23 报告） | **197=2992** 待处理扇区 | `Warning` | ✅ `Warning`（真警报保留） |
| `4JG2HBKZ`（同报告健康盘） | 全 0 | `Healthy` | ✅ `Healthy` |

本机媒体类型判定实测：`HGST HUS728T8TALE6L4`（SATA 机械盘）→ **False**、
`WD Blue SN580` / `Samsung 980 PRO`（NVMe）→ **True**。

## 2. 修复：休眠盘被刷成 ERROR 日志（误导用户"硬盘坏了"）

报告里 `SCSI Status 2 / Sense 3A(MEDIUM NOT PRESENT)` 有 **104~115 条**、
`IOCTL_ATA_PASS_THROUGH failed` 有 **34~36 条**，全部以 ERROR/WARNING 记录。
Sense 3A 的含义是"**盘在休眠/停转，没有介质可读**"，属于正常状态。

- 新增 `describe_not_ready_sense()`：识别 `NOT READY(0x02)` 系列
  （`3A/00` 无介质、`04/xx` 起转中、`UNIT ATTENTION 29/28`）→ **降为 INFO 并写明原因**；
  `MEDIUM ERROR(0x03)`、`HARDWARE ERROR(0x04)` 等**仍然记 ERROR**（真故障不掩盖）。
- ATA 通道失败按错误码补上解释：`50=该通道不支持 ATA PASS-THROUGH`、
  `21/1117/2=设备未就绪/已停转，属正常`。

## 3. 修复：同一告警重复推送

同一条件（数值完全没变）在 3 小时内弹 8 次。现在记录
`(status, 重映射, 待处理, CRC, 寿命)` 作为签名：
**签名不变且 6 小时内已提醒过 → 只写日志不再弹窗**；数值一变立刻再提醒。

## 4. 改进：未纳入管理的外置盘，界面必须说清楚

**本机实测**：白名单里是旧的 ASMT/D4 DAS 柜子，而实际接的是 4 个
`Generic MassStorageClass`（序列号都是 `000001209`）+ 2 块新内置盘 →
**关机时 10 个设备一个都不匹配，一块盘也没被停转**，只在关机服务日志里留了一行
WARNING（用户根本看不到）。

- 侧栏提示改为醒目黄字：`⚠ 有 N 块外置硬盘未纳入管理（型号…）：关机时不会为它们停转，
  也不读取健康状态。勾选"纳入管理"后生效。`
- 未管理集合发生变化时弹一次托盘提示（同一集合不重复打扰）。

> 注意：这条**没有**放宽白名单匹配规则（仍然要求 `pnp_id|桥接序列号` 完全一致）——
> 换柜子/换 USB 口后请重新勾选"纳入管理"。

---

## 5. 证据（报告服务器）

| 上传时间 | 版本 | 用户描述 | 关键发现 |
| --- | --- | --- | --- |
| 2026-10-05 20:02 | 1.3.91 | **"健康度误报，"** | 8 × `硬盘健康异常!(HUH721010ALE601)`，重映射/待处理均为 0；`231=0` |
| 2026-10-02 12:53 | 1.3.91 | （无） | 115 × Sense 3A、34 × ATA 失败、1 次弹出成功（锁定卷路径） |
| 2026-09-23 | 1.3.85/1.3.86 | 测试 | 真警报（待处理 2992）——用于确认修复没有削弱判级 |

## 6. 测试

新增 `tools/test_report_fixes.py`（**25 项**，全部离线）：

- `HealthMisreportTests`：机械盘 0xE7=0 不再告警、固态盘仍然告警、未知媒体保守处理、
  **真警报（2992 待处理 / 8 重映射）不被削弱**；
- `MediaDetectionTests`：NVMe / 型号 / SMART 属性 / Windows MediaType 四条判定路径 + 缓存；
- `SenseClassificationTests`：3A、04、29、28 判为正常；key=3/4 仍判故障；空数据不误判；
- `NotificationDedupTests`：同值只弹一次、数值变化再弹、超过窗口期再弹；
- `UnmanagedHintTests`：未管理外置盘识别（含本机真实场景：4 个同序列号的
  `Generic MassStorageClass` + 过期的旧柜子白名单）。

全量 111 项：新增 25 项全绿；其余 6 项为历史失败（已 A/B 确认为既有问题，非本次引入）。
