"""按槽位显示的回归测试（离线）。

用户实测问题（v1.3.94）：上一个版本里安全弹出了某块硬盘，升级打开后**这块盘/这个盘位
完全消失**，找不到任何"刷新这个槽位"的入口，也就无法让系统再认出它。

根因：界面列表完全由"当前枚举到的磁盘"驱动。安全弹出会卸载该盘位的 USB 桥节点，
枚举里就没有这个盘位了 → 没有行 → 没有按钮。

修复（v1.3.95）：
  A. 持久化"槽位清单"，用最近枚举 + 白名单补种，把"已知但当前不在位"的槽位补成占位行；
  B. 占位行可选中 → 右侧「重新识别此盘位」只恢复该槽位；
  C. 安全弹出时把槽位标记为 ejected，界面显示"已安全弹出，槽位待恢复"；
  D. 全局「重新识别盘位」按钮移到列表上方（以前在底部设置区，用户找不到）。
"""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.core.bay_reactivation import reactivate_bays                # noqa: E402
from src.core.disk_whitelist import disk_id                          # noqa: E402
from src.core.monitor_service import MonitorService                  # noqa: E402
from src.hal.win32_api import Win32API                               # noqa: E402
from src.ui.main_window import unmanaged_external_disks              # noqa: E402
from test_bay_reactivation import Enumerator, FakeDisk, FakeMonitor    # noqa: E402
from test_device_arrival import FakeConfig, make_monitor, new_disk     # noqa: E402

# 同一个 ASMT 柜子的两个盘位（pnp 的 VEN_/PROD_ 相同 → 同一 enclosure）
BAY_A_PNP = "SCSI\\DISK&VEN_ASMT&PROD_ASMT105X\\7&8747CBD&0&000000"
BAY_A_SN = "8000BBBBAAAA"
BAY_B_PNP = "SCSI\\DISK&VEN_ASMT&PROD_ASMT105X\\7&3155961F&0&000000"
BAY_B_SN = "9000BBBBAAAA"
# 另一个柜子（不应被误补种）
OTHER_PNP = "SCSI\\DISK&VEN_STORMFOR&PROD_D4_DAS\\7&263AD72A&0&000000"
OTHER_SN = "0740BBBBAAAA"


def bay(pnp, serial, model="WDC WD80EAZZ", index=3, removable=True):
    return new_disk(index=index, serial=serial, pnp=pnp, model=model)


def make_slot_monitor(disks, whitelist=()):
    config = FakeConfig(whitelist=set(whitelist))
    m = make_monitor(list(disks), whitelist=set(whitelist), config=config)
    m._slots = {}
    return m


class SlotLearningTests(unittest.TestCase):
    """A: 学习在位槽位 + 按白名单补种缺失槽位。"""

    def test_learns_external_slots_only(self):
        m = make_slot_monitor([bay(BAY_A_PNP, BAY_A_SN)], whitelist={disk_id(bay(BAY_A_PNP, BAY_A_SN))})
        m._learn_slots([bay(BAY_A_PNP, BAY_A_SN)])
        self.assertIn(disk_id(bay(BAY_A_PNP, BAY_A_SN)), m._slots)
        # 内置盘不进槽位清单（is_removable=False）
        internal = FakeDisk(0, "HGST HUS728T8TALE6L4", "VRJ3VBHK",
                            "SCSI\\DISK&VEN_HGST&PROD_HUS728T8TALE6L4\\4&2EE479D7&0&050000",
                            removable=False)
        m._learn_slots([internal, bay(BAY_A_PNP, BAY_A_SN)])
        self.assertEqual(len([s for s in m._slots.values() if s["slot_id"].endswith("VRJ3VBHK")]), 0)

    def test_seeds_missing_slot_of_present_enclosure(self):
        """老版本弹出了 BAY_B：升级后枚举里只有 BAY_A，仍要补出 BAY_B 槽位。"""
        present = bay(BAY_A_PNP, BAY_A_SN)
        missing_id = f"{BAY_B_PNP.upper()}|{BAY_B_SN}"
        m = make_slot_monitor([present], whitelist={disk_id(present), missing_id})
        m._learn_slots([present])
        self.assertIn(missing_id, m._slots, "同柜子的缺失槽位必须补种出来")
        self.assertEqual(m._slots[missing_id]["state"], "unknown")
        self.assertEqual(m._slots[missing_id]["enclosure"],
                         MonitorService._enclosure_of(BAY_A_PNP))

    def test_does_not_seed_slot_of_absent_enclosure(self):
        """柜子不在位时不凭空造槽位（避免界面出现一堆幽灵槽位）。"""
        present = bay(BAY_A_PNP, BAY_A_SN)
        other_id = f"{OTHER_PNP.upper()}|{OTHER_SN}"
        m = make_slot_monitor([present], whitelist={disk_id(present), other_id})
        m._learn_slots([present])
        self.assertNotIn(other_id, m._slots)

    def test_persists_inventory(self):
        m = make_slot_monitor([bay(BAY_A_PNP, BAY_A_SN)])
        m._learn_slots([bay(BAY_A_PNP, BAY_A_SN)])
        self.assertTrue(m.config_manager.get_slot_inventory())
        stored = {s["slot_id"] for s in m.config_manager.get_slot_inventory()}
        self.assertIn(disk_id(bay(BAY_A_PNP, BAY_A_SN)), stored)


