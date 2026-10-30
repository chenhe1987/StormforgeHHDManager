"""「重新识别盘位」的回归测试（全部离线，不触发真实 PnP 重枚举）。

用户实测问题：安全弹出硬盘柜某个盘位的盘 → 拔出 → 插回**同一盘位** → 系统认不到。
原因：安全弹出时 CM_Request_Device_EjectW 卸载了该盘位的 USB 桥节点，
Windows 不会因为盘插回来就自动重建它（连接设备事件都没有）。

覆盖：
  A. 流程：先按"在位外置盘 + 上次弹出记录"重枚举 USB 集线器；
     恢复成功就不再全局扫描；失败则逐级回退（总线扫描 → 深度恢复）；
  B. 集线器锚点归集与重枚举调用；
  C. 弹出事务必须记录"卸载掉的盘位桥节点"（否则按钮没有精确目标）；
  D. 配置里弹出记录的去重 / 上限 / 清空；
  E. rescan_bus(deep=False) 保持轻量，只有 deep=True 才做深度恢复。
"""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core import eject_service                                  # noqa: E402
from src.core.bay_reactivation import reactivate_bays               # noqa: E402
from src.core.config_manager import ConfigManager                   # noqa: E402
from src.core.eject_protocol import Outcome                         # noqa: E402
from src.hal.win32_api import Win32API                              # noqa: E402

BAY3_PNP = "SCSI\\DISK&VEN_STORMFOR&PROD_D4_DAS\\A&11724C0D&0&000000"
BAY3_SN = "7330BBBBAAAA"
NEW_PNP = "SCSI\\DISK&VEN_STORMFOR&PROD_D4_DAS\\A&36E5AD57&0&000000"
NEW_SN = "0740BBBBAAAA"


class FakeDisk:
    def __init__(self, index, model, serial, pnp, removable=True):
        self.index = index
        self.model = model
        self.serial_number = serial
        self.pnp_id = pnp
        self.is_removable = removable
        self.interface_type = "USB"


def bay3_disk():
    return FakeDisk(6, "HUH721010ALE601", BAY3_SN, BAY3_PNP)


def recovered_disk():
    return FakeDisk(7, "WUH721816ALE6L4", NEW_SN, NEW_PNP)


class Enumerator:
    """按预设快照依次返回枚举结果（越界后重复最后一个）。"""

    def __init__(self, *snapshots):
        self.snapshots = [list(s) for s in snapshots] or [[]]
        self.calls = 0

    def __call__(self):
        index = min(self.calls, len(self.snapshots) - 1)
        self.calls += 1
        return list(self.snapshots[index])


class FakeMonitor:
    def __init__(self, targets=()):
        self.targets = list(targets)
        self.rescan_reasons = []

    def get_reactivation_targets(self):
        return list(self.targets)

    def rescan_devices(self, reason="device_change"):
        self.rescan_reasons.append(reason)
        return {"added": 1, "rows": 8}


