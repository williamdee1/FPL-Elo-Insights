"""Player expected points: one small model per scoring rule, added up.

For each fixture in the gameweek:
  appearance   P(appear) + P(60+)
  goals        E[minutes]/90 x goal rate x goal points
  assists      E[minutes]/90 x assist rate x 3
  clean sheet  P(60+) x P(CS) x CS points
  conceded     GK/DEF: -P(60+) x E[floor(G_against / 2)], G_against ~ Poisson
  saves        GK: E[minutes]/90 x rate of completed sets of three saves
  def. contrib P(60+) x P(threshold reached | 60+) x 2
  bonus/cards  E[minutes]/90 x rates

P(appear) and P(60+) are classifiers on minutes, starts, availability, price and
ownership. Every rate is a Poisson model of events per minute actually played,
given the player's own faded history, price, position and the match forecast, so
a newcomer is judged by price and role rather than by one average for the
position. Goal and assist rates mix expected goals/assists (less noisy, scaled
to the points they turn into) with actual ones. Each part is calibrated on its
own, so the parts add up to the projection and can be shown to users.
"""

from __future__ import annotations

import warnings

import numpy as np
import polars as pl

from .features import MINUTE_FEATURES, RATE_FEATURES, SAVE_FEATURES, with_days_back

GOAL_PTS = {"GK": 10.0, "DEF": 6.0, "MID": 5.0, "FWD": 4.0}
CS_PTS = {"GK": 4.0, "DEF": 4.0, "MID": 1.0, "FWD": 0.0}
ACTUAL_WEIGHT = 0.3       # share of the goal/assist rate learned from actual goals/assists
CONVERSION_PRIOR = 60.0   # expected goals/assists of league-wide evidence behind each position's conversion
MINUTES_TREES = dict(n_estimators=200, num_leaves=31, min_child_samples=100)


def _lgb(objective: str, **kw):
    import lightgbm as lgb
    common = dict(objective=objective, n_estimators=250, learning_rate=0.04, num_leaves=15, min_child_samples=60,
                  subsample=0.8, subsample_freq=1, colsample_bytree=0.6, reg_lambda=2.0, verbose=-1, random_state=0)
    return lgb.LGBMRegressor(**{**common, **kw})


def _X(df: pl.DataFrame, cols: list[str]) -> np.ndarray:
    return df.select([pl.col(c).cast(pl.Float32) for c in cols]).to_numpy()


def _predict(model, df: pl.DataFrame, cols: list[str]) -> np.ndarray:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="X does not have valid feature names")
        return model.predict(_X(df, cols))


