<#
.SYNOPSIS
    install.ps1 — 在本机（Windows）安装 / 更新 / 卸载 auto-route 服务（需要管理员）。

.DESCRIPTION
    Windows 版的 install.sh，用 WinSW 把 unitao_auto_routes.py 注册为 Windows 服务 unitao-auto-routes。

    步骤:
      1. 找到 Python 3.9+（-Python > 已有安装用的 > py 启动器 > PATH 中的 python > Program Files 下的）；
         都没有时用 winget 为所有用户安装 python.json 中的 wingetId
      2. 安装 unitao_auto_routes.py 到 -InstallDir 并检查语法；收紧目录权限（只有管理员和 SYSTEM 可写）
      3. 安装 routes.json：指定 -Routes 时先校验再覆盖；否则保留已有的，没有则写入空列表
      4. 用 --once --dry-run 校验配置，打印将要做的改动
      5. 准备 WinSW（版本、下载链接、SHA256 见 winsw.json；安装目录里已有且 SHA256 一致就沿用），
         生成 WinSW 配置，注册（首次）并 (re)start 服务

    安装目录应专门用于 auto-route：脚本以 LocalSystem 身份运行，安装时会去掉目录继承的权限，
    只给 Administrators / SYSTEM 完全控制、Users 读取和执行。

    升级 WinSW：修改 winsw.json 中的 version / url / sha256，重新运行本脚本。

    第一次运行通常要绕过执行策略（Windows 客户端默认不允许运行脚本）:
      powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDir C:\unitao\auto-route -Routes .\my-routes.json

.PARAMETER InstallDir
    安装目录（带盘符的绝对路径）。脚本、routes.json、WinSW 及其配置和日志都放在这里。
    首次安装必填；已安装过时可省略，沿用已注册服务所在的目录。

.PARAMETER Routes
    要安装的路由文件（不指定则保留已有的 routes.json）。

.PARAMETER Interval
    兜底检查间隔秒数（不指定则沿用已有安装的值，首次安装为模板中的 300）。

.PARAMETER Python
    python.exe 路径（不指定则沿用已有安装用的，首次安装自动查找；找不到时用 winget 安装 python.json 中的版本）。

.PARAMETER WinSW
    本地的 WinSW-x64.exe（离线安装用，不指定则按 winsw.json 下载）。同样校验 winsw.json 中的 SHA256。

.PARAMETER Uninstall
    停止并删除服务、脚本和 WinSW（保留 routes.json 和日志）。

.EXAMPLE
    .\install.ps1 -InstallDir C:\unitao\auto-route -Routes .\my-routes.json

.EXAMPLE
    .\install.ps1 -Routes .\my-routes.json      # 已安装过：沿用原目录更新

.EXAMPLE
    .\install.ps1 -Uninstall                    # 已安装过：卸载原目录中的安装
#>
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string]$Routes,
    [int]$Interval,
    [string]$Python,
    [string]$WinSW,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # PowerShell 5.1 的进度条会让 Invoke-WebRequest 慢很多

$SrcDir      = $PSScriptRoot
$ScriptName  = 'unitao_auto_routes.py'
$ServiceName = 'unitao-auto-routes'
$XmlTemplate = Join-Path $SrcDir "example\$ServiceName.xml"
$WinSWInfo   = Join-Path $SrcDir 'winsw.json'
$PythonInfo  = Join-Path $SrcDir 'python.json'
$Utf8NoBom   = New-Object System.Text.UTF8Encoding $false

function Die([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

# 运行外部程序，返回退出码。临时放宽 ErrorActionPreference：
# PowerShell 5.1 在 Stop 模式下会把外部程序写 stderr 当成终止错误。
function Invoke-Native([string]$Exe, [string[]]$ArgList, [switch]$Quiet) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($Quiet) { & $Exe @ArgList *> $null } else { & $Exe @ArgList 2>&1 | Out-Host }
        return $LASTEXITCODE
    } catch {
        return -1
    } finally {
        $ErrorActionPreference = $old
    }
}

