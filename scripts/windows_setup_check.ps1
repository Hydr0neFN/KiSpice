# KiSpice-Setup.exe on a Windows with KiCad: install, start in KiCad, update, repair, take over from the Plugin and Content Manager, remove.
# For a throw-away Windows (CI) only: it installs and removes KiSpice for the current user.
param([Parameter(Mandatory)][string]$Setup, [Parameter(Mandatory)][string]$Zip, [string]$Look = 'look')
$ErrorActionPreference = 'Stop'
if (-not $env:CI) { throw 'This script installs and removes KiSpice for the current user: run it in CI or a virtual machine.' }
$bad = 0
function Check($name, $ok, $seen = '') { if ($ok) { Write-Host "ok    $name  $seen" } else { $script:bad++; Write-Host "FAIL  $name  $seen" } }
function Entry { Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -eq 'KiSpice' } }
function Run($file) { (Start-Process $file '/S' -Wait -PassThru).ExitCode }
function Hash($f) { (Get-FileHash $f).Hash }
function Photo($name) {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing; New-Item -ItemType Directory -Force $Look | Out-Null
    $b = [Windows.Forms.Screen]::PrimaryScreen.Bounds; $i = New-Object Drawing.Bitmap $b.Width, $b.Height
    [Drawing.Graphics]::FromImage($i).CopyFromScreen(0, 0, 0, 0, $b.Size); $i.Save((Join-Path (Resolve-Path $Look) "$name.png"))
}
$id = 'com.github.hydr0nefn.kispice'; $cid = 'com_github_hydr0nefn_kispice'
$cli = (Get-ChildItem 'C:\Program Files\KiCad\*\bin\kicad-cli.exe' | Select-Object -Last 1).FullName
$v = ((& $cli version) -split '\.')[0..1] -join '.'
$docs = Join-Path ([Environment]::GetFolderPath('MyDocuments')) "KiCad\$v"; $conf = Join-Path $env:APPDATA "kicad\$v"
$dir = Join-Path $env:LOCALAPPDATA 'Programs\KiSpice'; $button = "$docs\plugins\$cid"; $venv = Join-Path $env:LOCALAPPDATA "KiCad\$v\python-environments\$id"
Write-Host "KiCad $v, $docs"

Write-Host '--- things of other people'
$other = @{ "$docs\plugins\hand\plugin.json" = '{"identifier": "com.example.hand"}'; "$docs\3rdparty\plugins\com_example_other\plugin.json" = '{"identifier": "com.example.other"}'
    "$docs\3rdparty\resources\com_example_other\icon.png" = 'x'; "$conf\installed_packages.json" = '{"packages": [{"package": {"identifier": "com.example.other", "name": "Other"}}]}' }
foreach ($f in $other.Keys) { New-Item -ItemType Directory -Force (Split-Path $f) | Out-Null; [IO.File]::WriteAllText($f, $other[$f]) }
$common = '{"api": {"enable_server": false, "interpreter_path": ""}, "appearance": {"canvas_scale": 1.50}, "do_not_show_again": {"data_collection_prompt": true, "update_check_prompt": true}, "meta": {"filename": "kicad_common.json", "version": 4}}'
[IO.File]::WriteAllText("$conf\kicad_common.json", $common)
& $cli version | Out-Null; $common = Get-Content "$conf\kicad_common.json" -Raw      # KiCad itself can write this file again
$hashes = @{}; foreach ($f in $other.Keys) { $hashes[$f] = Hash $f }
function Others($when) { $lost = @($other.Keys | Where-Object { -not (Test-Path $_) -or (Hash $_) -ne $hashes[$_] }); Check "$when, the things of other people are as before" ($lost.Count -eq 0) ($lost -join ' ') }

