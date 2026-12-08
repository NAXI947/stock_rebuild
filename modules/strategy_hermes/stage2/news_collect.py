"""Kaipanla news pages for the OCTOP news windows (news plan P2): fetch, normalize, prefilter, map.

No model call runs here. Pages are saved as supplier batches like other provider data; items are
normalized for ``news_rounds``. Sector mapping is program-only: plate codes carried by the item map
directly, stock codes map through the latest complete saved 046 membership pages.
"""
from datetime import datetime, timedelta, timezone
import html
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request

from ..simulator import CHINA
from .market_bootstrap import ProbeError, fetch, save

NEWS_HOSTS = {"095": "apparticle.longhuvip.com", "096": "apparticle.longhuvip.com", "097": "applhb.longhuvip.com",
              "099": "applhb.longhuvip.com"}
OVERRIDES = {"095": {"Index"}, "096": {"st", "Index"}, "097": {"Index"}, "099": {"ID"}}
TOPIC_DETAILS = 3
PAGE_ROWS = 100
MAX_PAGES = 12
PLATE = re.compile(r"80[0-9]{4}\Z")
STOCK = re.compile(r"(?:00|30|60|68)[0-9]{4}\Z")
CONTENT_CHARS = 600
MODEL_CHARS = 160
MAX_PLATES_PER_ITEM = 4
STOCK_PLATES_PER_ITEM = 2
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Pure quote broadcasts: no tagged stock or plate and a short "X rose/fell n%" sentence.
NOISE = re.compile(
    r"(期货|期指|指数|汇率|美元|欧元|日元|英镑|离岸人民币|在岸人民币|原油|黄金|白银|铜价|比特币|以太坊|国债收益率|"
    r"美股|港股|恒生|日经|道指|纳指|标普|欧股|富时|DAX|韩国综合).{0,24}(涨|跌|升|降|报|收|拉升|跳水|走高|走低)")
KEYWORDS = re.compile(
    r"国务院|国常会|发改委|工信部|财政部|商务部|央行|人民银行|证监会|金融监管|国资委|科技部|能源局|网信办|卫健委|药监局|"
    r"政策|规划|方案|意见|通知|印发|出台|补贴|专项|试点|标准|立法|"
    r"订单|中标|签约|签署|合作|量产|投产|扩产|涨价|提价|首发|获批|批准|注册证|突破|发布|新品|上市|"
    r"并购|重组|收购|回购|增持|业绩|预增|扭亏|净利|营收|"
    r"人工智能|AI|大模型|算力|芯片|半导体|光刻|存储|机器人|低空|无人机|卫星|航天|商业航天|军工|"
    r"新能源|光伏|储能|锂电|固态电池|氢能|核电|风电|电网|特高压|"
    r"创新药|医药|疫苗|医疗|消费|汽车|智驾|稀土|有色|煤炭|钢铁|化工|地产|券商|银行|保险")


