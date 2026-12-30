"""Typed spreadsheet cells and canonical, per-kind export rows."""
import csv
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO, StringIO
import os
import re
import shutil
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZipFile, ZIP_DEFLATED

from modules.strategy_hermes.ledger import encode

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MEMORY_LIMIT = 4 * 1024 * 1024


class LowDisk(Exception):
    pass


@dataclass
class Download:
    payload: bytes
    mime: str
    filename: str


def tables(data, candidates):
    f = data["effective_filters"]
    result = {}
    if f["mode"] == "ALL":
        return result
    summary = []
    for i in data["opportunities"]["items"]:
        assigned = set()
        decisions = list(i["hits"])
        seen_frames = {h.get("frame") for h in decisions}
        for o in i["orders"]:
            submit = o["events"][0]
            if submit["frame"] not in seen_frames:
                decisions.append(dict(frame=submit["frame"], report=o["report"], etf=o["etf"], reason=submit["kind"]))
                seen_frames.add(submit["frame"])
        for h in decisions or [{}]:
            primary = h.get("etf", i["etf"]) == i["etf"]
            orders = [o for o in i["orders"] if o["order"] not in assigned and o["report"] == h.get("report")
                      and o["events"][0]["frame"] == h.get("frame")]
            ids = {o["order"] for o in orders}
            assigned.update(ids)
            if orders:
                primary = True
            cycles = [cy for cy in i["cycles"] if cy["entry_order"] in ids]
            pnl = sum(Decimal(cy["pnl"]) for cy in cycles) if cycles and all(cy["pnl"] for cy in cycles) else None
            base = [f["focus_date"], h.get("report"), h.get("frame"), h.get("slot"), i["code"], i["name"],
                    i["evaluation"], h.get("eligible"), h.get("reason"), h.get("rank"), h.get("score"),
                    h.get("track"), (h.get("sample") or {}).get("status"), h.get("account_revision")]
            bench = cycles[0]["benchmark"] if cycles else i["benchmark"]
            rate = cycles[0]["rate"] if cycles else i["rate"]
            stage = " / ".join("已成 %s / 委托 %s，撤余 %s" % (o["filled"], o["submitted"], o["cancelled"]) for o in orders)
            detail = [encode(sorted(ids)), sum(o["filled"] for o in orders) if orders else None,
                      str(pnl) if pnl is not None else None, rate, bench.get("rate"),
                      bench.get("excess_pp"), bench["label"], stage or ("研究样本" if i["research"] else "未委托")]
            summary.append(base + [h.get("etf", i["etf"]), "主来源" if primary else "关联"] +
                           (detail if primary else [None] * 8))
            for etf in h.get("sources", []):
                if etf and etf != h.get("etf"):
                    summary.append(base + [etf, "关联"] + [None] * 8)
    result["summary"] = [("机会与决策", "日期 报告 帧 轮次 代码 简称 评价 资格序号 原因 排名 评分 轨道 五档 账户策略 母基 归属 订单 已成股数 周期盈亏 净收益率 母基价格收益率 超额百分点 基准 执行".split(), summary)]
    keys = "day slot report etf code name board weight_rank weight adv5 pure_rank fused_rank W R Q E L F eligible reason filters gates tracks ask bid book_at slippage fee_bps status strategy_version account_revision".split()
    result["candidates"] = [("前15成分", "日期 轮次 报告 母基 代码 简称 板别 权重排名 权重 ADV5 PURE排名 FUSED排名 W R Q E L F 候选资格 原因 过滤码 门限码 轨道 卖一 买一 盘口时间 滑点bp 往返费率bp 状态 策略 账户策略".split(),
                             [[row.get(k) for k in keys] for row in candidates])]
    if f["mode"] == "FORWARD":
        trades = data["trades"]
        events = "at frame seq id order entry_order cycle_id report code name side kind reason qty remaining price limit fee pnl cash locked free etf etf_price etf_quote_at etf_quote_source etf_missing book version".split()
        ledger = [[e.get(k) if k != "qty" else e.get("quantity", e.get("left")) for k in events] for e in trades.get("events", [])]
        closed = [[c[k] for k in ("id", "code", "name", "etf", "opened", "closed", "bought", "fees", "realized", "pnl", "rate")] +
                  [c["benchmark"].get(k) for k in ("rate", "excess_pp", "label")] + [c["gaps"]] for c in trades.get("closed", [])]
        result["ledger"] = [
            ("闭合周期", "周期ID 代码 简称 母基 建仓 清仓 累计含费投入 费用 已实现 周期盈亏 净收益率 母基价格收益率 超额百分点 基准 缺口".split(), closed),
            ("逐笔流水", "时间 帧 序号 事件ID 订单 入场订单 周期ID 报告 代码 简称 方向 事件 原因 股数 余量 成交价 限价 费用 已实现 现金 冻结 可用 母基 母基价 母基观测 来源 缺口 盘口批次 门限版本".split(), ledger)]
    return result


NUMERIC = set("资格序号 排名 评分 已成股数 周期盈亏 净收益率 母基价格收益率 超额百分点 权重排名 权重 ADV5 PURE排名 FUSED排名 W R Q E L F 卖一 买一 滑点bp 往返费率bp 累计含费投入 费用 已实现 序号 股数 余量 成交价 限价 现金 冻结 可用 母基价".split())


