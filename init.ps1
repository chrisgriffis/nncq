# Renamed: the installer is install.ps1. This forwards every argument to it, so old notes and scripts keep working.
& (Join-Path $PSScriptRoot "install.ps1") @args
exit $LASTEXITCODE