def _private(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise ProbeError("news link file must be an absolute regular file", kind="CONFIG_UNAVAILABLE")
    return path


def link_file(root, endpoint):
    files = sorted(Path(root).glob(endpoint + "_*.json"))
    if len(files) != 1:
        raise ProbeError("expected one news link per endpoint", kind="CONFIG_UNAVAILABLE")
    return _private(files[0])


def configured(root):
    """News windows need at least the 096 flash link next to the existing captures."""
    if not root:
        return False
    try:
        link_file(root, "096")
    except (ProbeError, OSError):
        return False
    return True


def news_request(root, endpoint, overrides=None):
    capture = json.loads(link_file(root, endpoint).read_text(encoding="utf-8-sig"))
    parsed = urlsplit(capture["专属接口链接"].strip())
    if (parsed.scheme != "https" or parsed.hostname != NEWS_HOSTS[endpoint] or parsed.path != "/w1/api/index.php"
            or parsed.username or parsed.password or parsed.port not in (None, 443) or parsed.fragment):
        raise ProbeError("news link does not match its provider origin", kind="CONFIG_UNAVAILABLE")
    args = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if overrides:
        if not set(overrides) <= OVERRIDES[endpoint]:
            raise ProbeError("unsupported news parameter override", kind="CONFIG_UNAVAILABLE")
        args.update({key: str(value) for key, value in overrides.items()})
    uri = urlunsplit(parsed._replace(query=urlencode(args)))
    return Request(uri, headers={"Accept": "application/json"}), {k: args[k] for k in ("st", "Index") if k in args}


def fetch_page(root, endpoint, overrides=None, *, timeout=10):
    request, scope = news_request(root, endpoint, overrides)
    body = fetch(request, timeout=timeout)
    received = datetime.now(CHINA)
    if not isinstance(body, dict):
        raise ProbeError("invalid news document", kind="FIELD_MISMATCH")
    code = str(body.get("errcode"))
    if code != "0":
        status = code if re.fullmatch(r"-?[0-9]{1,12}", code) else "unrecognized"
        raise ProbeError("news provider status rejected", kind="PROVIDER_STATUS", details={"provider_code": status})
    if not isinstance(body.get("List"), list):
        raise ProbeError("news provider returned no list", kind="FIELD_MISMATCH")
    return body, scope, received


def epoch(value):
    try:
        seconds = int(str(value))
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return (EPOCH + timedelta(seconds=seconds)).astimezone(CHINA)


def source_clock(body):
    when = epoch(body.get("Time"))
    return when.isoformat() if when else None


def clean(text, limit=CONTENT_CHARS):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _tags(rows):
    stocks, plates = [], []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, list) or len(row) < 2 or not isinstance(row[0], str) or not isinstance(row[1], str):
            continue
        code, name = row[0].strip(), row[1].strip()[:20]
        if PLATE.fullmatch(code) and ("kaipanla:" + code, name) not in plates:
            plates.append(("kaipanla:" + code, name))
        elif STOCK.fullmatch(code) and (code, name) not in stocks:
            stocks.append((code, name))
    return stocks[:12], plates[:MAX_PLATES_PER_ITEM]


def flash_items(rows, received):
    items = []
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("CID", "")).isdigit():
            continue
        published = epoch(row.get("Time"))
        if published is None or published > received + timedelta(seconds=60):
            continue
        content = clean(row.get("Content"))
        title = clean(row.get("Title"), 120)
        if not title:
            match = re.match(r"【([^】]{2,80})】", content)
            title = match.group(1) if match else content[:40]
        if not content and not title:
            continue
        stocks, plates = _tags(row.get("Stocks"))
        items.append(dict(item_id="kpl:" + row["CID"], source="kpl096", cid=int(row["CID"]), published_at=published,
                          title=title, content=content, stocks=stocks, plates=plates, hot_val=None))
    return items


def headline_items(rows, received):
    items = []
    for day in rows:
        for row in (day.get("Detail") or []) if isinstance(day, dict) else ():
            if not isinstance(row, dict) or str(row.get("IsDel", "0")) != "0" or not str(row.get("ID", "")).isdigit():
                continue
            published = epoch(row.get("AddTime"))
            if published is None or published > received + timedelta(seconds=60):
                continue
            title = clean(row.get("Title"), 120)
            if title:
                items.append(dict(item_id="kplh:" + row["ID"], source="kpl095", cid=None, published_at=published,
                                  title=title, content=clean(row.get("Content")), stocks=[], plates=[], hot_val=None))
    return items


def topic_items(rows, received):
    items = []
    for day in rows:
        for row in (day.get("List") or []) if isinstance(day, dict) else ():
            if not isinstance(row, dict) or not str(row.get("ID", "")).isdigit():
                continue
            published = epoch(row.get("Time"))
            title = clean(row.get("Title"), 120)
            if published is None or published > received + timedelta(seconds=60) or not title:
                continue
            hot = row.get("HotVal")
            items.append(dict(item_id="kplt:" + row["ID"], source="kpl097", cid=None, published_at=published,
                              title=title, content="", stocks=[], plates=[],
                              hot_val=hot if type(hot) is int and hot > 0 else None))
    return items


def prefilter(items):
    """Drop duplicates and pure quote broadcasts; keep tagged items and policy/industry keywords."""
    kept, seen, dropped = [], set(), dict(duplicate=0, quote_broadcast=0, untagged=0)
    for item in items:
        key = item["title"] + "|" + item["content"][:50]
        if key in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(key)
        text = item["title"] + " " + item["content"]
        tagged = bool(item["stocks"] or item["plates"])
        if item["source"] in ("kpl095", "kpl097", "mx"):
            kept.append(item)
        elif not tagged and NOISE.search(text) and len(item["content"]) < 120:
            dropped["quote_broadcast"] += 1
        elif tagged or KEYWORDS.search(text):
            kept.append(item)
        else:
            dropped["untagged"] += 1
    return kept, dropped


