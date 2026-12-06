param(
    [string]$Destination = (Join-Path (Split-Path (Split-Path $PSScriptRoot)) 'backups')
)

$ErrorActionPreference = 'Stop'
$remoteDirectory = '/root/backups/sanghaya'
$remoteCommand = 'cd /root/backups/sanghaya && for db in $(ls -1t db-*.sqlite3); do stamp=${db#db-}; stamp=${stamp%.sqlite3}; media=media-$stamp.tar.gz; if test -s "$media"; then sha256sum "$db" "$media"; exit; fi; done; exit 1'
$manifest = @(ssh.exe -o BatchMode=yes -o ConnectTimeout=12 Sanghaya $remoteCommand)
if ($LASTEXITCODE -ne 0 -or $manifest.Count -ne 2) {
    throw 'Could not find a complete database and media backup on Sanghaya.'
}

$files = @{}
$stamp = ''
foreach ($line in $manifest) {
    if ($line -notmatch '^([0-9a-f]{64})  ((?:db|media)-(\d{8}-\d{6})\.(?:sqlite3|tar\.gz))$') {
        throw 'Unexpected backup manifest.'
    }
    if ($stamp -and $stamp -ne $Matches[3]) {
        throw 'Database and media backups have different timestamps.'
    }
    $stamp = $Matches[3]
    $files[$Matches[2]] = $Matches[1]
}
if (-not ($files.ContainsKey("db-$stamp.sqlite3") -and $files.ContainsKey("media-$stamp.tar.gz"))) {
    throw 'Expected a database file and a matching media archive.'
}

$snapshot = Join-Path $Destination $stamp
New-Item -ItemType Directory -Path $Destination -Force | Out-Null
if (Test-Path -LiteralPath $snapshot) {
    foreach ($name in $files.Keys) {
        if ((Get-FileHash -LiteralPath (Join-Path $snapshot $name)).Hash -ne $files[$name]) {
            throw "Existing backup failed verification: $name"
        }
    }
    Write-Output "Backup already verified: $snapshot"
    return
}

$previous = Get-ChildItem -LiteralPath $Destination -Directory |
    Where-Object { $_.Name -match '^\d{8}-\d{6}$' } |
    Sort-Object Name -Descending |
    Select-Object -First 1
if ($previous) {
    $previousDatabase = Join-Path $previous.FullName "db-$($previous.Name).sqlite3"
    $previousMedia = Join-Path $previous.FullName "media-$($previous.Name).tar.gz"
    if ((Get-FileHash -LiteralPath $previousDatabase).Hash -eq $files["db-$stamp.sqlite3"] -and
        (Get-FileHash -LiteralPath $previousMedia).Hash -eq $files["media-$stamp.tar.gz"]) {
        Write-Output "Same content as verified backup: $($previous.FullName)"
        return
    }
}

$staging = Join-Path $Destination ('.incoming-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $staging | Out-Null
foreach ($name in $files.Keys) {
    $localFile = Join-Path $staging $name
    scp.exe -q -o BatchMode=yes -o ConnectTimeout=12 "Sanghaya:${remoteDirectory}/$name" $localFile
    if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $localFile).Hash -ne $files[$name]) {
        throw "Backup transfer or checksum failed: $name"
    }
}
Move-Item -LiteralPath $staging -Destination $snapshot
Write-Output "Backup verified: $snapshot"
