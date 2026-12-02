// ProjectHub.exe — starts the desktop app with the bundled Python runtime (no console window).
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("Project Hub")]
[assembly: AssemblyProduct("Project Hub")]

static class Launcher
{
    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();

    [STAThread]
    static int Main(string[] args)
    {
        try { SetProcessDPIAware(); } catch { }
        string root = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string pyw = Path.Combine(root, "runtime", "pythonw.exe");
        string script = Path.Combine(root, "app", "hub.py");
        if (!File.Exists(pyw) || !File.Exists(script))
        {
            MessageBox.Show("Project Hub 的程序文件不完整，请重新运行安装程序。", "Project Hub", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        StringBuilder a = new StringBuilder(Quote(script));
        if (args.Length == 0)
        {
            a.Append(" desktop");
        }
        else if (args.Length == 1 && args[0].StartsWith("#"))
        {
            a.Append(" desktop --open ").Append(Quote(args[0]));
        }
        else
        {
            foreach (string x in args) a.Append(' ').Append(Quote(x));
        }
        ProcessStartInfo psi = new ProcessStartInfo(pyw, a.ToString()) { WorkingDirectory = root, UseShellExecute = false };
        Process.Start(psi);
        return 0;
    }

    static string Quote(string arg)
    {
        StringBuilder value = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\') { slashes++; continue; }
            value.Append('\\', c == '"' ? 2 * slashes + 1 : slashes);
            value.Append(c);
            slashes = 0;
        }
        return value.Append('\\', 2 * slashes).Append('"').ToString();
    }
}
