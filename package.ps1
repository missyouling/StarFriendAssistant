param(
    [Parameter(Mandatory=$true)][string]$OutputDir,
    [Parameter(Mandatory=$true)][string]$WorkDir,
    [Parameter(Mandatory=$true)][string]$HdcDir,
    [Parameter(Mandatory=$true)][string]$TesseractDir,
    [string]$WolPublicUrl,
    [string]$WolPublicCaFile,
    [switch]$SkipUiTest,
    [switch]$WithoutWol
)
$ErrorActionPreference = 'Stop'
if ($WithoutWol) {
    if ($WolPublicUrl -or $WolPublicCaFile) { throw 'WithoutWol 不能与公开版 HTTPS 配置同时使用' }
} elseif (-not $WolPublicUrl) {
    $WolPublicUrl = $env:STARFRIEND_WOL_RELEASE_URL
    if (-not $WolPublicUrl) { $WolPublicUrl = [Environment]::GetEnvironmentVariable('STARFRIEND_WOL_RELEASE_URL', 'User') }
    if (-not $WolPublicCaFile) {
        $WolPublicCaFile = $env:STARFRIEND_WOL_RELEASE_CA_FILE
        if (-not $WolPublicCaFile) {
            $WolPublicCaFile = [Environment]::GetEnvironmentVariable('STARFRIEND_WOL_RELEASE_CA_FILE', 'User')
        }
    }
    if (-not $WolPublicUrl) { throw '缺少运营 HTTPS 地址，请设置 STARFRIEND_WOL_RELEASE_URL、传入 WolPublicUrl 或显式选择 WithoutWol' }
}
$wolPublicFiles = @()
if ($WolPublicCaFile -and -not $WolPublicUrl) { throw 'WolPublicCaFile 需要同时指定 WolPublicUrl' }
if ($WolPublicUrl) {
    $wolUri = $null
    if (-not [uri]::TryCreate($WolPublicUrl, [UriKind]::Absolute, [ref]$wolUri) -or
        $wolUri.Scheme -cne 'https' -or -not $wolUri.Host -or $wolUri.UserInfo -or
        $wolUri.AbsolutePath -cne '/wol/notify' -or $wolUri.Query -or $wolUri.Fragment -or
        $WolPublicUrl -cnotmatch '^https://[^/?#]+/wol/notify$') {
        throw 'WolPublicUrl 必须为完整的 HTTPS /wol/notify 地址'
    }
    $wolPublicFiles += 'wol-public.json'
    if ($WolPublicCaFile) {
        $WolPublicCaFile = (Resolve-Path -LiteralPath $WolPublicCaFile).Path
        # Pass code on stdin: Windows PowerShell 5.1 strips quotes in native -c arguments.
        $verifyCa = @'
import ssl
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = path.read_bytes()
if (len(data) > 5000 or data.count(b"-----BEGIN CERTIFICATE-----") != 1
        or data.count(b"-----END CERTIFICATE-----") != 1 or b"PRIVATE KEY" in data):
    raise ValueError("invalid public CA certificate PEM")
ssl.create_default_context(cafile=str(path))
'@
        $verifyCa | & python - $WolPublicCaFile
        if ($LASTEXITCODE -ne 0) { throw 'WolPublicCaFile 必须是最多 5000 字节的公开 CA 证书 PEM' }
        $wolPublicFiles += 'wol-public-ca.crt'
    }
    # Check the client's trust chain without sending any credentials.
    $verifyHttps = @'
import json
import ssl
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, build_opener

class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

try:
    endpoint = urlsplit(sys.argv[1])._replace(path='/healthz').geturl()
    context = ssl.create_default_context(cafile=sys.argv[2] if len(sys.argv) > 2 else None)
    opener = build_opener(ProxyHandler({}), RejectRedirect(), HTTPSHandler(context=context))
    with opener.open(endpoint, timeout=8) as response:
        if response.status != 200 or json.loads(response.read(4096)).get('status') != 'ok':
            raise ValueError('invalid health response')
except Exception as error:
    print(f'WOL HTTPS health check failed: {type(error).__name__}', file=sys.stderr)
    sys.exit(1)
'@
    $verifyArgs = @($WolPublicUrl)
    if ($WolPublicCaFile) { $verifyArgs += $WolPublicCaFile }
    $verifyHttps | & python - @verifyArgs
    if ($LASTEXITCODE -ne 0) { throw '运营服务 HTTPS 健康检查失败，请核对地址、证书和服务状态' }
}
$projectRoot = $PSScriptRoot
$versionText = Get-Content -LiteralPath (Join-Path $projectRoot 'version.py') -Raw
if ($versionText -notmatch "(?m)^__version__\s*=\s*'([0-9]+)\.([0-9]+)\.([0-9]+)'\s*$") { throw 'version.py 中的版本号格式无效' }
$major, $minor, $patch = [int]$Matches[1], [int]$Matches[2], [int]$Matches[3]
$version = "$major.$minor.$patch"
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$OutputDir = (Resolve-Path -LiteralPath $OutputDir).Path
$zipPath = Join-Path $OutputDir "StarFriendAssistant-v$version-Windows-x64-candidate.zip"
if (Test-Path -LiteralPath $zipPath) { throw "目标文件已存在，未覆盖：$zipPath" }
$phoneHelper = 'tools/phone/StarFriendCapture.hap'
$hdcFiles = @('hdc.exe', 'libusb_shared.dll', 'NOTICE.txt')
$maintenanceFiles = @('manage-install.ps1', '停止助手.cmd', '卸载助手.cmd')
$ocrLanguages = @('eng.traineddata', 'chi_sim.traineddata')
$qtLicenses = @('LGPL-3.0-only.txt', 'GPL-3.0-only.txt')
$qtRuntimeFiles = @('Qt6Core.dll', 'Qt6Gui.dll', 'Qt6Widgets.dll', 'Qt6Svg.dll', 'plugins/platforms/qwindows.dll')
$docFiles = @(
    'burn-in-placement-protocol.md', 'wol-qr-pairing-protocol.md', 'windows-preview.png', '发布验收.md', '发布验收模板.json', '识别与定位管理.md',
    'friend-recognition-regions.png', 'friend-recognition-fast.png', 'friend-crop-selection-example.png',
    '微信赞赏码PixPin_2026-12-02_10-44-44.png', '支付宝PixPin_2026-12-02_10-45-29.png'
)
foreach ($required in @(
    (Join-Path $projectRoot 'assets\farm\grid_model.json'),
    (Join-Path $projectRoot 'assets\friend\board_rim_1.png'),
    (Join-Path $projectRoot 'assets\friend\board_rim_2.png'),
    (Join-Path $projectRoot 'assets\friend\board_rim_wide_1.png'),
    (Join-Path $projectRoot 'assets\friend\board_rim_wide_2.png'),
    (Join-Path $projectRoot 'assets\orders\backpack.png'),
    (Join-Path $projectRoot 'assets\page_redetect\douyin-comments.jpg'),
    (Join-Path $projectRoot 'assets\page_redetect\friend-garden.jpg'),
    (Join-Path $projectRoot 'assets\page_redetect\friend-list.jpg'),
    (Join-Path $projectRoot 'assets\page_redetect\garden-orders.jpg'),
    (Join-Path $projectRoot 'assets\page_redetect\own-garden.jpg'),
    (Join-Path $projectRoot 'assets\page_redetect\star-search.jpg'),
    (Join-Path $projectRoot $phoneHelper),
    (Join-Path $HdcDir 'hdc.exe'), (Join-Path $HdcDir 'libusb_shared.dll'),
    (Join-Path $HdcDir 'NOTICE.txt'), (Join-Path $TesseractDir 'tesseract.exe'),
    (Join-Path $TesseractDir 'tessdata\eng.traineddata'),
    (Join-Path $TesseractDir 'tessdata\chi_sim.traineddata'),
    (Join-Path $TesseractDir 'doc\LICENSE')
)) { if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "缺少文件：$required" } }
$buildId = [guid]::NewGuid().ToString('N')
$buildRoot = Join-Path $WorkDir "star-package-$buildId"
New-Item -ItemType Directory -Path $buildRoot -ErrorAction Stop | Out-Null
$buildRoot = (Resolve-Path -LiteralPath $buildRoot).Path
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
    --copy-metadata numpy --copy-metadata Pillow --copy-metadata PySide6-Essentials --copy-metadata shiboken6 `
    --distpath $distRoot --workpath $buildCache --specpath $specDir (Join-Path $projectRoot 'app.py')
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 打包失败' }
$bundle = Join-Path $distRoot 'StarFriendAssistant'
$supporterFiles = @()
$supporterConfig = Join-Path $projectRoot 'supporters-public.json'
if (Test-Path -LiteralPath $supporterConfig -PathType Leaf) {
    # Only the public feed URL is bundled, not the local list under data/.
    Copy-Item -LiteralPath $supporterConfig -Destination (Join-Path $bundle 'supporters-public.json')
    $supporterFiles += 'supporters-public.json'
}
if ($WolPublicUrl) {
    $wolConfig = @{ url = $WolPublicUrl }
    if ($WolPublicCaFile) {
        $wolConfig.ca = 'wol-public-ca.crt'
        Copy-Item -LiteralPath $WolPublicCaFile -Destination (Join-Path $bundle $wolConfig.ca)
    }
    $wolConfig | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $bundle 'wol-public.json') -Encoding utf8
}
Copy-Item -LiteralPath (Join-Path $projectRoot 'assets') -Destination (Join-Path $bundle 'assets') -Recurse
$phoneTarget = Join-Path $bundle 'tools\phone'
New-Item -ItemType Directory -Path $phoneTarget -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $projectRoot $phoneHelper) -Destination $phoneTarget
$hdcTarget = Join-Path $bundle 'tools\hdc'
$ocrTarget = Join-Path $bundle 'tools\tesseract'
$trainedTarget = Join-Path $ocrTarget 'tessdata'
$noticeTarget = Join-Path $bundle '使用说明和第三方组件'
New-Item -ItemType Directory -Path $hdcTarget,$trainedTarget,$noticeTarget -Force | Out-Null
foreach ($f in $hdcFiles) {
    Copy-Item -LiteralPath (Join-Path $HdcDir $f) -Destination $hdcTarget
}
Copy-Item -LiteralPath (Join-Path $TesseractDir 'tesseract.exe') -Destination $ocrTarget
Get-ChildItem -LiteralPath $TesseractDir -Filter '*.dll' -File | Copy-Item -Destination $ocrTarget
foreach ($f in $ocrLanguages) {
    Copy-Item -LiteralPath (Join-Path $TesseractDir "tessdata\$f") -Destination $trainedTarget
}
Copy-Item -LiteralPath (Join-Path $TesseractDir 'doc\LICENSE') -Destination (Join-Path $noticeTarget 'Tesseract-LICENSE.txt')
Copy-Item -LiteralPath (Join-Path $HdcDir 'NOTICE.txt') -Destination (Join-Path $noticeTarget 'OpenHarmony-SDK-NOTICE.txt')
foreach ($license in $qtLicenses) {
    Copy-Item -LiteralPath (Join-Path $projectRoot "docs/third-party/qt/$license") -Destination $noticeTarget
}
Copy-Item -LiteralPath (Join-Path $projectRoot '发布版使用说明.txt') -Destination (Join-Path $bundle '使用说明.txt')
Copy-Item -LiteralPath (Join-Path $projectRoot '更新说明.md') -Destination (Join-Path $bundle '更新说明.md')
Copy-Item -LiteralPath (Join-Path $projectRoot 'README.md') -Destination (Join-Path $bundle 'README.md')
New-Item -ItemType Directory -Path (Join-Path $bundle 'docs') -Force | Out-Null
foreach ($doc in $docFiles) {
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
本包使用 PyInstaller、Python、Pillow、NumPy、Qt 与 Qt for Python（PySide6 / Shiboken）。
本包以 LGPL-3.0 分发动态链接的 Qt / PySide6 / Shiboken 运行库，许可文本见本目录。可替换 _internal 中 ABI 兼容的 Qt 库并进行调试。
对应 Qt 6.9.1 源码：https://download.qt.io/archive/qt/6.9/6.9.1/submodules/
对应 Qt for Python 源码（含 Shiboken）：https://code.qt.io/cgit/pyside/pyside-setup.git/tag/?h=v6.9.1
Python 与其他库的许可证见程序的 _internal 文件夹和各发行包中的许可文件。
使用和分发第三方组件时，应遵循对应组件的许可条款。
'@ | Set-Content -LiteralPath (Join-Path $noticeTarget '组件来源.txt') -Encoding utf8
$testReport = Join-Path $buildRoot 'component-check.json'
$appExe = Join-Path $bundle 'StarFriendAssistant.exe'
$selfTestArgument = if ($SkipUiTest) { '--self-test-components' } else { '--self-test' }
$testProcess = Start-Process -FilePath $appExe -ArgumentList @($selfTestArgument, ('"' + $testReport + '"')) -WindowStyle Hidden -Wait -PassThru
if (-not (Test-Path -LiteralPath $testReport)) { throw '打包程序未生成组件自检报告' }
$testResult = Get-Content -LiteralPath $testReport -Raw -Encoding utf8 | ConvertFrom-Json
$desktopCheckPassed = if ($SkipUiTest) {
    $testResult.desktop_views_skipped -eq $true
} else {
    ($testResult.desktop_views -join ',') -eq 'classic,modern' -and
    ($testResult.recognition_monitor_views -join ',') -eq 'classic,modern'
}
if ($testProcess.ExitCode -ne 0 -or -not $testResult.success -or
    -not $desktopCheckPassed -or $testResult.phone_capture_helper -ne $phoneHelper) {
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
foreach ($file in $maintenanceFiles) {
    Copy-Item -LiteralPath (Join-Path $projectRoot "windows/$file") -Destination $bundle
}
$manifest = @{
    product = 'StarFriendAssistant'
    schema = 1
    files = @(Get-ChildItem -LiteralPath $bundle -File -Recurse -Force | Sort-Object FullName | ForEach-Object {
        @{
            path = $_.FullName.Substring($bundle.Length + 1).Replace('\', '/')
            sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash
        }
    })
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $bundle 'release-files.json') -Encoding utf8
$assetRoot = Join-Path $projectRoot 'assets'
$requiredFiles = @(
    'StarFriendAssistant.exe', 'README.md', '使用说明.txt', '更新说明.md', '诊断组件.cmd',
    $phoneHelper,
    'tools/tesseract/tesseract.exe', 'linux_push_sender/宝塔部署命令.md',
    '使用说明和第三方组件/Tesseract-LICENSE.txt',
    '使用说明和第三方组件/OpenHarmony-SDK-NOTICE.txt',
    '使用说明和第三方组件/组件来源.txt'
)
$requiredFiles += $maintenanceFiles + $wolPublicFiles + $supporterFiles + @('release-files.json')
$requiredFiles += $qtLicenses | ForEach-Object { "使用说明和第三方组件/$_" }
$requiredFiles += $qtRuntimeFiles | ForEach-Object { "_internal/PySide6/$_" }
$requiredFiles += $hdcFiles | ForEach-Object { "tools/hdc/$_" }
$requiredFiles += $ocrLanguages | ForEach-Object { "tools/tesseract/tessdata/$_" }
$requiredFiles += $docFiles | ForEach-Object { "docs/$_" }
$requiredFiles += Get-ChildItem -LiteralPath $assetRoot -File -Recurse | ForEach-Object {
    'assets/' + $_.FullName.Substring($assetRoot.Length + 1).Replace('\', '/')
}
foreach ($file in $requiredFiles) {
    if (-not (Test-Path -LiteralPath (Join-Path $bundle $file) -PathType Leaf)) {
        throw "发布目录缺少文件：$file"
    }
}
$runtimeRoot = Join-Path $bundle '_internal'
if (-not (Get-ChildItem -LiteralPath $runtimeRoot -File -Filter 'python3*.dll')) {
    throw '发布目录缺少 Python 运行库'
}

$stagedZip = Join-Path $buildRoot 'release.zip'
Compress-Archive -LiteralPath $bundle -DestinationPath $stagedZip -CompressionLevel Optimal
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($stagedZip)
try {
    $entries = @{}
    foreach ($entry in $archive.Entries) {
        $name = $entry.FullName.Replace('\', '/')
        if ($name -like 'StarFriendAssistant/data/*') { throw "压缩包包含运行数据：$name" }
        $entries[$name] = $entry.Length
    }
    foreach ($file in Get-ChildItem -LiteralPath $bundle -File -Recurse -Force) {
        $relativePath = $file.FullName.Substring($bundle.Length + 1).Replace('\', '/')
        $name = "StarFriendAssistant/$relativePath"
        if (-not $entries.ContainsKey($name) -or $entries[$name] -ne $file.Length) {
            throw "压缩包缺少文件或文件大小不符：$name"
        }
    }
} finally {
    $archive.Dispose()
}
# The second component check runs from a fresh extraction of the exact ZIP.
$cleanRoot = Join-Path $buildRoot 'clean-zip-check'
New-Item -ItemType Directory -Path $cleanRoot -ErrorAction Stop | Out-Null
Expand-Archive -LiteralPath $stagedZip -DestinationPath $cleanRoot -ErrorAction Stop
$cleanBundle = Join-Path $cleanRoot 'StarFriendAssistant'
if (Test-Path -LiteralPath (Join-Path $cleanBundle 'data')) { throw '干净解包出现本地 data 目录' }
$cleanReport = Join-Path $buildRoot 'clean-zip-check.json'
$cleanApp = Join-Path $cleanBundle 'StarFriendAssistant.exe'
$cleanProcess = Start-Process -FilePath $cleanApp -WorkingDirectory $cleanBundle -ArgumentList @($selfTestArgument, ('"' + $cleanReport + '"')) -WindowStyle Hidden -Wait -PassThru
if ($cleanProcess.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $cleanReport)) { throw '干净解包组件自检失败' }
$cleanResult = Get-Content -LiteralPath $cleanReport -Raw -Encoding utf8 | ConvertFrom-Json
if (-not $cleanResult.success -or $cleanResult.phone_capture_helper -ne $phoneHelper) { throw '干净解包组件自检报告不完整' }
if (-not $SkipUiTest -and (($cleanResult.desktop_views -join ',') -ne 'classic,modern' -or
    ($cleanResult.recognition_monitor_views -join ',') -ne 'classic,modern')) { throw '干净解包界面自检失败' }
[IO.File]::Move($stagedZip, [IO.Path]::GetFullPath($zipPath))
Write-Output "CLEAN_ZIP_CHECK=OK"
Write-Output "RELEASE_STATUS=CANDIDATE_ONLY"
Write-Output "SELF_TEST=OK"
Write-Output "ARCHIVE_CHECK=OK"
Write-Output "BUNDLE=$bundle"
Write-Output "ZIP=$zipPath"
