using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

namespace KsVideoFactoryLauncher
{
    static class Program
    {
        private static Process _backendProc = null;
        private static NotifyIcon _trayIcon = null;
        private static readonly string AppUrl = "http://127.0.0.1:7865";
        private const string DirectProxyUrl = "http://127.0.0.1:17897";
        private const string WebView2Version = "1.0.4443.33";
        private static string _baseDir = "";
        private static Action _openWindow = null;
        private static Action _closeWindow = null;
        private static EventWaitHandle _showEvent = null;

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

        private const string ShowEventName = "KsDouyinAiVideoFactory_ShowWindow";

        [STAThread]
        static void Main()
        {
            // 窗口组件（WebView2）打包在 exe 里，用到时再取出来，软件文件夹不用多放文件
            AppDomain.CurrentDomain.AssemblyResolve += ResolveEmbedded;

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            _baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');

            bool createdNew;
            using (Mutex mutex = new Mutex(true, "KsDouyinAiVideoFactory_SingleInstance", out createdNew))
            {
                if (!createdNew)
                {
                    // 新版已在运行：让它把窗口显示出来
                    EventWaitHandle running;
                    if (EventWaitHandle.TryOpenExisting(ShowEventName, out running))
                    {
                        using (running) running.Set();
                        return;
                    }
                    // 旧版（网页窗口）还在托盘里：关掉旧的启动程序再接管，后台引擎和正在做的视频不受影响
                    CloseOldLaunchers();
                    try { if (!mutex.WaitOne(6000)) return; }
                    catch (AbandonedMutexException) { }
                }

                // 一拿到运行权就登记，之后再双击图标都只会把这个窗口叫出来
                using (_showEvent = new EventWaitHandle(false, EventResetMode.AutoReset, ShowEventName))
                {
                    if (NativeWindowAvailable()) RunNative();
                    else RunEdgeFallback();
                }
                try { mutex.ReleaseMutex(); } catch { }
            }
        }

        private static Assembly ResolveEmbedded(object sender, ResolveEventArgs args)
        {
            string name = new AssemblyName(args.Name).Name + ".dll";
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
            {
                if (s == null) return null;
                byte[] buf = new byte[s.Length];
                int off = 0, n;
                while (off < buf.Length && (n = s.Read(buf, off, buf.Length - off)) > 0) off += n;
                return Assembly.Load(buf);
            }
        }

