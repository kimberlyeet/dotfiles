param(
    [string]$Title = "Claude Code",
    [string]$Message = "Task completed"
)

$ErrorActionPreference = "Stop"

$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]

$AppId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

$Title = [System.Security.SecurityElement]::Escape($Title)
$Message = [System.Security.SecurityElement]::Escape($Message)

$Xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$Xml.LoadXml(@"
<toast>
    <visual>
        <binding template="ToastGeneric">
            <text>$Title</text>
            <text>$Message</text>
        </binding>
    </visual>
    <audio src="ms-winsoundevent:Notification.Default"/>
</toast>
"@)

$Toast = [Windows.UI.Notifications.ToastNotification]::new($Xml)

[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId).Show($Toast)
