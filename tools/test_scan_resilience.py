"""扫描健壮性回归测试（离线）：刷新卡住 + 同盘位换盘缓存。

对应 2026-10-29 v1.3.93 实机日志：
  盘位 3 型号为空（无介质/未就绪）→ SAT-16/SAT-12/ATA/WMI 各等 6 秒，
  单轮空转 19~45 秒；用户点「刷新硬盘状态」时 check_all_smart(force=True) 无限
  等锁（日志里 5 次"等待其他扫描任务完成..."），按钮一直停在"正在刷新"。

修复：
  A. 无介质/未就绪盘位直接给状态 + 退避，不做 20 秒的无谓重试；
  B. 连续失败退避（默认 5 分钟），设备变化时自动解除；
  C. 手动刷新限时等锁，超时返回 busy（界面给友好提示）；
  D. 定时调度在"手动刷新等待中"让路，避免饥饿；
  E. 同一盘位换盘时按真实 ATA 序列号识别并作废旧盘缓存。
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.core.monitor_service import (                     # noqa: E402
    MonitorService, _probe_state, _set_probe_backoff,
)
from src.utils.smart_parser import SmartAttribute           # noqa: E402
from test_device_arrival import FakeConfig, make_monitor, new_disk  # noqa: E402

BAY_SERIAL = "8000BBBBAAAA"          # 实机日志里"无介质/未就绪"的盘位
REAL_SN = "7JJLH50C"
OLD_SN = "4JG1AKBZ"


def attr(attr_id, raw):
    return SmartAttribute(attr_id, f"0x{attr_id:02X}", "x", 100, 100, raw)


class ExplodingCommander:
    """任何探测尝试都算失败：用来证明"没有做无谓读取"。"""
    attempts = 0

    def __init__(self, *args, **kwargs):
        ExplodingCommander.attempts += 1
        raise AssertionError("不应为无介质/退避中的盘位发起读取")


class FakeCommander:
    """IDENTIFY 返回指定真实序列号，SMART 返回一组属性。"""
    attempts = 0
    real_serial = REAL_SN
    identify_ok = True
    smart_ok = True
    tur_ok = False

    def __init__(self, *args, **kwargs):
        FakeCommander.attempts += 1
        self.drive_index = kwargs.get("index", args[0] if args else 0)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def identify_device(self):
        return b"identify" if self.identify_ok else None

    def get_smart_data(self):
        return b"smart" if self.smart_ok else None

    def is_responding(self):
        return self.tur_ok

    @staticmethod
    def parse_identify_data(data):
        return ("WDC WD80EAZZ", FakeCommander.real_serial)


def make_probe_monitor(disk, whitelist=None):
    config = FakeConfig(whitelist=whitelist or {})
    m = make_monitor([disk], whitelist=whitelist or set(), config=config)
    m.history_manager = type("H", (), {
        "get_disk_history": lambda self, serial: None,
        "update_disk_history": lambda self, serial, attrs: None,
    })()
    m.notifications = []
    m.callback_notify = lambda title, msg: m.notifications.append((title, msg))
    return m


def run_probe(m, attrs=None, summary_status="Healthy"):
    attrs = attrs if attrs is not None else [attr(0x05, 0), attr(0xC5, 0), attr(0x09, 100)]
    with patch("src.core.monitor_service.ASMCommander", FakeCommander), \
         patch("src.core.monitor_service.SmartParser.parse_512", return_value=attrs), \
         patch("src.core.monitor_service.SmartParser.get_summary",
               side_effect=lambda a, h=None, is_ssd=None: {
                   "temp": 30, "status": summary_status, "reallocated": 0,
                   "pending": 0, "crc_errors": 0, "power_on_hours": 100,
                   "health_advice": "", "attributes_analysis": {},
                   "ssd_life_left": None, "total_writes_gb": None,
                   "media_is_ssd": is_ssd}):
        m._check_all_smart_impl(force=False, target_disks=None)
    return m.pushed[-1] if m.pushed else []


class EmptyBayTests(unittest.TestCase):
    """A: 型号为空的盘位（无介质/未就绪）不应发起读取，也不该拖慢扫描。"""

    def setUp(self):
        ExplodingCommander.attempts = 0

    def test_empty_model_is_not_probed(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander):
            rows = run_probe(m)
        self.assertEqual(ExplodingCommander.attempts, 0, "无介质盘位不应发起任何读取")
        row = next(r for r in rows if r.get("index") == 3)
        self.assertEqual(row["status"], "无介质/未就绪")
        self.assertIn("空盘位", row["model"])
        backoff = _probe_state(m).get(BAY_SERIAL)
        self.assertIsNotNone(backoff, "应记录退避，避免下一轮继续空转")
        self.assertGreater(backoff[1], time.time())

    def test_whitespace_model_treated_as_empty(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="   ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander):
            rows = run_probe(m)
        self.assertEqual(ExplodingCommander.attempts, 0)
        self.assertEqual(next(r for r in rows if r["index"] == 3)["status"], "无介质/未就绪")


class BackoffTests(unittest.TestCase):
    """B: 连续失败退避，成功/设备变化时解除。"""

    def setUp(self):
        FakeCommander.attempts = 0
        FakeCommander.real_serial = REAL_SN
        FakeCommander.identify_ok = True
        FakeCommander.smart_ok = True
        FakeCommander.tur_ok = False

    def test_backoff_skips_probe(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        _set_probe_backoff(m, BAY_SERIAL, "读取失败", time.time(), failures=2)
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander):
            rows = run_probe(m)
        self.assertEqual(ExplodingCommander.attempts, 0)
        row = next(r for r in rows if r["index"] == 3)
        self.assertIn("读取失败", row["status"])
        self.assertIn("分后重试", row["status"])

    def test_expired_backoff_probes_again(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        _set_probe_backoff(m, BAY_SERIAL, "读取失败", time.time() - 1000, failures=2)
        rows = run_probe(m)
        self.assertGreaterEqual(FakeCommander.attempts, 1, "退避过期后应重试")
        self.assertNotIn(BAY_SERIAL, _probe_state(m), "读取成功后应清除退避")
        self.assertEqual(next(r for r in rows if r["index"] == 3)["status"], "Healthy")

    def test_failed_probe_creates_backoff_after_threshold(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        FakeCommander.identify_ok = False
        FakeCommander.smart_ok = False
        FakeCommander.tur_ok = True          # TUR 有响应 → 不是休眠，属"读取失败"

        def failing_run():
            with patch("src.core.monitor_service.ASMCommander", FakeCommander), \
                 patch("src.core.monitor_service.SmartParser.parse_512", return_value=[]):
                m._check_all_smart_impl(force=False, target_disks=None)
            return m.pushed[-1] if m.pushed else []

        rows = failing_run()
        self.assertEqual(next(r for r in rows if r["index"] == 3)["status"], "Read Failed")
        rows = failing_run()                 # 第二次失败 → 进入退避
        backoff = _probe_state(m).get(BAY_SERIAL)
        self.assertIsNotNone(backoff)
        self.assertGreater(backoff[1], time.time())
        self.assertEqual(backoff[0], MonitorService.PROBE_BACKOFF_FAILURES)
        attempts_before = FakeCommander.attempts
        failing_run()                        # 第三次：退避中，不再尝试
        self.assertEqual(FakeCommander.attempts, attempts_before, "退避中不应再次读取")


class BaySwapCacheTests(unittest.TestCase):
    """E: 同一盘位换另一块盘 → 旧盘的缓存/UI 行必须作废。"""

    def setUp(self):
        FakeCommander.real_serial = REAL_SN
        FakeCommander.identify_ok = True
        FakeCommander.smart_ok = True
        FakeCommander.tur_ok = False

    def test_swap_invalidates_previous_disk_cache(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        # 模拟"这个盘位上一块盘"留下的缓存
        m._bay_real_serials[BAY_SERIAL] = OLD_SN
        m.disk_health_status[OLD_SN] = {"status": "Warning"}
        m._health_notice_state[OLD_SN] = (("Warning", 9, 0, 0, None), time.time())
        m.last_ui_data = [{"index": 3, "serial": OLD_SN, "model": "OLD DISK",
                           "status": "Warning", "temp": "50C"}]

        rows = run_probe(m)

        self.assertEqual(m._bay_real_serials[BAY_SERIAL], REAL_SN)
        self.assertNotIn(OLD_SN, m.disk_health_status, "旧盘健康摘要必须作废")
        self.assertNotIn(OLD_SN, m._health_notice_state, "旧盘告警去重状态必须作废")
        self.assertFalse([r for r in m.last_ui_data if r.get("serial") == OLD_SN],
                         "旧盘 UI 行必须移除，不能沿用给新盘")
        row = next(r for r in rows if r["index"] == 3)
        self.assertEqual(row["serial"], REAL_SN)
        self.assertEqual(row["temp"], "30°C")

    def test_same_disk_does_not_invalidate(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        m._bay_real_serials[BAY_SERIAL] = REAL_SN
        m.disk_health_status[REAL_SN] = {"status": "Healthy"}
        run_probe(m)
        self.assertEqual(m.disk_health_status.get(REAL_SN, {}).get("status"), "Healthy")
        self.assertEqual(m._bay_real_serials[BAY_SERIAL], REAL_SN)


class ManualRefreshLockTests(unittest.TestCase):
    """C: 手动刷新限时等锁；D: 定时调度让路。"""

    def _monitor(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_probe_monitor(disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        m.MANUAL_REFRESH_LOCK_TIMEOUT = 0.2
        return m

    def test_manual_refresh_times_out_as_busy(self):
        m = self._monitor()
        started = threading.Event()
        release = threading.Event()

        def holder():
            with m.scan_lock:
                started.set()
                release.wait(5)

        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        started.wait(2)
        try:
            outcome = m.check_all_smart(force=True)
        finally:
            release.set()
            thread.join(2)
        self.assertEqual(outcome, {"busy": True, "skipped": "lock_timeout"})
        self.assertFalse(m._manual_refresh_pending, "超时后必须清掉手动刷新标记")

    def test_scheduled_scan_yields_while_manual_refresh_waits(self):
        m = self._monitor()
        m._manual_refresh_pending = True
        with patch.object(MonitorService, "check_specific_disks") as check:
            m.check_disks_schedule()
        self.assertFalse(check.called, "手动刷新等待期间定时检测应让路")

    def test_successful_refresh_reports_ok(self):
        m = self._monitor()
        with patch.object(MonitorService, "_check_all_smart_impl") as impl:
            outcome = m.check_all_smart(force=True)
        self.assertTrue(impl.called)
        self.assertEqual(outcome, {"ok": True, "skipped": None})


class DeviceChangeClearsBackoffTests(unittest.TestCase):
    """B: 设备变化（重新插入/换盘）要立刻解除退避，否则新盘要等 5 分钟。"""

    def test_rescan_clears_backoff_for_changed_bay(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="WDC WD80EAZZ")
        m = make_monitor([disk], whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})
        m._device_fingerprints = {3: (disk.pnp_id, BAY_SERIAL, "OLD MODEL")}
        _set_probe_backoff(m, BAY_SERIAL, "读取失败", time.time(), failures=2)
        self.assertIn(BAY_SERIAL, _probe_state(m))

        new = new_disk(index=3, serial=BAY_SERIAL, model="WUH721816ALE6L4")
        m.next_disks = [new]
        with patch.object(MonitorService, "_placeholder_rows", return_value=[]):
            m.rescan_devices(reason="manual-reactivate")
        self.assertNotIn(BAY_SERIAL, _probe_state(m), "换盘/重插后应解除退避")


class BackoffNoSpamTests(unittest.TestCase):
    """退避生效后不能反复告警/反复进入检测（v1.3.95 实测 1 分钟刷 10 条 WARNING）。"""

    def _monitor(self):
        disk = new_disk(index=3, serial=BAY_SERIAL, model="")
        return make_probe_monitor(
            disk, whitelist={f"{disk.pnp_id.upper()}|{BAY_SERIAL}"})

    def test_empty_bay_logs_warning_once(self):
        m = self._monitor()
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander), \
             patch("src.core.monitor_service.logging") as fake_log:
            for _ in range(5):
                m._check_all_smart_impl(force=False, target_disks=None)
        warnings = [call for call in fake_log.warning.call_args_list
                    if "暂停检测" in str(call)]
        self.assertEqual(len(warnings), 1, "重复进入空槽位时不应反复告警")

    def test_empty_bay_defers_schedule(self):
        m = self._monitor()
        before = time.time()
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander):
            m._check_all_smart_impl(force=False, target_disks=None)
        last = m.disk_last_check_times.get(BAY_SERIAL)
        self.assertIsNotNone(last, "空槽位也要标记已检查，避免每 10 秒重复进入")
        interval = m.config_manager.get_disk_interval(BAY_SERIAL)
        # 反解：now - last = interval - 300 → 300 秒后正好到期
        self.assertAlmostEqual(before - last, interval - MonitorService.PROBE_BACKOFF_SECONDS,
                               delta=5)

    def test_backoff_count_does_not_grow_while_active(self):
        m = self._monitor()
        with patch("src.core.monitor_service.ASMCommander", ExplodingCommander):
            for _ in range(4):
                m._check_all_smart_impl(force=False, target_disks=None)
        entry = _probe_state(m)[BAY_SERIAL]
        self.assertEqual(entry[0], 1, "退避生效后失败次数不应继续累计（应在 1 保持不变）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
