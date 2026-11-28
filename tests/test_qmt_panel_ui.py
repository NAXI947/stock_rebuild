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
                for mode in ("ACTIVE","PAUSED","ACTIVE","STOPPED","ACTIVE"):
                    self.assertEqual(str(panel.buttons[mode]["state"]),"normal")
                    panel.buttons[mode].invoke()
                    self.assertEqual(control.snapshot()["mode"],mode)
                panel.close()
                self.assertEqual(control.snapshot()["mode"],"PAUSED")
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
