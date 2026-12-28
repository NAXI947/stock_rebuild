"""OCTOP-triggered reference upkeep in the existing bounded worker queue.

Maintenance results never enter the Hermes direction/transaction decision path.
Only successfully published reference versions are consumed by later rounds.
"""
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from time import monotonic

import psycopg

from .ledger import encode, fingerprint
from .simulator import CHINA
from .left_right_backfill import BackfillQueue, Interrupted, QueueFull, LOCK, CAPACITY
from .stage2.maintenance_store import live_mapping, publish_mapping
from .stage2.penetration import missing_strategy_weights
from .stage2.reference_runtime import runtime_calendar, calendar_status
from .qq_message_fields import maintenance_fields
from .qq_templates import MESSAGE_FORMAT
from .maintenance_policy import (ACTIVE_MODES, HISTORY_ONLY_MODES, LEGACY_MODES, MODES, OPERATOR_MODES,
                                 allowed_window, completed_session, maintenance_attempt)

TERMINAL = {'SUCCEEDED','PARTIAL','FAILED','CANCELLED','SKIPPED','PAUSED'}
MAX_REQUESTS = 120
MAX_SECONDS = 12 * 60
# Next-morning ETF daily history (previous session): TickFlow batches of 200 products, one ex-factor
# and one daily K-line request each. The job budget leaves room for every catalogue product.
HISTORY_BATCH = 200
EOD_MAX_REQUESTS = 96
HISTORY_FAILURES_SHOWN = 8
# Operator history backfills from the workspace on one day; each has the eod job's request budget.
OPERATOR_DAILY_LIMIT = 6
GOOD_STATES = {'READY','OK','EMPTY','CURRENT','UNCHANGED','UPDATED','STORED','ALREADY_STORED','NOT_DUE'}


def _notification_key(job_id,result):
    return 'maintenance:'+job_id


class BackfillRefused(ValueError):
    """The operator history backfill cannot be queued now; ``code`` names the reason."""
    def __init__(self,code):
        super().__init__(code)
        self.code=code


