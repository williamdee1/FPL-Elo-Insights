"""Player features, each computed only from the player's earlier gameweek rows.

`player_features(frame, fixture_feats)` takes canonical player_gw rows (history
plus, optionally, candidate rows whose outcome columns are null) and returns one
feature row per input row. Rolling statistics use `shift(1)` within each player
so a row never sees its own outcome. The pre-deadline snapshot (status, chance
of playing, price) is the previous row's `snap_*` when that row is the
immediately preceding gameweek of the same season.

Two kinds of history are used. Rolling windows count gameweeks; exponentially
weighted ("ew") averages fade old weeks gradually and carry over between
seasons. Gameweeks in which a player's team had no fixture are treated as
missing, not as zero minutes.
"""

from __future__ import annotations

import polars as pl

DC_THRESHOLD = {"GK": 999, "DEF": 10, "MID": 12, "FWD": 12}  # 2025-26 defensive contribution rule
DC_SEASONS_FROM = "2025-2026"  # first season in which the rule paid points
MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
STATUS_CODES = {"a": 0, "d": 1, "i": 2, "s": 3, "u": 4, "n": 5}


def _roll(expr: pl.Expr, n: int, how: str = "mean") -> pl.Expr:
    prior = expr.shift(1)
    return (prior.rolling_mean(n, min_samples=1) if how == "mean" else prior.rolling_sum(n, min_samples=1)).over("code")


def _ew(expr: pl.Expr, half_life: float) -> pl.Expr:
    """Exponentially weighted mean of a player's earlier gameweeks. Missing weeks keep the last value."""
    return expr.shift(1).ewm_mean(half_life=half_life, ignore_nulls=True, min_samples=1).forward_fill().over("code")


def _rate(num: pl.Expr, mins: pl.Expr, half_life: float) -> pl.Expr:
    """Time-decayed rate per 90 minutes (null until there are real minutes behind it)."""
    exposure = _ew(mins, half_life)
    return pl.when(exposure > 3).then(_ew(num, half_life) / exposure * 90).otherwise(None).clip(0, 60)


def return_day(news: str, season: str = "season") -> pl.Expr:
    """Day number (since 1970) of the return date in FPL's news: "Expected back 12 Jan", "Suspended until 2 Jan".

    The notes give no year; a season runs from July to June. Null when there is no date.
    """
    when = r"(?:[Ee]xpected back|until) "
    day = pl.col(news).str.extract(when + r"(\d{1,2}) [A-Z][a-z]{2}", 1)
    month = pl.col(news).str.extract(when + r"\d{1,2} ([A-Z][a-z]{2})", 1).replace_strict(MONTHS, default=None, return_dtype=pl.Int64)
    year = pl.col(season).str.slice(0, 4).cast(pl.Int64) + (month < 7).cast(pl.Int64)
    return pl.format("{}-{}-{}", year, month, day).str.to_date("%Y-%m-%d", strict=False).dt.epoch("d").cast(pl.Float64)


def kickoff_days(fixtures: pl.DataFrame) -> pl.DataFrame:
    """(season, gw, team) -> day number of the team's first kickoff that gameweek."""
    day = pl.col("kickoff").str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False).dt.epoch("d").cast(pl.Float64)
    return (pl.concat([fixtures.select("season", "gw", pl.col(side).alias("team"), day.alias("fx_day")) for side in ("home", "away")])
              .group_by("season", "gw", "team").agg(pl.col("fx_day").min()))


def fixture_features(match_preds: pl.DataFrame, fixtures: pl.DataFrame | None = None) -> pl.DataFrame:
    """(season, gw, team) -> fixture count and summed/averaged match-model outputs.

    `ref_*` is the team's rolling mean of its own pre-match forecasts (last 10
    fixtures). Player rates already reflect their team's usual strength, so the
    component model scales them by lambda / ref rather than by raw lambda.
    """
    refs = match_preds.sort("team", "season", "gw").with_columns(
        pl.col("lam_npxg").rolling_mean(10, min_samples=1).over("team").alias("ref_npxg"),
        pl.col("lam_goals_against").rolling_mean(10, min_samples=1).over("team").alias("ref_against"),
    )
    out = refs.group_by("season", "gw", "team").agg(
        pl.len().alias("n_fix"),
        pl.col("lam_npxg").sum().alias("fx_lam_npxg"),
        pl.col("lam_goals").sum().alias("fx_lam_goals"),
        pl.col("lam_goals_against").sum().alias("fx_lam_against"),
        pl.col("p_cs").sum().alias("fx_cs"),
        pl.col("is_home").mean().alias("fx_home"),
        pl.col("ref_npxg").last(), pl.col("ref_against").last(),
    )
    if fixtures is None:
        return out.with_columns(pl.lit(None, pl.Float64).alias("fx_day"))
    return out.join(kickoff_days(fixtures), on=["season", "gw", "team"], how="left")


