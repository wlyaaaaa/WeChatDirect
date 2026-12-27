#requires -Version 7.2
<#
Read only the requested conversation from the client's existing accessibility view.
Use computer MCP PowerShell. No input, focus changes, history scrolling or exports.
#>
param(
    [Parameter(Mandatory)][ValidatePattern('^[^\r\n]+$')][string]$Contact,
    [int]$WindowProcessId
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
& $python -B -c 'import sys; sys.path.insert(0,sys.argv[1]); import wechat_cli as w; w._check_personal_access()' $PSScriptRoot 2>$null
if ($LASTEXITCODE -ne 0) { throw 'personal_access_not_confirmed' }

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$element = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]::Descendants
$equal = [System.Windows.Automation.PropertyCondition]
$list = $equal::new($element::ControlTypeProperty, [System.Windows.Automation.ControlType]::List)
$item = $equal::new($element::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)
$title = $equal::new($element::NameProperty, $Contact)
$selection = [System.Windows.Automation.SelectionItemPattern]::Pattern

function Test-OpenConversation($window, $cell) {
    if (-not $cell.GetCurrentPattern($selection).Current.IsSelected) { return $false }
    if (($cell.Current.Name -split '\r?\n', 2)[0] -cne $Contact) { return $false }
    foreach ($heading in $window.FindAll($scope, $title)) {
        if ($heading.Current.ClassName -eq 'mmui::XHBoxView') { return $true }
    }
    return $false
}

function Find-AssistantHistoryMatch($rows, $accounts) {
    # Compare a contiguous run with each account's own filehelper history. The
    # live view may have received more rows since that history was saved.
    $stamp = $null
    $visible = @(foreach ($row in $rows) {
        if ($row.kind -eq 'separator') {
            $stamp = if ($row.text -match '^(?:\d{4}年)?(\d{1,2})月(\d{1,2})日\s+(\d{1,2}):(\d{2})$') {
                '{0:00}-{1:00}T{2:00}:{3}' -f [int]$Matches[1], [int]$Matches[2], [int]$Matches[3], $Matches[4]
            }
            continue
        }
        $kind = if ($row.kind -eq 'text') { 'text' } elseif ($row.text -in '图片','[图片]') { 'image' }
        @{ kind = $kind; text = $row.text; time = $stamp }
        $stamp = $null
    })
    $identified = @(foreach ($account in $accounts) {
        if ($account.nativeId -cne 'filehelper' -or $account.gaps.Count) { return }
        $history = @($account.messages)
        for ($start = 0; $start -lt $history.Count; $start++) {
            $times = @{}
            $body = $false
            for ($i = 0; $i -lt $visible.Count -and $start + $i -lt $history.Count; $i++) {
                $expected = $history[$start + $i]
                $actual = $visible[$i]
                if ($actual.kind -ne $expected.type) { break }
                if ($actual.kind -eq 'text') {
                    if ($actual.text -cne $expected.content) { break }
                    if ($actual.text.Length -ge 12) { $body = $true }
                }
                if ($actual.time) {
                    $local = [DateTimeOffset]::FromUnixTimeSeconds($expected.createTime).ToOffset([TimeSpan]::FromHours(8))
                    if ($actual.time -cne $local.ToString('MM-ddTHH:mm')) { break }
                    $times[$actual.time] = $true
                }
            }
            if (($i -eq $visible.Count -or $start + $i -eq $history.Count) -and
                ($times.Count -ge 3 -or ($body -and $times.Count -ge 2))) {
                [ordered]@{account=$account.account; matched=$i; distinctTimes=$times.Count; textMatched=$body}
                break
            }
        }
    })
    if ($identified.Count -eq 1) { $identified[0] }
}

$windows = @(foreach ($process in Get-Process -Name Weixin -ErrorAction SilentlyContinue) {
    if ($WindowProcessId -and $process.Id -ne $WindowProcessId) { continue }
    if (-not $process.MainWindowHandle -or $process.MainWindowTitle -ne '微信') { continue }
    $result = [ordered]@{ windowProcessId = $process.Id; scope = 'not_visible' }
    try {
        $window = $element::FromHandle($process.MainWindowHandle)
        $lists = $window.FindAll($scope, $list)
        $sessions = @($lists | Where-Object { $_.Current.Name -eq '会话' })
        $messages = @($lists | Where-Object { $_.Current.Name -eq '消息' })
        $matchesByName = @(foreach ($view in $sessions) {
            foreach ($cell in $view.FindAll($scope, $item)) {
                $parts = $cell.Current.Name -split '\r?\n', 2
                if ($parts[0] -ceq $Contact) { @{ cell = $cell; preview = $parts[1] } }
            }
        })
        if ($matchesByName.Count -gt 1) { $result.scope = 'ambiguous' }
        elseif ($matchesByName.Count -eq 1) {
            $target = $matchesByName[0]
            if ($target.preview) {
                $result.preview = $target.preview.Trim()
                $result.scope = 'preview_only'
            }
            if ($messages.Count -eq 1 -and (Test-OpenConversation $window $target.cell)) {
                $rows = @(foreach ($row in $messages[0].FindAll($scope, $item)) {
                    $info = $row.Current
                    $kind = switch ($info.ClassName) {
                        'mmui::ChatTextItemView' { 'text' }
                        'mmui::ChatItemView' { 'separator' }
                        default { 'label' }
                    }
                    @{ kind = $kind; text = $info.Name }
                })
                if ($rows.Count -and (Test-OpenConversation $window $target.cell)) {
                    $result.scope = 'loaded_rows'
                    $result.rows = $rows
                }
            }
        }
    } catch [System.Windows.Automation.ElementNotAvailableException] {
        $result.scope = 'view_changed'
    }
    $result
})
if ($Contact -ceq '文件传输助手' -and 'loaded_rows' -in $windows.scope) {
    $history = & (Join-Path $PSScriptRoot '.venv/Scripts/wechat-direct.exe') history --account both --contact filehelper --return-limit 80 |
        ConvertFrom-Json
    if ($history.status -eq 'locked') { throw 'personal_access_not_confirmed' }
    if ($history.accounts.Count -eq 2) {
        foreach ($entry in $windows) {
            if ($entry.scope -ne 'loaded_rows') { continue }
            $entry.historyMatch = Find-AssistantHistoryMatch $entry.rows $history.accounts
        }
    }
}
[ordered]@{ coverage = 'partial'; windows = $windows } | ConvertTo-Json -Depth 5 -Compress
