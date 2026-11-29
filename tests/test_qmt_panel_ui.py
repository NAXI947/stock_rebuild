"""Exercise the Windows panel buttons against its real local runner and SQLite ledger."""
import json
import os
import subprocess
from pathlib import Path
import tempfile
import time
import unittest


@unittest.skipUnless(os.name=="nt","native Windows panel integration")
class WindowsPanelTests(unittest.TestCase):
    def test_buttons_close_and_background_drain(self):
        import tkinter as tk
        from qmt_bridge.operator_link import Operator
        from qmt_bridge.panel import Panel
        from qmt_bridge.runner import initialize
        from qmt_bridge.transport import QUEUES
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder)
            for queue in QUEUES:
                (base/queue).mkdir()
            cfg=dict(environment="test",bridge_mode="dry_run",account_alias="panel-ui-test",require_operator_panel=True,
                     ledger=str(base/"orders.sqlite"),opening_cash="50000",queue_root=str(base),
                     quote_file=str(base/"quotes.json"),stop_file=str(base/"STOP"),trading_days=[])
            path=base/"config.json"
            path.write_text(json.dumps(cfg),"utf8")
            (base/"quotes.json").write_text("{}","utf8")
            initialize(cfg)
            control=Operator(cfg)
            root=tk.Tk()
            root.withdraw()
            panel=Panel(root,path,control)
            try:
                panel.launch()
                end=time.monotonic()+8
                while not control.snapshot()["online"] and time.monotonic()<end:
                    root.update()
                    time.sleep(0.04)
                panel.refresh()
                self.assertTrue(control.snapshot()["online"])
                import win32con
                import win32gui
                for mode in ("ACTIVE","EXIT_ONLY","ACTIVE","STOPPED","EXIT_ONLY"):
                    self.assertEqual(str(panel.buttons[mode]["state"]),"normal")
                    panel.buttons[mode].invoke()
                    self.assertEqual(control.snapshot()["mode"],mode)
                root.deiconify()
                root.update()
                panel.close()
                self.assertEqual(root.state(),"withdrawn")
                end=time.monotonic()+7.1
                while time.monotonic()<end:
                    root.update()
                    time.sleep(0.04)
                self.assertEqual(control.snapshot()["mode"],"EXIT_ONLY")
                win32gui.PostMessage(panel.tray.hwnd,panel.tray.callback,1,win32con.WM_LBUTTONUP)
                end=time.monotonic()+2
                while root.state()!="normal" and time.monotonic()<end:
                    root.update()
                    time.sleep(0.02)
                self.assertEqual(root.state(),"normal")
                win32gui.PostMessage(panel.tray.hwnd,win32con.WM_COMMAND,2,0)
                end=time.monotonic()+2
                while panel.confirmation is None and time.monotonic()<end:
                    root.update()
                    time.sleep(0.02)
                self.assertIsNotNone(panel.confirmation)
                self.assertEqual(str(panel.cancel_button["default"]),"active")
                end=time.monotonic()+7.1
                while time.monotonic()<end:
                    root.update()
                    time.sleep(0.04)
                panel.cancel_button.invoke()
                self.assertIsNone(panel.confirmation)
                self.assertEqual(control.snapshot()["mode"],"EXIT_ONLY")
                panel.quit_panel()
                panel.exit_button.invoke()
                self.assertEqual(control.snapshot()["mode"],"PAUSED")
                self.assertEqual(control.snapshot()["history"][0][2],"WINDOW_CLOSED")
                self.assertIsNone(panel.process.poll())
            finally:
                if not panel.closed:
                    root.destroy()
                if panel.process is not None and panel.process.poll() is None:
                    # A Windows venv may start the interpreter through a redirector.
                    # End the test's whole process tree before removing its SQLite files.
                    subprocess.run(
                        ["taskkill", "/PID", str(panel.process.pid), "/T", "/F"],
                        check=True, capture_output=True, timeout=10,
                    )
                    panel.process.wait(timeout=10)
