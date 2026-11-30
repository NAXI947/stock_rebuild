import json,os,sys
from datetime import timedelta
from tempfile import TemporaryDirectory
from pathlib import Path
import psycopg
from qmt_bridge.observation_account import ObservationAccount
from qmt_bridge.protocol import clock,load,dump
from qmt_bridge.service import pump
from qmt_bridge.transport import LocalFiles,QUEUES
cfg=json.loads(sys.argv[1]);label=cfg['label']; db='replay_'+label
assert db in ('replay_stage2','replay_exec')
with psycopg.connect('postgresql://postgres@127.0.0.1/'+db,autocommit=True) as conn, TemporaryDirectory() as temp:
 assert conn.execute('select current_database()').fetchone()==(db,)
 scope=tuple(conn.execute('select scope from qmt_account').fetchone()[0].split('/'))
 a=ObservationAccount(conn,scope)
 with conn.transaction(force_rollback=True):
  prior={seq:diff for seq,diff in conn.execute('select seq,differences from qmt_recon_result where not passed')}
  allsamples=[load(bytes(x[0])) for x in conn.execute('select raw from qmt_recon order by seq')]
  relevant=[s for s in allsamples if s['sequence'] in prior or s['sequence']==cfg['closing']]
  assert len(relevant)==len(prior)+1 and prior
  end=relevant[-1];now=clock(end['reported_at'])+timedelta(seconds=1)
  pid=conn.execute('select id from qmt_parent').fetchone()[0]
  up=clock(cfg['business_start'])+timedelta(microseconds=cfg['uploaded']-cfg['windows_start_us'])
  cutoff=max(s['sequence'] for s in allsamples if clock(s['reported_at'])<up)
  assert all((s['sequence']>cutoff)==(pid in s['reconciliation']['receipt_watermarks']) for s in relevant)
  # Rebuild only derived cursors in a disposable restore inside an always-rolled-back transaction.
  conn.execute('delete from qmt_recon_result');conn.execute('delete from qmt_recon')
  conn.execute('update qmt_account set snapshot=null,hb=0,halted=false')
  for q in QUEUES:(Path(temp)/q).mkdir()
  files=LocalFiles(Path(temp))
  for sample in reversed(relevant):a.heartbeat(sample,now)
  pump(a,files,now)
  assert conn.execute('select count(*) from qmt_recon_result').fetchone()==(0,)
  conn.execute('insert into qmt_observe_proof values(%s,%s,%s,%s,0,0)',(a.key,pid,cutoff,b'historical fixture'))
  pump(a,files,now)
  for sample in relevant:a.heartbeat(sample,now)
  pump(ObservationAccount(conn,scope),files,now)
  rows=conn.execute('select seq,passed from qmt_recon_result order by seq').fetchall()
  assert len(rows)==len(relevant) and all(r[1] for r in rows),rows
  controls={}
  for kind in ('cash','ahead','behind','disconnect','stalled_worker','future_clock'):
   import copy
   with conn.transaction(force_rollback=True):
    s=copy.deepcopy(relevant[0] if kind=='ahead' else end)
    conn.execute('delete from qmt_recon_result where seq=%s',(s['sequence'],))
    if kind=='cash':s['cash_available']='49999.00'
    if kind=='behind':s['reconciliation']['receipt_watermarks']={}
    if kind=='ahead':s['reconciliation']['receipt_watermarks']={pid:2}
    if kind=='stalled_worker':s['executor_progress_at']=(clock(s['reported_at'])-timedelta(seconds=31)).isoformat()
    if kind=='future_clock':s['reported_at']=(now+timedelta(seconds=2)).isoformat()
    if kind=='disconnect':s['qmt_connected']=False
    assert not a.reconcile(now,sample=s)
    assert conn.execute('select halted from qmt_account').fetchone()==(True,)
    controls[kind]=conn.execute('select differences from qmt_recon_result where seq=%s',(s['sequence'],)).fetchone()[0]
  late=now+timedelta(minutes=5)
  assert a.reconcile(late,sample=end) and not a.healthy(end,late)
  with conn.transaction(force_rollback=True):
   assert not a.reconcile(late,sample=end,acknowledge=True,operator='regression-stale-release')
  print(json.dumps(dict(stale_release_denied=True,expired_health_denied=True,scope=scope,original_failures=prior,received_descending=[s['sequence'] for s in reversed(relevant)],before_proof_results=0,verified=rows,replayed_results=len(rows),controls=controls,cutoff=cutoff)))
