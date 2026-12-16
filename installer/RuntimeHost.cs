// Shared by Setup (discovery only) and both launchers (validate before use).
// Never search the current project, WindowsApps aliases or network drives.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using Microsoft.Win32;

static class RuntimeHost
{
    public static bool Bundled
    {
        get { return string.Equals(Environment.GetEnvironmentVariable("PROJECT_HUB_RUNTIME"), "bundled", StringComparison.OrdinalIgnoreCase); }
    }

    static bool LocalPath(string dir)
    {
        try
        {
            return dir.Length >= 3 && dir[1] == ':' && (dir[2] == '\\' || dir[2] == '/') &&
                dir.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) < 0 &&
                new DriveInfo(dir.Substring(0, 1)).DriveType == DriveType.Fixed;
        }
        catch { return false; }
    }

    static string Registered(RegistryKey root, string key, string name)
    {
        try
        {
            using (RegistryKey reg = root.OpenSubKey(key))
                return reg == null ? null : reg.GetValue(name) as string;
        }
        catch { return null; }
    }

    static IEnumerable<string> Locations(string name)
    {
        foreach (string item in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'))
            yield return item.Trim().Trim('"');
        if (string.Equals(Environment.GetEnvironmentVariable("PROJECT_HUB_RUNTIME"), "path", StringComparison.OrdinalIgnoreCase))
            yield break;
        foreach (RegistryKey key in new [] { Registry.CurrentUser, Registry.LocalMachine })
        {
            if (name == "python")
            {
                foreach (string version in new [] { "3.14", "3.13", "3.12" })
                    yield return Registered(key, @"Software\Python\PythonCore\" + version + @"\InstallPath", "");
            }
            if (name == "git")
            {
                string git = Registered(key, @"Software\GitForWindows", "InstallPath");
                if (!string.IsNullOrEmpty(git)) yield return git + @"\cmd";
            }
            if (name == "node") yield return Registered(key, @"Software\Node.js", "InstallPath");
        }
    }

    static bool Compatible(string dir, string name)
    {
        if (name == "tsc")
        {
            string package = Path.Combine(dir, @"node_modules\typescript");
            FileInfo manifest = new FileInfo(Path.Combine(package, "package.json"));
            return File.Exists(Path.Combine(dir, "tsc.cmd")) && File.Exists(Path.Combine(package, @"lib\tsc.js")) &&
                manifest.Exists && manifest.Length < 262144 &&
                Regex.IsMatch(File.ReadAllText(manifest.FullName), @"""version""\s*:\s*""[5-9]\.");
        }
        string path = Path.Combine(dir, name + ".exe");
        if (!File.Exists(path)) return false;
        FileVersionInfo version = FileVersionInfo.GetVersionInfo(path);
        int major = version.FileMajorPart, minor = version.FileMinorPart;
        if (name == "python")
            return version.ProductName == "Python" && major == 3 && minor >= 12 && minor <= 14 &&
                File.Exists(Path.Combine(dir, "pythonw.exe")) &&
                File.Exists(Path.Combine(dir, "python3" + minor + ".dll")) &&
                File.Exists(Path.Combine(dir, @"Lib\encodings\__init__.py")) &&
                File.Exists(Path.Combine(dir, @"DLLs\_sqlite3.pyd"));
        if (name == "node") return version.ProductName == "Node.js" && major >= 20;
        if (version.ProductName != "Git" || !(major > 2 || (major == 2 && minor >= 50))) return false;
        // The guarded push always uses a POSIX pre-push hook.
        return File.Exists(Path.Combine(dir, @"..\usr\bin\sh.exe")) ||
               File.Exists(Path.Combine(dir, @"..\..\usr\bin\sh.exe"));
    }

    // This is a cache of successful checks, never of executable locations.
    // Re-resolve PATH/registry and check the file metadata on every launch.
    static string Stamp(string dir, string name)
    {
        var text = new StringBuilder(dir);
        string[] files = name == "python"
            ? new [] { "python.exe", "pythonw.exe", "python3" + FileVersionInfo.GetVersionInfo(Path.Combine(dir, "python.exe")).FileMinorPart + ".dll",
                       @"DLLs\_sqlite3.pyd", @"DLLs\_ssl.pyd", @"DLLs\_ctypes.pyd", @"Lib\encodings\__init__.py" }
            : new [] { name + ".exe" };
        foreach (string file in files)
        {
            FileInfo info = new FileInfo(Path.Combine(dir, file));
            text.Append('|').Append(info.Length).Append('|').Append(info.LastWriteTimeUtc.Ticks);
        }
        using (var hash = SHA256.Create())
            return Convert.ToBase64String(hash.ComputeHash(Encoding.UTF8.GetBytes(text.ToString())));
    }

    static bool Verified(string root, string dir, string name, string args)
    {
        string cache = Path.Combine(root, "app", ".checked-" + name);
        string stamp = Stamp(dir, name);
        try
        {
            FileInfo file = new FileInfo(cache);
            if (file.Exists && file.Length < 128 && file.LastWriteTimeUtc > DateTime.UtcNow.AddHours(-1)
                && File.ReadAllText(cache) == stamp) return true;
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        if (!Probe(root, Path.Combine(dir, name + ".exe"), args)) return false;
        try { File.WriteAllText(cache, stamp); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        return true;
    }

    // Only use read-only probes. Never replay the application after a failure.
    static bool Probe(string root, string path, string args)
    {
        try
        {
            ProcessStartInfo info = new ProcessStartInfo(path, args) {
                WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true
            };
            info.EnvironmentVariables.Remove("NODE_OPTIONS");
            using (Process proc = Process.Start(info))
            {
                proc.StandardInput.Close();
                if (proc.WaitForExit(3000)) return proc.ExitCode == 0;
                proc.Kill();
            }
        }
        catch { }
        return false;
    }

    public static string Find(string name, string root)
    {
        if (Bundled) return null;
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (string location in Locations(name))
        {
            if (string.IsNullOrEmpty(location) || !LocalPath(location)) continue;
            try
            {
                string dir = Path.GetFullPath(location).TrimEnd('\\');
                if (dir.Length <= 2 || !seen.Add(dir) || !Compatible(dir, name)) continue;
                if (root == null || name == "tsc") return dir;
                string args = name == "python"
                    ? "-I -S -B -c \"import sys,ssl,sqlite3,ctypes,http.server;assert sys.maxsize>2**32 and sys.platform=='win32'\""
                    : "--version";
                if (Verified(root, dir, name, args)) return dir;
            }
            catch { }
        }
        return null;
    }

    public static string Configure(ProcessStartInfo info, string root)
    {
        string runtime = Path.Combine(root, "runtime");
        string[] names = { "python", "git", "node", "tsc" };
        string[] paths = { runtime, Path.Combine(runtime, @"git\cmd"), Path.Combine(runtime, "node"),
                           Path.Combine(runtime, @"typescript\bin") };
        Parallel.For(0, names.Length, delegate(int i) {
            paths[i] = Find(names[i], root) ?? paths[i];
        });
        // Keep tools private to this process tree. Avoid WindowsApps stubs.
        string original = info.EnvironmentVariables["PATH"];
        // A local node.exe may be distributed without npm/npx.
        string npm = Path.Combine(runtime, "node");
        info.EnvironmentVariables["PATH"] = string.Join(";", paths) + ";" + (paths[2] == npm ? "" : npm + ";") + original;
        info.EnvironmentVariables["PROJECT_HUB_HOSTED"] = "1";
        if (info.EnvironmentVariables["NoDefaultCurrentDirectoryInExePath"] == null)
            info.EnvironmentVariables["NoDefaultCurrentDirectoryInExePath"] = "ProjectHub";
        return paths[0];
    }
}
