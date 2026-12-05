"""Windows notification icon. Only Tk's thread operates the panel."""
import queue
import threading
import uuid

import win32api
import win32con as wc
import win32gui as gui


class TrayIcon:
    def __init__(self, root, restore, quit_panel):
        self.root = root
        self.actions = {"restore":restore, "quit":quit_panel}
        self.events = queue.SimpleQueue()
        self.ready = threading.Event()
        self.failure = None
        self.hwnd = 0
        self.timer = None
        self.callback = wc.WM_APP + 1
        self.thread = threading.Thread(target=self.run, name="HermesTray", daemon=True)
        self.thread.start()
        self.ready.wait()
        if self.failure is not None:
            raise OSError(str(self.failure)) from self.failure
        self.timer = root.after(100,self.dispatch)

    def run(self):
        instance = win32api.GetModuleHandle(None)
        classname = "HermesQmtTray-" + uuid.uuid4().hex
        registered = False
        try:
            self.icon = gui.LoadIcon(0, wc.IDI_APPLICATION)
            try:
                import os
                ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "hermes_console.ico")
                if os.path.isfile(ico):
                    self.icon = gui.LoadImage(0, ico, wc.IMAGE_ICON, 16, 16, wc.LR_LOADFROMFILE)
            except Exception:
                pass
            cls = gui.WNDCLASS()
            cls.hInstance = instance
            cls.lpszClassName = classname
            cls.lpfnWndProc = {self.callback:self.click, wc.WM_COMMAND:self.command, wc.WM_DESTROY:self.destroyed,
                               gui.RegisterWindowMessage("TaskbarCreated"):self.explorer_restarted}
            gui.RegisterClass(cls)
            registered = True
            self.hwnd = gui.CreateWindow(classname,"",0,0,0,0,0,0,0,instance,None)
            self.add_icon()
            self.ready.set()
            gui.PumpMessages()
        except Exception as exc:
            self.failure = exc
            self.events.put("restore")
        finally:
            if self.hwnd and gui.IsWindow(self.hwnd):
                gui.DestroyWindow(self.hwnd)
            if registered:
                gui.UnregisterClass(classname,instance)
            self.ready.set()

    def dispatch(self):
        self.timer = self.root.after(100,self.dispatch)
        while not self.events.empty():
            self.actions[self.events.get()]()
            if self.timer is None:
                break

    def add_icon(self):
        flags = gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP
        gui.Shell_NotifyIcon(gui.NIM_ADD,(self.hwnd,1,flags,self.callback,self.icon,"Hermes 交易链路控制台"))

    def explorer_restarted(self, hwnd, msg, wparam, lparam):
        try:
            self.add_icon()
        except gui.error:
            self.events.put("restore")
        return 0

    def click(self, hwnd, msg, wparam, lparam):
        if lparam in (wc.WM_LBUTTONUP,wc.WM_LBUTTONDBLCLK):
            self.events.put("restore")
        elif lparam == wc.WM_RBUTTONUP:
            menu = gui.CreatePopupMenu()
            try:
                gui.AppendMenu(menu,wc.MF_STRING,1,"打开控制台")
                gui.AppendMenu(menu,wc.MF_STRING,2,"退出控制台…")
                x,y = gui.GetCursorPos()
                gui.SetForegroundWindow(hwnd)
                gui.TrackPopupMenu(menu,wc.TPM_RIGHTBUTTON,x,y,0,hwnd,None)
                gui.PostMessage(hwnd,wc.WM_NULL,0,0)
            finally:
                gui.DestroyMenu(menu)
        return 0

    def command(self, hwnd, msg, wparam, lparam):
        choice = win32api.LOWORD(wparam)
        if choice in (1,2):
            self.events.put("restore" if choice==1 else "quit")
        return 0

    def destroyed(self, hwnd, msg, wparam, lparam):
        try:
            gui.Shell_NotifyIcon(gui.NIM_DELETE,(hwnd,1))
        finally:
            gui.PostQuitMessage(0)
        return 0

    def close(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        if gui.IsWindow(self.hwnd):
            gui.PostMessage(self.hwnd,wc.WM_CLOSE,0,0)
        self.thread.join(3)