def collect_flash(ledger, root, since, cutoff, window_key, *, deadline):
    """Page 096 newest-first until older than ``since``; each page is saved as one supplier batch."""
    items, pages, errors, fetched = [], 0, [], 0
    oldest = None
    for page in range(MAX_PAGES):
        if datetime.now(CHINA) >= deadline:
            errors.append("DEADLINE")
            break
        try:
            body, scope, received = fetch_page(root, "096", {"st": PAGE_ROWS, "Index": page * PAGE_ROWS})
        except ProbeError as exc:
            errors.append(getattr(exc, "kind", "PROVIDER_ERROR") or "PROVIDER_ERROR")
            break
        pages += 1
        rows = body["List"]
        save(ledger, "kaipanla", "096", dict(scope, purpose="news", window=window_key), dict(rows=rows),
             len(rows), source_clock(body), received)
        page_items = flash_items(rows, received)
        fetched += len(page_items)
        items.extend(item for item in page_items if since < item["published_at"] <= cutoff)
        if page_items:
            oldest = min(item["published_at"] for item in page_items)
        if len(rows) < PAGE_ROWS or (oldest is not None and oldest <= since):
            break
    else:
        errors.append("PAGE_LIMIT")
    unique = {item["cid"]: item for item in items}
    cids = sorted(unique)
    gap = 0.0
    if len(cids) > 1:
        span = cids[-1] - cids[0] + 1
        gap = round(1 - len(cids) / span, 4)
    newest = max((item["published_at"] for item in unique.values()), default=None)
    return list(unique.values()), dict(pages=pages, fetched=fetched, in_window=len(unique), errors=errors,
                                       newest_age_seconds=int((cutoff - newest).total_seconds()) if newest else None,
                                       cid_gap_ratio=gap, reached_since=bool(oldest and oldest <= since))


def collect_simple(ledger, root, endpoint, since, cutoff, window_key):
    try:
        body, scope, received = fetch_page(root, endpoint)
    except ProbeError as exc:
        return [], dict(errors=[getattr(exc, "kind", "PROVIDER_ERROR") or "PROVIDER_ERROR"])
    except OSError:
        return [], dict(errors=["CONFIG_UNAVAILABLE"])
    rows = body["List"]
    save(ledger, "kaipanla", endpoint, dict(scope, purpose="news", window=window_key), dict(rows=rows),
         len(rows), source_clock(body), received)
    parse = headline_items if endpoint == "095" else topic_items
    items = [item for item in parse(rows, received) if since < item["published_at"] <= cutoff]
    return items, dict(errors=[], in_window=len(items))


def topic_details(ledger, root, items, window_key, *, deadline, limit=TOPIC_DETAILS):
    """099 article text (and plate codes when given) for the hottest new 097 topics; one request each."""
    stats = dict(requested=0, ok=0, errors=[])
    try:
        link_file(root, "099")
    except (ProbeError, OSError):
        stats["errors"].append("CONFIG_UNAVAILABLE")
        return stats
    topics = sorted((item for item in items if item["source"] == "kpl097"), key=lambda item: -(item["hot_val"] or 0))
    for item in topics[:limit]:
        if datetime.now(CHINA) >= deadline:
            stats["errors"].append("DEADLINE")
            break
        stats["requested"] += 1
        try:
            request, scope = news_request(root, "099", {"ID": item["item_id"].split(":", 1)[1]})
            body = fetch(request, timeout=10)
            received = datetime.now(CHINA)
            if not isinstance(body, dict) or str(body.get("errcode")) != "0":
                raise ProbeError("news provider status rejected", kind="PROVIDER_STATUS")
        except ProbeError as exc:
            stats["errors"].append(getattr(exc, "kind", None) or "PROVIDER_ERROR")
            continue
        save(ledger, "kaipanla", "099", dict(purpose="news", window=window_key, ID=item["item_id"].split(":", 1)[1]),
             dict(title=body.get("Title"), content=body.get("Content"), zs=body.get("ZSCode"), time=body.get("Time")),
             1, None, received)
        item["content"] = clean(body.get("Content"))
        for code in re.findall(r"80[0-9]{4}", str(body.get("ZSCode") or ""))[:MAX_PLATES_PER_ITEM]:
            if ("kaipanla:" + code) not in {sid for sid, _ in item["plates"]}:
                item["plates"].append(("kaipanla:" + code, ""))
        stats["ok"] += 1
    return stats


