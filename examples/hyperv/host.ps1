param([string]$Expiry)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = $PSScriptRoot
$boxes = Join-Path $root 'boxes'
$base = Join-Path $root 'base.vhdx'
$switchName = 'Default Switch'

function Save-Box($Box) {
    $json = $Box | ConvertTo-Json -Compress -Depth 5
    $path = Join-Path $folder 'box.json'
    $staged = Join-Path $folder 'box.tmp'
    [IO.File]::WriteAllText($staged, $json)
    if (Test-Path -LiteralPath $path) {
        [IO.File]::Replace($staged, $path, [NullString]::Value)
    } else {
        [IO.File]::Move($staged, $path)
    }
}

function Read-Box($Path) {
    $file = Join-Path $Path 'box.json'
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $stream = [IO.File]::Open($file, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
    $reader = [IO.StreamReader]::new($stream)
    try { $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
}

function Read-VM($Box) {
    if ($Box.vmId) {
        Get-VM -Id ([guid]$Box.vmId) -ErrorAction SilentlyContinue
    } else {
        $vm = Get-VM -Name $name -ErrorAction SilentlyContinue
        # A disconnected create may have created the VM before recording its ID.
        if ($vm -and $vm.Path -eq (Join-Path $folder $name)) { $vm }
    }
}

function Start-ExpiryPoll {
    $arguments = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + $PSCommandPath + '" -Expiry ' + $request.id
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $interval = New-TimeSpan -Minutes 1
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Add($interval) -RepetitionInterval $interval
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $name -User 'SYSTEM' -Action $action -Trigger $trigger `
        -Settings $settings -Force | Out-Null
}

function Set-Deadline($Box, [int]$Seconds) {
    $Box.deadline = [string]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() + $Seconds)
    Save-Box $Box
}

function Clear-Expiry {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
}

function Remove-Box($Box) {
    $vm = Read-VM $Box
    if ($vm) {
        if ($vm.State -ne 'Off') { Stop-VM -VM $vm -TurnOff -Force }
        Remove-VM -VM $vm -Force
        if (Get-VM -Id $vm.Id -ErrorAction SilentlyContinue) { throw 'VM deletion did not complete' }
    }
    Remove-Item -LiteralPath $folder -Recurse -Force
    Clear-Expiry
}

function Stop-Box($Box) {
    $vm = Read-VM $Box
    if ($vm -and $vm.State -ne 'Off') { Stop-VM -VM $vm -Force }
    $Box.deadline = $null
    Save-Box $Box
    Clear-Expiry
}

function Box-Info($Box, [switch]$WithAddress) {
    $vm = Read-VM $Box
    $Box | Add-Member -NotePropertyName state -NotePropertyValue ([string]$vm.State) -Force
    $Box | Add-Member -NotePropertyName address -NotePropertyValue $null -Force
    if ($WithAddress -and $vm -and $vm.State -eq 'Running') {
        $nic = Get-VMNetworkAdapter -VM $vm
        # The Default Switch reports DHCP leases as neighbors even without a guest KVP daemon.
        $neighbor = Get-NetNeighbor -AddressFamily IPv4 -InterfaceAlias "vEthernet ($switchName)" |
            Where-Object { ($_.LinkLayerAddress -replace '-', '') -eq $nic.MacAddress } |
            Select-Object -First 1
        $Box.address = $neighbor.IPAddress
    }
    $Box
}

if ($Expiry) {
    $request = [pscustomobject]@{ action = 'expire'; id = $Expiry }
} else {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
}

if ($request.action -eq 'list') {
    $result = @(if (Test-Path -LiteralPath $boxes) {
        Get-ChildItem -LiteralPath $boxes -Directory | Where-Object Name -Match '^[0-9a-f]{32}$' |
            ForEach-Object {
                $folder = $_.FullName
                try { $box = Read-Box $folder }
                catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { return }
                if ($box.location -eq $request.location -and $box.vmId) { Box-Info $box }
            }
    })
    ConvertTo-Json -InputObject $result -Depth 5 -Compress
    exit
}

if ($request.id -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid workspace ID' }
$name = "raft-hv-$($request.id)"
$folder = Join-Path $boxes $request.id
$lock = [Threading.Mutex]::new($false, "Global\$name")
try {
    $wait = if ($Expiry) { 120000 } else { 15000 }
    try { $locked = $lock.WaitOne($wait) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { throw 'Workspace is busy' }

    if ($request.action -eq 'prepare') {
        if (!(Test-Path -LiteralPath $base -PathType Leaf)) { throw "Missing template $base" }
        if (Get-VM -Name $name -ErrorAction SilentlyContinue) { throw 'VM name is already in use' }
        New-Item -ItemType Directory -Force -Path $boxes | Out-Null
        New-Item -ItemType Directory -ErrorAction Stop -Path $folder | Out-Null
        try {
            $box = [pscustomobject]@{
                id = $request.id; location = $request.location; vmId = $null
                hostKey = $request.hostKey; note = $request.note
                disposable = [bool]$request.disposable; ready = $false; deadline = $null
            }
            Start-ExpiryPoll
            Set-Deadline $box 600
        } catch {
            Remove-Item -LiteralPath $folder -Recurse -Force
            Clear-Expiry
            throw
        }
        exit
    }

    if (!(Test-Path -LiteralPath (Join-Path $folder 'box.json'))) {
        if ($request.action -eq 'expire') {
            # No VM can start before prepare publishes the box metadata.
            if (Test-Path -LiteralPath $folder) { Remove-Item -LiteralPath $folder -Recurse -Force }
            Clear-Expiry
            exit
        }
        if ($request.action -eq 'destroy') { exit }
        throw 'Workspace does not exist'
    }
    $box = Read-Box $folder
    if (!$Expiry -and $box.location -ne $request.location) { throw 'Workspace belongs to another location' }
    switch ($request.action) {
        'start' {
            $disk = New-VHD -Path (Join-Path $folder 'workspace.vhdx') -ParentPath $base -Differencing
            $vm = New-VM -Name $name -Generation 2 -MemoryStartupBytes ([int64]$request.memory) `
                -VHDPath $disk.Path -SwitchName $switchName -Path $folder
            $box.vmId = $vm.Id.ToString()
            Save-Box $box
            Set-VM -VM $vm -AutomaticCheckpointsEnabled $false -AutomaticStartAction Nothing `
                -AutomaticStopAction ShutDown
            Set-VMProcessor -VM $vm -Count ([int]$request.cpu)
            Set-VMFirmware -VM $vm -EnableSecureBoot On -SecureBootTemplate MicrosoftUEFICertificateAuthority `
                -FirstBootDevice (Get-VMHardDiskDrive -VM $vm)
            Add-VMDvdDrive -VM $vm -Path (Join-Path $folder 'seed.iso')
            Start-VM -VM $vm
        }
        'ready' {
            $vm = Read-VM $box
            Get-VMDvdDrive -VM $vm | Remove-VMDvdDrive
            Remove-Item -LiteralPath (Join-Path $folder 'seed.iso')
            $box.ready = $true
            Set-Deadline $box $request.ttl
        }
        'info' { Box-Info $box -WithAddress | ConvertTo-Json -Compress -Depth 5 }
        'destroy' { Remove-Box $box }
        'stop' { if ($box.disposable) { Remove-Box $box } else { Stop-Box $box } }
        'resume' {
            $vm = Read-VM $box
            if ($vm.State -ne 'Off') { throw 'Workspace must be stopped before resume' }
            Start-ExpiryPoll
            Set-Deadline $box $request.ttl
            Start-VM -VM $vm
        }
        'expire' {
            if (!$box.deadline -or [long]$box.deadline -gt [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()) { exit }
            if ($box.disposable -or !$box.ready) { Remove-Box $box } else { Stop-Box $box }
        }
        default { throw 'Unknown Hyper-V action' }
    }
} finally {
    if ($locked) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
