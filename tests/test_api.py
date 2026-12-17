"""Prediction API tests: unseen-input style, no prepared answers.

Random team pairs and random valid XIs check invariants (symmetry,
clip bounds) rather than golden probabilities, so the suite stays
meaningful after every snapshot refresh.
"""
import random

import pytest
from fastapi.testclient import TestClient

from api import main
from api.metrics import MemoryStore, RedisStore

TEAMS = sorted(main.TEAMS)
PLAYERS = sorted(main.PLAYERS)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(main, "store", MemoryStore(rate_limit=1000))
    return TestClient(main.app)


def predict(client, a, b, **kw):
    return client.post("/predict", json={"team_a": a, "team_b": b, **kw})


def test_health_and_model_card_honesty(client):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["metrics_persistent"] is False
    card = client.get("/model").json()
    assert card["evaluation"]["label"] == \
        "no demonstrated improvement over Elo"
    assert card["evaluation"]["accuracy"] == pytest.approx(0.469)
    assert "59" not in str(card["evaluation"]["accuracy"])


def test_symmetry_and_bounds_on_random_pairs(client):
    rng = random.Random(20261217)
    for _ in range(60):
        a, b = rng.sample(TEAMS, 2)
        xi_a = rng.sample(PLAYERS, 11)
        xi_b = rng.sample([p for p in PLAYERS if p not in xi_a], 11)
        p_ab = predict(client, a, b, xi_a=xi_a, xi_b=xi_b).json()
        p_ba = predict(client, b, a, xi_a=xi_b, xi_b=xi_a).json()
        assert 0.05 <= p_ab["p_team_a_win"] <= 0.95
        assert p_ab["p_team_a_win"] + p_ba["p_team_a_win"] == \
            pytest.approx(1.0, abs=2e-4)
        assert p_ab["locked"] is False


def test_default_expected_xi_and_stronger_team_favoured(client):
    strongest = max(main.TEAMS, key=main.TEAMS.get)
    weakest = min(main.TEAMS, key=main.TEAMS.get)
    body = predict(client, strongest, weakest).json()
    assert body["p_elo"] > 0.5
    assert body["model_version"] == main.SNAPSHOT["model_version"]


@pytest.mark.parametrize("payload", [
    {"team_a": "Nope XI", "team_b": TEAMS[0]},
    {"team_a": TEAMS[0], "team_b": TEAMS[0]},
    {"team_a": TEAMS[0], "team_b": TEAMS[1], "xi_a": PLAYERS[:10]},
    {"team_a": TEAMS[0], "team_b": TEAMS[1],
     "xi_a": PLAYERS[:10] + [PLAYERS[0]]},
    {"team_a": TEAMS[0], "team_b": TEAMS[1],
     "xi_b": PLAYERS[:10] + ["player_nobody"]},
    {"team_a": TEAMS[0]},
    {"team_a": TEAMS[0], "team_b": TEAMS[1], "xi_a": "not-a-list"},
])
def test_validation_422(client, payload):
    assert client.post("/predict", json=payload).status_code == 422


def test_metrics_increment_once_per_predict(client):
    before = client.get("/metrics").text
    assert "predictions_total 0" in before
    for _ in range(3):
        assert predict(client, TEAMS[0], TEAMS[1]).status_code == 200
    text = client.get("/metrics").text
    assert "predictions_total 3" in text
    assert 'http_requests_total{method="POST",route="/predict",' \
           'status="200"} 3' in text
    assert 'prediction_probability_bucket{le="+Inf"} 3' in text
    assert "model_info" in text


def test_rate_limit_429(monkeypatch):
    monkeypatch.setattr(main, "store", MemoryStore(rate_limit=2))
    client = TestClient(main.app)
    codes = [predict(client, TEAMS[0], TEAMS[1]).status_code
             for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]


class FakeRedis(RedisStore):
    """In-process stand-in capturing commands; simulates persistence
    by keeping aggregates across store instances via a shared dict."""

    shared: dict = {}

    def __init__(self, fail=False):
        super().__init__("https://example.invalid", "token")
        self.fail = fail

    def _cmd(self, args):
        if self.fail:
            raise ConnectionError("down")
        self.shared.setdefault("cmds", []).append(args)
        return 1

    def _pipeline(self, cmds):
        if self.fail:
            raise ConnectionError("down")
        return [["POST|/predict|200", "7"], ["/predict|3", "7"],
                ["/predict", "0.42"], ["/predict", "7"], "7",
                ["5", "7"]]


def test_redis_store_record_is_one_atomic_eval():
    FakeRedis.shared = {}
    store = FakeRedis()
    assert store.record("POST", "/predict", 200, 0.01,
                        prob=0.6, log_entry="{}") is False
    (cmd,) = FakeRedis.shared["cmds"]
    assert cmd[0] == "EVAL" and "LPUSH" in cmd[1] and "HINCRBY" in cmd[1]
    agg = store.read()
    assert agg["pred_total"] == 7 and agg["req"]["POST|/predict|200"] == 7


def test_fail_open_when_redis_down(monkeypatch):
    monkeypatch.setattr(main, "store", FakeRedis(fail=True))
    client = TestClient(main.app)
    resp = predict(client, TEAMS[0], TEAMS[1])
    assert resp.status_code == 200
    assert resp.headers["x-metrics"] == "degraded"
    assert client.get("/health").json()["metrics_store"] == "degraded"
    assert client.get("/metrics").status_code == 503


def test_api_math_matches_production_model_module():
    """Stdlib reimplementation must not drift from src/prediction."""
    from src.prediction import elo, model
    rng = random.Random(7)
    for _ in range(20):
        a, b = rng.sample(TEAMS, 2)
        xi_a, xi_b = rng.sample(PLAYERS, 11), rng.sample(PLAYERS, 11)
        bat_a, bowl_a = main.xi_strength(xi_a)
        bat_b, bowl_b = main.xi_strength(xi_b)
        p_elo = elo.expected(main.TEAMS[a], main.TEAMS[b])
        expected = float(model.apply_temperature(
            model.blend_probability(p_elo, bat_a - bat_b, bowl_a - bowl_b)))
        got = main.predict(a, b, xi_a, xi_b)["p_team_a_win"]
        assert got == pytest.approx(expected, abs=1e-4)
