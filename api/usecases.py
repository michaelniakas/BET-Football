"""Use cases: what the two screens show and compute, on top of `model/`.

Each function mirrors the Streamlit page it replaced (pages/1_Paper_Trading.py, pages/2_Optimizer.py,
now in git history) so the numbers stay identical; tests/test_golden.py holds them to that. Results are plain Python
structures with the contract's field names; NaN means "no value" and becomes null at the edge.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, Protocol

import numpy as np
import pandas as pd

from model import backtest, live_odds, optimizer as opt
from model.data import LEAGUES, MARKETS
from model.features import odds_cols
from model.paper import STRATEGIES


MATCH_KEY = ["date", "league", "home", "away"]
SWEEP_EDGES = inspect.signature(backtest.edge_sweep).parameters["edges"].default
SCENARIO_KIND = {"conservative": "singles", "balanced": "system", "aggressive": "accumulators"}
RISK_FIELDS = {          # model.optimizer.risk_summary keys -> contract fields
    "Ποντάρισμα": "staked", "Αναμ. κέρδος (μοντέλο)": "expected_profit_model",
    "Αναμ. κέρδος (αγορά)": "expected_profit_market", "P(κέρδος)": "p_profit",
    "P(χάνεις όλο το ποσό)": "p_lose_all", "Διάμεσος": "median_pnl",
    "Καλό σενάριο (95%)": "p95_pnl", "Μέγιστη απόδοση": "max_profit",
}
HISTOGRAM_BINS = 60
SIMULATIONS = 20_000


# --------------------------------------------------------------------------- ports

class StrategyNotFound(Exception):
    pass


class OddsApiNotConfigured(Exception):
    pass


class OddsApiFailed(Exception):
    def __init__(self, kind: Literal["quota_exhausted", "unauthorized", "unavailable"]):
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class LeagueOdds:
    fetched_at: datetime
    rows: pd.DataFrame          # model.live_odds.LIVE_COLS


@dataclass(frozen=True)
class Quota:
    remaining: int
    used: int


class Ledgers(Protocol):
    def read(self, strategy: str) -> pd.DataFrame: ...

    def last_runs(self) -> dict[str, dict]:
        """Strategy -> its latest run of the paper job (finished_at, added, settled, ok); none where no worker
        records its runs."""
        ...


@dataclass(frozen=True)
class MatchFilter:
    """Which matches a results query looks at. A field left at None does not filter."""
    leagues: list[str] | None = None
    team: str | None = None                 # part of the home or away name, any case
    date_from: date | None = None           # inclusive
    date_to: date | None = None             # inclusive


class LiveOdds(Protocol):
    ttl: timedelta
    quota: Quota | None

    @property
    def configured(self) -> bool: ...

    def get(self, leagues: list[str]) -> dict[str, LeagueOdds]: ...


# --------------------------------------------------------------------------- shared

def _strategy(strategy: str) -> tuple[dict, str, dict]:
    if strategy not in STRATEGIES:
        raise StrategyNotFound(strategy)
    cfg = STRATEGIES[strategy]
    return cfg, cfg["market"], MARKETS[cfg["market"]]


def _upcoming_unsettled(ledger: pd.DataFrame, spec: dict, today: pd.Timestamp) -> pd.DataFrame:
    if ledger.empty:
        return ledger
    return ledger[(ledger.date >= today) & ledger[spec["target"]].isna()]


def _settled(ledger: pd.DataFrame, spec: dict, where: MatchFilter = MatchFilter()) -> pd.DataFrame:
    if ledger.empty:
        return ledger
    keep = ledger[spec["target"]].notna()
    if where.leagues:
        keep &= ledger.league.isin(where.leagues)
    if where.team:
        keep &= (ledger.home.str.contains(where.team, case=False, regex=False)
                 | ledger.away.str.contains(where.team, case=False, regex=False))
    if where.date_from:
        keep &= ledger.date >= pd.Timestamp(where.date_from)
    if where.date_to:
        keep &= ledger.date <= pd.Timestamp(where.date_to)
    return ledger[keep]


def paginate(df: pd.DataFrame, sort: list[str], limit: int, offset: int) -> tuple[pd.DataFrame, int]:
    """Sort by `sort` (`-field` = descending; the first mention of a field wins) then the match key,
    missing values last; slice one page."""
    order: dict[str, bool] = {}
    for s in sort + MATCH_KEY:
        order.setdefault(s.lstrip("-"), not s.startswith("-"))
    by, asc = list(order), list(order.values())
    if not df.empty:
        df = df.sort_values(by, ascending=asc, kind="stable", na_position="last")
    return df.iloc[offset:offset + limit], len(df)


def _metrics(bets: pd.DataFrame) -> dict:
    s = backtest.summarize(bets).iloc[0]
    return {"bets": int(s.bets), "staked": s.staked, "profit": s.profit, "roi": s["roi_%"] / 100,
            "roi_se": s["roi_se_%"] / 100, "avg_odds": s.avg_odds, "hit_rate": s["hit_%"] / 100,
            "clv": s["clv_%"] / 100, "beat_close_rate": s["beat_close_%"] / 100}


# --------------------------------------------------------------------------- catalog

def catalog(ledgers: Ledgers, odds: LiveOdds, next_run_at: datetime | None = None) -> dict:
    """`next_run_at`: the paper job's next scheduled run, when a worker runs it."""
    strategies, runs = [], ledgers.last_runs()
    for sid, cfg in STRATEGIES.items():
        ledger = ledgers.read(sid)
        books = [b for b in backtest.BOOKS
                 if not ledger.empty and ledger.reindex(columns=odds_cols(b, cfg["market"])).notna().any().any()]
        last = ledger.logged_at.max() if not ledger.empty else None
        strategies.append({
            "id": sid, "market": cfg["market"], "leagues": cfg["leagues"], "books": books,
            "default_min_edge": cfg["edge"],
            # The job runs on GitHub Actions, whose clock is UTC.
            "ledger": {"matches": len(ledger), "last_logged_at": last.tz_localize("UTC") if last is not None else None,
                       "last_run": runs.get(sid)},
        })
    return {
        "strategies": strategies,
        "next_run_at": next_run_at,
        "leagues": [{"id": k, "name": v} for k, v in LEAGUES.items()],
        "live_odds": {"configured": odds.configured, "ttl_seconds": int(odds.ttl.total_seconds())},
    }