class SlotPlaceholderTests(unittest.TestCase):
    """B/C: 占位行生成规则。"""

    def _monitor_with_two_bays(self):
        present = bay(BAY_A_PNP, BAY_A_SN, model="WUH721816ALE6L4", index=6)
        m = make_slot_monitor([present])
        m._slots = {
            disk_id(present): dict(slot_id=disk_id(present), pnp_id=BAY_A_PNP,
                                   serial=BAY_A_SN, enclosure=MonitorService._enclosure_of(BAY_A_PNP),
                                   model="WUH721816ALE6L4", ata_serial="4JG1AKBZ",
                                   last_seen=int(time.time()), state="present"),
            f"{BAY_B_PNP.upper()}|{BAY_B_SN}": dict(
                slot_id=f"{BAY_B_PNP.upper()}|{BAY_B_SN}", pnp_id=BAY_B_PNP, serial=BAY_B_SN,
                enclosure=MonitorService._enclosure_of(BAY_B_PNP),
                model="HUH721010ALE601", ata_serial="7JJLH50C",
                last_seen=int(time.time()) - 60, state="ejected"),
        }
        return m, present

    def test_missing_slot_row_generated(self):
        m, present = self._monitor_with_two_bays()
        rows = m.get_slot_placeholders([{"index": 6, "managed_id": disk_id(present)}])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["slot_missing"])
        self.assertEqual(row["managed_id"], f"{BAY_B_PNP.upper()}|{BAY_B_SN}")
        self.assertEqual(row["model"], "HUH721010ALE601")
        self.assertEqual(row["slot_ata_serial"], "7JJLH50C")
        self.assertIn("已安全弹出", row["status"])

    def test_present_slot_not_placeholder(self):
        m, present = self._monitor_with_two_bays()
        rows = m.get_slot_placeholders([{"index": 6, "managed_id": disk_id(present)}])
        self.assertNotIn(disk_id(present), [r["managed_id"] for r in rows])

    def test_absent_enclosure_hidden_unless_ejected(self):
        m = make_slot_monitor([])
        m._slots = {
            "SCSI\\DISK&VEN_OTHER\\1&2|1234BBBBAAAA": dict(
                slot_id="SCSI\\DISK&VEN_OTHER\\1&2|1234BBBBAAAA",
                pnp_id="SCSI\\DISK&VEN_OTHER\\1&2", serial="1234BBBBAAAA",
                enclosure="DISK&VEN_OTHER&PROD_X", model="X", ata_serial="",
                last_seen=0, state="unknown"),
        }
        m.cached_disks = []
        self.assertEqual(m.get_slot_placeholders([]), [], "整柜不在位且未弹出 → 不显示")
        m._slots["SCSI\\DISK&VEN_OTHER\\1&2|1234BBBBAAAA"]["state"] = "ejected"
        self.assertEqual(len(m.get_slot_placeholders([])), 1, "刚弹出的槽位仍要显示，便于恢复")

    def test_eject_marks_slot_state(self):
        m, present = self._monitor_with_two_bays()
        m.mark_slot_ejected(6)
        self.assertEqual(m._slots[disk_id(present)]["state"], "ejected")
        m.mark_disk_ejected(BAY_A_SN, 6)
        self.assertEqual(m._slots[disk_id(present)]["state"], "ejected")

    def test_is_slot_present(self):
        m, present = self._monitor_with_two_bays()
        m.cached_disks = [present]
        self.assertTrue(m.is_slot_present(disk_id(present)))
        self.assertFalse(m.is_slot_present("SCSI\\X|Y"))

    def test_placeholder_excluded_from_unmanaged_hint(self):
        rows = [{"is_removable": True, "managed_id": "SCSI\\X|Y", "slot_missing": True}]
        self.assertEqual(unmanaged_external_disks(rows, set()), [])


