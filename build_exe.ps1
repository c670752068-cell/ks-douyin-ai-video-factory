$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 图标直接用仓库里的 launcher\app.ico（与 static\logo.svg 同款），不要在这里重新画
if (-not (Test-Path "launcher\app.ico")) { throw "缺少 launcher\app.ico" }

# 窗口组件：微软官方 WebView2 SDK，固定版本并校验，编译时打包进 exe
$ver = "1.0.4443.33"
$sha = "a570cb0767db31c525040c4f889aa32cedbd71ff92d5fc2e0e98b85f9530d44b"
$wv = "launcher\obj\webview2-$ver"
if (-not (Test-Path "$wv\lib")) {
    New-Item -ItemType Directory -Force "launcher\obj" | Out-Null
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest -UseBasicParsing "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$ver/microsoft.web.webview2.$ver.nupkg" -OutFile "$wv.zip"
    if ((Get-FileHash "$wv.zip" -Algorithm SHA256).Hash -ne $sha) { throw "WebView2 组件校验不一致，已停止" }
    Expand-Archive "$wv.zip" $wv -Force
}

$exe = "抖音快手AI带货视频工厂.exe"
$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
& $csc /nologo /target:winexe /optimize+ `
    /out:"$exe" `
    /win32icon:"launcher\app.ico" /win32manifest:"launcher\app.manifest" `
    /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
    /r:"$wv\lib\net462\Microsoft.Web.WebView2.Core.dll" /r:"$wv\lib\net462\Microsoft.Web.WebView2.WinForms.dll" `
    /resource:"$wv\lib\net462\Microsoft.Web.WebView2.Core.dll,Microsoft.Web.WebView2.Core.dll" `
    /resource:"$wv\lib\net462\Microsoft.Web.WebView2.WinForms.dll,Microsoft.Web.WebView2.WinForms.dll" `
    /resource:"$wv\runtimes\win-x64\native\WebView2Loader.dll,WebView2Loader.x64.dll" `
    /resource:"$wv\runtimes\win-x86\native\WebView2Loader.dll,WebView2Loader.x86.dll" `
    /resource:"$wv\LICENSE.txt,WebView2-LICENSE.txt" `
    "launcher\Program.cs" "launcher\MainWindow.cs"
if ($LASTEXITCODE -ne 0) { throw "编译失败" }

# 把新 exe 的指纹写进 build_info.py，软件内「检查更新」靠它判断桌面程序要不要换
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower()
$bi = [IO.File]::ReadAllText("$PSScriptRoot\build_info.py")
$bi = [regex]::Replace($bi, 'LAUNCHER_SHA256 = "[0-9a-f]*"', "LAUNCHER_SHA256 = `"$hash`"")
[IO.File]::WriteAllText("$PSScriptRoot\build_info.py", $bi, (New-Object Text.UTF8Encoding $false))

Write-Output "EXE_COMPILED_OK $hash"
