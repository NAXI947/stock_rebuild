"""Windows SFTP runner and authenticated loopback dispatch for the resident QMT model."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sqlite3
from threading import Event, Thread
import time

from . import operator_link
from .local import DDL
from .native import SCHEMA, NativeLedger, binding, is_auto, poll
from .protocol import VERSION, clock, decimal, dump, integer, load, require, scope, token, validate
from .runner import SHANGHAI, heartbeat, owner, scheduled_window
from .transport import LocalFiles, SftpFiles


def business(cfg):
    if cfg['native_mode']=='editor':
        return clock(cfg['business_start'])+timedelta(seconds=time.time()-cfg['windows_start'])
    return datetime.now(SHANGHAI)


def editor_sample(cfg):
    # Historical quotes and opening inventory are confined to the editor-only scope.
    now=business(cfg)
    quotes={symbol:dict(q,at=now.isoformat()) for symbol,q in cfg['editor_quotes'].items()}
    pos=cfg['opening_positions']
    return dict(ok=True,orders=[],deals=[],available=cfg['opening_cash'],frozen='0.00',
                asset=str(decimal(cfg['opening_cash'])+sum(decimal(p['market_value']) for p in pos)),
                sellable={p['symbol']:p['sellable'] for p in pos},quotes=quotes,positions=[
                    dict(symbol=p['symbol'],total_shares=p['total'],sellable_shares=p['sellable'],
                         market_value=p['market_value']) for p in pos])


def enroll(cfg,files):
    identity=binding(cfg)
    require(all(not files.list(q) for q in ('pending','control','receipts','receipts_archive','pending_archive',
                                            'control_archive','heartbeat','heartbeat_archive','quarantine')),
            'new, empty account queue required')
    path=Path(cfg['ledger']).resolve()
    require(not Path(str(path)+'.paper.sqlite').exists(),'paper account already exists')
    with path.open('xb'):
        pass
    # An incomplete enrollment fails closed and is never reinitialized by serve.
    with closing(sqlite3.connect(path)) as db,db:
        db.executescript(DDL+operator_link.SCHEMA+SCHEMA)
        db.execute('begin immediate')
        db.execute('insert into balance values(1,?)',(str(decimal(cfg['opening_cash'])),))
        for p in cfg['opening_positions']:
            require(integer(p['sellable'])<=integer(p['total'],1),'invalid opening position')
            db.execute('insert into holdings values(?,?,?,?,?)',(p['symbol'],integer(p['version']),
                       p['total'],p['sellable'],token(p['cycle'])))
            db.execute('insert into confirmed_versions values(?,?)',(p['symbol'],p['version']))
        db.execute('insert into identity values(?)',(dump(scope(cfg)),))
        db.execute('insert into model_binding values(1)')
        operator_link.upgrade(db)
        operator_link.enroll(db)
        db.execute('insert into native_identity values(?)',(identity,))


def serve_http(cfg,stop,ready=None,*,capture=None):
    # Capture is a read-only startup operation; no SQLite executor is opened.
    ledger=NativeLedger(cfg) if capture is None else None
    class Handler(BaseHTTPRequestHandler):
        timeout=2
        def log_message(self,*args):
            pass

        def reply(self,status,body=b'',signature=None):
            self.send_response(status)
            self.send_header('Content-Type','application/json')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(body)))
            if signature:
                self.send_header('X-Hermes-MAC',signature)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path not in ('/v1/native/poll', '/v1/native/config'):
                return self.reply(404)
            try:
                import hashlib
                n=int(self.headers.get('Content-Length','0'))
                limit=65536 if self.path=='/v1/native/config' else 1048576
                require(0<n<=limit,'snapshot size')
                raw=self.rfile.read(n)
                secret=cfg['token'].encode()
                tag=b'config\0' if self.path=='/v1/native/config' else b'poll\0'
                mac=hmac.new(secret,tag+raw,'sha256').hexdigest()
                if not hmac.compare_digest(self.headers.get('X-Hermes-MAC',''),mac):
                    return self.reply(403)
                request=load(raw)
                if self.path=='/v1/native/config':
                    require(request['session']==cfg['session'] and request['mode']==cfg['native_mode'] and
                            abs(time.time()-request['wall'])<=3 and
                            request['account_hash']==hashlib.sha256(cfg['broker_account'].encode()).hexdigest(),
                            'invalid config identity')
                    cmd=dict(allowed_etfs=list(cfg.get('allowed_etfs',())))
                else:
                    if cfg['native_mode']=='editor':
                        require(request['snapshot'].get('editor') is True,'editor handshake')
                        request['snapshot']=editor_sample(cfg)
                    if capture is None:
                        cmd=poll(ledger,request,business(cfg))
                    else:
                        require(cfg['native_mode']=='broker_live' and request['mode']=='broker_live' and
                                request['session']==cfg['session'] and abs(time.time()-request['wall'])<=3 and
                                request['account_hash']==hashlib.sha256(cfg['broker_account'].encode()).hexdigest()
                                and request['snapshot'].get('ok') is True,'invalid read-only identity')
                        capture(request['snapshot'])
                        cmd={}
            except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
                print('QMT poll denied:',type(exc).__name__,flush=True)
                return self.reply(409)
            body=dump(cmd)
            signed=hmac.new(secret,b'reply\0'+mac.encode()+body,'sha256').hexdigest()
            self.reply(200,body,signed)
    try:
        with HTTPServer(('127.0.0.1',cfg['port']),Handler) as http:
            http.timeout=0.2
            if ready:
                ready(http.server_port)
            while not stop.is_set():
                http.handle_request()
    finally:
        if ledger is not None:
            ledger.close()


def transport(cfg):
    if 'sftp' in cfg:
        return SftpFiles(**cfg['sftp'])
    require(cfg['native_mode']=='editor','SFTP required for broker')
    from contextlib import nullcontext
    return nullcontext(LocalFiles(cfg['queue_root']))


def verify_broker_snapshot(proof, sample):
    from .native import STATES
    day = proof['trade_date']
    expected_orders = {(o['order_remark'], o['order_sysid'], o['symbol'], o['side'],
                        o['submitted_shares'], o['filled_shares'], decimal(o['price']), o['state'])
                       for o in proof['orders'] if o.get('order_sysid')}
    broker_orders = {(o['remark'], o['sysid'], o['symbol'], o['side'], o['quantity'],
                      o['filled'], decimal(o['price']), STATES.get(o['status']))
                     for o in sample['orders'] if o['day'] == day}
    expected_trades = {(f['market'], f['traded_id'], f['shares'], decimal(f['price']),
                        decimal(f['amount_cny']), f['traded_at']) for f in proof['trades']}
    broker_trades = {(d['symbol'][-2:], d['id'], d['quantity'], decimal(d['price']),
                      decimal(d['amount']), d['at']) for d in sample['deals'] if d['day'] == day}
    proof['orders_query_ok'] = proof['orders_query_ok'] and broker_orders == expected_orders
    proof['trades_query_ok'] = proof['trades_query_ok'] and broker_trades == expected_trades


def build_auto_snapshot(ledger, hb, *, quotes=None):
    versions = dict(ledger.db.execute('select symbol,version from holdings'))
    cycles = dict(ledger.db.execute('select symbol,cycle from holdings where total>0 and cycle is not null'))
    compact_quotes = {
        sym: {k: q[k] for k in ('ask', 'bid', 'at', 'tradeable') if k in q}
        for sym, q in (quotes or {}).items() if isinstance(q, dict)
    }
    return dict(
        schema_version=hb['schema_version'],
        environment=hb['environment'],
        bridge_mode=hb['bridge_mode'],
        account_alias=hb['account_alias'],
        sequence=hb['sequence'],
        snapshot_at=hb['snapshot_at'],
        reported_at=hb['reported_at'],
        cash_available=hb['cash_available'],
        cash_frozen=hb['cash_frozen'],
        total_asset=hb['total_asset'],
        positions=hb['positions'],
        position_versions=versions,
        position_cycles=cycles,
        quotes=compact_quotes,
    )


def sync(cfg,stop):
    ledger=NativeLedger(cfg,business_clock=lambda:business(cfg))
    operator_link.worker_event(ledger.db,'STARTING')
    ledger.db.execute('create table if not exists windows_sent(day text,window text,primary key(day,window))')
    auto_mode=is_auto(cfg)
    hb_interval=5.0 if auto_mode else 3.0
    last_hb=0
    last_snap=0.0
    last_snap_sig=None
    last_seq=0
    try:
        while not stop.is_set():
            try:
                conn=transport(cfg)
                with (closing(conn) if isinstance(conn,SftpFiles) else conn) as files:
                    while not stop.is_set():
                        now=business(cfg)
                        # Continue exporting outstanding receipts even if the QMT client is offline.
                        row=ledger.db.execute('select seen,snapshot from native_status where id=1').fetchone()
                        fresh=row and 0<=time.time()-row[0]<=5
                        sample=load(row[1]) if fresh else None
                        if not fresh:
                            operator_link.worker_event(ledger.db,'MODEL_OFFLINE')
                        else:
                            operator_link.worker_event(ledger.db,'ONLINE')
                        ledger.run_once(files,now,cfg,sample['quotes'] if fresh else {},bounded=True)
                        hb_published=None
                        if time.monotonic()-last_hb>=hb_interval and fresh:
                            window=scheduled_window(ledger.db,now,cfg['trading_days'])
                            if not window and not ledger.db.execute('select 1 from parents limit 1').fetchone():
                                window='RECOVERY'
                            marks=dict(sample['quotes'])
                            for position in sample['positions']:
                                if position['symbol'] not in marks:
                                    marks[position['symbol']]=dict(bid=str(decimal(position['market_value'])/integer(position['total_shares'],1)))
                            hb=heartbeat(ledger,now,cfg,marks,window=window)
                            if cfg['native_mode']=='editor' and 'buy_enabled_after' in hb:
                                after=clock(hb['buy_enabled_after']).timestamp()
                                hb['buy_enabled_after']=(clock(cfg['business_start'])+timedelta(seconds=after-cfg['windows_start'])).isoformat()
                            hb.update(cash_available=sample['available'],cash_frozen=sample['frozen'],
                                      total_asset=sample['asset'],positions=sample['positions'],
                                      snapshot_at=(now-timedelta(seconds=max(0,time.time()-row[0]))).isoformat())
                            if window and cfg['native_mode']!='editor':
                                # A dedicated account must disclose external activity as a discrepancy.
                                verify_broker_snapshot(hb['reconciliation'], sample)
                            if cfg['native_mode']=='broker_live' and not auto_mode:
                                from .first_trial import fingerprint
                                hb['trial_digest']=fingerprint(cfg['manifest'])
                            files.publish('heartbeat',validate('heartbeat',hb,ledger.scope),dump(hb))
                            hb_published=hb
                            last_seq=hb['sequence']
                            with ledger.db:
                                if hb.get('link_transitions'):
                                    ledger.db.execute('update operator_delivery set published=max(published,?)',
                                                      (hb['link_transitions'][-1]['id'],))
                                if window:
                                    ledger.db.execute('insert or ignore into windows_sent values(?,?)',(now.date().isoformat(),window))
                            last_hb=time.monotonic()
                        if auto_mode and fresh:
                            max_ev=ledger.db.execute('select coalesce(max(rowid),0) from events').fetchone()[0]
                            snap_sig=(tuple((p['symbol'],p['total_shares'],p['sellable_shares']) for p in sample['positions']),max_ev)
                            if snap_sig!=last_snap_sig or time.monotonic()-last_snap>=2.0:
                                snap_meta=hb_published or dict(
                                    schema_version=VERSION,environment=ledger.scope[0],bridge_mode=ledger.scope[1],
                                    account_alias=ledger.scope[2],sequence=last_seq,
                                    snapshot_at=(now-timedelta(seconds=max(0,time.time()-row[0]))).isoformat(),
                                    reported_at=now.isoformat(),cash_available=sample['available'],
                                    cash_frozen=sample['frozen'],total_asset=sample['asset'],positions=sample['positions'])
                                files.publish_snapshot(dump(build_auto_snapshot(ledger,snap_meta,quotes=sample['quotes'])))
                                last_snap_sig=snap_sig
                                last_snap=time.monotonic()
                        stop.wait(.35)
            except (OSError,EOFError):
                operator_link.worker_event(ledger.db,'RECONNECTING')
                stop.wait(1)
    finally:
        operator_link.worker_event(ledger.db,'OFFLINE')
        ledger.close()


def run(cfg,ready=None,stop=None):
    stop=stop or Event()
    failures=[]
    def worker():
        try:
            sync(cfg,stop)
        except Exception as exc:
            failures.append(exc)
        finally:
            stop.set()
    with owner(cfg['ledger']):
        t=Thread(target=worker,name='native-sftp')
        t.start()
        try:
            serve_http(cfg,stop,ready)
        finally:
            stop.set()
            t.join()
    if failures:
        raise RuntimeError('native SFTP worker stopped') from failures[0]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('enroll','serve'))
    parser.add_argument('--config',type=Path,required=True)
    args=parser.parse_args()
    cfg=load(args.config.read_bytes())
    if args.action=='serve':
        run(cfg)
    else:
        with owner(cfg['ledger']):
            conn=transport(cfg)
            with (closing(conn) if isinstance(conn,SftpFiles) else conn) as files:
                enroll(cfg,files)


if __name__=='__main__':
    main()