class ReactivateFlowTests(unittest.TestCase):
    def _run(self, snapshots, monitor=None, deep_fallback=True, reenumerate=None, rescan=None):
        calls = []

        def fake_reenumerate(ids):
            calls.append(("reenumerate", list(ids)))
            if reenumerate:
                return reenumerate(ids)
            return {"anchors": ["USB\\VID_174C&PID_3174\\hub"], "reenumerated":
                    ["USB\\VID_174C&PID_3174\\hub"], "failed": []}

        def fake_rescan(deep=False):
            calls.append(("rescan_bus", bool(deep)))
            if rescan:
                return rescan(deep)
            return {"root": True, "pnputil": True, "deep": bool(deep)}

        with patch.object(Win32API, "reenumerate_usb_buses", staticmethod(fake_reenumerate)), \
             patch.object(Win32API, "rescan_bus", staticmethod(fake_rescan)):
            result = reactivate_bays(monitor or FakeMonitor(), wait_seconds=0,
                                     deep_fallback=deep_fallback,
                                     sleep=lambda seconds: None,
                                     enumerate_disks=Enumerator(*snapshots))
        return result, calls

    def test_targeted_reenumerate_recovers_bay(self):
        """集线器重枚举就让盘位回来时，不再做全局扫描。"""
        monitor = FakeMonitor()
        result, calls = self._run([[bay3_disk()], [bay3_disk(), recovered_disk()]], monitor)
        self.assertTrue(result["ok"])
        self.assertEqual([r["model"] for r in [getattr(d, "model", d) for d in []]], [])
        self.assertEqual(result["added"], ["WUH721816ALE6L4"])
        self.assertEqual([c[0] for c in calls], ["reenumerate"], "不应触发全局扫描")
        self.assertEqual(monitor.rescan_reasons, ["manual-reactivate"])

    def test_escalates_to_bus_scan_then_deep(self):
        """一直没回来：先全局总线扫描，再深度恢复。"""
        result, calls = self._run([[bay3_disk()], [bay3_disk()]], FakeMonitor())
        self.assertEqual([c[0] for c in calls], ["reenumerate", "rescan_bus", "rescan_bus"])
        self.assertEqual(calls[1][1], False)
        self.assertEqual(calls[2][1], True)
        self.assertTrue(result["deep"])
        self.assertEqual(result["added"], [])

    def test_stops_at_bus_scan_when_recovered(self):
        """总线扫描后恢复，就不再走深度恢复。"""
        snapshots = [[bay3_disk()], [bay3_disk()], [bay3_disk(), recovered_disk()]]
        result, calls = self._run(snapshots, FakeMonitor())
        self.assertEqual([c[0] for c in calls], ["reenumerate", "rescan_bus"])
        self.assertEqual(result["added"], ["WUH721816ALE6L4"])
        self.assertFalse(result["deep"])

    def test_deep_fallback_can_be_disabled(self):
        result, calls = self._run([[bay3_disk()], [bay3_disk()]],
                                  FakeMonitor(), deep_fallback=False)
        self.assertEqual([c[0] for c in calls], ["reenumerate", "rescan_bus"])
        self.assertFalse(result["deep"])

    def test_remembered_targets_are_used_as_anchors(self):
        """没有在位外置盘时，也要用"上次弹出记录"的桥节点去定位集线器。"""
        target = {"instance_id": "USB\\VID_174C&PID_2074\\MSFT30AAAABBBB0472",
                  "model": "HUH721010ALE601"}
        monitor = FakeMonitor(targets=[target])
        result, calls = self._run([[], []], monitor)
        self.assertIn(target["instance_id"], calls[0][1])
        self.assertEqual(monitor.rescan_reasons, ["manual-reactivate"])

    def test_present_external_disks_are_used_as_anchors(self):
        result, calls = self._run([[bay3_disk()], [bay3_disk()]], FakeMonitor())
        self.assertIn(BAY3_PNP, calls[0][1])

    def test_reenumerate_exception_does_not_break_flow(self):
        def boom(ids):
            raise RuntimeError("cfgmgr32 拒绝访问")

        result, calls = self._run([[bay3_disk()], [bay3_disk()]],
                                  FakeMonitor(), reenumerate=boom)
        self.assertTrue(result["ok"])
        self.assertIn("error", result["targeted"])
        self.assertIn("rescan_bus", [c[0] for c in calls], "异常后仍应回退到总线扫描")

    def test_rescan_failure_is_reported_but_flow_ok(self):
        monitor = FakeMonitor()
        monitor.rescan_devices = lambda reason="": (_ for _ in ()).throw(RuntimeError("boom"))
        result, _ = self._run([[bay3_disk()], [bay3_disk(), recovered_disk()]], monitor)
        self.assertTrue(result["ok"])
        self.assertIn("error", result["scan"])
        self.assertEqual(result["added"], ["WUH721816ALE6L4"])


class UsbBusReenumerateTests(unittest.TestCase):
    def test_reenumerates_each_anchor_and_reports_failures(self):
        anchors = ["USB\\VID_174C&PID_3174\\hub1", "USB\\ROOT_HUB30\\root"]
        with patch.object(Win32API, "collect_usb_reactivation_anchors",
                          staticmethod(lambda ids, max_depth=8: anchors)), \
             patch.object(Win32API, "reenumerate_device_tree",
                          staticmethod(lambda iid: iid.endswith("hub1"))):
            result = Win32API.reenumerate_usb_buses([BAY3_PNP])
        self.assertEqual(result["anchors"], anchors)
        self.assertEqual(result["reenumerated"], [anchors[0]])
        self.assertEqual(result["failed"], [anchors[1]])

    def test_no_anchors_is_not_an_error(self):
        with patch.object(Win32API, "collect_usb_reactivation_anchors",
                          staticmethod(lambda ids, max_depth=8: [])):
            result = Win32API.reenumerate_usb_buses([])
        self.assertEqual(result, {"anchors": [], "reenumerated": [], "failed": []})


class RescanBusTests(unittest.TestCase):
    """deep=False 必须保持轻量（不做深度恢复），deep=True 才恢复异常设备。"""

    def _rescan(self, deep):
        with patch("src.hal.win32_api.ctypes.WinDLL", side_effect=OSError("blocked")), \
             patch("src.hal.win32_api.subprocess.run") as run, \
             patch.object(Win32API, "force_recover_problem_devices",
                          return_value=True) as recover, \
             patch.object(Win32API, "restart_safe_removed_devices",
                          return_value=True) as safe:
            run.return_value = SimpleNamespace(returncode=0)
            result = Win32API.rescan_bus(deep=deep)
        return result, recover, safe

    def test_light_scan_skips_deep_recovery(self):
        result, recover, safe = self._rescan(False)
        self.assertFalse(result["deep"])
        self.assertFalse(recover.called)
        self.assertFalse(safe.called)

    def test_deep_scan_runs_recovery(self):
        result, recover, safe = self._rescan(True)
        self.assertTrue(result["deep"])
        self.assertTrue(recover.called)
        self.assertTrue(safe.called)


