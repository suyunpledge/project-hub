// Project Hub installer / uninstaller. Built by installer/build.py with the C# compiler that ships
// with Windows (C# 5, .NET Framework 4.x) — no third-party installer tooling needed.
//
//   ProjectHub-Setup.exe                 graphical install
//   ProjectHub-Setup.exe /S [/D=<dir>]   silent install (CI / testing)
//   Uninstall.exe /uninstall [/S]        remove (copied into the install folder)
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Project Hub Setup")]
[assembly: AssemblyProduct("Project Hub")]
[assembly: AssemblyCompany("suyunpledge")]
[assembly: AssemblyVersion(Setup.Version + ".0")]
[assembly: AssemblyFileVersion(Setup.Version + ".0")]

static class Setup
{
    public const string Version = "1.5.0";
    public const string AppName = "Project Hub";
    const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\ProjectHub";

    public static string DefaultDir
    {
        get { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "ProjectHub"); }
    }
    public static string DataDir
    {
        get { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ProjectHub"); }
    }

    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();

    [DllImport("shcore.dll")]
    static extern int SetProcessDpiAwareness(int awareness);

    [STAThread]
    static int Main(string[] args)
    {
        try { SetProcessDpiAwareness(2); } catch { try { SetProcessDPIAware(); } catch { } }
        bool silent = false, uninstall = false, shortcuts = true, path = true, register = true;
#if UNINSTALL
        uninstall = true;
#endif
        string dir = null;
        foreach (string a in args)
        {
            if (a.Equals("/S", StringComparison.OrdinalIgnoreCase)) silent = true;
            else if (a.Equals("/uninstall", StringComparison.OrdinalIgnoreCase)) uninstall = true;
            else if (a.StartsWith("/D=", StringComparison.OrdinalIgnoreCase)) dir = a.Substring(3).Trim('"');
            // test switches: leave the machine's shortcuts / PATH / Apps list untouched
            else if (a.Equals("/NOSHORTCUTS", StringComparison.OrdinalIgnoreCase)) shortcuts = false;
            else if (a.Equals("/NOPATH", StringComparison.OrdinalIgnoreCase)) path = false;
            else if (a.Equals("/NOREG", StringComparison.OrdinalIgnoreCase)) register = false;
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        try
        {
            if (uninstall) return Uninstall(silent, dir, shortcuts, path, register);
            if (silent)
            {
                Install(dir ?? DefaultDir, shortcuts, shortcuts, path, null, register);
                return 0;
            }
            Application.Run(new SetupForm());
            return 0;
        }
        catch (Exception e)
        {
            if (silent) { Console.Error.WriteLine(e.Message); return 1; }
            MessageBox.Show(e.Message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    // ------------------------------------------------------------------ install

    static readonly string[] ProgramItems = { "app", "runtime", "hub.cmd", "ProjectHub.exe", "Uninstall.exe" };

    static bool IsInstallation(string dir)
    {
        return File.Exists(Path.Combine(dir, "app", ".installed")) &&
            (File.Exists(Path.Combine(dir, "app", "hub.py")) || File.Exists(Path.Combine(dir, "Uninstall.exe")));
    }

    static string InstallDir(string dir)
    {
        dir = Path.GetFullPath(dir);
        string root = Path.GetPathRoot(dir);
        dir = dir.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        string data = Path.GetFullPath(DataDir).TrimEnd('\\');
        if (dir.Equals(root.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase) ||
            data.Equals(dir, StringComparison.OrdinalIgnoreCase) ||
            data.StartsWith(dir + "\\", StringComparison.OrdinalIgnoreCase) ||
            dir.StartsWith(data + "\\", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("请选择独立的程序目录，项目登记数据需要保存在单独的位置。");
        return dir;
    }

    public static void Install(string dir, bool desktop, bool startMenu, bool addPath, Action<int, string> progress,
                               bool register = true, CancellationToken cancellation = default(CancellationToken))
    {
        using (var guard = new SetupLock())
            InstallLocked(InstallDir(dir), desktop, startMenu, addPath, progress ?? delegate { }, register, cancellation);
    }

    sealed class SetupLock : IDisposable
    {
        readonly Mutex mutex = new Mutex(false, @"Local\ProjectHub-Setup");
        public SetupLock()
        {
            try { if (mutex.WaitOne(TimeSpan.FromSeconds(20))) return; }
            catch (AbandonedMutexException) { return; }
            mutex.Dispose();
            throw new InvalidOperationException("另一个安装或卸载操作正在运行，请稍后重试。");
        }
        public void Dispose() { mutex.ReleaseMutex(); mutex.Dispose(); }
    }

    static void InstallLocked(string dir, bool desktop, bool startMenu, bool addPath,
                              Action<int, string> progress, bool register, CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        Directory.CreateDirectory(dir);
        if (!IsInstallation(dir) && Directory.GetFileSystemEntries(dir).Length > 0)
            throw new InvalidOperationException("此目录已有其他文件，请选择空目录或现有的 Project Hub 安装目录。");
        progress(3, "检查是否有正在运行的 Project Hub…");
        EnsureNotRunning(dir);
        InstallPayload(dir, progress, cancellation);
        string uninstaller = Path.Combine(dir, "Uninstall.exe");

        progress(88, "创建快捷方式…");
        string exe = Path.Combine(dir, "ProjectHub.exe");
        string icon = Path.Combine(dir, "app", "hub", "static", "icon.ico");
        if (desktop) Shortcut(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppName + ".lnk"), exe, dir, icon);
        if (startMenu) Shortcut(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), AppName + ".lnk"), exe, dir, icon);
        if (addPath) { progress(92, "添加 hub 命令到 PATH…"); AddToPath(dir); }

        progress(96, "登记到「应用和功能」…");
        if (register)
        using (RegistryKey k = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            k.SetValue("DisplayName", AppName);
            k.SetValue("DisplayVersion", Version);
            k.SetValue("Publisher", "suyunpledge");
            k.SetValue("DisplayIcon", icon);
            k.SetValue("InstallLocation", dir);
            k.SetValue("URLInfoAbout", "https://github.com/suyunpledge/project-hub");
            k.SetValue("UninstallString", "\"" + uninstaller + "\" /uninstall");
            k.SetValue("QuietUninstallString", "\"" + uninstaller + "\" /uninstall /S");
            k.SetValue("NoModify", 1, RegistryValueKind.DWord);
            k.SetValue("NoRepair", 1, RegistryValueKind.DWord);
            k.SetValue("EstimatedSize", (int)(DirSize(dir) / 1024), RegistryValueKind.DWord);
            k.SetValue("AddedToPath", addPath ? 1 : 0, RegistryValueKind.DWord);
        }
        progress(100, "安装完成");
    }

    static void InstallPayload(string dir, Action<int, string> progress, CancellationToken cancellation)
    {
        string stage = Path.Combine(dir, ".projecthub-" + Guid.NewGuid().ToString("N"));
        string backup = Path.Combine(stage, "previous");
        Directory.CreateDirectory(backup);
        bool keepBackup = false;
        try
        {
            progress(8, "解压程序文件…");
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
            using (ZipArchive zip = new ZipArchive(stream, ZipArchiveMode.Read))
            {
                int n = 0;
                foreach (ZipArchiveEntry entry in zip.Entries)
                {
                    cancellation.ThrowIfCancellationRequested();
                    string target = Path.GetFullPath(Path.Combine(stage, entry.FullName));
                    if (!target.StartsWith(stage + "\\", StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("安装包中的路径无效。");
                    if (entry.FullName.EndsWith("/")) Directory.CreateDirectory(target);
                    else
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(target));
                        entry.ExtractToFile(target);
                    }
                    if (++n % 20 == 0 || n == zip.Entries.Count)
                        progress(8 + 72 * n / zip.Entries.Count, "解压程序文件… " + n + "/" + zip.Entries.Count);
                }
            }
            foreach (string item in new[] { @"app\hub.py", @"app\HubCli.exe", @"runtime\python.exe", @"runtime\pythonw.exe",
                @"runtime\git\cmd\git.exe", @"runtime\git\usr\bin\sh.exe", @"runtime\node\node.exe", @"runtime\node\npm.cmd",
                @"runtime\typescript\bin\tsc.cmd", @"runtime\typescript\lib\tsc.js", @"runtime\versions.json",
                "ProjectHub.exe", "hub.cmd", "Uninstall.exe" })
                if (!File.Exists(Path.Combine(stage, item))) throw new InvalidDataException("安装包缺少 " + item);
            File.WriteAllText(Path.Combine(stage, "app", ".installed"), Version);
            cancellation.ThrowIfCancellationRequested();
            progress(84, "正在替换程序文件…");
            List<string> saved = new List<string>(), installed = new List<string>();
            try
            {
                foreach (string item in ProgramItems)
                {
                    string dest = Path.Combine(dir, item);
                    if (File.Exists(dest) || Directory.Exists(dest))
                    {
                        MoveItem(dest, Path.Combine(backup, item));
                        saved.Add(item);
                    }
                    MoveItem(Path.Combine(stage, item), dest);
                    installed.Add(item);
                }
            }
            catch
            {
                keepBackup = true;
                foreach (string item in installed) MoveItem(Path.Combine(dir, item), Path.Combine(stage, item));
                foreach (string item in saved) MoveItem(Path.Combine(backup, item), Path.Combine(dir, item));
                keepBackup = false;
                throw;
            }
        }
        finally
        {
            if (!keepBackup) Directory.Delete(stage, true);
        }
    }

    static void MoveItem(string source, string dest)
    {
        if (Directory.Exists(source)) Directory.Move(source, dest);
        else File.Move(source, dest);
    }

    static void EnsureNotRunning(string dir)
    {
        string marker = Path.Combine(dir, "app", ".installed");
        if (File.Exists(marker))
        {
            try { using (File.Open(marker, FileMode.Open, FileAccess.Read, FileShare.None)) { } }
            catch (IOException)
            {
                throw new InvalidOperationException("Project Hub 正在运行。请先关闭桌面窗口和正在使用的 Hub 命令或 Agent 连接。");
            }
        }
        string runtime = Path.Combine(dir, "runtime");
        if (!Directory.Exists(runtime)) return;
        for (int attempt = 0; ; attempt++)
        {
            string probe = runtime + ".probe-" + Guid.NewGuid().ToString("N");
            try
            {
                Directory.Move(runtime, probe);   // fails while any file inside is in use
                Directory.Move(probe, runtime);
                return;
            }
            catch (IOException)
            {
                if (attempt >= 1)
                    throw new InvalidOperationException("Project Hub 正在运行。请关闭它的窗口（或结束 Agent 使用的 hub 命令）后重新运行安装程序。");
                Thread.Sleep(1500);
            }
            catch (UnauthorizedAccessException)
            {
                if (attempt >= 1)
                    throw new InvalidOperationException("Project Hub 正在运行。请关闭它的窗口后重新运行安装程序。");
                Thread.Sleep(1500);
            }
        }
    }

    static void Shortcut(string lnk, string target, string workdir, string icon)
    {
        Type t = Type.GetTypeFromProgID("WScript.Shell");
        object shell = Activator.CreateInstance(t);
        try
        {
            object sc = t.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnk });
            Type st = sc.GetType();
            st.InvokeMember("TargetPath", BindingFlags.SetProperty, null, sc, new object[] { target });
            st.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, sc, new object[] { workdir });
            st.InvokeMember("IconLocation", BindingFlags.SetProperty, null, sc, new object[] { icon + ",0" });
            st.InvokeMember("Description", BindingFlags.SetProperty, null, sc, new object[] { "本机项目仓库" });
            st.InvokeMember("Save", BindingFlags.InvokeMethod, null, sc, null);
            Marshal.FinalReleaseComObject(sc);
        }
        finally { Marshal.FinalReleaseComObject(shell); }
    }

    static bool PointsInto(string lnk, string dir)
    {
        try
        {
            Type t = Type.GetTypeFromProgID("WScript.Shell");
            object shell = Activator.CreateInstance(t);
            try
            {
                object sc = t.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnk });
                string target = (string)sc.GetType().InvokeMember("TargetPath", BindingFlags.GetProperty, null, sc, null);
                Marshal.FinalReleaseComObject(sc);
                return target.StartsWith(dir.TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase);
            }
            finally { Marshal.FinalReleaseComObject(shell); }
        }
        catch { return false; }
    }

    static void AddToPath(string dir)
    {
        using (RegistryKey env = Registry.CurrentUser.CreateSubKey("Environment"))
        {
            string path = env.GetValue("Path", null, RegistryValueOptions.DoNotExpandEnvironmentNames) as string;
            RegistryValueKind kind = path == null ? RegistryValueKind.String : env.GetValueKind("Path");
            path = path ?? "";
            foreach (string part in path.Split(';'))
                if (part.TrimEnd('\\').Equals(dir.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase)) return;
            string updated = string.IsNullOrEmpty(path) ? dir : path.TrimEnd(';') + ";" + dir;
            env.SetValue("Path", updated, kind);
        }
        BroadcastEnvChange();
    }

    static void RemoveFromPath(string dir)
    {
        using (RegistryKey env = Registry.CurrentUser.OpenSubKey("Environment", true))
        {
            if (env == null) return;
            string path = env.GetValue("Path", null, RegistryValueOptions.DoNotExpandEnvironmentNames) as string;
            if (string.IsNullOrEmpty(path)) return;
            var parts = new List<string>(path.Split(';'));
            if (parts.RemoveAll(p => p.TrimEnd('\\').Equals(dir, StringComparison.OrdinalIgnoreCase)) == 0) return;
            env.SetValue("Path", string.Join(";", parts), env.GetValueKind("Path"));
        }
        BroadcastEnvChange();
    }

    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint msg, UIntPtr wParam, string lParam, uint flags, uint timeout, out UIntPtr result);

    static void BroadcastEnvChange()
    {
        UIntPtr r;
        SendMessageTimeout(new IntPtr(0xffff), 0x001A, UIntPtr.Zero, "Environment", 0x0002, 3000, out r);
    }

    static long DirSize(string dir)
    {
        long size = 0;
        foreach (string f in Directory.GetFiles(dir, "*", SearchOption.AllDirectories))
            try { size += new FileInfo(f).Length; } catch (IOException) { }
        return size;
    }

    // ------------------------------------------------------------------ uninstall

    static int Uninstall(bool silent, string dir, bool shortcuts, bool path, bool register)
    {
        string self = Assembly.GetExecutingAssembly().Location;
        dir = InstallDir(dir ?? Path.GetDirectoryName(self));
        if (Path.GetDirectoryName(self).Equals(dir, StringComparison.OrdinalIgnoreCase))
        {
            if (!IsInstallation(dir)) throw new InvalidOperationException("未找到 Project Hub 安装目录。");
            // the uninstaller lives inside the folder it deletes: re-run from a temp copy
            string temp = Path.Combine(Path.GetTempPath(), "ProjectHub-Uninstall-" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".exe");
            File.Copy(self, temp, true);
            Process.Start(new ProcessStartInfo(temp, "/uninstall /D=\"" + dir + "\"" + (silent ? " /S" : "") +
                (shortcuts ? "" : " /NOSHORTCUTS") + (path ? "" : " /NOPATH") + (register ? "" : " /NOREG")) { UseShellExecute = false });
            return 0;
        }
        using (var guard = new SetupLock())
            return UninstallLocked(silent, dir, shortcuts, path, register);
    }

    static int UninstallLocked(bool silent, string dir, bool shortcuts, bool path, bool register)
    {
        if (!IsInstallation(dir)) throw new InvalidOperationException("此目录不是 Project Hub 的安装目录。");
        bool removeData = false;
        if (!silent)
        {
            if (MessageBox.Show("确定要卸载 Project Hub 吗？", AppName, MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
                return 1;
            removeData = MessageBox.Show("同时删除本机 Hub 的项目登记、留言板、审核历史和设置吗？\n选“否”可在重装后继续使用这些记录。",
                AppName, MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) == DialogResult.Yes;
        }
        try { EnsureNotRunning(dir); }
        catch (InvalidOperationException e)
        {
            if (!silent) MessageBox.Show(e.Message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
        // Leave user-created files next to the managed program components in place.
        string retired = Path.Combine(dir, ".projecthub-remove-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(retired);
        var moved = new List<string>();
        try
        {
            foreach (string item in ProgramItems)
            {
                string entry = Path.Combine(dir, item);
                if (!Directory.Exists(entry) && !File.Exists(entry)) continue;
                MoveItem(entry, Path.Combine(retired, item));
                moved.Add(item);
            }
        }
        catch
        {
            foreach (string item in moved) MoveItem(Path.Combine(retired, item), Path.Combine(dir, item));
            Directory.Delete(retired);
            throw;
        }
        Directory.Delete(retired, true);
        if (Directory.GetFileSystemEntries(dir).Length == 0) Directory.Delete(dir);
        if (shortcuts) foreach (string lnk in new[] {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppName + ".lnk"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), AppName + ".lnk") })
            if (File.Exists(lnk) && PointsInto(lnk, dir)) File.Delete(lnk);  // never touch someone else's shortcut
        if (path) RemoveFromPath(dir);
        if (register)
        {
            string registered;
            using (RegistryKey k = Registry.CurrentUser.OpenSubKey(UninstallKey))
                registered = k == null ? null : k.GetValue("InstallLocation") as string;
            if (string.Equals(dir, registered, StringComparison.OrdinalIgnoreCase))
                Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
        }
        if (removeData && Directory.Exists(DataDir)) Directory.Delete(DataDir, true);
        if (!silent) MessageBox.Show("Project Hub 已卸载。", AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
        return 0;
    }
}

// ====================================================================== UI

class SetupForm : Form
{
    internal static readonly Color Bg = Color.FromArgb(9, 13, 27);
    internal static readonly Color Card = Color.FromArgb(17, 24, 45);
    internal static readonly Color CardHover = Color.FromArgb(24, 34, 62);
    internal static readonly Color Line = Color.FromArgb(44, 58, 96);
    internal static readonly Color Fg = Color.FromArgb(236, 241, 255);
    internal static readonly Color Muted = Color.FromArgb(142, 156, 190);
    internal static readonly Color Accent = Color.FromArgb(99, 134, 255);
    internal static readonly Color Accent2 = Color.FromArgb(168, 108, 252);
    internal static readonly Color OkColor = Color.FromArgb(52, 211, 153);

    [DllImport("dwmapi.dll")]
    static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

    readonly float scale;
    readonly Panel welcome = new Panel(), working = new Panel(), done = new Panel();
    readonly TextBox dirBox = new TextBox();
    readonly ModernCheck desktop = new ModernCheck(), startMenu = new ModernCheck(), addPath = new ModernCheck(), launch = new ModernCheck();
    readonly Label status = new Label(), pctLabel = new Label(), runtimeNote = new Label();
    readonly ProgressBarLite bar = new ProgressBarLite();
    readonly Panel stepHeader = new Panel();
    readonly Image logo;
    readonly ModernButton cancelWorking = new ModernButton();
    CancellationTokenSource installCancellation;
    bool closeAfterCancel;
    string installedDir;
    int currentStep = 0;

    int S(int px) { return (int)Math.Round(px * scale); }

    public SetupForm()
    {
        using (Graphics g = CreateGraphics())
            scale = Math.Max(1f, g.DpiX / 96f);

        AutoScaleMode = AutoScaleMode.None;
        Text = "安装 " + Setup.AppName + " " + Setup.Version;
        Font = new Font("Microsoft YaHei UI", 9.5f);
        ClientSize = new Size(S(760), S(480));
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Bg;
        ForeColor = Fg;
        DoubleBuffered = true;
        try { Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location); } catch { }
        using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("logo.png"))
            if (s != null) using (Image img = Image.FromStream(s)) logo = new Bitmap(img);

        ApplyDarkChrome();

        Panel side = new Panel { Dock = DockStyle.Left, Width = S(244) };
        EnableDoubleBuffer(side);
        side.Paint += PaintSide;
        Controls.Add(side);

        stepHeader.Location = new Point(S(244), 0);
        stepHeader.Size = new Size(S(516), S(54));
        stepHeader.BackColor = Bg;
        EnableDoubleBuffer(stepHeader);
        stepHeader.Paint += PaintSteps;
        Controls.Add(stepHeader);

        foreach (Panel p in new[] { welcome, working, done })
        {
            p.Location = new Point(S(244), S(54));
            p.Size = new Size(S(516), S(426));
            p.BackColor = Bg;
            EnableDoubleBuffer(p);
            Controls.Add(p);
        }
        BuildWelcome();
        BuildWorking();
        BuildDone();
        ShowStep(welcome, 0);
        FormClosing += delegate(object sender, FormClosingEventArgs e) {
            if (installCancellation != null && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                closeAfterCancel = true;
                CancelInstall();
            }
        };
        Shown += delegate { dirBox.SelectionStart = 0; dirBox.SelectionLength = 0; ActiveControl = null; };
    }

    static void EnableDoubleBuffer(Control c)
    {
        try
        {
            typeof(Control).InvokeMember("DoubleBuffered",
                BindingFlags.SetProperty | BindingFlags.Instance | BindingFlags.NonPublic,
                null, c, new object[] { true });
        }
        catch { }
    }

    void ApplyDarkChrome()
    {
        try
        {
            int dark = 1;
            if (DwmSetWindowAttribute(Handle, 20, ref dark, 4) != 0)
                DwmSetWindowAttribute(Handle, 19, ref dark, 4);
            int caption = (27 << 16) | (13 << 8) | 9; // COLORREF 0x00BBGGRR for #090d1b
            DwmSetWindowAttribute(Handle, 35, ref caption, 4);
            int round = 2; // DWMWCP_ROUND
            DwmSetWindowAttribute(Handle, 33, ref round, 4);
        }
        catch { }
    }

    internal static GraphicsPath RoundRect(Rectangle r, int radius)
    {
        GraphicsPath path = new GraphicsPath();
        int d = Math.Max(2, radius * 2);
        path.AddArc(r.X, r.Y, d, d, 180, 90);
        path.AddArc(r.Right - d, r.Y, d, d, 270, 90);
        path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
        path.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
        path.CloseFigure();
        return path;
    }

    void PaintSteps(object sender, PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        string[] labels = { "1  安装配置", "2  部署运行环境", "3  安装完成" };
        int x = S(34), y = S(18);
        using (Font f = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Bold))
        {
            for (int i = 0; i < labels.Length; i++)
            {
                bool active = i == currentStep;
                bool passed = i < currentStep;
                SizeF sz = g.MeasureString(labels[i], f);
                Rectangle pill = new Rectangle(x, y, (int)sz.Width + S(20), S(24));
                Color fill = active ? Color.FromArgb(52, Accent) : passed ? Color.FromArgb(32, OkColor) : Color.FromArgb(18, 25, 46);
                Color border = active ? Color.FromArgb(150, Accent) : passed ? Color.FromArgb(110, OkColor) : Line;
                Color textCol = active ? Color.White : passed ? OkColor : Muted;
                using (GraphicsPath gp = RoundRect(pill, S(12)))
                using (SolidBrush br = new SolidBrush(fill))
                using (Pen pen = new Pen(border, 1f))
                {
                    g.FillPath(br, gp);
                    g.DrawPath(pen, gp);
                }
                using (SolidBrush tb = new SolidBrush(textCol))
                    g.DrawString(labels[i], f, tb, x + S(10), y + (S(24) - sz.Height) / 2f);
                x = pill.Right + S(10);
            }
        }
        using (Pen sep = new Pen(Color.FromArgb(32, 42, 72), 1f))
            g.DrawLine(sep, S(34), stepHeader.Height - 1, stepHeader.Width - S(34), stepHeader.Height - 1);
    }

    void PaintSide(object sender, PaintEventArgs e)
    {
        Control c = (Control)sender;
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        using (LinearGradientBrush b = new LinearGradientBrush(c.ClientRectangle, Color.FromArgb(18, 24, 58), Color.FromArgb(36, 18, 64), 68f))
            g.FillRectangle(b, c.ClientRectangle);
        using (GraphicsPath glow = new GraphicsPath())
        {
            glow.AddEllipse(S(-70), S(240), S(310), S(310));
            using (PathGradientBrush pb = new PathGradientBrush(glow))
            {
                pb.CenterColor = Color.FromArgb(88, 99, 134, 255);
                pb.SurroundColors = new[] { Color.FromArgb(0, 99, 134, 255) };
                g.FillPath(pb, glow);
            }
        }
        if (logo != null) g.DrawImage(logo, S(30), S(38), S(64), S(64));
        using (Font big = new Font("Microsoft YaHei UI", 16.5f, FontStyle.Bold))
            g.DrawString("Project Hub", big, Brushes.White, S(28), S(118));
        using (Brush m = new SolidBrush(Color.FromArgb(196, 206, 234)))
        {
            g.DrawString("本机项目与 Agent 协作中枢", Font, m, S(30), S(152));
            g.DrawString("版本 v" + Setup.Version + " · Windows x64 离线版", new Font("Microsoft YaHei UI", 8.5f), m, S(30), c.Height - S(38));
        }
        string[] points = {
            "分组管理与跨项目秒搜代码",
            "不切换工作区提交任意分支",
            "Agent 推送预演与可视化审核",
            "核实远端状态与分支差异",
            "运行诊断与一键发布 GitHub"
        };
        using (Brush dot = new SolidBrush(Accent))
        using (Brush glowDot = new SolidBrush(Color.FromArgb(55, Accent)))
        using (Brush t = new SolidBrush(Color.FromArgb(228, 234, 248)))
        using (Font pf = new Font("Microsoft YaHei UI", 9f))
            for (int i = 0; i < points.Length; i++)
            {
                int py = S(204) + i * S(32);
                g.FillEllipse(glowDot, S(28), py + S(2), S(13), S(13));
                g.FillEllipse(dot, S(31), py + S(5), S(7), S(7));
                g.DrawString(points[i], pf, t, S(46), py);
            }
        using (Pen border = new Pen(Color.FromArgb(42, 56, 94), 1f))
            g.DrawLine(border, c.Width - 1, 0, c.Width - 1, c.Height);
    }

    Label Heading(Panel p, string text, int y)
    {
        Label l = new Label { Text = text, Font = new Font("Microsoft YaHei UI", 14.5f, FontStyle.Bold), ForeColor = Fg, AutoSize = true, Location = new Point(S(34), S(y)) };
        p.Controls.Add(l);
        return l;
    }

    Label Note(Panel p, string text, int y, int h)
    {
        Label l = new Label { Text = text, ForeColor = Muted, Location = new Point(S(36), S(y)), Size = new Size(S(444), S(h)) };
        p.Controls.Add(l);
        return l;
    }

    ModernCheck Check(Panel p, ModernCheck c, string text, int y)
    {
        c.Text = text;
        c.Checked = true;
        c.ScaleFactor = scale;
        c.Location = new Point(S(36), S(y));
        c.Size = new Size(S(444), S(26));
        p.Controls.Add(c);
        return c;
    }

    ModernButton MakeButton(string text, bool primary)
    {
        return new ModernButton { Text = text, Primary = primary, ScaleFactor = scale, Size = new Size(S(120), S(36)) };
    }

    void BuildWelcome()
    {
        Heading(welcome, "欢迎安装 Project Hub", 16);
        Note(welcome, "将散落在本机的代码仓库统一登记管理，支持源码审阅、跨分支提交、运行诊断，以及面向 Agent 的安全推送预演与审核工作台。", 52, 42);

        Label l = new Label { Text = "安装目录（仅当前用户，无需管理员权限）", ForeColor = Muted, AutoSize = true, Location = new Point(S(36), S(104)) };
        welcome.Controls.Add(l);

        Panel dirWrap = new Panel { Location = new Point(S(36), S(126)), Size = new Size(S(346), S(32)), BackColor = Card };
        dirWrap.Paint += delegate (object s, PaintEventArgs e)
        {
            using (Pen pen = new Pen(dirBox.Focused ? Accent : Line, 1f))
                e.Graphics.DrawRectangle(pen, 0, 0, dirWrap.Width - 1, dirWrap.Height - 1);
        };
        dirBox.Text = Setup.DefaultDir;
        dirBox.Location = new Point(S(8), S(6));
        dirBox.Width = S(330);
        dirBox.BackColor = Card;
        dirBox.ForeColor = Fg;
        dirBox.BorderStyle = BorderStyle.None;
        dirBox.GotFocus += delegate { dirWrap.Invalidate(); };
        dirBox.LostFocus += delegate { dirWrap.Invalidate(); };
        dirWrap.Controls.Add(dirBox);
        welcome.Controls.Add(dirWrap);

        ModernButton browse = MakeButton("浏览…", false);
        browse.Size = new Size(S(90), S(32));
        browse.Location = new Point(S(390), S(126));
        browse.Click += delegate
        {
            using (FolderBrowserDialog d = new FolderBrowserDialog { Description = "选择安装位置", SelectedPath = dirBox.Text })
                if (d.ShowDialog(this) == DialogResult.OK) dirBox.Text = Path.Combine(d.SelectedPath, "ProjectHub");
        };
        welcome.Controls.Add(browse);

        Check(welcome, desktop, "创建桌面快捷方式", 172);
        Check(welcome, startMenu, "添加到开始菜单", 200);
        Check(welcome, addPath, "将 hub 命令加入用户 PATH（供 Agent 与终端直接调用）", 228);

        Panel infoCard = new Panel { Location = new Point(S(36), S(264)), Size = new Size(S(444), S(82)), BackColor = Card };
        infoCard.Paint += delegate (object s, PaintEventArgs e)
        {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            using (Pen p = new Pen(Color.FromArgb(80, OkColor), 1f))
                e.Graphics.DrawRectangle(p, 0, 0, infoCard.Width - 1, infoCard.Height - 1);
            using (SolidBrush stripe = new SolidBrush(OkColor))
                e.Graphics.FillRectangle(stripe, 0, 0, S(3), infoCard.Height);
        };
        runtimeNote.Location = new Point(S(14), S(6));
        runtimeNote.Size = new Size(S(420), S(39));
        runtimeNote.BackColor = Card;
        runtimeNote.ForeColor = OkColor;
        runtimeNote.Text = "内置 Python、Git、Node.js 和 TypeScript，可离线安装。";
        infoCard.Controls.Add(runtimeNote);
        Shown += delegate {
            ThreadPool.QueueUserWorkItem(delegate {
                var detected = new List<string>();
                foreach (string tool in new[] { "python", "git", "node", "tsc" })
                    if (RuntimeHost.Find(tool, null) != null)
                        detected.Add(tool == "git" ? "Git" : tool == "python" ? "Python" : tool == "node" ? "Node.js" : "TypeScript");
                string result = detected.Count == 0 ? "已包含 Python、Git、Node.js 和 TypeScript，可离线使用。"
                    : "本机已检测到 " + string.Join("、", detected) + "\n启动时优先复用兼容环境，缺少的工具由安装包提供。";
                try { BeginInvoke((Action)delegate { runtimeNote.Text = result; }); }
                catch (InvalidOperationException) { }
            });
        };

        Label dataHint = new Label
        {
            Text = "升级保留登记与留言 · %LOCALAPPDATA%\\ProjectHub",
            ForeColor = Muted,
            BackColor = Card,
            Location = new Point(S(14), S(46)),
            Size = new Size(S(420), S(28)),
            Font = new Font("Microsoft YaHei UI", 8.5f),
        };
        infoCard.Controls.Add(dataHint);
        welcome.Controls.Add(infoCard);

        ModernButton install = MakeButton("立即安装", true);
        install.Location = new Point(S(360), S(368));
        install.Click += delegate { StartInstall(); };
        welcome.Controls.Add(install);

        ModernButton cancel = MakeButton("取消", false);
        cancel.Location = new Point(S(230), S(368));
        cancel.Click += delegate { Close(); };
        welcome.Controls.Add(cancel);
        AcceptButton = install;
    }

    void BuildWorking()
    {
        Heading(working, "正在部署 Project Hub…", 28);
        Note(working, "正在安装桌面端、Agent 服务及离线运行环境，请稍候。", 66, 32);

        bar.Location = new Point(S(36), S(124));
        bar.Size = new Size(S(444), S(12));
        working.Controls.Add(bar);

        status.ForeColor = Fg;
        status.Location = new Point(S(36), S(148));
        status.Size = new Size(S(360), S(28));
        working.Controls.Add(status);

        pctLabel.ForeColor = Accent;
        pctLabel.Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Bold);
        pctLabel.TextAlign = ContentAlignment.TopRight;
        pctLabel.Location = new Point(S(400), S(148));
        pctLabel.Size = new Size(S(80), S(28));
        working.Controls.Add(pctLabel);
        cancelWorking.Text = "取消安装";
        cancelWorking.ScaleFactor = scale;
        cancelWorking.Size = new Size(S(120), S(36));
        cancelWorking.Location = new Point(S(360), S(368));
        cancelWorking.Click += delegate { CancelInstall(); };
        working.Controls.Add(cancelWorking);
    }

    void CancelInstall()
    {
        if (installCancellation == null) return;
        cancelWorking.Enabled = false;
        installCancellation.Cancel();
        status.Text = bar.Value < 84 ? "正在取消，请稍候…" : "正在完成安装，请稍候…";
    }

    void BuildDone()
    {
        Heading(done, "安装完成，准备就绪", 24);
        Note(done, "启动时会优先使用本机兼容环境，缺少的工具自动使用内置版本。\n\n• 在安装目录运行 .\\hub.cmd environment 可查看实际工具和版本\n• 在「GitHub」设置里复制 Claude Code 或 Codex 的 MCP 配置", 66, 118);
        Check(done, launch, "立即启动 Project Hub 桌面端", 204);

        ModernButton finish = MakeButton("完成并启动", true);
        finish.Location = new Point(S(360), S(368));
        launch.CheckedChanged += delegate { finish.Text = launch.Checked ? "完成并启动" : "完成"; };
        finish.Click += delegate
        {
            if (launch.Checked && installedDir != null)
                try { Process.Start(new ProcessStartInfo(Path.Combine(installedDir, "ProjectHub.exe")) { WorkingDirectory = installedDir }); } catch { }
            Close();
        };
        done.Controls.Add(finish);
    }

    void ShowStep(Panel p, int step)
    {
        currentStep = step;
        welcome.Visible = p == welcome;
        working.Visible = p == working;
        done.Visible = p == done;
        stepHeader.Invalidate();
    }

    void StartInstall()
    {
        if (installCancellation != null) return;
        string dir = dirBox.Text.Trim();
        if (dir.Length == 0 || !Path.IsPathRooted(dir))
        {
            MessageBox.Show(this, "请选择一个完整的安装路径。", Setup.AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return;
        }
        installCancellation = new CancellationTokenSource();
        CancellationToken token = installCancellation.Token;
        closeAfterCancel = false;
        bar.Value = 0;
        pctLabel.Text = "";
        status.Text = "";
        cancelWorking.Enabled = true;
        IButtonControl installButton = AcceptButton;
        AcceptButton = null;
        ShowStep(working, 1);
        bool d = desktop.Checked, s = startMenu.Checked, p = addPath.Checked;
        Thread t = new Thread(delegate ()
        {
            try
            {
                Setup.Install(dir, d, s, p, delegate (int pct, string msg)
                {
                    BeginInvoke((Action)delegate {
                        bar.Value = pct;
                        if (!token.IsCancellationRequested || pct >= 84) status.Text = msg;
                        pctLabel.Text = pct + "%";
                        if (pct >= 84) cancelWorking.Enabled = false;
                    });
                }, true, token);
                installedDir = Path.GetFullPath(dir);
                BeginInvoke((Action)delegate {
                    installCancellation.Dispose(); installCancellation = null;
                    if (closeAfterCancel) Close(); else ShowStep(done, 2);
                });
            }
            catch (Exception e)
            {
                BeginInvoke((Action)delegate
                {
                    installCancellation.Dispose(); installCancellation = null;
                    if (!(e is OperationCanceledException))
                        MessageBox.Show(this, "安装没有完成：\n" + e.Message, Setup.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                    if (closeAfterCancel) { Close(); return; }
                    AcceptButton = installButton;
                    ShowStep(welcome, 0);
                });
            }
        });
        t.IsBackground = true;
        t.Start();
    }
}

class ModernCheck : Control
{
    bool isChecked = true;
    bool hovered = false;
    public float ScaleFactor = 1f;
    public event EventHandler CheckedChanged;

    public bool Checked
    {
        get { return isChecked; }
        set { if (isChecked != value) { isChecked = value; Invalidate(); if (CheckedChanged != null) CheckedChanged(this, EventArgs.Empty); } }
    }

    public ModernCheck()
    {
        SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint | ControlStyles.Selectable, true);
        Cursor = Cursors.Hand;
        BackColor = SetupForm.Bg;
        ForeColor = SetupForm.Fg;
    }

    protected override void OnMouseEnter(EventArgs e) { hovered = true; Invalidate(); base.OnMouseEnter(e); }
    protected override void OnMouseLeave(EventArgs e) { hovered = false; Invalidate(); base.OnMouseLeave(e); }
    protected override void OnClick(EventArgs e) { Checked = !Checked; Focus(); base.OnClick(e); }
    protected override void OnKeyDown(KeyEventArgs e) { if (e.KeyCode == Keys.Space) { Checked = !Checked; e.Handled = true; } base.OnKeyDown(e); }

    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        int box = (int)Math.Round(17 * ScaleFactor);
        int top = (Height - box) / 2;
        Rectangle r = new Rectangle(1, top, box, box);
        using (GraphicsPath gp = SetupForm.RoundRect(r, (int)Math.Round(4 * ScaleFactor)))
        {
            if (isChecked)
            {
                using (LinearGradientBrush br = new LinearGradientBrush(r, SetupForm.Accent, SetupForm.Accent2, 45f))
                    g.FillPath(br, gp);
                using (Pen checkPen = new Pen(Color.White, Math.Max(1.8f, 1.9f * ScaleFactor)))
                {
                    checkPen.StartCap = LineCap.Round;
                    checkPen.EndCap = LineCap.Round;
                    checkPen.LineJoin = LineJoin.Round;
                    PointF p1 = new PointF(r.X + box * 0.24f, r.Y + box * 0.52f);
                    PointF p2 = new PointF(r.X + box * 0.44f, r.Y + box * 0.72f);
                    PointF p3 = new PointF(r.X + box * 0.78f, r.Y + box * 0.30f);
                    g.DrawLines(checkPen, new[] { p1, p2, p3 });
                }
            }
            else
            {
                using (SolidBrush br = new SolidBrush(hovered ? SetupForm.CardHover : SetupForm.Card))
                    g.FillPath(br, gp);
                using (Pen pen = new Pen(hovered ? SetupForm.Accent : SetupForm.Line, 1.2f))
                    g.DrawPath(pen, gp);
            }
        }
        using (SolidBrush tb = new SolidBrush(hovered ? Color.White : ForeColor))
        {
            SizeF sz = g.MeasureString(Text, Font);
            g.DrawString(Text, Font, tb, box + (int)Math.Round(10 * ScaleFactor), (Height - sz.Height) / 2f);
        }
    }
}

