param(
    [switch]$CheckUpdates,
    [switch]$RefreshUpdates
)

# Load one small, locally compiled helper; no PowerShell cmdlets are needed on the warm path.
$cacheDir = "$env:LOCALAPPDATA\PowerShell\Motd"
$dllPath = "$cacheDir\Native-v2-net$([Environment]::Version.Major).dll"
$updateCache = "$cacheDir\updates.txt"

try {
    if (-not [IO.File]::Exists($dllPath)) {
        $nativeSource = @'
using System;
using System.IO;
using System.Text;
using System.Globalization;
using System.Runtime.InteropServices;
using Microsoft.Win32;

namespace WinMotd.V2 {
    public static class Native {
        private const string Reset = "\x1b[0m";
        private const string HostColor = "\x1b[38;5;207m";
        private const string LabelColor = "\x1b[38;5;122m";
        private const double GiB = 1073741824.0;

        [StructLayout(LayoutKind.Sequential)]
        private struct MemoryStatus {
            public uint Length, MemoryLoad;
            public ulong TotalPhys, AvailPhys, TotalPageFile, AvailPageFile;
            public ulong TotalVirtual, AvailVirtual, AvailExtendedVirtual;
        }

        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern ulong GetTickCount64();

        [DllImport("kernel32.dll", ExactSpelling = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GetDiskFreeSpaceExW(
            string directory, out ulong available, out ulong total, out ulong free);

        private static string Uptime() {
            ulong minutes = GetTickCount64() / 60000;
            ulong weeks = minutes / 10080;
            ulong days = (minutes / 1440) % 7;
            ulong hours = (minutes / 60) % 24;
            minutes %= 60;
            var text = new StringBuilder(24);
            if (weeks > 0) text.Append(weeks).Append("w ");
            if (days > 0) text.Append(days).Append("d ");
            if (hours > 0) text.Append(hours).Append("h ");
            if (minutes > 0) text.Append(minutes).Append("m ");
            return text.Length == 0 ? "0m" : text.ToString().TrimEnd();
        }

        private static string Memory() {
            var status = new MemoryStatus();
            status.Length = (uint)Marshal.SizeOf(typeof(MemoryStatus));
            if (!GlobalMemoryStatusEx(ref status)) return "n/a";
            return string.Format(CultureInfo.CurrentCulture, "{0:F1}/{1:F1} GiB",
                (status.TotalPhys - status.AvailPhys) / GiB, status.TotalPhys / GiB);
        }

        private static string Disk() {
            string drive = Environment.GetEnvironmentVariable("SystemDrive");
            if (string.IsNullOrEmpty(drive)) return "n/a";
            ulong available, total, free;
            if (!GetDiskFreeSpaceExW(drive + @"\", out available, out total, out free) || total == 0)
                return "n/a";
            // If disk quotas restrict total capacity, use the caller's available space.
            if (free > total) free = available;
            double used = Math.Max(0.0, 100.0 * (1.0 - (double)free / total));
            return Math.Round(used).ToString(CultureInfo.CurrentCulture) + "% full";
        }

        private static void WindowsVersion(out string caption, out string kernel) {
            var version = Environment.OSVersion.Version;
            int build = version.Build;
            caption = "Windows";
            string release = "";
            object ubr = null;

            try {
                using (var key = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion")) {
                    if (key != null) {
                        caption = Convert.ToString(key.GetValue("ProductName", "Windows"));
                        int registryBuild;
                        if (int.TryParse(Convert.ToString(key.GetValue("CurrentBuildNumber")), out registryBuild))
                            build = registryBuild;
                        release = Convert.ToString(key.GetValue("DisplayVersion", ""));
                        if (string.IsNullOrEmpty(release))
                            release = Convert.ToString(key.GetValue("ReleaseId", ""));
                        ubr = key.GetValue("UBR");
                    }
                }
            } catch {
                // Preserve the OS version fallback if the registry is unavailable.
            }

            if (caption.StartsWith("Microsoft ", StringComparison.OrdinalIgnoreCase))
                caption = caption.Substring(10);
            // Windows 11 can still expose "Windows 10" in ProductName.
            if (build >= 22000 && (caption.Equals("Windows 10", StringComparison.OrdinalIgnoreCase) ||
                caption.StartsWith("Windows 10 ", StringComparison.OrdinalIgnoreCase)))
                caption = "Windows 11" + caption.Substring(10);

            caption = (caption + " " + release).Trim();
            kernel = version.Major + "." + version.Minor + "." + build;
            if (ubr != null) kernel += "." + ubr;
        }

        private static string CachedUpdates(string path) {
            try {
                var file = new FileInfo(path);
                if (!file.Exists || file.LastWriteTimeUtc < DateTime.UtcNow.AddHours(-24))
                    return "";
                string[] fields = File.ReadAllText(path).Split('|');
                int count;
                if (fields.Length != 2 || !int.TryParse(fields[0], out count) || count <= 0)
                    return "";
                if (fields[1] == "2") return Environment.NewLine + "Updates: " + count + " (cached)";
                if (fields[1] == "3") return Environment.NewLine + "Updates: " + count + " (cached; partial)";
            } catch {
                // Cache read errors do not break the MOTD.
            }
            return "";
        }

        public static string Render(bool checkUpdates, string updateCache) {
            string caption, kernel;
            WindowsVersion(out caption, out kernel);
            string hostname = Environment.GetEnvironmentVariable("COMPUTERNAME") ?? Environment.MachineName;
            string line = HostColor + hostname + Reset + " | " + caption
                + " | " + LabelColor + "Kernel" + Reset + ": " + kernel
                + " | " + LabelColor + "Uptime" + Reset + ": " + Uptime()
                + " | " + LabelColor + "Memory" + Reset + ": " + Memory()
                + " | " + LabelColor + "Disk" + Reset + ": " + Disk();
            return checkUpdates ? line + CachedUpdates(updateCache) : line;
        }
    }
}
'@

        [void][IO.Directory]::CreateDirectory($cacheDir)
        $tempDll = "$cacheDir\$([Guid]::NewGuid().ToString('N')).dll"
        try {
            Add-Type -TypeDefinition $nativeSource -OutputAssembly $tempDll -ErrorAction Stop
            try {
                [IO.File]::Move($tempDll, $dllPath)
            } catch [IO.IOException] {
                if (-not [IO.File]::Exists($dllPath)) { throw }
            }
        } finally {
            if ([IO.File]::Exists($tempDll)) { [IO.File]::Delete($tempDll) }
        }
    }

    # Load directly, avoiding Add-Type on every new PowerShell process.
    $assembly = [Reflection.Assembly]::LoadFrom($dllPath)
    $render = $assembly.GetType('WinMotd.V2.Native', $true).GetMethod('Render')
    [Console]::WriteLine([string]$render.Invoke($null, [object[]]@(
        ([bool]$CheckUpdates -and -not $RefreshUpdates), $updateCache
    )))
} catch {
    Write-Warning "MOTD unavailable: $($_.Exception.Message)"
}

# Optional manual refresh. No Windows Update calls run during normal startup.
if ($RefreshUpdates) {
    try {
        $session = New-Object -ComObject Microsoft.Update.Session -ErrorAction Stop
        $searcher = $session.CreateUpdateSearcher()
        $searcher.Online = $false
        $searcher.CanAutomaticallyUpgradeService = $false
        $result = $searcher.Search('IsInstalled=0 and IsHidden=0')
        $resultCode = [int]$result.ResultCode
        if ($resultCode -notin 2, 3) { throw "Windows Update search returned result code $resultCode." }

        [void][IO.Directory]::CreateDirectory($cacheDir)
        $tempUpdates = "$cacheDir\$([Guid]::NewGuid().ToString('N')).tmp"
        try {
            [IO.File]::WriteAllText($tempUpdates, "$($result.Updates.Count)|$resultCode")
            [IO.File]::Move($tempUpdates, $updateCache, $true)
        } finally {
            if ([IO.File]::Exists($tempUpdates)) { [IO.File]::Delete($tempUpdates) }
        }
        $suffix = if ($resultCode -eq 3) { ' (partial result)' } else { '' }
        Write-Host "Updates: $($result.Updates.Count)$suffix"
    } catch {
        Write-Warning "Cached Windows Update information unavailable: $($_.Exception.Message)"
    }
}