class SlotReactivationTests(unittest.TestCase):
    """B: 指定槽位恢复时传 pnp 锚点，并回报该槽位是否恢复。"""

    def _run(self, slots_after, slot_id):
        monitor = FakeMonitor()
        monitor.is_slot_present = lambda sid: sid in {disk_id(d) for d in slots_after}
        captured = {}

        def fake_reenumerate(ids):
            captured["ids"] = list(ids)
            return {"anchors": [], "reenumerated": [], "failed": []}

        with patch.object(Win32API, "reenumerate_usb_buses", staticmethod(fake_reenumerate)), \
             patch.object(Win32API, "rescan_bus", staticmethod(lambda deep=False: {"root": True})), \
             patch.object(MonitorService, "rescan_devices", return_value={}):
            result = reactivate_bays(monitor, wait_seconds=0, sleep=lambda s: None,
                                     enumerate_disks=Enumerator([], slots_after),
                                     extra_ids=[BAY_B_PNP], slot_id=slot_id)
        return result, captured

    def test_slot_recovered(self):
        target = bay(BAY_B_PNP, BAY_B_SN)
        result, captured = self._run([target], slot_id=disk_id(target))
        self.assertIn(BAY_B_PNP, captured["ids"], "按槽位恢复时应把该槽位 pnp 作为锚点")
        self.assertTrue(result["slot_present"])

    def test_slot_not_recovered(self):
        result, _ = self._run([], slot_id=f"{BAY_B_PNP.upper()}|{BAY_B_SN}")
        self.assertFalse(result["slot_present"])

    def test_no_slot_means_none(self):
        result, _ = self._run([], slot_id=None)
        self.assertIsNone(result["slot_present"])


class UiWiringStaticTests(unittest.TestCase):
    """静态检查：防止再次出现"同一控件被加进两个布局"这类把整页 UI 弄坏的错误。

    v1.3.95 实测：把「重新识别盘位」按钮从底部设置区移到列表上方时，漏删了
    `self.settings_layout.addWidget(self.reactivate_btn)` → 同一控件被加进两个布局，
    Qt 会把它重新 parent，整个侧栏布局错乱（用户反馈"整个ui界面坏掉了"）。
    """

    @classmethod
    def setUpClass(cls):
        cls.text = (Path(__file__).resolve().parents[1]
                    / "src" / "ui" / "main_window.py").read_text(encoding="utf-8")

    def test_reactivate_button_added_to_exactly_one_layout(self):
        self.assertEqual(self.text.count("addWidget(self.reactivate_btn)"), 1)

    def test_no_leftover_in_settings_layout(self):
        self.assertNotIn("settings_layout.addWidget(self.reactivate_btn)", self.text)

    def test_right_side_reactivate_button_removed(self):
        """右侧「重新识别此盘位」与左侧槽位行重复，v1.3.98 已删除（只保留左侧入口）。"""
        self.assertNotIn("reactivate_slot_btn", self.text)

    def test_button_labels_have_no_special_glyphs(self):
        """特殊符号（如 ⟳）在部分字体下会渲染成方块，看起来像 UI 坏了。"""
        for glyph in ("⟳", "↻", "⏻"):
            self.assertNotIn(glyph, self.text)

    def test_placeholder_row_has_inline_action(self):
        """未在位槽位行内必须自带「重新识别」按钮（不用先选中再去右边找）。"""
        self.assertIn("_reactivate_slot_from_row", self.text)
        self.assertIn('slot_action = QPushButton("重新识别")', self.text)

    def test_refresh_hint_mentions_difference(self):
        """刷新提示必须写清「刷新」= 只读 SMART，不能恢复被弹出的盘位。"""
        self.assertIn("无法恢复被弹出的盘位", self.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
