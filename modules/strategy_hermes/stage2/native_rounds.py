"""Durable, bounded handoff between native OCTOP cron and the single stock worker.

The API methods only enqueue validated data or read stored results. Collection,
MX and publication run in ``native_tick``; no model/HTTP call runs in submit.
"""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
import logging
import os
import re
from threading import Lock
from uuid import UUID, uuid4

import psycopg

from ..ledger import encode, fingerprint
from ..simulator import CHINA, moment, shares
from ..v22_views import read_live_account
from .inputs import SharedMarket, committed_market, mapping_file, shared_market, trading_days
from .market_snapshots import uses_live_etf_feed
from .reference_runtime import runtime_calendar
from .maintenance_store import live_mapping
from .octop_analyst import Laps, OctopAnalyst, research_sector_ids
from .octop_decision import PHASES
from .publish_timing import PublishTimer
from .compact_research import compact_sector, freeze_compact_request
from .research_contract import BOARD_FACTS, BUY_PRIORITY_CONTRACT, CONTRACT, SKILL_PATH, compact_instructions
from .postgres import BoundConnection, RoundClaim
from .worker import RequestBudget, SLOTS, due_round, planned_at, publish_round

ACTIVE = ('QUEUED', 'PREPARING', 'READY', 'SUBMITTED', 'PUBLISHING')
MAX_DECISIONS_BYTES = 256 * 1024
MAX_NATIVE_ANALYSIS_BYTES = 330_000
# A READY input at or above this share of the limit is reported once per round.
ANALYSIS_ALERT_TENTHS = 9
_SCOPED_FACTS_V1_INSTRUCTIONS = """这是当轮已冻结的后台共享数据。逐一判断 analysis.sectors，向 submit 工具提交 decisions 数组，每个 sector_id 恰好一项。
每项必填 sector_id、phase、evidence_refs。phase 为 NEW、MAINTAIN、STRENGTHEN、WEAKEN、RETREAT、UNKNOWN、NOT_COVERED、EVENT_ONLY。
新 numeric_contract=scoped-facts-v1 时，每项另填 fact_refs：从该板块 fact_catalog 的键选择至多4项，有板块数字事实时至少引用一项本板块事实。catalog明确区分单板块、成分股、全部已采集板块和已采集A股；数字及口径由程序按引用渲染。
evidence_refs 只能引用该板块 current.ref。没有 current 时用 NOT_COVERED 和空引用；有 current 时至少引用一个 current.ref。
NEW 需要 prior_active=false 且当轮证据支持新方向，无需 previous；MAINTAIN/STRENGTHEN/WEAKEN/RETREAT 需要 prior_active=true 和可比 previous。仅依赖前序比较的判断缺 previous，或支撑方向的证据不足/冲突时用 UNKNOWN。
previous 为已发布报告中的板块观测，独立于 prior_active；同日价格变化见 facts.board_return_change_ratio，跨日 previous 仅作历史背景。缺板块成分、个股报价或 IOPV 只影响对应指标，不单独要求整板块 UNKNOWN。先按已有板块证据判断；尚未进入活动方向可在 research.rationale 描述价格走势，phase 仍遵守上述交易方向语义，程序另行展示价格变化。
可选 core_stock_codes（至多4只）和 core_leader_codes（至多8只），只从本板块 stock_evidence.code 选择，保留核心领涨/中军与个股观察名单的区别。
仅 research_sector_ids 中的板块可加 research：role=MAINLINE/ROTATION/WATCH/EVENT_FIRST、rationale（90字内）、counter_evidence_status=FOUND/NOT_FOUND/NOT_CHECKED、counter_evidence_refs、invalidation_condition（60字内）、key_unknown（60字内）。反证引用可取本板块 current/previous/stock_evidence.ref。
新数字协议的 research.rationale 只写定性判断，当前涨跌、家数、比例等数值只通过 fact_refs 引用，不手抄数值；有来源的代码、日期和时间可原样引用。invalidation_condition 可以提出明确的未来假设阈值，不能写成已经发生的事实。即使没有深度research，也必须选择fact_refs，程序生成基础事实解释。数字事实不合约时仅该板块转待复核，原始判断保留。
新 etf_selection_contract=explicit-etfs-v1 时，每项必填 etf_choices（至多3个ETF代码，可空），只从本板块 etf_options.products[].etf 选择。独立判断已有真实关联、暴露、行情和资料缺口是否支持选择，不按程序旧阈值机械选代表；缺必要资料可观察并留空。NEW是板块方向状态，ETF选择是独立结果。身份、交易规则、可卖份额和成交时点由程序逐项核验。
不补写价格、权重或缺失事实，不调用其它行情来源或交易工具。完成提交后检查状态，只有 PUBLISHED 才反馈已保存，附报告编号和 QQ 状态；FAILED 原样反馈失败阶段与错误。"""

# Keep existing texts for READY jobs created before the instructions were stored.
# Changes to the prompt semantics must use a new prompt version.
_PROMPT_INSTRUCTIONS = {
    "scoped-facts-v1": _SCOPED_FACTS_V1_INSTRUCTIONS,
    "etf-representativeness-v1": _SCOPED_FACTS_V1_INSTRUCTIONS + (
        "\nETF观察项可在定性理由中引用，数值用 fact_refs。只选择 products 中的ETF，"
        "同源支持及暴露档位仅为研判事实，不自动形成选择。"
    ),
}


def _instructions(prompt_version):
    if prompt_version == BUY_PRIORITY_CONTRACT:
        return compact_instructions()
    if prompt_version == CONTRACT:
        return SKILL_PATH.with_name("scoped-facts-v2.txt").read_bytes().decode("utf-8")
    return _PROMPT_INSTRUCTIONS.get(prompt_version, _PROMPT_INSTRUCTIONS["scoped-facts-v1"])


_CONTEXT_CACHE_LOCK = Lock()
_CONTEXT_CACHE = {}
_CONTEXT_CACHE_LIMIT = 2


def _context_stamp(cutoff, mapping_ver, snapshot_id):
    return f"{cutoff or ''}:{mapping_ver or ''}:{snapshot_id or ''}"


def _cache_put_context(ns, run_id, stamp, ctx):
    if not stamp:
        return
    raw_json = ctx if isinstance(ctx, str) else encode(ctx)
    entry = (raw_json, len(raw_json.encode("utf-8")))
    key = (ns, str(run_id), stamp)
    with _CONTEXT_CACHE_LOCK:
        _CONTEXT_CACHE.pop(key, None)
        while len(_CONTEXT_CACHE) >= _CONTEXT_CACHE_LIMIT:
            _CONTEXT_CACHE.pop(next(iter(_CONTEXT_CACHE)))
        _CONTEXT_CACHE[key] = entry


def _cache_get_entry(ns, run_id, stamp):
    if not stamp:
        return None
    with _CONTEXT_CACHE_LOCK:
        hit = _CONTEXT_CACHE.get((ns, str(run_id), stamp))
    if hit is None:
        return None
    raw_json, byte_len = hit
    return json.loads(raw_json), byte_len


def _cache_get_context(ns, run_id, stamp):
    entry = _cache_get_entry(ns, run_id, stamp)
    return entry[0] if entry is not None else None


def _has_cached_context(ns, run_id):
    rid = str(run_id)
    with _CONTEXT_CACHE_LOCK:
        return any(k[0] == ns and k[1] == rid for k in _CONTEXT_CACHE)


