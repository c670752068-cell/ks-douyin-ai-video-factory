using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Threading;
using System.Windows.Forms;

namespace KsVideoFactoryLauncher
{
    static class Program
    {
        private static Process _backendProc = null;
        private static NotifyIcon _trayIcon = null;
        private static readonly string Port = "7865";
        private static readonly string AppUrl = "http://127.0.0.1:7865";
        private static string _baseDir = "";

        [STAThread]
        static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            _baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');

            bool createdNew;
            using (Mutex mutex = new Mutex(true, "KsDouyinAiVideoFactory_SingleInstance", out createdNew))
            {
                if (!createdNew)
                {
                    OpenDesktopWindow();
                    return;
                }

                if (!IsServerAlive())
                {
                    if (!StartBackendProcess())
                    {
                        MessageBox.Show(
                            "未找到 Python 3 运行环境，请确认已安装 Python 3.10+ 并加入系统 PATH。",
                            "抖音快手 AI 带货视频工厂",
                            MessageBoxButtons.OK,
                            MessageBoxIcon.Error
                        );
                        return;
                    }

                    // Wait up to 12 seconds for FastAPI server to accept connections
                    for (int i = 0; i < 40; i++)
                    {
                        if (IsServerAlive()) break;
                        Thread.Sleep(300);
                    }
                }

                SetupTrayIcon();
                OpenDesktopWindow();
                Application.Run();
            }
        }

        private static bool IsServerAlive()
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(AppUrl + "/api/env");
                req.Timeout = 800;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                {
                    return resp.StatusCode == HttpStatusCode.OK;
                }
            }
            catch
            {
                return false;
            }
        }

        private static string FindPythonExe()
        {
            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string[] candidates = new string[]
            {
                Path.Combine(localApp, @"Programs\Python\Python312\python.exe"),
                Path.Combine(localApp, @"Programs\Python\Python311\python.exe"),
                Path.Combine(localApp, @"Programs\Python\Python310\python.exe"),
                "python.exe"
            };

            foreach (string c in candidates)
            {
                if (c == "python.exe" || File.Exists(c))
                {
                    try
                    {
                        ProcessStartInfo psi = new ProcessStartInfo(c, "--version")
                        {
                            CreateNoWindow = true,
                            UseShellExecute = false,
                            RedirectStandardOutput = true,
                            RedirectStandardError = true
                        };
                        using (Process p = Process.Start(psi))
                        {
                            p.WaitForExit(2000);
                            if (p.ExitCode == 0) return c;
                        }
                    }
                    catch { }
                }
            }
            return null;
        }

        private static bool StartBackendProcess()
        {
            string pyExe = FindPythonExe();
            string appPy = Path.Combine(_baseDir, "app.py");
            if (pyExe == null || !File.Exists(appPy)) return false;

            string logDir = Path.Combine(_baseDir, "logs");
            Directory.CreateDirectory(logDir);
            string logFile = Path.Combine(logDir, "backend.log");

            ProcessStartInfo psi = new ProcessStartInfo
            {
                FileName = pyExe,
                Arguments = "\"" + appPy + "\"",
                WorkingDirectory = _baseDir,
                CreateNoWindow = true,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            };
            psi.EnvironmentVariables["NO_BROWSER"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";

            _backendProc = new Process { StartInfo = psi };
            _backendProc.OutputDataReceived += (s, e) => { if (e.Data != null) AppendLog(logFile, e.Data); };
            _backendProc.ErrorDataReceived += (s, e) => { if (e.Data != null) AppendLog(logFile, e.Data); };
            _backendProc.Start();
            _backendProc.BeginOutputReadLine();
            _backendProc.BeginErrorReadLine();
            return true;
        }

        private static void AppendLog(string path, string line)
        {
            try { File.AppendAllText(path, line + Environment.NewLine); } catch { }
        }

        private static void OpenDesktopWindow()
        {
            string[] edgePaths = new string[]
            {
                @"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                @"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
            };

            foreach (string edge in edgePaths)
            {
                if (File.Exists(edge))
                {
                    Process.Start(new ProcessStartInfo
                    {
                        FileName = edge,
                        Arguments = "--app=" + AppUrl + " --window-size=1440,920",
                        UseShellExecute = true
                    });
                    return;
                }
            }

            Process.Start(new ProcessStartInfo { FileName = AppUrl, UseShellExecute = true });
        }

        private static void SetupTrayIcon()
        {
            Icon ico = SystemIcons.Application;
            try
            {
                ico = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            }
            catch { }

            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Items.Add("🎬 打开带货 AI 工作台界面", null, (s, e) => OpenDesktopWindow());
            menu.Items.Add("📂 打开默认素材工作文件夹", null, (s, e) =>
            {
                string workDir = Path.Combine(_baseDir, @"workspace\input");
                Directory.CreateDirectory(workDir);
                Process.Start("explorer.exe", "\"" + workDir + "\"");
            });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("❌ 退出软件并关闭后台引擎", null, (s, e) => ExitApplication());

            _trayIcon = new NotifyIcon
            {
                Icon = ico,
                Text = "抖音快手 AI 带货视频全自动工厂 (双击打开主界面)",
                ContextMenuStrip = menu,
                Visible = true
            };
            _trayIcon.DoubleClick += (s, e) => OpenDesktopWindow();
            _trayIcon.ShowBalloonTip(2500, "抖音快手 AI 带货视频工厂", "后台引擎已在右下角托盘运行，双击图标可随时唤出界面。", ToolTipIcon.Info);
        }

        private static void ExitApplication()
        {
            if (_trayIcon != null)
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            try
            {
                if (_backendProc != null && !_backendProc.HasExited)
                {
                    _backendProc.Kill();
                }
            }
            catch { }
            Application.Exit();
        }
    }
}
