"""Publish a fresh buy and protective exit to an isolated native editor session."""
import argparse
import json
import os
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from qmt_bridge.protocol import clock, dump, load, require
from qmt_bridge.server import Account
from qmt_bridge.service import pump
from qmt_bridge.strategy import Dispatch
from qmt_bridge.transport import LocalFiles


def run(conn,root,setup):
    alias=setup['alias']
    require(alias.startswith('resident-') and conn.execute('select current_database()').fetchone()==('qmt_native_test',),
            'dedicated native rehearsal required')
    a=Account(conn,('test','dry_run',alias),'50000.00')
    files=LocalFiles(root)
    day=clock(setup['business_start']).date()
    with conn.transaction():
        a.lock()
        conn.execute("""insert into qmt_position(scope,symbol,cycle,version,shares,basis,bought_on)
                     values(%s,'159253.SZ',%s,1,1200,1317.60,%s) on conflict do nothing""",
                     (a.key,'cycle-'+alias,day-timedelta(days=1)))
    results=[]
    for side in ('BUY','SELL','FINISH'):
        until=time.monotonic()+120
        while time.monotonic()<until:
            now=clock(setup['business_start'])+timedelta(seconds=time.time()-setup['server_start'])
            pump(a,files,now)
            cash,raw,halted,seq=a.lock()
            hb=load(bytes(raw)) if raw else {}
            completed=conn.execute('select count(*) from qmt_parent where scope=%s and terminal is not null',(a.key,)).fetchone()[0]
            # The isolated fresh account is released using the preserved first complete reconciliation.
            if halted and not results:
                rows=conn.execute('select raw from qmt_recon where scope=%s order by seq desc limit 1',(a.key,)).fetchall()
                if rows and bytes(rows[0][0])==bytes(raw):
                    a.reconcile(now,acknowledge=True,operator='isolated-native-editor')
            if hb.get('request_link_state')=='ACTIVE' and a.healthy(hb,now) and not a.lock()[2] and completed==len(results):
                break
            time.sleep(.18)
        else:
            raise TimeoutError('waiting for active account or previous terminal: '+side)
        if side=='FINISH':
            break
        buy=side=='BUY'
        symbol='159805.SZ' if buy else '159253.SZ'
        quote={'ask1_cny':'1.040','bid1_cny':'1.039'} if buy else {'bid1_cny':'1.098','ask1_cny':'1.099'}
        at=now.isoformat()
        item=dict(etf=symbol,id=alias+'-'+side,at=at,remaining=100 if buy else 1200,
                  action='BUY' if buy else 'EXIT',reason='REPORT_ENTRY' if buy else 'STOP_LOSS_HIT')
        if buy:
            item.update(budget='109.00',candidate=dict(reference_price='1.040'))
        with conn.transaction():
            a.lock()
            order=Dispatch(a)({},dict(at=at),item,quote,item['remaining'],None)
            require(order is not None,'authorization failed: '+str(item.get('last_block')))
        results.append(order['client_order_id'])
        a.publish(files)
        print('published',side,results[-1],flush=True)
    evidence=[]
    for pid in results:
        rows=conn.execute('select raw from qmt_event where scope=%s and parent=%s and applied order by rev',(a.key,pid)).fetchall()
        events=[load(bytes(r[0])) for r in rows]
        final=events[-1]
        require(final['is_final'] and final['reason_code']=='EDITOR_CALL_RETURN' and not final['fills']
                and final['filled_shares']==0 and len(final['children'])==1,'expected native editor outcome')
        child=final['children'][0]
        require(files.read('receipts_archive',pid+'__r'+str(final['revision'])+'.json')==bytes(rows[-1][0]),'archive')
        evidence.append(dict(parent=pid,symbol=final['symbol'],side=final['side'],remark=child['order_remark'],
                             shares=child['submitted_shares'],price=child['price'],states=[e['status'] for e in events],
                             reason=final['reason_code'],fills=0))
    cash,_,halted,_=a.lock()
    require(cash==Decimal('50000.00') and not halted,'closing isolated cash/halt')
    files.publish('observation_meta','native-verified.json',dump(dict(scope=alias,rows=evidence)))
    print('verified',len(evidence),flush=True)


if __name__=='__main__':
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    args=parser.parse_args()
    with psycopg.connect(os.environ['QMT_TEST_DSN'],autocommit=True) as db:
        run(db,args.root,load((args.root/'observation_meta'/'native-setup.json').read_bytes()))
