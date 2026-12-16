// ProjectHub.exe and app\HubCli.exe share runtime selection and argument quoting.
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
        string root = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
#if HUB_CLI
        root = Path.GetDirectoryName(root);
#else
        try { SetProcessDPIAware(); } catch { }
#endif
        try
        {
            // A system Python process would otherwise hold no file in the
            // runtime directory, letting an upgrade replace its active app.
            using (File.Open(Path.Combine(root, "app", ".installed"), FileMode.Open, FileAccess.Read, FileShare.Read))
                return Launch(root, args);
        }
        catch (Exception ex)
        {
            string error = "无法启动 Project Hub，请检查安装目录或重新安装。\n" + ex.Message;
#if HUB_CLI
            Console.Error.WriteLine(error);
#else
            MessageBox.Show(error, "Project Hub", MessageBoxButtons.OK, MessageBoxIcon.Error);
#endif
            return 1;
        }
    }

    static int Launch(string root, string[] args)
    {
        string script = Path.Combine(root, "app", "hub.py");
        if (!File.Exists(script)) throw new FileNotFoundException(script);
        StringBuilder a = new StringBuilder("-I -S -B -X utf8 ").Append(Quote(script));
        ProcessStartInfo psi = new ProcessStartInfo { UseShellExecute = false };
        string python = RuntimeHost.Configure(psi, root);
#if HUB_CLI
        psi.FileName = Path.Combine(python, "python.exe");
        foreach (string x in args) a.Append(' ').Append(Quote(x));
#else
        psi.FileName = Path.Combine(python, "pythonw.exe");
        psi.WorkingDirectory = root;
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
#endif
        psi.Arguments = a.ToString();
        using (Process proc = Process.Start(psi))
        {
            proc.WaitForExit();
            return proc.ExitCode;
        }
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
