"""无边框 WinForms 窗口使用当前屏幕的工作区，不占用任务栏。"""

import sys


def use_work_area(window) -> None:
    if sys.platform != 'win32':
        return
    from System import Action
    from System.Drawing import Rectangle
    from System.Windows.Forms import FormWindowState, Screen

    form = window.native

    def update(*_):
        if form.IsDisposed or form.WindowState != FormWindowState.Normal:
            return
        screen = Screen.FromControl(form)
        work, bounds = screen.WorkingArea, screen.Bounds
        # WM_GETMINMAXINFO 使用相对于显示器原点的像素，包含左侧/顶部任务栏偏移。
        rect = Rectangle(work.Left - bounds.Left, work.Top - bounds.Top, work.Width, work.Height)
        if not form.MaximizedBounds.Equals(rect):
            form.MaximizedBounds = rect

    def attach():
        update()
        form.LocationChanged += update
        form.ResizeEnd += update

    if form.InvokeRequired:
        form.Invoke(Action(attach))
    else:
        attach()