# --------------------------------------------------------------------------- paper trading

PICK_COLS = ["date", "league", "home", "away", "pick", "odds", "p_model", "edge", "min_odds"]


def _min_odds(p_model: pd.Series, min_edge: float) -> pd.Series:
    """The price at which a selection's edge (odds * p_model - 1) equals `min_edge`; bet at it or better."""
    return (1 + min_edge) / p_model


def picks(ledgers: Ledgers, strategy: str, book: str, min_edge: float | None, today: pd.Timestamp) -> pd.DataFrame:
    cfg, market, spec = _strategy(strategy)
    upcoming = _upcoming_unsettled(ledgers.read(strategy), spec, today)
    edge = cfg["edge"] if min_edge is None else min_edge
    if upcoming.empty:
        return pd.DataFrame(columns=PICK_COLS)
    bets = backtest.find_bets(upcoming, book, edge, market)
    return bets.assign(min_odds=_min_odds(bets.p_model, edge))[PICK_COLS]


def predictions(ledgers: Ledgers, strategy: str, book: str, leagues: list[str] | None,
                today: pd.Timestamp) -> pd.DataFrame:
    """One row per upcoming fixture: model and market probability per outcome, and the outcome with the
    largest edge at `book` odds. Same computation as `all_predictions` in the Paper Trading page."""
    _, market, spec = _strategy(strategy)
    df = _upcoming_unsettled(ledgers.read(strategy), spec, today)
    if df.empty:
        return pd.DataFrame(columns=MATCH_KEY + ["outcomes", "best_outcome", "edge"])
    out = df[MATCH_KEY].copy()
    out["outcomes"] = [
        [{"outcome": o, "p_model": row[f"p_{o}"], "p_market": row[f"mkt_{s}"]}
         for o, s in zip(spec["outcomes"], spec["suffixes"])]
        for _, row in df.iterrows()
    ]
    probs = df[[f"p_{o}" for o in spec["outcomes"]]].to_numpy()
    edges = probs * df[odds_cols(book, market)].to_numpy(dtype=float) - 1
    priced = ~np.isnan(edges).all(axis=1)
    best = np.where(priced, np.nanargmax(np.where(np.isnan(edges), -np.inf, edges), axis=1), 0)
    out["best_outcome"] = np.where(priced, np.array(spec["outcomes"])[best], None)
    out["edge"] = np.where(priced, edges[np.arange(len(df)), best], np.nan)
    if leagues:
        out = out[out.league.isin(leagues)]
    return out


