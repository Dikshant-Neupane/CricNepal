"""Export the versioned JSON snapshot the prediction API serves from.

The API (api/) must stay a tiny stdlib-only bundle, so everything it
needs at inference time is frozen here into api/snapshot.json:
current team Elo (canonical history + provisional results, exactly
the engine's load_context basis), per-player shrunk prior indices,
each team's expected XI, and the champion blend constants. Re-run
after any data refresh that should reach the API; the snapshot is
committed so deploys are reproducible and reviewable.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.prediction import engine, model  # noqa: E402


def build_snapshot(root: Path = ROOT) -> dict:
    ctx = engine.load_context(root)
    status = json.loads(
        (root / "data/predictions/predictions_status.json").read_text())
    players = {}
    for key, row in ctx["priors_by_key"].items():
        players[key] = {
            "name": row["canonical_name"],
            "team": row["team"],
            "bat_index": round(float(row["bat_index"]), 4),
            "bowl_index": round(float(row["bowl_index"]), 4),
        }
    return {
        "model_version": "v1.1",
        "exported_at": date.today().isoformat(),
        "data_as_of": status["data_as_of"],
        "ratings_basis": status["ratings_basis"],
        "blend": {
            "w_elo": model.BLEND_W_ELO,
            "k_xi": model.BLEND_K,
            "temperature_T": model.TEMPERATURE_V1_1,
            "clip": list(model.CLIP),
        },
        "teams": {t: round(float(r), 1)
                  for t, r in sorted(ctx["ratings"].items())},
        "expected_xi": {t: list(xi)
                        for t, xi in sorted(ctx["xi_by_team"].items())},
        "players": players,
        "evaluation": {
            "season": "S2 walk-forward, out-of-sample",
            "n_matches": 32,
            "log_loss": 0.689088,
            "brier": 0.248003,
            "accuracy": 0.469,
            "elo_alone_log_loss": 0.688848,
            "label": "no demonstrated improvement over Elo",
        },
    }


def main() -> None:
    snap = build_snapshot()
    out = ROOT / "api" / "snapshot.json"
    out.write_text(json.dumps(snap, indent=1, sort_keys=False) + "\n")
    print(f"wrote {out} teams={len(snap['teams'])} "
          f"players={len(snap['players'])} data_as_of={snap['data_as_of']}")


if __name__ == "__main__":
    main()
