param(
    [Parameter(Mandatory=$true)][string]$Destination,
    [ValidateSet("scan","import")][string]$Mode = "scan",
    [int]$Limit = 0,
    [int]$Batch = 32,
    [string]$Python = "",
    [string]$Android = "",
    [string]$Backup = "",
    [int]$CoordinatorPID = 0
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$Destination = [IO.Path]::GetFullPath($Destination)
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
Write-Output "Opening Windows portable device interface..."
$shell = New-Object -ComObject Shell.Application
Write-Output "Searching This PC for iPhone..."
$phones = @($shell.NameSpace(17).Items() | Where-Object { $_.IsFolder -and $_.Name -match 'iPhone' })
if ($phones.Count -ne 1) { throw "Connect and unlock exactly one iPhone and trust this PC." }
Write-Output "iPhone detected. Opening storage..."
$storage = @($phones[0].GetFolder.Items() | Where-Object { $_.IsFolder })
if (!$storage.Count) { throw "iPhone storage not visible. Unlock and trust the PC." }
$extensions = @(".jpg",".jpeg",".png",".heic",".heif",".webp",".gif",".bmp",".tif",".tiff",".dng",".mp4",".mov",".m4v",".avi",".3gp",".aae")
$rows = New-Object 'System.Collections.Generic.List[object]'
$script:inspected = 0
$script:folderCount = 0
$script:unknown = 0
$script:unresolved = 0
function ValidName([string]$name) {
    return (![string]::IsNullOrWhiteSpace($name) -and $name -notin @(".","..") -and $name.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -lt 0 -and !$name.EndsWith(".") -and !$name.EndsWith(" "))
}
function RecordUnresolved([string]$prefix,[string]$name,[string]$reason) {
    $script:unresolved++
    [pscustomobject]@{folder=$prefix;object_number=$script:inspected;name=$name;reason=$reason} |
        Export-Csv -LiteralPath (Join-Path $Destination "inventory_errors.csv") -Append -NoTypeInformation -Encoding UTF8
    Write-Output "WARNING: Unresolved item $script:inspected in $prefix : $reason"
}
$inventory = Join-Path $Destination "inventory.csv"
function Walk($folder, [string]$prefix) {
    $script:folderCount++
    Write-Output "Opening folder $script:folderCount : $prefix"
    $items = $folder.Items()
    Write-Output "Enumerating $prefix"
    foreach ($item in $items) {
        if (Test-Path -LiteralPath (Join-Path $Destination "stop.request")) { throw "Inventory stopped by user." }
        $script:inspected++
        if ($script:inspected % 25 -eq 0) {
            Write-Output "Inspected $script:inspected objects | Media: $($rows.Count) | Unknown: $script:unknown | Folder: $prefix"
        }
        $name = ""
        try { $name = [string]$item.Name } catch {}
        if (!(ValidName $name)) {
            Write-Output "Retrying unavailable filename in $prefix (object $script:inspected)"
            for ($attempt=1; $attempt -le 3; $attempt++) {
                Start-Sleep -Milliseconds 500
                try { $name = [string]$item.Name } catch {}
                if (ValidName $name) { break }
                try { $name = [string]$item.ExtendedProperty("System.FileName") } catch {}
                if (ValidName $name) { break }
            }
            if (!(ValidName $name)) {
                RecordUnresolved $prefix $name "Filename unavailable after retries"
                continue
            }
        }
        if ($item.IsFolder) {
            $relative = Join-Path $prefix $name
            Write-Output "Entering $relative"
            Walk $item.GetFolder $relative
        } else {
            if ([IO.Path]::GetExtension($name).ToLowerInvariant() -notin $extensions) {
                try {
                    $actual = [string]$item.ExtendedProperty("System.FileName")
                    if ($actual) { $name = $actual }
                } catch {}
            }
            if (!(ValidName $name)) {
                RecordUnresolved $prefix $name "Unsafe filename after property lookup"
                continue
            }
            if ([IO.Path]::GetExtension($name).ToLowerInvariant() -notin $extensions) {
                $script:unknown++
                if ($script:unknown -le 10) { Write-Output "Unsupported or unknown filename: $name" }
                continue
            }
            $relative = Join-Path $prefix $name
            $rows.Add([pscustomobject]@{relative=$relative; size=-1L; item=$item})
            if ($Mode -eq "import" -and $Limit -gt 0 -and $rows.Count -ge $Limit) { return }
        }
        if ($Mode -eq "import" -and $Limit -gt 0 -and $rows.Count -ge $Limit) { return }
    }
    Write-Output "Folder complete: $prefix | Media found: $($rows.Count)"
}
foreach ($s in $storage) {
    Write-Output "Opening storage: $($s.Name)"
    Walk $s.GetFolder ([string]$s.Name)
    if ($Mode -eq "import" -and $Limit -gt 0 -and $rows.Count -ge $Limit) { break }
}
$rows | Select-Object relative,size | Export-Csv -LiteralPath $inventory -NoTypeInformation -Encoding UTF8
Write-Output "Inventory: $($rows.Count) media files | Inspected: $script:inspected | Unknown: $script:unknown | Folders: $script:folderCount"
Write-Output "Inventory sizes are intentionally unknown until import. Includes edit sidecars and Live Photo components."
if ($rows.Count -eq 0) { throw "No media exposed by iPhone." }
Write-Output "Unresolved inventory objects: $script:unresolved"
if ($Mode -eq "scan") { if ($script:unresolved -gt 0 -or $script:unknown -gt 0) { exit 3 }; exit 0 }
$selected = @($rows.ToArray())
$staging = Join-Path $Destination "staging"
New-Item -ItemType Directory -Force -Path $staging | Out-Null
$journal = Join-Path $Destination "usb_results.csv"
$count = 0
$script:lastCompared = -1
$script:pendingAck = 0
function WaitComparison {
    if ($script:pendingAck -le 0) { return }
    $ack = Join-Path $Destination ("compare_ack_" + $script:pendingAck)
    $deadline = [DateTime]::UtcNow.AddMinutes(60)
    while (!(Test-Path -LiteralPath $ack)) {
        if (!(Get-Process -Id $CoordinatorPID -ErrorAction SilentlyContinue)) { throw "Comparison coordinator exited; staging retained." }
        if ([DateTime]::UtcNow -gt $deadline) { throw "Comparison acknowledgement timed out; staging retained." }
        Start-Sleep -Milliseconds 100
    }
    Remove-Item -LiteralPath $ack
    $script:pendingAck = 0
}
function CompareBatch {
    if ($script:lastCompared -eq $count -or $count -eq 0) { return }
    if ($CoordinatorPID -gt 0) {
        WaitComparison
        Write-Output "COMPARE_BATCH $count $($selected.Count)"
        $script:pendingAck = $count
    } elseif ($Python) {
        & $Python -u (Join-Path $PSScriptRoot "ios_compare.py") --session $Destination --android $Android --backup $Backup
        if ($LASTEXITCODE -ne 0) { throw "Comparison failed. Staging retained." }
    }
    $script:lastCompared = $count
}
foreach ($row in $selected) {
    if (Test-Path -LiteralPath (Join-Path $Destination "stop.request")) {
        Write-Output "Stop requested; reconciling completed copies."
        CompareBatch
        WaitComparison
        exit 2
    }
    $count++
    $itemTimer = [Diagnostics.Stopwatch]::StartNew()
    $status = "ERROR"
    $hash = ""
    $target = ""
    $temp = ""
    try {
        Write-Output "Reading size: $($row.relative)"
        try {
            $raw = $row.item.ExtendedProperty("System.Size")
            if ($null -ne $raw -and [string]$raw -ne "") { $row.size = [long]$raw }
            elseif ($row.item.Size -gt 0) { $row.size = [long]$row.item.Size }
        } catch {}
        if ($row.size -lt 1) { throw "Missing or zero device size; not verified." }
        Write-Output "Copying: $($row.relative) ($($row.size) bytes)"
        $target = [IO.Path]::GetFullPath((Join-Path $staging $row.relative))
        if (!$target.StartsWith($staging.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { throw "Unsafe destination" }
        $parent = Split-Path -Parent $target
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
        if (Test-Path -LiteralPath $target) { throw "Staged file already exists; reconcile before retry." }
        $temp = Join-Path $Destination ("pending_" + [guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $temp | Out-Null
        $shell.NameSpace($temp).CopyHere($row.item, 4 + 16 + 1024)
        $file = Join-Path $temp ([IO.Path]::GetFileName($target))
        $deadline = [DateTime]::UtcNow.AddMinutes(10)
        $complete = $false
        while ([DateTime]::UtcNow -lt $deadline) {
            if (Test-Path -LiteralPath $file -PathType Leaf) {
                try {
                    $handle = [IO.File]::Open($file, "Open", "Read", "None")
                    try { $complete = $handle.Length -eq $row.size } finally { $handle.Dispose() }
                    if ($complete) { break }
                } catch {}
            }
            Start-Sleep -Milliseconds 75
        }
        if (!$complete) { throw "Copy timed out or size mismatch. Partial staging retained." }
        $hash = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
        [IO.File]::Move($file,$target)
        Remove-Item -LiteralPath $temp
        $status = "SIZE_CHECKED"
    } catch { $status = "ERROR: " + $_.Exception.Message }
    [pscustomobject]@{relative=$row.relative;size=$row.size;path=$target;sha256=$hash;status=$status} |
        Export-Csv -LiteralPath $journal -Append -NoTypeInformation -Encoding UTF8
    Write-Output "$count/$($selected.Count) $status $($row.relative)"
    if ($count % $Batch -eq 0) { Write-Output "USB last item duration: $($itemTimer.ElapsedMilliseconds) ms" }
    if ($count % $Batch -eq 0 -or $status -ne "SIZE_CHECKED") { CompareBatch }
    if ($status -ne "SIZE_CHECKED") { WaitComparison; throw "Stopped on copy error. No phone files deleted." }
}

CompareBatch
WaitComparison
if ($script:unresolved -gt 0 -or $script:unknown -gt 0) {
    Write-Output "INCOMPLETE: $script:unresolved unresolved and $script:unknown unsupported inventory objects. No phone files deleted."
    exit 3
}