class EjectRemembersTargetTests(unittest.TestCase):
    """弹出事务必须把"被卸载的盘位桥节点"记下来，供按钮精确恢复。"""

    def _monitor(self, recorded):
        import threading

        class Config:
            config = {}

            def get_managed_disk_whitelist(self):
                return {"SCSI\\DISK&VEN_STORMFOR&PROD_D4_DAS\\A&11724C0D&0&000000|7330BBBBAAAA"}

            def get_eject_dismount_without_lock(self):
                return True

            def save_config(self):
                pass

        monitor = SimpleNamespace(
            scan_lock=threading.RLock(), shutdown_mode=False, eject_quarantine=set(),
            config_manager=Config(),
            mark_disk_ejected=lambda *a: None,
            remember_reactivation_target=lambda *a: recorded.append(a),
            mark_slot_failed=lambda *a: None,
        )
        monitor.quarantine_eject = lambda pnp: monitor.eject_quarantine.add(pnp.upper())
        return monitor

    def _identity(self):
        return dict(index=6, model="HUH721010ALE601", is_removable=True,
                    pnp_id=BAY3_PNP, serial=BAY3_SN, ui_serial="7JJLH50C")

    def _run(self, outcome, eject_target="USB\\VID_174C&PID_2074\\MSFT30AAAABBBB0472"):
        recorded = []

        class Backend:
            def __init__(self, *args, **kwargs):
                self.record = kwargs.get("record") or args[2]

            @property
            def allow_dismount_without_lock(self):
                return True

            @allow_dismount_without_lock.setter
            def allow_dismount_without_lock(self, value):
                pass

        def fake_run(backend):
            backend.record("validated", {"eject_target": eject_target})
            return outcome

        with patch.object(eject_service, "inventory", return_value={}), \
             patch.object(eject_service, "WindowsBackend", Backend), \
             patch.object(eject_service, "run", side_effect=fake_run):
            eject_service.execute_eject(self._monitor(recorded), self._identity())
        return recorded

    def test_successful_eject_records_bridge_node(self):
        recorded = self._run(Outcome(ejected=True))
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], "USB\\VID_174C&PID_2074\\MSFT30AAAABBBB0472")
        self.assertEqual(recorded[0][1], "HUH721010ALE601")
        self.assertEqual(recorded[0][2], "7JJLH50C")

    def test_isolated_eject_also_records_bridge_node(self):
        """停转未确认/隔离的弹出同样可能卸载了节点，也要记下来。"""
        recorded = self._run(Outcome(sleep_attempted=True))
        self.assertEqual(len(recorded), 1)

    def test_refused_eject_does_not_record(self):
        recorded = self._run(Outcome(error="磁盘不在管理白名单中，拒绝弹出。"))
        self.assertEqual(recorded, [])


class ConfigTargetTests(unittest.TestCase):
    """弹出记录的持久化：去重、最近的在前、上限 32、可清空。"""

    def setUp(self):
        ConfigManager._instance = None
        self.config = ConfigManager(filename="unittest_reactivation.json")
        self.config.config["reactivation_targets"] = []

    def tearDown(self):
        try:
            os.remove(self.config.filename)
        except OSError:
            pass
        ConfigManager._instance = None

    def test_add_dedup_and_order(self):
        self.config.add_reactivation_target("USB\\A", "m1", "s1")
        self.config.add_reactivation_target("USB\\B", "m2", "s2")
        self.config.add_reactivation_target("USB\\A", "m1", "s1")     # 重复：应提到最前且不新增
        entries = self.config.get_reactivation_targets()
        self.assertEqual([e["instance_id"] for e in entries], ["USB\\A", "USB\\B"])
        self.assertEqual(entries[0]["serial"], "s1")
        self.assertIn("time", entries[0])

    def test_capped_at_32(self):
        for i in range(40):
            self.config.add_reactivation_target(f"USB\\DEV{i}", f"model{i}")
        self.assertEqual(len(self.config.get_reactivation_targets()), 32)

    def test_clear(self):
        self.config.add_reactivation_target("USB\\A")
        self.config.clear_reactivation_targets()
        self.assertEqual(self.config.get_reactivation_targets(), [])

    def test_ignores_empty_instance_id(self):
        self.config.add_reactivation_target("")
        self.assertEqual(self.config.get_reactivation_targets(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