class MaintenanceQueue:
    def __init__(self,ledger,calendar,*,paused=lambda:False):
        self.ledger,self.calendar,self.paused=ledger,calendar,paused
        self.queue=BackfillQueue(ledger,calendar)

    def repair_failed_weights(self, parent_id):
        """Operator replay of failed weight receipts from one completed scheduled job."""
        from .stage2.mapping_maintenance import VERSION, MAX_INDEXES, cni_identity
        if self.paused():
            raise ValueError('RELEASE_PAUSED')
        parent = self.queue.get(parent_id)
        if (parent.get('task') != 'etf_maintenance' or parent['mode'] not in ACTIVE_MODES
                or parent['status'] not in ('PARTIAL','FAILED')):
            raise ValueError('expected a failed or partial scheduled maintenance job')
        details = (parent.get('result') or {}).get('mapping_details') or {}
        with self.ledger._connect() as conn:
            failed = {row[0] for row in conn.execute(
                "SELECT request_key FROM left_right_backfill_requests WHERE ns=%s AND job_id=%s AND status='FAILED'",
                (self.ledger.ns, parent_id))}
        day = date.fromisoformat(parent['business_date'])
        period = parent['scheduled_date']
        targets = []
        for index in details.get('weights', {}):
            identity = cni_identity(index) or {}
            scope = dict(api='index_weight', params=dict(index_code=identity.get('data_index_code',index),
                start_date=(day-timedelta(days=62)).strftime('%Y%m%d'), end_date=day.strftime('%Y%m%d')),
                period=period, version=VERSION)
            if (fingerprint(['maintenance:index_weight',scope]) in failed
                    or fingerprint(['maintenance:weight_constituents', dict(index=index, period=period)]) in failed):
                targets.append(index)
        if not 1 <= len(targets) <= MAX_INDEXES:
            raise ValueError('no bounded failed index scope')
        remaining=parent['request_budget']-parent['requests_used']
        if remaining <= 0:
            raise ValueError('parent maintenance request budget exhausted')
        return self.queue.enqueue(dict(request_id='etf-weight-repair-'+parent_id, task='etf_maintenance',
            mode='weight_repair', parent_job_id=parent_id, repair_indexes=sorted(targets),
            scheduled_date=period, business_date=day.isoformat(), version='etf-weight-repair-v1'), min(remaining,MAX_REQUESTS,8*len(targets)))

    def prepare(self,mode,*,now=None):
        now=(now or datetime.now(CHINA)).astimezone(CHINA)
        if mode in LEGACY_MODES:
            return dict(state='SKIPPED',mode=mode,reason='SCHEDULE_REPLACED')
        if mode not in ACTIVE_MODES:
            raise ValueError('unknown maintenance mode')
        if self.paused():
            return dict(state='PAUSED',mode=mode)
        if not allowed_window(mode,now):
            return dict(state='SKIPPED',mode=mode,reason='OUTSIDE_MAINTENANCE_WINDOW',next_slot=MODES[mode])
        days=runtime_calendar(self.ledger,self.calendar,now)
        if now.date().isoformat() not in days:
            return dict(state='SKIPPED',mode=mode,reason='NOT_TRADING_DAY')
        completed=completed_session(days,now)
        if completed is None:
            return dict(state='SKIPPED',mode=mode,reason='NO_COMPLETED_SESSION')
        body=dict(request_id='etf-maint-'+now.date().isoformat()+'-'+mode,task='etf_maintenance',mode=mode,
                  business_date=completed,scheduled_date=now.date().isoformat(),version='etf-maintenance-v2')
        try:
            job=self.queue.enqueue(body,EOD_MAX_REQUESTS if mode in HISTORY_ONLY_MODES else MAX_REQUESTS)
        except QueueFull:
            return dict(state='SKIPPED',mode=mode,reason='MAINTENANCE_QUEUE_FULL',hermes='CONTINUES')
        return self.status(job['job_id'])

    def backfill_gate(self,*,now=None):
        """Whether an operator history backfill may be queued now, with the reason when it may not."""
        from .stage2.etf_statistics import FETCH_DAYS, history_window
        now=(now or datetime.now(CHINA)).astimezone(CHINA)
        today=now.date().isoformat()
        days=self.queue.calendar()
        with self.ledger._connect() as conn:
            active=conn.execute("SELECT job_id,status,body->>'mode' FROM left_right_backfill_jobs WHERE ns=%s "
                "AND body->>'task'='etf_maintenance' AND status IN ('QUEUED','RUNNING') "
                "ORDER BY created_at LIMIT 1",(self.ledger.ns,)).fetchone()
            used=conn.execute("SELECT count(*) FROM left_right_backfill_jobs WHERE ns=%s "
                "AND body->>'task'='etf_maintenance' AND body->>'mode'=ANY(%s) AND body->>'scheduled_date'=%s",
                (self.ledger.ns,sorted(OPERATOR_MODES),today)).fetchone()[0]
        reason=None
        if self.paused():
            reason='RELEASE_PAUSED'
        elif len(history_window(days,now,include_closed_today=True,size=FETCH_DAYS))<20:
            reason='INSUFFICIENT_CALENDAR'
        elif active:
            reason='MAINTENANCE_ACTIVE'
        elif today in days and maintenance_attempt(now):
            # The scheduled run of this window fetches the same products.
            reason='MAINTENANCE_WINDOW'
        elif used>=OPERATOR_DAILY_LIMIT:
            reason='BACKFILL_DAILY_LIMIT'
        return dict(allowed=reason is None,reason=reason,used_today=used,daily_limit=OPERATOR_DAILY_LIMIT,
                    active=dict(job_id=active[0],status=active[1],mode=active[2]) if active else None,
                    business_date=completed_session(days,now))

    def history_backfill(self,request_id,*,now=None):
        """Queue one operator run of the ETF daily history for every product with an incomplete window.

        The worker fetches the same TickFlow batches as the scheduled runs, under an attempt name of this
        request, so an earlier receipt is never replayed. The same ``request_id`` returns its job.
        """
        from .left_right_backfill import REQUEST_ID
        now=(now or datetime.now(CHINA)).astimezone(CHINA)
        if not isinstance(request_id,str) or not REQUEST_ID.fullmatch(request_id) or len(request_id)>60:
            raise ValueError('invalid backfill request id')
        request='etf-history-op-'+request_id
        with self.ledger._connect() as conn:
            known=conn.execute('SELECT job_id FROM left_right_backfill_jobs WHERE ns=%s AND request_id=%s',
                               (self.ledger.ns,request)).fetchone()
        if known:
            return self.status(known[0])
        gate=self.backfill_gate(now=now)
        if not gate['allowed']:
            raise BackfillRefused(gate['reason'])
        body=dict(request_id=request,task='etf_maintenance',mode='operator_history',
                  attempt_name='web-'+fingerprint(request)[:16],business_date=gate['business_date'],
                  scheduled_date=now.date().isoformat(),version='etf-maintenance-v2')
        return self.status(self.queue.enqueue(body,EOD_MAX_REQUESTS)['job_id'])

    def status(self,run_id):
        job=self.queue.get(run_id)
        if job.get('task')!='etf_maintenance':
            raise ValueError('not an ETF maintenance job')
        details=job.get('result') or {}
        result=dict(run_id=run_id,state=job['status'],mode=job['mode'],business_date=job['business_date'],
                    requests_used=job['requests_used'],request_budget=job['request_budget'],
                    result={k:details[k] for k in ('mapping','progress','hermes','items') if k in details},error=job.get('error_code'))
        if isinstance(job.get('result'),dict):
            result['feedback']=feedback(job,details,state=job['status'])
        with self.ledger._connect() as conn:
            event_key=_notification_key(run_id,details)
            row=conn.execute("SELECT state,attempts,error_code,delivery_receipt FROM outbox WHERE ns=%s AND event_key=%s AND target='octop'",
                             (self.ledger.ns,event_key)).fetchone()
        result['qq']=dict(state=row[0],attempts=row[1],error=row[2],receipt=json.loads(row[3]) if isinstance(row[3],str) else row[3]) if row else dict(state='NOT_QUEUED')
        result['qq']['event_key']=event_key
        return result


