import math
import sys
import unittest
from datetime import date
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fplmodel import data  # noqa: E402
from fplmodel import features as fe  # noqa: E402
from fplmodel import player_model as pm  # noqa: E402


def _players(n_players=40, n_gws=10, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    positions = ["GK", "DEF", "MID", "FWD"]
    for code in range(1, n_players + 1):
        pos = positions[code % 4]
        for gw in range(1, n_gws + 1):
            mins = float(rng.choice([0, 30, 90], p=[0.2, 0.2, 0.6]))
            rows.append({"season": "2025-2026", "gw": gw, "element": code, "code": code, "name": f"p{code}",
                         "pos": pos, "team": code % 4 + 1, "minutes": mins, "starts": float(mins == 90),
                         "points": float(rng.poisson(2 + mins / 45)), "xg": rng.random() * mins / 90,
                         "xa": rng.random() * mins / 180, "goals": float(rng.poisson(mins / 300)), "assists": float(rng.poisson(mins / 300)), "saves": 3.0,
                         "bonus": float(rng.poisson(mins / 400)), "bps": 10.0, "yellow": float(rng.poisson(mins / 400)), "dc": float(rng.integers(0, 15)),
                         "xgc": 1.0, "price": 5.0, "snap_status": "a" if gw % 3 else "i",
                         "snap_chance_next": None if gw % 3 else 25.0, "snap_selected": 5.0,
                         "snap_transfers_in": 100.0 + code, "snap_transfers_out": 50.0 + gw,
                         "snap_news": None if gw % 3 else "Knee injury - Expected back 20 Sep"})
    df = pl.DataFrame(rows)
    return df.with_columns(*[pl.lit(None, t).alias(c) for c, t in data.PLAYER_GW_SCHEMA.items()
                             if c not in df.columns]).select(list(data.PLAYER_GW_SCHEMA))


def _match_preds(n_gws=10):
    return pl.DataFrame([{"season": "2025-2026", "gw": gw, "team": t, "lam_npxg": 1.0 + t / 10,
                          "lam_goals": 1.1, "lam_goals_against": 1.2, "p_cs": 0.3, "is_home": float(t % 2)}
                         for gw in range(1, n_gws + 1) for t in range(1, 5)])


class FeatureLeakageTests(unittest.TestCase):
    def test_features_ignore_current_and_future_outcomes(self):
        players, fx = _players(), fe.fixture_features(_match_preds())
        t = 7
        hidden = players.with_columns(*[
            pl.when(pl.col("gw") >= t).then(None).otherwise(pl.col(c)).alias(c)
            for c in ["points", "minutes", "starts", "xg", "xa", "saves", "bonus", "bps", "dc", "yellow", "xgc"]])
        # the snapshot after gw t is also future information
        hidden = hidden.with_columns(*[pl.when(pl.col("gw") >= t).then(None).otherwise(pl.col(c)).alias(c)
                                       for c in ["snap_status", "snap_chance_next", "snap_selected",
                                                 "snap_transfers_in", "snap_transfers_out", "snap_news"]])
        cols = sorted((set(fe.MINUTE_FEATURES) | set(fe.RATE_FEATURES) | set(fe.SAVE_FEATURES)) - {"f_npxg", "f_goals", "f_against", "f_cs", "f_att", "f_dfn"})
        full = fe.player_features(players, fx).filter(pl.col("gw") == t).sort("code").select(cols)
        blind = fe.player_features(hidden, fx).filter(pl.col("gw") == t).sort("code").select(cols)
        self.assertTrue(full.equals(blind))

    def test_snapshot_comes_from_previous_gameweek_only(self):
        f = fe.player_features(_players(), fe.fixture_features(_match_preds()))
        row = f.filter((pl.col("code") == 1) & (pl.col("gw") == 4)).row(0, named=True)
        self.assertEqual(row["pre_status"], "i")      # snapshot after gw 3
        self.assertEqual(row["chance"], 25.0)
        first = f.filter((pl.col("code") == 1) & (pl.col("gw") == 1)).row(0, named=True)
        self.assertIsNone(first["pre_status"])

    def test_gameweek_without_a_fixture_is_not_zero_minutes(self):
        players = _players().filter(pl.col("code") == 1).with_columns(
            pl.when(pl.col("gw") == 6).then(0.0).otherwise(90.0).alias("minutes"),
            pl.when(pl.col("gw") == 6).then(0.0).otherwise(1.0).alias("starts"))
        team = players["team"][0]
        blank = _match_preds().filter(~((pl.col("gw") == 6) & (pl.col("team") == team)))
        at = lambda preds: fe.player_features(players, fe.fixture_features(preds)).filter(pl.col("gw") == 7).row(0, named=True)
        rested, dropped = at(blank), at(_match_preds())
        for c in ("mins_l1", "mins_l3", "min_ew3"):
            self.assertAlmostEqual(rested[c], 90.0)
            self.assertLess(dropped[c], 90.0)
        self.assertEqual(rested["st_1"], 1.0)

    def test_return_dates_are_read_in_the_right_year(self):
        d = pl.DataFrame({"season": "2026-2027", "pre_news": [
            "Knee injury - Expected back 2 Jan", "Suspended until 05 Dec", "Hip injury - Unknown return date", None,
            "Knock - 75% chance of playing", "Injury - Expected back 31 Feb"]})
        days = d.select(fe.return_day("pre_news")).to_series().to_list()
        epoch = lambda y, m, dd: (date(y, m, dd) - date(1970, 1, 1)).days
        self.assertEqual(days, [epoch(2027, 1, 2), epoch(2026, 12, 5), None, None, None, None])

    def test_days_back_follows_the_target_gameweek(self):
        rows = pl.DataFrame({"fx_day": [100.0, 110.0, 300.0], "return_day": [105.0, 105.0, None]})
        self.assertEqual(fe.with_days_back(rows)["days_back"].to_list(), [-5.0, 5.0, None])

    def test_net_transfers_do_not_depend_on_how_complete_the_count_is(self):
        cols = ["pre_tin", "pre_tout"]
        f = fe.player_features(_players(), fe.fixture_features(_match_preds())).filter(pl.col("gw") == 5)
        early = fe.with_availability(f.with_columns(pl.col(cols) * 0.1))
        self.assertTrue(np.allclose(early["net_transfers"].to_numpy(), f["net_transfers"].to_numpy()))

    def test_no_news_means_the_same_in_the_files_and_the_live_api(self):
        f = fe.player_features(_players(), fe.fixture_features(_match_preds())).filter(pl.col("gw") == 5)
        files = fe.with_days_back(fe.with_availability(f.with_columns(pl.lit(None, pl.Utf8).alias("pre_news"))))
        live = fe.with_days_back(fe.with_availability(f.with_columns(pl.lit("").alias("pre_news"))))
        self.assertTrue(files.select(fe.MINUTE_FEATURES).equals(live.select(fe.MINUTE_FEATURES)))

    def test_rivals_counts_team_mates_not_the_player(self):
        f = fe.player_features(_players(), fe.fixture_features(_match_preds())).filter(pl.col("gw") == 5)
        team = f.filter((pl.col("team") == 1) & (pl.col("pos") == f.filter(pl.col("team") == 1)["pos"][0]))
        total = team["st_ew6"].sum()
        self.assertTrue(np.allclose((team["rivals_fit"] + team["st_ew6"]).to_numpy(), total))


class DataTests(unittest.TestCase):
    def test_recoveries_do_not_count_for_defenders(self):
        d = pl.DataFrame({"pos": ["DEF", "MID", "FWD"], "t": [3.0] * 3, "c": [6.0] * 3, "r": [5.0] * 3})
        got = d.select(data._defensive_contribution(pl.col("t"), pl.col("c"), pl.col("r")))
        self.assertEqual(got.to_series().to_list(), [9.0, 14.0, 14.0])

    def test_players_still_to_play_are_left_out_of_the_latest_gameweek(self):
        players = _players(n_players=8, n_gws=5)
        fixtures = pl.DataFrame({"season": "2025-2026", "gw": [4, 4, 5, 5], "home": [1, 3, 1, 3], "away": [2, 4, 2, 4],
                                 "finished": [True, False, True, False]})
        left = data.drop_unplayed(players, fixtures)
        self.assertEqual(set(left.filter(pl.col("gw") == 5)["team"]), {1, 2})
        self.assertEqual(left.filter(pl.col("gw") < 5).height, players.filter(pl.col("gw") < 5).height)


class PlayerModelTests(unittest.TestCase):
    def test_blank_gameweek_predicts_zero_and_components_sum(self):
        players = _players(n_gws=8)
        feats = fe.player_features(players, fe.fixture_features(_match_preds(8)))
        model = pm.PlayerModel().fit(feats.filter(pl.col("gw") < 8))
        rows = feats.filter(pl.col("gw") == 8).with_columns(
            pl.when(pl.col("code") == 1).then(0).otherwise(pl.col("n_fix")).alias("n_fix"))
        out = model.components(rows)
        blank = out.filter(pl.col("code") == 1).row(0, named=True)
        self.assertEqual(blank["xp"], 0.0)
        comps = [c for c in out.columns if c.startswith("c_")]
        total = out.select(pl.sum_horizontal(comps)).to_series()
        self.assertTrue(np.allclose(total.to_numpy(), out["xp"].to_numpy()))
        self.assertTrue(((out["p60"] <= out["p_app"] + 1e-12)).all())

    def test_minutes_rows_pair_features_with_a_later_gameweek(self):
        feats = fe.player_features(_players(n_gws=8), fe.fixture_features(_match_preds(8)))
        rows = pm.minutes_rows(feats, 3).filter(pl.col("code") == 2).sort("gw")
        played = feats.filter(pl.col("code") == 2).sort("gw")
        self.assertEqual(rows["gw"].to_list(), [1, 2, 3, 4, 5, 6])
        self.assertEqual(rows["minutes"].to_list(), played["minutes"].to_list()[2:])
        self.assertEqual(rows["mins_l6"].to_list(), played["mins_l6"].to_list()[:6])

    def test_each_horizon_has_its_own_minutes_model(self):
        feats = fe.player_features(_players(n_gws=8), fe.fixture_features(_match_preds(8)))
        model = pm.PlayerModel().fit(feats.filter(pl.col("gw") < 8), (1, 2))
        rows = pm.for_gameweek(feats.filter(pl.col("gw") == 7), fe.fixture_features(_match_preds(8)), "2025-2026", 8)
        self.assertEqual(rows["gw"].unique().to_list(), [8])
        self.assertEqual(sorted(model.minutes), [1, 2])
        self.assertEqual(model.components(rows, 2).height, 40)
        with self.assertRaises(KeyError):
            model.components(rows, 3)

    def test_poisson_floor_half(self):
        lam = np.array([0.0, 1.0, 3.0])
        expected = [sum((k // 2) * np.exp(-l) * l ** k / math.factorial(k) for k in range(40)) for l in lam]
        self.assertTrue(np.allclose(pm._poisson_floor_half(lam, 39), expected))


if __name__ == "__main__":
    unittest.main()