def _settled_bets(ledgers: Ledgers, strategy: str, book: str, min_edge: float | None,
                  where: MatchFilter = MatchFilter()) -> tuple[pd.DataFrame, int]:
    cfg, market, spec = _strategy(strategy)
    settled = _settled(ledgers.read(strategy), spec, where)
    edge = cfg["edge"] if min_edge is None else min_edge
    if settled.empty:
        return pd.DataFrame(), 0
    return backtest.find_bets(settled, book, edge, market), len(settled)


def results_summary(ledgers: Ledgers, strategy: str, book: str, min_edge: float | None,
                    where: MatchFilter) -> dict:
    bets, n_settled = _settled_bets(ledgers, strategy, book, min_edge, where)
    if bets.empty:
        return {"settled_matches": n_settled, "metrics": None, "series": [], "by_league": [], "by_edge": []}
    b = bets.sort_values(MATCH_KEY, kind="stable")
    series = pd.DataFrame({"date": b.date, "cumulative_profit": b.profit.cumsum(),
                           "mean_clv": b.clv.expanding().mean()})
    # Disjoint buckets (lo, hi] from the threshold up the sweep's thresholds; every bet has edge > threshold.
    lo = _strategy(strategy)[0]["edge"] if min_edge is None else min_edge
    bounds = [lo, *(e for e in SWEEP_EDGES if e > lo), np.inf]
    bucket = pd.cut(bets.edge, bounds, labels=False)
    return {
        "settled_matches": n_settled, "metrics": _metrics(bets), "series": series.to_dict("records"),
        "by_league": [{"league": lg, **_metrics(g)} for lg, g in bets.groupby("league")],
        "by_edge": [{"min_edge": bounds[i], "max_edge": None if np.isinf(bounds[i + 1]) else bounds[i + 1],
                     **_metrics(g)} for i, g in bets.groupby(bucket)],
    }


FIXTURE_COLS = MATCH_KEY + ["result", "bet_status", "outcomes", "score"]
BET_COLS = ["pick", "odds", "edge", "stake", "profit", "clv"]


def settled_fixtures(ledgers: Ledgers, strategy: str, book: str, min_edge: float | None, where: MatchFilter,
                     bet_status: list[str] | None) -> pd.DataFrame:
    """One row per settled fixture: probabilities per outcome, the result, and the bet `find_bets` places at
    `min_edge` (BET_COLS, missing when it places none)."""
    cfg, market, spec = _strategy(strategy)
    settled = _settled(ledgers.read(strategy), spec, where)
    if settled.empty:
        return pd.DataFrame(columns=FIXTURE_COLS + BET_COLS)
    bets = backtest.find_bets(settled, book, cfg["edge"] if min_edge is None else min_edge, market)
    out = settled[MATCH_KEY].copy()
    out["result"] = settled[spec["target"]]
    out["outcomes"] = [
        [{"outcome": o, "p_model": row[f"p_{o}"], "p_market": row[f"mkt_{s}"], "p_close": row[f"close_{s}"]}
         for o, s in zip(spec["outcomes"], spec["suffixes"])]
        for _, row in settled.iterrows()
    ]
    out["score"] = [None if pd.isna(h) else {"home": int(h), "away": int(a)} for h, a in zip(settled.hg, settled.ag)]
    out = out.join(bets[BET_COLS])            # find_bets keeps the ledger's index
    out["bet_status"] = np.where(out.pick.isna(), "no_bet", np.where(out.pick == out.result, "won", "lost"))
    if bet_status:
        out = out[out.bet_status.isin(bet_status)]
    return out


def edge_sweep(ledgers: Ledgers, strategy: str, book: str) -> list[dict]:
    """`model.backtest.edge_sweep`, with numeric thresholds instead of its '>6%' labels."""
    _, market, spec = _strategy(strategy)
    settled = _settled(ledgers.read(strategy), spec)
    if settled.empty:
        return []
    rows = []
    for e in SWEEP_EDGES:
        bets = backtest.find_bets(settled, book, e, market)
        if not bets.empty:
            rows.append({"min_edge": e, **_metrics(bets)})
    return rows


