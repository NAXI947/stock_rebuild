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
MODES = {"ACTIVE":"已开启", "PAUSED":"已暂停", "STOPPED":"已停止"}
CAUSES = {"OPERATOR":"手动操作", "ENROLLED":"首次接入", "WINDOW_CLOSED":"关闭面板",
          "REOPENED":"重新打开面板","WORKER_LOST":"接收程序离线","LEASE_LOST":"面板失联",
          "INTERLOCK":"就绪条件失效"}


class Panel:
    def __init__(self, root, config_path, control):
        self.root, self.path, self.control = root, config_path, control
        self.process = None
        self.refresh_id = None
        self.closed = False
        root.title("Hermes · 交易链路控制台")
        root.configure(bg=BG)
        root.minsize(590, 510)
        content = tk.Frame(root,bg=BG,padx=26,pady=18)
        content.pack(fill="both",expand=True)
        header = tk.Frame(content,bg=BG)
        header.pack(fill="x")
        self.label(header,"交易链路",23,INK,BG,bold=True).pack(side="left")
        self.label(header,"隔离演练  /  "+control.key[2],10,MUTED,BG).pack(side="right")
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
                ("ACTIVE","开启链路",GREEN,WHITE),("PAUSED","暂停链路","#DCE8E3",INK),
                ("STOPPED","停止并撤余单","#F2DEDA",ERROR))):
            buttons.columnconfigure(i,weight=1,uniform="action")
            button = tk.Button(buttons,text=caption,command=lambda m=mode:self.switch(m),
                               bg=color,fg=fg,activebackground="#B9D5CB",activeforeground=INK,
                               disabledforeground="#697973",font=(FONT,11,"bold"),relief="flat",
                               overrelief="groove",cursor="hand2",pady=9,bd=1,
                               highlightthickness=1,highlightcolor=GREEN,takefocus=True)
            button.grid(row=0,column=i,sticky="ew",padx=(0,8 if i<2 else 0))
            self.buttons[mode]=button
        self.label(content,"暂停后继续跟踪已挂委托。停止会撤销可撤余量。",10,MUTED,BG).pack(anchor="w",pady=(9,12))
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
        self.footer=self.label(content,"关闭面板会暂停新请求，后台继续收尾。",9,MUTED,BG)
        self.footer.pack(side="bottom",anchor="w",pady=(8,0))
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
                self.process=subprocess.Popen([sys.executable,"-B","-m","qmt_bridge.runner","--config",str(self.path)],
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
                        "PAUSED":"新报单已暂停，已挂委托按原执行规则处理",
                        "STOPPED":"新报单已停止，可撤余量按委托回报收尾"}[mode]
            self.detail.configure(text=detail)
            worker="已连通" if s["online"] else {"STARTING":"连接中","RECONNECTING":"重连中","FAULT":"故障"}.get(s["worker"],"未就绪")
            model="独立演练" if not s["required"] else ("已就绪" if s["model_ok"] else "未就绪")
            for widget,value in zip(self.stats,(worker,model,str(s["outstanding"]))):
                widget.configure(text=value)
            can_start=s["online"] and s["model_ok"] and not s["brake"] and mode!="ACTIVE"
            self.buttons["ACTIVE"].configure(state="normal" if can_start else "disabled")
            self.buttons["PAUSED"].configure(state="normal" if mode=="ACTIVE" else "disabled")
            self.buttons["STOPPED"].configure(state="disabled" if mode=="STOPPED" else "normal")
            self.retry.configure(state="disabled" if s["online"] else "normal")
            rows=[time.strftime("%m-%d  %H:%M:%S",time.localtime(at))+"     "+MODES[m]+"   ·   "+CAUSES.get(why,why)
                  for at,m,why in s["history"]]
            self.history.configure(text="\n".join(rows))
        except (OSError,ValueError,sqlite3.Error) as exc:
            self.status.configure(text="状态读取失败",fg=ERROR)
            self.detail.configure(text=str(exc))
            self.buttons["ACTIVE"].configure(state="disabled")
            self.buttons["STOPPED"].configure(state="normal")
        self.refresh_id=self.root.after(700,self.refresh)

    def close(self):
        try:
            with closing(self.control.connect()) as db, db:
                db.execute("begin immediate")
                if db.execute("select mode from operator_link").fetchone()==("ACTIVE",):
                    operator_link.change(db,"PAUSED","WINDOW_CLOSED")
        except (OSError,sqlite3.Error) as exc:
            messagebox.showerror("暂停状态未确认",str(exc),parent=self.root)
            return
        self.root.after_cancel(self.refresh_id)
        self.closed=True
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
                if db.execute("select mode from operator_link").fetchone()==("ACTIVE",):
                    operator_link.change(db,"PAUSED","REOPENED")
            panel=Panel(root,path,control)
            root.deiconify()
            panel.launch()
            root.mainloop()
        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
            messagebox.showerror("交易链路控制台",str(exc),parent=root)


if __name__=="__main__":
    main()
