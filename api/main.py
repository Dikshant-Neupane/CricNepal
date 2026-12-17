"""CricNepal prediction API: champion blend served from a snapshot.

p = temperature-calibrated 0.5 * p_elo + 0.5 * p_xi, clipped to
[0.05, 0.95] -- the same math as src/prediction/model.py, reimplemented
in stdlib over api/snapshot.json (exported by
scripts/export_api_snapshot.py) so the deploy bundle stays tiny.
Predictions here are demo/unlocked: they are never written to the
frozen prediction log, and the honest evaluation (no demonstrated
improvement over Elo) is served at /model, not hidden.
"""
from __future__ import annotations

import json
import math
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

try:  # package import locally, flat import inside Vercel's api/ dir
    from api.metrics import hash_ip, render_prometheus, store_from_env
except ImportError:  # pragma: no cover
    from metrics import hash_ip, render_prometheus, store_from_env

SNAPSHOT = json.loads((Path(__file__).parent / "snapshot.json").read_text())
TEAMS: dict[str, float] = SNAPSHOT["teams"]
PLAYERS: dict[str, dict] = SNAPSHOT["players"]
EXPECTED_XI: dict[str, list[str]] = SNAPSHOT["expected_xi"]
BLEND = SNAPSHOT["blend"]
STARTED = time.time()

app = FastAPI(title="CricNepal prediction API",
              version=SNAPSHOT["model_version"])
store = store_from_env()


def sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-z))


def xi_strength(player_keys: list[str]) -> tuple[float, float]:
    bat = sum(PLAYERS[k]["bat_index"] for k in player_keys) / len(player_keys)
    bowl = sum(PLAYERS[k]["bowl_index"] for k in player_keys) / len(player_keys)
    return bat, bowl


def predict(team_a: str, team_b: str,
            xi_a: list[str], xi_b: list[str]) -> dict:
    p_elo = 1.0 / (1.0 + 10.0 ** ((TEAMS[team_b] - TEAMS[team_a]) / 400.0))
    bat_a, bowl_a = xi_strength(xi_a)
    bat_b, bowl_b = xi_strength(xi_b)
    p_xi = sigmoid(BLEND["k_xi"] * ((bat_a - bat_b) + (bowl_a - bowl_b)))
    p_raw = BLEND["w_elo"] * p_elo + (1 - BLEND["w_elo"]) * p_xi
    lo, hi = BLEND["clip"]
    p_cal = sigmoid(math.log(p_raw / (1 - p_raw)) / BLEND["temperature_T"])
    return {"p_team_a_win": round(min(max(p_cal, lo), hi), 4),
            "p_elo": round(p_elo, 4), "p_xi": round(p_xi, 4)}


class PredictRequest(BaseModel):
    team_a: str = Field(min_length=1, max_length=80)
    team_b: str = Field(min_length=1, max_length=80)
    xi_a: list[str] | None = Field(default=None, max_length=11)
    xi_b: list[str] | None = Field(default=None, max_length=11)


def validate_xi(xi: list[str] | None, team: str, field: str) -> list[str]:
    if xi is None:
        return EXPECTED_XI[team]
    if len(xi) != 11:
        raise HTTPException(422, f"{field} must contain exactly 11 players")
    if len(set(xi)) != 11:
        raise HTTPException(422, f"{field} contains duplicate players")
    unknown = [k for k in xi if k not in PLAYERS]
    if unknown:
        raise HTTPException(422, f"{field} unknown player keys: {unknown}")
    return xi


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    started = time.perf_counter()
    degraded = False
    if request.method == "POST" and request.url.path == "/predict":
        forwarded = request.headers.get("x-forwarded-for", "")
        ip = forwarded.split(",")[0].strip() or (
            request.client.host if request.client else "unknown")
        allowed, degraded = store.check_rate(hash_ip(ip))
        request.state.rate_limited = not allowed
    response = await call_next(request)
    latency = time.perf_counter() - started
    if request.url.path != "/metrics":  # scrapes do not count themselves
        route = request.scope.get("route")
        template = route.path if route is not None else "unmatched"
        prob = getattr(request.state, "prediction", None)
        log_entry = getattr(request.state, "log_entry", None)
        degraded = store.record(request.method, template,
                                response.status_code, latency,
                                prob=prob, log_entry=log_entry) or degraded
    response.headers["X-Metrics"] = (
        "degraded" if degraded
        else "ok" if store.persistent else "memory-dev")
    response.headers["X-Response-Time-Ms"] = f"{latency * 1000:.1f}"
    return response