def player_features(frame: pl.DataFrame, fixture_feats: pl.DataFrame) -> pl.DataFrame:
    weeks = fixture_feats.select("season", "gw").unique().with_columns(pl.lit(True).alias("_known"))
    df = (frame.join(fixture_feats, on=["season", "gw", "team"], how="left").join(weeks, on=["season", "gw"], how="left")
               .with_columns((pl.col("_known").fill_null(False) & pl.col("n_fix").is_null()).alias("_blank"),
                             pl.col("n_fix").fill_null(0))
               .sort("code", "season", "gw"))
    played = lambda e: pl.when(~pl.col("_blank")).then(e)
    df = df.with_columns(
        played(pl.col("minutes").fill_null(0)).alias("_m"),
        played((pl.col("minutes").fill_null(0) > 0).cast(pl.Float64)).alias("_app"),
        played((pl.col("minutes").fill_null(0) >= 60).cast(pl.Float64)).alias("_m60"),
        played(pl.col("starts").fill_null(0).clip(0, 1)).alias("_st"),
        pl.col("pos").replace_strict(DC_THRESHOLD, default=999).alias("_dct"),
    ).with_columns(
        # a double gameweek's total cannot say which match reached the threshold
        pl.when(pl.col("dc").is_not_null() & (pl.col("n_fix") <= 1))
          .then((pl.col("dc") >= pl.col("_dct")).cast(pl.Float64)).otherwise(None).alias("dc_hit"),
    ).with_columns(
        pl.when(pl.col("dc_hit").is_not_null()).then(pl.col("_m")).otherwise(None).alias("_mdc"),
        # points from everything except defensive contributions, comparable across rule changes
        (pl.col("points") - pl.when(pl.col("season") >= DC_SEASONS_FROM).then(2 * pl.col("dc_hit").fill_null(0))
                              .otherwise(0)).alias("_ptsx"),
    )
    prev_season = pl.col("season").shift(1).over("code")
    prev_gw = pl.col("gw").shift(1).over("code")
    adjacent = (prev_season == pl.col("season")) & (prev_gw == pl.col("gw") - 1)
    snap = lambda c: pl.when(adjacent).then(pl.col(c).shift(1).over("code")).otherwise(None)
    stat = lambda c: played(pl.col(c).fill_null(0))
    feats = df.with_columns(
        # minutes, starts and appearances
        pl.col("_m").shift(1).forward_fill().over("code").alias("mins_l1"),
        _roll(pl.col("_m"), 3).alias("mins_l3"), _roll(pl.col("_m"), 6).alias("mins_l6"),
        _roll(pl.col("_app"), 6).alias("app_l6"), _roll(pl.col("_m60"), 6).alias("m60_l6"),
        _roll(pl.col("_m60"), 20).alias("m60_l20"), _roll(pl.col("_st"), 6).alias("starts_l6"),
        _roll(pl.col("_m"), 30, "sum").alias("mins_sum_l30"),
        *[_ew(pl.col("_m"), h).alias(f"min_ew{h}") for h in (1, 3, 8)],
        *[_ew(pl.col("_st"), h).alias(f"st_ew{h}") for h in (2, 6)],
        *[_ew(pl.col("_app"), h).alias(f"app_ew{h}") for h in (2, 6)],
        pl.col("_st").shift(1).forward_fill().over("code").alias("st_1"),
        _ew(pl.when(pl.col("_st") > 0).then(pl.col("_m")), 5).alias("min_if_st"),
        _ew(pl.when((pl.col("_app") > 0) & (pl.col("_st") == 0)).then(pl.col("_m")), 5).alias("min_if_sub"),
        # rates per 90
        *[_rate(stat(c), pl.col("_m"), h).alias(f"{c}_r{h}") for c, h in EW_RATES],
        _rate(played(pl.col("_ptsx").fill_null(0)), pl.col("_m"), 10).alias("pts_r10"),
        *[_rate(pl.when(pl.col("dc_hit").is_not_null()).then(pl.col("dc")), pl.col("_mdc"), h).alias(f"dc_r{h}") for h in (12, 30)],
        _rate(pl.col("dc_hit"), pl.col("_mdc"), 15).alias("dchit_r15"),
        # standing in the squad: price against the position and against team-mates in it
        (pl.col("price") - pl.col("price").mean().over("season", "gw", "pos")).alias("price_rel"),
        pl.col("price").rank("min", descending=True).over("season", "gw", "team", "pos").cast(pl.Float64).alias("price_rank"),
        # season context
        pl.col("gw").rank("ordinal").over("code", "season").cast(pl.Float64).sub(1).alias("rows_this_season"),
        (prev_season != pl.col("season")).cast(pl.Float64).fill_null(1.0).alias("new_season"),
        (pl.col("team").shift(1).over("code") != pl.col("team")).cast(pl.Float64).fill_null(0.0).alias("moved"),
        # pre-deadline snapshot from the previous gameweek's file
        snap("snap_status").alias("pre_status"), snap("snap_chance_next").alias("pre_chance"),
        snap("snap_selected").alias("pre_selected"), snap("snap_news").alias("pre_news"),
        snap("snap_transfers_in").alias("pre_tin"), snap("snap_transfers_out").alias("pre_tout"),
    )
    return with_days_back(with_availability(feats)).with_columns(
        pl.col("pos").replace_strict({"GK": 0, "DEF": 1, "MID": 2, "FWD": 3}, default=None).cast(pl.Float64).alias("pos_code"),
    ).drop("_known", "_blank", "_m", "_app", "_m60", "_st", "_dct", "_mdc", "_ptsx")


