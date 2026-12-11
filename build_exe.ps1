$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -c "
from PIL import Image, ImageDraw
img = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
# Stitch Emerald Workbench rounded gradient-style icon + white pine tree ('park')
d.rounded_rectangle([(16, 16), (240, 240)], radius=56, fill=(15, 118, 110, 255))
d.rounded_rectangle([(24, 24), (232, 232)], radius=48, fill=(0, 106, 99, 255))
# Pine tree canopy & trunk
d.polygon([(128, 54), (78, 122), (178, 122)], fill=(255, 255, 255, 255))
d.polygon([(128, 92), (64, 168), (192, 168)], fill=(255, 255, 255, 255))
d.rounded_rectangle([(116, 162), (140, 202)], radius=6, fill=(255, 255, 255, 255))
img.save('launcher/app.ico', format='ICO', sizes=[(256,256), (64,64), (48,48), (32,32), (16,16)])
print('ICO_GENERATED')
"

$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
& $csc /nologo /target:winexe /optimize+ `
    /out:"抖音快手AI带货视频工厂.exe" `
    /win32icon:"launcher\app.ico" `
    /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
    "launcher\Program.cs"

Write-Output "EXE_COMPILED_OK"
