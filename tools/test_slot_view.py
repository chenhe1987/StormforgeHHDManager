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
        key = MonitorService._slot_key(BAY_A_PNP, BAY_A_SN)
        self.assertIn(key, m._slots)
        self.assertEqual(m._slots[key]["state"], "present")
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
        key = MonitorService._slot_key(BAY_B_PNP, BAY_B_SN)
        self.assertIn(key, m._slots, "同柜子的缺失槽位必须补种出来（用于历史记录）")
        self.assertEqual(m._slots[key]["state"], "unknown")
        self.assertGreater(m._slots[key]["seeded_at"], 0)

    def test_does_not_seed_slot_of_absent_enclosure(self):
        """柜子不在位时不凭空造槽位（避免界面出现一堆幽灵槽位）。"""
        present = bay(BAY_A_PNP, BAY_A_SN)
        other_id = f"{OTHER_PNP.upper()}|{OTHER_SN}"
        m = make_slot_monitor([present], whitelist={disk_id(present), other_id})
        m._learn_slots([present])
        self.assertNotIn(MonitorService._slot_key(OTHER_PNP, OTHER_SN), m._slots)

    def test_persists_inventory(self):
        m = make_slot_monitor([bay(BAY_A_PNP, BAY_A_SN)])
        m._learn_slots([bay(BAY_A_PNP, BAY_A_SN)])
        self.assertTrue(m.config_manager.get_slot_inventory())
        stored = {s.get("slot_key") for s in m.config_manager.get_slot_inventory()}
        self.assertIn(MonitorService._slot_key(BAY_A_PNP, BAY_A_SN), stored)


