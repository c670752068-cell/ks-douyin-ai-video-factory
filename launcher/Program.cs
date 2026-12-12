using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace KsVideoFactoryLauncher
{
    static class Program
    {
        private static Process _backendProc = null;
        private static NotifyIcon _trayIcon = null;
        private static readonly string AppUrl = "http://127.0.0.1:7865";
        private const string DirectProxyUrl = "http://127.0.0.1:17897";
        private static string _baseDir = "";

        private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll")]
        private static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);

        [STAThread]
        static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            _baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');

            bool createdNew;
            using (Mutex mutex = new Mutex(true, "KsDouyinAiVideoFactory_SingleInstance", out createdNew))
            {
                if (!EnsureBackendAlive())
                {
                    return;
                }

                if (!createdNew)
                {
                    OpenDesktopWindow();
                    return;
                }

                SetupTrayIcon();
                OpenDesktopWindow();
                Application.Run();
            }
        }

        private static bool EnsureBackendAlive()
        {
            if (IsServerAlive()) return true;
            if (!StartBackendProcess())
            {
                MessageBox.Show(
                    "未找到 Python 3 运行环境，请确认已安装 Python 3.10+ 并加入系统 PATH。",
                    "带货发财树 AI",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return false;
            }
            for (int i = 0; i < 45; i++)
            {
                if (IsServerAlive()) return true;
                Thread.Sleep(300);
            }
            return IsServerAlive();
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
            psi.EnvironmentVariables["KS_FACTORY_DIRECT_PROXY"] = DirectProxyUrl;
            psi.EnvironmentVariables["HTTP_PROXY"] = DirectProxyUrl;
            psi.EnvironmentVariables["HTTPS_PROXY"] = DirectProxyUrl;
            psi.EnvironmentVariables["ALL_PROXY"] = DirectProxyUrl;
            psi.EnvironmentVariables["NO_PROXY"] = "localhost,127.0.0.1,::1";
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

        private static string EnsureDarkUiProfile()
        {
            string uiProfile = Path.Combine(_baseDir, @"workspace\ui_profile");
            string defaultDir = Path.Combine(uiProfile, "Default");
            Directory.CreateDirectory(defaultDir);

            // Seed dark obsidian browser frame preferences (#111319) on first creation so Edge titlebar blends seamlessly!
            string prefPath = Path.Combine(defaultDir, "Preferences");
            if (!File.Exists(prefPath))
            {
                string darkPrefs =
                    "{\"browser\":{\"theme\":{\"color_scheme2\":2,\"user_color2\":-15658215,\"is_grayscale2\":false}}," +
                    "\"extensions\":{\"theme\":{\"use_system\":false}}," +
                    "\"edge\":{\"dark_mode\":true}}";
                try { File.WriteAllText(prefPath, darkPrefs, new UTF8Encoding(false)); } catch { }
            }
            return uiProfile;
        }

        private static void ApplyDarkTitleBarAsync(int posX, int posY, int winW, int winH)
        {
            Thread t = new Thread(() =>
            {
                bool resized = false;
                for (int attempt = 0; attempt < 20; attempt++)
                {
                    Thread.Sleep(250);
                    bool applied = false;
                    EnumWindows((hWnd, lParam) =>
                    {
                        if (!IsWindowVisible(hWnd)) return true;
                        StringBuilder sb = new StringBuilder(256);
                        GetWindowText(hWnd, sb, 256);
                        string title = sb.ToString();
                        if (title.Contains("带货发财树") || title.Contains("127.0.0.1:7865"))
                        {
                            int darkMode = 1;
                            int captionColor = 0x00191311; // COLORREF BGR for #111319 (matches studio-chrome header 1:1!)
                            int borderColor = 0x003C2E28;  // COLORREF BGR for #282E3C hairline border
                            int textColor = 0x00F9F5F1;    // COLORREF BGR for #F1F5F9 crisp off-white title text
                            try
                            {
                                DwmSetWindowAttribute(hWnd, 20, ref darkMode, sizeof(int));      // DWMWA_USE_IMMERSIVE_DARK_MODE
                                DwmSetWindowAttribute(hWnd, 34, ref borderColor, sizeof(int));   // DWMWA_BORDER_COLOR
                                DwmSetWindowAttribute(hWnd, 35, ref captionColor, sizeof(int));  // DWMWA_CAPTION_COLOR
                                DwmSetWindowAttribute(hWnd, 36, ref textColor, sizeof(int));     // DWMWA_TEXT_COLOR
                                if (!resized)
                                {
                                    MoveWindow(hWnd, posX, posY, winW, winH, true);
                                    resized = true;
                                }
                                applied = true;
                            }
                            catch { }
                        }
                        return true;
                    }, IntPtr.Zero);
                    if (applied && attempt >= 4) break;
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private static void OpenDesktopWindow()
        {
            string[] edgePaths = new string[]
            {
                @"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                @"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
            };

            string uiProfile = EnsureDarkUiProfile();
            int winW = 1160;
            int winH = 700;
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int posX = Math.Max(0, wa.Left + (wa.Width - winW) / 2);
            int posY = Math.Max(0, wa.Top + (wa.Height - winH) / 2);

            foreach (string edge in edgePaths)
            {
                if (File.Exists(edge))
                {
                    Process.Start(new ProcessStartInfo
                    {
                        FileName = edge,
                        Arguments = "--app=" + AppUrl +
                            " --user-data-dir=\"" + uiProfile + "\"" +
                            " --proxy-server=" + DirectProxyUrl +
                            " --force-webrtc-ip-handling-policy=disable_non_proxied_udp" +
                            " --force-dark-mode --no-first-run --no-default-browser-check" +
                            " --window-size=" + winW + "," + winH +
                            " --window-position=" + posX + "," + posY,
                        UseShellExecute = true
                    });
                    ApplyDarkTitleBarAsync(posX, posY, winW, winH);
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
            menu.Items.Add("🎬 打开带货 AI 工作台界面", null, (s, e) => { if (EnsureBackendAlive()) OpenDesktopWindow(); });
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
                Text = "带货发财树 AI · 抖音快手电商短视频工作台 (双击打开主界面)",
                ContextMenuStrip = menu,
                Visible = true
            };
            _trayIcon.DoubleClick += (s, e) => OpenDesktopWindow();
            _trayIcon.ShowBalloonTip(2500, "带货发财树 AI", "后台引擎已在右下角托盘运行，双击图标可随时唤出界面。", ToolTipIcon.Info);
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
