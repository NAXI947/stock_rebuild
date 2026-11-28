"""An independent durable paper venue used only by the dry-run executor."""
import sqlite3
from decimal import Decimal as D

from .protocol import dump, integer, load, require


class PaperVenue:
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        self.db.execute("create table if not exists orders(remark text primary key,raw blob not null)")

    def submit(self,attempt,now,quote):
        # Fill/cancel caps are set by a trusted local replay fixture, never by a remote order.
        size=attempt["submitted_shares"]
        initial=min(size,integer(quote.get("paper_fill_cap",size)))
        order=dict(attempt, fills=[],state="SUBMITTED",cancel_extra=integer(quote.get("paper_cancel_extra",0)))
        self.add_fill(order,initial,now)
        with self.db:
            self.db.execute("insert into orders values(?,?)",(attempt["order_remark"],dump(order)))

    def lookup(self,remark):
        row=self.db.execute("select raw from orders where remark=?",(remark,)).fetchone()
        return load(row[0]) if row else None

    @staticmethod
    def add_fill(order,n,now):
        if n:
            order["fills"].append(dict(attempt_id=order["attempt_id"],market=order["symbol"][-2:],
                traded_id=order["order_remark"]+"-"+str(len(order["fills"])+1),traded_at=now.isoformat(),
                shares=n,price=order["price"],amount_cny=str((n*D(order["price"])).quantize(D(".01")))))
        filled=sum(f["shares"] for f in order["fills"])
        order["state"]="FILLED" if filled==order["submitted_shares"] else "PARTIAL_FILLED" if filled else "SUBMITTED"

    def cancel(self,remark,now):
        with self.db:
            self.db.execute("begin immediate")
            order=self.lookup(remark)
            require(order is not None,"unknown paper attempt")
            if order["state"] in {"FILLED","CANCELLED","PARTIAL_CANCELLED"}:
                return
            left=order["submitted_shares"]-sum(f["shares"] for f in order["fills"])
            self.add_fill(order,min(order["cancel_extra"],left),now)
            if order["state"]!="FILLED":
                order["state"]="PARTIAL_CANCELLED" if order["fills"] else "CANCELLED"
            self.db.execute("update orders set raw=? where remark=?",(dump(order),remark))
