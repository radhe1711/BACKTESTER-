# Installs Market Replay as a desktop app: Desktop + Start Menu shortcuts.
#   powershell -ExecutionPolicy Bypass -File install.ps1
# Nothing is copied -- the shortcuts point at app.py where it already lives.

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$icon = Join-Path $here 'marketreplay.ico'
if (-not (Test-Path $icon)) { & python (Join-Path $here 'icon.py') }

# Ask Python itself which interpreter has PySide6 -- a shortcut to one that
# does not would fail with no console to print to. pythonw.exe beside it, when
# the install has one, opens no console at all; otherwise app.py closes its own.
$py = Join-Path $env:WINDIR 'py.exe'
if (-not (Test-Path $py)) { $py = 'python' }
$target = & $py -c "import PySide6, sys; print(sys.executable)"
if (-not $target) {
    Write-Error "No Python with PySide6 found. Run: py -m pip install -r requirements.txt"
    exit 1
}
$pythonw = Join-Path (Split-Path -Parent $target) 'pythonw.exe'
if (Test-Path $pythonw) { $target = $pythonw }

$sh = New-Object -ComObject WScript.Shell
$dirs = @([Environment]::GetFolderPath('Desktop'),
          (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'))
foreach ($dir in $dirs) {
    $path = Join-Path $dir 'Market Replay.lnk'
    $lnk = $sh.CreateShortcut($path)
    $lnk.TargetPath = $target
    $lnk.Arguments = '"' + (Join-Path $here 'app.py') + '"'
    $lnk.WorkingDirectory = $here
    $lnk.IconLocation = $icon
    $lnk.WindowStyle = 7      # start minimised, so no console flashes past
    $lnk.Description = 'Market Replay - multi-market replay / backtesting terminal'
    $lnk.Save()
    Write-Host "installed $path  ->  $target"
}
