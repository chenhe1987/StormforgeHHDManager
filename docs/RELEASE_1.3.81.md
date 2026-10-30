# Stormforge Disk Manager 1.3.81

本版本恢复已验证的 Windows `SERVICE_CONTROL_PRESHUTDOWN` 关机停转流程。GUI 收到 `WM_QUERYENDSESSION` 后只冻结后台监控，LocalSystem 服务在应用退出、卷句柄释放后执行：刷卷缓存、尽力离线、重试 ATA SLEEP。服务严格读取 GUI 写入的白名单快照，不会操作未勾选的外置硬盘。

本次修复针对“关机开始时已停转，随后又重新转动”：此前 GUI 过早发送 SLEEP，Windows 后续卷/设备收尾会重新访问硬盘；现在最终停转被推迟到 PRESHUTDOWN 阶段。