class SlotPlaceholderTests(unittest.TestCase):
    """B/C: 只显示近期可恢复槽位；历史槽位折叠。"""

    def _record(self, key, state, model="", ata="", ejected_at=None, last_seen=None):
        now = int(time.time())
        return {
            "slot_key": key, "slot_id": "", "pnp_id": "", "serial": key.split("|")[-1],
            "enclosure": key.split("|")[0], "model": model, "ata_serial": ata,
            "last_seen": now if last_seen is None else last_seen,
            "ejected_at": now if ejected_at is None else ejected_at,
            "seeded_at": 0, "state": state,
        }

    def _monitor(self):
        present = bay(BAY_A_PNP, BAY_A_SN, model="WUH721816ALE6L4", index=6)
        m = make_slot_monitor([present])
        present_key = MonitorService._slot_key(BAY_A_PNP, BAY_A_SN)
        ejected_key = MonitorService._slot_key(BAY_B_PNP, BAY_B_SN)
        m._slots = {
            present_key: self._record(present_key, "present", "WUH721816ALE6L4"),
            ejected_key: self._record(ejected_key, "ejected", "HUH721010ALE601", "7JJLH50C"),
        }
        return m, present, ejected_key

    def test_recent_ejected_slot_is_visible(self):
        m, present, ejected_key = self._monitor()
        view = m.get_slot_view([{"index": 6, "pnp_id": BAY_A_PNP, "serial": BAY_A_SN}])
        self.assertEqual(len(view["rows"]), 1)
        row = view["rows"][0]
        self.assertTrue(row["slot_missing"])
        self.assertEqual(row["slot_key"], ejected_key)
        self.assertEqual(row["model"], "HUH721010ALE601")
        self.assertEqual(row["slot_ata_serial"], "7JJLH50C")
        self.assertIn("恢复槽位", row["status"])

    def test_failed_offline_slot_is_visible_with_hint(self):
        m, present, ejected_key = self._monitor()
        m._slots[ejected_key]["state"] = "failed_offline"
        view = m.get_slot_view([{"index": 6, "pnp_id": BAY_A_PNP, "serial": BAY_A_SN}])
        self.assertEqual(view["rows"][0]["slot_state"], "failed_offline")
        self.assertIn("弹出失败", view["rows"][0]["status"])

    def test_old_ejected_slot_is_folded_to_hidden(self):
        m, present, ejected_key = self._monitor()
        m._slots[ejected_key]["ejected_at"] = int(time.time()) - 48 * 3600
        m._slots[ejected_key]["last_seen"] = m._slots[ejected_key]["ejected_at"]
        view = m.get_slot_view([{"index": 6, "pnp_id": BAY_A_PNP, "serial": BAY_A_SN}])
        self.assertEqual(view["rows"], [], "超过 24 小时的弹出记录不再占列表行")
        self.assertEqual(len(view["hidden"]), 1)

    def test_unknown_history_never_visible(self):
        m, present, ejected_key = self._monitor()
        m._slots[ejected_key].update(state="unknown", model="")
        view = m.get_slot_view([{"index": 6, "pnp_id": BAY_A_PNP, "serial": BAY_A_SN}])
        self.assertEqual(view["rows"], [], "白名单补种的历史槽位不占列表行")
        self.assertEqual(len(view["hidden"]), 1)

    def test_visible_rows_capped_at_two(self):
        m = make_slot_monitor([])
        now = int(time.time())
        for i, pnp in enumerate((BAY_A_PNP, BAY_B_PNP, OTHER_PNP)):
            key = MonitorService._slot_key(pnp, f"{i}000BBBBAAAA")
            m._slots[key] = self._record(key, "ejected", f"DISK{i}", ejected_at=now - i)
        view = m.get_slot_view([])
        self.assertEqual(len(view["rows"]), MonitorService.MAX_VISIBLE_SLOT_ROWS)
        self.assertEqual(len(view["hidden"]), 1)

    def test_absent_enclosure_unknown_hidden(self):
        m = make_slot_monitor([])
        key = MonitorService._slot_key(OTHER_PNP, OTHER_SN)
        m._slots[key] = self._record(key, "unknown")
        view = m.get_slot_view([])
        self.assertEqual(view["rows"], [])
        self.assertEqual(len(view["hidden"]), 1, "历史槽位仍在弹窗里可查")

    def test_eject_marks_slot_state(self):
        m, present, ejected_key = self._monitor()
        m._slots[ejected_key]["state"] = "present"
        m.mark_slot_ejected(6)
        present_key = MonitorService._slot_key(BAY_A_PNP, BAY_A_SN)
        self.assertEqual(m._slots[present_key]["state"], "ejected")
        m.mark_slot_failed(6)
        self.assertEqual(m._slots[present_key]["state"], "failed_offline")

    def test_is_slot_present_accepts_canonical_and_legacy(self):
        m, present, _ = self._monitor()
        m.cached_disks = [present]
        key = MonitorService._slot_key(BAY_A_PNP, BAY_A_SN)
        self.assertTrue(m.is_slot_present(key))
        self.assertTrue(m.is_slot_present(disk_id(present)), "兼容旧的 pnp|serial 身份")
        self.assertFalse(m.is_slot_present(MonitorService._slot_key(OTHER_PNP, OTHER_SN)))

    def test_remove_slot_record(self):
        m, _, ejected_key = self._monitor()
        self.assertTrue(m.remove_slot_record(ejected_key))
        self.assertNotIn(ejected_key, m._slots)
        self.assertFalse(m.remove_slot_record(ejected_key))

    def test_prune_stale_unknown_records(self):
        m = make_slot_monitor([])
        old_key = MonitorService._slot_key(BAY_A_PNP, BAY_A_SN)
        old = self._record(old_key, "unknown", last_seen=0)
        old["seeded_at"] = int(time.time()) - 30 * 86400
        fresh_key = MonitorService._slot_key(BAY_B_PNP, BAY_B_SN)
        fresh = self._record(fresh_key, "unknown")
        fresh["seeded_at"] = int(time.time())
        m._slots = {old_key: old, fresh_key: fresh}
        m._prune_slots()
        self.assertNotIn(old_key, m._slots, "超过 14 天未见的历史槽位应自动清理")
        self.assertIn(fresh_key, m._slots)

    def test_canonical_merges_scsi_and_usbstor_identity(self):
        """同一盘位的 SCSI 磁盘节点与 USBSTOR 桥占位必须合并成一条槽位记录。"""
        m = make_slot_monitor([])
        scsi_pnp = BAY_A_PNP
        usbstor_pnp = "USBSTOR\\DISK&VEN_ASMT&PROD_ASMT105X&REV_0\\AAAABBBB002C&0"
        m._slots = {}
        m._learn_slots([bay(scsi_pnp, BAY_A_SN)])
        before = len(m._slots)
        m._upsert_slot(usbstor_pnp, BAY_A_SN, state="present")
        self.assertEqual(len(m._slots), before, "同一槽位的两种身份应归并到一条记录")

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
        """未在位槽位行内必须自带「恢复槽位」按钮（不用先选中再去右边找）。"""
        self.assertIn("_reactivate_slot_from_row", self.text)
        self.assertIn('slot_action = QPushButton("恢复槽位")', self.text)

    def test_global_button_named_all_slots(self):
        self.assertIn("重新识别全部槽位", self.text)

    def test_history_folded_row_and_dialog_exist(self):
        self.assertIn("slot_summary", self.text)
        self.assertIn("SlotHistoryDialog", self.text)
        self.assertIn("历史槽位", self.text)

    def test_refresh_hint_mentions_difference(self):
        """刷新提示必须写清「刷新」= 只读 SMART，不能恢复被弹出的盘位。"""
        self.assertIn("无法恢复被弹出的盘位", self.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