Write-Host '--- install'
Check 'Setup ends with 0' (($c = Run $Setup) -eq 0) "exit $c"
Check 'the button is in the folder of KiCad' (Test-Path "$button\plugin.json")
Check 'the KiCad API is on, the other settings stay' ((Get-Content "$conf\kicad_common.json" -Raw) -eq ($common -replace '("enable_server":\s*)false', '$1true')) ((Compare-Object ($common -split "\r?\n") (Get-Content "$conf\kicad_common.json") | ForEach-Object { $_.SideIndicator + $_.InputObject.Trim() }) -join ' | ')
Check 'Settings > Apps lists it once' (@(Entry).Count -eq 1) "$((Entry).DisplayVersion), $([int]((Entry).EstimatedSize / 1024)) MB"
Others 'After the installation'

Write-Host '--- KiCad finds it'
$board = (Get-ChildItem examples -Recurse -Filter sensor-board.kicad_pcb | Select-Object -First 1).FullName
$k = Start-Process (Join-Path (Split-Path $cli) 'pcbnew.exe') """$board""" -PassThru
$shell = New-Object -ComObject WScript.Shell
$t = Get-Date; while (-not (Test-Path "$venv\Lib\site-packages\kipy") -and ((Get-Date) - $t).TotalSeconds -lt 180) { Start-Sleep 3 }
for ($n = 0; $n -lt 7; $n++) { Start-Sleep 4; $shell.AppActivate($k.Id) | Out-Null; $shell.SendKeys('{ENTER}') }      # a message about OpenGL
Start-Sleep 25; $shell.AppActivate($k.Id) | Out-Null; $shell.SendKeys('% x'); Start-Sleep 3; Photo '01-kicad'
Check 'KiCad makes the Python environment of the button' (Test-Path "$venv\Lib\site-packages\kipy") "$([int]((Get-Date) - $t).TotalSeconds) s"
Add-Type -Namespace Win -Name Mouse -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y); [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, uint d, int e);'
[Win.Mouse]::SetCursorPos(1015, 50) | Out-Null; [Win.Mouse]::mouse_event(2, 0, 0, 0, 0); [Win.Mouse]::mouse_event(4, 0, 0, 0, 0); Start-Sleep 2; Photo '01b-toolbar'; $shell.SendKeys('{ESC}')
$b = Start-Process "$venv\Scripts\python.exe" """$button\open_kispice.py""" -WorkingDirectory $button -PassThru -WindowStyle Hidden; $b.WaitForExit(150000) | Out-Null      # what a click on the button starts
$log = Get-Content (Join-Path $env:LOCALAPPDATA 'kispice\cache\plugin.log') -Raw -ErrorAction SilentlyContinue
$url = [regex]::Match("$log", 'http://127\.0\.0\.1:\d+\S*').Value
Check 'the button opens KiSpice with the board of KiCad' ($url -and (Invoke-WebRequest $url -UseBasicParsing).StatusCode -eq 200) "$log".Trim()
Start-Sleep 8; Photo '01c-kispice'
$before = Hash "$button\plugin.json"
Check 'Setup does nothing while KiCad is open' ((($c = Run $Setup) -eq 4) -and ((Hash "$button\plugin.json") -eq $before)) "exit $c"
$k | Stop-Process -Force; Start-Sleep 3

Write-Host '--- update, repair, newer'
$init = "$button\kispice\__init__.py"; $good = [IO.File]::ReadAllText($init)
[IO.File]::WriteAllText($init, ($good -replace '__version__ = "[^"]+"', '__version__ = "0.3.0"'))
$cache = Join-Path $env:LOCALAPPDATA 'kispice\cache'; $temp = Join-Path ([IO.Path]::GetTempPath()) 'kispice-tmp-aaaaaaaa'
$old = "$button\kispice\gone_module.py", "$dir\app\kispice\gone_module.py", "$cache\ltspice-index.json", "$temp\data.bin"
foreach ($f in $old + "$cache\projects.json") { New-Item -ItemType Directory -Force (Split-Path $f) | Out-Null; [IO.File]::WriteAllText($f, '[]') }
(Get-Item $temp).LastWriteTime = (Get-Date).AddDays(-3)
Check 'an older version is updated' (((Run $Setup) -eq 0) -and ([IO.File]::ReadAllText($init) -eq $good))
$left = @(@($old) + $temp | Where-Object { Test-Path $_ }); Check 'nothing of the older version is left' ($left.Count -eq 0) ($left -join ' ')
Check 'the list of the projects stays' (Test-Path "$cache\projects.json")
Remove-Item -Recurse "$button\kispice\kicad"
Check 'a broken version is repaired' (((Run $Setup) -eq 0) -and (Test-Path "$button\kispice\kicad"))
[IO.File]::WriteAllText($init, ($good -replace '__version__ = "[^"]+"', '__version__ = "99.0.0"'))
Check 'a newer version stays' ((($c = Run $Setup) -eq 3) -and ([IO.File]::ReadAllText($init) -match '99.0.0')) "exit $c"
[IO.File]::WriteAllText($init, $good)