class ModernButton : Button
{
    public bool Primary;
    public float ScaleFactor = 1f;
    bool hovered;
    bool pressed;

    public ModernButton()
    {
        SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint, true);
        FlatStyle = FlatStyle.Flat;
        Cursor = Cursors.Hand;
    }

    protected override void OnMouseEnter(EventArgs e) { hovered = true; Invalidate(); base.OnMouseEnter(e); }
    protected override void OnMouseLeave(EventArgs e) { hovered = false; pressed = false; Invalidate(); base.OnMouseLeave(e); }
    protected override void OnMouseDown(MouseEventArgs mevent) { pressed = true; Invalidate(); base.OnMouseDown(mevent); }
    protected override void OnMouseUp(MouseEventArgs mevent) { pressed = false; Invalidate(); base.OnMouseUp(mevent); }

    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        g.Clear(SetupForm.Bg);
        Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
        int rad = (int)Math.Round(8 * ScaleFactor);
        using (GraphicsPath gp = SetupForm.RoundRect(r, rad))
        {
            if (Primary)
            {
                Color c1 = pressed ? Color.FromArgb(84, 118, 238) : hovered ? Color.FromArgb(118, 150, 255) : SetupForm.Accent;
                Color c2 = pressed ? Color.FromArgb(146, 90, 234) : hovered ? Color.FromArgb(184, 126, 255) : SetupForm.Accent2;
                using (LinearGradientBrush br = new LinearGradientBrush(r, c1, c2, 135f))
                    g.FillPath(br, gp);
                using (Pen hi = new Pen(Color.FromArgb(90, 255, 255, 255), 1f))
                    g.DrawPath(hi, gp);
            }
            else
            {
                using (SolidBrush br = new SolidBrush(hovered ? SetupForm.CardHover : SetupForm.Card))
                    g.FillPath(br, gp);
                using (Pen pen = new Pen(hovered ? Color.FromArgb(130, SetupForm.Accent) : SetupForm.Line, 1f))
                    g.DrawPath(pen, gp);
            }
        }
        using (Font f = new Font("Microsoft YaHei UI", 9.5f, Primary ? FontStyle.Bold : FontStyle.Regular))
        using (SolidBrush tb = new SolidBrush(!Enabled ? SetupForm.Muted : Primary || hovered ? Color.White : SetupForm.Fg))
        using (StringFormat sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
        {
            g.DrawString(Text, f, tb, new RectangleF(0, 0, Width, Height), sf);
        }
        if (Focused && ShowFocusCues) ControlPaint.DrawFocusRectangle(g, Rectangle.Inflate(r, -3, -3), ForeColor, BackColor);
    }
}

class ProgressBarLite : Control
{
    int value;
    public int Value { get { return value; } set { this.value = Math.Max(0, Math.Min(100, value)); Invalidate(); } }
    public ProgressBarLite() { SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint, true); }
    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.Clear(SetupForm.Bg);
        Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
        int rad = Math.Max(2, Height / 2);
        using (GraphicsPath trackPath = SetupForm.RoundRect(r, rad))
        using (SolidBrush track = new SolidBrush(Color.FromArgb(26, 35, 62)))
        using (Pen border = new Pen(SetupForm.Line, 1f))
        {
            g.FillPath(track, trackPath);
            g.DrawPath(border, trackPath);
        }
        int w = (Width - 2) * value / 100;
        if (w > 4)
        {
            Rectangle fillRect = new Rectangle(1, 1, w, Height - 2);
            using (GraphicsPath fillPath = SetupForm.RoundRect(fillRect, Math.Max(2, (Height - 2) / 2)))
            using (LinearGradientBrush b = new LinearGradientBrush(new Rectangle(0, 0, Math.Max(1, Width), Height),
                SetupForm.Accent, SetupForm.Accent2, 0f))
                g.FillPath(b, fillPath);
        }
    }
}
