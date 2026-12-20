& "$HOME/Documents/PowerShell/motd.ps1" -CheckUpdates
Import-Module Terminal-Icons

function hist { 
  $find = $args; 
  Write-Host "Finding in full history using {`$_ -like `"*$find*`"}"; 
  Get-Content (Get-PSReadlineOption).HistorySavePath | ? {$_ -like "*$find*"} | Get-Unique | more 
}


Import-Module PSReadLine
Set-PSReadLineOption -EditMode Windows
Set-PSReadLineKeyHandler -Key Tab -Function MenuComplete

Set-Alias -Name vim -Value nvim
Set-Alias -Name cat -Value bat
Set-Alias -Name ls -Value eza
Set-Alias -Name grep -Value rg
Set-Alias -Name find -Value fd
Set-Alias -Name btop -Value btop4win

oh-my-posh init pwsh --config "$HOME/Documents/PowerShell/p10k-lean-windows.omp.json" | Invoke-Expression
