# Release 1.3.93

主题：**新增「重新识别盘位」——安全弹出后把盘插回同一盘位，系统不再识别的问题**

## 用户报告的现象

> 安全弹出硬盘柜某个盘位的硬盘 → 拔出 → 再把这块盘插回**同一盘位** → 系统无法识别。
> 看起来是"卸载了对应槽位的设备 ID"。

## 根因

安全弹出走的是 `CM_Request_Device_EjectW`，它卸载的是该盘位的 **USB 桥节点**
（`USB\VID_174C&PID_2074\MSFT30AAAABBBB0472` 这类），有时连同子磁盘节点一起卸载。

关键点：**硬盘柜的桥芯片本身一直插在总线上、没有变化**，所以把盘插回去时：
- Windows 认为总线上没有任何变化 → **不重建被卸载的桥/磁盘节点**；
- 也就**不会发 `WM_DEVICECHANGE`** → v1.3.89 起的热插拔自动重扫根本没有事件可收。

结果：设备管理器与本程序都看不到这块盘，只能重启硬盘柜或重启系统。这不是"盘坏了"，
而是 Windows 侧节点被卸载后没人去重新枚举。

## 修复：新增「重新识别盘位」按钮

侧栏「刷新硬盘状态」下方新增**琥珀色按钮「重新识别盘位」**（只做设备重枚举，
不读盘、不发 ATA 命令、不唤醒休眠盘）。点击后后台线程执行：

1. **定位锚点**：以「当前在位的外置盘」+「上次弹出记录的桥节点」为线索，
   用 CfgMgr 向上找到**最近的 USB 集线器**（父节点）；
2. **同步深度重枚举**该集线器（`CM_Reenumerate_DevNode`，
   `RETRY_INSTALLATION | SYNCHRONOUS`）→ 被卸载的桥/磁盘节点会被重新创建；
3. **逐级回退**：等 5 秒仍无新增外置盘 →
   ① 根节点重枚举 + `pnputil /scan-devices`（等价于"扫描检测硬件改动"）；
   ② 仍没有 → 深度恢复（重启异常设备/问题控制器，较慢）；
4. **监控服务重扫** → 自动解除"已弹出/隔离"屏蔽、补行、刷新侧栏；
5. **弹窗告知结果**：恢复了几块盘（型号列表）；没恢复则给出检查顺序
   （插到底/指示灯 → 电源与 USB 线 → 再点一次 → 重启硬盘柜）。

### 弹出时记录"被卸载的盘位节点"

`eject_service` 在 `validated` 事件里记下 `eject_target`（桥节点实例 ID），成功后写入
`app_config.json` 的 `reactivation_targets`（去重、最近的在前、上限 32 条）。
这样即使**整个柜子只剩这一块盘**（没有在位外置盘可做线索），也能定位到它所属的集线器。
隔离/未完成的弹出同样记录（那种情况也可能已经卸载了节点）。

## 实现位置

| 位置 | 改动 |
| --- | --- |
| [src/core/bay_reactivation.py](src/core/bay_reactivation.py) | **新增**：完整恢复流程（锚点 → 集线器重枚举 → 总线扫描 → 深度恢复 → 重扫 → 结果） |
| [src/hal/win32_api.py](src/hal/win32_api.py) | 新增 `collect_usb_reactivation_anchors` / `reenumerate_device_tree` / `reenumerate_usb_buses` / `rescan_bus(deep=False)` |
| [src/core/eject_service.py](src/core/eject_service.py) | 记录 `validated` 事件里的 `eject_target`，弹出处记入 `reactivation_targets` |
| [src/core/monitor_service.py](src/core/monitor_service.py) | `get_reactivation_targets()` / `remember_reactivation_target()` |
| [src/core/config_manager.py](src/core/config_manager.py) | `reactivation_targets` 持久化（去重/上限/清空） |
| [src/ui/main_window.py](src/ui/main_window.py) | 按钮 + 后台线程 + 结果弹窗 + 旧提示文案改为指向新按钮 |

## 安全性

- 只做 **PnP 重枚举**，不打开磁盘句柄、不读 SMART、不发 ATA（不会唤醒休眠盘）；
- 只重枚举**最近的**集线器（不碰根节点/控制器，除非回退），尽量不波及共用的键盘鼠标；
- 慢操作全部在后台线程，界面不卡（按钮显示"正在重新识别盘位..."）；
- 与弹出事务互斥：弹出进行中点击会被拒绝。

## 真机只读验证（本机，未触发重扫）

| 实例 | 归集到的锚点 |
| --- | --- |
| `SCSI\DISK&VEN_ASMT&PROD_ASMT105X\7&8747CBD…`（外置盘位） | `USB\VID_174C&PID_3174\5&10FE2657&0&19` ✓ |
| `SCSI\DISK&VEN_ASMT&PROD_ASMT105X\7&3155961F…` | 同上 ✓（4 个盘位归到同一个父集线器） |
| NVMe / 内置 HGST 磁盘 | `[]`（不会乱重枚举） |
| `USB\ROOT_HUB30\…` / PCI xHCI 控制器 | `[]` ✓ |

## 测试

新增 [tools/test_bay_reactivation.py](tools/test_bay_reactivation.py)（**19 项**，全部离线）：

- 恢复流程：定向重枚举成功即不再全局扫描；失败逐级回退（总线扫描 → 深度恢复）；
  总线扫描后恢复则跳过深度恢复；`deep_fallback=False` 时不深度恢复；
  异常不阻断流程（重枚举抛异常仍回退、重扫失败不影响"新增盘"结果）；
- 锚点来源：在位外置盘 + 上次弹出记录都会被使用；
- 集线器重枚举：逐个重枚举、成功/失败分开报告、无锚点不报错；
- `rescan_bus(deep=False)` 不做深度恢复，`deep=True` 才做；
- **弹出事务必须记录桥节点**：成功/隔离都记录，被拒绝时**不**记录；
- 配置：去重、最近的在前、上限 32、可清空、忽略空 ID。

全量测试（111 + 19 = 130 项）：新增 19 项全绿；其余 6 项为历史失败（与本改动无关）。
