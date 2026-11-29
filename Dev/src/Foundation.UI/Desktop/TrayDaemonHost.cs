// @module: Foundation.UI.Desktop.TrayDaemonHost
// @purpose: Shared single-instance TrayDaemonHost managing system tray UI, busy badges, PidSafeLockfile zombie cleanup, and guaranteed teardown.
// @depends-on: System, System.Collections.Generic, System.Drawing, System.Runtime.InteropServices, System.Threading, System.Windows.Forms, Foundation.Core
// @exports: TrayMenuItemDescriptor, ITrayIconAdapter, HeadlessTrayIconAdapter, WinFormsTrayIconAdapter, TrayDaemonOptions, TrayDaemonHost

using System;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Foundation.Core;

namespace Foundation.UI.Desktop;

public sealed record TrayMenuItemDescriptor(
    string Id,
    string Label,
    Action? OnClick = null,
    bool IsSeparator = false,
    bool IsEnabled = true);

public interface ITrayIconAdapter : IDisposable
{
    string Tooltip { get; set; }
    bool Visible { get; set; }
    bool IsBusy { get; set; }
    Icon? Icon { get; set; }
    void SetMenuItems(IReadOnlyList<TrayMenuItemDescriptor> items);
    void ShowBalloonTip(string title, string text, int timeoutMs = 3000);
}

public sealed class HeadlessTrayIconAdapter : ITrayIconAdapter
{
    private readonly List<TrayMenuItemDescriptor> _menuItems = new();
    private string _tooltip = string.Empty;

    public string Tooltip
    {
        get => _tooltip;
        set => _tooltip = TrayIconBadgeHelper.ClampNotifyIconTooltip(value);
    }

    public bool Visible { get; set; }
    public bool IsBusy { get; set; }
    public Icon? Icon { get; set; }
    public bool IsDisposed { get; private set; }
    public IReadOnlyList<TrayMenuItemDescriptor> MenuItems => _menuItems;
    public (string Title, string Text, int TimeoutMs)? LastBalloonTip { get; private set; }

    public void SetMenuItems(IReadOnlyList<TrayMenuItemDescriptor> items)
    {
        _menuItems.Clear();
        if (items is not null) _menuItems.AddRange(items);
    }

    public void ShowBalloonTip(string title, string text, int timeoutMs = 3000) =>
        LastBalloonTip = (title ?? string.Empty, text ?? string.Empty, timeoutMs);

    public bool InvokeMenuItem(string id)
    {
        foreach (TrayMenuItemDescriptor item in _menuItems)
        {
            if (string.Equals(item.Id, id, StringComparison.Ordinal) && item.IsEnabled && !item.IsSeparator)
            {
                item.OnClick?.Invoke();
                return true;
            }
        }
        return false;
    }

    public void Dispose()
    {
        Visible = false;
        IsDisposed = true;
    }
}

public sealed class WinFormsTrayIconAdapter : ITrayIconAdapter
{
    private readonly NotifyIcon _notifyIcon = new();
    private ContextMenuStrip? _menuStrip;
    private bool _disposed;

    public string Tooltip
    {
        get => _notifyIcon.Text;
        set => _notifyIcon.Text = TrayIconBadgeHelper.ClampNotifyIconTooltip(value);
    }

    public bool Visible
    {
        get => !_disposed && _notifyIcon.Visible;
        set { if (!_disposed) _notifyIcon.Visible = value; }
    }

    public bool IsBusy { get; set; }

    public Icon? Icon
    {
        get => _notifyIcon.Icon;
        set => _notifyIcon.Icon = value;
    }

    public void SetMenuItems(IReadOnlyList<TrayMenuItemDescriptor> items)
    {
        if (_disposed) return;
        var next = new ContextMenuStrip();
        if (items is not null)
        {
            foreach (TrayMenuItemDescriptor d in items)
            {
                if (d.IsSeparator) { next.Items.Add(new ToolStripSeparator()); continue; }
                var tsmi = new ToolStripMenuItem(d.Label) { Enabled = d.IsEnabled, Name = d.Id };
                if (d.OnClick is not null) tsmi.Click += (_, _) => d.OnClick();
                next.Items.Add(tsmi);
            }
        }
        ContextMenuStrip? previous = _menuStrip;
        _menuStrip = next;
        _notifyIcon.ContextMenuStrip = next;
        previous?.Dispose();
    }

    public void ShowBalloonTip(string title, string text, int timeoutMs = 3000)
    {
        if (_disposed || !_notifyIcon.Visible) return;
        _notifyIcon.ShowBalloonTip(Math.Max(500, timeoutMs), title, text, ToolTipIcon.Info);
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _notifyIcon.Visible = false;
        _notifyIcon.ContextMenuStrip = null;
        _notifyIcon.Icon = null;
        _menuStrip?.Dispose();
        _menuStrip = null;
        _notifyIcon.Dispose();
    }
}

public sealed record TrayDaemonOptions
{
    public required string AppId { get; init; }
    public required string DisplayName { get; init; }
    public required string LockFilePath { get; init; }
    public TimeSpan HeartbeatInterval { get; init; } = TimeSpan.FromSeconds(60);
    public TimeSpan LeaseDuration { get; init; } = TimeSpan.FromMinutes(15);
    public Icon? BaseIcon { get; init; }
    public Color? BusyBadgeColor { get; init; }
    public bool SuppressNativeTrayWhenHeadless { get; init; } = true;
}