def feedback(body,result,*,state=None):
    mapping=result.get('mapping') or {}
    entries=result.get('items') or []
    failed=[item for item in entries if item.get('status') not in GOOD_STATES]
    outcome={'FAILED':'维护失败','PARTIAL':'部分完成','SUCCEEDED':'维护完成',
             'CANCELLED':'已取消','PAUSED':'已暂停','SKIPPED':'已跳过','QUEUED':'待执行','RUNNING':'执行中'}.get(state)
    lines=['【ETF资料维护｜'+MODES.get(body['mode'],body['mode'])+'】',
           ('执行日期 '+body['scheduled_date']+' · ' if body.get('scheduled_date') else '')+'资料日期 '+body['business_date']+' · '+(outcome or ('部分完成' if failed else '维护完成')),
           ('映射 '+str(mapping['sectors'])+'板块／'+str(mapping['products'])+'只ETF／'+str(mapping['weights'])+'个指数'
            if mapping else '映射待核（本轮未完成读取）'),
           '版本 '+str(mapping.get('version','本轮未读取'))]
    if result.get('next_action'):lines.append(result['next_action'])
    for item in entries[:12]:
        lines.append(str(item.get('label',item.get('dataset','资料')))+'：'+str(item.get('message') or item.get('status','UNKNOWN'))[:100])
    calendar=result.get('calendar') or {}
    if calendar.get('range_end'):
        lines.append('交易日历覆盖至 '+calendar['range_end'])
    detail=result.get('mapping_details') or {}
    if (detail.get('cache_members') or {}).get('error'):
        lines.append('本地成员缓存：缓存校验失败，保留当前映射')
    weights=detail.get('weights') or {}
    dated=[key+' '+str(value.get('as_of'))+('（新期资料待核验）' if value.get('pending_as_of') else '')
           for key,value in weights.items() if value.get('as_of')]
    if dated:lines.append('权重来源 '+ '；'.join(dated[:4]))
    issues=[]
    for group in ('members','weights','aum','weight_evidence'):
        for key,value in (detail.get(group) or {}).items():
            if value.get('status') in GOOD_STATES:
                continue
            if group=='members':
                reason=('历史名单'+str(value.get('as_of_date',''))+'可用；当期资料待补'
                        if value.get('status')=='RETAINED' and value.get('usable') is True else '名单待补')
            else:
                reason=str(value.get('error_kind') or value.get('error') or value.get('error_code') or value.get('reason') or value.get('status'))
            issues.append(key+' '+reason)
    if issues:lines.append('待补项 '+ '；'.join(issues[:4]))
    deferred=(detail.get('members_scope') or {}).get('deferred_count',0)
    if deferred:lines.append(f'本轮名额外{deferred}个板块待后续维护')
    overflow=(detail.get('members_scope') or {}).get('overflow_count',0)
    if overflow:lines.append(f'待补队列已满，另{overflow}个板块未纳入队列')
    lines.extend(['使用已核验资料，缺名单明确标待补；Hermes照常研判。','维护 '+body['request_id']])
    return '\n'.join(lines)[:1400]


