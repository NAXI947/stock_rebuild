"""Pace physical Tushare calls across workers and CLI collectors using Redis time."""
from hashlib import sha256
import logging
import math
import os
from time import monotonic, sleep
from uuid import uuid4

from redis.exceptions import RedisError

from . import http_json
from .inputs import cache_client
from .settings import Settings

# Two scopes: the credential shared by all APIs and its per-API subquota.
# Reserve both atomically; expired in-flight leases release crashed callers.
ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1])*1000 + math.floor(tonumber(t[2])/1000)
local delay = 0
for i=1,2 do
    local active, pace = KEYS[i], KEYS[i+2]
    redis.call('ZREMRANGEBYSCORE',active,'-inf',now)
    delay = math.max(delay,redis.call('PTTL',pace))
    if redis.call('ZCARD',active) >= tonumber(ARGV[i]) then
        delay = math.max(delay,math.min(100,tonumber(redis.call('ZRANGE',active,0,0,'WITHSCORES')[2])-now))
    end
end
if delay > 0 then return delay end
for i=1,2 do
    redis.call('ZADD',KEYS[i],now+tonumber(ARGV[5]),ARGV[6])
    if redis.call('PTTL',KEYS[i]) < tonumber(ARGV[5]) then redis.call('PEXPIRE',KEYS[i],ARGV[5]) end
    redis.call('SET',KEYS[i+2],'1','PX',ARGV[i+2])
end
return 0
"""
COOLDOWN = """
if redis.call('PTTL',KEYS[1]) < tonumber(ARGV[1]) then redis.call('SET',KEYS[1],'1','PX',ARGV[1]) end
"""


def _limits(values, defaults):
    if not isinstance(values, dict):
        raise ValueError("invalid Tushare rate_limits")
    rpm = values.get("requests_per_minute", defaults[0])
    slots = values.get("max_in_flight", defaults[1])
    if type(rpm) is not int or not 1 <= rpm <= 60000 or type(slots) is not int or not 1 <= slots <= 64:
        raise ValueError("invalid Tushare requests_per_minute or max_in_flight")
    return rpm, slots


def post_json(url, payload, *, config, store, timeout, protocols):
    api = payload["api_name"]
    global_rpm, global_slots = _limits(config.get("rate_limits", {}), (45, 1))
    override = (config.get("api_overrides") or {}).get(api) or {}
    api_rpm, api_slots = _limits(override.get("rate_limits", {}), (global_rpm, global_slots))
    settings = store.settings if store is not None else Settings.from_values(os.environ)
    credential = sha256(payload["token"].encode()).hexdigest()
    key = settings.redis_prefix + "tushare:{" + credential + "}"
    keys = (key + ":active", key + ":" + api + ":active", key + ":pace", key + ":" + api + ":pace")
    lease = uuid4().hex
    deadline = monotonic() + timeout
    try:
        with cache_client(settings) as cache:
            while True:
                delay = cache.eval(ACQUIRE, 4, *keys, global_slots, api_slots,
                                   math.ceil(60000/global_rpm), math.ceil(60000/api_rpm),
                                   math.ceil((timeout+5)*1000), lease)
                if not delay:
                    break
                if delay/1000 >= deadline-monotonic():
                    raise http_json.ProviderHTTPError("Tushare admission deadline", kind="LOCAL_RATE_LIMIT")
                sleep(delay/1000)
            try:
                remaining = deadline-monotonic()
                if remaining <= 0:
                    raise http_json.ProviderHTTPError("Tushare admission deadline", kind="LOCAL_RATE_LIMIT")
                return http_json.post_json(url, payload, timeout=remaining, protocols=protocols)
            except http_json.ProviderHTTPError as exc:
                if exc.details.get("http_status") == 429:
                    seconds = exc.details.get("retry_after_seconds", 60)
                    try:
                        cache.eval(COOLDOWN, 1, keys[2], max(1, seconds)*1000)
                    except RedisError:
                        logging.getLogger(__name__).warning("Tushare quota cooldown could not be saved")
                raise
            finally:
                try:
                    with cache.pipeline(transaction=True) as pipe:
                        pipe.zrem(keys[0], lease).zrem(keys[1], lease).execute()
                except RedisError:
                    # The lease expires independently. Preserve the completed HTTP receipt.
                    logging.getLogger(__name__).warning("Tushare quota lease will expire after a release failure")
    except RedisError as exc:
        raise http_json.ProviderHTTPError("Tushare quota store unavailable", kind="QUOTA_UNAVAILABLE") from exc