# 已注册服务的安装目录：WinSW exe 所在目录（没注册则为 $null）
function Get-InstalledDir {
    $svc = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    if (-not $svc -or -not $svc.PathName) { return $null }
    $path = $svc.PathName.Trim()
    if ($path.StartsWith('"')) {
        $path = $path.Substring(1, $path.IndexOf('"', 1) - 1)
    } elseif ($path -match '^(.+?\.exe)') {
        $path = $Matches[1]
    }
    return (Split-Path -Parent $path)
}

# 已有安装的 Python 路径和 --interval（从 WinSW 配置中读取）
function Get-InstalledConfig([string]$Dir) {
    $cfg = @{ Python = $null; Interval = 0 }
    $xmlPath = Join-Path $Dir "$ServiceName.xml"
    if (-not (Test-Path -LiteralPath $xmlPath)) { return $cfg }
    try {
        [xml]$xml = Get-Content -LiteralPath $xmlPath -Raw -Encoding UTF8
    } catch {
        Write-Warning "读取 $xmlPath 失败，忽略已有配置: $($_.Exception.Message)"
        return $cfg
    }
    $cfg.Python = $xml.service.executable
    if ("$($xml.service.arguments)" -match '--interval (\d+)') { $cfg.Interval = [int]$Matches[1] }
    return $cfg
}

# 返回可用 Python 3.9+ 的 sys.executable，不可用（包括 Microsoft Store 占位程序）返回 $null
function Test-Python([string]$Exe) {
    if (-not $Exe) { return $null }
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $Exe -c 'import sys; print(sys.executable) if sys.version_info >= (3, 9) else sys.exit(3)' 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        return ("$($out | Select-Object -Last 1)").Trim()
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $old
    }
}

function Resolve-Python([string]$Explicit, [string]$Previous) {
    if ($Explicit) {
        $p = Test-Python $Explicit
        if (-not $p) { Die "-Python 不是可用的 Python 3.9+: $Explicit" }
        return $p
    }
    if ($Previous) {
        $p = Test-Python $Previous
        if ($p) { return $p }
        Write-Warning "已有安装使用的 Python 不可用了: $Previous，重新查找"
    }
    $p = Find-Python
    if ($p) { return $p }
    return (Install-Python)
}

# 在本机查找 Python 3.9+，找不到返回 $null
function Find-Python {
    if (Get-Command py -CommandType Application -ErrorAction SilentlyContinue) {
        $p = Test-Python 'py'
        if ($p) { return $p }
    }
    foreach ($c in @(Get-Command python, python3 -All -CommandType Application -ErrorAction SilentlyContinue)) {
        if ($c.Source -like '*\WindowsApps\*') { continue }   # Microsoft Store 占位程序，SYSTEM 也运行不了
        $p = Test-Python $c.Source
        if ($p) { return $p }
    }
    # 为所有用户安装但没加进 PATH 的（C:\Program Files\Python313 等），新版本优先
    $dirs = @(Get-ChildItem -Path "$env:ProgramFiles\Python3*" -Directory -ErrorAction SilentlyContinue |
        Sort-Object { [int]($_.Name -replace '\D', '') } -Descending)
    foreach ($d in $dirs) {
        $p = Test-Python (Join-Path $d.FullName 'python.exe')
        if ($p) { return $p }
    }
    return $null
}

