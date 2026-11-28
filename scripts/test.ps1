param([switch] $Local)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$savedEnvironment = @{}
Push-Location -LiteralPath $root
try {
    if ($Local) {
        $scratch = Join-Path $root '.runtime/tmp'
        foreach ($path in @($root, (Join-Path $root '.runtime'), $scratch)) {
            $item = Get-Item -Force -LiteralPath $path -ErrorAction SilentlyContinue
            if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Unexpected reparse point: $path"
            }
        }
        [void][IO.Directory]::CreateDirectory($scratch)
        foreach ($variable in 'MINUTES_TEST_TMP', 'TEMP', 'TMP', 'TMPDIR', 'PYTHONPATH') {
            $savedEnvironment[$variable] = [Environment]::GetEnvironmentVariable($variable)
        }
        $env:MINUTES_TEST_TMP = $scratch
        $env:TEMP = $scratch
        $env:TMP = $scratch
        $env:TMPDIR = $scratch
        $env:PYTHONPATH = Join-Path $root 'src'
        python -B -m unittest discover -s tests -v
        if ($LASTEXITCODE -ne 0) { throw 'Local tests failed' }
    } else {
        docker build --platform linux/amd64 --target test --tag dz07-minutes-test:local .
        if ($LASTEXITCODE -ne 0) { throw 'Docker test image build failed' }
        docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 768m --tmpfs '/scratch:rw,noexec,nosuid,nodev,size=1280m,mode=1777' dz07-minutes-test:local
        if ($LASTEXITCODE -ne 0) { throw 'Docker tests failed' }
    }
} finally {
    foreach ($variable in $savedEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($variable, $savedEnvironment[$variable])
    }
    Pop-Location
}