def _latest_market_result(ledger, *, day=None):
    with ledger._connect() as conn:
        row=conn.execute("SELECT result FROM left_right_backfill_jobs WHERE ns=%s "
                         "AND body->>'task'='etf_maintenance' AND body->>'mode'='market' "
                         "AND status IN ('SUCCEEDED','PARTIAL','FAILED') "
                         "AND (%s::text IS NULL OR body->>'scheduled_date'=%s) "
                         "ORDER BY finished_at DESC LIMIT 1",(ledger.ns,day,day)).fetchone()
    return (json.loads(row[0]) if isinstance(row[0],str) else row[0]) if row and row[0] else {}


def _reference(executor,claim,request,checkpoint,now,result):
    from .data_updates_collect import UpdateTushare,collect_reference
    previous=_latest_market_result(executor.queue.ledger,
        day=now.date().isoformat() if claim.body['mode']=='retry' else None)
    failed={item.get('dataset') for item in previous.get('items',[])
            if item.get('status') not in GOOD_STATES}
    detail=previous.get('mapping_details') or {}
    identity_missing=(detail.get('identity_status')=='UNAVAILABLE'
        or any(row.get('error')=='IDENTITIES_UNAVAILABLE' for row in (detail.get('members') or {}).values()))
    datasets=[]
    with executor.queue.ledger._connect() as conn:
        for dataset in ('stock_basic','trade_cal'):
            last=conn.execute("SELECT max(collected_at) FROM supplier_batches WHERE api=%s",(dataset,)).fetchone()[0]
            due=last is None or (now-last.astimezone(CHINA)).total_seconds()>=7*86400
            if claim.body['mode']=='retry':
                due=last is None or dataset in failed or ('reference' in failed and due)
            elif dataset=='stock_basic' and identity_missing:
                due=True
            if due:datasets.append(dataset)
    if not datasets:
        result['items'].append(dict(dataset='reference',status='CURRENT',message='基础资料未到期，复用已存资料'))
        return
    try:
        client=UpdateTushare(executor.config, store=executor.queue.ledger)
    except (ValueError,TypeError,KeyError,OSError):
        result['items'].append(dict(dataset='reference',status='CONFIG_UNAVAILABLE',
                                    message='基础资料配置不可用，更新待补'))
        return
    body=dict(submitted_at=now.isoformat())
    day=date.fromisoformat(claim.body['business_date'])
    for dataset in datasets:
        checkpoint()
        try:
            receipt=collect_reference(executor.queue.ledger,client,dataset,day,body,request,checkpoint)
            result['items'].append(dict(dataset=dataset,status=receipt['status'],message=str(receipt.get('row_count',0))+'条已保存'))
        except (ValueError,TypeError,KeyError,OSError,psycopg.Error) as exc:
            result['items'].append(dict(dataset=dataset,status='FAILED',message=type(exc).__name__+'，更新待补'))


