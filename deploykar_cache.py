"""DeployKar Cache (Redis-compatible), used as a read cache in front of Postgres.

Wire a Cache to this backend on the DeployKar canvas and keep the suggested variable name:
  REDIS_URL   rediss://default:<password>@<cache>.cache.deploykar.tech:6379  (TLS, keep it on the server)

Without REDIS_URL every call here is a no-op and the API reads Postgres as before. If the Cache
stops answering, requests go straight to Postgres and the Cache is retried after CACHE_RETRY_SECONDS:
a slow or missing cache must never make the API slow or failing.
"""

import json
import logging
import os
import threading
import time

import redis

log = logging.getLogger("employee-backend.cache")

TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
RETRY_SECONDS = int(os.getenv("CACHE_RETRY_SECONDS", "30"))
TIMEOUT_SECONDS = float(os.getenv("CACHE_TIMEOUT_SECONDS", "0.5"))
PREFIX = os.getenv("CACHE_KEY_PREFIX", "employee-backend:")

_lock = threading.Lock()
_client = None
_down_until = 0.0
_last_error = None
_stale = False  # a write could not clear its keys: wipe this app's keys before trusting the Cache again
_counts = {"hits": 0, "misses": 0, "errors": 0}


def configured():
    return bool(os.getenv("REDIS_URL"))


def host():
    if not configured():
        return None
    return os.environ["REDIS_URL"].split("@", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]


def _get_client():
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                url = os.environ["REDIS_URL"]
                options = {}
                if url.startswith("rediss://"):
                    try:  # the slim Python images may lack system CA certificates; requests brings certifi
                        import certifi

                        options["ssl_ca_certs"] = certifi.where()
                    except ImportError:
                        pass
                _client = redis.Redis.from_url(
                    url,
                    decode_responses=True,
                    socket_connect_timeout=TIMEOUT_SECONDS,
                    socket_timeout=TIMEOUT_SECONDS,
                    health_check_interval=30,
                    retry_on_timeout=False,
                    **options,
                )
    return _client


def _count(name):
    with _lock:
        _counts[name] += 1


def _available():
    global _stale
    if not configured() or time.monotonic() < _down_until:
        return False
    if _stale:
        try:
            removed = clear()
        except redis.RedisError as error:
            _failed(error, "clear after outage")
            return False
        _stale = False
        log.info("cache back: removed %s keys that may have changed while it was unreachable", removed)
    return True


def _failed(error, operation):
    """Connection trouble: stop using the Cache for a while. Command errors (e.g. full) don't."""
    global _down_until, _last_error
    _count("errors")
    _last_error = f"{operation}: {type(error).__name__}: {error}"[:300]
    if isinstance(error, (redis.ConnectionError, redis.TimeoutError)):
        if time.monotonic() >= _down_until:
            log.warning("cache unreachable, reading Postgres for %ss: %s", RETRY_SECONDS, _last_error)
        _down_until = time.monotonic() + RETRY_SECONDS
    else:
        log.warning("cache %s failed: %s", operation, _last_error)


def _key(name):
    return PREFIX + name


def get_json(name):
    """The cached value, or None on a miss, when no Cache is wired, or when it isn't answering."""
    if not _available():
        return None
    try:
        raw = _get_client().get(_key(name))
    except redis.RedisError as error:
        _failed(error, "get")
        return None
    if raw is None:
        _count("misses")
        return None
    _count("hits")
    return json.loads(raw)


def set_json(name, value, ttl=None):
    if not _available():
        return
    try:
        _get_client().set(_key(name), json.dumps(value, default=str), ex=ttl or TTL_SECONDS)
    except redis.RedisError as error:
        _failed(error, "set")


def delete(*names):
    global _stale
    if not names or not configured():
        return
    if not _available():
        _stale = True
        return
    try:
        _get_client().unlink(*[_key(n) for n in names])
    except redis.RedisError as error:
        _stale = True
        _failed(error, "delete")


def cached(name, load, ttl=None):
    """Cache-aside: return (value, "HIT" | "MISS" | "OFF"); on a miss load() is called and its result stored."""
    if not _available():
        return load(), "OFF"
    value = get_json(name)
    if value is not None:
        return value, "HIT"
    value = load()
    if value is not None:
        set_json(name, value, ttl)
    return value, ("MISS" if _available() else "OFF")


def clear():
    """Remove this app's keys only (by prefix), never the whole Cache: other apps may share it."""
    if not configured():
        return 0
    removed = 0
    client = _get_client()
    batch = []
    for key in client.scan_iter(match=PREFIX + "*", count=500):
        batch.append(key)
        if len(batch) >= 500:
            removed += client.unlink(*batch)
            batch = []
    if batch:
        removed += client.unlink(*batch)
    return removed


def stats():
    with _lock:
        counts = dict(_counts)
    looked_up = counts["hits"] + counts["misses"]
    result = {
        "connected": configured(),
        "host": host(),
        "ttl_seconds": TTL_SECONDS,
        "key_prefix": PREFIX,
        **counts,
        "hit_rate": round(counts["hits"] / looked_up, 3) if looked_up else None,
        "bypassed_for_seconds": max(0, round(_down_until - time.monotonic())) if configured() else 0,
        "last_error": _last_error,
    }
    if not configured():
        return result
    try:
        client = _get_client()
        started = time.perf_counter()
        client.ping()
        result["ping_ms"] = round((time.perf_counter() - started) * 1000, 2)
        memory = client.info("memory")
        result["used_memory"] = memory.get("used_memory_human")
        result["max_memory"] = memory.get("maxmemory_human")
        result["when_full"] = memory.get("maxmemory_policy")
        result["app_keys"] = sum(1 for _ in client.scan_iter(match=PREFIX + "*", count=500))
    except redis.RedisError as error:
        result["reachable"] = False
        result["error"] = f"{type(error).__name__}: {error}"[:300]
    else:
        result["reachable"] = True
    return result
