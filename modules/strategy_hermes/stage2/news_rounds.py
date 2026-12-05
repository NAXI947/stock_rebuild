"""OCTOP-triggered news windows (news plan P2): durable claim, worker collection, one scoring submit.

OCTOP's news expert calls ``prepare(window)``; the worker news lane collects Kaipanla pages and at most a
few MX searches, then the window turns READY with compact items. The expert scores them and calls
``submit`` once per part; the API process validates, stores and computes per-sector news heat. Nothing in
the round, order or exit path reads these tables in P2. Submit runs no model or HTTP call.
"""
from datetime import date, datetime, time, timedelta
import json
import logging
import math
from uuid import UUID, uuid4

import psycopg

from ..ledger import encode
from ..simulator import CHINA
from .reference_runtime import runtime_calendar
from . import news_collect as nc

LOG = logging.getLogger(__name__)
PROMPT_VERSION = "news-score-v1"
HEAT_VERSION = "news-heat-v1"
# Window -> (scheduled start, publish deadline). The deadline is two minutes before the round it serves.
WINDOWS = {"N0": ("08:50", "09:20"), "N1": ("09:28", "09:33"), "N2": ("10:28", "10:33"),
           "N3": ("12:58", "13:03"), "N4": ("13:58", "14:03"), "N5": ("14:23", "14:28")}
EARLY_MINUTES = 5
TERMINAL = {"READY", "PUBLISHED", "FAILED", "SKIPPED", "PAUSED"}
PART_ITEMS = 150
COLLECT_SECONDS = {"N0": 100}
DEFAULT_COLLECT_SECONDS = 40
MX_DAILY_CAP = 40
MX_PER_WINDOW = {"N0": 3}
DEFAULT_MX_PER_WINDOW = 2
MX_TIMEOUT = 20
COLLECTING_STALE = timedelta(minutes=4)
RETENTION_DAYS = 180
EVENT_TYPES = frozenset(("POL", "IND", "COM", "ORD", "PRC", "TEC", "MAC", "OTH"))
W_REL = {"DIRECT": 1.0, "STOCK": 0.6, "QUERY": 0.6, "AI": 0.4}
W_NOV = {"F": 1.0, "U": 0.6, "S": 0.1}
HALF_LIFE_MINUTES = 120
SOURCE_LABEL = {"kpl096": "快讯", "kpl095": "头条", "kpl097": "热点文章", "mx": "妙想"}
INSTRUCTIONS = (
    "按 news-score-v1 给本 part 的 items 逐条打分，调用 stock_news_submit(window_id, part, scores)，"
    "scores 为 JSON 数组字符串，每条一项："
    '{"i":序号,"p":"+|-|0","s":1-5,"n":"F|U|S","h":"I|D|W","e":"POL|IND|COM|ORD|PRC|TEC|MAC|OTH",'
    '"sec":["kaipanla:80xxxx"],"r":"仅s≥4时写一句不含数字的理由"}。'
    "sec 只能取该条 cand 或 catalog 里的板块ID，最多3个，没有对应时给空数组。每个 part 只提交一次，不遗漏条目。"
    "返回 READY 且 part 增加时继续给下一 part 打分；PUBLISHED 后结束并原样带出 feedback。")


