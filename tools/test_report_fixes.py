"""错误报告暴露问题的回归测试（全部离线，不接触硬件）。

对应 2026-10 用户报告（报告服务器上 v1.3.91 的两份 + 本机日志）：
  P1 健康度误报：机械盘 SMART 0xE7(231)=0 被当成"SSD 寿命 0%" → 0 重映射/0 待处理
     的健康盘反复报"硬盘健康异常!"（HUH721010ALE601，8 次）。
  P3 休眠盘刷 ERROR：Sense 3A(MEDIUM NOT PRESENT) / IOCTL 失败被记 ERROR（单份报告 100+ 条）。
  P4 同一告警重复推送：同一条件 3 小时内弹 8 次。
  P5 未纳入管理的外置盘：关机时不会被停转，界面必须提示（本机实测 10 个设备全不匹配）。
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.hal.asm_commander import describe_not_ready_sense      # noqa: E402
from src.core.disk_whitelist import disk_id                      # noqa: E402
from src.ui.main_window import unmanaged_external_disks         # noqa: E402
from src.utils.smart_parser import SmartAttribute, SmartParser  # noqa: E402
from test_device_arrival import FakeConfig, make_monitor, new_disk  # noqa: E402


def attr(attr_id, raw, value=100, worst=100, name="x", name_cn="x"):
    return SmartAttribute(attr_id, name, name_cn, value, worst, raw)


# 取自报告里 7JJLH50C（HUH721010ALE601，10TB 机械盘）的真实属性：
# 重映射=0、待处理=0、离线不可纠正=0，唯一"异常"是 0xE7(231)=0。
REAL_HDD_ATTRS = [
    attr(0x01, 0, name="Read Error Rate"),
    attr(0x03, 25789595924, name="Spin Up Time"),
    attr(0x04, 68, name="Start/Stop Count"),
    attr(0x05, 0, name="Reallocated Sector Count", name_cn="重映射扇区计数"),
    attr(0x09, 15053, name="Power-On Hours"),
    attr(0x0C, 96, name="Power Cycle Count"),
    attr(0xC7, 2, name="UDMA CRC Error Count"),
    attr(0xC5, 0, name="Current Pending Sector", name_cn="待处理扇区"),
    attr(0xE7, 0, name="SSD Life Left", name_cn="SSD 剩余寿命"),
]


class HealthMisreportTests(unittest.TestCase):
    """P1：0xE7 是 SSD 属性，机械盘上不能作为判级依据。"""

    def test_hdd_with_zero_life_left_is_healthy(self):
        s = SmartParser.get_summary(REAL_HDD_ATTRS, is_ssd=False)
        self.assertEqual(s["status"], "Healthy", "机械盘 0xE7=0 不应报健康异常")
        self.assertNotIn("剩余寿命仅剩", s["health_advice"])
        self.assertIn("厂商私有含义", s["health_advice"])
        self.assertFalse(s["media_is_ssd"])

    def test_ssd_with_zero_life_left_still_warns(self):
        s = SmartParser.get_summary(REAL_HDD_ATTRS, is_ssd=True)
        self.assertEqual(s["status"], "Warning", "固态盘寿命耗尽必须继续告警")
        self.assertIn("剩余寿命仅剩 0%", s["health_advice"])

    def test_unknown_media_zero_life_left_is_not_a_warning(self):
        """媒体类型查不到、数值为 0：按厂商私有含义处理（实测机械盘如此），不误报。"""
        s = SmartParser.get_summary(REAL_HDD_ATTRS)
        self.assertEqual(s["status"], "Healthy")

    def test_unknown_media_small_life_left_still_warns(self):
        """未知媒体 + 1~9 这种"接近耗尽"的值：保守起见仍然告警。"""
        attrs = [a for a in REAL_HDD_ATTRS if a.id != 0xE7]
        attrs.append(attr(0xE7, 5, name="SSD Life Left"))
        s = SmartParser.get_summary(attrs)
        self.assertEqual(s["status"], "Warning")

    def test_real_pending_sectors_still_warn(self):
        """9/23 报告里的真警报（待处理 2992）不能被削弱。"""
        attrs = [a for a in REAL_HDD_ATTRS if a.id not in (0xE7, 0xC5)]
        attrs.append(attr(0xC5, 2992, name="Current Pending Sector"))
        s = SmartParser.get_summary(attrs, is_ssd=False)
        self.assertEqual(s["status"], "Warning")
        self.assertEqual(s["pending"], 2992)

    def test_real_reallocated_sectors_still_warn(self):
        attrs = [a for a in REAL_HDD_ATTRS if a.id not in (0xE7, 0x05)]
        attrs.append(attr(0x05, 8, name="Reallocated Sector Count"))
        s = SmartParser.get_summary(attrs, is_ssd=False)
        self.assertEqual(s["status"], "Warning")


class MediaDetectionTests(unittest.TestCase):
    """P1 配套：媒体类型判定（NVMe → 型号 → SMART 属性）。"""

    def test_nvme_is_ssd(self):
        m = make_monitor([new_disk()])
        self.assertTrue(m._detect_media_is_ssd(new_disk(), True, []))

    def test_model_hint_is_ssd(self):
        m = make_monitor([new_disk()])
        disk = new_disk(model="Samsung SSD 870 EVO 1TB")
        with patch.object(type(m), "_query_media_type", staticmethod(lambda index: None)):
            self.assertTrue(m._detect_media_is_ssd(disk, False, []))

    def test_spin_up_attribute_means_hdd(self):
        m = make_monitor([new_disk()])
        with patch.object(type(m), "_query_media_type", staticmethod(lambda index: None)):
            self.assertFalse(m._detect_media_is_ssd(new_disk(model="WDC WD80EAZZ"), False,
                                                    [attr(0x03, 1), attr(0x04, 1)]))

    def test_windows_media_type_wins(self):
        m = make_monitor([new_disk()])
        with patch.object(type(m), "_query_media_type", staticmethod(lambda index: False)):
            self.assertFalse(m._detect_media_is_ssd(new_disk(model="Teclast SSD 120GB"), False, []))
        m2 = make_monitor([new_disk()])
        with patch.object(type(m2), "_query_media_type", staticmethod(lambda index: True)):
            self.assertTrue(m2._detect_media_is_ssd(new_disk(model="WDC WD80EAZZ"), False, []))

    def test_result_is_cached(self):
        m = make_monitor([new_disk()])
        calls = []

        def spy(index):
            calls.append(index)
            return False

        with patch.object(type(m), "_query_media_type", staticmethod(spy)):
            m._detect_media_is_ssd(new_disk(), False, [])
            m._detect_media_is_ssd(new_disk(), False, [])
        self.assertEqual(len(calls), 1, "媒体类型不应反复查询 WMI")


class SenseClassificationTests(unittest.TestCase):
    """P3：休眠/未就绪的 sense 不是故障，不能记 ERROR。"""

    def _fixed(self, key, asc, ascq=0):
        data = bytearray(32)
        data[0] = 0x70
        data[2] = key
        data[12] = asc
        data[13] = ascq
        return bytes(data)

    def _desc(self, key, asc, ascq=0):
        return bytes([0x72, key, asc, ascq]) + b"\x00" * 28

    def test_medium_not_present_is_normal(self):
        for sense in (self._fixed(0x02, 0x3A), self._desc(0x02, 0x3A)):
            normal, why = describe_not_ready_sense(sense)
            self.assertTrue(normal)
            self.assertIn("休眠/停转", why)

    def test_becoming_ready_and_unit_attention_are_normal(self):
        self.assertTrue(describe_not_ready_sense(self._fixed(0x02, 0x04))[0])
        self.assertTrue(describe_not_ready_sense(self._fixed(0x06, 0x29))[0])
        self.assertTrue(describe_not_ready_sense(self._fixed(0x06, 0x28))[0])

    def test_any_not_ready_key_is_normal(self):
        normal, why = describe_not_ready_sense(self._fixed(0x02, 0x11))
        self.assertTrue(normal)
        self.assertIn("未就绪", why)

    def test_medium_error_still_errors(self):
        """真正的介质错误（key=3）必须继续按故障记录。"""
        self.assertFalse(describe_not_ready_sense(self._fixed(0x03, 0x11))[0])

    def test_hardware_error_still_errors(self):
        self.assertFalse(describe_not_ready_sense(self._fixed(0x04, 0x00))[0])

    def test_garbage_sense_is_not_normal(self):
        self.assertFalse(describe_not_ready_sense(b"")[0])
        self.assertFalse(describe_not_ready_sense(b"\x01\x02")[0])


class NotificationDedupTests(unittest.TestCase):
    """P4：同一条件不重复弹窗，数值变化时才再提醒。"""

    class FakeHistory:
        """历史管理器：只需不抛异常（真实现里异常会被外层 try 吞掉，通知就走不到）。"""
        def get_disk_history(self, serial):
            return None
        def update_disk_history(self, serial, attributes):
            return None

    class FakeCommand:
        def __init__(self, *a, **kw):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def identify_device(self):
            return b"id"
        def get_smart_data(self):
            return b"smart"
        @staticmethod
        def parse_identify_data(data):
            return ("WDC WD80EAZZ", "SERIAL-PENDING")

    def _run(self, m, pending_raw, asm_patch=None):
        attrs = [attr(0x01, 0), attr(0x09, 100), attr(0x05, 0), attr(0xC5, pending_raw)]
        with patch("src.core.monitor_service.ASMCommander", self.FakeCommand), \
             patch("src.core.monitor_service.ASMCommander.parse_identify_data",
                   staticmethod(lambda d: ("WDC WD80EAZZ", "SERIAL-PENDING")),
                   create=True), \
             patch("src.core.monitor_service.SmartParser.parse_512", return_value=attrs), \
             patch("src.core.monitor_service.SmartParser.get_summary",
                   side_effect=lambda a, h=None, is_ssd=None: {
                       "temp": 30, "status": "Warning", "reallocated": 0,
                       "pending": pending_raw, "crc_errors": 0, "power_on_hours": 100,
                       "health_advice": "", "attributes_analysis": {},
                       "ssd_life_left": None, "total_writes_gb": None,
                       "media_is_ssd": is_ssd}):
            m._check_all_smart_impl(force=False, target_disks=None)

    def _monitor(self):
        disk = new_disk(index=3, serial="SERIAL-PENDING", model="WDC WD80EAZZ")
        # 必须纳入白名单：未纳入管理的盘不做 SMART 探测（也就不会有健康告警）
        m = make_monitor([disk], whitelist={disk_id(disk)})
        m.history_manager = self.FakeHistory()
        m.notifications = []
        m.callback_notify = lambda title, msg: m.notifications.append((title, msg))
        return m

    def test_same_values_notify_once(self):
        m = self._monitor()
        self._run(m, 10)
        self._run(m, 10)
        self._run(m, 10)
        self.assertEqual(len(m.notifications), 1, "数值未变化不应重复弹窗")

    def test_changed_values_notify_again(self):
        m = self._monitor()
        self._run(m, 10)
        self._run(m, 12)
        self.assertEqual(len(m.notifications), 2, "待处理扇区增加必须再次提醒")

    def test_repeat_after_window(self):
        m = self._monitor()
        self._run(m, 10)
        serial = "SERIAL-PENDING"
        signature, _ = m._health_notice_state[serial]
        m._health_notice_state[serial] = (signature, 0)      # 假装上次提醒在很久以前
        self._run(m, 10)
        self.assertEqual(len(m.notifications), 2)


class UnmanagedHintTests(unittest.TestCase):
    """P5：未纳入管理的外置盘必须被识别出来（界面据此提示关机不会停转）。"""

    UNMANAGED = {
        "index": 6, "model": "Generic MassStorageClass USB Device", "is_removable": True,
        "pnp_id": "USBSTOR\\DISK&VEN_GENERIC&PROD_MASS\\000000001209&0",
        "managed_id": "USBSTOR\\DISK&VEN_GENERIC&PROD_MASS\\000000001209&0|000000001209",
    }

    def test_detects_unmanaged_external(self):
        got = unmanaged_external_disks([self.UNMANAGED], set())
        self.assertEqual(len(got), 1)

    def test_whitelisted_disk_is_not_reported(self):
        got = unmanaged_external_disks([self.UNMANAGED], {self.UNMANAGED["managed_id"]})
        self.assertEqual(got, [])

    def test_internal_disk_is_ignored(self):
        internal = dict(self.UNMANAGED, is_removable=False,
                        pnp_id="SCSI\\DISK&VEN_WDC&PROD_WD80EAZZ\\4&1&0&000000")
        self.assertEqual(unmanaged_external_disks([internal], set()), [])

    def test_disk_without_managed_id_is_ignored(self):
        unknown = dict(self.UNMANAGED, managed_id="")
        self.assertEqual(unmanaged_external_disks([unknown], set()), [])

    def test_current_machine_case_all_unmanaged(self):
        """本机实测：4 个 Generic MassStorageClass（同一个序列号 000000001209）+ 2 个内置新盘，
        白名单里只有旧柜子 → 必须全部识别为"未纳入管理"，否则用户不知道关机不会停转。"""
        data = [dict(self.UNMANAGED, index=i,
                     managed_id=self.UNMANAGED["managed_id"].replace("1209", "1209"))
                for i in (6, 7, 8, 9)]
        data.append({"index": 1, "model": "WDC WUH721816ALE6L4", "is_removable": False,
                     "pnp_id": "SCSI\\DISK&VEN_WDC\\PROD_WUH721816ALE6L4\\4&2&0&000000",
                     "managed_id": "SCSI\\DISK&VEN_WDC\\PROD_WUH721816ALE6L4\\4&2&0&000000|2BJBSYPN"})
        stale_whitelist = {
            "SCSI\\DISK&VEN_ASMT&PROD_ASMT105X\\7&3155961F&0&000000|A000BBBBAAAA",
            "SCSI\\DISK&VEN_STORMFOR&PROD_D4_DAS\\7&38F487CF&0&000000|1740BBBBAAAA",
        }
        got = unmanaged_external_disks(data, stale_whitelist)
        self.assertEqual(len(got), 4)
        self.assertTrue(all(d["is_removable"] for d in got))


if __name__ == "__main__":
    unittest.main(verbosity=2)