public sealed class TrayDaemonHost : IDisposable
{
    private readonly TrayDaemonOptions _options;
    private readonly ITrayIconAdapter _adapter;
    private readonly List<TrayMenuItemDescriptor> _menuItems = new();
    private readonly object _sync = new();
    private PidSafeLockfile? _lockHandle;
    private System.Threading.Timer? _heartbeatTimer;
    private Icon? _ownedBusyIcon;
    private IntPtr _ownedBusyHicon;
    private int _disposed;
    private bool _started;

    public TrayDaemonHost(
        TrayDaemonOptions options,
        ITrayIconAdapter? adapter = null,
        IReadOnlyList<TrayMenuItemDescriptor>? initialMenuItems = null)
    {
        ArgumentNullException.ThrowIfNull(options);
        ArgumentException.ThrowIfNullOrWhiteSpace(options.AppId);
        ArgumentException.ThrowIfNullOrWhiteSpace(options.DisplayName);
        ArgumentException.ThrowIfNullOrWhiteSpace(options.LockFilePath);

        _options = options;
        _adapter = adapter ?? (options.SuppressNativeTrayWhenHeadless && !Environment.UserInteractive
            ? new HeadlessTrayIconAdapter()
            : new WinFormsTrayIconAdapter());

        if (initialMenuItems is not null) _menuItems.AddRange(initialMenuItems);
    }

    public bool IsRunning => _started && _disposed == 0;
    public ITrayIconAdapter Adapter => _adapter;

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyIcon(IntPtr hIcon);

    public bool Start()
    {
        ObjectDisposedException.ThrowIf(_disposed != 0, this);
        lock (_sync)
        {
            if (_started) return true;
            if (!PidSafeLockfile.TryAcquire(
                _options.LockFilePath,
                _options.AppId,
                "tray-daemon",
                out PidSafeLockfile? handle,
                out _,
                _options.LeaseDuration) || handle is null)
            {
                return false;
            }

            _lockHandle = handle;
            _adapter.Tooltip = TrayIconBadgeHelper.ClampNotifyIconTooltip(_options.DisplayName);
            _adapter.Icon = _options.BaseIcon;
            _adapter.SetMenuItems(_menuItems);
            _adapter.Visible = true;
            _started = true;

            AppDomain.CurrentDomain.ProcessExit += OnProcessExit;
            Console.CancelKeyPress += OnCancelKeyPress;

            TimeSpan period = _options.HeartbeatInterval > TimeSpan.FromSeconds(1)
                ? _options.HeartbeatInterval
                : TimeSpan.FromSeconds(1);
            _heartbeatTimer = new System.Threading.Timer(static state => ((TrayDaemonHost)state!).RefreshHeartbeat(), this, period, period);
            return true;
        }
    }

    public void SetMenuItems(IReadOnlyList<TrayMenuItemDescriptor> items)
    {
        lock (_sync)
        {
            _menuItems.Clear();
            if (items is not null) _menuItems.AddRange(items);
            if (_started && _disposed == 0) _adapter.SetMenuItems(_menuItems);
        }
    }

    public void SetTooltip(string? tooltip)
    {
        string clamped = TrayIconBadgeHelper.ClampNotifyIconTooltip(tooltip);
        lock (_sync)
        {
            if (_disposed == 0 && !string.Equals(_adapter.Tooltip, clamped, StringComparison.Ordinal))
            {
                _adapter.Tooltip = clamped;
            }
        }
    }

    public void SetBusy(bool busy)
    {
        lock (_sync)
        {
            if (_disposed != 0) return;
            if (_adapter.IsBusy == busy && (!busy || _ownedBusyIcon is not null || _options.BaseIcon is null))
            {
                return;
            }
            _adapter.IsBusy = busy;
            if (busy && _options.BaseIcon is not null)
            {
                if (_ownedBusyIcon is null)
                {
                    Icon? badgeIcon = TrayIconBadgeHelper.CreateBusyBadgeIcon(_options.BaseIcon, _options.BusyBadgeColor);
                    if (badgeIcon is not null)
                    {
                        _ownedBusyIcon = badgeIcon;
                        _ownedBusyHicon = badgeIcon.Handle;
                    }
                }
                if (_ownedBusyIcon is not null)
                {
                    _adapter.Icon = _ownedBusyIcon;
                    return;
                }
            }
            _adapter.Icon = _options.BaseIcon;
        }
    }

    public void RefreshHeartbeat()
    {
        lock (_sync)
        {
            if (_disposed == 0 && _started) _lockHandle?.RefreshHeartbeat(_options.LeaseDuration);
        }
    }

    public void Stop() => Dispose();

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        AppDomain.CurrentDomain.ProcessExit -= OnProcessExit;
        Console.CancelKeyPress -= OnCancelKeyPress;

        lock (_sync)
        {
            _started = false;
            _heartbeatTimer?.Dispose();
            _heartbeatTimer = null;
            ReleaseOwnedBusyIcon();
            _adapter.Visible = false;
            _adapter.Dispose();
            _lockHandle?.Dispose();
            _lockHandle = null;
        }
    }

    private void ReleaseOwnedBusyIcon()
    {
        _adapter.Icon = _options.BaseIcon;
        _ownedBusyIcon?.Dispose();
        _ownedBusyIcon = null;
        if (_ownedBusyHicon != IntPtr.Zero)
        {
            DestroyIcon(_ownedBusyHicon);
            _ownedBusyHicon = IntPtr.Zero;
        }
    }

    private void OnProcessExit(object? sender, EventArgs e) => Dispose();

    private void OnCancelKeyPress(object? sender, ConsoleCancelEventArgs e)
    {
        e.Cancel = false;
        Dispose();
    }
}
