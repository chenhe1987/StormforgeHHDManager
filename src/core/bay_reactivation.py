"""「重新识别盘位」：恢复被安全弹出卸载的硬盘柜盘位。

用户实测现象
------------
安全弹出硬盘柜某个盘位的盘 → 拔出 → 再把盘插回**同一盘位** → 系统无法识别该盘。

原因
----
安全弹出时 ``CM_Request_Device_EjectW`` 卸载的是该盘位的 **USB 桥节点**（有时连同
子磁盘节点）。盘插回来时，这些节点不会被自动重建——因为总线上的"设备"（桥芯片）本身
一直在，Windows 认为没有任何变化，连 WM_DEVICECHANGE 都不会发，所以本程序和设备管理器
都看不到这块盘，只能重启硬盘柜或重启系统。

本模块的流程（按钮点击后在后台线程执行）
----------------------------------------
1) 以"当前在位的外置盘"和"上次弹出记录的桥节点"为线索，找到最近的 USB 集线器；
2) 对这些集线器做**同步深度重枚举**（子设备——包括被卸载的桥——会被重新创建）；
3) 若等待窗口内没有新增外置盘：回退到全局总线扫描（根节点重枚举 + ``pnputil /scan-devices``）；
4) 仍未出现：再做一次深度恢复（重启异常设备/问题控制器）；
5) 让监控服务重扫设备清单（会自动解除"已弹出/隔离"屏蔽并补行、推 UI）；
6) 返回前后差异，供界面告诉用户"恢复了哪几个盘位"。

注意：这里只做 PnP 重枚举，**不读任何磁盘数据、不发 ATA 命令**，不会唤醒休眠盘。
"""
import logging
import time

from src.core.device_manager import DeviceManager
from src.core.disk_whitelist import is_external_disk
from src.hal.win32_api import Win32API

POLL_INTERVAL_SECONDS = 0.5


def _signature(disk):
    """盘位身份签名：桥接 PnP + 序列号（不依赖可能变化的 PhysicalDrive 序号）。"""
    return ((getattr(disk, "pnp_id", "") or "").upper(),
            (getattr(disk, "serial_number", "") or "").upper())


def _external_disks(disks=None, enumerate_disks=None):
    if disks is None:
        disks = (enumerate_disks or DeviceManager.get_physical_disks)()
    return [d for d in (disks or []) if is_external_disk(d)]


