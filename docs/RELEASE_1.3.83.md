# Stormforge DiskManager 1.3.83

关机停转从 PRESHUTDOWN 延后到 SERVICE_CONTROL_SHUTDOWN。其他服务完成预关机阶段后，本程序才对 GUI 白名单中的目标盘直接发送 ATA SLEEP。不卸载、不离线、不回退 STANDBY。

此调整用于减少硬盘提前休眠后 Windows 等待存储请求超时的机会，并非保证消除所有存储超时。命令耗时和完整关机耗时需要分别核对。服务日志新增“最终关机 SLEEP 总耗时”。没有修改 Windows 全局存储超时或其他服务。

使用前退出旧版，完整解压并以管理员身份运行本目录的 Stormforge_DiskManager_v1.3.83.exe，确认需要停转的硬盘已勾选“纳入管理”。

关机前：保存正在编辑的文件并关闭使用这些文件的软件；等待硬盘柜上的复制、移动、下载、备份完成，再点击 Windows“关机”。

验证目标：硬盘保持停转，同时比较点击关机至电脑断电的时间；重启后检查 app.log 中 SERVICE_CONTROL_SHUTDOWN 和 System 日志中的 UASPStor 129 事件。本版本已完成服务通知模拟测试，实机关机时长尚待验证。
