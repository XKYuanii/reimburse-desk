using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

internal static class Launcher
{
    // CommandLineToArgvW doubles backslashes before a quote or a closing quote.
    private static string Quote(string value)
    {
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char ch in value)
        {
            if (ch == '\\') { slashes++; continue; }
            result.Append('\\', ch == '"' ? 2 * slashes + 1 : slashes);
            result.Append(ch);
            slashes = 0;
        }
        return result.Append('\\', 2 * slashes).Append('"').ToString();
    }

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            string exe = Assembly.GetExecutingAssembly().Location;
            string folder = Path.GetDirectoryName(exe);
            string python = Path.Combine(folder, "runtime", "pythonw.exe");
            if (!File.Exists(python))
                throw new FileNotFoundException("缺少内置运行时，请完整解压报销台目录。", python);
            var command = new StringBuilder("-B -I -m desktop.app");
            foreach (string arg in args) command.Append(' ').Append(Quote(arg));
            var start = new ProcessStartInfo(python, command.ToString());
            start.WorkingDirectory = folder;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.EnvironmentVariables["REIMBURSE_PACKAGED"] = "1";
            start.EnvironmentVariables["REIMBURSE_EXE"] = exe;
            if (String.IsNullOrWhiteSpace(start.EnvironmentVariables["REIMBURSE_DATA"]))
                start.EnvironmentVariables.Remove("REIMBURSE_DATA");
            using (var child = Process.Start(start))
            {
                child.WaitForExit();
                if (child.ExitCode == 0) return 0;
                if (child.ExitCode == 78) return 78; // desktop.app already displayed the specific startup error.
                throw new InvalidOperationException("内置报销服务异常退出（退出码 " + child.ExitCode +
                    "）。请完整解压发布目录，并检查 runtime 下的 Python 和 VC 运行库文件。");
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "报销台启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