PROB_SOURCES = {"model": "model", "market pre-match": "market_pre_match", "market closing": "market_closing"}


def _prob_cols(spec: dict) -> dict[str, list[str]]:
    return {"model": [f"p_{o}" for o in spec["outcomes"]], "market_pre_match": [f"mkt_{s}" for s in spec["suffixes"]],
            "market_closing": [f"close_{s}" for s in spec["suffixes"]]}


def _favourite_hits(p: np.ndarray, y: np.ndarray) -> float:
    """Share of rows whose most likely outcome happened; a tie for most likely counts 1/k for each of the k."""
    top = p == p.max(axis=1, keepdims=True)
    return float((top[np.arange(len(y)), y] / top.sum(axis=1)).mean())


def _probability_scores(d: pd.DataFrame, market: str, spec: dict) -> dict:
    """Scores of each source on `d`, settled matches with every probability present (at least one)."""
    rep = backtest.probability_report(d, market)
    y = d[spec["target"]].map({o: i for i, o in enumerate(spec["outcomes"])}).to_numpy()
    p = {src: d[cols].to_numpy(dtype=float) for src, cols in _prob_cols(spec).items()}
    on_result = {src: a[np.arange(len(d)), y] for src, a in p.items()}
    # Per-match log-loss gap, clipped as model.backtest scores it: its mean is pre-match log_loss minus the model's.
    gap = np.log(np.clip(on_result["market_pre_match"], 1e-12, 1)) - np.log(np.clip(on_result["model"], 1e-12, 1))
    return {"n": int(rep.n.iloc[0]),
            "rows": [{"source": PROB_SOURCES[i], "log_loss": r.log_loss, "brier": r.brier,
                      "favourite_hit_rate": _favourite_hits(p[PROB_SOURCES[i]], y)}
                     for i, r in rep.iterrows()],
            "model_closer_rate": float((on_result["model"] > on_result["market_pre_match"]).mean()),
            "log_loss_gap_se": float(gap.std(ddof=1) / np.sqrt(len(gap))) if len(gap) > 1 else None}


def _calibration(d: pd.DataFrame, spec: dict) -> list[dict]:
    """The model's probability of every outcome of every match, in bins of 0.1: how often it happened."""
    p = d[_prob_cols(spec)["model"]].to_numpy(dtype=float).ravel()
    hit = (d[spec["target"]].to_numpy()[:, None] == np.array(spec["outcomes"])).ravel()
    b = np.minimum(np.floor(p * 10), 9).astype(int)
    return [{"min_p": i / 10, "max_p": (i + 1) / 10, "n": int(m.sum()), "mean_predicted": float(p[m].mean()),
             "observed": float(hit[m].mean())} for i in range(10) if (m := b == i).any()]


def probability_report(ledgers: Ledgers, strategy: str) -> dict:
    _, market, spec = _strategy(strategy)
    settled = _settled(ledgers.read(strategy), spec)
    if not settled.empty:
        settled = settled.dropna(subset=[c for cols in _prob_cols(spec).values() for c in cols])
    if settled.empty:                          # model.backtest.probability_report cannot score zero rows
        return {"n": 0, "rows": [{"source": s, "log_loss": None, "brier": None, "favourite_hit_rate": None}
                                 for s in PROB_SOURCES.values()],
                "model_closer_rate": None, "log_loss_gap_se": None, "calibration": [], "by_league": []}
    return {**_probability_scores(settled, market, spec), "calibration": _calibration(settled, spec),
            "by_league": [{"league": lg, **_probability_scores(g, market, spec)} for lg, g in settled.groupby("league")]}


# --------------------------------------------------------------------------- optimizer