Write-Host '--- added after KiSpice, then remove as Windows does'
$late = "$docs\plugins\later\plugin.json"; New-Item -ItemType Directory -Force (Split-Path $late) | Out-Null; [IO.File]::WriteAllText($late, '{"identifier": "com.example.later"}'); $other[$late] = ''; $hashes[$late] = Hash $late
cmd /c "$((Entry).QuietUninstallString)"; $t = Get-Date; while (((Test-Path $dir) -or (Entry)) -and ((Get-Date) - $t).TotalSeconds -lt 90) { Start-Sleep 1 }
Check 'the button is gone' (-not (Test-Path $button))
Check 'the Python environment is gone' (-not (Test-Path $venv))
Check 'the program and the entry in Settings are gone' (-not ((Test-Path $dir) -or (Entry)))
Check 'no cache of KiSpice is left' (-not (Test-Path (Join-Path $env:LOCALAPPDATA 'kispice')))
Others 'After the removal'

Write-Host '--- a KiSpice from the Plugin and Content Manager'
$old = "$docs\3rdparty\plugins\$cid"; Expand-Archive $Zip "$env:RUNNER_TEMP\pcm"; Copy-Item -Recurse "$env:RUNNER_TEMP\pcm\plugins" $old
$list = "$conf\installed_packages.json"; [IO.File]::WriteAllText($list, '{"packages": [{"package": {"identifier": "com.example.other", "name": "Other"}}, {"package": {"identifier": "' + $id + '"}}]}')
Check 'Setup takes it over' (((Run $Setup) -eq 0) -and (Test-Path $button) -and -not (Test-Path $old))
$left = (Get-Content $list -Raw | ConvertFrom-Json).packages
Check 'the list of KiCad has the other package only' ((@($left).Count -eq 1) -and ($left[0].package.identifier -eq 'com.example.other'))
Check 'the other plugins are there' ((Test-Path $late) -and (Test-Path "$docs\3rdparty\plugins\com_example_other\plugin.json"))

Write-Host '--- remove from the page of KiSpice: the entry in Settings goes too'
$env:PYTHONPATH = $button; python -c "from kispice import remove; r = remove.execute(); print(r['failed'], r['change_failed'])"; $env:PYTHONPATH = ''
$t = Get-Date; while (((Test-Path $dir) -or (Entry)) -and ((Get-Date) - $t).TotalSeconds -lt 90) { Start-Sleep 1 }
Check 'all of it is gone' (-not ((Test-Path $dir) -or (Entry) -or (Test-Path $button)))

Write-Host '--- with windows'
$p = Start-Process $Setup -PassThru; Start-Sleep 4; Photo '02-setup'
$shell.AppActivate($p.Id) | Out-Null; $shell.SendKeys('{ENTER}'); $t = Get-Date; while (-not (Entry) -and ((Get-Date) - $t).TotalSeconds -lt 60) { Start-Sleep 1 }
Start-Sleep 3; Photo '03-finish'
Check 'two clicks install it' ([bool](Entry) -and (Test-Path $button))
$shell.AppActivate($p.Id) | Out-Null; $shell.SendKeys('{ENTER}'); Start-Sleep 2; Check 'the last click closes Setup' $p.HasExited; cmd /c "$((Entry).QuietUninstallString)"
Write-Host "$bad problem(s)"; exit [Math]::Min($bad, 1)
