"""Metrics store for the prediction API.

State lives outside the process (Upstash Redis over its REST API,
stdlib HTTP only) because Vercel instances are ephemeral: in-memory
counters reset per instance and would make "monitored" an overclaim.
When no Redis env vars are configured (local dev, tests) an
in-memory store with the same interface is used and labelled as
such; it is never presented as persistent.

Writes are single atomic Lua scripts: one EVAL increments the
request counter, latency histogram, prediction counter/histogram
and the capped prediction log together, so concurrent instances
cannot lose updates. The rate-limit check is a separate atomic
script because it must run before serving, while metrics need the
final status and latency. Fail-open throughout: a Redis outage
degrades metrics (visible via X-Metrics: degraded and /health),
never serving.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.request

LATENCY_BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0]
PROB_BUCKETS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
LOG_CAP = 1000

_RATE_LUA = """
local c = redis.call('INCR', KEYS[1])
if c == 1 then redis.call('EXPIRE', KEYS[1], 120) end
return c
"""

_RECORD_LUA = """
local p = ARGV[1]
redis.call('HINCRBY', p .. 'req', ARGV[2], 1)
redis.call('HINCRBY', p .. 'lat', ARGV[3] .. '|' .. ARGV[4], 1)
redis.call('HINCRBYFLOAT', p .. 'lat_sum', ARGV[3], ARGV[5])
redis.call('HINCRBY', p .. 'lat_count', ARGV[3], 1)
if ARGV[6] ~= '' then
  redis.call('INCR', p .. 'pred_total')
  redis.call('HINCRBY', p .. 'prob', ARGV[6], 1)
  redis.call('LPUSH', p .. 'log', ARGV[7])
  redis.call('LTRIM', p .. 'log', 0, ARGV[8])