def _live_info(entries: dict[str, LeagueOdds], fixtures: pd.DataFrame, quota: Quota | None) -> tuple[pd.DataFrame, dict]:
    """Attach live rows to our fixtures, league by league; report what matched and what did not."""
    event = ["kickoff", "api_home", "api_away"]
    mapped_parts, leagues = [], []
    for lg, entry in entries.items():
        events = entry.rows[event].drop_duplicates()     # one Odds API event = kickoff + teams
        # match_to_fixtures returns a frame with a duplicated `league` column when nothing matches.
        mapped = live_odds.match_to_fixtures(entry.rows, fixtures)[0] if not (events.empty or fixtures.empty) else None
        if mapped is None or mapped.empty:
            mapped, miss = None, events
        else:
            hit = events.merge(mapped[event].drop_duplicates(), how="left", on=event, indicator=True)
            miss = hit[hit._merge == "left_only"]
        leagues.append({
            "league": lg, "fetched_at": entry.fetched_at,
            "events": len(events), "matched": len(events) - len(miss),
            "unmatched": [{"kickoff": k, "home": h, "away": a} for k, h, a in miss[event].itertuples(index=False)],
        })
        if mapped is not None:
            mapped_parts.append(mapped)
    live = pd.concat(mapped_parts, ignore_index=True) if mapped_parts else pd.DataFrame(columns=live_odds.LIVE_COLS)
    info = {
        "quota": {"remaining": quota.remaining, "used": quota.used} if quota else None,
        "leagues": leagues,
        "bookmakers": sorted(live.bookmaker.unique()),
    }
    return live, info


def optimize(ledgers: Ledgers, odds: LiveOdds, budget: float, markets: list[str], min_prob: float,
             min_edge: float, source: str, book: str | None, leagues: list[str] | None,
             bookmakers: list[str] | None, today: pd.Timestamp) -> dict:
    """Same flow as the Optimizer page: selections -> candidate legs -> three scenarios -> simulation."""
    def upcoming(name: str) -> pd.DataFrame:
        df = ledgers.read(name)
        return df[df.date >= today] if not df.empty else df

    live, info = None, None
    if source == "live":
        covered = {lg for m in markets for lg in STRATEGIES[m]["leagues"]}
        entries = odds.get(sorted(set(leagues) & covered))      # no credits for leagues no market uses
        fixtures = pd.concat([df for df in map(upcoming, STRATEGIES) if not df.empty] or [pd.DataFrame()])
        live, info = _live_info(entries, fixtures, odds.quota)

    chosen = {m: upcoming(m) for m in STRATEGIES if m in markets}
    n_upcoming = sum(len(df) for df in chosen.values())
    result = {"upcoming_matches": n_upcoming, "simulations": SIMULATIONS, "live": info, "legs": [], "scenarios": []}
    chosen = {m: df for m, df in chosen.items() if not df.empty}
    if not chosen or (live is not None and live.empty):
        return result

    # The page falls back to snapshot odds when live odds match nothing; here live means live only (above).
    sel = opt.selections(chosen, live, book or "avg", sorted(set(bookmakers)) if bookmakers else None)
    legs = opt.candidate_legs(sel, min_prob, min_edge)
    if legs.empty:
        return result

    legs = legs.assign(min_odds=_min_odds(legs.p_model, min_edge))
    result["legs"] = legs[MATCH_KEY + ["market", "outcome", "odds", "bookmaker", "p_model", "p_market", "edge",
                                       "min_odds"]].to_dict("records")
    for sid, sc in opt.scenarios(len(legs)).items():
        coupons = opt.build_coupons(legs, sc["combos"], budget)
        if coupons.empty:
            continue
        pnl = opt.simulate(legs, coupons, n=SIMULATIONS)
        counts, bin_edges = np.histogram(pnl, bins=HISTOGRAM_BINS)
        result["scenarios"].append({
            "id": sid, "kind": SCENARIO_KIND[sid],
            "system": {"pick": 2, "of": max(max(c) for c in sc["combos"]) + 1} if sid == "balanced" else None,
            "summary": {RISK_FIELDS[k]: v for k, v in opt.risk_summary(coupons, pnl).items()},
            "coupons": [{"legs": list(c.legs), "odds": c.odds, "p_model": c.p_model, "p_market": c.p_market,
                         "ev_model": c.ev_model, "ev_market": c.ev_market, "stake": c.stake, "payout": c.payout}
                        for c in coupons.itertuples()],
            "pnl_histogram": {"bin_edges": bin_edges.tolist(), "probabilities": (counts / len(pnl)).tolist()},
        })
    return result