def with_availability(df: pl.DataFrame) -> pl.DataFrame:
    """Features from the pre-deadline snapshot: the player's availability, team-mates' availability, and the transfer market.

    `net_transfers` compares a player's share of everyone's transfers in with
    their share of transfers out. Managers react to injury and line-up news, and
    shares mean the same whether the week's count is complete or still growing.
    """
    df = df.with_columns(
        pl.col("pre_status").replace_strict(STATUS_CODES, default=None).cast(pl.Float64).alias("status_code"),
        pl.when(pl.col("pre_chance").is_not_null()).then(pl.col("pre_chance"))
          .when(pl.col("pre_status") == "a").then(100.0).otherwise(None).alias("chance"),
        return_day("pre_news").alias("return_day"),
        pl.col("pre_news").fill_null("").str.contains("(?i)unknown return").cast(pl.Float64).alias("no_return_date"),
    )
    share = lambda c: pl.col(c) / pl.col(c).sum().over("season", "gw") * 100 + 0.02
    df = df.with_columns((share("pre_tin").log() - share("pre_tout").log()).alias("net_transfers"))
    group = ["season", "gw", "team", "pos"]
    out = (pl.col("status_code") >= 2).fill_null(False) | (pl.col("chance") < 50).fill_null(False)
    usual = pl.col("st_ew6").fill_null(0)
    return df.with_columns(pl.when(out).then(0.0).otherwise(usual).alias("_fit"), pl.when(out).then(usual).otherwise(0.0).alias("_hurt")).with_columns(
        (pl.col("_fit").sum().over(group) - pl.col("_fit")).alias("rivals_fit"),   # regular starters competing for the place
        (pl.col("_hurt").sum().over(group) - pl.col("_hurt")).alias("rivals_out"),  # regular starters missing
        pl.col("_fit").rank("min", descending=True).over(group).cast(pl.Float64).alias("start_rank"),
    ).drop("_fit", "_hurt")


def with_days_back(df: pl.DataFrame) -> pl.DataFrame:
    """Days between the announced return and the gameweek's first match: positive when back in time for it."""
    return df.with_columns((pl.col("fx_day") - pl.col("return_day")).clip(-60, 30).alias("days_back"))


# statistic -> half-life in gameweeks; longer for rarer events
EW_RATES = [("xg", 8), ("xg", 25), ("xa", 8), ("xa", 25), ("goals", 25), ("assists", 25),
            ("bonus", 15), ("bps", 8), ("saves", 12), ("yellow", 25)]

MINUTE_FEATURES = ["mins_l1", "mins_l3", "mins_l6", "m60_l6", "m60_l20", "starts_l6", "app_l6", "mins_sum_l30",
                   "min_ew1", "min_ew3", "min_ew8", "st_ew2", "st_ew6", "app_ew2", "app_ew6", "st_1",
                   "min_if_st", "min_if_sub", "bps_r8", "pts_r10", "price", "price_rel", "price_rank",
                   "rows_this_season", "new_season", "moved", "pre_selected", "net_transfers",
                   "status_code", "chance", "days_back", "no_return_date", "rivals_fit", "rivals_out", "start_rank", "pos_code"]
PLAYER_RATE_FEATURES = ["price", "price_rel", "price_rank", "pos_code", "pre_selected", "mins_sum_l30", "min_if_st", "st_ew6",
                        "xg_r8", "xg_r25", "xa_r8", "xa_r25", "goals_r25", "assists_r25", "bonus_r15", "bps_r8",
                        "yellow_r25", "pts_r10", "dc_r12", "dc_r30", "dchit_r15"]
# per-fixture values derived from the gameweek totals by player_model.per_fixture
MATCH_FEATURES = ["f_npxg", "f_goals", "f_against", "f_cs", "fx_home", "ref_npxg", "ref_against", "f_att", "f_dfn"]
RATE_FEATURES = PLAYER_RATE_FEATURES + MATCH_FEATURES
SAVE_FEATURES = ["saves_r12", "price"] + MATCH_FEATURES