def _history_targets(ledger,mapping,calendar,now,mode):
    from .stage2.etf_statistics import select_targets
    if mode=='market' or mode in HISTORY_ONLY_MODES:
        return select_targets(ledger,mapping,calendar,now)
    from .stage2.penetration import research_products
    previous=_latest_market_result(ledger,day=now.date().isoformat())
    eligible=research_products(mapping,now)
    if not previous:
        return []
    if 'history_plan' in previous:
        planned = sorted(previous['history_plan'].items(), key=lambda pair: pair[1]['rank'])
        return [code for code, receipt in planned
                if receipt['status'] not in GOOD_STATES and code in eligible]
    failed=[item.get('etf_code') or str(item.get('label',''))[:9]
            for item in previous.get('items',[])
            if item.get('dataset')=='etf_history' and item.get('etf_code') and item.get('status') not in GOOD_STATES]
    if failed:
        return [code for code in dict.fromkeys(failed) if code in eligible]
    if not any(item.get('dataset')=='etf_history' for item in previous.get('items', [])):
        return select_targets(ledger,mapping,calendar,now)
    return []


def _history_items(targets):
    """One summary line for the whole history run, then the first products that still need a retry."""
    states={}
    for receipt in targets.values():
        states[receipt['status']]=states.get(receipt['status'],0)+1
    failed=[code for code in sorted(targets,key=lambda code: targets[code]['rank'])
            if targets[code]['status'] not in GOOD_STATES]
    parts=[f"日线就绪{states.get('READY',0)+states.get('ALREADY_STORED',0)}只"]
    if states.get('STORED'):parts.append(f"不足窗口{states['STORED']}只")
    if states.get('EMPTY'):parts.append(f"来源无数据{states['EMPTY']}只")
    if failed:parts.append(f"待补{len(failed)}只")
    items=[dict(dataset='etf_history',label='ETF历史统计',status='PARTIAL' if failed else 'READY',
                message='，'.join(parts),details=dict(products=len(targets),states=states))]
    for code in failed[:HISTORY_FAILURES_SHOWN]:
        receipt=targets[code]
        items.append(dict(dataset='etf_history',etf_code=code,label=code+'历史统计',status=receipt['status'],
                          message=receipt.get('error_kind') or receipt.get('error_code') or receipt['status']))
    return items


