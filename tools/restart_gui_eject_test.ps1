$ErrorActionPreference = 'Stop'
$ejectTestScript = Join-Path $PSScriptRoot 'run_gui_eject_test.py'
Get-CimInstance Win32_Process | Where-Object {
    $_.Name -eq 'python.exe' -and $_.CommandLine -and $_.CommandLine.Contains($ejectTestScript)
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process -FilePath 'C:\Users\chenh\AppData\Local\Programs\Python\Python311\python.exe' -WindowStyle Hidden -WorkingDirectory (Split-Path $PSScriptRoot) -ArgumentList ('"' + $ejectTestScript + '"')