end
return 1
"""


def bucket_index(value: float, buckets: list[float]) -> int:
    for i, bound in enumerate(buckets):
        if value <= bound:
            return i
    return len(buckets)  # +Inf bucket


def hash_ip(ip: str) -> str:
    return hashlib.sha256(ip.encode()).hexdigest()[:16]


class MemoryStore:
    """Dev/test fallback. Same aggregates shape as RedisStore.read()."""

    kind = "memory"
    persistent = False

    def __init__(self, rate_limit: int = 60):
        self.rate_limit = rate_limit
        self._lock = threading.Lock()
        self._req: dict[str, int] = {}
        self._lat: dict[str, int] = {}
        self._lat_sum: dict[str, float] = {}
        self._lat_count: dict[str, int] = {}
        self._pred_total = 0
        self._prob: dict[str, int] = {}
        self._log: list[str] = []
        self._rate: dict[str, int] = {}

    def check_rate(self, ip_hash: str) -> tuple[bool, bool]:
        minute = int(time.time() // 60)
        key = f"{ip_hash}:{minute}"
        with self._lock:
            self._rate = {k: v for k, v in self._rate.items()
                          if k.endswith(f":{minute}")}
            self._rate[key] = self._rate.get(key, 0) + 1
            return self._rate[key] <= self.rate_limit, False

    def record(self, method, route, status, latency_s,
               prob=None, log_entry=None) -> bool:
        with self._lock:
            k = f"{method}|{route}|{status}"
            self._req[k] = self._req.get(k, 0) + 1
            lk = f"{route}|{bucket_index(latency_s, LATENCY_BUCKETS)}"
            self._lat[lk] = self._lat.get(lk, 0) + 1
            self._lat_sum[route] = self._lat_sum.get(route, 0.0) + latency_s
            self._lat_count[route] = self._lat_count.get(route, 0) + 1
            if prob is not None:
                self._pred_total += 1
                pk = str(bucket_index(prob, PROB_BUCKETS))
                self._prob[pk] = self._prob.get(pk, 0) + 1
                if log_entry:
                    self._log.insert(0, log_entry)
                    del self._log[LOG_CAP:]
        return False

    def read(self) -> dict | None:
        with self._lock:
            return {
                "req": dict(self._req), "lat": dict(self._lat),
                "lat_sum": dict(self._lat_sum),
                "lat_count": dict(self._lat_count),
                "pred_total": self._pred_total, "prob": dict(self._prob),
            }


class RedisStore:
    kind = "redis"
    persistent = True

    def __init__(self, url: str, token: str, rate_limit: int = 60,
                 prefix: str = "cricnepal:", timeout: float = 1.5):
        self.url = url.rstrip("/")
        self.token = token
        self.rate_limit = rate_limit
        self.prefix = prefix
        self.timeout = timeout
        self.last_error: str | None = None

    def _cmd(self, args: list):
        req = urllib.request.Request(
            self.url, data=json.dumps(args).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = json.loads(resp.read())
        if "error" in payload:
            raise RuntimeError(payload["error"])
        return payload.get("result")

    def _pipeline(self, cmds: list[list]) -> list:
        req = urllib.request.Request(
            f"{self.url}/pipeline", data=json.dumps(cmds).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = json.loads(resp.read())
        out = []
        for item in payload:
            if "error" in item:
                raise RuntimeError(item["error"])
            out.append(item.get("result"))
        return out

    def check_rate(self, ip_hash: str) -> tuple[bool, bool]:
        minute = int(time.time() // 60)
        key = f"{self.prefix}rl:{ip_hash}:{minute}"
        try:
            count = self._cmd(["EVAL", _RATE_LUA, "1", key])
            self.last_error = None
            return int(count) <= self.rate_limit, False
        except Exception as exc:  # fail open, visibly
            self.last_error = type(exc).__name__
            return True, True

    def record(self, method, route, status, latency_s,
               prob=None, log_entry=None) -> bool:
        try:
            self._cmd(["EVAL", _RECORD_LUA, "0", self.prefix,
                       f"{method}|{route}|{status}", route,
                       str(bucket_index(latency_s, LATENCY_BUCKETS)),
                       repr(float(latency_s)),
                       "" if prob is None
                       else str(bucket_index(prob, PROB_BUCKETS)),
                       log_entry or "", str(LOG_CAP - 1)])
            self.last_error = None
            return False
        except Exception as exc:
            self.last_error = type(exc).__name__
            return True

    @staticmethod
    def _hash(flat) -> dict:
        if not flat:
            return {}
        return {flat[i]: flat[i + 1] for i in range(0, len(flat) - 1, 2)}

    def read(self) -> dict | None:
        p = self.prefix
        try:
            req, lat, lat_sum, lat_count, pred_total, prob = self._pipeline([
                ["HGETALL", p + "req"], ["HGETALL", p + "lat"],
                ["HGETALL", p + "lat_sum"], ["HGETALL", p + "lat_count"],
                ["GET", p + "pred_total"], ["HGETALL", p + "prob"],
            ])
            self.last_error = None
        except Exception as exc:
            self.last_error = type(exc).__name__
            return None
        return {
            "req": {k: int(v) for k, v in self._hash(req).items()},
            "lat": {k: int(v) for k, v in self._hash(lat).items()},
            "lat_sum": {k: float(v) for k, v in self._hash(lat_sum).items()},
            "lat_count": {k: int(v)
                          for k, v in self._hash(lat_count).items()},
            "pred_total": int(pred_total or 0),
            "prob": {k: int(v) for k, v in self._hash(prob).items()},
        }


def store_from_env(rate_limit: int | None = None):
    if rate_limit is None:
        rate_limit = int(os.environ.get("RATE_LIMIT_PER_MIN", "60"))
    url = (os.environ.get("UPSTASH_REDIS_REST_URL")
           or os.environ.get("KV_REST_API_URL"))
    token = (os.environ.get("UPSTASH_REDIS_REST_TOKEN")
             or os.environ.get("KV_REST_API_TOKEN"))
    if url and token:
        return RedisStore(url, token, rate_limit=rate_limit,
                          prefix=os.environ.get("METRICS_PREFIX",
                                                "cricnepal:"))
    return MemoryStore(rate_limit=rate_limit)


def render_prometheus(agg: dict, model_version: str) -> str:
    lines = [
        "# HELP http_requests_total Requests by method, route, status.",
        "# TYPE http_requests_total counter",
    ]
    for key in sorted(agg["req"]):
        method, route, status = key.split("|")
        lines.append(f'http_requests_total{{method="{method}",'
                     f'route="{route}",status="{status}"}} {agg["req"][key]}')
    lines += [
        "# HELP http_request_duration_seconds Request latency.",
        "# TYPE http_request_duration_seconds histogram",
    ]
    routes = sorted({k.rsplit("|", 1)[0] for k in agg["lat"]})
    for route in routes:
        cumulative = 0
        for i, bound in enumerate(LATENCY_BUCKETS):
            cumulative += agg["lat"].get(f"{route}|{i}", 0)
            lines.append(
                f'http_request_duration_seconds_bucket{{route="{route}",'
                f'le="{bound}"}} {cumulative}')
        cumulative += agg["lat"].get(f"{route}|{len(LATENCY_BUCKETS)}", 0)
        lines.append(
            f'http_request_duration_seconds_bucket{{route="{route}",'
            f'le="+Inf"}} {cumulative}')
        lines.append(
            f'http_request_duration_seconds_sum{{route="{route}"}} '
            f'{agg["lat_sum"].get(route, 0.0)}')
        lines.append(
            f'http_request_duration_seconds_count{{route="{route}"}} '
            f'{agg["lat_count"].get(route, 0)}')
    lines += [
        "# HELP predictions_total Predictions served.",
        "# TYPE predictions_total counter",
        f"predictions_total {agg['pred_total']}",
        "# HELP prediction_probability Predicted P(team_a win).",
        "# TYPE prediction_probability histogram",
    ]
    cumulative = 0
    for i, bound in enumerate(PROB_BUCKETS):
        cumulative += agg["prob"].get(str(i), 0)
        lines.append(f'prediction_probability_bucket{{le="{bound}"}} '
                     f"{cumulative}")
    cumulative += agg["prob"].get(str(len(PROB_BUCKETS)), 0)
    lines.append(f'prediction_probability_bucket{{le="+Inf"}} {cumulative}')
    lines.append(f"prediction_probability_count {agg['pred_total']}")
    lines += [
        "# HELP model_info Serving model version.",
        "# TYPE model_info gauge",
        f'model_info{{version="{model_version}"}} 1',
    ]
    return "\n".join(lines) + "\n"