def execute_job(executor,claim):
    from .stage2.mapping_maintenance import maintain
    from .stage2.etf_statistics import refresh
    queue=executor.queue
    mode=claim.body['mode']
    repair=mode=='weight_repair'
    static=repair
    history_only=mode in HISTORY_ONLY_MODES
    operator=mode in OPERATOR_MODES
    started=monotonic()
    result=dict(items=[],progress={},hermes='CONTINUES')
    prior=queue.get(claim.job_id).get('result') or {}
    def checkpoint():
        if not queue.pulse(claim):
            raise Interrupted('LEASE_LOST_OR_CANCELLED')
        if executor.stop.is_set() or executor.paused():
            raise Interrupted('MAINTENANCE_PAUSED')
        if not executor.external_enabled():
            raise Interrupted('EXTERNAL_DISABLED')
        with queue.ledger._connect() as conn:
            elapsed=conn.execute('SELECT elapsed_seconds FROM left_right_backfill_jobs WHERE ns=%s AND job_id=%s',
                                (queue.ns,claim.job_id)).fetchone()[0]
        if monotonic()-started>=MAX_SECONDS or elapsed>=MAX_SECONDS:
            raise Interrupted('MAINTENANCE_TIME_BUDGET')
        if not static and not operator and not allowed_window(claim.body['mode'],datetime.now(CHINA)):
            raise Interrupted('MAINTENANCE_WINDOW_ENDED')
    def request(source,scope,operation):
        permitted={'weight_repair':{'maintenance:index_weight','maintenance:weight_constituents'}}
        if static and source not in permitted[mode]:
            raise ValueError('STATIC_REPAIR_SOURCE_FORBIDDEN')
        checkpoint()
        receipt=queue.request(claim,source,scope,operation)
        if (repair and receipt.get('status')=='FAILED'
                and (receipt.get('error_code') in ('TimeoutError','ConnectionResetError','URLError')
                     or receipt.get('error_kind')=='CONNECTION_FAILED')):
            # A second physical read consumes its own durable request slot. A
            # replay can reuse either receipt without issuing the same read twice.
            checkpoint()
            receipt=queue.request(claim,source,dict(scope,retry_attempt=2),operation)
        checkpoint()
        return receipt
    def progress(phase):
        result['progress']['phase']=phase
        queue.progress(claim,result)
    try:
        checkpoint()
        now=datetime.now(CHINA)
        if not static and not history_only:
            progress('REFERENCES')
            _reference(executor,claim,request,checkpoint,now,result)
        now=datetime.now(CHINA)
        calendar=[]
        if not static:
            calendar=runtime_calendar(queue.ledger,queue.calendar_source,now)
            result['calendar']=calendar_status(queue.ledger,queue.calendar_source,now)
        path=Path(os.environ.get('APP_MAPPING_FILE','/app/data/etf-mapping.json'))
        mapping=live_mapping(queue.ledger,path,now)
        if not static:
            # Freeze and persist the scope before unrelated mapping or document work can fail.
            if 'history_plan' in prior:
                result['history_plan'] = prior['history_plan']
            else:
                targets = _history_targets(queue.ledger,mapping,calendar,now,mode)
                result['history_plan'] = {code: dict(status='PENDING',rank=rank)
                                          for rank,code in enumerate(targets,1)}
            progress('HISTORY_SCOPE_SAVED')
        market={}
        if not repair and not history_only:
            with queue.ledger._connect() as conn:
                row=conn.execute("SELECT body FROM snapshot_state WHERE ns=%s AND dataset='market'",(queue.ns,)).fetchone()
            market=json.loads(row[0]) if row and isinstance(row[0],str) else row[0] if row else {}
        if repair:
            progress('WEIGHTS')
            targets=claim.body['repair_indexes']
            updated,summary=maintain(queue.ledger,mapping,{},[claim.body['business_date']],executor.config,executor.captures,
                now,request,checkpoint,mode=mode,repair_indexes=targets)
            outcomes=summary.get('weights',{})
            for index in targets:
                item=outcomes.get(index,{})
                resolved=(item.get('status') in ('CURRENT','UPDATED')
                          and (item.get('complete') is True or item.get('reason')=='BOND_REFERENCE_ONLY'))
                message=(f"地方债权重已归档，共 {item['row_count']} 只" if item.get('reason')=='BOND_REFERENCE_ONLY'
                         else item.get('error_kind') or item.get('reason') or ('成分权重已核验' if resolved else '权重依据待核验'))
                result['items'].append(dict(dataset='index_weight',label=index,
                    status='READY' if resolved else 'PARTIAL',message=message))
            count=sum(item['status']=='READY' for item in result['items'])
            summary.update(status='READY' if count==len(targets) else 'PARTIAL',
                           parent_job_id=claim.body['parent_job_id'],message=f'原任务指定的 {len(targets)} 个指数已处理，{count} 个核验通过。')
        elif operator:
            # History rows only: the published mapping stays as it is.
            updated,summary=mapping,dict(status='CURRENT',message='仅补采ETF日线，映射不变')
        elif history_only:
            # No reference work, but a changed admission rule table still republishes the products.
            from .stage2.product_admission import republish_admission
            updated,summary=republish_admission(mapping,mode)
        else:
            progress('MAPPING')
            updated,summary=maintain(queue.ledger,mapping,market,calendar,executor.config,executor.captures,
                                    now,request,checkpoint,mode=claim.body['mode'])
        result['mapping_details']=summary
        if updated['version']!=mapping['version']:
            # Budget exhaustion may publish completed items; cancellation or a
            # lost lease must not activate a new version. Lock makes this atomic.
            with queue.ledger._connect() as conn, conn.transaction():
                active=conn.execute("SELECT 1 FROM left_right_backfill_jobs WHERE ns=%s AND job_id=%s "
                    "AND claim_token=%s AND status='RUNNING' AND NOT cancel_requested "
                    "AND lease_until>clock_timestamp() FOR UPDATE",(queue.ns,claim.job_id,claim.token)).fetchone()
                if not active:
                    raise Interrupted('LEASE_LOST_OR_CANCELLED')
                if executor.stop.is_set() or executor.paused():
                    raise Interrupted('MAINTENANCE_PAUSED')
                publish_mapping(queue.ledger,updated,summary,connection=conn,expected_parent=mapping['version'])
        mapping=updated
        result['mapping']=dict(version=mapping['version'],sectors=len(mapping['sectors']),
                               products=len(mapping['products']),weights=len(mapping['weights']),
                               missing_strategy_weights=missing_strategy_weights(mapping, datetime.now(CHINA)))
        if not history_only:
            result['items'].append(dict(dataset='mapping',label='板块与ETF资料',status=summary.get('status','PARTIAL'),
                                        message=summary.get('message') or summary.get('status','已检查')))
        if not static:
            progress('ETF_HISTORY')
            history_config=Path(os.environ.get('APP_TICKFLOW_CONFIG','/app/automation/tickflow.json'))
            targets=result['history_plan']
            if not targets:
                result['items'].append(dict(dataset='etf_history',status='CURRENT',message='本轮无历史统计补采目标'))
            else:
                pending=[code for code in sorted(targets, key=lambda code: targets[code]['rank'])
                         if targets[code]['status'] not in GOOD_STATES]
                for start in range(0,len(pending),HISTORY_BATCH):
                    checkpoint()
                    batch=pending[start:start+HISTORY_BATCH]
                    # An operator run names its own attempt and is not bound to a maintenance window.
                    attempt=(dict(attempt='operator-'+claim.body['attempt_name'],operator=True) if operator
                             else dict(attempt=claim.body['mode']))
                    try:
                        update=refresh(queue.ledger,history_config,mapping,calendar,datetime.now(CHINA),
                                       symbols=batch,request=request,**attempt)
                        # A run that never reached the provider (window, calendar, configuration) has no
                        # per-product receipts; every product of the batch then carries the run state.
                        receipts=update.get('codes') or {code: dict(status=update['status']) for code in batch}
                    except (ValueError, TypeError, KeyError, OSError, psycopg.Error) as exc:
                        receipts={code: dict(status='FAILED',error_code=type(exc).__name__) for code in batch}
                    for code in batch:
                        targets[code]=dict(receipts.get(code) or dict(status='FAILED'),rank=targets[code]['rank'])
                    queue.progress(claim,result)
                result['items'].extend(_history_items(targets))
        result['progress']['phase']='COMPLETE'
        state='PARTIAL' if any(x.get('status') not in GOOD_STATES for x in result['items']) else 'SUCCEEDED'
    except Interrupted as exc:
        result['items'].append(dict(dataset='maintenance',status='PARTIAL',message=str(exc)))
        state='QUEUED' if str(exc)=='MAINTENANCE_PAUSED' else 'PARTIAL'
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,psycopg.Error) as exc:
        result['items'].append(dict(dataset='maintenance',status='FAILED',message=type(exc).__name__))
        state='PARTIAL' if result.get('mapping') else 'FAILED'
    result['feedback']=feedback(claim.body,result,state=state)
    # Save feedback and terminal job result together. QQ retries do not run maintenance again.
    with queue.ledger._connect() as conn, conn.transaction():
        saved=conn.execute("""UPDATE left_right_backfill_jobs SET
            status=CASE WHEN cancel_requested THEN 'CANCELLED' ELSE %s END,
            result=%s,error_code=NULL,claim_token=NULL,lease_until=NULL,
            elapsed_seconds=elapsed_seconds+greatest(0,extract(epoch FROM clock_timestamp()-last_active_at)),
            last_active_at=NULL,finished_at=CASE WHEN %s='QUEUED' AND NOT cancel_requested THEN NULL ELSE clock_timestamp() END
            WHERE ns=%s AND job_id=%s AND claim_token=%s AND status='RUNNING'
                AND lease_until>clock_timestamp() RETURNING status""",
            (state,encode(result),state,queue.ns,claim.job_id,claim.token)).fetchone()
        # The daily history-only run only notifies when it did not fully succeed; an operator run is
        # read on the collection page that queued it.
        notify=not operator and (not history_only or saved and saved[0]!='SUCCEEDED')
        from .module_policies import qq_on
        if (saved and notify and saved[0] not in ('CANCELLED','QUEUED')
                and qq_on(queue.ledger, os.environ.get('ENABLE_QQ_PUSH','false').lower()=='true',conn)):
            conn.execute("INSERT INTO outbox(ns,report_id,event_key,target,payload) VALUES(%s,%s,%s,'octop',%s) ON CONFLICT DO NOTHING",
                         (queue.ns,claim.job_id,_notification_key(claim.job_id,result),
                          encode(dict(format=MESSAGE_FORMAT,template_kind='maintenance',
                                      sections=maintenance_fields(claim.body,result,saved[0]),kind='etf_maintenance'))))
    return saved[0] if saved else 'LEASE_LOST'


