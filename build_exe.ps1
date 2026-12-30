$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 图标直接用仓库里的 launcher\app.ico（与 static\logo.svg 同款），不要在这里重新画
if (-not (Test-Path "launcher\app.ico")) { throw "缺少 launcher\app.ico" }

$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
& $csc /nologo /target:winexe /optimize+ `
    /out:"抖音快手AI带货视频工厂.exe" `
    /win32icon:"launcher\app.ico" `
    /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
    "launcher\Program.cs"

Write-Output "EXE_COMPILED_OK"