# ---------------------------------------------------------------- program-side sector mapping

def sector_board(conn):
    """Latest saved 041 ranking: sector id -> (name, strength rank)."""
    rows = conn.execute(
        """WITH latest AS (SELECT max(source_clock) AS at FROM supplier_market_batches
                           WHERE provider='kaipanla' AND endpoint='041'
                             AND scope->>'purpose' IS DISTINCT FROM 'intraday-boards')
           SELECT DISTINCT ON (b.scope->>'Index') b.body
           FROM supplier_market_batches b, latest
           WHERE b.provider='kaipanla' AND b.endpoint='041' AND b.source_clock >= latest.at - interval '5 minutes'
             AND b.scope->>'purpose' IS DISTINCT FROM 'intraday-boards'
           ORDER BY b.scope->>'Index', b.collected_at DESC""").fetchall()
    board = []
    for (body,) in rows:
        body = json.loads(body) if isinstance(body, str) else body
        for row in body.get("rows") or ():
            if isinstance(row, list) and len(row) > 2 and isinstance(row[0], str) and PLATE.fullmatch(row[0]):
                try:
                    strength = float(row[2])
                except (TypeError, ValueError):
                    strength = float("-inf")
                board.append(("kaipanla:" + row[0], str(row[1])[:20], strength))
    board.sort(key=lambda row: -row[2])
    return {sid: (name, rank) for rank, (sid, name, _) in enumerate(board, 1)}


def stock_plates(conn, codes):
    """Plates containing each stock in the latest saved 046 date covering at least 100 plates."""
    codes = sorted(set(codes))
    if not codes:
        return {}
    rows = conn.execute(
        """WITH day AS (SELECT scope->>'Date' AS d FROM supplier_market_batches
                        WHERE provider='kaipanla' AND endpoint='046' AND scope ? 'Date'
                        GROUP BY 1 HAVING count(DISTINCT scope->>'PlateID') >= 100 ORDER BY 1 DESC LIMIT 1)
           SELECT DISTINCT b.scope->>'PlateID', r->>0
           FROM supplier_market_batches b, day, jsonb_array_elements(b.body->'rows') r
           WHERE b.provider='kaipanla' AND b.endpoint='046' AND b.scope->>'Date'=day.d
             AND r->>0 = ANY(%s::text[])""", (codes,)).fetchall()
    result = {}
    for plate, code in rows:
        if isinstance(plate, str) and PLATE.fullmatch(plate):
            result.setdefault(code, set()).add("kaipanla:" + plate)
    return result


def map_items(items, board, plates_of):
    """Attach program candidates: DIRECT plate tags first, then up to two STOCK plates per item."""
    for item in items:
        candidates = [dict(sid=sid, basis="DIRECT") for sid, _ in item["plates"]]
        direct = {row["sid"] for row in candidates}
        counts = {}
        for code, _ in item["stocks"]:
            for sid in plates_of.get(code, ()):
                if sid not in direct:
                    counts[sid] = counts.get(sid, 0) + 1
        ranked = sorted(counts, key=lambda sid: (-counts[sid], board.get(sid, ("", 10 ** 6))[1], sid))
        candidates.extend(dict(sid=sid, basis="STOCK") for sid in ranked[:STOCK_PLATES_PER_ITEM])
        if item.get("query_sector") and item["query_sector"] not in {row["sid"] for row in candidates}:
            candidates.append(dict(sid=item["query_sector"], basis="QUERY"))
        item["candidates"] = candidates
    return items


def catalog(items, board, *, size=60):
    names = {sid: name for sid, (name, _) in board.items()}
    for item in items:
        for sid, name in item["plates"]:
            names.setdefault(sid, name)
    chosen = []
    for item in items:
        for row in item["candidates"]:
            if row["sid"] not in chosen:
                chosen.append(row["sid"])
    for sid, _ in sorted(board.items(), key=lambda pair: pair[1][1]):
        if len(chosen) >= size:
            break
        if sid not in chosen:
            chosen.append(sid)
    return {sid: names.get(sid, "") for sid in chosen}