def _uuid(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise ValueError("NEWS_WINDOW_NOT_FOUND") from None


def _at(day, hhmm):
    hour, minute = map(int, hhmm.split(":"))
    return datetime.combine(date.fromisoformat(str(day)), time(hour, minute), CHINA)


def _json(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def trading_minutes(start, end):
    """Minutes inside 09:30-11:30 and 13:00-15:00 between two instants."""
    if end <= start:
        return 0.0
    total, day = 0.0, start.date()
    while day <= end.date():
        for a, b in (("09:30", "11:30"), ("13:00", "15:00")):
            lo, hi = max(start, _at(day, a)), min(end, _at(day, b))
            if hi > lo:
                total += (hi - lo).total_seconds() / 60
        day += timedelta(days=1)
    return total


def effective_time(published, trade_date):
    """Overnight news counts from the open; lunch-break news from the afternoon open."""
    opening = _at(trade_date, "09:30")
    if published < opening:
        return opening
    if _at(trade_date, "11:30") <= published < _at(trade_date, "13:00"):
        return _at(trade_date, "13:00")
    return published


def contribution(score, basis, published, trade_date, cutoff, hot_val=None):
    elapsed = trading_minutes(effective_time(published, trade_date), cutoff)
    value = W_REL[basis] * score["strength"] * W_NOV[score["novelty"]] * 0.5 ** (elapsed / HALF_LIFE_MINUTES)
    if hot_val:
        value *= min(1.0, math.log10(hot_val) / 5)
    return value


def validate_scores(scores, items, catalog):
    """Return accepted rows by item index, the number of rejected entries and dropped sector IDs."""
    if not isinstance(scores, list) or len(scores) > 2 * len(items) + 10:
        raise ValueError("SCORES_JSON_ARRAY_REQUIRED")
    accepted, rejected, dropped_sectors = {}, 0, 0
    by_index = {row["i"]: row for row in items}
    for entry in scores:
        try:
            if not isinstance(entry, dict) or not set(entry) <= {"i", "p", "s", "n", "h", "e", "sec", "r"}:
                raise ValueError
            index = entry["i"]
            if type(index) is not int or index not in by_index or index in accepted:
                raise ValueError
            polarity, strength, novelty = entry["p"], entry["s"], entry["n"]
            horizon, event = entry.get("h", "D"), entry.get("e", "OTH")
            if (polarity not in ("+", "-", "0") or type(strength) is not int or not 1 <= strength <= 5
                    or novelty not in W_NOV or horizon not in ("I", "D", "W") or event not in EVENT_TYPES):
                raise ValueError
            reason = entry.get("r") or None
            if reason is not None and (not isinstance(reason, str) or len(reason) > 120):
                raise ValueError
            sec = entry.get("sec") or []
            if not isinstance(sec, list):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            rejected += 1
            continue
        item = by_index[index]
        bases = {sid: basis for sid, basis in (item.get("cand_basis") or {}).items()}
        sectors = [dict(sid=sid, basis="DIRECT") for sid, basis in bases.items() if basis == "DIRECT"]
        for sid in sec[:3]:
            if not isinstance(sid, str) or (sid not in bases and sid not in catalog):
                dropped_sectors += 1
                continue
            if sid not in {row["sid"] for row in sectors}:
                sectors.append(dict(sid=sid, basis=bases.get(sid, "AI")))
        accepted[index] = dict(polarity=polarity, strength=strength, novelty=novelty, horizon=horizon,
                               event_type=event, sectors=sectors, reason=reason)
    return accepted, rejected, dropped_sectors


def model_item(index, item, trade_date):
    published = item["published_at"]
    stamp = (published.strftime("%H:%M") if published.date().isoformat() == trade_date
             else published.strftime("%m-%d %H:%M"))
    row = {"i": index, "src": SOURCE_LABEL[item["source"]], "at": stamp, "t": item["title"]}
    body = item["content"]
    if body.startswith("【"):
        body = body.split("】", 1)[-1]
    body = body.strip()[:nc.MODEL_CHARS * (2 if item["source"] == "kpl097" else 1)]
    if body and body not in item["title"]:
        row["x"] = body
    if item["stocks"]:
        row["stk"] = [name for _, name in item["stocks"][:4]]
    if item["candidates"]:
        row["cand"] = [cand["sid"] for cand in item["candidates"]]
    if item.get("hot_val"):
        row["hot"] = item["hot_val"]
    return row


def frozen_part(items, start, trade_date):
    """Model view and the server-side identity/basis map for one part."""
    view, keys = [], []
    for offset, item in enumerate(items):
        view.append(model_item(start + offset + 1, item, trade_date))
        keys.append(dict(id=item["item_id"], basis={row["sid"]: row["basis"] for row in item["candidates"]}))
    return view, keys

class NewsWindows:
    def __init__(self, ledger, calendar, paused=lambda: False):
        self.ledger, self.calendar, self.paused = ledger, calendar, paused

    def clock(self, now=None):
        if now is not None and self.ledger.origin != "FROZEN":
            raise ValueError("explicit clock requires frozen inputs")
        return (now or datetime.now(CHINA)).astimezone(CHINA)

    # ------------------------------------------------------------ API side
    def prepare(self, window, now=None):
        if window not in WINDOWS:
            raise ValueError("UNKNOWN_NEWS_WINDOW")
        if self.paused():
            return dict(state="PAUSED", window=window, error="RELEASE_PAUSED")
        clock = self.clock(now)
        day = clock.date().isoformat()
        days = runtime_calendar(self.ledger, self.calendar, clock)
        if day not in days:
            return dict(state="SKIPPED", window=window, trade_date=day, reason="NON_TRADING_DAY")
        with self.ledger._connect() as conn:
            found = conn.execute("SELECT window_id FROM news_windows WHERE ns=%s AND trade_date=%s AND window_name=%s",
                                 (self.ledger.ns, day, window)).fetchone()
        if found:
            return self.status(found[0])
        start, deadline = (_at(day, value) for value in WINDOWS[window])
        if not start - timedelta(minutes=EARLY_MINUTES) <= clock <= deadline:
            return dict(state="SKIPPED", window=window, trade_date=day, reason="OUTSIDE_NEWS_WINDOW",
                        scheduled_at=start.isoformat())
        earlier = [d for d in days if d < day]
        with self.ledger._connect() as conn, conn.transaction():
            prior = conn.execute("""SELECT max(cutoff) FROM news_windows WHERE ns=%s AND trade_date=%s
                                    AND cutoff IS NOT NULL AND state IN ('READY','PUBLISHED')""",
                                 (self.ledger.ns, day)).fetchone()[0]
            since = prior or (_at(max(earlier), "15:00") if earlier else clock - timedelta(hours=18))
            row = conn.execute("""INSERT INTO news_windows (ns,window_id,trade_date,window_name,state,since,deadline)
                VALUES (%s,%s,%s,%s,'QUEUED',%s,%s) ON CONFLICT (ns,trade_date,window_name) DO NOTHING
                RETURNING window_id""", (self.ledger.ns, uuid4(), day, window, since, deadline)).fetchone()
            if row is None:
                row = conn.execute("SELECT window_id FROM news_windows WHERE ns=%s AND trade_date=%s AND window_name=%s",
                                   (self.ledger.ns, day, window)).fetchone()
        return self.status(row[0])

    def status(self, window_id):
        window_id = _uuid(window_id)
        with self.ledger._connect() as conn:
            row = conn.execute("""SELECT trade_date,window_name,state,deadline,parts,parts_done,scoring,error_code,
                                         stats,CASE WHEN state='READY' THEN payload END,cutoff,published_at
                                  FROM news_windows WHERE ns=%s AND window_id=%s""",
                               (self.ledger.ns, window_id)).fetchone()
            if row is None:
                raise ValueError("NEWS_WINDOW_NOT_FOUND")
            day, window, state, deadline, parts, done, scoring, error, stats, payload, cutoff, published = row
            stats = _json(stats) or {}
            result = dict(run_id=str(window_id), window_id=str(window_id), window=window, trade_date=day.isoformat(),
                          state=state, deadline=deadline.astimezone(CHINA).isoformat(), error=error)
            if state == "READY":
                payload = _json(payload)
                part = done + 1
                result.update(part=part, parts=parts, items=payload["parts"][part - 1], catalog=payload["catalog"],
                              prompt_version=PROMPT_VERSION, instructions=INSTRUCTIONS)
            elif state == "PUBLISHED":
                top = conn.execute("""SELECT sector_id,name,heat_pos,heat_neg FROM sector_news_heat
                                      WHERE ns=%s AND window_id=%s AND heat_rank IS NOT NULL
                                      ORDER BY heat_rank LIMIT 5""", (self.ledger.ns, window_id)).fetchall()
                result.update(scoring=scoring,
                              published_at=published.astimezone(CHINA).isoformat() if published else None,
                              top_sectors=[dict(sector_id=s, name=n, heat_pos=str(round(p, 2))) for s, n, p, _ in top],
                              feedback=feedback(window, cutoff, scoring, stats, top))
            if stats.get("source_down"):
                result["source_down"] = True
            if state in ("PUBLISHED", "FAILED"):
                result["stats"] = {key: stats.get(key) for key in
                                   ("fetched", "kept", "scored", "unscored", "rejected", "mapped_ratio", "mx_calls",
                                    "mx_ok", "errors") if key in stats}
        return result

    def submit(self, window_id, part, scores, now=None):
        window_id = _uuid(window_id)
        if type(part) is not int or part < 1:
            raise ValueError("NEWS_PART_REQUIRED")
        clock = self.clock(now)
        with self.ledger._connect() as conn, conn.transaction():
            row = conn.execute("""SELECT state,parts,parts_done,payload,deadline FROM news_windows
                                  WHERE ns=%s AND window_id=%s FOR UPDATE""", (self.ledger.ns, window_id)).fetchone()
            if row is None:
                raise ValueError("NEWS_WINDOW_NOT_FOUND")
            state, parts, done, payload, deadline = row
            if state != "READY" or part <= done:
                pass  # idempotent: the stored outcome is returned below
            elif part != done + 1:
                raise ValueError("NEWS_PART_MISMATCH")
            elif clock > deadline:
                publish_program_only(conn, self.ledger.ns, window_id, "DEADLINE_PASSED")
            else:
                payload = _json(payload)
                keys = payload["keys"][part - 1]
                items = [dict(view, cand_basis=key["basis"]) for view, key in zip(payload["parts"][part - 1], keys)]
                accepted, rejected, dropped = validate_scores(scores, items, payload["catalog"])
                for view, key in zip(items, keys):
                    score = accepted.get(view["i"])
                    values = ((score["polarity"], score["strength"], score["novelty"], score["horizon"],
                               score["event_type"]) if score else (None,) * 5)
                    conn.execute("""INSERT INTO news_scores (ns,item_id,window_id,status,polarity,strength,novelty,
                        horizon,event_type,sectors,reason,prompt_version)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT (ns,item_id) DO NOTHING""",
                        (self.ledger.ns, key["id"], window_id, "SCORED" if score else "UNSCORED", *values,
                         encode(score["sectors"] if score else []), score["reason"] if score else None,
                         PROMPT_VERSION))
                conn.execute("""UPDATE news_windows SET parts_done=parts_done+1,
                    stats=stats||jsonb_build_object('scored',coalesce((stats->>'scored')::int,0)+%s,
                                                    'unscored',coalesce((stats->>'unscored')::int,0)+%s,
                                                    'rejected',coalesce((stats->>'rejected')::int,0)+%s,
                                                    'dropped_sectors',coalesce((stats->>'dropped_sectors')::int,0)+%s)
                    WHERE ns=%s AND window_id=%s""",
                             (len(accepted), len(items) - len(accepted), rejected, dropped, self.ledger.ns, window_id))
                if done + 1 == parts:
                    publish(conn, self.ledger.ns, window_id, "MODEL")
        return self.status(window_id)

    # ------------------------------------------------------------ worker side
    def expire(self, now=None):
        clock = self.clock(now)
        with self.ledger._connect() as conn, conn.transaction():
            for window_id, state in conn.execute(
                    """SELECT window_id,state FROM news_windows WHERE ns=%s AND (
                         (state IN ('READY','QUEUED') AND deadline < %s)
                         OR (state='COLLECTING' AND created_at < %s)) FOR UPDATE SKIP LOCKED""",
                    (self.ledger.ns, clock, clock - COLLECTING_STALE)).fetchall():
                if state == "READY":
                    publish_program_only(conn, self.ledger.ns, window_id, "NEWS_UNSCORED")
                else:
                    conn.execute("UPDATE news_windows SET state='FAILED',error_code=%s WHERE ns=%s AND window_id=%s",
                                 ("NEWS_COLLECTION_TIMEOUT" if state == "COLLECTING" else "NEWS_NOT_COLLECTED",
                                  self.ledger.ns, window_id))

    def claim(self):
        with self.ledger._connect() as conn, conn.transaction():
            row = conn.execute("""SELECT window_id,trade_date,window_name,since,deadline FROM news_windows
                                  WHERE ns=%s AND state='QUEUED' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
                               (self.ledger.ns,)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE news_windows SET state='COLLECTING' WHERE ns=%s AND window_id=%s",
                         (self.ledger.ns, row[0]))
        return dict(zip(("window_id", "trade_date", "window", "since", "deadline"), row))
    def collect(self, job, captures, client=None, now=None):
        """Fetch, prefilter, map and freeze one window: READY with parts, or PUBLISHED when nothing is new."""
        ledger, ns = self.ledger, self.ledger.ns
        clock = self.clock(now)
        day, window = job["trade_date"].isoformat(), job["window"]
        since, cutoff = job["since"].astimezone(CHINA), clock
        # Collection time is real elapsed time, also when a frozen replay passes an explicit clock.
        budget = datetime.now(CHINA) + timedelta(seconds=COLLECT_SECONDS.get(window, DEFAULT_COLLECT_SECONDS))
        key = f"{day}:{window}"
        items, stats = [], dict(window=window, since=since.isoformat(), cutoff=cutoff.isoformat())
        flash, stats["kpl096"] = nc.collect_flash(ledger, captures, since, cutoff, key, deadline=budget)
        items.extend(flash)
        for endpoint, wanted in (("095", window == "N0"), ("097", True)):
            if wanted:
                found, stats["kpl" + endpoint] = nc.collect_simple(ledger, captures, endpoint, since, cutoff, key)
                items.extend(found)
        stats["source_down"] = bool(stats["kpl096"]["errors"]) and not stats["kpl096"]["pages"]
        with ledger._connect() as conn:
            board = nc.sector_board(conn)
        mx_found, stats["mx"] = self._mx(client, job, board, since, cutoff, budget)
        items.extend(mx_found)
        with ledger._connect() as conn:
            known = {row[0] for row in conn.execute(
                "SELECT item_id FROM news_items WHERE ns=%s AND item_id = ANY(%s::text[])",
                (ns, [item["item_id"] for item in items]))}
        fresh = [item for item in items if item["item_id"] not in known]
        stats["kpl099"] = nc.topic_details(ledger, captures, fresh, key, deadline=budget)
        kept, dropped = nc.prefilter(sorted(fresh, key=lambda item: item["published_at"]))
        with ledger._connect() as conn:
            plates = nc.stock_plates(conn, [code for item in kept for code, _ in item["stocks"]])
        nc.map_items(kept, board, plates)
        catalog = nc.catalog(kept, board)
        mapped = sum(1 for item in kept if item["candidates"])
        stats.update(fetched=len(items), already_stored=len(known), kept=len(kept), dropped=dropped,
                     mapped=mapped, mapped_ratio=round(mapped / len(kept), 4) if kept else None,
                     mx_calls=stats["mx"]["calls"], mx_ok=stats["mx"]["ok"],
                     errors=sorted({e for k in ("kpl096", "kpl095", "kpl097") for e in stats.get(k, {}).get("errors", [])}))
        parts, keys = [], []
        for start in range(0, len(kept), PART_ITEMS):
            view, part_keys = frozen_part(kept[start:start + PART_ITEMS], start, day)
            parts.append(view)
            keys.append(part_keys)
        with ledger._connect() as conn, conn.transaction():
            for item in kept:
                conn.execute("""INSERT INTO news_items (ns,item_id,source,window_id,published_at,fetched_at,title,content,
                    stocks,candidates,hot_val) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s) ON CONFLICT DO NOTHING""",
                    (ns, item["item_id"], item["source"], job["window_id"], item["published_at"], cutoff, item["title"],
                     item["content"], encode([list(pair) for pair in item["stocks"]]), encode(item["candidates"]),
                     item.get("hot_val")))
            conn.execute("""UPDATE news_windows SET cutoff=%s,collected_at=clock_timestamp(),parts=%s,stats=%s::jsonb,
                payload=%s::jsonb,state='READY' WHERE ns=%s AND window_id=%s""",
                (cutoff, len(parts), encode(stats), encode(dict(parts=parts, keys=keys, catalog=catalog)), ns,
                 job["window_id"]))
            if not parts:
                publish(conn, ns, job["window_id"], "EMPTY")
        return self.status(job["window_id"])

    def _mx(self, client, job, board, since, cutoff, budget):
        result = dict(calls=0, ok=0, items=0, same_session=0, skipped=None)
        if client is None:
            result["skipped"] = "NO_BRIDGE"
            return [], result
        window = job["window"]
        targets = [("", "A股 隔夜 重要政策 产业 利好消息")] if window == "N0" else []
        with self.ledger._connect() as conn:
            hot = conn.execute("""SELECT h.sector_id,h.name FROM sector_news_heat h WHERE h.ns=%s AND h.heat_rank IS NOT NULL
                AND h.window_id=(SELECT window_id FROM news_windows WHERE ns=%s AND state='PUBLISHED'
                                 ORDER BY published_at DESC LIMIT 1)
                ORDER BY h.heat_rank LIMIT 4""", (self.ledger.ns, self.ledger.ns)).fetchall()
        names = [(sid, name) for sid, name in hot if name] or [
            (sid, name) for sid, (name, _) in sorted(board.items(), key=lambda pair: pair[1][1])[:4]]
        targets.extend((sid, f"{name}板块 最新消息 利好 利空") for sid, name in names)
        targets = targets[:MX_PER_WINDOW.get(window, DEFAULT_MX_PER_WINDOW)]
        from .octop_analyst import mx_items
        found = []
        for sid, query in targets:
            if (budget - datetime.now(CHINA)).total_seconds() < MX_TIMEOUT + 2:
                result["skipped"] = "TIME_BUDGET"
                break
            if not reserve_mx(self.ledger):
                result["skipped"] = "DAILY_CAP_OR_DISABLED"
                break
            result["calls"] += 1
            try:
                reply = client.call("mx", {"query": query}, timeout=MX_TIMEOUT)
            except (TimeoutError, ConnectionError, OSError, ValueError) as exc:
                finish_mx(self.ledger, False)
                LOG.warning("news window MX query failed: %s", type(exc).__name__)
                continue
            rows = mx_items(reply, cutoff) if isinstance(reply, dict) else []
            answered = isinstance(reply, dict) and reply.get("status") in ("READY", "EMPTY_RESULT")
            finish_mx(self.ledger, answered)
            if not answered:
                continue
            result["ok"] += 1
            nc.save(self.ledger, "octop", "mx-news", dict(purpose="news", query=query, window=f"{job['trade_date']}:{window}"),
                    dict(items=rows, status=reply.get("status")), len(rows), None, datetime.now(CHINA))
            for row in rows:
                published = datetime.fromisoformat(row["observed_at"]).astimezone(CHINA)
                result["items"] += 1
                if published <= since:
                    continue
                result["same_session"] += 1
                found.append(dict(item_id=row["ref"][:80], source="mx", cid=None, published_at=published,
                                  title=nc.clean(row["title"], 120), content="", stocks=[], plates=[], hot_val=None,
                                  query_sector=sid or None))
        return found, result


def reserve_mx(ledger):
    today = datetime.now(CHINA).date()
    with ledger._connect() as conn, conn.transaction():
        conn.execute("INSERT INTO mx_daily_usage (ns,usage_date) VALUES (%s,%s) ON CONFLICT DO NOTHING", (ledger.ns, today))
        return conn.execute("""UPDATE mx_daily_usage SET requests=requests+1,updated_at=clock_timestamp()
            WHERE ns=%s AND usage_date=%s AND requests<%s AND disabled_reason IS NULL RETURNING requests""",
                            (ledger.ns, today, MX_DAILY_CAP)).fetchone() is not None


def finish_mx(ledger, ok):
    today = datetime.now(CHINA).date()
    with ledger._connect() as conn:
        conn.execute("""UPDATE mx_daily_usage SET ok=ok+%s,failures=failures+%s,updated_at=clock_timestamp(),
            disabled_reason=CASE WHEN ok+%s=0 AND failures+%s>=3 THEN 'REPEATED_FAILURE' ELSE disabled_reason END
            WHERE ns=%s AND usage_date=%s""", (int(ok), int(not ok), int(ok), int(not ok), ledger.ns, today))


def publish_program_only(conn, ns, window_id, reason):
    conn.execute("""INSERT INTO news_scores (ns,item_id,window_id,status,prompt_version)
                    SELECT ns,item_id,window_id,'UNSCORED',%s FROM news_items WHERE ns=%s AND window_id=%s
                    ON CONFLICT (ns,item_id) DO NOTHING""", (PROMPT_VERSION, ns, window_id))
    conn.execute("UPDATE news_windows SET error_code=%s,stats=stats||jsonb_build_object('unscored_reason',%s::text) "
                 "WHERE ns=%s AND window_id=%s", (reason, reason, ns, window_id))
    publish(conn, ns, window_id, "PROGRAM_ONLY")


def publish(conn, ns, window_id, scoring):
    trade_date, window, cutoff, payload = conn.execute(
        """SELECT trade_date,window_name,coalesce(cutoff,clock_timestamp()),payload->'catalog'
           FROM news_windows WHERE ns=%s AND window_id=%s""", (ns, window_id)).fetchone()
    rows = heat_rows(conn, ns, trade_date, cutoff.astimezone(CHINA), _json(payload) or {})
    previous = dict(conn.execute("""SELECT sector_id,heat_pos FROM sector_news_heat WHERE ns=%s AND window_id=(
        SELECT window_id FROM news_windows WHERE ns=%s AND trade_date=%s AND state='PUBLISHED' AND window_id<>%s
        ORDER BY published_at DESC LIMIT 1)""", (ns, ns, trade_date, window_id)).fetchall())
    has_previous = conn.execute("""SELECT 1 FROM news_windows WHERE ns=%s AND trade_date=%s AND state='PUBLISHED'
                                   AND window_id<>%s LIMIT 1""", (ns, trade_date, window_id)).fetchone() is not None
    for sid, row in rows.items():
        change = round(row["pos"] - float(previous.get(sid) or 0), 4) if has_previous else None
        conn.execute("""INSERT INTO sector_news_heat (ns,window_id,trade_date,window_name,sector_id,name,heat_pos,heat_neg,
            heat_rank,heat_change,items,news_refs,params_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
            ON CONFLICT (ns,window_id,sector_id) DO NOTHING""",
            (ns, window_id, trade_date, window, sid, row["name"], round(row["pos"], 4), round(row["neg"], 4),
             row["rank"], change, row["items"], encode(row["refs"]), HEAT_VERSION))
    conn.execute("""UPDATE news_windows SET state='PUBLISHED',scoring=%s,published_at=clock_timestamp(),
                    payload=CASE WHEN payload IS NULL THEN NULL ELSE jsonb_build_object('catalog',payload->'catalog') END
                    WHERE ns=%s AND window_id=%s""", (scoring, ns, window_id))


def heat_rows(conn, ns, trade_date, cutoff, catalog):
    """news-heat-v1 over every scored item of the trade date's windows up to cutoff, decayed to cutoff."""
    rows = conn.execute("""SELECT i.item_id,i.title,i.published_at,i.hot_val,s.polarity,s.strength,s.novelty,s.sectors
        FROM news_scores s JOIN news_items i ON i.ns=s.ns AND i.item_id=s.item_id
        JOIN news_windows w ON w.ns=i.ns AND w.window_id=i.window_id
        WHERE s.ns=%s AND s.status='SCORED' AND s.polarity IN ('+','-') AND w.trade_date=%s AND i.published_at<=%s""",
                        (ns, trade_date, cutoff)).fetchall()
    names = dict(catalog)
    for stored in conn.execute("""SELECT payload->'catalog' FROM news_windows WHERE ns=%s AND trade_date=%s
                                  AND payload ? 'catalog'""", (ns, trade_date)).fetchall():
        for sid, name in (_json(stored[0]) or {}).items():
            names.setdefault(sid, name)
    result = {}
    for item_id, title, published, hot_val, polarity, strength, novelty, sectors in rows:
        score = dict(strength=strength, novelty=novelty)
        for sector in _json(sectors) or []:
            value = contribution(score, sector["basis"], published.astimezone(CHINA), trade_date, cutoff, hot_val)
            row = result.setdefault(sector["sid"], dict(name=names.get(sector["sid"]) or None, pos=0.0, neg=0.0,
                                                        items=0, refs=[]))
            row["pos" if polarity == "+" else "neg"] += value
            row["items"] += 1
            row["refs"].append(dict(ref=item_id, title=title[:40], p=polarity, s=strength, v=round(value, 3)))
    ranked = sorted((sid for sid, row in result.items() if row["pos"] > 0), key=lambda sid: (-result[sid]["pos"], sid))
    for row in result.values():
        row["rank"] = None
        row["refs"] = sorted(row["refs"], key=lambda ref: -ref["v"])[:5]
    for rank, sid in enumerate(ranked, 1):
        result[sid]["rank"] = rank
    return result


def feedback(window, cutoff, scoring, stats, top):
    stamp = cutoff.astimezone(CHINA).strftime("%H:%M") if cutoff else "--:--"
    mode = {"MODEL": "模型打分", "PROGRAM_ONLY": "未打分，按程序发布", "EMPTY": "无新条目"}.get(scoring, scoring)
    names = "、".join(f"{name or sid}({float(pos):.1f})" for sid, name, pos, _ in top) or "无"
    return (f"【热点新闻 {window} {stamp}】抓取 {stats.get('fetched', 0)} 条，入选 {stats.get('kept', 0)} 条，"
            f"打分 {stats.get('scored', 0)} 条（{mode}）。热度前列：{names}。"
            f"妙想 {stats.get('mx_ok', 0)}/{stats.get('mx_calls', 0)} 次。新闻热度只记录展示，不参与本期买卖。")


def retention(ledger, now=None):
    """Remove windows (cascading items, scores, heat), MX usage and raw news pages older than 180 days."""
    limit = (now or datetime.now(CHINA)) - timedelta(days=RETENTION_DAYS)
    with ledger._connect() as conn, conn.transaction():
        windows = conn.execute("DELETE FROM news_windows WHERE ns=%s AND trade_date<%s", (ledger.ns, limit.date())).rowcount
        conn.execute("DELETE FROM mx_daily_usage WHERE ns=%s AND usage_date<%s", (ledger.ns, limit.date()))
        pages = conn.execute("""DELETE FROM supplier_market_batches WHERE scope->>'purpose'='news' AND collected_at<%s
            AND ((provider='kaipanla' AND endpoint IN ('095','096','097','099')) OR (provider='octop' AND endpoint='mx-news'))""",
                             (limit,)).rowcount
    return dict(windows=windows, pages=pages, before=limit.date().isoformat())


def news_tick(news, captures, client=None, state=None):
    """Worker lane: expire, collect at most one queued window, daily retention after the close."""
    ledger = news.ledger
    if news.paused():
        return dict(state="PAUSED")
    state = state if state is not None else {}
    with ledger._connect() as lock:
        acquired, = lock.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                                 (ledger.ns + ":news-window-worker",)).fetchone()
        if not acquired:
            return dict(state="BUSY")
        try:
            news.expire()
            now = datetime.now(CHINA)
            if now.time() >= time(15, 30) and state.get("retention") != now.date():
                state["retention"] = now.date()
                state["retention_result"] = retention(ledger, now)
            job = news.claim()
            if job is None:
                return dict(state="IDLE", retention=state.get("retention_result"))
            try:
                return news.collect(job, captures, client)
            except (psycopg.Error, OSError, ValueError, KeyError, TypeError, nc.ProbeError) as exc:
                LOG.exception("news window collection failed")
                with ledger._connect() as conn:
                    conn.execute("UPDATE news_windows SET state='FAILED',error_code=%s WHERE ns=%s AND window_id=%s",
                                 ("NEWS_COLLECTION_" + type(exc).__name__.upper()[:40], ledger.ns, job["window_id"]))
                return dict(state="FAILED", window=job["window"])
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (ledger.ns + ":news-window-worker",))

# ---------------------------------------------------------------- read model (workspace)

COMPARE_SQL = """
SELECT s.trade_date::text, s.slot, s.report_id, s.sector_id, s.etf, s.phase, s.selected, s.queued, s.queue_position,
       s.valid_rank, s.submitted_rank, s.warning, s.demotion, s.demotion_source, s.reference_price,
       o.status, o.sessions, o.r_t1_open, o.r_t1_close, o.r_3d_max, o.r_3d_min, o.r_last_close, o.touch_first,
       o.touch_session, o.account_status, w.window_name, h.heat_rank, h.heat_pos
FROM candidate_scores s
LEFT JOIN candidate_outcomes o ON o.ns = s.ns AND o.report_id = s.report_id AND o.engine = s.engine
     AND o.sector_id = s.sector_id AND o.etf = s.etf AND o.label_version = %s
LEFT JOIN LATERAL (SELECT nw.window_id, nw.window_name FROM news_windows nw WHERE nw.ns = s.ns
     AND nw.trade_date = s.trade_date AND nw.state = 'PUBLISHED' AND nw.published_at <= s.published_at
     ORDER BY nw.published_at DESC LIMIT 1) w ON true
LEFT JOIN sector_news_heat h ON h.ns = s.ns AND h.window_id = w.window_id AND h.sector_id = s.sector_id
WHERE s.ns = %s AND s.engine = %s AND s.trade_date BETWEEN %s AND %s
"""
NEWS_GROUPS = ("HEAT_TOP10", "HEAT_OTHER", "NO_HEAT", "NO_SNAPSHOT")


def news_group(row):
    if row["window_name"] is None:
        return "NO_SNAPSHOT"
    if row["heat_rank"] is not None and row["heat_rank"] <= 10:
        return "HEAT_TOP10"
    if row["heat_pos"] is not None and float(row["heat_pos"]) > 0:
        return "HEAT_OTHER"
    return "NO_HEAT"


def _window_view(values):
    window_id, name, state, scoring, error, stats, created, collected, published, deadline = values
    stats = _json(stats) or {}
    flash = stats.get("kpl096") or {}
    stamp = lambda value: value.astimezone(CHINA).isoformat() if value else None
    return dict(window=name, window_id=str(window_id), state=state, scoring=scoring, error=error,
                created_at=stamp(created), collected_at=stamp(collected), published_at=stamp(published),
                deadline=stamp(deadline), fetched=stats.get("fetched"), kept=stats.get("kept"),
                scored=stats.get("scored"), unscored=stats.get("unscored"), rejected=stats.get("rejected"),
                mapped_ratio=stats.get("mapped_ratio"), pages=flash.get("pages"),
                newest_age_seconds=flash.get("newest_age_seconds"), cid_gap_ratio=flash.get("cid_gap_ratio"),
                errors=stats.get("errors"), source_down=stats.get("source_down"), mx=stats.get("mx"),
                dropped=stats.get("dropped"))


LEAD_RETURN = 0.01
JUMP_HEAT = 3.0


def _returns(evidence):
    result = {}
    for sid, row in (_json(evidence) or {}).items():
        try:
            result[sid] = float(row["board_return_ratio"])
        except (KeyError, TypeError, ValueError):
            continue
    return result


def timeliness(conn, ns, start, end):
    """Plan section 6: does news lead the board move, and how did the pre-open batch's top sectors do?

    A heat jump (rise >= 3 against the previous window, or a first top-10 entry with heat >= 3) leads the price
    when the first round after it still shows the board below +1% and a later round of the day reaches +1%.
    """
    windows = conn.execute("""SELECT window_id, trade_date, window_name, published_at FROM news_windows
        WHERE ns=%s AND state='PUBLISHED' AND trade_date BETWEEN %s AND %s ORDER BY published_at""",
                           (ns, start, end)).fetchall()
    reports = {}
    for at, evidence in conn.execute("""SELECT at, market_evidence FROM report_summaries WHERE ns=%s
            AND substr(at::text,1,10) BETWEEN %s AND %s ORDER BY at""", (ns, str(start), str(end))).fetchall():
        when = datetime.fromisoformat(str(at)).astimezone(CHINA)
        reports.setdefault(when.date(), []).append((when, _returns(evidence)))
    counts = dict(NEWS_LED=0, PRICE_FIRST=0, NO_FOLLOW=0, UNOBSERVED=0)
    seen, n0 = set(), dict(days=0, samples=0, percentile_sum=0.0, up=0)
    for window_id, day, name, published in windows:
        rows = conn.execute("""SELECT sector_id, heat_pos, heat_change, heat_rank FROM sector_news_heat
            WHERE ns=%s AND window_id=%s AND heat_rank IS NOT NULL""", (ns, window_id)).fetchall()
        rounds = [(when, values) for when, values in reports.get(day, []) if when >= published]
        if name == "N0" and reports.get(day):
            last = reports[day][-1][1]
            values = list(last.values())
            top = [sid for sid, _, _, rank in rows if rank <= 10 and sid in last]
            if top and values:
                n0["days"] += 1
                for sid in top:
                    n0["samples"] += 1
                    n0["percentile_sum"] += sum(1 for v in values if v < last[sid]) / len(values)
                    n0["up"] += int(last[sid] > 0)
        for sid, pos, change, rank in rows:
            pos, change = float(pos), None if change is None else float(change)
            jumped = (change is not None and change >= JUMP_HEAT) or (change is None and pos >= JUMP_HEAT and rank <= 10)
            if not jumped or (day, sid) in seen:
                continue
            seen.add((day, sid))
            path = [values[sid] for _, values in rounds if sid in values]
            if not path:
                counts["UNOBSERVED"] += 1
            elif path[0] >= LEAD_RETURN:
                counts["PRICE_FIRST"] += 1
            elif any(value >= LEAD_RETURN for value in path[1:]):
                counts["NEWS_LED"] += 1
            else:
                counts["NO_FOLLOW"] += 1
    decided = counts["NEWS_LED"] + counts["PRICE_FIRST"]
    return dict(lead=dict(counts, ratio=round(counts["NEWS_LED"] / decided, 4) if decided else None,
                          rule="ratio < 30% -> news weight 0.20 -> 0.10"),
                n0=dict(days=n0["days"], samples=n0["samples"],
                        mean_percentile=round(n0["percentile_sum"] / n0["samples"], 4) if n0["samples"] else None,
                        up_share=round(n0["up"] / n0["samples"], 4) if n0["samples"] else None))


def news_led_rounds(conn, ns, start, end):
    """Rounds whose discovery recorded news-led candidates (shadow) or added them (on)."""
    # Copied into candidate_rounds after the close; reading report payloads here took seconds per request.
    rows = conn.execute("""SELECT published_at, report_id, discovery FROM candidate_rounds WHERE ns=%s AND engine='AI'
        AND trade_date BETWEEN %s AND %s AND discovery ? 'news_mode' ORDER BY published_at DESC""",
                        (ns, start, end)).fetchall()
    result = []
    for at, report_id, discovery in rows:
        discovery = _json(discovery) or {}
        result.append(dict(at=str(at), report_id=report_id, mode=discovery.get("news_mode"),
                           window=discovery.get("news_window"), news_led=discovery.get("news_led") or []))
    return dict(rounds=len(result), with_candidates=sum(1 for row in result if row["news_led"]), recent=result[:20])


def read_news(ledger, query, *, today=None):
    """Windows and heat of one day, plus candidate outcomes grouped by the sector's news heat at round time."""
    from urllib.parse import parse_qs
    from . import candidate_outcomes as co
    params = {key: values[-1] for key, values in parse_qs(query or "", strict_parsing=bool(query)).items()}
    if set(params) - {"start", "end", "day", "window"}:
        raise ValueError("unsupported news query")
    end = date.fromisoformat(params["end"]) if params.get("end") else (today or datetime.now(CHINA).date())
    start = date.fromisoformat(params["start"]) if params.get("start") else end - timedelta(days=30)
    if start > end or (end - start).days > 400:
        raise ValueError("invalid news range")
    if params.get("window") and params["window"] not in WINDOWS:
        raise ValueError("invalid news window")
    ns = ledger.ns
    with ledger._connect() as conn:
        day = date.fromisoformat(params["day"]) if params.get("day") else conn.execute(
            "SELECT max(trade_date) FROM news_windows WHERE ns=%s AND trade_date<=%s", (ns, end)).fetchone()[0]
        windows = [_window_view(values) for values in conn.execute(
            """SELECT window_id,window_name,state,scoring,error_code,stats,created_at,collected_at,published_at,deadline
               FROM news_windows WHERE ns=%s AND trade_date=%s ORDER BY window_name""", (ns, day)).fetchall()] if day else []
        chosen = next((w for w in reversed(windows) if w["state"] == "PUBLISHED"
                       and (not params.get("window") or w["window"] == params["window"])), None)
        heat = []
        if chosen:
            for sid, name, pos, neg, rank, change, items, refs in conn.execute(
                    """SELECT sector_id,name,heat_pos,heat_neg,heat_rank,heat_change,items,news_refs FROM sector_news_heat
                       WHERE ns=%s AND window_id=%s ORDER BY heat_rank NULLS LAST, heat_neg DESC LIMIT 40""",
                    (ns, UUID(chosen["window_id"]))).fetchall():
                heat.append(dict(sector_id=sid, name=name, heat_pos=str(pos), heat_neg=str(neg), heat_rank=rank,
                                 heat_change=None if change is None else str(change), items=items, refs=_json(refs)))
        mx = conn.execute("SELECT requests,ok,failures,disabled_reason FROM mx_daily_usage WHERE ns=%s AND usage_date=%s",
                          (ns, day or end)).fetchone()
        raw = conn.execute(COMPARE_SQL, (co.LABEL_VERSION, ns, co.ENGINE, start.isoformat(), end.isoformat())).fetchall()
        timely = timeliness(conn, ns, start, end)
        led = news_led_rounds(conn, ns, start, end)
    rows = []
    for values in raw:
        row = dict(zip(co.FIELDS + ("window_name", "heat_rank", "heat_pos"), values))
        for key in ("reference_price", "r_t1_open", "r_t1_close", "r_3d_max", "r_3d_min", "r_last_close"):
            row[key] = None if row[key] is None else str(row[key])
        rows.append(row)
    queued = [row for row in rows if row["queued"]]
    return dict(prompt_version=PROMPT_VERSION, heat_version=HEAT_VERSION, day=day.isoformat() if day else None,
                windows=windows, heat_window=chosen["window"] if chosen else None, heat=heat,
                mx_usage=dict(zip(("requests", "ok", "failures", "disabled_reason"), mx)) if mx else None,
                mx_daily_cap=MX_DAILY_CAP, range=dict(start=start.isoformat(), end=end.isoformat()),
                label_version=co.LABEL_VERSION, timeliness=timely, news_led=led,
                compare_all={name: co.group_stats([r for r in rows if news_group(r) == name]) for name in NEWS_GROUPS},
                compare_queued={name: co.group_stats([r for r in queued if news_group(r) == name]) for name in NEWS_GROUPS})