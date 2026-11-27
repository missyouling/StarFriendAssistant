param(
    [Parameter(Mandatory=$true)][string]$OutputDir,
    [Parameter(Mandatory=$true)][string]$WorkDir,
    [Parameter(Mandatory=$true)][string]$HdcDir,
    [Parameter(Mandatory=$true)][string]$TesseractDir
)
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$versionText = Get-Content -LiteralPath (Join-Path $projectRoot 'version.py') -Raw
if ($versionText -notmatch "(?m)^__version__\s*=\s*'([0-9]+)\.([0-9]+)\.([0-9]+)'\s*$") { throw 'version.py 中的版本号格式无效' }
$major, $minor, $patch = [int]$Matches[1], [int]$Matches[2], [int]$Matches[3]
$version = "$major.$minor.$patch"
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$zipPath = Join-Path $OutputDir "StarFriendAssistant-v$version-Windows-x64.zip"
if (Test-Path -LiteralPath $zipPath) { throw "目标文件已存在，未覆盖：$zipPath" }
foreach ($required in @(
    (Join-Path $HdcDir 'hdc.exe'), (Join-Path $HdcDir 'libusb_shared.dll'),
    (Join-Path $HdcDir 'NOTICE.txt'), (Join-Path $TesseractDir 'tesseract.exe'),
    (Join-Path $TesseractDir 'tessdata\eng.traineddata'),
    (Join-Path $TesseractDir 'tessdata\chi_sim.traineddata'),
    (Join-Path $TesseractDir 'doc\LICENSE')
)) { if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "缺少文件：$required" } }
$buildId = [guid]::NewGuid().ToString('N')
$buildRoot = Join-Path $WorkDir "star-package-$buildId"
New-Item -ItemType Directory -Path $buildRoot -ErrorAction Stop | Out-Null
$distRoot = Join-Path $buildRoot 'dist'
$buildCache = Join-Path $buildRoot 'build'
$specDir = Join-Path $buildRoot 'spec'
New-Item -ItemType Directory -Path $specDir | Out-Null
$versionFile = Join-Path $specDir 'version-info.txt'
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($major, $minor, $patch, 0), prodvers=($major, $minor, $patch, 0), mask=0x3f, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904b0', [
    StringStruct('FileDescription', 'Star Friend Assistant'),
    StringStruct('FileVersion', '$version'),
    StringStruct('InternalName', 'StarFriendAssistant'),
    StringStruct('OriginalFilename', 'StarFriendAssistant.exe'),
    StringStruct('ProductName', 'Star Friend Assistant'),
    StringStruct('ProductVersion', '$version')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
