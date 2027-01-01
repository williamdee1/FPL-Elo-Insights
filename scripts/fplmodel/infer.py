"""Production inference: live FPL state + trained models -> app prediction files.

The live FPL API is authoritative for the player list (ids, stable codes,
positions, teams, prices, status/news) and for unplayed fixtures (rescheduled
and double gameweeks). The engine dataset supplies history up to the last
completed gameweek. Output satisfies SquadAI-native/utils/predictionReadiness.ts:
every live player, stable codes, the horizon starting at the next deadline.
"""

from __future__ import annotations

from datetime import datetime, timezone

import polars as pl
import requests

from . import data, match_model as mm
from .backtest import _mask_results
from .features import fixture_features, player_features, with_availability
from .player_model import PlayerModel, for_gameweek

FPL_API = "https://fantasy.premierleague.com/api"
HORIZON = 6
SCHEMA_VERSION = 1
MODEL_VERSION = "xp-components-v2+" + mm.MODEL_VERSION
APP_POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
ENGINE_POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}


def fetch_live() -> tuple[dict, list[dict]]:
    boot = requests.get(f"{FPL_API}/bootstrap-static/", timeout=30)
    boot.raise_for_status()
    fixtures = requests.get(f"{FPL_API}/fixtures/", timeout=30)
    fixtures.raise_for_status()
    return boot.json(), fixtures.json()


def season_label(boot: dict) -> tuple[str, str]:
    """('2026-2027', '2026-27') from the GW1 deadline year."""
    year = int(next(e for e in boot["events"] if e["id"] == 1)["deadline_time"][:4])
    return f"{year}-{year + 1}", f"{year}-{str(year + 1)[-2:]}"