class EodHistoryTrigger:
    """Submit the previous-session ETF history job to the unified maintenance queue once per trading day.

    The job itself runs in the BackfillExecutor with its own request budget, lease and receipts.
    """

    def __init__(self, queue, *, enabled, clock=None):
        self.queue, self.enabled = queue, enabled
        self.clock = clock or (lambda: datetime.now(CHINA))
        self.day = None
        self.status = None

    # Inside the 05:00-05:45 window of the next trading day: Tushare publishes a session's bars hours
    # after the close at a variable time, and the 06:00 data update and LEFT/RIGHT backfill follow.
    SUBMIT_FROM = time(5)

    def tick(self, _monotonic=None):
        now = self.clock().astimezone(CHINA)
        if (self.day == now.date().isoformat() or now.time() < self.SUBMIT_FROM
                or not allowed_window('eod_history', now) or not self.enabled()):
            return self.status
        result = self.queue.prepare('eod_history', now=now)
        if result.get('state') == 'PAUSED' or result.get('reason') == 'MAINTENANCE_QUEUE_FULL':
            self.status = result      # retried at the next tick inside the window
            return result
        self.day = now.date().isoformat()
        self.status = {k: result.get(k) for k in ('state', 'mode', 'reason', 'run_id', 'job_id')}
        return self.status


if __name__ == '__main__':
    import argparse
    from .runtime import _ledger, _paused
    parser = argparse.ArgumentParser(description='Requeue failed ETF weight sources from an existing scheduled run.')
    parser.add_argument('parent_job_id')
    args = parser.parse_args()
    job = MaintenanceQueue(_ledger(), [], paused=_paused()).repair_failed_weights(args.parent_job_id)
    print(json.dumps({key:job[key] for key in ('job_id','parent_job_id','status','repair_indexes')}))