@app.get("/")
def root():
    return {"service": "cricnepal-api",
            "model_version": SNAPSHOT["model_version"],
            "endpoints": ["/health", "/model", "/metrics",
                          "POST /predict"],
            "teams": sorted(TEAMS)}


@app.get("/health")
def health():
    degraded = getattr(store, "last_error", None) is not None
    return {"status": "ok", "model_version": SNAPSHOT["model_version"],
            "data_as_of": SNAPSHOT["data_as_of"],
            "metrics_store": "degraded" if degraded else store.kind,
            "metrics_persistent": store.persistent,
            "uptime_s": round(time.time() - STARTED, 1)}


@app.get("/model")
def model_card():
    return {
        "model_version": SNAPSHOT["model_version"],
        "description": ("Pre-match win probability: temperature-calibrated "
                        "blend p = 0.5*p_elo + 0.5*p_xi, p_xi from XI "
                        "strength differences over Bayesian-shrunk player "
                        "priors, clipped to [0.05, 0.95]."),
        "blend": BLEND,
        "data_as_of": SNAPSHOT["data_as_of"],
        "ratings_basis": SNAPSHOT["ratings_basis"],
        "team_elo": TEAMS,
        "evaluation": SNAPSHOT["evaluation"],
        "honesty_note": ("API predictions are demo/unlocked and are never "
                         "written to the frozen prediction log. Drift "
                         "detection needs labelled outcomes; at this "
                         "traffic the prediction histogram at /metrics "
                         "plus input validation is the honest scope."),
    }


@app.post("/predict")
def predict_endpoint(body: PredictRequest, request: Request):
    for field, team in (("team_a", body.team_a), ("team_b", body.team_b)):
        if team not in TEAMS:
            raise HTTPException(
                422, f"{field} unknown team {team!r}; "
                     f"known teams: {sorted(TEAMS)}")
    if body.team_a == body.team_b:
        raise HTTPException(422, "team_a and team_b must differ")
    xi_a = validate_xi(body.xi_a, body.team_a, "xi_a")
    xi_b = validate_xi(body.xi_b, body.team_b, "xi_b")
    if getattr(request.state, "rate_limited", False):
        return JSONResponse(
            {"detail": "rate limit exceeded, retry in a minute"},
            status_code=429, headers={"Retry-After": "60"})
    result = predict(body.team_a, body.team_b, xi_a, xi_b)
    request_id = uuid.uuid4().hex[:12]
    request.state.prediction = result["p_team_a_win"]
    request.state.log_entry = json.dumps({
        "ts": int(time.time()), "request_id": request_id,
        "team_a": body.team_a, "team_b": body.team_b,
        "p_team_a_win": result["p_team_a_win"],
        "model_version": SNAPSHOT["model_version"], "locked": False,
    })
    return {**result, "team_a": body.team_a, "team_b": body.team_b,
            "model_version": SNAPSHOT["model_version"],
            "data_as_of": SNAPSHOT["data_as_of"],
            "request_id": request_id, "locked": False}


@app.get("/metrics")
def metrics():
    agg = store.read()
    if agg is None:
        return PlainTextResponse(
            "# metrics store degraded\n", status_code=503,
            headers={"X-Metrics": "degraded"})
    return PlainTextResponse(
        render_prometheus(agg, SNAPSHOT["model_version"]),
        media_type="text/plain; version=0.0.4")
