param(
    [Parameter(Mandatory=$true)][string]$Destination,
    [ValidateSet("scan","import")][string]$Mode = "scan",
    [int]$Limit = 0
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$Destination = [IO.Path]::GetFullPath($Destination)
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
$shell = New-Object -ComObject Shell.Application
$phones = @($shell.NameSpace(17).Items() | Where-Object { $_.IsFolder -and $_.Name -match 'iPhone' })
if ($phones.Count -ne 1) { throw "Connect and unlock exactly one iPhone and trust this PC." }
$storage = @($phones[0].GetFolder.Items() | Where-Object { $_.IsFolder })
if (!$storage.Count) { throw "iPhone storage not visible. Unlock and trust the PC." }
$extensions = @(".jpg",".jpeg",".png",".heic",".heif",".webp",".gif",".bmp",".tif",".tiff",".dng",".mp4",".mov",".m4v",".avi",".3gp",".aae")
$rows = New-Object 'System.Collections.Generic.List[object]'
function Walk($folder, [string]$prefix) {
    foreach ($item in $folder.Items()) {
        $name = [string]$item.Name
        if (!$name -or $name -in @(".","..") -or $name.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0 -or $name.EndsWith(".") -or $name.EndsWith(" ")) {
            throw "Unsafe or unavailable device filename: $name"
        }
        $relative = if ($prefix) { Join-Path $prefix $name } else { $name }
        if ($item.IsFolder) {
            Walk $item.GetFolder $relative
        } elseif ([IO.Path]::GetExtension($name).ToLowerInvariant() -in $extensions) {
            $size = -1L
            try {
                $raw = $item.ExtendedProperty("System.Size")
                if ($null -ne $raw -and [string]$raw -ne "") { $size = [long]$raw }
                elseif ($item.Size -gt 0) { $size = [long]$item.Size }
            } catch {}
            $rows.Add([pscustomobject]@{relative=$relative; size=$size; item=$item})
            if ($rows.Count % 1000 -eq 0) { Write-Output "Scanned $($rows.Count) objects" | Out-Host }
        }
    }
}
foreach ($s in $storage) { Walk $s.GetFolder ([string]$s.Name) }
$rows | Select-Object relative,size | Export-Csv -LiteralPath (Join-Path $Destination "inventory.csv") -NoTypeInformation -Encoding UTF8
Write-Output "Inventory: $($rows.Count) files (includes edit sidecars and Live Photo components)."
if ($rows.Count -eq 0) { throw "No media exposed by iPhone." }
if ($Mode -eq "scan") { exit 0 }
$selected = if ($Limit -gt 0) { @($rows | Select-Object -First $Limit) } else { @($rows.ToArray()) }
$staging = Join-Path $Destination "staging"
New-Item -ItemType Directory -Force -Path $staging | Out-Null
$journal = Join-Path $Destination "usb_results.csv"
$count = 0
foreach ($row in $selected) {
    $count++
    $status = "ERROR"
    $hash = ""
    $target = ""
    $temp = ""
    try {
        if ($row.size -lt 1) { throw "Missing or zero device size; not verified." }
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
            Start-Sleep -Milliseconds 250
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
    if ($status -ne "SIZE_CHECKED") { throw "Stopped on copy error. No phone files deleted." }
}
