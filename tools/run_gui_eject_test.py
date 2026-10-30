"""Run the real GUI without changing startup/service installation settings."""
from pathlib import Path
import sys
import logging

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QSharedMemory
from src.core.config_manager import ConfigManager
from src.core import shutdown_service

# Only installation/boot recovery side effects are suppressed. Real monitor,
# native HWND notifications, backend IOCTLs, GUI slots and signals remain active.
ConfigManager.is_autostart_enabled = lambda self: True
ConfigManager.set_sleep_timer = ConfigManager.set_sleep_timer
ConfigManager.get_sleep_timer = lambda self, serial: 0
shutdown_service.bring_all_external_disks_online = lambda: None
shutdown_service.ensure_service_installed_and_running = lambda **kw: shutdown_service.is_service_running()

logging.basicConfig(filename=str(ROOT / "tools/gui_native_eject_test.log"),
                    level=logging.INFO, encoding="utf-8", force=True,
                    format="%(asctime)s %(levelname)s %(message)s")
from src.ui.main_window import MainWindow

app = QApplication(sys.argv)
shared = QSharedMemory("StormForgeDiskManager_UniqueKey_v1")
if not shared.create(1):
    raise SystemExit("An existing GUI is running")
window = MainWindow()
window.show()
raise SystemExit(app.exec())
