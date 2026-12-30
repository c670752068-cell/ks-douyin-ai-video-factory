using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace KsVideoFactoryLauncher
{
    /// <summary>
    /// 软件自己的主窗口：界面用系统自带的 WebView2 组件显示，不再打开 Edge 浏览器。
    /// 页面加载成功后由页面自己画标题栏；加载失败时保留系统标题栏，保证随时能关掉窗口。
    /// </summary>
    sealed class MainWindow : Form
    {
        private const int WM_NCCALCSIZE = 0x0083;
        private const int WM_WINDOWPOSCHANGED = 0x0047;
        private const int SM_CYSIZEFRAME = 33;
        private const int SM_CXPADDEDBORDER = 92;
        private const uint SWP_FRAME = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020; // 只刷新边框

        [StructLayout(LayoutKind.Sequential)]
        private struct RECT { public int Left, Top, Right, Bottom; }

        [StructLayout(LayoutKind.Sequential)]
        private struct WINDOWPLACEMENT { public int Length, Flags, ShowCmd, MinX, MinY, MaxX, MaxY; public RECT Normal; }

        [DllImport("user32.dll")]
        private static extern bool GetWindowPlacement(IntPtr hWnd, ref WINDOWPLACEMENT p);

        [DllImport("user32.dll")]
        private static extern int GetSystemMetrics(int index);

        [DllImport("user32.dll")]
        private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);

        private readonly string _appUrl;
        private readonly string _browserArgs;
        private readonly string _dataDir;
        private readonly string _boundsFile;
        private readonly Func<bool> _ensureBackend;
        private readonly Panel _splash;
        private readonly Label _splashText;
        private readonly Button _retry;
        private WebView2 _web;
        private bool _customFrame;
        private bool _dragSupported;
        private bool _allowClose;
        private bool _systemMoving;

        public event Action HiddenToTray;

        public MainWindow(string appUrl, string browserArgs, string baseDir, Icon icon, Func<bool> ensureBackend)
        {
            _appUrl = appUrl;
            _browserArgs = browserArgs;
            _dataDir = Path.Combine(baseDir, @"workspace\ui_window");
            _boundsFile = Path.Combine(_dataDir, "window.txt");
            _ensureBackend = ensureBackend;

            Text = "带货发财树 AI";
            Icon = icon;
            BackColor = Color.White;
            StartPosition = FormStartPosition.Manual;
            float scale;
            using (Graphics g = CreateGraphics()) scale = g.DpiX / 96f;
            MinimumSize = new Size((int)(1080 * scale), (int)(660 * scale));
            RestoreBounds2(scale);

            _splash = new Panel { Dock = DockStyle.Fill, BackColor = Color.White };
            PictureBox logo = new PictureBox
            {
                Size = new Size((int)(88 * scale), (int)(88 * scale)),
                SizeMode = PictureBoxSizeMode.Zoom,
                Image = LogoBitmap(icon)
            };
            _splashText = new Label
            {
                AutoSize = false,
                Size = new Size((int)(520 * scale), (int)(60 * scale)),
                TextAlign = ContentAlignment.MiddleCenter,
                Font = new Font("Microsoft YaHei UI", 11f),
                ForeColor = Color.FromArgb(92, 102, 98),
                Text = "正在启动…"
            };
            _retry = new Button
            {
                Size = new Size((int)(120 * scale), (int)(34 * scale)),
                Font = new Font("Microsoft YaHei UI", 9.5f),
                Text = "重试",
                Visible = false
            };
            _retry.Click += (s, e) => Boot();
            _splash.Controls.Add(logo);
            _splash.Controls.Add(_splashText);
            _splash.Controls.Add(_retry);
            _splash.Resize += (s, e) =>
            {
                int cx = _splash.ClientSize.Width / 2, cy = _splash.ClientSize.Height / 2;
                logo.Location = new Point(cx - logo.Width / 2, cy - logo.Height);
                _splashText.Location = new Point(cx - _splashText.Width / 2, cy + (int)(8 * scale));
                _retry.Location = new Point(cx - _retry.Width / 2, _splashText.Bottom + (int)(8 * scale));
            };
            Controls.Add(_splash);
            Shown += (s, e) => Boot();
        }

        private static Bitmap LogoBitmap(Icon icon)
        {
            try { using (Icon big = new Icon(icon, 256, 256)) return big.ToBitmap(); }
            catch { return icon.ToBitmap(); }
        }

        // ---------- 启动 ----------
        private void Boot()
        {
            _retry.Visible = false;
            _splashText.Text = "正在启动…";
            Thread t = new Thread(() =>
            {
                bool ok = false;
                try { ok = _ensureBackend(); } catch { }
                try { BeginInvoke(new Action(() => { if (ok) LoadPage(); else ShowError("后台没有启动成功。请确认已安装 Python 3.10 以上版本，\n再点「重试」；详细原因在软件文件夹的 logs\\backend.log。"); })); }
                catch { }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void ShowError(string msg)
        {
            SetCustomFrame(false);
            if (_web != null) _web.Visible = false;
            _splash.Visible = true;
            _splash.BringToFront();
            _splashText.Text = msg;
            _retry.Visible = true;
        }

        private async void LoadPage()
        {
            WebView2 created = null;
            try
            {
                if (_web == null)
                {
                    Directory.CreateDirectory(_dataDir);
                    WebView2 web = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.White };
                    created = web;
                    Controls.Add(web);
                    web.SendToBack();
                    CoreWebView2EnvironmentOptions opt = new CoreWebView2EnvironmentOptions(_browserArgs, "zh-CN");
                    CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, _dataDir, opt);
                    await web.EnsureCoreWebView2Async(env);
                    CoreWebView2Settings st = web.CoreWebView2.Settings;
                    st.AreDevToolsEnabled = false;
                    st.IsStatusBarEnabled = false;
                    st.IsZoomControlEnabled = false;
                    st.IsSwipeNavigationEnabled = false;
                    st.AreBrowserAcceleratorKeysEnabled = false;
                    st.IsPasswordAutosaveEnabled = false;
                    st.IsGeneralAutofillEnabled = false;
                    st.AreDefaultScriptDialogsEnabled = false;
                    web.CoreWebView2.ScriptDialogOpening += OnScriptDialog;
                    try { st.IsNonClientRegionSupportEnabled = true; _dragSupported = true; } catch { }
                    web.CoreWebView2.ContextMenuRequested += OnContextMenu;
                    web.CoreWebView2.NewWindowRequested += (s, e) => { e.Handled = true; OpenExternal(e.Uri); };
                    web.CoreWebView2.NavigationStarting += (s, e) =>
                    {
                        if (e.Uri.StartsWith(_appUrl, StringComparison.OrdinalIgnoreCase) || e.Uri.StartsWith("blob:") || e.Uri.StartsWith("data:")) return;
                        e.Cancel = true;
                        OpenExternal(e.Uri);
                    };
                    web.CoreWebView2.WebMessageReceived += OnWebMessage;
                    web.CoreWebView2.NavigationCompleted += (s, e) =>
                    {
                        if (e.IsSuccess) { _web.Visible = true; _splash.Visible = false; _web.Focus(); }
                        else if (e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled) ShowError("界面没有加载出来，请点「重试」。");
                    };
                    web.CoreWebView2.ProcessFailed += (s, e) =>
                    {
                        if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited) web.CoreWebView2.Reload();
                    };
                    _web = web;
                }
                _web.CoreWebView2.Navigate(_appUrl + "/");
            }
            catch (Exception ex)
            {
                if (_web == null && created != null) { Controls.Remove(created); created.Dispose(); }
                ShowError("窗口组件启动失败：" + ex.Message);
            }
        }

        // 页面里的确认框用系统对话框显示，不出现「127.0.0.1 显示」这种网页提示
        private void OnScriptDialog(object sender, CoreWebView2ScriptDialogOpeningEventArgs e)
        {
            CoreWebView2Deferral wait = e.GetDeferral();
            BeginInvoke(new Action(() =>
            {
                try
                {
                    if (e.Kind == CoreWebView2ScriptDialogKind.Alert)
                        MessageBox.Show(this, e.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Information);
                    else if (e.Kind == CoreWebView2ScriptDialogKind.Confirm)
                    {
                        if (MessageBox.Show(this, e.Message, Text, MessageBoxButtons.OKCancel, MessageBoxIcon.Question) == DialogResult.OK) e.Accept();
                    }
                    else e.Accept();
                }
                finally { wait.Complete(); }
            }));
        }

        private static void OpenExternal(string uri)
        {
            if (uri == null || !(uri.StartsWith("https://") || uri.StartsWith("http://"))) return;
            try { Process.Start(new ProcessStartInfo { FileName = uri, UseShellExecute = true }); } catch { }
        }

        // 右键菜单：只在输入框和选中文字时保留复制、粘贴，其余网页菜单全部去掉
        private void OnContextMenu(object sender, CoreWebView2ContextMenuRequestedEventArgs e)
        {
            if (!e.ContextMenuTarget.IsEditable && !e.ContextMenuTarget.HasSelection) { e.Handled = true; return; }
            for (int i = e.MenuItems.Count - 1; i >= 0; i--)
            {
                string n = e.MenuItems[i].Name;
                if (n != "cut" && n != "copy" && n != "paste" && n != "selectAll" && n != "undo") e.MenuItems.RemoveAt(i);
            }
            if (e.MenuItems.Count == 0) e.Handled = true;
        }

        private void OnWebMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            string msg;
            try { msg = e.TryGetWebMessageAsString(); } catch { return; }
            switch (msg)
            {
                case "frame": if (_dragSupported) SetCustomFrame(true); break;
                case "min": WindowState = FormWindowState.Minimized; break;
                case "max": WindowState = WindowState == FormWindowState.Maximized ? FormWindowState.Normal : FormWindowState.Maximized; break;
                case "close": Close(); break;
            }
        }

        // ---------- 自绘标题栏 ----------
        private void SetCustomFrame(bool on)
        {
            if (_customFrame != on)
            {
                _customFrame = on;
                SetWindowPos(Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_FRAME);
            }
            NotifyState();
        }

        private void NotifyState()
        {
            if (_web == null || _web.CoreWebView2 == null) return;
            try { _web.CoreWebView2.PostWebMessageAsString((_customFrame ? "frame:" : "plain:") + (WindowState == FormWindowState.Maximized ? "max" : "normal")); } catch { }
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == WM_NCCALCSIZE && m.WParam != IntPtr.Zero && _customFrame)
            {
                RECT before = (RECT)Marshal.PtrToStructure(m.LParam, typeof(RECT));
                base.WndProc(ref m);
                RECT after = (RECT)Marshal.PtrToStructure(m.LParam, typeof(RECT));
                after.Top = before.Top;
                if (WindowState == FormWindowState.Maximized)
                    after.Top += GetSystemMetrics(SM_CYSIZEFRAME) + GetSystemMetrics(SM_CXPADDEDBORDER);
                Marshal.StructureToPtr(after, m.LParam, false);
                m.Result = IntPtr.Zero;
                return;
            }
            if (m.Msg == WM_WINDOWPOSCHANGED && _customFrame)
            {
                _systemMoving = true;
                try { base.WndProc(ref m); } finally { _systemMoving = false; }
                return;
            }
            base.WndProc(ref m);
        }

        // 还原窗口时 WinForms 会按系统标题栏重算大小，每次多出一截；大小以系统已经摆好的为准
        protected override void SetBoundsCore(int x, int y, int width, int height, BoundsSpecified specified)
        {
            if (_systemMoving) return;
            base.SetBoundsCore(x, y, width, height, specified);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            int white = 0x00FFFFFF, border = 0x00D5DAD7, text = 0x001D1F1B, light = 0;
            try
            {
                DwmSetWindowAttribute(Handle, 20, ref light, 4);
                DwmSetWindowAttribute(Handle, 34, ref border, 4);
                DwmSetWindowAttribute(Handle, 35, ref white, 4);
                DwmSetWindowAttribute(Handle, 36, ref text, 4);
            }
            catch { }
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            NotifyState();
        }

        // ---------- 显示、关闭、记住窗口位置 ----------
        public void ShowFromTray()
        {
            Show();
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
        }

        public void CloseForExit()
        {
            _allowClose = true;
            Close();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            SaveBounds();
            if (!_allowClose && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                if (HiddenToTray != null) HiddenToTray();
                return;
            }
            base.OnFormClosing(e);
        }

        private void SaveBounds()
        {
            try
            {
                Directory.CreateDirectory(_dataDir);
                Rectangle r = Bounds;
                if (WindowState != FormWindowState.Normal)
                {
                    WINDOWPLACEMENT wp = new WINDOWPLACEMENT();
                    wp.Length = Marshal.SizeOf(typeof(WINDOWPLACEMENT));
                    if (!GetWindowPlacement(Handle, ref wp)) return;
                    r = Rectangle.FromLTRB(wp.Normal.Left, wp.Normal.Top, wp.Normal.Right, wp.Normal.Bottom);
                }
                File.WriteAllText(_boundsFile, r.X + "," + r.Y + "," + r.Width + "," + r.Height + "," + (WindowState == FormWindowState.Maximized ? 1 : 0));
            }
            catch { }
        }

        private void RestoreBounds2(float scale)
        {
            try
            {
                string[] p = File.ReadAllText(_boundsFile).Split(',');
                Rectangle r = new Rectangle(int.Parse(p[0]), int.Parse(p[1]), int.Parse(p[2]), int.Parse(p[3]));
                foreach (Screen sc in Screen.AllScreens)
                {
                    Rectangle hit = Rectangle.Intersect(sc.WorkingArea, r);
                    if (hit.Width > 200 && hit.Height > 200)
                    {
                        Bounds = r;
                        if (p.Length > 4 && p[4] == "1") WindowState = FormWindowState.Maximized;
                        return;
                    }
                }
            }
            catch { }
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int w = Math.Min(wa.Width, (int)(1360 * scale)), h = Math.Min(wa.Height, (int)(840 * scale));
            Bounds = new Rectangle(wa.Left + (wa.Width - w) / 2, wa.Top + (wa.Height - h) / 2, w, h);
        }
    }
}
