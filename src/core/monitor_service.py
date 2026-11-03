import time
import threading
import logging
from src.core.device_manager import DeviceManager
from src.core.device_renamer import DeviceRenamer
from src.hal.asm_commander import ASMCommander
from src.utils.smart_parser import SmartParser
from src.core.event_log_monitor import EventLogMonitor
from src.core.history_manager import HistoryManager
from src.core.config_manager import ConfigManager
from src.core.disk_whitelist import disk_id

def _probe_state(monitor):
    """失败退避表（模块级：兼容用 SimpleNamespace 构造 monitor 的 unbound 调用）。"""
    backoff = getattr(monitor, "_probe_backoff", None)
    if backoff is None:
        backoff = {}
        monitor._probe_backoff = backoff
    return backoff


def _slot_state(monitor):
    """已知槽位表（模块级：兼容 SimpleNamespace 构造 monitor 的 unbound 调用）。"""
    slots = getattr(monitor, "_slots", None)
    if slots is None:
        slots = {}
        monitor._slots = slots
    return slots

def _bay_identity_state(monitor):
    """盘位真实序列号记忆表（模块级，理由同上）。"""
    bay_serials = getattr(monitor, "_bay_real_serials", None)
    if bay_serials is None:
        bay_serials = {}
        monitor._bay_real_serials = bay_serials
    return bay_serials


def _set_probe_backoff(monitor, serial, status, now, failures=None):
    """记录一个盘位读取失败；连续失败达到阈值后暂停检测一段时间。

    无介质/未就绪的盘位每轮要空转 19~45 秒（四种读取方法各自 6 秒超时），
    不退避会把周期扫描拖长、并让手动刷新看起来"卡死"。
    """
    if not serial:
        return
    backoff = _probe_state(monitor)
    previous = backoff.get(serial, (0, 0, status))
    next_try = now + MonitorService.PROBE_BACKOFF_SECONDS
    if previous[1] and previous[1] > now:
        # 退避已生效：只续期，不累计失败次数、也不重复告警
        # （否则空闲槽位会每 10 秒刷一条 WARNING，实测 1 分钟刷 10 条）
        backoff[serial] = (previous[0], next_try, status)
        return
    count = (previous[0] + 1) if failures is None else max(previous[0] + 1, failures)
    if count < MonitorService.PROBE_BACKOFF_FAILURES and failures is None:
        backoff[serial] = (count, 0, status)
        return
    backoff[serial] = (count, next_try, status)
    logging.warning("盘位 %s 读取失败（%s），暂停检测 %d 秒",
                    serial, status, MonitorService.PROBE_BACKOFF_SECONDS)


def _clear_probe_backoff(monitor, serial):
    if serial and _probe_state(monitor).pop(serial, None):
        logging.info("盘位 %s 恢复正常读取，解除失败退避", serial)


