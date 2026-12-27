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
[ordered]@{ coverage = 'partial'; windows = $windows } | ConvertTo-Json -Depth 5 -Compress