# 用 winget 为所有用户安装 python.json 中的 Python，返回安装后的 python.exe
function Install-Python {
    $manual = '请安装 Python 3.9+（建议选“为所有用户安装”）后重试，或用 -Python 指定 python.exe'
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Die "找不到 Python 3.9+，也没有 winget 可以自动安装。$manual"
    }
    $info = Get-Content -LiteralPath $PythonInfo -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $info.wingetId) { Die "$PythonInfo 缺少 wingetId" }
    Write-Host "  没有找到 Python 3.9+，用 winget 为所有用户安装 $($info.wingetId) ..."
    $rc = Invoke-Native 'winget' @('install', '--exact', '--id', $info.wingetId, '--scope', 'machine',
        '--silent', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
    # 安装程序改的 PATH 只对新进程生效，重新读一遍；winget 的退出码不可靠（已安装等情况也非 0），以能否找到为准
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
        [Environment]::GetEnvironmentVariable('Path', 'User')
    $p = Find-Python
    if (-not $p) { Die "winget 安装 $($info.wingetId) 后仍找不到 Python（winget 退出码 $rc）。$manual" }
    Write-Host "  已安装"
    return $p
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

# 停止并删除已注册的服务（优先用 WinSW 自己卸载，exe 不在了就用 sc.exe）
function Remove-Service([string]$Dir) {
    $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if (-not $svc) { return }
    if ($svc.Status -ne 'Stopped') { Stop-Service -Name $ServiceName -Force }
    $exe = Join-Path $Dir "$ServiceName.exe"
    if (Test-Path -LiteralPath $exe) {
        $rc = Invoke-Native $exe @('uninstall')
    } else {
        $rc = Invoke-Native 'sc.exe' @('delete', $ServiceName)
    }
    if ($rc -ne 0) { Die "删除服务 $ServiceName 失败 (退出码 $rc)" }
}

# ── 参数 ───────────────────────────────────────────────────────────────

$installedDir = Get-InstalledDir
if (-not $InstallDir) {
    if (-not $installedDir) {
        Die '未指定 -InstallDir，本机也没有已安装的 auto-route（首次安装必须指定）。用法见 Get-Help .\install.ps1 -Detailed'
    }
    $InstallDir = $installedDir
    Write-Host "未指定 -InstallDir，沿用已有安装目录: $InstallDir"
}
# 路径会写进 WinSW 配置的命令行：不允许引号；WinSW 会展开 %VAR%，也不允许 %
if ($InstallDir -notmatch '^[A-Za-z]:\\' -or $InstallDir -match '["%]') {
    Die "-InstallDir 必须是带盘符的绝对路径（如 C:\unitao\auto-route），不能包含 `" 和 %: $InstallDir"
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
if ($InstallDir.Length -le 2) { Die "-InstallDir 不能是盘符根目录: $InstallDir" }
$RoutesPath = Join-Path $InstallDir 'routes.json'
$ScriptPath = Join-Path $InstallDir $ScriptName
$ExePath    = Join-Path $InstallDir "$ServiceName.exe"
$XmlPath    = Join-Path $InstallDir "$ServiceName.xml"
$OutLog     = Join-Path $InstallDir "$ServiceName.out.log"

# ── 卸载 ───────────────────────────────────────────────────────────────

if ($Uninstall) {
    Write-Host "=== 卸载 auto-route ($InstallDir) ==="
    if ($installedDir -and $installedDir -ne $InstallDir) {
        Die "已注册的服务装在 $installedDir，不是 $InstallDir；请用 -InstallDir $installedDir"
    }
    Remove-Service $InstallDir
    foreach ($f in @($ScriptPath, $ExePath, $XmlPath, "$ExePath.new")) {
        if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force }
    }
    $cache = Join-Path $InstallDir '__pycache__'
    if (Test-Path -LiteralPath $cache) { Remove-Item -LiteralPath $cache -Recurse -Force }
    Write-Host '  服务、脚本和 WinSW 已删除。'
    if (Test-Path -LiteralPath $RoutesPath) { Write-Host "  保留了 $RoutesPath，不需要可手动删除。" }
    # 记录了 auto-route 加过的路由：重新安装后，从 routes.json 删掉的条目对应的路由仍能被清理
    $statePath = Join-Path $InstallDir 'routes.current.json'
    if (Test-Path -LiteralPath $statePath) { Write-Host "  保留了 $statePath（auto-route 加过的路由记录）。" }
    Write-Host "  日志（$ServiceName.*.log）保留在 $InstallDir。"
    Write-Host '  注意：已添加的路由不会被删除。'
    exit 0
}

# ── 安装 ───────────────────────────────────────────────────────────────

foreach ($f in @((Join-Path $SrcDir $ScriptName), $XmlTemplate, $WinSWInfo)) {
    if (-not (Test-Path -LiteralPath $f)) { Die "找不到 $f" }
}
if ($PSBoundParameters.ContainsKey('Interval') -and $Interval -lt 1) { Die "-Interval 必须是正整数: $Interval" }
if ($Routes -and -not (Test-Path -LiteralPath $Routes -PathType Leaf)) { Die "路由文件不存在: $Routes" }
if ($WinSW -and -not (Test-Path -LiteralPath $WinSW -PathType Leaf)) { Die "WinSW 文件不存在: $WinSW" }

# 重新生成配置时沿用原来的值（必须在覆盖配置前读取）
$previous = @{ Python = $null; Interval = 0 }
if ($installedDir) { $previous = Get-InstalledConfig $installedDir }
if (-not $PSBoundParameters.ContainsKey('Interval') -and $previous.Interval -gt 0) {
    $Interval = $previous.Interval
    Write-Host "未指定 -Interval，沿用已有安装的值: ${Interval}s"
}

Write-Host '=== 安装 auto-route ==='

Write-Host '[1/5] 查找 Python ...'
$py = Resolve-Python $Python $previous.Python
Write-Host "  $py"
if ($py -like "$env:SystemDrive\Users\*") {
    Write-Warning "Python 装在用户目录下，该用户能修改它，相当于能以 SYSTEM 身份运行代码。建议改用为所有用户安装的 Python。"
}

Write-Host "[2/5] 安装脚本到 $InstallDir ..."
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
$sameDir = (Resolve-Path -LiteralPath $SrcDir).Path.TrimEnd('\') -eq $InstallDir
if ($sameDir) {
    Write-Host '  安装目录就是源码目录，不拷贝脚本，也不修改目录权限'
    Write-Warning '服务以 SYSTEM 身份运行此目录中的脚本，请确认普通用户不能修改它。'
} else {
    Copy-Item -LiteralPath (Join-Path $SrcDir $ScriptName) -Destination $ScriptPath -Force
    # 去掉继承的权限（C:\ 下新建的目录默认允许 Authenticated Users 修改），用 SID 避免中文系统的组名问题
    $rc = Invoke-Native 'icacls.exe' @($InstallDir, '/inheritance:r', '/grant:r',
        '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-545:(OI)(CI)RX') -Quiet
    if ($rc -ne 0) { Die "设置 $InstallDir 的权限失败 (icacls 退出码 $rc)" }
}
if ((Invoke-Native $py @('-m', 'py_compile', $ScriptPath)) -ne 0) { Die "$ScriptName 语法错误" }
$cache = Join-Path $InstallDir '__pycache__'
if (Test-Path -LiteralPath $cache) { Remove-Item -LiteralPath $cache -Recurse -Force }
Write-Host "  $ScriptName OK"

Write-Host '[3/5] 安装路由文件 ...'
if ($Routes) {
    # 先校验再覆盖，坏文件不会替换掉正在用的配置
    if ((Invoke-Native $py @($ScriptPath, '--path', $Routes, '--once', '--dry-run') -Quiet) -ne 0) {
        Die "路由文件校验失败: $Routes（运行 $py $ScriptPath --path $Routes --once --dry-run 查看原因）"
    }
    Copy-Item -LiteralPath $Routes -Destination $RoutesPath -Force
    Write-Host "  $Routes -> $RoutesPath"
} elseif (Test-Path -LiteralPath $RoutesPath) {
    Write-Host "  保留已有的 $RoutesPath"
} else {
    [IO.File]::WriteAllText($RoutesPath, "{`"routes`": []}`n", $Utf8NoBom)
    Write-Host "  写入空的 $RoutesPath（编辑后 Restart-Service $ServiceName 立即生效）"
}

Write-Host '[4/5] 校验配置（dry-run，以下为将要做的改动）...'
if ((Invoke-Native $py @($ScriptPath, '--path', $RoutesPath, '--once', '--dry-run')) -ne 0) {
    Die "配置校验失败: $RoutesPath"
}

Write-Host '[5/5] 安装并启动 Windows 服务 ...'
$info = Get-Content -LiteralPath $WinSWInfo -Raw -Encoding UTF8 | ConvertFrom-Json
$wantHash = "$($info.sha256)".ToLowerInvariant()
if (-not $info.url -or $wantHash -notmatch '^[0-9a-f]{64}$') { Die "$WinSWInfo 缺少 url 或 sha256 不合法" }
$newExe = $null
if ((Test-Path -LiteralPath $ExePath) -and (Get-Sha256 $ExePath) -eq $wantHash) {
    Write-Host "  沿用已安装的 WinSW $($info.version)"
} else {
    # 先下载到 .new，校验通过、服务停止后再替换，下载失败不影响正在运行的服务
    $newExe = "$ExePath.new"
    if ($WinSW) {
        Copy-Item -LiteralPath $WinSW -Destination $newExe -Force
        Write-Host "  使用本地 WinSW: $WinSW"
    } else {
        Write-Host "  下载 WinSW $($info.version): $($info.url)"
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        try {
            Invoke-WebRequest -Uri $info.url -OutFile $newExe -UseBasicParsing
        } catch {
            Die "下载 WinSW 失败: $($_.Exception.Message)（离线时可用 -WinSW 指定本地文件）"
        }
    }
    $gotHash = Get-Sha256 $newExe
    if ($gotHash -ne $wantHash) {
        Remove-Item -LiteralPath $newExe -Force
        Die "WinSW 的 SHA256 不符: 期望 $wantHash（winsw.json），实际 $gotHash"
    }
    Write-Host "  SHA256 校验通过"
}

$xml = Get-Content -LiteralPath $XmlTemplate -Raw -Encoding UTF8
$xml = $xml.Replace('{python}', [Security.SecurityElement]::Escape($py))
$xml = $xml.Replace('{auto-route-dir}', [Security.SecurityElement]::Escape($InstallDir))
if ($Interval -gt 0) { $xml = $xml -replace '--interval \d+', "--interval $Interval" }

# 已注册的服务在别的目录：先删掉旧注册（旧目录里的文件不删）
if ($installedDir -and $installedDir -ne $InstallDir) {
    Remove-Service $installedDir
    Write-Host "  已删除原来注册在 $installedDir 的服务"
    Write-Host "  注意：$installedDir 下的旧文件没有删除，确认不用后可手动清理"
}
$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service -Name $ServiceName -Force }
if ($newExe) { Move-Item -LiteralPath $newExe -Destination $ExePath -Force }
[IO.File]::WriteAllText($XmlPath, $xml, $Utf8NoBom)
# 从浏览器下载或 zip 解压的文件带“来自网络”标记（Mark of the Web），统一去掉
Get-ChildItem -LiteralPath $InstallDir -File | Unblock-File
if (-not $svc) {
    $rc = Invoke-Native $ExePath @('install')
    if ($rc -ne 0) { Die "注册服务失败 (退出码 $rc)" }
}
Start-Service -Name $ServiceName
Start-Sleep -Seconds 3
$svc = Get-Service -Name $ServiceName
if (Test-Path -LiteralPath $OutLog) {
    Write-Host '  最近日志:'
    Get-Content -LiteralPath $OutLog -Tail 5 -Encoding UTF8 | ForEach-Object { Write-Host "    $_" }
}
if ($svc.Status -ne 'Running') { Die "$ServiceName 启动失败（状态 $($svc.Status)），日志见 $InstallDir\$ServiceName.*.log" }
Write-Host "  $ServiceName 运行中"

Write-Host ''
Write-Host '=== 安装完成 ==='
Write-Host "  查看日志: Get-Content $OutLog -Wait -Tail 20"