class MonitorService(threading.Thread):
    # 同类健康告警的重复提醒间隔：这段时间内数值没变化就不再重复弹窗
    # （v1.3.91 实测同一条件 3 小时内弹了 8 次）
    HEALTH_NOTICE_REPEAT_SECONDS = 6 * 3600

    # 连续读取失败的盘位退避时长（秒）：实测一个"无介质/未就绪"盘位每轮要空转
    # 19~45 秒（SAT-16/SAT-12/ATA/WMI 各 6 秒超时），不退避会把手动刷新拖到"卡住"。
    PROBE_BACKOFF_SECONDS = 300
    PROBE_BACKOFF_FAILURES = 2
    # 手动刷新等锁上限（秒）：超时即返回"后台忙"，不要无限期挂住按钮
    MANUAL_REFRESH_LOCK_TIMEOUT = 20

    def __init__(self, callback_notify=None, callback_update_ui=None):
        super().__init__()
        self.daemon = True
        self.running = True
        self.shutdown_mode = False
        self.callback_notify = callback_notify # Function to call for notifications (title, msg)
        self.callback_update_ui = callback_update_ui # Function to call to update UI data (data_dict)
        
        self.event_log_interval = 5 * 60 # 5 minutes
        
        # Force initial check
        self.last_event_check = 0
        
        self.event_monitor = EventLogMonitor()
        self.history_manager = HistoryManager()
        self.config_manager = ConfigManager()
        
        self.disk_health_status = {} # {serial: summary}
        self.disk_last_check_times = {} # {serial: timestamp}
        # 固态/机械判定缓存 {disk_index: bool}（媒体类型不会变，查一次即可）
        self._media_ssd_cache = {}
        # 健康告警去重 {serial: ((status, reallocated, pending, crc, life), 上次通知时间)}
        self._health_notice_state = {}
        # 连续读取失败的盘位退避 {桥接序列号: (失败次数, 下次允许检测时间, 最后状态)}
        self._probe_backoff = {}
        # 每个盘位最近一次成功读到的真实 ATA 序列号 {桥接序列号: 真实序列号}
        # 用于识别"同一盘位换了一块盘"，并作废旧盘残留的健康数据
        self._bay_real_serials = {}
        # 手动刷新正在等锁（定时调度应让路，避免饥饿）
        self._manual_refresh_pending = False
        # 从持久化配置加载休眠状态（跨程序重启保持）
        persisted = []
        if self.config_manager:
            persisted = self.config_manager.get_sleeping_disks()
            if persisted and self._started_soon_after_boot():
                # 刚开机（开机后首次启动本程序）：硬盘柜随主机断电又重新上电，
                # 里面的盘必然是转起来的，持久化的“休眠”标记此时一定是错的。
                # 不清掉会导致：开机后所有外置盘都显示“休眠”、跳过 SMART 检测
                # （拿不到健康数据和关机计数基线），用户还得手动唤醒。
                logging.info(
                    f"检测到本次为开机后首次启动，清空过期的休眠标记: {persisted}"
                )
                self.config_manager.set_sleeping_disks([])
                persisted = []
        self.sleeping_disks = set(persisted) # {serial}
        self.ejected_disks = set() # {serial}
        self.cached_disks = []
        self.last_ui_data = []  # 最近一次推送给 UI 的完整列表（部分盘扫描时用于合并）
        self.last_inventory_scan_time = 0
        # 兜底轮询间隔（秒，0 = 只靠设备到达事件）。见 config_manager。
        try:
            self.device_inventory_interval = self.config_manager.get_device_inventory_interval()
        except Exception:
            self.device_inventory_interval = 120
        self.scan_lock = threading.RLock()
        self.removal_pending = threading.Event()
        self.eject_quarantine = set(self.config_manager.config.get("eject_quarantine", []))

        self._idle_tracker = {}  # {disk_index: {last_r, last_w, idle_since_ts, timeout_mins}}
        self._idle_last_check = 0

        # 盘位指纹 {(index): (pnp_id, serial, model)}：识别"同一盘位换了盘"。
        # 桥接柜的序列号是按盘位固定的（换盘不变），只能靠型号变化判断。
        self._device_fingerprints = {}
        self._pending_bay_changes = set()
        # 已知槽位清单 {slot_id(盘位身份): record}（v1.3.95：界面按槽位显示）。
        # 槽位被安全弹出卸载、或暂时没插盘时，界面仍能看到它并点「重新识别此盘位」。
        self._slots = {}
        self._last_slot_persist = 0
        self._load_slots()

    @staticmethod
    def _started_soon_after_boot(tolerance_seconds=600):
        """判断本进程是否在系统开机后不久启动（开机自启场景）。

        容差必须是 600 秒：计划任务的登录自启动带 5 分钟延迟
        （旧任务 /DELAY 0005:00），180 秒的窗口会永远错过，
        导致开机后过期的休眠标记不被清空、外置盘一直显示"休眠"。
        """
        try:
            import ctypes
            uptime_ms = ctypes.windll.kernel32.GetTickCount64()
            return uptime_ms < tolerance_seconds * 1000
        except Exception:
            return False

    def run(self):
        logging.info("监控服务已启动...")
        # Initial scan immediately
        self.check_all_smart(force=True)
        self.check_event_logs()
        self.last_event_check = time.time()
        ml_cleanup_counter = 0

        while self.running:
            if self.shutdown_mode:
                # 关机/休眠期间暂停一切检测（不访问硬盘），但**不退出线程**：
                # 关机被用户或其他程序取消、或系统从休眠恢复后，必须能继续工作。
                # 旧实现直接 break，导致取消关机 / 休眠唤醒后监控永久停摆
                # （表现为唤醒后列表状态再也不刷新）。
                time.sleep(1)
                continue

            current_time = time.time()
            
            # 1. Check Event Log (High frequency, no disk wake-up)
            if current_time - self.last_event_check >= self.event_log_interval:
                self.check_event_logs()
                self.last_event_check = current_time
            
            # 2. Check SMART (Per-disk interval)
            self.check_disks_schedule()

            # 3. Check idle timers (software-based, reads perf counters)
            if current_time - self._idle_last_check >= 10:
                self._check_idle_timers()
                self._idle_last_check = current_time

            # 4. 定期释放 COM 引用，防止 WMI 提供者持有设备句柄导致弹出失败
            ml_cleanup_counter += 1
            if ml_cleanup_counter >= 6:
                try:
                    import pythoncom
                    pythoncom.CoFreeUnusedLibraries()
                except Exception:
                    pass
                ml_cleanup_counter = 0
                
            time.sleep(10) # Wake up every 10 seconds to check timers

    def check_event_logs(self):
        errors = self.event_monitor.check_new_errors()
        for err in errors:
            msg = f"系统日志发现磁盘错误!\n来源: {err['source']}\nID: {err['id']}\n时间: {err['time']}"
            logging.warning(msg)
            if self.callback_notify:
                self.callback_notify("磁盘系统错误报警", msg)

    def check_disks_schedule(self):
        """Check each disk independently based on its configured interval"""
        if self.shutdown_mode:
            logging.info("关机静默模式下跳过定时磁盘检测")
            return
        if getattr(self, "_manual_refresh_pending", False):
            # 定时调度让路给手动刷新：否则长扫描一个接一个，手动刷新永远等不到锁
            logging.info("手动刷新等待中，本轮定时检测让路")
            return

        try:
            disks = self._get_cached_or_scan_disks(force=False)
            current_time = time.time()
            
            disks_to_check = []
            
            for disk in disks:
                serial = disk.serial_number
                last_check = self.disk_last_check_times.get(serial, 0)
                interval = self.config_manager.get_disk_interval(serial)
                
                if current_time - last_check >= interval:
                    disks_to_check.append(disk)
            
            if disks_to_check:
                self.check_specific_disks(disks_to_check)
                
        except Exception as e:
            logging.error(f"Schedule check failed: {e}")

    def check_specific_disks(self, disks):
        logging.info(f"执行调度检测: {len(disks)} 个硬盘")
        
        # ... logic similar to check_all_smart but for specific list ...
        # Reuse check_all_smart logic by refactoring it?
        # Let's refactor check_all_smart to accept a list of disks.
        self.check_all_smart(target_disks=disks)

    def _get_cached_or_scan_disks(self, force=False):
        with self.scan_lock:
            return self._get_cached_or_scan_disks_locked(force)

    def _get_cached_or_scan_disks_locked(self, force=False):
        if self.removal_pending.is_set():
            return self._filter_excluded_disks(self.cached_disks)
        now = time.time()

        if self.shutdown_mode:
            logging.info("关机静默模式下复用现有磁盘缓存，不再重新枚举")
            return self._filter_excluded_disks(self.cached_disks)

        # device_inventory_interval 为 0 时表示只靠设备到达事件触发重扫，
        # 不能写成"每次都重新枚举"（now - last >= 0 恒真）。
        due = (self.device_inventory_interval > 0 and
               now - self.last_inventory_scan_time >= self.device_inventory_interval)
        if force or not self.cached_disks or due:
            self.cached_disks = DeviceManager.get_physical_disks(
                allowlist=self.config_manager.get_managed_disk_whitelist())
            self.last_inventory_scan_time = now
            logging.info(f"更新物理磁盘缓存: {len(self.cached_disks)} 个设备")
            self._sync_device_fingerprints()
            # 槽位清单：学习在位槽位 + 按白名单补种被卸载的槽位（界面按槽位显示）
            self._learn_slots(self.cached_disks)
        else:
            logging.info(f"复用物理磁盘缓存: {len(self.cached_disks)} 个设备")

        return self._filter_excluded_disks(self.cached_disks)

    def check_all_smart(self, force=False, target_disks=None):
        if self.removal_pending.is_set():
            return {"skipped": "removal_pending"}
        if force:
            # 手动刷新：标脏让定时调度让路，避免"扫描一个接一个，手动永远排不上"
            self._manual_refresh_pending = True
        try:
            if not self.scan_lock.acquire(blocking=False):
                if force:
                    # 手动刷新必须限时等待：遇到无响应盘时一轮扫描可能几十秒，
                    # 无限等锁会让「刷新硬盘状态」按钮一直停在"正在刷新..."（实测卡住）。
                    logging.info("手动刷新：等待后台扫描释放锁（最多 %s 秒）...",
                                 self.MANUAL_REFRESH_LOCK_TIMEOUT)
                    if not self.scan_lock.acquire(timeout=self.MANUAL_REFRESH_LOCK_TIMEOUT):
                        logging.warning("手动刷新超时：后台扫描仍未结束（通常是有硬盘无响应）")
                        return {"busy": True, "skipped": "lock_timeout"}
                else:
                    logging.info("已有扫描任务在运行，跳过本次调度")
                    return {"skipped": "busy"}
            try:
                self._check_all_smart_impl(force, target_disks)
            finally:
                self.scan_lock.release()
            return {"ok": True, "skipped": None}
        finally:
            if force:
                self._manual_refresh_pending = False

    def _check_all_smart_impl(self, force=False, target_disks=None):
        logging.info("执行 SMART 健康检测...")
        if self.shutdown_mode:
            logging.info("关机静默模式下跳过 SMART 健康检测")
            return

        try:
            if target_disks is None:
                disks = self._get_cached_or_scan_disks(force=force)
            else:
                disks = target_disks
                
            logging.info(f"DEBUG: 扫描 {len(disks)} 个物理磁盘")
        except Exception as e:
            logging.error(f"DEBUG: 获取磁盘列表失败: {e}")
            disks = []
        
        # Prepare data for UI update
        ui_data = []
        current_time = time.time()
        whitelist = self.config_manager.get_managed_disk_whitelist()
        if target_disks is None:
            for disk in disks:
                managed_id = disk_id(disk)
                if managed_id and managed_id in whitelist:
                    continue
                ui_data.append({
                    "index": disk.index, "model": disk.model,
                    "serial": disk.serial_number, "pnp_id": disk.pnp_id or "",
                    "managed_id": managed_id, "is_removable": disk.is_removable,
                    "interface": disk.interface_type or "Unknown",
                    "status": "未加入白名单（不管理）", "temp": "N/A",
                    "reallocated": "N/A", "pending": "N/A", "attributes": []
                })
        
        for disk in disks:
            if self.removal_pending.is_set():
                break
            if self.is_eject_blocked(disk):
                continue
            managed_id = disk_id(disk)
            if not managed_id or managed_id not in whitelist:
                continue
            if self.shutdown_mode:
                logging.info("检测过程中收到关机静默请求，提前结束本轮 SMART 检测")
                break

            serial = disk.serial_number

            if serial in self.ejected_disks:
                logging.info(f"跳过已弹出的硬盘: {disk.model} ({serial})")
                continue

            # 无介质/未就绪的盘位（桥接柜空盘位）：WMI 型号为空，ATA 命令会被回
            # ILLEGAL REQUEST，四种读取方法各超时 6 秒 —— 实测每轮要空转 19~45 秒，
            # 这正是"刷新硬盘状态卡住"的直接原因。直接给出状态并退避，不做无谓重试。
            if not (disk.model or "").strip():
                logging.info("盘位 %s (%s) 无介质/未就绪（型号为空），本轮不读取 SMART",
                             disk.index, serial)
                _set_probe_backoff(self, serial, "无介质/未就绪", current_time, failures=1)
                # 标记"本轮已决定过"，让调度按退避窗口后再来（否则每 10 秒重复进入本分支）
                self._defer_disk_check(serial, current_time, self.PROBE_BACKOFF_SECONDS)
                ui_data.append({
                    "index": disk.index, "model": "（空盘位/未就绪）",
                    "serial": serial, "pnp_id": disk.pnp_id or "", "managed_id": managed_id,
                    "interface": disk.interface_type or "Unknown",
                    "is_removable": disk.is_removable, "status": "无介质/未就绪",
                    "temp": "N/A", "reallocated": "N/A", "pending": "N/A",
                    "attributes": [],
                })
                continue

            # 连续读取失败的盘位退避（避免每轮都为同一块无响应的盘空转几十秒）
            backoff_entry = _probe_state(self).get(serial)
            if backoff_entry and current_time < backoff_entry[1]:
                remaining = int(backoff_entry[1] - current_time)
                logging.debug("盘位 %s (%s) 处于失败退避中（还有 %d 秒，状态=%s），本轮跳过检测",
                              disk.index, disk.model, remaining, backoff_entry[2])
                self._defer_disk_check(serial, current_time, max(0, remaining))
                ui_data.append({
                    "index": disk.index, "model": disk.model,
                    "serial": serial, "pnp_id": disk.pnp_id or "", "managed_id": managed_id,
                    "interface": disk.interface_type or "Unknown",
                    "is_removable": disk.is_removable,
                    "status": f"{backoff_entry[2]}（{remaining // 60} 分后重试）",
                    "temp": "N/A", "reallocated": "N/A", "pending": "N/A",
                    "attributes": [],
                })
                continue
            
            # Check if disk is marked as sleeping
            if serial in self.sleeping_disks:
                logging.info(f"跳过检测处于休眠状态的硬盘: {disk.model} ({serial})")
                # Still add to ui_data but with a "Sleeping" status
                disk_info = {
                    "index": disk.index,
                    "model": disk.model,
                    "serial": serial,
                    "interface": disk.interface_type,
                    "pnp_id": disk.pnp_id or "", "managed_id": managed_id,
                    "temp": "N/A",
                    "status": "Sleeping",
                    "is_removable": disk.is_removable,
                    "reallocated": "N/A",
                    "pending": "N/A",
                    "attributes": []
                }
                ui_data.append(disk_info)
                continue

            # Update last check time
            self.disk_last_check_times[serial] = current_time
            
            logging.info(f"DEBUG: 正在检测磁盘 {disk.index} (WMI Model: {disk.model})...")
            
            # Improved NVMe detection
            model_upper = disk.model.upper()
            is_nvme = (disk.interface_type == "NVMe" or 
                      "NVME" in model_upper or 
                      "SN580" in model_upper or 
                      "980 PRO" in model_upper or
                      "990 PRO" in model_upper or
                      "SOLIDIGM" in model_upper or
                      "WD_BLACK" in model_upper or
                      "TIPLUS" in model_upper or
                      "KIOXIA" in model_upper)
                      
            # 根据用户要求，在程序中彻底屏蔽 NVMe 硬盘的展示
            if is_nvme:
                logging.info(f"屏蔽 NVMe 硬盘的展示: {disk.model}")
                continue
            
            logging.info(f"DEBUG: 磁盘 {disk.index} ({disk.model}) Interface: {disk.interface_type}, is_nvme: {is_nvme}")
            
            # Add basic info first
            interface_type = disk.interface_type
            if interface_type == "IDE" and (disk.is_removable or "USB" in (disk.pnp_id or "").upper()):
                interface_type = "USB (SATA)"
            elif "USB" in (disk.interface_type or "").upper():
                interface_type = "USB"
            elif is_nvme:
                interface_type = "NVMe"
            
            disk_info = {
                "index": disk.index,
                "model": disk.model,
                "serial": disk.serial_number,
                "pnp_id": disk.pnp_id or "", "managed_id": managed_id,
                "interface": interface_type,
                "is_removable": disk.is_removable,
                "temp": "N/A",
                "status": "Unknown",
                "reallocated": "N/A",
                "pending": "N/A",
                "attributes": [] # Full list of SMART attributes
            }

            try:
                with ASMCommander(disk.index, model_hint=disk.model, serial_hint=disk.serial_number) as cmd:
                    attributes = []
                    
                    # 1. 优先尝试获取真实型号和序列号 (Identify)
                    # 无论是 NVMe 还是 SATA，获取真实型号是第一要务
                    if is_nvme:
                        # 尝试 NVMe Identify
                        nvme_id = cmd.get_nvme_identify()
                        if nvme_id:
                            real_model, real_serial = ASMCommander.parse_nvme_identify_data(nvme_id)
                            if real_model:
                                logging.info(f"DEBUG: NVMe Identify 识别到真实型号: {real_model}")
                                disk_info["model"] = real_model
                                if real_serial and len(real_serial) > 5:
                                    disk_info["serial"] = real_serial
                                    
                                # 自动重命名逻辑
                                try:
                                    if disk.pnp_id and real_model and real_model != "Unknown":
                                        current_friendly = DeviceRenamer.get_friendly_name(disk.pnp_id)
                                        if DeviceRenamer.should_rename(current_friendly, real_model):
                                            logging.info(f"检测到 NVMe 设备名需更新: '{current_friendly}' -> '{real_model}'")
                                            DeviceRenamer.set_friendly_name(disk.pnp_id, real_model)
                                except Exception as e:
                                    logging.warning(f"NVMe 自动重命名尝试失败: {e}")
                        
                        # 2. 尝试获取 NVMe SMART
                        nvme_data = cmd.get_nvme_smart_data()
                        if nvme_data:
                            logging.info(f"DEBUG: 硬盘 {disk.index} NVMe SMART 数据读取成功")
                            attributes = SmartParser.parse_nvme(nvme_data)
                    
                    # 3. 如果不是 NVMe 或 NVMe SMART 读取失败，尝试 SATA/SAT
                    if not attributes:
                        id_data = cmd.identify_device()
                        if id_data:
                            logging.info(f"DEBUG: 硬盘 {disk.index} SATA IDENTIFY 成功")
                            real_model, real_serial = ASMCommander.parse_identify_data(id_data)
                            if real_model:
                                logging.info(f"DEBUG: SATA 识别到真实型号: {real_model}")
                                disk_info["model"] = real_model
                                if real_serial and len(real_serial) > 5:
                                    disk_info["serial"] = real_serial
                                    # 能读出真实序列号 = 这块盘现在就在位：
                                    # 解除可能残留的"已弹出/休眠"屏蔽（见方法说明）。
                                    self._heal_serial_exclusion(real_serial, disk)

                                # 自动重命名逻辑
                                try:
                                    if disk.pnp_id and real_model and real_model != "Unknown":
                                        current_friendly = DeviceRenamer.get_friendly_name(disk.pnp_id)
                                        # 外置可换盘盘位(USB硬盘柜)强制同步真实型号，
                                        # 修复换盘后设备管理器仍显示旧盘名的问题
                                        force_sync = bool(getattr(disk, 'is_removable', False))
                                        if DeviceRenamer.should_rename(current_friendly, real_model, force=force_sync):
                                            logging.info(f"检测到设备名需更新: '{current_friendly}' -> '{real_model}' (force={force_sync})")
                                            DeviceRenamer.set_friendly_name(disk.pnp_id, real_model)
                                except Exception as e:
                                    logging.warning(f"自动重命名尝试失败: {e}")
                            
                            raw_data = cmd.get_smart_data()
                            if raw_data:
                                attributes = SmartParser.parse_512(raw_data)

                    # 4. 如果所有底层 API 均失败，尝试 PowerShell / WMI 回退 (通用)
                    if not attributes:
                        logging.info(f"DEBUG: 底层 API 读取失败，尝试通过 WMI 获取 SMART (硬盘 {disk.index})...")
                        try:
                            import wmi
                            w = wmi.WMI(namespace="root/Microsoft/Windows/Storage")
                            counters = w.MSFT_StorageReliabilityCounter(DeviceId=str(disk.index))
                            if counters:
                                counter = counters[0]
                                data = {
                                    'Temperature': getattr(counter, 'Temperature', 0),
                                    'Wear': getattr(counter, 'Wear', 0),
                                    'PowerOnHours': getattr(counter, 'PowerOnHours', 0),
                                    'ReadErrorsTotal': getattr(counter, 'ReadErrorsTotal', 0),
                                    'WriteErrorsTotal': getattr(counter, 'WriteErrorsTotal', 0)
                                }
                                logging.info(f"DEBUG: WMI 获取 NVMe SMART 成功: {data}")
                                attributes = SmartParser.parse_powershell_nvme(data)
                        except Exception as e:
                            logging.debug(f"WMI NVMe fallback failed: {e}")
                        finally:
                            try:
                                del w
                            except Exception:
                                pass
                            
                        # 如果 WMI 失败，尝试 PowerShell 作为最后手段
                        if not attributes:
                            try:
                                import subprocess, json
                                ps_cmd = f'powershell -NoProfile -Command "Get-PhysicalDisk -DeviceNumber {disk.index} | Get-StorageReliabilityCounter | Select-Object DeviceId, Temperature, Wear, PowerOnHours, ReadErrorsTotal, WriteErrorsTotal | ConvertTo-Json"'
                                output = subprocess.check_output(ps_cmd, shell=True, text=True, stderr=subprocess.DEVNULL)
                                if output and output.strip():
                                    data = json.loads(output)
                                    if isinstance(data, list) and len(data) > 0:
                                        data = data[0]
                                    if data and isinstance(data, dict):
                                        logging.info(f"DEBUG: PowerShell 获取 NVMe SMART 成功")
                                        attributes = SmartParser.parse_powershell_nvme(data)
                            except Exception as e:
                                logging.debug(f"PowerShell NVMe fallback failed: {e}")

                    if attributes:
                        logging.info(f"DEBUG: 硬盘 {disk.index} 数据解析成功")
                        _clear_probe_backoff(self, serial)
                        # 同一盘位换盘：作废旧盘残留的健康数据（检测时间/UI 行按盘位记，
                        # 不清理会"沿用上一块盘的信息"）
                        self._note_bay_identity(serial, disk, disk_info.get("serial", ""))
                        current_serial = disk_info["serial"]
                        history_entry = self.history_manager.get_disk_history(current_serial)
                        
                        summary = SmartParser.get_summary(
                            attributes, history_entry,
                            is_ssd=self._detect_media_is_ssd(disk, is_nvme, attributes),
                        )
                        self.disk_health_status[current_serial] = summary
                        
                        # Update persistent history
                        self.history_manager.update_disk_history(current_serial, attributes)
                        
                        disk_info["temp"] = f"{summary['temp']}°C" if summary['temp'] is not None else "N/A"
                        disk_info["status"] = summary["status"]
                        disk_info["reallocated"] = summary["reallocated"]
                        disk_info["pending"] = summary["pending"]
                        disk_info["power_on_hours"] = str(summary["power_on_hours"])
                        disk_info["health_advice"] = summary["health_advice"]
                        # Include dynamic analysis for UI
                        disk_info["attributes_analysis"] = summary["attributes_analysis"]
                        
                        # Add SSD specific fields
                        disk_info["ssd_life_left"] = summary["ssd_life_left"]
                        disk_info["total_writes_gb"] = summary["total_writes_gb"]
                        
                        # Convert attributes to serializable format
                        disk_info["attributes"] = [
                            {
                                "id": f"0x{attr.id:02X}",
                                "name": attr.name,
                                "name_cn": attr.name_cn,
                                "value": str(attr.value),
                                "worst": str(attr.worst),
                                "raw": str(attr.raw)
                            } for attr in attributes
                        ]
                        
                        if summary["status"] != "Healthy":
                            signature = (summary["status"], summary["reallocated"],
                                         summary["pending"], summary["crc_errors"],
                                         summary.get("ssd_life_left"))
                            now = time.time()
                            notice_state = getattr(self, "_health_notice_state", None)
                            if notice_state is None:
                                notice_state = self._health_notice_state = {}
                            prev = notice_state.get(current_serial)
                            if (prev and prev[0] == signature
                                    and now - prev[1] < self.HEALTH_NOTICE_REPEAT_SECONDS):
                                # 同一块盘、同样的数值：不重复打扰（数值一变就会再提醒）
                                logging.info(
                                    "健康告警数值未变化，跳过重复通知: %s %s（上次 %d 分钟前）",
                                    disk_info["model"], signature, (now - prev[1]) // 60,
                                )
                            else:
                                notice_state[current_serial] = (signature, now)
                                msg = f"硬盘健康异常! ({disk_info['model']})\n状态: {summary['status']}\n重映射扇区: {summary['reallocated']}\n待处理扇区: {summary['pending']}"
                                if self.callback_notify:
                                    self.callback_notify("硬盘 SMART 预警", msg)
                    else:
                        logging.warning(f"无法读取硬盘 {disk.index} 的数据")
                        # 区分“盘在休眠/未起转”与“真的读取失败”：
                        # USB-SATA 桥对休眠盘返回 sense 3A/00 (MEDIUM NOT PRESENT)，
                        # 这属于正常休眠状态而不是故障。用轻量 TUR 探测确认，
                        # 避免把休眠盘误报成「Read Failed」让用户以为硬盘坏了。
                        asleep = serial in self.sleeping_disks
                        if not asleep:
                            try:
                                with ASMCommander(disk.index, model_hint=disk.model,
                                                  serial_hint=serial) as probe:
                                    asleep = not probe.is_responding()
                            except Exception as probe_err:
                                logging.debug(f"TUR 探测失败 (disk {disk.index}): {probe_err}")

                        if asleep:
                            logging.info(
                                f"硬盘 {disk.index} SMART 无响应且 TUR 无响应 → 判定为休眠/停转状态"
                            )
                            disk_info["status"] = "Sleeping"
                            _clear_probe_backoff(self, serial)
                        else:
                            disk_info["status"] = "Read Failed"
                            # 连续失败才退避：偶发一次失败（起转慢/链路抖动）照常下轮重试
                            _set_probe_backoff(self, serial, "读取失败", current_time)
            except Exception as e:
                logging.error(f"检测硬盘 {disk.index} 时发生异常: {e}", exc_info=True)
                disk_info["status"] = "Error"

            ui_data.append(disk_info)

        # Notify UI to update
        logging.info(f"DEBUG: 准备更新 UI，数据条数: {len(ui_data)}")
        if self.callback_update_ui:
            if target_disks is not None:
                # 调度检测只扫描了部分磁盘：把结果合并进上一次的全量列表再推送，
                # 避免侧边栏被覆盖成只剩这几块盘。
                # （休眠盘永远“到期”，若不合并，定时检测会把列表洗成只剩休眠盘）
                merged = self._merge_ui_data(self.last_ui_data, ui_data)
                self.last_ui_data = merged
                self.callback_update_ui(merged)
                logging.info(f"DEBUG: UI 更新回调已执行 (合并后 {len(merged)} 条)")
            else:
                self.last_ui_data = ui_data
                self.callback_update_ui(ui_data)
                logging.info("DEBUG: UI 更新回调已执行")
        else:
            logging.warning("DEBUG: 未设置 UI 更新回调")

    def _merge_ui_data(self, base, updates):
        """把部分磁盘的检测结果合并进完整列表。

        规则：
        - base 中与 updates 同 serial（其次同 index）的条目被更新条目替换；
        - base 中已弹出（ejected_disks）的条目被丢弃；
        - base 中 serial 与 index 都无法在设备缓存里匹配的条目，才视为已移除的盘丢弃；
        - updates 中出现但 base 中没有的新磁盘追加到末尾。

        注意：UI 记录里的 serial 可能是硬盘真实序列号（SATA IDENTIFY 得到），
        而设备缓存里是桥接芯片序列号（如 B000BBBBAAAA）。因此绝不能只按 serial 判定
        盘是否还在——必须 index 或 serial 命中其一即保留，否则会把正在使用的盘误删。
        """
        by_serial = {u.get("serial"): u for u in updates if u.get("serial")}
        by_index = {u.get("index"): u for u in updates if u.get("index") is not None}

        cached_serials = {
            getattr(d, "serial_number", None)
            for d in self.cached_disks
            if getattr(d, "serial_number", None)
        }
        cached_indexes = {
            getattr(d, "index", None)
            for d in self.cached_disks
            if getattr(d, "index", None) is not None
        }

        merged = []
        for d in base:
            serial = d.get("serial")
            index = d.get("index")
            if serial and serial in self.ejected_disks:
                # 这条分支必须留日志：它曾经把"换到别的盘位、已重新读到"的行静默丢掉
                # （v1.3.90 的"刚插入能看到、一两秒后又消失"）。
                logging.info(
                    f"DEBUG: 合并时丢弃已弹出硬盘的记录: {d.get('model')} "
                    f"(index={index}, serial={serial})"
                )
                continue
            if cached_serials or cached_indexes:
                serial_known = bool(serial) and serial in cached_serials
                index_known = index is not None and index in cached_indexes
                if not serial_known and not index_known:
                    logging.info(
                        f"DEBUG: 合并时移除已不在设备列表中的记录: "
                        f"{d.get('model')} (index={index}, serial={serial})"
                    )
                    continue
            replacement = None
            if serial:
                replacement = by_serial.get(serial)
            if replacement is None and index is not None:
                replacement = by_index.get(index)
            merged.append(replacement if replacement is not None else d)

        known_serials = {d.get("serial") for d in base if d.get("serial")}
        known_indexes = {d.get("index") for d in base if d.get("index") is not None}
        for u in updates:
            serial = u.get("serial")
            if serial and serial in known_serials:
                continue
            if u.get("index") is not None and u.get("index") in known_indexes:
                continue
            merged.append(u)

        return merged

    def _detect_media_is_ssd(self, disk, is_nvme, attributes=None):
        """判断该盘是否固态盘（True / False / None=未知），结果缓存。

        为什么需要：SMART 0xE7 是"SSD 剩余寿命"，只对固态盘有意义。机械盘的 0xE7
        是厂商私有含义——实测 HGST HUH721010ALE6xx 恒为 0，旧逻辑按"寿命仅剩 0%"
        判 Warning，于是 0 重映射/0 待处理的健康机械盘被反复报"硬盘健康异常!"
        （用户上报，见 docs/RELEASE_1.3.92.md）。

        判定顺序：NVMe → Windows 存储层 MediaType/SpindleSpeed → 型号特征 →
        SMART 属性特征（0x03 起转时间 / 0x04 启停计数 是机械盘特征）。
        """
        index = getattr(disk, "index", None)
        cache = getattr(self, "_media_ssd_cache", None)
        if cache is None:                     # 兼容不走 __init__ 的构造路径（测试/工具脚本）
            cache = self._media_ssd_cache = {}
        if index is not None and index in cache:
            return cache[index]

        result = True if is_nvme else self._query_media_type(index)
        if result is None:
            model = (getattr(disk, "model", "") or "").upper()
            if any(tok in model for tok in ("SSD", "NVME", "M.2", "固态")):
                result = True
        if result is None and attributes:
            ids = {attr.id for attr in attributes}
            if 0x03 in ids or 0x04 in ids:
                result = False
        if result is not None and index is not None:
            cache[index] = result
        return result

    @staticmethod
    def _query_media_type(index):
        """问 Windows 存储层：MediaType 4=SSD、3=HDD；查不到返回 None。"""
        if index is None:
            return None
        try:
            import wmi
            w = wmi.WMI(namespace="root/Microsoft/Windows/Storage")
            for pd in w.MSFT_PhysicalDisk(DeviceId=str(index)):
                media = int(getattr(pd, "MediaType", 0) or 0)
                if media == 4:
                    return True
                if media == 3:
                    return False
                if int(getattr(pd, "SpindleSpeed", 0) or 0) > 0:
                    return False
        except Exception as exc:
            logging.debug("查询媒体类型失败（磁盘 %s）: %s", index, exc)
        return None

    # ------------------------------------------------ 槽位清单（v1.3.95）
    @staticmethod
    def _enclosure_of(pnp_id):
        """从盘/桥的 PnP 实例 ID 提取"柜子"标识（VEN_/PROD_ 部分）。"""
        parts = (pnp_id or "").upper().split("\\")
        return parts[1] if len(parts) >= 2 else (pnp_id or "").upper()

    def _defer_disk_check(self, serial, now, seconds):
        """把某盘位的"下次到期时间"推到 seconds 秒后（配合失败退避使用）。

        check_disks_schedule 用 `now - last_check >= interval` 判断是否到期，
        这里反解出 last_check，让它在退避结束时刚好到期——既不空转，也不错过重试。
        """
        if not serial:
            return
        try:
            interval = int(self.config_manager.get_disk_interval(serial))
        except Exception:
            interval = 0
        self.disk_last_check_times[serial] = now - max(0, interval) + max(0, int(seconds))

    # 槽位显示参数（v1.3.99）：只显示最近可恢复的槽位，其余折叠进"历史槽位"
    RECENT_SLOT_RESTORE_HOURS = 24
    MAX_VISIBLE_SLOT_ROWS = 2
    SLOT_UNKNOWN_TTL_DAYS = 14

    @staticmethod
    def _canonical_pnp_stem(pnp_id):
        """同一物理盘位的不同身份（SCSI 磁盘节点 / USBSTOR 桥占位）归一到同一个 stem。"""
        parts = (pnp_id or "").upper().split("\\")
        stem = parts[1] if len(parts) >= 2 else (pnp_id or "").upper()
        idx = stem.find("&REV")
        if idx > 0:
            stem = stem[:idx]
        return stem

    @classmethod
    def _slot_key(cls, pnp_id, serial):
        """槽位主键 = 设备族 stem + 桥接序列号。

        同一个盘位的 SCSI 磁盘节点与 USBSTOR 桥占位两条记录会得到同一个主键；
        同一柜子换 USB 口后 pnp 实例不同、序列号不变，也会归并到同一条。
        """
        stem = cls._canonical_pnp_stem(pnp_id)
        serial_key = "".join(str(serial or "").split()).upper()
        return f"{stem}|{serial_key}" if stem and serial_key else ""

    @staticmethod
    def _blank_slot(key, serial=""):
        return {
            "slot_key": key, "slot_id": "", "pnp_id": "", "serial": serial or "",
            "enclosure": "", "model": "", "ata_serial": "",
            "last_seen": 0, "ejected_at": 0, "seeded_at": 0, "state": "unknown",
        }

    @staticmethod
    def _state_rank(state):
        return {"present": 0, "ejected": 1, "failed_offline": 2, "unknown": 3}.get(state, 9)

    @classmethod
    def _merge_slot_records(cls, a, b):
        """合并同一槽位的多条记录（双身份/换口）：保留磁盘节点身份与最新状态。"""
        if not a:
            return dict(b)
        if not b:
            return dict(a)
        primary = a if cls._state_rank(a.get("state")) <= cls._state_rank(b.get("state")) else b
        secondary = b if primary is a else a
        scsi = next((r for r in (a, b)
                     if (r.get("pnp_id") or "").upper().startswith("SCSI\\")),
                    primary)
        merged = dict(primary)
        merged["slot_key"] = a.get("slot_key") or b.get("slot_key")
        merged["slot_id"] = scsi.get("slot_id") or primary.get("slot_id") or ""
        merged["pnp_id"] = scsi.get("pnp_id") or primary.get("pnp_id") or ""
        merged["serial"] = primary.get("serial") or scsi.get("serial") or ""
        merged["enclosure"] = primary.get("enclosure") or scsi.get("enclosure") or ""
        merged["model"] = primary.get("model") or secondary.get("model") or ""
        merged["ata_serial"] = primary.get("ata_serial") or secondary.get("ata_serial") or ""
        merged["last_seen"] = max(a.get("last_seen") or 0, b.get("last_seen") or 0)
        merged["ejected_at"] = max(a.get("ejected_at") or 0, b.get("ejected_at") or 0)
        seeds = [x for x in (a.get("seeded_at") or 0, b.get("seeded_at") or 0) if x]
        merged["seeded_at"] = min(seeds) if seeds else 0
        return merged

    def _persist_slots(self, force=False):
        """把槽位清单写入配置（节流：正常最多每 30 秒写一次）。"""
        now = time.time()
        if not force and now - getattr(self, "_last_slot_persist", 0) < 30:
            return
        self._last_slot_persist = now
        try:
            self.config_manager.set_slot_inventory(list(_slot_state(self).values()))
        except Exception as exc:
            logging.warning("保存槽位清单失败: %s", exc)

    def _load_slots(self):
        """加载槽位清单，并把旧格式（按 pnp|serial 一条条存）迁移/合并到 canonical 主键。"""
        try:
            entries = self.config_manager.get_slot_inventory()
        except Exception as exc:
            logging.warning("读取槽位清单失败: %s", exc)
            entries = []
        slots = {}
        migrated = False
        for entry in entries:
            serial = entry.get("serial") or ""
            pnp = entry.get("pnp_id") or ""
            existing_id = entry.get("slot_id") or ""
            if existing_id and "|" in existing_id and (not pnp or not serial):
                pnp, _, serial = existing_id.partition("|")
            key = entry.get("slot_key") or self._slot_key(pnp, serial)
            if not key:
                continue
            record = self._blank_slot(key, serial)
            for field in ("slot_id", "pnp_id", "enclosure", "model", "ata_serial", "state"):
                if entry.get(field):
                    record[field] = entry[field]
            record["pnp_id"] = record["pnp_id"] or pnp
            record["serial"] = record["serial"] or serial
            record["enclosure"] = record["enclosure"] or self._canonical_pnp_stem(pnp)
            for field in ("last_seen", "ejected_at", "seeded_at"):
                try:
                    record[field] = int(entry.get(field) or 0)
                except (TypeError, ValueError):
                    record[field] = 0
            if not entry.get("slot_key"):
                migrated = True
            slots[key] = self._merge_slot_records(slots.get(key), record) if slots.get(key) else record
        self._slots = slots
        seeded = 0
        try:
            for target in self.config_manager.get_reactivation_targets():
                sid = (target.get("slot_id") or "").strip()
                if not sid or "|" not in sid:
                    continue
                pnp, _, serial = sid.partition("|")
                key = self._slot_key(pnp, serial)
                if not key or key in slots:
                    continue
                record = self._blank_slot(key, serial)
                record.update({"slot_id": sid, "pnp_id": pnp,
                               "enclosure": self._canonical_pnp_stem(pnp),
                               "model": target.get("model") or "",
                               "ata_serial": target.get("serial") or "",
                               "state": "ejected",
                               "ejected_at": int(target.get("time") or 0)})
                slots[key] = record
                seeded += 1
        except Exception as exc:
            logging.warning("按弹出记录补种槽位失败: %s", exc)
        if slots:
            logging.info("已加载 %d 个已知槽位（迁移=%s, 弹出记录补种=%d）",
                         len(slots), migrated, seeded)
        self._prune_slots()
        if migrated or seeded:
            self._persist_slots(force=True)

    def _prune_slots(self, now=None):
        """清理过期槽位：白名单补种(unknown)超过 14 天未见 → 移除（不再永久占记录）。"""
        now = time.time() if now is None else now
        ttl = self.SLOT_UNKNOWN_TTL_DAYS * 86400
        slots = _slot_state(self)
        removed = []
        for key, record in list(slots.items()):
            if record.get("state") != "unknown":
                continue
            stamp = record.get("last_seen") or record.get("seeded_at") or 0
            if stamp and now - stamp > ttl:
                slots.pop(key, None)
                removed.append(key)
        if removed:
            logging.info("[Slot] 清理超过 %d 天未见的槽位记录 %d 个: %s",
                         self.SLOT_UNKNOWN_TTL_DAYS, len(removed), removed)
            self._persist_slots(force=True)
        return removed

    def _upsert_slot(self, pnp_id, serial, **fields):
        """按 canonical 主键新建/更新一条槽位记录，返回记录（失败返回 None）。"""
        key = self._slot_key(pnp_id, serial)
        if not key:
            return None
        slots = _slot_state(self)
        record = dict(slots.get(key) or self._blank_slot(key, serial))
        record["slot_key"] = key
        record["serial"] = serial or record.get("serial") or ""
        if pnp_id:
            record["pnp_id"] = pnp_id
            record["enclosure"] = self._canonical_pnp_stem(pnp_id)
        for field, value in fields.items():
            if value:
                record[field] = value
        slots[key] = record
        return record

    def _learn_slots(self, disks):
        """用最近一次枚举学习/刷新槽位清单，并补种缺失槽位（同槽位自动合并）。"""
        enclosures = set()
        present_keys = set()
        now = int(time.time())
        for disk in disks or []:
            if not getattr(disk, "is_removable", False):
                continue
            pnp = getattr(disk, "pnp_id", "") or ""
            serial = getattr(disk, "serial_number", "") or ""
            key = self._slot_key(pnp, serial)
            if not key:
                continue
            present_keys.add(key)
            enclosures.add(self._canonical_pnp_stem(pnp))
            self._upsert_slot(
                pnp, serial, state="present", last_seen=now, slot_id=disk_id(disk),
                model=(getattr(disk, "model", "") or "").strip(),
                ata_serial=_bay_identity_state(self).get(serial, ""))
        try:
            whitelist = self.config_manager.get_managed_disk_whitelist()
        except Exception:
            whitelist = set()
        known_ids = {record.get("slot_id") for record in _slot_state(self).values()
                     if record.get("slot_id")}
        for managed in whitelist:
            if managed in known_ids or "|" not in managed:
                continue
            pnp, _, serial = managed.partition("|")
            if self._canonical_pnp_stem(pnp) not in enclosures:
                continue          # 柜子不在位时不凭空造槽位
            record = self._upsert_slot(pnp, serial, state="unknown",
                                       slot_id=managed, seeded_at=now)
            if record:
                logging.info("[Slot] 按白名单补种历史槽位: %s", managed)
        try:
            for target in self.config_manager.get_reactivation_targets():
                sid = (target.get("slot_id") or "").strip()
                if not sid or "|" not in sid:
                    continue
                pnp, _, serial = sid.partition("|")
                key = self._slot_key(pnp, serial)
                record = _slot_state(self).get(key)
                if not record or key in present_keys:
                    continue
                if target.get("model"):
                    record["model"] = record.get("model") or target["model"]
                if target.get("serial"):
                    record["ata_serial"] = record.get("ata_serial") or target["serial"]
                if record.get("state") == "unknown":
                    record["state"] = "ejected"
                    record["ejected_at"] = record.get("ejected_at") or int(target.get("time") or now)
        except Exception as exc:
            logging.warning("补充槽位上次硬盘信息失败: %s", exc)
        self._prune_slots(time.time())
        self._persist_slots()
        return present_keys

    def _present_slot_identities(self):
        keys, ids = set(), set()
        for disk in self.cached_disks or []:
            ids.add(disk_id(disk))
            key = self._slot_key(getattr(disk, "pnp_id", ""), getattr(disk, "serial_number", ""))
            if key:
                keys.add(key)
        return keys, ids

    def is_slot_present(self, slot_id):
        """判断槽位是否在位。slot_id 可以是槽位主键，也可以兼容旧的 pnp|serial 身份。"""
        if not slot_id:
            return False
        keys, ids = self._present_slot_identities()
        if slot_id in keys or slot_id in ids:
            return True
        if "|" in slot_id:
            pnp, _, serial = slot_id.partition("|")
            return self._slot_key(pnp, serial) in keys
        return False

    def _slot_of_disk_index(self, disk_index):
        for disk in self.cached_disks or []:
            if getattr(disk, "index", None) == disk_index:
                key = self._slot_key(getattr(disk, "pnp_id", ""), getattr(disk, "serial_number", ""))
                return _slot_state(self).get(key)
        return None

    def mark_slot_ejected(self, disk_index):
        """把某盘位标记为"已安全弹出/槽位已卸载"，界面据此显示可恢复的槽位行。"""
        try:
            slot = self._slot_of_disk_index(disk_index)
            if slot:
                slot["state"] = "ejected"
                slot["ejected_at"] = int(time.time())
                self._persist_slots(force=True)
                logging.info("[Slot] 槽位已标记为已弹出: %s", slot.get("slot_key"))
        except Exception as exc:
            logging.warning("标记槽位已弹出失败: %s", exc)

    def mark_slot_failed(self, disk_index):
        """弹出失败（PnP 拒绝）但磁盘已停转/离线：标记槽位，界面提示可手动恢复。"""
        try:
            slot = self._slot_of_disk_index(disk_index)
            if slot:
                slot["state"] = "failed_offline"
                slot["ejected_at"] = int(time.time())
                self._persist_slots(force=True)
                logging.info("[Slot] 槽位标记为弹出失败（已离线）: %s", slot.get("slot_key"))
        except Exception as exc:
            logging.warning("标记槽位弹出失败状态出错: %s", exc)

    def remove_slot_record(self, slot_key):
        """清除一条历史槽位记录（界面"清除记录"用）。"""
        if not slot_key:
            return False
        if _slot_state(self).pop(slot_key, None) is not None:
            self._persist_slots(force=True)
            logging.info("[Slot] 已清除槽位记录: %s", slot_key)
            return True
        return False

    def _slot_row(self, key, slot):
        state = slot.get("state")
        if state == "ejected":
            status = "已安全弹出，点「恢复槽位」找回"
        elif state == "failed_offline":
            status = "上次弹出失败（已停转离线），点「恢复槽位」"
        else:
            status = "槽位未识别（可恢复）"
        return {
            "slot": True, "slot_missing": True, "slot_key": key,
            "slot_id": slot.get("slot_id") or key,
            "index": None, "sort_index": 9000,
            "model": slot.get("model") or "未知硬盘",
            "serial": slot.get("serial") or "",
            "pnp_id": slot.get("pnp_id") or "",
            "managed_id": slot.get("slot_id") or key,
            "is_removable": True, "interface": "USB",
            "status": status,
            "temp": "N/A", "reallocated": "N/A", "pending": "N/A",
            "attributes": [], "slot_ata_serial": slot.get("ata_serial") or "",
            "slot_last_seen": slot.get("last_seen") or 0,
            "slot_enclosure": slot.get("enclosure") or "",
            "slot_state": state or "",
        }

    def _present_keys_from_rows(self, present_rows):
        keys = set()
        for row in present_rows or []:
            key = self._slot_key(row.get("pnp_id", ""), row.get("serial", ""))
            if key:
                keys.add(key)
        return keys

    def get_slot_view(self, present_rows=None):
        """返回 {"rows": 近期可恢复槽位（最多 2 行）, "hidden": 其余历史槽位}。

        只把"最近 24 小时内确实被本程序弹出/弹出失败、且当前不在位"的槽位放进列表；
        白名单补种的历史槽位、以及更早的记录都折叠进"历史槽位"。
        """
        now = time.time()
        present_keys = self._present_keys_from_rows(present_rows)
        present_keys |= self._present_slot_identities()[0]
        recent, others = [], []
        for key, slot in _slot_state(self).items():
            if key in present_keys:
                continue
            state = slot.get("state")
            if state in ("ejected", "failed_offline"):
                stamp = slot.get("ejected_at") or slot.get("last_seen") or 0
                if not stamp or now - stamp <= self.RECENT_SLOT_RESTORE_HOURS * 3600:
                    recent.append((stamp, key, slot))
                    continue
            others.append((slot.get("last_seen") or slot.get("seeded_at") or 0, key, slot))
        recent.sort(key=lambda item: -item[0])
        others.sort(key=lambda item: -item[0])
        rows = [self._slot_row(key, slot)
                for _, key, slot in recent[:self.MAX_VISIBLE_SLOT_ROWS]]
        folded = recent[self.MAX_VISIBLE_SLOT_ROWS:] + others
        return {"rows": rows,
                "hidden": [self._slot_row(key, slot) for _, key, slot in folded]}

    def get_slot_placeholders(self, present_rows=None):
        """兼容旧调用：只返回列表中可见的近期可恢复槽位行。"""
        return self.get_slot_view(present_rows)["rows"]

    def get_hidden_slot_rows(self, present_rows=None):
        """返回折叠进"历史槽位"弹窗的槽位行。"""
        return self.get_slot_view(present_rows)["hidden"]

    def _note_bay_identity(self, bay_serial, disk, real_serial):
        """同一盘位插入**另一块盘**时，作废旧盘残留的缓存。

        身份口径：
        - SMART 历史、健康摘要、告警去重都按**真实 ATA 序列号**存 → 不同盘不会串用；
        - 但检测时间(`disk_last_check_times`)、UI 行、休眠/弹出名单按**盘位（桥接序列号）**
          记 → 同一盘位换盘后，新盘会继承旧盘的到期时间，界面也会继续显示旧盘的
          温度/健康，直到新盘第一次读取成功。这里读到真实序列号后立即识别并清理。
        """
        if not real_serial or not bay_serial or real_serial == bay_serial:
            return
        bay_serials = _bay_identity_state(self)
        previous = bay_serials.get(bay_serial)
        bay_serials[bay_serial] = real_serial
        # 槽位行（未在位时）用它显示"上次是哪块盘"，便于用户确认恢复的是哪个槽位
        slot = _slot_state(self).get(
            self._slot_key(getattr(disk, "pnp_id", ""), getattr(disk, "serial_number", "")))
        if slot is not None:
            slot["ata_serial"] = real_serial
            slot["model"] = ((getattr(disk, "model", "") or "").strip()
                             or slot.get("model", ""))
            self._persist_slots(force=True)
        if not previous or previous == real_serial:
            return
        logging.warning(
            "[Bay] 检测到同一盘位换盘: index=%s 桥接序列号=%s 旧盘=%s → 新盘=%s（旧盘数据已作废）",
            getattr(disk, "index", "?"), bay_serial, previous, real_serial)
        self.disk_health_status.pop(previous, None)
        notice_state = getattr(self, "_health_notice_state", None)
        if notice_state:
            notice_state.pop(previous, None)
        # 旧盘的 UI 行立刻作废（否则新盘第一次读取前会沿用旧盘的温度/健康）
        stale = [row for row in (getattr(self, "last_ui_data", None) or [])
                 if row.get("serial") == previous]
        if stale:
            self.last_ui_data = [row for row in self.last_ui_data
                                 if row.get("serial") != previous]
            logging.info("[Bay] 已移除旧盘 %s 的 %d 条 UI 缓存行", previous, len(stale))

    def _heal_serial_exclusion(self, real_serial, disk):
        """读到了真实序列号 → 这块盘现在就在位 → 解除它的"已弹出/休眠"屏蔽。

        为什么必须在这里解除：`ejected_disks` 是按**序列号字符串**记的，
        而 mark_disk_ejected 会把**真实 ATA 序列号**也写进去。用户把盘从 A 盘位
        拔下插到 B 盘位时，B 盘位的桥接序列号与黑名单里的不同（所以一开始能显示），
        但读出来的真实序列号相同 → 列表里这一行的 serial 正好命中黑名单 →
        `_merge_ui_data` 在下一轮又把它当"已弹出的盘"丢掉。
        表现就是"刚插入能看到、一两秒后又消失"（v1.3.90 实机复现）。

        反之，真正被弹出且已不在总线上的盘不会被读到，也就不会被误解除。
        """
        if not real_serial:
            return False
        healed = False
        if real_serial in self.ejected_disks:
            self.ejected_disks.discard(real_serial)
            healed = True
        if real_serial in self.sleeping_disks:
            self.sleeping_disks.discard(real_serial)
            try:
                if self.config_manager:
                    self.config_manager.remove_sleeping_disk(real_serial)
            except Exception as exc:
                logging.warning("清除休眠名单失败 %s: %s", real_serial, exc)
            healed = True
        if healed:
            logging.info("[Heal] 硬盘 %s 的真实序列号 %s 在位 → 解除已弹出/休眠屏蔽",
                         getattr(disk, "index", "?"), real_serial)
        return healed

    def _serials_for(self, serial, disk_index=None):
        """收集一个盘位对应的所有序列号。

        UI 记录里的 serial 可能是硬盘真实序列号（SATA IDENTIFY 得到），
        而设备缓存里是桥接芯片序列号（如 B000BBBBAAAA）。屏蔽/弹出时必须两者都覆盖，
        否则后台监控仍会访问正在弹出的盘，导致锁卷失败、弹出被否决。
        """
        targets = {s for s in [serial] if s}
        if disk_index is not None:
            for d in self.cached_disks:
                if getattr(d, "index", None) == disk_index:
                    s = getattr(d, "serial_number", None)
                    if s:
                        targets.add(s)
        return targets

    def mark_disk_sleeping(self, serial, disk_index=None):
        for s in self._serials_for(serial, disk_index):
            logging.info(f"将硬盘标记为休眠: {s}")
            self.ejected_disks.discard(s)
            self.sleeping_disks.add(s)
            if self.config_manager:
                self.config_manager.add_sleeping_disk(s)

    def mark_disk_ejected(self, serial, disk_index=None):
        targets = self._serials_for(serial, disk_index)
        logging.info(f"将硬盘标记为已弹出: {serial} (index={disk_index})")
        # 界面按槽位显示：把这个槽位标记为"已安全弹出/待恢复"（在剔除缓存之前）
        if disk_index is not None:
            self.mark_slot_ejected(disk_index)

        # 休眠屏蔽要按两种序列号一起清除（桥接序列号可能挂在休眠名单里）
        for s in targets:
            self.sleeping_disks.discard(s)
            if self.config_manager:
                self.config_manager.remove_sleeping_disk(s)

        if serial:
            self.ejected_disks.add(serial)
            self.disk_health_status.pop(serial, None)
            self.disk_last_check_times.pop(serial, None)

        # 立刻把该盘位从设备缓存中剔除：避免旧缓存把盘位里的新盘识别成旧盘。
        # 注意不要把桥接序列号加入 ejected_disks——同一个盘位换入新盘后，
        # 新盘应能在下次枚举时正常出现，而不是要等用户手动刷新。
        if disk_index is not None:
            self.cached_disks = [
                disk for disk in self.cached_disks
                if getattr(disk, "index", None) != disk_index
            ]
        elif serial:
            self.cached_disks = [
                disk for disk in self.cached_disks
                if getattr(disk, "serial_number", None) != serial
            ]
        # 允许后续正常扫描剩余设备，但不要再把已弹出的设备重新加回来，直到用户手动刷新。
        self.last_inventory_scan_time = 0

    def clear_all_sleeping(self):
        """pnputil 重启设备后所有盘一起醒来"""
        if self.sleeping_disks:
            logging.info(f"pnputil 唤醒后清除所有休眠标记: {self.sleeping_disks}")
            self.sleeping_disks.clear()
            self.last_inventory_scan_time = 0
            if self.config_manager:
                self.config_manager.set_sleeping_disks([])

    def mark_disk_awake(self, serial, disk_index=None):
        targets = self._serials_for(serial, disk_index)
        changed = False
        for s in targets:
            if s in self.sleeping_disks:
                logging.info(f"将硬盘标记为唤醒: {s}")
                self.sleeping_disks.remove(s)
                if self.config_manager:
                    self.config_manager.remove_sleeping_disk(s)
                changed = True
            if s in self.ejected_disks:
                logging.info(f"将硬盘从已弹出名单移除: {s}")
                self.ejected_disks.remove(s)
                changed = True
        if changed:
            self.last_inventory_scan_time = 0
            self.reset_idle_timer(serial)

    def clear_disk_exclusions(self):
        """手动刷新时清空休眠/已弹出屏蔽名单，允许系统重新发现设备。"""
        self.sleeping_disks.clear()
        self.ejected_disks.clear()
        if self.config_manager:
            self.config_manager.set_sleeping_disks([])
        self.last_inventory_scan_time = 0

    # ------------------------------------------- 盘位重新识别（v1.3.93）
    def get_reactivation_targets(self):
        """被安全弹出过的盘位桥节点（最近的在前），供「重新识别盘位」使用。"""
        try:
            return self.config_manager.get_reactivation_targets()
        except Exception as exc:
            logging.warning("读取盘位恢复记录失败: %s", exc)
            return []

    def remember_reactivation_target(self, instance_id, model="", serial="", slot_id=""):
        """记录本次弹出卸载掉的盘位桥节点。

        弹出会卸载盘位的 USB 桥节点；把盘插回同一盘位时 Windows 不会自动重建，
        必须由「重新识别盘位」按这个节点/其父集线器重新枚举。
        slot_id（槽位身份）会一并记录，供"按槽位显示"在重启后仍能显示该槽位。
        """
        if not instance_id:
            return
        try:
            self.config_manager.add_reactivation_target(instance_id, model, serial, slot_id)
            logging.info("[Reactivate] 已记录待恢复的盘位节点: %s (%s)", instance_id, model)
        except Exception as exc:
            logging.warning("记录盘位恢复目标失败: %s", exc)

    # ------------------------------------------------- 热插拔即时发现（v1.3.89）

    @staticmethod
    def _device_keys(disks):
        return {(getattr(d, "index", None), getattr(d, "serial_number", None))
                for d in disks}

    @staticmethod
    def _describe(disk):
        return "%s(%s) index=%s" % (getattr(disk, "model", "?"),
                                    getattr(disk, "serial_number", "?"),
                                    getattr(disk, "index", "?"))

    def _device_diff(self, before, after):
        old, new = self._device_keys(before), self._device_keys(after)
        added = [d for d in after
                 if (getattr(d, "index", None), getattr(d, "serial_number", None)) not in old]
        removed = [d for d in before
                   if (getattr(d, "index", None), getattr(d, "serial_number", None)) not in new]
        return added, removed

    def _sync_device_fingerprints(self):
        """用最近一次枚举更新"盘位指纹"，记录指纹变化的盘位。

        桥接柜（ASMT / D4 DAS 等）的序列号是**按盘位**分配的：同一盘位换盘后
        pnp_id/序列号都不变，只有型号会从"空盘位占位名"或上一块盘的型号变成新盘型号。
        所以换盘/空盘位插入只能靠 (pnp_id, serial, model) 的变化识别。
        """
        current = {}
        for disk in self.cached_disks:
            index = getattr(disk, "index", None)
            if index is None:
                continue
            current[index] = (getattr(disk, "pnp_id", "") or "",
                              getattr(disk, "serial_number", "") or "",
                              (getattr(disk, "model", "") or "").strip().upper())
        changed = {index for index, fingerprint in current.items()
                   if index in self._device_fingerprints
                   and self._device_fingerprints[index] != fingerprint}
        self._device_fingerprints = current
        if changed:
            self._pending_bay_changes |= changed
            logging.info("[Device] 盘位指纹变化（换盘/空盘位插入）: %s",
                         sorted(changed))
        return changed

    def _heal_reappeared_devices(self, disks):
        """同 pnp_id 的盘重新出现 → 解除"已弹出/隔离"屏蔽。

        这正是提示文案承诺的"请重新连接设备后恢复"：设备物理上已经回来了，
        继续屏蔽只会让用户看不到这块盘。只在**新鲜枚举到**该设备时才解除。
        """
        healed = []
        for disk in disks:
            pnp = (getattr(disk, "pnp_id", "") or "").upper()
            serial = getattr(disk, "serial_number", None)
            if pnp and pnp in self.eject_quarantine:
                self.eject_quarantine.discard(pnp)
                try:
                    self.config_manager.config["eject_quarantine"] = sorted(self.eject_quarantine)
                    self.config_manager.save_config()
                except Exception as exc:
                    logging.warning("保存隔离名单失败: %s", exc)
                healed.append("%s（解除隔离）" % pnp)
            if serial and serial in self.ejected_disks:
                self.ejected_disks.discard(serial)
                healed.append("%s（解除已弹出标记）" % serial)
        return healed

    def _placeholder_rows(self, disks):
        """给"列表里还没有行"的设备造一行占位（**不发任何 SMART/IDENTIFY**）。

        0x0007 是"任何设备变化"都会发的通知，如果每次事件都跑一遍 SMART 检测，
        会把空闲停转但未标记休眠的盘反复唤醒。所以：
        - 列表里已有的行**原样保留**（`_merge_ui_data` 负责沿用，SMART 数据不会丢）；
        - 只有列表里没有的盘位才补占位行，白名单盘给"待检测"、其余给"未加入白名单"，
          真实数据由正常的按盘调度补上（新盘 `disk_last_check_times` 为空 = 立即到期）。

        注意：**绝不能**用 `(index, serial)` 精确匹配去"沿用"旧行再整表替换——UI 行的
        serial 可能是 SATA IDENTIFY 得到的真实序列号，而设备缓存里是桥接序列号
        （见 `_merge_ui_data` 的说明）。v1.3.89 就是这么把已管理盘的 SMART 冲成
        "待检测"的。
        """
        whitelist = self.config_manager.get_managed_disk_whitelist()
        rows = []
        for disk in disks:
            serial = getattr(disk, "serial_number", None)
            pnp = getattr(disk, "pnp_id", "") or ""
            removable = bool(getattr(disk, "is_removable", False))
            interface = getattr(disk, "interface_type", "Unknown") or "Unknown"
            if interface == "IDE" and (removable or "USB" in pnp.upper()):
                interface = "USB (SATA)"
            elif "USB" in interface.upper():
                interface = "USB"
            managed_id = disk_id(disk)
            if serial and serial in self.sleeping_disks:
                status = "Sleeping"
            elif managed_id and managed_id in whitelist:
                status = "待检测"
            else:
                status = "未加入白名单（不管理）"
            rows.append({
                "index": getattr(disk, "index", None),
                "model": getattr(disk, "model", "Unknown"),
                "serial": serial, "pnp_id": pnp, "managed_id": managed_id,
                "is_removable": removable, "interface": interface,
                "status": status, "temp": "N/A",
                "reallocated": "N/A", "pending": "N/A", "attributes": [],
            })
        return rows

    def rescan_devices(self, reason="device_change"):
        """设备到达/移除后立即重扫，并把**完整**列表推给 UI。

        为什么必须"全量"：定时检测走 check_specific_disks(target_disks=...)，
        非白名单盘在那条路径里被 continue 跳过，而完整列表（含"未加入白名单
        （不管理）"行）只在 target_disks=None 时生成 → 新插入且还未勾选
        "纳入管理"的盘永远进不了侧栏，只能重启或手动刷新。

        枚举只读元数据（WMI/PnP/卷号映射），不发 ATA 命令、不唤醒休眠盘；
        句柄即用即关（实测 8 次枚举进程句柄增量 0）。
        """
        if not getattr(self, "running", False):
            return {"skipped": "not_running"}
        if self.shutdown_mode:
            logging.info("[Rescan] 关机静默模式，跳过设备重扫: reason=%s", reason)
            return {"skipped": "shutdown_mode"}
        if self.removal_pending.is_set():
            logging.info("[Rescan] 弹出/移除事务进行中，跳过设备重扫: reason=%s", reason)
            return {"skipped": "removal_pending"}

        with self.scan_lock:                       # RLock：内部再取锁是安全的
            before = list(self.cached_disks)
            self.last_inventory_scan_time = 0      # 强制下一次调用真的去枚举
            self._get_cached_or_scan_disks(force=True)   # 强制枚举（副作用：刷新 cached_disks）
            after = list(self.cached_disks)
            added, removed = self._device_diff(before, after)
            self._sync_device_fingerprints()
            changed = sorted(self._pending_bay_changes)
            self._pending_bay_changes.clear()
            healed = self._heal_reappeared_devices(after)
            # 设备有变化 → 清掉相关盘位的失败退避，让"重新插入/换盘"能立刻重试
            # （否则无响应盘位的 5 分钟退避会让刚插好的盘也等着）
            touched = {getattr(d, "serial_number", None) for d in added}
            for disk in after:
                if getattr(disk, "index", None) in set(changed):
                    touched.add(getattr(disk, "serial_number", None))
            for serial in touched:
                if serial and _probe_state(self).pop(serial, None):
                    logging.info("设备变化：解除盘位 %s 的失败退避", serial)
            # 解除屏蔽之后再过滤：刚"重新插入后恢复"的盘这一轮就要出现在列表里
            disks = self._filter_excluded_disks(self.cached_disks)

            # 增量补行，绝不整表重建：
            # ① 换盘的盘位先丢掉旧行（同一盘位换了盘，旧行的型号/健康数据都不再有效）；
            base = list(self.last_ui_data)
            if changed:
                base = [r for r in base if r.get("index") not in set(changed)]
                for disk in disks:
                    if getattr(disk, "index", None) in set(changed):
                        # 调度按桥接序列号记时间，而序列号是按盘位固定的：
                        # 不清掉就会沿用上一块盘的到期时间，新盘可能几小时内都不被检测。
                        self.disk_last_check_times.pop(getattr(disk, "serial_number", None), None)
            # ② 其余已存在的行原样保留（SMART 数据不能丢）；
            # ③ 只给"列表里没有的盘位"补占位行。
            known_indexes = {r.get("index") for r in base}
            missing = [d for d in disks
                       if getattr(d, "index", None) not in known_indexes]
            rows = self._merge_ui_data(base, self._placeholder_rows(missing))

            if added or removed or healed or changed or missing:
                logging.info(
                    "[Rescan] reason=%s 新增=[%s] 移除=[%s] 换盘盘位=%s 解除屏蔽=[%s] 补行=%s",
                    reason,
                    ", ".join(self._describe(d) for d in added) or "-",
                    ", ".join(self._describe(d) for d in removed) or "-",
                    changed or "-",
                    ", ".join(healed) or "-",
                    [getattr(d, "index", None) for d in missing] or "-")
            else:
                logging.info("[Rescan] reason=%s 设备清单无变化（%d 个）", reason, len(after))
            self.last_ui_data = rows
            if self.callback_update_ui:
                self.callback_update_ui(rows)
        return {"added": len(added), "removed": len(removed), "changed_bays": changed,
                "healed": healed, "total": len(disks), "rows": len(rows)}

    def pause_for_removal(self, disk_index):
        """系统即将移除设备，立即释放该盘所有资源"""
        logging.info(f"暂停监控以允许设备移除: PhysicalDrive{disk_index}")
        self.last_inventory_scan_time = time.time() + 120
        self.cached_disks = [
            d for d in self.cached_disks
            if getattr(d, "index", None) != disk_index
        ]
        try:
            import pythoncom
            pythoncom.CoFreeUnusedLibraries()
        except Exception:
            pass

    def resume_after_removal(self):
        """设备移除完成后恢复扫描"""
        logging.info("设备移除完毕，恢复监控扫描")
        self.last_inventory_scan_time = 0

    def _check_idle_timers(self):
        if self.removal_pending.is_set():
            return
        with self.scan_lock:
            if not self.removal_pending.is_set():
                self._check_idle_timers_locked()

    def _check_idle_timers_locked(self):
        """简单倒计时——超时后触发休眠（等同于点击立即休眠按钮）"""
        try:
            disks = self._get_cached_or_scan_disks(force=False)
            now = time.time()

            for disk in disks:
                idx = disk.index
                serial = disk.serial_number

                if self.removal_pending.is_set():
                    return
                if (self.is_eject_blocked(disk) or
                        disk_id(disk) not in self.config_manager.get_managed_disk_whitelist() or
                        serial in self.sleeping_disks or serial in self.ejected_disks):
                    self._idle_tracker.pop(idx, None)
                    continue

                timeout_mins = self.config_manager.get_sleep_timer(serial)
                if timeout_mins <= 0:
                    self._idle_tracker.pop(idx, None)
                    continue

                tracker = self._idle_tracker.get(idx)
                if tracker is None:
                    self._idle_tracker[idx] = {"start": now, "timeout": timeout_mins}
                    logging.info(
                        f"Idle timer started: Disk {idx} -> SLEEP in {timeout_mins} min"
                    )
                    continue

                current_timeout = self.config_manager.get_sleep_timer(serial)
                if current_timeout != tracker.get("timeout"):
                    tracker["timeout"] = current_timeout
                    tracker["start"] = now

                elapsed = now - tracker["start"]
                if elapsed >= tracker["timeout"] * 60:
                    logging.info(
                        f"Idle timer fired: Disk {idx}, timeout={tracker['timeout']}min, "
                        f"elapsed={elapsed:.0f}s"
                    )
                    try:
                        from src.core.device_manager import DeviceManager
                        if not DeviceManager.is_managed_disk(idx):
                            logging.info("自动休眠前白名单复核失败，跳过磁盘 %s", idx)
                            self._idle_tracker.pop(idx, None)
                            continue
                        from src.hal.asm_commander import ASMCommander
                        with ASMCommander(idx) as cmd:
                            if cmd.sleep():
                                self.mark_disk_sleeping(serial, idx)
                                logging.info(f"Auto-sleep OK: Disk {idx}")
                            else:
                                logging.warning(f"Auto-sleep FAIL: Disk {idx}")
                    except Exception as e:
                        logging.warning(f"Auto-sleep exception: {e}")
                    self._idle_tracker.pop(idx, None)

        except Exception as e:
            logging.debug(f"Idle timer check failed: {e}")

    def reset_idle_timer(self, serial, disk_index=None):
        """用户修改休眠时间或唤醒后调用——重新开始倒计时"""
        if disk_index is not None:
            self._idle_tracker.pop(disk_index, None)
            return
        for idx, tracker in list(self._idle_tracker.items()):
            if tracker.get("serial") == serial:
                del self._idle_tracker[idx]

    def is_eject_blocked(self, disk):
        return (getattr(disk, "pnp_id", "") or "").upper() in self.eject_quarantine

    def reset_unmanaged_idle_timers(self):
        allowed = self.config_manager.get_managed_disk_whitelist()
        for disk in self.cached_disks:
            if disk_id(disk) not in allowed:
                self._idle_tracker.pop(getattr(disk, 'index', None), None)

    def quarantine_eject(self, pnp_id):
        if pnp_id:
            self.eject_quarantine.add(pnp_id.upper())
            self.config_manager.config["eject_quarantine"] = sorted(self.eject_quarantine)
            self.config_manager.save_config()

    def _filter_excluded_disks(self, disks):
        return [disk for disk in disks if not self.is_eject_blocked(disk)
                and getattr(disk, "serial_number", None) not in self.ejected_disks]

    def stop(self):
        logging.info("监控服务收到停止请求")
        self.shutdown_mode = True
        self.running = False