def upcoming_gw(boot: dict, now: datetime | None = None) -> int | None:
    now = now or datetime.now(timezone.utc)
    future = [e for e in boot["events"]
              if datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00")) > now]
    return min((e["id"] for e in future), default=None)


def live_fixtures(boot: dict, api_fixtures: list[dict], season: str, history: pl.DataFrame) -> pl.DataFrame:
    """Engine fixtures with this season's unplayed rows replaced by the FPL API schedule."""
    code_of = {t["id"]: t["code"] for t in boot["teams"]}
    unplayed = [{"season": season, "gw": f["event"], "match_id": f"fpl-{f['id']}",
                 "kickoff": (f["kickoff_time"] or "").replace("Z", ""), "home": code_of[f["team_h"]],
                 "away": code_of[f["team_a"]], "finished": False}
                for f in api_fixtures if f["event"] is not None and not f["finished"] and not f["finished_provisional"]]
    kept = history.filter((pl.col("season") != season) | pl.col("finished"))
    if not unplayed:
        return kept
    return pl.concat([kept, pl.DataFrame(unplayed)], how="diagonal_relaxed")


def _match_oof(fixtures: pl.DataFrame) -> pl.DataFrame:
    """Pre-match forecasts for every played gameweek (fixture features for training rows)."""
    tm_all = mm.team_matches(fixtures)
    out = []
    keys = (mm._played(tm_all).select("season", "gw").unique().sort("season", "gw").iter_rows())
    for season, gw in keys:
        tm = mm.team_matches(_mask_results(fixtures, season, gw - 1))
        hist = tm.filter((pl.col("season") < season) | ((pl.col("season") == season) & (pl.col("gw") < gw)))
        if mm._played(hist).height < 100:
            continue
        rows = tm.filter((pl.col("season") == season) & (pl.col("gw") == gw))
        played = mm._played(hist)
        ratio = float(played["goals_for"].sum() / played["npxg_for"].sum())
        p = rows.select("season", "gw", "match_id", "team", "opp", "is_home").with_columns(
            pl.Series("pred_strength", mm.StrengthModel().fit(hist).predict(rows)), pl.lit(ratio).alias("goal_ratio"))
        out.append(mm.blend(p, mm.PRODUCTION_WEIGHTS).select(
            "season", "gw", "match_id", "team", "opp", "is_home", "lam_npxg", "lam_goals", "lam_goals_against", "p_cs"))
    return pl.concat(out)


def predict(players: pl.DataFrame, fixtures: pl.DataFrame, boot: dict, api_fixtures: list[dict],
            now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    season, season_short = season_label(boot)
    next_gw = upcoming_gw(boot, now)
    if next_gw is None:
        raise RuntimeError("No upcoming gameweek: season finished.")
    players = data.drop_unplayed(players, fixtures)
    cutoff = int(players.filter(pl.col("season") == season)["gw"].max() or 0)
    if cutoff >= next_gw:
        raise RuntimeError(f"Data through GW{cutoff} but next deadline is GW{next_gw}.")
    gws = list(range(next_gw, min(38, next_gw + HORIZON - 1) + 1))

    fx = live_fixtures(boot, api_fixtures, season, fixtures)
    oof = _match_oof(fx)
    history_fx = fixture_features(oof, fx)
    forecast = mm.forecast(fx, season, gws)
    # future fixture features: team reference lambdas roll on from the history
    future_fx = fixture_features(pl.concat([oof, forecast.select(oof.columns)]), fx)
    history = player_features(players, history_fx)
    model = PlayerModel().fit(history, tuple(range(1, len(gws) + 1)))

    code_of_team = {t["id"]: t["code"] for t in boot["teams"]}
    short_of_team = {t["id"]: t["short_name"] for t in boot["teams"]}
    live = pl.DataFrame([{
        "season": season, "gw": next_gw, "element": e["id"], "code": e["code"], "name": e["web_name"],
        "pos": ENGINE_POS[e["element_type"]], "team": code_of_team[e["team"]], "price": e["now_cost"] / 10,
        "pre_status": e["status"], "pre_chance": None if (c := e["chance_of_playing_next_round"]) is None else float(c),
        "pre_selected": float(e["selected_by_percent"]), "pre_tin": float(e["transfers_in_event"]),
        "pre_tout": float(e["transfers_out_event"]), "pre_news": e.get("news") or "",
        "_app_pos": APP_POS[e["element_type"]], "_short": short_of_team[e["team"]],
    } for e in boot["elements"]], infer_schema_length=None, schema_overrides={"pre_chance": pl.Float64})
    frame = pl.concat([players.filter(pl.col("code").is_in(live["code"])),
                       live.select([c for c in players.columns if c in live.columns])], how="diagonal_relaxed")
    feats = player_features(frame, future_fx).filter((pl.col("season") == season) & (pl.col("gw") == next_gw))
    # the snapshot before this deadline is the live one
    snapshot = ["pre_status", "pre_chance", "pre_selected", "pre_tin", "pre_tout", "pre_news"]
    base = with_availability(feats.drop(snapshot).join(live.select("code", *snapshot), on="code"))

    preds = [model.components(for_gameweek(base, future_fx, season, gw), h).with_columns(pl.lit(gw).alias("gw"))
             for h, gw in enumerate(gws, start=1)]
    allp = pl.concat(preds)
    return _export(live, allp, forecast, boot, season_short, cutoff, gws, now)


def _export(live, allp, forecast, boot, season_short, cutoff, gws, now) -> dict:
    by_code = {c: g for c, g in allp.group_by("code")}
    team_short = {t["code"]: t["short_name"] for t in boot["teams"]}
    players_out = []
    for r in live.iter_rows(named=True):
        g = by_code[(r["code"],)].sort("gw")
        gw_preds = {str(gw): round(float(x), 2) for gw, x in zip(g["gw"], g["xp"])}
        first = g.row(0, named=True)
        total = round(sum(gw_preds.values()), 2)
        players_out.append({
            "id": str(r["element"]), "code": int(r["code"]), "name": f"{r['name']} ({r['_short']})",
            "pos": r["_app_pos"], "subpos": r["_app_pos"], "price": float(r["price"]),
            "availGw30": round(float(first["p_app"]), 3),     # legacy key: P(appears) next gameweek
            "p60": round(float(first["p60"]), 3),
            "gwPreds": gw_preds, "totalPred": total, "avgPred": round(total / len(gws), 2),
            "breakdown": {k[2:]: round(float(first[k]), 2) for k in first if k.startswith("c_")},
            "status": r["pre_status"], "news": r["pre_news"],
        })
    players_out.sort(key=lambda p: -p["totalPred"])
    fixtures_out = [{
        "gw": int(f["gw"]), "team": team_short.get(f["team"], str(f["team"])),
        "opp": team_short.get(f["opp"], str(f["opp"])), "home": bool(f["is_home"]),
        "xg": round(float(f["lam_goals"]), 2), "xga": round(float(f["lam_goals_against"]), 2),
        "csPct": round(float(f["p_cs"]) * 100, 1),
    } for f in forecast.sort("gw", "team").iter_rows(named=True)]
    meta = {"schemaVersion": SCHEMA_VERSION, "season": season_short, "modelVersion": MODEL_VERSION,
            "generatedAt": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sourceThroughGw": cutoff, "trainedUpTo": f"GW{cutoff}", "predGws": gws}
    return {"predictions": {**meta, "players": players_out},
            "matchForecast": {**meta, "fixtures": fixtures_out}}