"@ | Set-Content -LiteralPath $versionFile -Encoding utf8
& python -m PyInstaller --noconfirm --clean --onedir --windowed --name StarFriendAssistant `
    --version-file $versionFile --hidden-import friend_harvest `
    --copy-metadata numpy --copy-metadata Pillow `
    --distpath $distRoot --workpath $buildCache --specpath $specDir (Join-Path $projectRoot 'app.py')
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 打包失败' }
$bundle = Join-Path $distRoot 'StarFriendAssistant'
Copy-Item -LiteralPath (Join-Path $projectRoot 'assets') -Destination (Join-Path $bundle 'assets') -Recurse
$hdcTarget = Join-Path $bundle 'tools\hdc'
$ocrTarget = Join-Path $bundle 'tools\tesseract'
$trainedTarget = Join-Path $ocrTarget 'tessdata'
$noticeTarget = Join-Path $bundle '使用说明和第三方组件'
New-Item -ItemType Directory -Path $hdcTarget,$trainedTarget,$noticeTarget -Force | Out-Null
foreach ($f in @('hdc.exe', 'libusb_shared.dll', 'NOTICE.txt')) {
    Copy-Item -LiteralPath (Join-Path $HdcDir $f) -Destination $hdcTarget
}
Copy-Item -LiteralPath (Join-Path $TesseractDir 'tesseract.exe') -Destination $ocrTarget
Get-ChildItem -LiteralPath $TesseractDir -Filter '*.dll' -File | Copy-Item -Destination $ocrTarget
foreach ($f in @('eng.traineddata','chi_sim.traineddata')) {
    Copy-Item -LiteralPath (Join-Path $TesseractDir "tessdata\$f") -Destination $trainedTarget
}
Copy-Item -LiteralPath (Join-Path $TesseractDir 'doc\LICENSE') -Destination (Join-Path $noticeTarget 'Tesseract-LICENSE.txt')
Copy-Item -LiteralPath (Join-Path $HdcDir 'NOTICE.txt') -Destination (Join-Path $noticeTarget 'OpenHarmony-SDK-NOTICE.txt')
Copy-Item -LiteralPath (Join-Path $projectRoot '发布版使用说明.txt') -Destination (Join-Path $bundle '使用说明.txt')
Copy-Item -LiteralPath (Join-Path $projectRoot '更新说明.md') -Destination (Join-Path $bundle '更新说明.md')
Copy-Item -LiteralPath (Join-Path $projectRoot 'README.md') -Destination (Join-Path $bundle 'README.md')
New-Item -ItemType Directory -Path (Join-Path $bundle 'docs') -Force | Out-Null
foreach ($doc in @('burn-in-placement-protocol.md', 'wol-qr-pairing-protocol.md')) {
    Copy-Item -LiteralPath (Join-Path $projectRoot "docs/$doc") -Destination (Join-Path $bundle 'docs')
}
$senderDocs = Join-Path $bundle 'linux_push_sender'
New-Item -ItemType Directory -Path $senderDocs -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $projectRoot 'linux_push_sender/宝塔部署命令.md') -Destination $senderDocs
@'
@echo off
cd /d "%~dp0"
"%~dp0StarFriendAssistant.exe" --self-test "%~dp0component-check.json"
if errorlevel 1 (
    echo Component check failed. See component-check.json for details.
) else (
    echo Component check completed. See component-check.json for details.
)
if exist "%~dp0component-check.json" type "%~dp0component-check.json"
pause
'@ | Set-Content -LiteralPath (Join-Path $bundle '诊断组件.cmd') -Encoding ascii
@'
Tesseract OCR 及其语言数据来自本机构建时选择的 Tesseract 安装目录，项目：https://github.com/tesseract-ocr/tesseract
HDC 及 libusb_shared 来自构建时选择的 OpenHarmony SDK，项目：https://github.com/openharmony/developtools_hdc
本包使用 PyInstaller、Python、Pillow 和 NumPy。Python 与各库的许可证见程序的 _internal 文件夹和各发行包中的许可文件。
使用和分发第三方组件时，应遵循对应组件的许可条款。
'@ | Set-Content -LiteralPath (Join-Path $noticeTarget '组件来源.txt') -Encoding utf8
$testReport = Join-Path $buildRoot 'component-check.json'
$appExe = Join-Path $bundle 'StarFriendAssistant.exe'
$testProcess = Start-Process -FilePath $appExe -ArgumentList @('--self-test', ('"' + $testReport + '"')) -WindowStyle Hidden -Wait -PassThru
if (-not (Test-Path -LiteralPath $testReport)) { throw '打包程序未生成组件自检报告' }
$testResult = Get-Content -LiteralPath $testReport -Raw -Encoding utf8 | ConvertFrom-Json
if ($testProcess.ExitCode -ne 0 -or -not $testResult.success) {
    throw "打包组件自检失败：$($testResult.error)（报告：$testReport）"
}
# Running the self-test creates an empty data directory; keep runtime data out of the ZIP.
$testData = Join-Path $bundle 'data'
if (Test-Path -LiteralPath $testData) {
    $resolvedBundle = (Resolve-Path -LiteralPath $bundle).Path.TrimEnd('\')
    $resolvedTestData = (Resolve-Path -LiteralPath $testData).Path
    $expectedTestData = Join-Path $resolvedBundle 'data'
    $dataItem = Get-Item -LiteralPath $testData -Force
    if ($resolvedTestData -ne $expectedTestData -or
        ($dataItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        throw "拒绝清理构建目录之外的数据路径：$resolvedTestData"
    }
    Remove-Item -LiteralPath $resolvedTestData -Recurse -Force
}
Compress-Archive -LiteralPath $bundle -DestinationPath $zipPath -CompressionLevel Optimal
Write-Output "SELF_TEST=OK"
Write-Output "BUNDLE=$bundle"
Write-Output "ZIP=$zipPath"