def cell(key, v):
    if v is None or v == "":
        return ""
    if key in NUMERIC:
        return Decimal(str(v))
    return encode(v) if isinstance(v, (dict, list)) else str(v)


def safe(v):
    return "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v


def column(i):
    s = ""
    while i:
        i, k = divmod(i - 1, 26)
        s = chr(65 + k) + s
    return s


def workbook(out, sheets):
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        book = [f'<workbook xmlns="{main}" xmlns:r="{office}"><sheets>']
        rels = [f'<Relationships xmlns="{rel}">']
        types = ['<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
                 '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                 '<Default Extension="xml" ContentType="application/xml"/>',
                 f'<Override PartName="/xl/workbook.xml" ContentType="{mime}sheet.main+xml"/>']
        z.writestr("_rels/.rels", f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Type="{office}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        for i, (name, head, rows) in enumerate(sheets, 1):
            path = f"worksheets/sheet{i}.xml"
            book.append(f'<sheet name={quoteattr(name)} sheetId="{i}" r:id="rId{i}"/>')
            rels.append(f'<Relationship Id="rId{i}" Type="{office}/worksheet" Target="{path}"/>')
            types.append(f'<Override PartName="/xl/{path}" ContentType="{mime}worksheet+xml"/>')
            with z.open("xl/" + path, "w") as sheet:
                sheet.write((f'<worksheet xmlns="{main}"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" state="frozen"/></sheetView></sheetViews>'
                             '<sheetFormatPr defaultRowHeight="17" defaultColWidth="21"/><sheetData>').encode())
                for n, row in enumerate([head, *rows], 1):
                    parts = [f'<row r="{n}">']
                    for j, (key, value) in enumerate(zip(head, row, strict=True), 1):
                        v = cell(key, value) if n > 1 else key
                        ref = column(j) + str(n)
                        if isinstance(v, Decimal):
                            parts.append(f'<c r="{ref}"><v>{v}</v></c>')
                        elif v:
                            text = escape(re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", "", v)[:32767])
                            parts.append(f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>')
                    sheet.write(("".join(parts) + "</row>").encode())
                sheet.write(f'</sheetData><autoFilter ref="A1:{column(len(head))}{len(rows) + 1}"/></worksheet>'.encode())
        z.writestr("xl/workbook.xml", "".join(book) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", "".join(rels) + "</Relationships>")
        z.writestr("[Content_Types].xml", "".join(types) + "</Types>")


class WorkbookBuffer:
    """Forward-only ZIP sink. Keep small files in RAM, lease bounded chunks on spill."""

    def __init__(self, root, stack):
        self.root, self.stack = root, stack
        self.buf = BytesIO()
        self.job = None
        self.parts = []

    def write(self, chunk):
        size = self.buf.write(chunk)
        if self.root and self.buf.tell() > MEMORY_LIMIT:
            from shared_kernel.temp_manager import TempManager, BudgetError
            try:
                if not self.job:
                    self.job = self.stack.enter_context(TempManager(self.root).task())
                self.buf.seek(0)
                self.parts.append(self.job.stage("xlsx-" + str(len(self.parts)), self.buf))
                self.buf = BytesIO()
            except BudgetError:
                raise LowDisk() from None
        return size

    def flush(self):
        pass

    def content(self):
        if not self.parts:
            return self.buf.getvalue()
        out = BytesIO()
        for path in self.parts:
            with path.open("rb") as stream:
                shutil.copyfileobj(stream, out)
        out.write(self.buf.getvalue())
        return out.getvalue()


def render(data, sheets, kind, fmt):
    root = os.environ.get("APP_TMP_ROOT")
    if shutil.disk_usage(root or ".").free < int(os.environ.get("STORAGE_MIN_FREE_BYTES", 5 * 2**30)):
        raise LowDisk()
    f, w = data["effective_filters"], data["watermark"]
    meta = {"账户": f["account_id"], "实验": f["experiment"], "导出版本": w["versions"][kind], "读取时间": w["as_of"],
            "账本时间": w["ledger_time"], "行情时间": w["quote_time"], "筛选": encode(f), "金额单位": "元，收益率为小数",
            "费用口径": "双户单边7.5bp，四轨按入场记录往返费率"}
    if fmt == "csv":
        buf = StringIO(newline="")
        writer = csv.writer(buf)
        _, head, rows = sheets[-1]
        writer.writerow([*head, *meta])
        for row in rows:
            writer.writerow([safe(cell(k, v)) for k, v in zip(head, row, strict=True)] + [safe(v) for v in meta.values()])
        payload = buf.getvalue().encode("utf-8-sig")
    else:
        with ExitStack() as stack:
            buf = WorkbookBuffer(root, stack)
            workbook(buf, [*sheets, ("口径", ["项目", "值"], list(meta.items()))])
            payload = buf.content()
    return Download(payload, XLSX if fmt == "xlsx" else "text/csv", f"stock-{f['account_id']}-{kind}.{fmt}")
