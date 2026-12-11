$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -c "
from PIL import Image, ImageDraw
img = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([(12, 12), (244, 244)], radius=58, fill=(255, 255, 255, 255), outline=(17, 110, 85, 255), width=12)
d.rounded_rectangle([(34, 34), (222, 222)], radius=44, fill=(17, 110, 85, 255))
d.polygon([(98, 76), (98, 180), (184, 128)], fill=(255, 255, 255, 255))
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