def clear_context_cache():
    with _CONTEXT_CACHE_LOCK:
        _CONTEXT_CACHE.clear()


def _decode(raw):
    return json.loads(raw) if isinstance(raw, str) else raw


def _run_id(value):
    if not isinstance(value, str):
        raise ValueError('invalid native run id')
    try:
        return str(UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ValueError('invalid native run id') from exc


def _job_table(conn, ns, run_id):
    row = conn.execute('SELECT retry_of FROM native_round_attempts WHERE ns=%s AND run_id=%s',
                       (ns,run_id)).fetchone()
    return 'native_round_recovery_jobs' if row and row[0] else 'native_round_jobs'


_COVERAGE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_COVERAGE_LIST_LIMIT = 300


class DecisionCoverageError(ValueError):
    """The submitted sector set differs from the frozen input set; details are bounded IDs only."""

    def __init__(self, expected, submitted):
        super().__init__('DECISIONS_SECTOR_COVERAGE_MISMATCH')
        expected_set, seen, duplicate = set(expected), set(), []
        for sector_id in submitted:
            if sector_id in seen and sector_id not in duplicate:
                duplicate.append(sector_id)
            seen.add(sector_id)
        missing = [sector_id for sector_id in expected if sector_id not in seen]
        extra = list(dict.fromkeys(sector_id for sector_id in submitted if sector_id not in expected_set))

        def bounded(values):
            safe = [value for value in values if _COVERAGE_ID.fullmatch(value)]
            return safe[:_COVERAGE_LIST_LIMIT], len(values) - min(len(safe), _COVERAGE_LIST_LIMIT)

        missing, missing_omitted = bounded(missing)
        extra, extra_omitted = bounded(extra)
        duplicate, duplicate_omitted = bounded(duplicate)
        self.details = dict(expected_count=len(expected), submitted_count=len(submitted),
                            missing_sector_ids=missing, extra_sector_ids=extra,
                            duplicate_sector_ids=duplicate)
        omitted = dict(missing=missing_omitted, extra=extra_omitted, duplicate=duplicate_omitted)
        if any(omitted.values()):
            self.details['omitted_counts'] = omitted


def _validate_decisions(decisions, request):
    if not isinstance(decisions, list) or len(decisions) > 300:
        raise ValueError('decisions must be a bounded array')
    if len(encode(decisions).encode('utf-8')) > MAX_DECISIONS_BYTES:
        raise ValueError('decisions exceed size limit')
    ids = []
    for item in decisions:
        if not isinstance(item, dict) or not {'sector_id','phase','evidence_refs'} <= item.keys():
            raise ValueError('decision is missing required fields')
        allowed = {'sector_id','phase','evidence_refs','core_stock_codes','core_leader_codes','research','fact_refs','etf_choices'}
        if request.get('numeric_contract') == CONTRACT:
            allowed.add('buy_priority')
        if request.get('forecast_version') == 'v1':
            from .forecast_contract import trading_decision
            allowed.add('forecast')
            trading_decision(item, request)
        if set(item) - allowed:
            raise ValueError('unsupported decision field')
        if not isinstance(item['sector_id'], str) or not isinstance(item['phase'], str) or item['phase'] not in PHASES:
            raise ValueError('invalid sector or phase')
        refs = item['evidence_refs']
        if not isinstance(refs, list) or len(refs) > 64 or any(not isinstance(ref,str) for ref in refs):
            raise ValueError('invalid evidence references')
        ids.append(item['sector_id'])
    expected = list(request['evidence'])
    if len(ids) != len(set(ids)) or set(ids) != set(expected):
        raise DecisionCoverageError(expected, ids)


def _watch_product(row, brief):
    """A watch-only pair cannot be chosen: keep why, and drop what repeats it or the full record."""
    pair = row['representativeness']
    status = pair['representativeness_status']
    product = {'etf': row['etf']}
    if row.get('held'):
        product['held'] = True
    if brief > 1:
        return {**product, 'representativeness': {'representativeness_status': status}}
    if row.get('name') is not None:
        product['name'] = row['name']
    if row.get('exposure_basis') not in (None, 'COMPLETE'):
        product['exposure_basis'] = row['exposure_basis']
    kept = {field: pair[field] for field in ('known_exposure', 'exposure_tier', 'representativeness_status')}
    if pair['max_possible_exposure'] != pair['known_exposure'] or pair['upper_bound_status'] != 'PROVEN':
        kept.update(max_possible_exposure=pair['max_possible_exposure'], upper_bound_status=pair['upper_bound_status'])
    if pair['reason_codes'] != [status]:
        kept['reason_codes'] = pair['reason_codes']
    return {**product, 'representativeness': kept}


def _native_model_sector(evidence, *, brief=0):
    """Keep all decision options and reference IDs in the V3 tool response.

    brief: 0 full watch entries, 1 compact, 2 code and status only.
    """
    options = dict(evidence['etf_options'])
    compact = evidence.get('numeric_contract') == CONTRACT
    if compact:
        evidence = compact_sector(evidence)
        if 'support_facts' in options:
            fields = ('etf', 'family_id', 'source_sector_ids', 'phase_basis', 'direction_conflicts')
            options['support_facts'] = [{key: row[key] for key in fields} for row in options['support_facts']]
    option_fields = ('etf', 'name', 'index', 'weight_as_of', 'association_basis', 'exposure_basis', 'held',
                     'matched_count', 'quote', 'rule', 'trade_unit', 'execution_eligibility', 'execution_reasons')
    pair_fields = ('known_exposure', 'max_possible_exposure', 'upper_bound_status', 'exposure_tier',
                   'representativeness_status', 'reason_codes')
    stat_fields = ('value', 'unit', 'status', 'as_of_date', 'source', 'covered_days', 'required_days')
    for key in ('products', 'observation_products'):
        products = []
        for row in options.get(key, ()):
            if brief and key == 'observation_products':
                watch = _watch_product(row, brief)
                if compact and not row.get('rule', {}).get('verified'):
                    watch.update(execution_eligibility=row['execution_eligibility'],
                                 execution_reasons=row['execution_reasons'])
                products.append(watch)
                continue
            product = {field: row[field] for field in option_fields if row.get(field) is not None}
            pair = row['representativeness']
            product['representativeness'] = {field: pair[field] for field in pair_fields}
            stats = {
                stat: {field: row['reference_stats'][stat][field] for field in stat_fields
                       if row['reference_stats'][stat].get(field) is not None}
                for stat in (('aum_yuan',) if compact else ('aum_yuan', 'adv20', 'adv5'))
            }
            for stat in stats.values():
                if 'value' in stat:
                    # Disambiguate large currency values from contact numbers.
                    stat['value'] = format(Decimal(stat['value']), 'E')
                elif compact:
                    stat['value'] = None
            product['reference_stats'] = stats
            if compact:
                if not row.get('rule', {}).get('verified'):
                    product.pop('rule', None)
                if key == 'products':
                    for field in ('matched_weighted_ret', 'rising_exposure_share',
                                  'active12_overlap_weight', 'active12_overlap_count'):
                        product[field] = row[field]
                    turnover = pair.get('observed_turnover', {})
                    product['observed_turnover'] = {field: turnover.get(field)
                                                    for field in ('mean_amount_cny', 'sessions')}
            products.append(product)
        options[key] = products
    catalog = {key: {'scope': fact['scope'], 'text': fact['text']}
               for key, fact in evidence['fact_catalog'].items() if not compact or key in BOARD_FACTS}
    return {**evidence, 'etf_options': options, 'fact_catalog': catalog}


ANALYSIS_FORMAT = 'compact-tables-v1'
# Empty values carry meaning for these keys (no observation, no candidate), so they stay present.
_KEEP_EMPTY = frozenset(('current', 'previous', 'products', 'held', 'prior_active'))
_SECTOR_CONSTANTS = ('trade_date', 'numeric_contract', 'etf_selection_contract')
_SHARED_SECTOR = ('data_as_of',)
_SHARED_OPTIONS = ('method', 'mapping_version')
_STOCK_COLUMNS = ('ref', 'code', 'name', 'observed_at', 'return_ratio', 'amount_cny', 'meta')
_WATCH_COLUMNS = ('etf', 'representativeness_status', 'exposure_tier', 'known_exposure', 'held')


def _prune(value, key=None):
    if isinstance(value, dict):
        return {k: _prune(v, k) for k, v in value.items()
                if k in _KEEP_EMPTY or v not in (None, '', [], {})}
    if isinstance(value, list):
        return [_prune(item) for item in value]
    return value


def _table(rows, columns):
    present = [column for column in columns if any(row.get(column) is not None for row in rows)]
    return {'columns': present, 'rows': [[row.get(column) for column in present] for row in rows]}


def _compact_transport(view):
    """Model view without repeated keys: shared constants once, stock and watch rows as tables.

    Values are unchanged. Watch-only ETFs keep code, status, tier, known exposure and holding; their
    names move to ``etf_reference``. Decision references (sector_id, current/previous ref, stock ref,
    products[].etf, fact_catalog keys) keep their original names and values.
    """
    sectors = view['sectors']
    shared = {}
    for key in _SHARED_SECTOR:
        values = {encode(row.get(key)) for row in sectors}
        if sectors and len(values) == 1:
            shared[key] = sectors[0].get(key)
    options_shared = {}
    for key in _SHARED_OPTIONS:
        values = {encode((row.get('etf_options') or {}).get(key)) for row in sectors}
        if sectors and len(values) == 1:
            options_shared[key] = (sectors[0].get('etf_options') or {}).get(key)
    names = {}
    compact = []
    for row in sectors:
        row = {key: value for key, value in row.items()
               if key not in shared and not (key in _SECTOR_CONSTANTS and value == view.get(key))}
        options = {key: value for key, value in (row.get('etf_options') or {}).items() if key not in options_shared}
        watch = []
        for item in options.get('observation_products', ()):
            pair = item.get('representativeness') or {}
            if item.get('name') is not None:
                names.setdefault(item['etf'], item['name'])
            watch.append(dict(etf=item['etf'], held=True if item.get('held') else None,
                              **{key: pair.get(key) for key in _WATCH_COLUMNS[1:4]}))
        if watch:
            options['observation_products'] = _table(watch, _WATCH_COLUMNS)
        elif 'observation_products' in options:
            options.pop('observation_products')
        row['etf_options'] = options
        if row.get('stock_evidence'):
            row['stock_evidence'] = _table(row['stock_evidence'], _STOCK_COLUMNS)
        compact.append(_prune(row))
    if options_shared:
        shared['etf_options'] = options_shared
    result = {**{key: value for key, value in view.items() if key != 'sectors'},
              'analysis_format': ANALYSIS_FORMAT, 'shared': shared, 'sectors': compact}
    if names:
        result['etf_reference'] = {code: {'name': name} for code, name in sorted(names.items())}
    return result


def _bounded_native_analysis(analysis):
    if analysis.get('numeric_contract') == CONTRACT:
        market_facts = {}
        for sector in analysis['sectors']:
            for key in ('market_boards', 'market_stocks'):
                if key in sector['fact_catalog']:
                    fact = sector['fact_catalog'][key]
                    market_facts[key] = {field: fact[field] for field in ('scope', 'text')}
        analysis = {**analysis, 'market_facts': market_facts}
    # The new contract shows observations in a compact form on every round.
    compact = analysis.get('numeric_contract') == CONTRACT
    for brief in ((1, 2) if compact else (0, 1, 2)):
        view = {**analysis, 'sectors': [_native_model_sector(row, brief=brief) for row in analysis['sectors']]}
        if compact:
            view = _compact_transport(view)
        if len(encode(view).encode('utf-8')) <= MAX_NATIVE_ANALYSIS_BYTES:
            return view
    raise ValueError('native analysis exceeds transport budget')


def _alert_analysis_size(ledger, job, analysis, at):
    """Queue one QQ status notice when the model input nears the transport limit; never changes the input."""
    size = len(encode(analysis).encode('utf-8'))
    limit = MAX_NATIVE_ANALYSIS_BYTES
    if size * 10 < limit * ANALYSIS_ALERT_TENTHS:
        return None
    from ..qq_message_fields import status_fields
    from ..qq_templates import MESSAGE_FORMAT
    run_id, claim = job['run_id'], job['claim']
    fields = status_fields('板块轮动·ETF穿透 ' + claim.slot, 'READY', at=at, task_id=run_id,
                           result=f'本轮研判输入 {size:,} 字节，为上限 {limit:,} 字节的 {size * 100 / limit:.1f}%',
                           reason=f'研判输入达到上限的 {ANALYSIS_ALERT_TENTHS * 10}%，继续增长会使轮次在准备阶段失败',
                           next_action='本轮照常研判；请关注候选与观察 ETF 数量',
                           qq='本条为容量提醒')
    fields['status'] = '🟡 研判输入接近上限'
    payload = dict(format=MESSAGE_FORMAT, template_kind='status', sections=fields, kind='task_status')
    # report_id differs from the run id so a later failure notice for this run is still queued.
    with ledger._connect() as conn:
        conn.execute("""INSERT INTO outbox(ns,report_id,event_key,target,payload) VALUES(%s,%s,%s,'octop',%s)
            ON CONFLICT DO NOTHING""",
                     (ledger.ns, 'input-size:' + run_id, 'task-status:research-input:' + run_id, encode(payload)))
    return size


class NativeRounds:
    def __init__(self, ledger, calendar, paused=lambda: False):
        self.ledger, self.calendar, self.paused = ledger, calendar, paused

    def clock(self, now=None):
        if now is not None and self.ledger.origin != 'FROZEN':
            raise ValueError('explicit clock requires frozen inputs')
        return moment(now) if isinstance(now, str) else (now or datetime.now(CHINA)).astimezone(CHINA)

    def prepare(self, slot, now=None):
        if slot not in SLOTS:
            raise ValueError('unknown Hermes round slot')
        if self.paused():
            return dict(state='PAUSED', error='RELEASE_PAUSED')
        clock = self.clock(now)
        day = clock.date().isoformat()
        days = runtime_calendar(self.ledger,self.calendar,clock)
        if day not in days:
            return dict(state='SKIPPED', trade_date=day, slot=slot, reason='NON_TRADING_DAY')
        from .native_recovery import consume
        recovery = consume(self,day,slot,clock)
        if recovery:
            return self.status(recovery)
        with self.ledger._connect() as conn:
            found = conn.execute('SELECT run_id FROM native_round_jobs WHERE ns=%s AND trade_date=%s AND slot=%s',
                                 (self.ledger.ns,day,slot)).fetchone()
            previous = conn.execute('SELECT state,report_id,error_code FROM round_tasks WHERE ns=%s AND trade_date=%s AND slot=%s',
                                    (self.ledger.ns,day,slot)).fetchone()
        if found:
            return self.status(str(found[0]))
        if previous:
            return dict(state=previous[0], trade_date=day, slot=slot, report_id=previous[1], error=previous[2],
                        reason='EXISTING_ROUND', source='existing-worker')
        due = due_round(clock,days)
        if due is None or due[1] != slot:
            return dict(state='SKIPPED', trade_date=day, slot=slot, reason='OUTSIDE_ROUND_WINDOW')
        run_id = str(uuid4())
        with self.ledger._connect() as conn:
            row = conn.execute('''INSERT INTO native_round_jobs(ns,run_id,trade_date,slot,state)
                VALUES(%s,%s,%s,%s,'QUEUED') ON CONFLICT(ns,trade_date,slot) DO NOTHING RETURNING run_id''',
                (self.ledger.ns,run_id,day,slot)).fetchone()
            if row is None:
                run_id = str(conn.execute('SELECT run_id FROM native_round_jobs WHERE ns=%s AND trade_date=%s AND slot=%s',
                                         (self.ledger.ns,day,slot)).fetchone()[0])
        return self.status(run_id)

    def status(self, run_id):
        run_id = _run_id(run_id)
        with self.ledger._connect() as conn:
            row = conn.execute('''SELECT j.trade_date,j.slot,j.state,j.expires_at,j.error_code,
                CASE WHEN j.state='READY' THEN j.context->'analysis' ELSE NULL END,
                j.context->>'instructions',
                j.context->'request'->'etf_policy'->>'prompt_version',
                t.state,t.report_id,t.error_code,j.expires_at<=clock_timestamp(),j.failure_stage
                FROM native_round_attempts j LEFT JOIN round_tasks t
                ON (t.ns,t.trade_date,t.slot)=(j.ns,j.trade_date,j.slot)
                WHERE j.ns=%s AND j.run_id=%s''', (self.ledger.ns,run_id)).fetchone()
            if row is None:
                raise ValueError('native run not found')
            (day,slot,state,expires,error,context,instructions,prompt_version,
             round_state,report_id,round_error,expired,failure_stage) = row
            if round_state == 'PUBLISHED' and state != 'FAILED':
                state,error = 'PUBLISHED',None
            elif state in ACTIVE and (expired or round_state == 'FAILED'):
                failure_stage = 'PREPARE' if state in ('QUEUED','PREPARING') else 'ANALYZE' if state == 'READY' else 'PUBLISH'
                state,error = 'FAILED',round_error or 'NATIVE_ROUND_DEADLINE'
            result = dict(run_id=run_id,state=state,trade_date=day.isoformat(),slot=slot,
                          expires_at=expires.astimezone(CHINA).isoformat(),error=error)
            if state == 'FAILED':
                result['stage'] = failure_stage
            if state == 'READY':
                result.update(analysis=_decode(context), instructions=instructions or _instructions(prompt_version))
            if state == 'PUBLISHED':
                raw = conn.execute("SELECT payload FROM events WHERE ns=%s AND kind='report' AND id=%s",
                                   (self.ledger.ns,report_id)).fetchone()
                report = _decode(raw[0]) if raw else {}
                body = _decode(report.get('raw','{}'))
                delivery = conn.execute("SELECT state,attempts,error_code,delivery_receipt,payload FROM outbox WHERE ns=%s AND report_id=%s AND target='octop'",
                                        (self.ledger.ns,report_id)).fetchone()
                result.update(report_id=report_id,published_at=report.get('at'),summary=body.get('summary'),
                              report_status=report.get('status'),
                              qq=dict(state=delivery[0],attempts=delivery[1],error=delivery[2],
                                      receipt=_decode(delivery[3]) if delivery[3] else None) if delivery else dict(state='NOT_QUEUED'))
                from .report_enrichment import read_enrichment
                enrich = read_enrichment(conn, self.ledger.ns, report_id)
                if enrich is not None:
                    result['detail_status'] = enrich['detail_status']
                    if enrich['detail_banner']:
                        result['detail_banner'] = enrich['detail_banner']
                elif (report.get('input_meta') or {}).get('detail_status'):
                    result['detail_status'] = report['input_meta']['detail_status']
                recovery = report.get('input_meta',{}).get('manual_recovery')
                if recovery:
                    result['manual_recovery'] = recovery
                payload = _decode(delivery[4]) if delivery else {}
                text = payload.get('text')
                if isinstance(text,str) and text:
                    result['feedback'] = text[:1500]
                elif payload.get('format') == 'qq-template-v2':
                    from ..qq_templates import render_message
                    try:
                        result['feedback']=render_message('research',payload.get('sections',{}))['text']
                    except (OSError,ValueError,TypeError):
                        result['feedback']='报告已保存；QQ正文排版待处理。报告 '+str(report_id)
                else:
                    sections = payload.get('sections')
                    if not isinstance(sections,dict) and report:
                        from .notifications import brief_sections
                        orders = conn.execute('''SELECT c.etf,o.action,o.remaining_quantity,o.status,
                            o.evidence->>'eligible_at',(o.evidence->>'report_id'=%s),o.evidence->>'last_block',
                            o.evidence->>'trigger_reason',o.evidence->>'trigger_price',o.target_quantity
                            FROM simulation_orders o JOIN cycles c ON (c.ns,c.id)=(o.ns,o.cycle_id)
                            WHERE o.ns=%s AND (o.status='PENDING' OR o.evidence->>'report_id'=%s)
                            ORDER BY o.requested_at DESC,c.etf,o.action''',
                            (report_id,self.ledger.ns,report_id)).fetchall()
                        sections = brief_sections(slot,report,orders)
                    sections = sections or {}
                    lines = []
                    for key,label in (('title',''),('clock',''),('market','市场 '),('leaders',''),
                                      ('boards','板块 '),('etf_candidates','ETF候选 '),('etf_watch','ETF穿透观察 '),
                                      ('etf_blocked','ETF穿透待核验 '),('stocks','个股观察 '),('simulation','模拟节点 ')):
                        value = sections.get(key)
                        if isinstance(value,str) and value.strip():
                            lines.append(label+value)
                    lines.extend(line for line in sections.get('details',[]) if isinstance(line,str))
                    result['feedback'] = '\n'.join(lines)[:1500]
            return result

    def submit(self, run_id, decisions):
        from time import monotonic, process_time
        run_id = _run_id(run_id)
        if self.paused():
            return dict(run_id=run_id,state='PAUSED',error='RELEASE_PAUSED')
        t0, c0 = monotonic(), process_time()
        submit_mode = 'repair'
        with self.ledger._connect() as conn, conn.transaction():
            table = _job_table(conn,self.ledger.ns,run_id)
            t_dec = monotonic()
            row = conn.execute(f'''SELECT trade_date,slot,state,context IS NOT NULL,
                context->'request'->>'numeric_contract',
                ARRAY(SELECT jsonb_object_keys(COALESCE(context->'request'->'evidence', '{{}}'::jsonb))),
                decision_hash,expires_at>clock_timestamp(), context->'request'->>'forecast_version'
                FROM {table} WHERE ns=%s AND run_id=%s FOR UPDATE''', (self.ledger.ns,run_id)).fetchone()
            decode_sec = monotonic() - t_dec
            if row is None:
                raise ValueError('native run not found')
            day,slot,state,has_context,num_contract,evidence_keys,previous,valid,forecast_version = row
            if not has_context or state in ('QUEUED','PREPARING'):
                raise ValueError('native inputs are not ready')
            min_request = dict(numeric_contract=num_contract,forecast_version=forecast_version,
                               evidence=dict.fromkeys(evidence_keys or (), {}))
            t_val = monotonic()
            _validate_decisions(decisions, min_request)
            validate_sec = monotonic() - t_val
            digest = fingerprint(decisions)
            if previous and previous != digest:
                raise ValueError('native decisions already submitted with different content')
            if state == 'READY' and valid:
                submit_mode = 'first'
                conn.execute(f'''UPDATE {table} SET decisions=%s,decision_hash=%s,
                    state='SUBMITTED',updated_at=clock_timestamp() WHERE ns=%s AND run_id=%s''',
                    (encode(decisions),digest,self.ledger.ns,run_id))
                submit_sec = monotonic() - t0
                submit_cpu = process_time() - c0
                metrics = dict(
                    schema='publish-seconds-v1',
                    submit_mode=submit_mode,
                    stages=dict(submit_validate=dict(
                        parent=None, total=round(submit_sec, 4), self=round(submit_sec, 4),
                        cpu=round(submit_cpu, 4), calls=1)),
                    sub=dict(submit_validate=dict(
                        context_decode_seconds=round(decode_sec, 4),
                        validate_seconds=round(validate_sec, 4))),
                    counts=dict(decisions_bytes=len(encode(decisions).encode('utf-8'))),
                )
                try:
                    with conn.transaction():
                        conn.execute('''INSERT INTO native_round_publish_metrics
                            (ns,run_id,trade_date,slot,submit_mode,submitted_at,result_state,publish_seconds,updated_at)
                            VALUES(%s,%s,%s,%s,%s,clock_timestamp(),'SUBMITTED',%s,clock_timestamp())
                            ON CONFLICT (ns,run_id) DO UPDATE SET
                                submit_mode=EXCLUDED.submit_mode,
                                submitted_at=COALESCE(native_round_publish_metrics.submitted_at, EXCLUDED.submitted_at),
                                publish_seconds=EXCLUDED.publish_seconds,
                                updated_at=clock_timestamp()''',
                            (self.ledger.ns,run_id,day,slot,submit_mode,encode(metrics)))
                except psycopg.Error as exc:
                    logging.getLogger(__name__).warning('publish metrics submit save skipped: %s', type(exc).__name__)
            elif previous == digest:
                submit_mode = 'duplicate'
        return self.status(run_id)

    def expire(self):
        with self.ledger._connect() as conn, conn.transaction():
            for table in ('native_round_jobs','native_round_recovery_jobs'):
                # Reconcile after-commit crashes; failed parent remains historical.
                conn.execute(f'''UPDATE {table} j SET state='PUBLISHED',report_id=t.report_id,error_code=NULL,
                    updated_at=clock_timestamp() FROM round_tasks t
                    WHERE (t.ns,t.trade_date,t.slot)=(j.ns,j.trade_date,j.slot) AND j.ns=%s
                    AND j.state NOT IN ('PUBLISHED','FAILED') AND t.state='PUBLISHED' ''',(self.ledger.ns,))
                rows = conn.execute(f'''UPDATE {table} SET failure_stage=CASE
                    WHEN state IN ('QUEUED','PREPARING') THEN 'PREPARE' WHEN state='READY' THEN 'ANALYZE' ELSE 'PUBLISH' END,
                    state='FAILED',error_code='NATIVE_ROUND_DEADLINE',
                    updated_at=clock_timestamp() WHERE ns=%s AND state NOT IN ('PUBLISHED','FAILED')
                    AND expires_at<=clock_timestamp() RETURNING trade_date,slot,lease_token''',(self.ledger.ns,)).fetchall()
                for day,slot,token in rows:
                    conn.execute('''UPDATE round_tasks SET state='FAILED',error_code='NATIVE_ROUND_DEADLINE',
                        lease_token=NULL,lease_until=NULL WHERE ns=%s AND trade_date=%s AND slot=%s
                        AND state='RUNNING' AND lease_token=%s''',(self.ledger.ns,day,slot,token))

    def _start(self, run_id):
        from time import monotonic
        from ..module_policies import managed,lock,freeze_news
        t_start = monotonic()
        with self.ledger._connect() as conn, conn.transaction():
            if managed(self.ledger):
                lock(conn,self.ledger.ns)
            table = _job_table(conn,self.ledger.ns,run_id)
            parent = 'retry_of' if table == 'native_round_recovery_jobs' else 'NULL::uuid'
            has_cached = _has_cached_context(self.ledger.ns, run_id)
            t_q = monotonic()
            if has_cached:
                row = conn.execute(f'''SELECT trade_date,slot,state,lease_token,expires_at,
                    context->>'cutoff',context->'mapping'->>'version',
                    context->'request'->>'market_snapshot_id',decisions,{parent}
                    FROM {table} WHERE ns=%s AND run_id=%s AND expires_at>clock_timestamp() FOR UPDATE''',
                    (self.ledger.ns,run_id)).fetchone()
            else:
                row = conn.execute(f'''SELECT trade_date,slot,state,lease_token,expires_at,
                    NULL::text,NULL::text,NULL::text,decisions,{parent}
                    FROM {table} WHERE ns=%s AND run_id=%s AND expires_at>clock_timestamp() FOR UPDATE''',
                    (self.ledger.ns,run_id)).fetchone()
            row_lock_sec = monotonic() - t_q
            if row is None:
                return None
            day,slot,state,token,expires,ctx_cutoff,ctx_map_ver,ctx_snap_id,decisions,retry_of = row
            if state not in ('QUEUED','PREPARING','SUBMITTED','PUBLISHING'):
                return None
            news = freeze_news(conn,self.ledger.ns,day) if managed(self.ledger) else None
            task = conn.execute('SELECT state,lease_token FROM round_tasks WHERE ns=%s AND trade_date=%s AND slot=%s',
                                (self.ledger.ns,day,slot)).fetchone()
            if state == 'QUEUED' and task is None:
                token = uuid4()
                conn.execute('''INSERT INTO round_tasks(ns,trade_date,slot,planned_at,state,lease_token,lease_until,attempts)
                    VALUES(%s,%s,%s,%s,'RUNNING',%s,%s,1)''',
                    (self.ledger.ns,day,slot,planned_at(day.isoformat(),slot),token,expires))
                task = ('RUNNING',token)
            if task is None or task[0] != 'RUNNING' or task[1] != token:
                stage = 'PREPARE' if state in ('QUEUED','PREPARING') else 'PUBLISH'
                conn.execute(f"UPDATE {table} SET state='FAILED',error_code='ROUND_OWNERSHIP_LOST',failure_stage=%s WHERE ns=%s AND run_id=%s",
                             (stage,self.ledger.ns,run_id))
                return None
            next_state = 'PREPARING' if state in ('QUEUED','PREPARING') else 'PUBLISHING'
            conn.execute(f'''UPDATE {table} SET state=%s,lease_token=%s,updated_at=clock_timestamp()
                WHERE ns=%s AND run_id=%s''',(next_state,token,self.ledger.ns,run_id))
            queue_wait_sec = None
            queue_busy_count = 0
            submit_seed = None
            if next_state == 'PUBLISHING':
                try:
                    with conn.transaction():
                        mrow = conn.execute('''UPDATE native_round_publish_metrics
                            SET publish_claimed_at=COALESCE(publish_claimed_at, clock_timestamp()),
                                updated_at=clock_timestamp()
                            WHERE ns=%s AND run_id=%s
                            RETURNING EXTRACT(EPOCH FROM (publish_claimed_at - submitted_at)),
                                      queue_busy_count, publish_seconds''',
                            (self.ledger.ns, run_id)).fetchone()
                        if mrow:
                            queue_wait_sec = float(mrow[0]) if mrow[0] is not None else None
                            queue_busy_count = int(mrow[1] or 0)
                            submit_seed = _decode(mrow[2]) if mrow[2] else None
                except psycopg.Error as exc:
                    logging.getLogger(__name__).warning('publish metrics claim skipped: %s', type(exc).__name__)
            t_dec = monotonic()
            cached_hit = False
            context_bytes = 0
            decoded_ctx = None
            if next_state == 'PUBLISHING':
                if has_cached:
                    ctx_stamp = _context_stamp(ctx_cutoff, ctx_map_ver, ctx_snap_id)
                    hit = _cache_get_entry(self.ledger.ns, run_id, ctx_stamp)
                    if hit is not None:
                        decoded_ctx, context_bytes = hit
                        cached_hit = True
                if not cached_hit:
                    raw_ctx = conn.execute(f'SELECT context::text FROM {table} WHERE ns=%s AND run_id=%s',
                                           (self.ledger.ns, run_id)).fetchone()
                    if raw_ctx and raw_ctx[0] is not None:
                        context_bytes = len(raw_ctx[0].encode('utf-8'))
                        decoded_ctx = json.loads(raw_ctx[0])
            decoded_dec = _decode(decisions)
            decode_sec = monotonic() - t_dec
            decisions_bytes = len(decisions.encode('utf-8')) if isinstance(decisions, str) else len(encode(decisions).encode('utf-8')) if decisions is not None else 0
            load_timing = dict(
                total=monotonic() - t_start,
                row_lock_seconds=round(row_lock_sec, 4),
                decode_seconds=round(decode_sec, 4),
                context_cache_hit=cached_hit,
                queue_wait_seconds=queue_wait_sec,
                queue_busy_count=queue_busy_count,
                context_bytes=context_bytes,
                decisions_bytes=decisions_bytes,
                submit_seed=submit_seed,
            )
            return dict(run_id=run_id,state=next_state,claim=RoundClaim(day.isoformat(),slot,str(token)),
                        context=decoded_ctx,decisions=decoded_dec,table=table,news_policy=news,
                        retry_of=str(retry_of) if retry_of else None,load_timing=load_timing)


class NativeAnalyst(OctopAnalyst):
    """Use one validated native tool submission, without inventing provider receipts."""
    def __init__(self, ledger, mapping, market, cutoff, decisions, generated_at, run_id, recovery=None):
        super().__init__(ledger,mapping,market,None,cutoff)
        self.decisions,self.generated_at,self.run_id = decisions,generated_at,run_id
        self.recovery = recovery

    def _analyze(self, request, budget):
        _validate_decisions(self.decisions,request)
        receipt = dict(status='READY',generated_at=self.generated_at.isoformat(),
                       source='octop-native-cron',native_run_id=self.run_id,
                       output=encode(dict(decisions=[{k:v for k,v in row.items() if k != "forecast"}
                                                     for row in self.decisions])),
                       completion_evidence='VALIDATED_TOOL_SUBMISSION',usage_source='octop:usage_log')
        expert = os.environ.get('OCTOP_NATIVE_EXPERT_ID')
        if expert:
            receipt['model_expert'] = expert
        if self.recovery:
            receipt.update(source='octop-native-recovery',native_run_id=self.recovery['retry_of'],
                           recovery_run_id=self.run_id,completion_evidence='REUSED_VALIDATED_TOOL_SUBMISSION',
                           source_cutoff=self.recovery['source_cutoff'],decision_hash=self.recovery['decision_hash'])
        return receipt,{item['sector_id']:item for item in self.decisions},set()


RETENTION_ENV = 'HERMES_DIRECTION_RETENTION'
LIGHT_ENV = 'HERMES_LIGHT_ROUNDS'


def light_rounds_enabled():
    """on: expose inter-round light observations as read-only preheat context in formal rounds."""
    return os.environ.get(LIGHT_ENV, 'off').strip().lower() in ('1', 'true', 'on', 'yes')


def _read_inter_round_watch(ledger, day, cutoff):
    """Read-only summary of latest RECORDED light observation (excluding 14:50 exit watch) and minute scan."""
    if not light_rounds_enabled() or not hasattr(ledger, '_connect'):
        return None
    try:
        from .opportunity_scan import latest_scan

        with ledger._connect() as conn:
            light_row = None
            if (conn.execute("SELECT to_regclass('native_light_round_jobs')").fetchone() or [None])[0]:
                light_row = conn.execute(
                    """SELECT run_id::text, slot, scan_id, observations, context->>'scan_minute'
                       FROM native_light_round_jobs
                       WHERE ns=%s AND trade_date=%s AND state='RECORDED'
                         AND slot IN ('10:05','11:05','13:35') AND updated_at <= %s
                       ORDER BY slot DESC, updated_at DESC LIMIT 1""",
                    (ledger.ns, day, cutoff),
                ).fetchone()
            scan = None
            if (conn.execute("SELECT to_regclass('opportunity_scans')").fetchone() or [None])[0]:
                scan = latest_scan(conn, ledger.ns, day, as_of=cutoff, committed=ledger.origin == 'LIVE')
        if light_row is None and scan is None:
            return None
        obs = _decode(light_row[3]) if light_row else []
        obs_list = obs if isinstance(obs, list) else []
        return {
            'trade_authorized': False,
            'usage_note': '轮间轻观察与分钟扫描仅作升温/风险预热参考，不产生买卖授权；本轮 fact_refs 须严格取自本轮 fact_catalog。',
            'light_slot': light_row[1] if light_row else None,
            'light_run_id': light_row[0] if light_row else None,
            'light_scan_id': light_row[2] if light_row else None,
            'light_scan_minute': light_row[4] if light_row else None,
            'current_scan_id': scan['scan_id'] if scan else None,
            'scan_minute': scan['source_minute'] if scan else None,  # legacy current minute
            'current_scan_minute': scan['source_minute'] if scan else None,
            'diff_summary': (scan.get('diff_summary') or {}) if scan else {},
            'observations': obs_list[:20],
            'omitted_count': max(0,len(obs_list)-20),
        }
    except Exception as exc:
        logging.getLogger(__name__).warning('inter-round watch unavailable: %s', type(exc).__name__)
        return None


def direction_retention_enabled():
    """on (default): native rounds keep only strength-retained sectors; off restores the full carried set."""
    mode = os.environ.get(RETENTION_ENV, 'on')
    if mode not in ('on', 'off'):
        raise ValueError(RETENTION_ENV + ' requires on or off')
    return mode == 'on'


def _account_research_inputs(ledger):
    # Position fills and report-driven rotation changes may commit during preparation.
    # Read them at one MVCC snapshot, before assigning the round's input cutoff.
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        state = read_live_account(conn, ledger.ns)
        if state is None:
            raise ValueError("live v2.2 research account is missing")
        rotation = ledger.rotation_view(BoundConnection(conn), ledger.ns)
    by_sector = {}
    held = []
    for code, pos in sorted(state["positions"].items()):
        quantity = shares(pos["book"])
        if quantity > 0:
            sector = by_sector.setdefault(pos["sector"], {"account_positions": [], "pending_orders": []})
            sector["account_positions"].append({"etf": code, "quantity": quantity})
            held.append(code)
    for order in state["orders"]:
        if order["state"] != "PENDING":
            continue
        code = order["etf"]
        sid = order["candidate"]["sector"] if order["action"] == "BUY" else state["positions"][code]["sector"]
        sector = by_sector.setdefault(sid, {"account_positions": [], "pending_orders": []})
        sector["pending_orders"].append({k: order[k] for k in ("id", "etf", "action", "budget", "remaining")
                                         if k in order})
    return dict(active_directions={sid: row for sid, row in rotation.items() if row["member"]},
                tracked_sectors=sorted(by_sector), held_etfs=held, account_by_sector=by_sector,
                account_last_event_at=state.get("last_event_at"))


def _legacy_research_inputs(ledger):
    try:
        view = ledger.inspect()
    except ValueError as exc:
        if str(exc) != 'unknown replay namespace':
            raise
        view = {}
    tracked, held_etfs = set(), set()
    for row in view.get('cycles',[]):
        if row['status'] in ('WAIT_BUY','OPEN','WAIT_EXIT'):
            held_etfs.add(row['etf'])
            tracked.add(row['primary_sector'])
            tracked.update(item['sector_id'] for item in row.get('entry_sources',()))
    return dict(tracked_sectors=sorted(tracked),active_directions=view.get('rotation',{}),
                held_etfs=sorted(held_etfs))


def _request(ledger, claim, market):
    inputs = _account_research_inputs(ledger) if uses_live_etf_feed(ledger) else _legacy_research_inputs(ledger)
    return dict(trade_date=claim.day,round_slot=claim.slot,planned_at=planned_at(claim.day,claim.slot).isoformat(),
                **inputs,
                market_snapshot_id=market.snapshot_id if market else None)


def _prepare_context(queue, cache, args, client, job, now):
    ledger,claim = queue.ledger,job['claim']
    laps = job.get('laps') or Laps()
    days = runtime_calendar(ledger,queue.calendar,queue.clock(now))
    mapping = live_mapping(ledger,args.mapping,queue.clock(now))
    collect = args.tickflow_config and args.kaipanla_captures
    live = collect and uses_live_etf_feed(ledger)
    market = (committed_market(ledger) if live else
              shared_market(ledger, cache, key=args.snapshot_key, path=args.snapshot_file))
    laps.mark('inputs')
    if collect:
        from .intraday import refresh
        options = {}
        if getattr(args,'stock_research',False):
            options['stock_mapping'] = mapping
        if getattr(args,'findesk_config',None):
            options['findesk'] = (args.findesk_config,mapping)
        result = refresh(ledger,cache,args.snapshot_key,(claim.day,claim.slot,planned_at(claim.day,claim.slot)),
                         market,args.tickflow_config,args.kaipanla_captures,**options)
        if result is None:
            return None
        market = committed_market(ledger) if live else shared_market(ledger, cache, key=args.snapshot_key)
        laps.mark('supplier_refresh')
    from .etf_statistics import overlay_mapping
    request = _request(ledger,claim,market)
    cutoff = queue.clock(now)
    laps.mark('account_inputs')
    mapping = overlay_mapping(ledger,mapping,days,cutoff)
    laps.mark('overlay_mapping')
    analyst = OctopAnalyst(ledger,mapping,market,client,cutoff)
    analyst.laps = laps
    analyst.news_policy = job.get("news_policy")
    watch = _read_inter_round_watch(ledger, claim.day, cutoff)
    analyst.review_mode = os.getenv('HERMES_INTER_ROUND_REVIEW', 'off')
    analyst.review_items = (watch or {}).get('observations', [])
    request = analyst.prepare(request,RequestBudget(ledger,claim,seconds=25),
                              require_candidate_pool=True,retain=direction_retention_enabled())
    freeze_compact_request(ledger, request, mapping, market.body if market else None, cutoff)
    laps.mark('freeze_compact')
    sectors = list(request['evidence'].values())
    analysis = {key:request[key] for key in ('trade_date','round_slot','planned_at')}
    analysis.update(input_kind=ledger.origin,sectors=sectors,research_explanations=True,
                    buy_priority_contract=request.get('buy_priority_contract'),
                    numeric_contract=request.get('numeric_contract'),
                    etf_selection_contract=request.get('etf_selection_contract'),
                    research_sector_ids=research_sector_ids(sectors))
    if watch is not None:
        request['inter_round_watch'] = watch
        analysis['inter_round_watch'] = watch
    forecast = os.getenv('HERMES_FORMAL_FORECAST') == 'on'
    if forecast:
        request['forecast_version'] = analysis['forecast_version'] = 'v1'
    analysis = _bounded_native_analysis(analysis)
    laps.mark('model_view')
    from .research_validation import risk_at
    return dict(risk_state=risk_at(ledger,cutoff),review=getattr(analyst, 'review_audit', None),calendar=days,mapping=mapping,market=market.body if market else None,
                cutoff=cutoff.isoformat(),request=request,analysis=analysis,
                instructions=_instructions(request['etf_policy']['prompt_version']) +
                (' 可额外提交独立研究字段 forecast={direction:STRENGTHENING/RANGE/WEAKENING/UNKNOWN,expected_horizon:M5/M15/M30/M60/CLOSE/NEXT_OPEN/NEXT_0935/NEXT_CLOSE/D3_CLOSE,confidence:HIGH/MEDIUM/LOW/UNKNOWN}。预测板块相对市场强弱。UNKNOWN 行省略，不参与交易和顺位。' if forecast else ''))


def native_tick(queue, cache, args, client, now=None):
    """Run at most one durable preparation/publication under a worker-only lock."""
    ledger = queue.ledger
    if queue.paused():
        return dict(state='PAUSED')
    with ledger._connect() as lock:
        acquired, = lock.execute('SELECT pg_try_advisory_lock(hashtextextended(%s,0))',
                                 (ledger.ns+':native-round-worker',)).fetchone()
        if not acquired:
            try:
                lock.execute('''UPDATE native_round_publish_metrics m
                    SET queue_busy_count=m.queue_busy_count+1, updated_at=clock_timestamp()
                    FROM native_round_attempts a
                    WHERE (a.ns,a.run_id)=(m.ns,m.run_id) AND a.ns=%s AND a.state='SUBMITTED' ''',
                    (ledger.ns,))
            except psycopg.Error:
                pass
            return dict(state='BUSY')
        queue.expire()
        row = lock.execute('''SELECT run_id FROM native_round_attempts WHERE ns=%s
            AND state IN ('QUEUED','PREPARING','SUBMITTED','PUBLISHING')
            ORDER BY created_at LIMIT 1''',(ledger.ns,)).fetchone()
        if row is None:
            return dict(state='IDLE')
        run_id = str(row[0])
        from ..module_policies import qq_on
        job = queue._start(run_id)
        if job is None:
            return queue.status(run_id)
        laps = job['laps'] = Laps()
        pub_timer = None
        if job['state'] == 'PUBLISHING':
            lt = job.get('load_timing') or {}
            pub_timer = PublishTimer(ns=ledger.ns, run_id=run_id,
                                     trade_date=job['claim'].day, slot=job['claim'].slot,
                                     attempt=2 if job.get('retry_of') else 1)
            seed = lt.get('submit_seed') if isinstance(lt.get('submit_seed'), dict) else {}
            seed_sv = (seed.get('stages') or {}).get('submit_validate')
            if isinstance(seed_sv, dict):
                pub_timer.record_stage('submit_validate', seed_sv.get('total') or 0.0,
                                       cpu=seed_sv.get('cpu'), calls=seed_sv.get('calls') or 1)
            for k, v in ((seed.get('sub') or {}).get('submit_validate') or {}).items():
                pub_timer.add_sub('submit_validate', k, v)
            if lt.get('queue_wait_seconds') is not None:
                pub_timer.record_stage('queue_wait', lt['queue_wait_seconds'])
            pub_timer.record_stage('job_load', lt.get('total') or 0.0)
            pub_timer.add_sub('job_load', 'row_lock_seconds', lt.get('row_lock_seconds') or 0.0)
            pub_timer.add_sub('job_load', 'decode_seconds', lt.get('decode_seconds') or 0.0)
            pub_timer.add_sub('job_load', 'context_cache_hit', 1 if lt.get('context_cache_hit') else 0)
            pub_timer.count('queue_busy_count', lt.get('queue_busy_count') or 0)
            pub_timer.count('context_bytes', lt.get('context_bytes') or 0)
            pub_timer.count('decisions_bytes', lt.get('decisions_bytes') or 0)
        publish_error = None
        try:
            if job['state'] == 'PREPARING':
                context = _prepare_context(queue,cache,args,client,job,now)
                if context is None:
                    return dict(run_id=run_id,state='PREPARING')
                encoded_ctx = encode(context)
                with ledger._connect() as conn:
                    saved_ctx = conn.execute('''UPDATE native_round_jobs SET state='READY',context=%s,updated_at=clock_timestamp()
                        WHERE ns=%s AND run_id=%s AND state='PREPARING' AND expires_at>clock_timestamp()
                        RETURNING 1''',
                        (encoded_ctx,ledger.ns,run_id)).fetchone()
                ready = 1 if saved_ctx else 0
                if ready:
                    stamp = _context_stamp(context.get('cutoff'),
                                           (context.get('mapping') or {}).get('version'),
                                           (context.get('request') or {}).get('market_snapshot_id'))
                    _cache_put_context(ledger.ns, run_id, stamp, encoded_ctx)
                laps.mark('save')
                # The limit only applies where _prepare_context bounds the input.
                if ready and qq_on(ledger,args.qq):
                    try:
                        _alert_analysis_size(ledger,job,context['analysis'],queue.clock(now))
                    except (OSError,ValueError,psycopg.Error) as exc:
                        logging.getLogger(__name__).warning('analysis size alert could not be queued: %s',type(exc).__name__)
            else:
                context = job['context']
                with pub_timer.span('materialize'):
                    market = SharedMarket.read(context['market']) if context['market'] else None
                    generated = queue.clock(now)
                    from .native_recovery import metadata
                    recovery = metadata(queue,job,generated)
                    analyst = NativeAnalyst(ledger,context['mapping'],market,moment(context['cutoff']),
                                            job['decisions'],generated,run_id,recovery)
                    report = analyst(context['request'],None)
                    report['analyst_version'] = 'octop-native-cron-v1'
                    if recovery:
                        report['manual_recovery'] = recovery
                pub_timer.count('sector_count', len(((context.get('request') or {}).get('evidence')) or ()))
                saved = publish_round(ledger,job['claim'],report,context['calendar'],context['mapping'],market,
                                      targets=('redis','octop') if qq_on(ledger,args.qq) else ('redis',),
                                      prepared=context['request'], timer=pub_timer)
                with pub_timer.span('publish_ack'):
                    with ledger._connect() as conn:
                        conn.execute(f'''UPDATE {job['table']} SET state='PUBLISHED',report_id=%s,
                            updated_at=clock_timestamp() WHERE ns=%s AND run_id=%s''',(saved['id'],ledger.ns,run_id))
        except Exception as exc:
            publish_error = type(exc).__name__
            # Preserve the report if publishing committed before an after-commit failure.
            current = queue.status(run_id)
            if current['state'] != 'PUBLISHED':
                from .native_errors import error_code
                error = current.get('error') or error_code(exc)
                ledger.fail_round(job['claim'],error)
                with ledger._connect() as conn:
                    conn.execute(f'''UPDATE {job['table']} SET state='FAILED',error_code=%s,failure_stage=%s,
                        updated_at=clock_timestamp() WHERE ns=%s AND run_id=%s''',
                        (error,'PREPARE' if job['state']=='PREPARING' else 'PUBLISH',ledger.ns,run_id))
        result = queue.status(run_id)
        if job['state'] == 'PREPARING' and laps.steps:
            # Worker log only; the MCP status that the expert reads does not carry it.
            result['prepare_seconds'] = laps.steps
        if pub_timer is not None:
            submit_to_pub = None
            mapping_ver = ((job.get('context') or {}).get('mapping') or {}).get('version')
            summary = pub_timer.summary(
                submit_to_published_seconds=submit_to_pub,
                report_id=result.get('report_id'),
                state=result.get('state'),
                error_type=publish_error,
                code_version=os.environ.get('APP_REVISION') or os.environ.get('STOCK_CODE_VERSION'),
                mapping_version=mapping_ver,
            )
            try:
                with ledger._connect() as conn, conn.transaction():
                    row = conn.execute('''INSERT INTO native_round_publish_metrics
                        (ns,run_id,trade_date,slot,attempt,published_at,report_id,result_state,error_code,publish_seconds,updated_at)
                        VALUES(%s,%s,%s,%s,%s,CASE WHEN %s='PUBLISHED' THEN clock_timestamp() ELSE NULL END,
                               %s,%s,%s,%s,clock_timestamp())
                        ON CONFLICT (ns,run_id) DO UPDATE SET
                            published_at=CASE WHEN EXCLUDED.result_state='PUBLISHED' THEN clock_timestamp()
                                              ELSE native_round_publish_metrics.published_at END,
                            report_id=COALESCE(EXCLUDED.report_id, native_round_publish_metrics.report_id),
                            result_state=EXCLUDED.result_state,
                            error_code=EXCLUDED.error_code,
                            publish_seconds=EXCLUDED.publish_seconds,
                            updated_at=clock_timestamp()
                        RETURNING EXTRACT(EPOCH FROM (published_at - submitted_at))''',
                        (ledger.ns,run_id,job['claim'].day,job['claim'].slot,
                         2 if job.get('retry_of') else 1, result.get('state'),
                         result.get('report_id'), result.get('state'), result.get('error'),
                         encode(summary))).fetchone()
                    if row and row[0] is not None:
                        summary = pub_timer.summary(
                            submit_to_published_seconds=float(row[0]),
                            report_id=result.get('report_id'),
                            state=result.get('state'),
                            error_type=publish_error,
                            code_version=os.environ.get('APP_REVISION') or os.environ.get('STOCK_CODE_VERSION'),
                            mapping_version=mapping_ver,
                        )
                        conn.execute('''UPDATE native_round_publish_metrics SET publish_seconds=%s, updated_at=clock_timestamp()
                            WHERE ns=%s AND run_id=%s''', (encode(summary), ledger.ns, run_id))
            except psycopg.Error as exc:
                logging.getLogger(__name__).warning('publish metrics final save skipped: %s', type(exc).__name__)
            result['publish_seconds'] = summary
        return result