        private static void CloseOldLaunchers()
        {
            Process me = Process.GetCurrentProcess();
            foreach (Process p in Process.GetProcessesByName(me.ProcessName))
            {
                try { if (p.Id != me.Id) { p.Kill(); p.WaitForExit(3000); } } catch { }
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static bool NativeWindowAvailable()
        {
            try
            {
                string arch = Environment.Is64BitProcess ? "x64" : "x86";
                string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"DaihuoFacaishuAI\webview2-" + WebView2Version + "-" + arch);
                string dll = Path.Combine(dir, "WebView2Loader.dll");
                using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("WebView2Loader." + arch + ".dll"))
                {
                    if (!File.Exists(dll) || new FileInfo(dll).Length != s.Length)
                    {
                        Directory.CreateDirectory(dir);
                        using (FileStream f = File.Create(dll)) s.CopyTo(f);
                    }
                }
                CoreWebView2Environment.SetLoaderDllFolderPath(dir);
                return !string.IsNullOrEmpty(CoreWebView2Environment.GetAvailableBrowserVersionString());
            }
            catch { return false; }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static void RunNative()
        {
            MainWindow win = new MainWindow(AppUrl,
                "--proxy-server=" + DirectProxyUrl + " --force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                _baseDir, AppIcon(), WaitForBackend);
            _openWindow = win.ShowFromTray;
            _closeWindow = win.CloseForExit;
            bool told = false;
            win.HiddenToTray += () =>
            {
                if (told) return;
                told = true;
                _trayIcon.ShowBalloonTip(2500, "带货发财树 AI", "软件还在右下角运行，正在做的视频不会停。要彻底退出，请右键这个图标。", ToolTipIcon.Info);
            };
            SetupTrayIcon();
            win.Show();
            ListenForSecondLaunch(() => win.BeginInvoke(new Action(win.ShowFromTray)));
            Application.Run();
        }

        private static void ListenForSecondLaunch(Action show)
        {
            Thread t = new Thread(() =>
            {
                while (true)
                {
                    try { _showEvent.WaitOne(); } catch (ObjectDisposedException) { return; }
                    try { show(); } catch { }
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        // 电脑上没有 WebView2 组件时（很少见），继续用原来的 Edge 窗口
        private static void RunEdgeFallback()
        {
            if (!EnsureBackendAlive()) return;
            _openWindow = () => { if (EnsureBackendAlive()) OpenDesktopWindow(); };
            SetupTrayIcon();
            ListenForSecondLaunch(_openWindow);
            OpenDesktopWindow();
            Application.Run();
        }

        private static bool WaitForBackend()
        {
            if (IsServerAlive()) return true;
            if (!StartBackendProcess()) return false;
            for (int i = 0; i < 120; i++)
            {
                if (IsServerAlive()) return true;
                if (_backendProc != null && _backendProc.HasExited) return IsServerAlive();
                Thread.Sleep(300);
            }
            return false;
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
            catch (WebException ex)
            {
                return ex.Response != null; // 后台有回应就算启动了，具体错误由界面显示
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

        private static string EnsureLightUiProfile()
        {
            string uiProfile = Path.Combine(_baseDir, @"workspace\ui_profile_v3");
            Directory.CreateDirectory(uiProfile);
            return uiProfile;
        }

        private static void ApplyLightTitleBarAsync(int posX, int posY, int winW, int winH)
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
                            int darkMode = 0;
                            int captionColor = 0x00FFFFFF; // COLORREF BGR for #FFFFFF (matches Stitch 3.0 light header!)
                            int borderColor = 0x00E5E3E0;  // COLORREF BGR for #E0E3E5 subtle light border
                            int textColor = 0x001E1C19;    // COLORREF BGR for #191C1E crisp dark title text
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

            string uiProfile = EnsureLightUiProfile();
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int winW = Math.Min(1280, Math.Max(1100, wa.Width - 40));
            int winH = Math.Min(760, Math.Max(680, wa.Height - 36));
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
                            " --no-first-run --no-default-browser-check" +
                            " --window-size=" + winW + "," + winH +
                            " --window-position=" + posX + "," + posY,
                        UseShellExecute = true
                    });
                    ApplyLightTitleBarAsync(posX, posY, winW, winH);
                    return;
                }
            }

            Process.Start(new ProcessStartInfo { FileName = AppUrl, UseShellExecute = true });
        }

        private static Icon AppIcon()
        {
            try { return Icon.ExtractAssociatedIcon(Application.ExecutablePath); }
            catch { return SystemIcons.Application; }
        }

        private static void SetupTrayIcon()
        {
            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Items.Add("打开主窗口", null, (s, e) => _openWindow());
            menu.Items.Add("打开默认素材文件夹", null, (s, e) =>
            {
                string workDir = Path.Combine(_baseDir, @"workspace\input");
                Directory.CreateDirectory(workDir);
                Process.Start("explorer.exe", "\"" + workDir + "\"");
            });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("退出软件", null, (s, e) => ExitApplication());

            _trayIcon = new NotifyIcon
            {
                Icon = AppIcon(),
                Text = "带货发财树 AI（双击打开）",
                ContextMenuStrip = menu,
                Visible = true
            };
            _trayIcon.DoubleClick += (s, e) => _openWindow();
        }

        private static void ExitApplication()
        {
            if (_trayIcon != null)
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            if (_closeWindow != null) try { _closeWindow(); } catch { }
            // 软件内更新后后台会换成新进程，所以先请它自己退出，再兜底结束自己启动的那个
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(AppUrl + "/api/shutdown");
                req.Method = "POST";
                req.ContentLength = 0;
                req.Timeout = 1500;
                using (req.GetResponse()) { }
                if (_backendProc != null) _backendProc.WaitForExit(2000);
            }
            catch { }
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