def _wait_for_new_disks(before_keys, timeout, sleep, enumerate_disks):
    """轮询等待外置盘集合出现新成员（盘位重新出现）。返回最后一次枚举结果。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        disks = _external_disks(enumerate_disks=enumerate_disks)
        if {_signature(d) for d in disks} - before_keys:
            return disks
        if time.monotonic() >= deadline:
            return disks
        sleep(POLL_INTERVAL_SECONDS)


def _target_ids(monitor, external_disks, extra_ids=()):
    """收集用于定位集线器的实例 ID：在位的外置盘 + 上次弹出记录的桥节点 + 指定槽位。"""
    ids = [getattr(d, "pnp_id", "") or "" for d in external_disks]
    ids.extend(extra_ids or ())
    try:
        for entry in monitor.get_reactivation_targets():
            ids.append(entry.get("instance_id") or "")
    except Exception as exc:
        logging.warning("[Reactivate] 读取弹出记录失败: %s", exc)
    return [i for i in ids if i]


def reactivate_bays(monitor, wait_seconds=5.0, deep_fallback=True,
                    sleep=time.sleep, enumerate_disks=None,
                    extra_ids=(), slot_id=None):
    """执行「重新识别盘位」流程，返回结果字典（不向界面线程抛异常）。

    extra_ids: 额外的锚点实例 ID（按槽位恢复时传入该槽位的 pnp_id）
    slot_id:   指定槽位身份；返回结果里会用 slot_present 告知该槽位是否恢复

    返回::

        {
          "ok": bool,
          "before": [型号...],           # 操作前在位的外置盘
          "targeted": {...},             # 集线器重枚举明细
          "bus_scan": {...} | None,      # 全局总线扫描明细
          "deep": bool,                  # 是否走了深度恢复
          "added": [型号...],            # 新识别到的外置盘
          "scan": {...} | None,          # 监控服务重扫结果
          "slot_present": bool | None,   # 指定槽位是否已恢复
          "error": str (可选),
        }
    """
    enumerate_disks = enumerate_disks or (lambda: DeviceManager.get_physical_disks())
    result = {"ok": True, "before": [], "targeted": None, "bus_scan": None,
              "deep": False, "added": [], "scan": None, "slot_present": None}

    before_disks = _external_disks(enumerate_disks=enumerate_disks)
    before_keys = {_signature(d) for d in before_disks}
    result["before"] = [getattr(d, "model", "") or "?" for d in before_disks]
    logging.info("[Reactivate] 开始重新识别盘位：当前外置盘 %d 块 %s",
                 len(before_disks), result["before"] or "")

    # 0) 弹出被拒绝时磁盘会被留在"离线"状态：先解除离线
    #    （只在用户手动恢复时做；E6 之后的自动路径绝不唤醒磁盘）
    if slot_id and "|" in slot_id:
        try:
            ok, detail = Win32API.bring_offline_disk_online(serial=slot_id.split("|", 1)[1])
            result["offline_recovery"] = {"ok": ok, "detail": detail}
            if ok:
                disks = _wait_for_new_disks(before_keys, wait_seconds, sleep, enumerate_disks)
        except Exception as exc:
            logging.warning("[Reactivate] 恢复离线磁盘异常: %s", exc)
            result["offline_recovery"] = {"ok": False, "detail": str(exc)}

    # 1) 针对性重枚举：盘位所属的 USB 集线器（子设备会被重新创建）
    try:
        result["targeted"] = Win32API.reenumerate_usb_buses(
            _target_ids(monitor, before_disks, extra_ids))
    except Exception as exc:
        logging.exception("[Reactivate] 集线器重枚举异常")
        result["targeted"] = {"anchors": [], "reenumerated": [], "failed": [],
                              "error": str(exc)}

    disks = _wait_for_new_disks(before_keys, wait_seconds, sleep, enumerate_disks)

    # 2) 回退：全局总线扫描（根节点重枚举 + pnputil /scan-devices）
    if not ({_signature(d) for d in disks} - before_keys):
        try:
            result["bus_scan"] = Win32API.rescan_bus(deep=False)
        except Exception as exc:
            logging.exception("[Reactivate] 总线扫描异常")
            result["bus_scan"] = {"error": str(exc)}
        disks = _wait_for_new_disks(before_keys, wait_seconds, sleep, enumerate_disks)

    # 2.5) 升级：重启盘位所属的 USB 集线器（Disable→Enable 等），强制其子设备重新枚举。
    #      简单重枚举无法救回"USB 端口被弹出后挂起"的桥节点，重启集线器可以。
    if not ({_signature(d) for d in disks} - before_keys):
        restarted = []
        for anchor in (result["targeted"] or {}).get("anchors") or []:
            try:
                if Win32API.restart_device_via_pnputil(anchor):
                    restarted.append(anchor)
            except Exception as exc:
                logging.warning("[Reactivate] 重启集线器失败 %s: %s", anchor, exc)
        result["hub_restart"] = restarted
        if restarted:
            disks = _wait_for_new_disks(before_keys, wait_seconds, sleep, enumerate_disks)

    # 3) 仍没有：深度恢复（重启异常设备/问题控制器）——最慢，放最后
    if not ({_signature(d) for d in disks} - before_keys) and deep_fallback:
        try:
            result["deep"] = True
            result["bus_scan_deep"] = Win32API.rescan_bus(deep=True)
        except Exception as exc:
            logging.exception("[Reactivate] 深度恢复异常")
            result["bus_scan_deep"] = {"error": str(exc)}
        disks = _wait_for_new_disks(before_keys, wait_seconds, sleep, enumerate_disks)

    # 4) 让监控服务重扫：解除"已弹出/隔离"屏蔽、补行、推送 UI
    try:
        result["scan"] = monitor.rescan_devices(reason="manual-reactivate")
    except Exception as exc:
        logging.exception("[Reactivate] 监控重扫失败")
        result["scan"] = {"error": str(exc)}

    new_keys = {_signature(d) for d in disks} - before_keys
    added = [getattr(d, "model", "") or "?" for d in disks if _signature(d) in new_keys]
    result["added"] = added
    # 指定槽位：告知界面该槽位是否已恢复（按槽位身份判断，不依赖型号）
    if slot_id:
        try:
            result["slot_present"] = bool(monitor.is_slot_present(slot_id))
        except Exception as exc:
            logging.warning("[Reactivate] 判断槽位是否恢复失败: %s", exc)
            result["slot_present"] = False
    logging.info("[Reactivate] 完成：新增外置盘=%s 重枚举=%s 总线扫描=%s 深度恢复=%s "
                 "指定槽位恢复=%s",
                 added or "-",
                 (result["targeted"] or {}).get("reenumerated") or "-",
                 result["bus_scan"] or "-", result["deep"],
                 result["slot_present"] if slot_id else "-")
    return result
