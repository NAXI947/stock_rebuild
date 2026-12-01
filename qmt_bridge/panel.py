"""Windows desktop control for a locally enrolled Hermes request link."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, ExitStack
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox

from . import operator_link
from .runner import owner

BG = "#F3F6F5"
INK = "#172E29"
MUTED = "#465F57"
WHITE = "#FFFFFF"
GREEN = "#10674E"
ERROR = "#9D342C"
FONT = "Microsoft YaHei UI"
MODES = {"EXIT_ONLY":"暂停新开 · 允许退出","ACTIVE":"已开启", "PAUSED":"已暂停", "STOPPED":"已停止"}
CAUSES = {"OPERATOR":"手动操作", "ENROLLED":"首次接入", "WINDOW_CLOSED":"确认退出",
          "REOPENED":"重新打开面板","WORKER_LOST":"接收程序离线","LEASE_LOST":"面板失联",
          "INTERLOCK":"就绪条件失效"}


class Panel:
    def __init__(self, root, config_path, control):
        self.root, self.path, self.control = root, config_path, control
        self.process = None
        self.refresh_id = None
        self.closed = False
        self.tray = None
        self.confirmation = None
        root.title("Hermes · 交易链路控制台")
        root.configure(bg=BG)
        root.minsize(590, 510)
        content = tk.Frame(root,bg=BG,padx=26,pady=18)
        content.pack(fill="both",expand=True)
        header = tk.Frame(content,bg=BG)
        header.pack(fill="x")
        self.label(header,"交易链路",23,INK,BG,bold=True).pack(side="left")
        if getattr(control,"native_mode",None)=="broker_live":
            scope_label="自动交易" if control.key[2]=="hermes-auto" else "实盘单笔验收"
        else:
            scope_label="隔离演练"
        self.label(header,scope_label+"  /  "+control.key[2],10,MUTED,BG).pack(side="right")
        card = tk.Frame(content,bg=WHITE,padx=22,pady=16,highlightthickness=1,highlightbackground="#D8E2DF")
        card.pack(fill="x",pady=(13,12))
        self.status = self.label(card,"读取状态中",19,INK,WHITE,bold=True)
        self.status.pack(anchor="w")
        self.detail = self.label(card,"",10,MUTED,WHITE)
        self.detail.pack(anchor="w",pady=(4,12))
        stats = tk.Frame(card,bg=WHITE)
        stats.pack(fill="x")
        self.stats = []
        for i,title in enumerate(("接收程序","QMT 模型","在途子委托")):
            stats.columnconfigure(i,weight=1,uniform="stat")
            self.label(stats,title,9,MUTED,WHITE).grid(row=0,column=i,sticky="w")
            value=self.label(stats,"…",11,INK,WHITE,bold=True)
            value.grid(row=1,column=i,sticky="w",pady=(2,0))
            self.stats.append(value)

        buttons = tk.Frame(content,bg=BG)
        buttons.pack(fill="x")
        self.buttons = {}
        for i,(mode,caption,color,fg) in enumerate((
                ("ACTIVE","开启链路",GREEN,WHITE),("EXIT_ONLY","暂停新开","#DCE8E3",INK),
                ("STOPPED","停止并撤余单","#F2DEDA",ERROR))):
            buttons.columnconfigure(i,weight=1,uniform="action")
            button = tk.Button(buttons,text=caption,command=lambda m=mode:self.switch(m),
                               bg=color,fg=fg,activebackground="#B9D5CB",activeforeground=INK,
                               disabledforeground="#697973",font=(FONT,11,"bold"),relief="flat",
                               overrelief="groove",cursor="hand2",pady=9,bd=1,
                               highlightthickness=1,highlightcolor=GREEN,takefocus=True)
            button.grid(row=0,column=i,sticky="ew",padx=(0,8 if i<2 else 0))
            self.buttons[mode]=button
        self.label(content,"暂停新开保留已有持仓的卖出。停止会撤销可撤余量。",10,MUTED,BG).pack(anchor="w",pady=(9,12))
        line=tk.Frame(content,bg="#D4DFDA",height=1)
        line.pack(fill="x")
        history_header=tk.Frame(content,bg=BG)
        history_header.pack(fill="x",pady=(9,1))
        self.label(history_header,"最近操作",11,INK,BG,bold=True).pack(side="left")
        self.retry=tk.Button(history_header,text="启动接收程序",command=self.launch,relief="flat",bg=BG,
                             fg=GREEN,activebackground=BG,font=(FONT,9),cursor="hand2")
        self.retry.pack(side="right")
        self.history=self.label(content,"",10,MUTED,BG)
        self.history.configure(justify="left")
        self.history.pack(anchor="w")
        footer = tk.Frame(content,bg=BG)
        footer.pack(side="bottom",fill="x",pady=(8,0))
        tk.Button(footer,text="退出控制台…",command=self.quit_panel,bg=BG,fg=MUTED,
                  relief="flat",font=(FONT,9)).pack(side="right")
        self.footer=self.label(footer,"关闭窗口将收至系统托盘。",9,MUTED,BG)
        self.footer.pack(side="left")
        root.protocol("WM_DELETE_WINDOW",self.close)
        self.refresh()

    @staticmethod
    def label(parent,text,size,fg,bg,*,bold=False):
        return tk.Label(parent,text=text,fg=fg,bg=bg,font=(FONT,size,"bold" if bold else "normal"),anchor="w")

    def launch(self):
        try:
            if self.process is not None and self.process.poll() is None:
                return
            try:
                with owner(self.control.path):
                    pass
            except OSError:
                return
            log=self.control.path.parent/"panel-runner.log"
            with log.open("ab") as stream:
                entry=["qmt_bridge.observation","serve"] if getattr(self.control,"observation_only",False) else ["qmt_bridge.runner"]
                if getattr(self.control,"native_mode",None):
                    entry=["qmt_bridge.native_runner","serve"]
                self.process=subprocess.Popen([sys.executable,"-B","-m",*entry,"--config",str(self.path)],
                    cwd=Path(__file__).resolve().parents[1],stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except OSError as exc:
            messagebox.showerror("启动接收程序",str(exc),parent=self.root)

    def switch(self,mode):
        try:
            self.control.set(mode)
        except (ValueError,OSError,sqlite3.Error) as exc:
            messagebox.showerror("链路状态未更改",str(exc),parent=self.root)
        self.refresh()

    def refresh(self):
        if self.refresh_id is not None:
            self.root.after_cancel(self.refresh_id)
        try:
            self.control.pulse()
            s=self.control.snapshot()
            mode=s["mode"]
            self.status.configure(text=MODES[mode],fg=GREEN if mode=="ACTIVE" else INK)
            if s["brake"]:
                detail="本地风控刹车已生效"
            elif not s["online"]:
                detail="等待接收程序连通，当前禁止新报单"
            elif not s["model_ok"]:
                detail="等待客户端模型就绪，当前禁止新报单"
            else:
                detail={"ACTIVE":"只接受本次开启后新产生的交易请求",
                        "EXIT_ONLY":"已拦截买入；策略持仓可按规则止损、止盈或减仓",
                        "PAUSED":"买卖请求均已暂停，请核对就绪状态后手动恢复",
                        "STOPPED":"新报单已停止，可撤余量按委托回报收尾"}[mode]
            self.detail.configure(text=detail)
            worker="已连通" if s["online"] else {"STARTING":"连接中","RECONNECTING":"重连中","FAULT":"故障"}.get(s["worker"],"未就绪")
            model="独立演练" if not s["required"] else ("已就绪" if s["model_ok"] else "未就绪")
            for widget,value in zip(self.stats,(worker,model,str(s["outstanding"]))):
                widget.configure(text=value)
            ready = s["online"] and s["model_ok"] and not s["brake"]
            for target in operator_link.ARMED:
                self.buttons[target].configure(state="normal" if ready and mode != target else "disabled")
            self.buttons["STOPPED"].configure(state="disabled" if mode=="STOPPED" else "normal")
            self.retry.configure(state="disabled" if s["online"] else "normal")
            rows=[time.strftime("%m-%d  %H:%M:%S",time.localtime(at))+"     "+MODES[m]+"   ·   "+CAUSES.get(why,why)
                  for at,m,why in s["history"]]
            self.history.configure(text="\n".join(rows))
        except (OSError,ValueError,sqlite3.Error) as exc:
            self.status.configure(text="状态读取失败",fg=ERROR)
            self.detail.configure(text=str(exc))
            self.buttons["ACTIVE"].configure(state="disabled")
            self.buttons["EXIT_ONLY"].configure(state="disabled")
            self.buttons["STOPPED"].configure(state="normal")
        self.refresh_id=self.root.after(700,self.refresh)

    def restore(self):
        self.root.deiconify()
        self.root.lift()

    def close(self):
        try:
            if self.tray is None:
                from .tray import TrayIcon
                self.tray = TrayIcon(self.root, self.restore, self.quit_panel)
            self.root.withdraw()
        except (OSError, ImportError) as exc:
            self.restore()
            messagebox.showerror("托盘图标不可用", str(exc), parent=self.root)

    def quit_panel(self):
        self.restore()
        if self.confirmation is not None:
            self.confirmation.lift()
            return
        try:
            state = self.control.snapshot()
            exposure = f"策略持仓 {state['positions']} 个，在途委托 {state['outstanding']} 笔。"
        except (OSError, ValueError, sqlite3.Error):
            exposure = "当前持仓和在途委托数量未知。"
        dialog = self.confirmation = tk.Toplevel(self.root)
        dialog.title("确认退出交易链路控制台")
        dialog.transient(self.root)
        dialog.resizable(False,False)
        body = tk.Frame(dialog,padx=20,pady=16,bg=WHITE)
        body.pack()
        self.label(body,"退出后将暂停自动止损、止盈",14,ERROR,WHITE,bold=True).pack(anchor="w")
        self.label(body,exposure,11,INK,WHITE).pack(anchor="w",pady=(12,3))
        self.label(body,"新买卖请求将暂停，后台继续跟踪已发委托。",10,MUTED,WHITE).pack(anchor="w")
        actions = tk.Frame(body,bg=WHITE)
        actions.pack(anchor="e",pady=(16,0))
        self.cancel_button = tk.Button(actions,text="取消",command=self.cancel_exit,default="active",width=10)
        self.cancel_button.pack(side="left",padx=(0,8))
        self.exit_button = tk.Button(actions,text="确认退出",command=self.confirm_exit,fg=ERROR,width=10)
        self.exit_button.pack(side="left")
        dialog.protocol("WM_DELETE_WINDOW",self.cancel_exit)
        dialog.bind("<Escape>",lambda _:self.cancel_exit())
        self.cancel_button.bind("<Return>",lambda _:self.cancel_exit())
        dialog.grab_set()
        self.cancel_button.focus_set()

    def cancel_exit(self):
        self.confirmation.destroy()
        self.confirmation = None

    def confirm_exit(self):
        try:
            with closing(self.control.connect()) as db, db:
                db.execute("begin immediate")
                if db.execute("select mode from operator_link").fetchone()[0] in operator_link.ARMED:
                    operator_link.change(db,"PAUSED","WINDOW_CLOSED")
        except (OSError,sqlite3.Error) as exc:
            messagebox.showerror("暂停状态未确认",str(exc),parent=self.root)
            return
        self.root.after_cancel(self.refresh_id)
        self.closed=True
        if self.tray is not None:
            self.tray.close()
        self.root.destroy()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path)
    args=parser.parse_args()
    root=tk.Tk()
    root.withdraw()
    with ExitStack() as stack:
        try:
            path=args.config
            if path is None:
                pointer=Path(os.environ["LOCALAPPDATA"])/"HermesQmtBridge"/"panel-profile.txt"
                if pointer.is_file():
                    path=Path(pointer.read_text("utf8").strip())
                if not path or not path.is_file():
                    choice=filedialog.askopenfilename(parent=root,title="选择本机已注册的桥接配置",
                                                       filetypes=[("桥接配置","*.json")])
                    if not choice:
                        return
                    path=Path(choice)
            path=path.resolve()
            cfg=json.loads(path.read_text("utf-8-sig"))
            try:
                stack.enter_context(owner(str(cfg["ledger"])+".panel"))
            except OSError as exc:
                raise ValueError("该账户已有控制面板打开") from exc
            control=operator_link.Operator(cfg)
            with closing(control.connect()) as db, db:
                db.execute("begin immediate")
                if db.execute("select mode from operator_link").fetchone()[0] in operator_link.ARMED:
                    operator_link.change(db,"PAUSED","REOPENED")
            panel=Panel(root,path,control)
            root.deiconify()
            panel.launch()
            root.mainloop()
        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
            messagebox.showerror("交易链路控制台",str(exc),parent=root)


if __name__=="__main__":
    main()