def _poisson_floor_half(lam: np.ndarray, kmax: int = 15) -> np.ndarray:
    """E[floor(X/2)] for X ~ Poisson(lam), elementwise."""
    out = np.zeros_like(lam, dtype=float)
    pmf = np.exp(-lam)
    for k in range(1, kmax + 1):
        pmf = pmf * lam / k
        out += (k // 2) * pmf
    return out


def per_fixture(df: pl.DataFrame) -> pl.DataFrame:
    """Match-forecast features for one fixture, and how they compare with the team's usual."""
    n = pl.col("n_fix").fill_null(0).clip(1)
    return df.with_columns(
        (pl.col("fx_lam_npxg") / n).alias("f_npxg"), (pl.col("fx_lam_goals") / n).alias("f_goals"),
        (pl.col("fx_lam_against") / n).alias("f_against"), (pl.col("fx_cs") / n).alias("f_cs"),
    ).with_columns(
        (pl.col("f_npxg") / pl.col("ref_npxg").clip(0.2)).clip(0.3, 3.0).alias("f_att"),
        (pl.col("f_against") / pl.col("ref_against").clip(0.2)).clip(0.3, 3.0).alias("f_dfn"),
    )


def _by_pos(df: pl.DataFrame, table: dict[str, float]) -> np.ndarray:
    return np.array([table[p] for p in df["pos"].to_list()], dtype=float)


def _fit_rate(rows: pl.DataFrame, events: np.ndarray, cols: list[str], **kw):
    """Poisson rate per 90 minutes, weighted by the minutes played."""
    exposure = (rows["minutes"].to_numpy() / 90).clip(0.1)
    model = _lgb("poisson", **{"n_estimators": 200, "num_leaves": 8, "min_child_samples": 100, **kw})
    return model.fit(_X(rows, cols), np.clip(events, 0, None) / exposure, sample_weight=exposure)


def _conversion(rows: pl.DataFrame, actual: str, expected: str) -> dict[str, float]:
    """Actual per expected goal (or assist) by position, shrunk toward the league-wide figure."""
    league = rows[actual].sum() / max(rows[expected].sum(), 1e-9)
    out = {}
    for pos in GOAL_PTS:
        d = rows.filter(pl.col("pos") == pos)
        out[pos] = (d[actual].sum() + CONVERSION_PRIOR * league) / (d[expected].sum() + CONVERSION_PRIOR)
    return out


def minutes_rows(train: pl.DataFrame, horizon: int) -> pl.DataFrame:
    """Each feature row with what the player did `horizon - 1` gameweeks later, in weeks with one fixture."""
    later = train.select("season", "code", (pl.col("gw") - horizon + 1).alias("gw"), "minutes", "n_fix", "fx_day")
    rows = train.drop("minutes", "n_fix", "fx_day").join(later, on=["season", "code", "gw"])
    return with_days_back(rows.filter((pl.col("n_fix") == 1) & pl.col("minutes").is_not_null()))


class PlayerModel:
    """Minutes are learned separately for each number of weeks ahead: how long injuries last and how
    quickly a place in the team changes hands. The scoring rates are shared."""

    def fit(self, train: pl.DataFrame, horizons: tuple[int, ...] = (1,)) -> "PlayerModel":
        tr = per_fixture(train.filter((pl.col("n_fix") >= 1) & pl.col("fx_lam_npxg").is_not_null()
                                      & pl.col("points").is_not_null()))
        single, played = tr.filter(pl.col("n_fix") == 1), tr.filter(pl.col("minutes") > 0)
        y = lambda d, c: d[c].fill_null(0).to_numpy()
        self.minutes = {}
        for h in horizons:
            d = minutes_rows(tr, h)
            self.minutes[h] = [_lgb("binary", **MINUTES_TREES).fit(
                _X(d, MINUTE_FEATURES), (d["minutes"] >= least).cast(pl.Int8).to_numpy()) for least in (1, 60)]
        one = single.filter(pl.col("minutes") > 0)
        mean = lambda d, default: float(d["minutes"].mean() or default)
        self.long = {p: mean(one.filter((pl.col("pos") == p) & (pl.col("minutes") >= 60)), 86.0) for p in GOAL_PTS}
        self.short = {p: mean(one.filter((pl.col("pos") == p) & (pl.col("minutes") < 60)), 25.0) for p in GOAL_PTS}
        self.rates = {c: _fit_rate(played, y(played, c), RATE_FEATURES) for c in ("xg", "xa", "bonus", "yellow")}
        self.rates |= {c: _fit_rate(played, y(played, c), RATE_FEATURES, n_estimators=120) for c in ("goals", "assists")}
        self.k_goals, self.k_assists = _conversion(played, "goals", "xg"), _conversion(played, "assists", "xa")
        gk = played.filter(pl.col("pos") == "GK")
        self.saves = _fit_rate(gk, np.floor(y(gk, "saves") / 3), SAVE_FEATURES,
                               n_estimators=100, num_leaves=5, min_child_samples=60)
        full = single.filter((pl.col("minutes") >= 60) & (pl.col("pos") != "GK") & pl.col("dc_hit").is_not_null())
        self.dc = _lgb("binary", n_estimators=200, num_leaves=8, min_child_samples=100).fit(
            _X(full, RATE_FEATURES), full["dc_hit"].cast(pl.Int8).to_numpy())
        return self

    def components(self, df: pl.DataFrame, horizon: int = 1) -> pl.DataFrame:
        """Chance of appearing and of 60+ minutes, and expected points by scoring rule over the gameweek."""
        df = per_fixture(df)
        n = df["n_fix"].fill_null(0).to_numpy().astype(float)
        appear, full = self.minutes[horizon]
        p_app = _predict(appear, df, MINUTE_FEATURES)
        p60 = np.minimum(_predict(full, df, MINUTE_FEATURES), p_app)
        mins = (p60 * _by_pos(df, self.long) + (p_app - p60) * _by_pos(df, self.short)) / 90
        rate = {c: _predict(m, df, RATE_FEATURES) for c, m in self.rates.items()}
        mix = lambda expected, actual, k: (1 - ACTUAL_WEIGHT) * rate[expected] * _by_pos(df, k) + ACTUAL_WEIGHT * rate[actual]
        pos = np.array(df["pos"].to_list())
        gk, back = pos == "GK", np.isin(pos, ["GK", "DEF"])
        comp = {
            "c_app": p_app + p60,
            "c_goals": mins * mix("xg", "goals", self.k_goals) * _by_pos(df, GOAL_PTS),
            "c_assists": mins * mix("xa", "assists", self.k_assists) * 3.0,
            "c_cs": p60 * df["f_cs"].fill_null(0).to_numpy() * _by_pos(df, CS_PTS),
            "c_gc": -np.where(back, p60 * _poisson_floor_half(df["f_against"].fill_null(0).to_numpy()), 0.0),
            "c_saves": np.where(gk, mins * _predict(self.saves, df, SAVE_FEATURES), 0.0),
            "c_dc": np.where(gk, 0.0, p60 * _predict(self.dc, df, RATE_FEATURES) * 2.0),
            "c_bonus": mins * rate["bonus"],
            "c_cards": -mins * rate["yellow"],
        }
        return df.select("code").with_columns(
            pl.Series("p_app", p_app), pl.Series("p60", p60),
            *[pl.Series(k, np.where(n > 0, v * n, 0.0)) for k, v in comp.items()],
            pl.Series("xp", np.where(n > 0, sum(comp.values()) * n, 0.0)),
        )


def for_gameweek(rows: pl.DataFrame, target_fixtures: pl.DataFrame, season: str, gw: int) -> pl.DataFrame:
    """Feature rows for the next gameweek with the fixtures of a later one."""
    fx_cols = [c for c in rows.columns if c.startswith(("fx_", "ref_")) or c == "n_fix"]
    return with_days_back(
        rows.drop(fx_cols).join(target_fixtures.filter((pl.col("season") == season) & (pl.col("gw") == gw))
                                    .drop("season", "gw"), on="team", how="left")
            .with_columns(pl.col("n_fix").fill_null(0), pl.lit(gw).cast(pl.Int64).alias("gw")))


def backtest(players: pl.DataFrame, fixtures: pl.DataFrame, match_oof: pl.DataFrame, targets: list[tuple[str, int]],
             horizon: int = 1, target_fixtures: pl.DataFrame | None = None) -> pl.DataFrame:
    """Out-of-fold predictions, mirroring production at `horizon`.

    Features are computed once: every feature is shifted, so a row's features
    only use earlier rows (see test_fplmodel_player). For horizon h the
    prediction for gw t reuses the feature row of gw t-h+1 (data through t-h),
    swaps in fixture features for gw t from `target_fixtures` (match forecasts
    made at cutoff t-h) and uses the minutes models trained for that distance.
    """
    from .features import fixture_features, player_features
    feats = player_features(players, fixture_features(match_oof, fixtures))
    tfx = fixture_features(target_fixtures if target_fixtures is not None else match_oof, fixtures)
    out = []
    for season, gw in targets:
        src = gw - horizon + 1
        if src < 1:
            continue
        train = feats.filter((pl.col("season") < season) | ((pl.col("season") == season) & (pl.col("gw") < src)))
        rows = feats.filter((pl.col("season") == season) & (pl.col("gw") == src))
        if rows.height == 0:
            continue
        if horizon > 1:
            rows = for_gameweek(rows, tfx, season, gw)
        pred = PlayerModel().fit(train, (horizon,)).components(rows, horizon)
        actual = players.filter((pl.col("season") == season) & (pl.col("gw") == gw)).select(
            "code", "pos", "points", "minutes", "fpl_ep")
        out.append(pred.with_columns(pl.lit(season).alias("season"), pl.lit(gw).alias("gw"), pl.lit(horizon).alias("horizon"))
                   .join(actual, on="code"))
    return pl.concat(out)
