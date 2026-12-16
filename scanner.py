#!/usr/bin/env python3
"""
Supply & Demand PRO scanner (Python port of the TradingView Pine indicator).

Flow per stock (bar by bar, same order as the Pine script):
  1. HTF zones register / break           (optional HTF zone confluence)
  2. Pending setups -> maturity window    (touched/broke early = dropped)
  3. New setup (Base 1-5 + Leg-In / Leg-Out)
  4. Zone management: retest -> BUY / SELL, then SL / TARGET tracking

Scanner output = signals fired on the last `signal_bars` completed candles,
open (live) trades, and a watchlist of fresh zones close to the current price.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import time as dtime

import numpy as np
import pandas as pd

IST = "Asia/Kolkata"

INTERVAL_MIN = {"1m": 1, "2m": 2, "5m": 5, "15m": 15, "30m": 30,
                "60m": 60, "1h": 60, "90m": 90, "1d": 1440}

DEFAULTS = {
    "symbols_file": "stocks.txt",
    "interval": "15m",
    "period": "30d",
    "signal_bars": 1,
    "watch_pct": 1.5,
    # 1. base
    "base_counts": [1, 2, 3, 4, 5],
    "max_base_body_pct": 50,
    "use_open_for_opp_base": True,
    "use_base_edge": True,
    # 2. legs
    "use_leg_body_filter": True,
    "min_leg_in_body_pct": 40,
    "min_leg_out_body_pct": 40,
    "leg_must_be_larger": True,
    "leg_size_basis": "Full Candle Range",      # or "Body"
    "use_leg_in_mult": False,
    "leg_in_mult": 2,
    "use_leg_out_mult": False,
    "leg_out_mult": 2,
    "no_legout_wick_in_base": True,
    "use_vol_filter": True,
    "min_legout_vol_pct": 60,
    # 3. patterns
    "patterns": ["RBR", "DBR", "DBD", "RBD"],
    # 4. maturity
    "mature_bars": 20,
    # 5. zone filters
    "filter_current_price": True,
    "filter_sequential": False,
    "max_zones": 50,
    # 6. retest / risk
    "confirm_candle": False,
    "touch_tol_points": 0.0,
    "sl_on_wick": True,
    "use_sl_buffer": True,
    "sl_buffer_pct": 0.5,
    "risk_reward": 2.0,
    "one_trade_at_a_time": True,
    # 8. EMA
    "use_ema_filter": True,
    "ema_len": 20,
    "remove_zone_on_ema_fail": True,
    # 9. HTF zone confluence
    "use_htf_zone": False,
    "htf_interval": "60m",
    "htf_period": "90d",
    "htf_zone_mode": "Overlap",                 # or "Inside"
    "remove_zone_on_htf_fail": False,
    "max_htf_zones": 20,
    # output
    "telegram": True,
}


# ───────────────────────── indicators / helpers ─────────────────────────
def pine_ema(src, n):
    """EMA seeded with SMA, same as Pine's ta.ema."""
    out = np.full(len(src), np.nan)
    if len(src) < n:
        return out
    alpha = 2.0 / (n + 1)
    out[n - 1] = np.mean(src[:n])
    for k in range(n, len(src)):
        out[k] = alpha * src[k] + (1 - alpha) * out[k - 1]
    return out


def body_pct(o, h, l, c):
    r = h - l
    return abs(c - o) / r * 100.0 if r > 0 else 0.0


# ───────────────────────── pattern detection ─────────────────────────
def check_setup(a, i, n, cfg):
    """Leg-Out = bar i, Base = bars i-n..i-1, Leg-In = bar i-n-1."""
    li = i - n - 1
    if li < 0:
        return None
    O, H, L, C, V = a["O"], a["H"], a["L"], a["C"], a["V"]
    basis_body = cfg["leg_size_basis"] == "Body"

    base = range(i - n, i)
    base_high = max(H[j] for j in base)
    base_low = min(L[j] for j in base)
    max_close = max(C[j] for j in base)
    min_close = min(C[j] for j in base)
    top_body = max(max(O[j], C[j]) for j in base)
    bot_body = min(min(O[j], C[j]) for j in base)
    max_base_size = 0.0
    for j in base:
        size = abs(C[j] - O[j]) if basis_body else H[j] - L[j]
        max_base_size = max(max_base_size, size)
        if body_pct(O[j], H[j], L[j], C[j]) > cfg["max_base_body_pct"]:
            return None  # base not narrow

    in_size = abs(C[li] - O[li]) if basis_body else H[li] - L[li]
    out_size = abs(C[i] - O[i]) if basis_body else H[i] - L[i]
    in_pct = body_pct(O[li], H[li], L[li], C[li])
    out_pct = body_pct(O[i], H[i], L[i], C[i])

    in_bull, in_bear = C[li] > O[li], C[li] < O[li]
    out_bull, out_bear = C[i] > O[i], C[i] < O[i]

    big_ok = (not cfg["leg_must_be_larger"]) or (in_size > max_base_size and out_size > max_base_size)
    in_mult_ok = (not cfg["use_leg_in_mult"]) or in_size >= max_base_size * cfg["leg_in_mult"]
    out_mult_ok = (not cfg["use_leg_out_mult"]) or out_size >= max_base_size * cfg["leg_out_mult"]
    if not (big_ok and in_mult_ok and out_mult_ok):
        return None
    if cfg["use_leg_body_filter"] and (in_pct < cfg["min_leg_in_body_pct"] or out_pct < cfg["min_leg_out_body_pct"]):
        return None

    bull_break = C[i] > base_high
    bear_break = C[i] < base_low
    pats = cfg["patterns"]
    rbr = in_bull and out_bull and bull_break and "RBR" in pats
    dbr = in_bear and out_bull and bull_break and "DBR" in pats
    dbd = in_bear and out_bear and bear_break and "DBD" in pats
    rbd = in_bull and out_bear and bear_break and "RBD" in pats
    if not (rbr or dbr or dbd or rbd):
        return None

    demand_pattern = rbr or dbr
    if cfg["no_legout_wick_in_base"]:
        ok = L[i] >= top_body if demand_pattern else H[i] <= bot_body
        if not ok:
            return None

    if cfg["use_vol_filter"]:
        lv, lo = V[li], V[i]
        if not (np.isnan(lv) or np.isnan(lo) or lv <= 0 or lo >= lv * cfg["min_legout_vol_pct"] / 100.0):
            return None

    pattern = "RBR" if rbr else "DBR" if dbr else "DBD" if dbd else "RBD"
    demand = pattern in ("RBR", "DBR")

    pat_high = max(H[li], base_high, H[i])
    pat_low = min(L[li], base_low, L[i])

    if pattern == "RBR":
        top = top_body if cfg["use_open_for_opp_base"] else max_close
        bottom = min(base_low, L[i])
    elif pattern == "DBD":
        top = max(base_high, H[i])
        bottom = bot_body if cfg["use_open_for_opp_base"] else min_close
    elif pattern == "DBR":
        top, bottom = max_close, pat_low
    else:  # RBD
        top, bottom = pat_high, min_close

    if cfg["use_base_edge"]:
        if demand:
            top = base_high
        else:
            bottom = base_low

    return {"demand": demand, "pattern": pattern, "top": top, "bottom": bottom, "left": i - (n + 1)}


def select_setup(a, i, cfg):
    """Same as Pine: bigger base count checked later overrides smaller."""
    if i < 6:
        return None
    sel = None
    for n in sorted(cfg["base_counts"]):
        r = check_setup(a, i, n, cfg)
        if r:
            sel = r
    return sel


def to_arrays(df):
    return {"O": df["Open"].to_numpy(float), "H": df["High"].to_numpy(float),
            "L": df["Low"].to_numpy(float), "C": df["Close"].to_numpy(float),
            "V": df["Volume"].to_numpy(float)}


def build_htf_zones(df, cfg):
    a = to_arrays(df)
    delta = pd.Timedelta(minutes=INTERVAL_MIN.get(cfg["htf_interval"], 60))
    out = []
    for k in range(len(df)):
        s = select_setup(a, k, cfg)
        if s and s["top"] > s["bottom"]:
            # usable only after that HTF candle has fully closed (no repaint)
            out.append({"avail": df.index[k] + delta, "top": s["top"],
                        "bottom": s["bottom"], "demand": s["demand"]})
    return out


def htf_conf(cfg, active, demand, top, bottom):
    if not cfg["use_htf_zone"]:
        return True
    for z in active:
        if z["demand"] != demand:
            continue
        if cfg["htf_zone_mode"] == "Inside":
            hit = top <= z["top"] and bottom >= z["bottom"]
        else:
            hit = top >= z["bottom"] and bottom <= z["top"]
        if hit:
            return True
    return False


# ───────────────────────── simulation (bar by bar) ─────────────────────────
def simulate(df, cfg, htf_zones=None):
    a = to_arrays(df)
    O, H, L, C = a["O"], a["H"], a["L"], a["C"]
    ts = df.index
    ema = pine_ema(C, cfg["ema_len"])
    tol = cfg["touch_tol_points"]
    N = cfg["mature_bars"]

    pending, zones, events = [], [], []
    stats = {"trades": 0, "tp": 0, "sl": 0}
    last_dem_bottom = None
    last_sup_top = None
    htf_ptr, htf_active = 0, []

    for i in range(len(C)):
        # 1. HTF zones: register (after HTF candle close) and drop broken ones
        if htf_zones is not None:
            while htf_ptr < len(htf_zones) and htf_zones[htf_ptr]["avail"] <= ts[i]:
                htf_active.append(htf_zones[htf_ptr])
                htf_ptr += 1
                if len(htf_active) > cfg["max_htf_zones"]:
                    htf_active.pop(0)
            htf_active = [z for z in htf_active
                          if not ((z["demand"] and C[i] < z["bottom"]) or ((not z["demand"]) and C[i] > z["top"]))]

        # 2. pending setups -> maturity
        for pi in range(len(pending) - 1, -1, -1):
            p = pending[pi]
            age = i - p["bar"]
            touched = L[i] <= p["top"] and H[i] >= p["bottom"]
            broke = C[i] < p["bottom"] if p["demand"] else C[i] > p["top"]
            immature = 1 <= age <= N and (touched or broke)
            mature = age >= N and not immature
            if mature:
                top, bottom, dem = p["top"], p["bottom"], p["demand"]
                price_ok = (not cfg["filter_current_price"]) or (top < C[i] if dem else bottom > C[i])
                if dem:
                    seq_ok = (not cfg["filter_sequential"]) or last_dem_bottom is None or top < last_dem_bottom
                else:
                    seq_ok = (not cfg["filter_sequential"]) or last_sup_top is None or bottom > last_sup_top
                if price_ok and seq_ok and top > bottom:
                    zones.append({"top": top, "bottom": bottom, "demand": dem, "pattern": p["pattern"],
                                  "created": i, "tested": False, "closed": False,
                                  "entry": None, "sl": None, "tp": None, "entry_bar": None})
                    if dem:
                        last_dem_bottom = bottom
                    else:
                        last_sup_top = top
                    if len(zones) > cfg["max_zones"]:
                        zones.pop(0)
            if mature or immature:
                pending.pop(pi)

        # 3. new setup on this bar
        sel = select_setup(a, i, cfg)
        if sel and not (np.isnan(sel["top"]) or np.isnan(sel["bottom"])):
            pending.append({"bar": i, "top": sel["top"], "bottom": sel["bottom"],
                            "demand": sel["demand"], "pattern": sel["pattern"]})

        # 4. zone management
        open_trades = sum(1 for z in zones if z["tested"] and not z["closed"])
        for zi in range(len(zones) - 1, -1, -1):
            z = zones[zi]
            dem = z["demand"]
            top, bottom = z["top"], z["bottom"]
            after = i > z["created"]

            sl_break = tp_break = False
            if z["tested"] and not z["closed"]:
                if dem:
                    sl_break = (L[i] <= z["sl"]) if cfg["sl_on_wick"] else (C[i] <= z["sl"])
                    tp_break = (H[i] >= z["tp"]) if cfg["sl_on_wick"] else (C[i] >= z["tp"])
                else:
                    sl_break = (H[i] >= z["sl"]) if cfg["sl_on_wick"] else (C[i] >= z["sl"])
                    tp_break = (L[i] <= z["tp"]) if cfg["sl_on_wick"] else (C[i] <= z["tp"])
            sl_hit = after and sl_break
            tp_hit = after and tp_break and not sl_break
            close_break = (C[i] < bottom) if dem else (C[i] > top)
            invalid = after and not z["tested"] and close_break

            touch = L[i] <= top + tol and H[i] >= bottom - tol
            dir_ok = (not cfg["confirm_candle"]) or (C[i] > O[i] if dem else C[i] < O[i])
            planned = min(top, H[i]) if dem else max(bottom, L[i])
            if cfg["use_ema_filter"]:
                ema_ok = (not np.isnan(ema[i])) and (planned > ema[i] if dem else planned < ema[i])
            else:
                ema_ok = True
            conf_ok = htf_conf(cfg, htf_active, dem, top, bottom)
            fresh = after and not z["tested"]
            ema_fail = fresh and cfg["remove_zone_on_ema_fail"] and touch and dir_ok and not ema_ok
            htf_fail = fresh and cfg["remove_zone_on_htf_fail"] and touch and dir_ok and ema_ok and not conf_ok

            if sl_hit or tp_hit:
                z["closed"] = True
                if sl_hit:
                    stats["sl"] += 1
                else:
                    stats["tp"] += 1
                events.append({"bar": i, "time": ts[i], "type": "SL" if sl_hit else "TP",
                               "demand": dem, "pattern": z["pattern"],
                               "entry": z["entry"], "sl": z["sl"], "tp": z["tp"]})

            elif ema_fail or htf_fail:
                zones.pop(zi)

            elif invalid:
                zones.pop(zi)

            elif fresh:
                busy = cfg["one_trade_at_a_time"] and open_trades > 0
                if touch and dir_ok and ema_ok and conf_ok and busy:
                    zones.pop(zi)  # skipped: another trade still open
                elif touch and dir_ok and ema_ok and conf_ok:
                    entry = planned
                    buf = entry * cfg["sl_buffer_pct"] / 100.0 if cfg["use_sl_buffer"] else 0.0
                    base_sl = bottom if dem else top
                    final_sl = base_sl - buf if dem else base_sl + buf
                    risk = abs(entry - final_sl)
                    final_tp = entry + risk * cfg["risk_reward"] if dem else entry - risk * cfg["risk_reward"]
                    if dem:
                        same_bar_sl = (L[i] <= final_sl) if cfg["sl_on_wick"] else (C[i] <= final_sl)
                    else:
                        same_bar_sl = (H[i] >= final_sl) if cfg["sl_on_wick"] else (C[i] >= final_sl)
                    z.update(tested=True, entry=entry, sl=final_sl, tp=final_tp, entry_bar=i)
                    stats["trades"] += 1
                    events.append({"bar": i, "time": ts[i], "type": "BUY" if dem else "SELL",
                                   "demand": dem, "pattern": z["pattern"],
                                   "entry": entry, "sl": final_sl, "tp": final_tp})
                    if same_bar_sl:
                        z["closed"] = True
                        stats["sl"] += 1
                        events.append({"bar": i, "time": ts[i], "type": "SL", "demand": dem,
                                       "pattern": z["pattern"], "entry": entry, "sl": final_sl, "tp": final_tp})
                    else:
                        open_trades += 1

    return {"events": events, "zones": zones, "stats": stats}


# ───────────────────────── data ─────────────────────────
def clean_df(df, interval):
    if df is None or df.empty:
        return None
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(IST)
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "High", "Low", "Close"])
    df = df[~df.index.duplicated(keep="last")]
    if df.empty:
        return None
    # drop the still-running candle
    mins = INTERVAL_MIN.get(interval, 15)
    now = pd.Timestamp.now(tz=IST)
    last = df.index[-1]
    if interval == "1d":
        if last.date() == now.date() and now.time() < dtime(15, 35):
            df = df.iloc[:-1]
    else:
        end = last + pd.Timedelta(minutes=mins)
        closed_for_day = last.date() == now.date() and now.time() >= dtime(15, 30)
        if end > now and not closed_for_day:
            df = df.iloc[:-1]
    return df if len(df) else None


def fetch(sym, interval, period, retries=3):
    import yfinance as yf
    for attempt in range(retries):
        try:
            df = yf.Ticker(sym).history(period=period, interval=interval,
                                        auto_adjust=False, actions=False)
            df = clean_df(df, interval)
            if df is not None and len(df) > 30:
                return df
        except Exception as e:  # noqa: BLE001
            print(f"  [{sym}] fetch error: {e}", file=sys.stderr)
        time.sleep(1 + attempt)
    return None


def demo_df(seed, days=40, bars=25):
    """Synthetic data (base / leg / pullback cycles) for offline testing."""
    rng = np.random.default_rng(seed)
    price, rows = 1000.0, []
    need = days * bars
    while len(rows) < need:
        for _ in range(int(rng.integers(1, 4))):  # base
            sz = price * rng.uniform(0.0008, 0.002)
            o = price + rng.uniform(-0.3, 0.3) * sz
            c = o + rng.uniform(-0.25, 0.25) * sz
            rows.append((o, max(o, c) + sz * rng.uniform(0.2, 0.5), min(o, c) - sz * rng.uniform(0.2, 0.5), c,
                         rng.uniform(5e4, 1e5)))
            price = c
        d = int(rng.choice([-1, 1]))
        for _ in range(int(rng.integers(1, 4))):  # legs
            sz = price * rng.uniform(0.004, 0.01)
            o = price + d * sz * 0.3  # small gap so the leg-out wick stays outside the base body
            c = o + d * sz * rng.uniform(0.6, 1.0)
            rows.append((o, max(o, c) + sz * 0.1 * rng.uniform(), min(o, c) - sz * 0.1 * rng.uniform(), c,
                         rng.uniform(1e5, 1.5e5)))
            price = c
        for _ in range(int(rng.integers(4, 12))):  # pullback
            sz = price * rng.uniform(0.0015, 0.003)
            o = price
            c = o - d * sz * rng.uniform(0.2, 1.0)
            rows.append((o, max(o, c) + sz * 0.3 * rng.uniform(), min(o, c) - sz * 0.3 * rng.uniform(), c,
                         rng.uniform(4e4, 9e4)))
            price = c
    rows = rows[:need]
    idx = []
    for day in pd.bdate_range(end=pd.Timestamp.now(tz=IST).normalize(), periods=days):
        base = pd.Timestamp(day.date(), tz=IST) + pd.Timedelta(hours=9, minutes=15)
        idx += [base + pd.Timedelta(minutes=15 * k) for k in range(bars)]
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=pd.DatetimeIndex(idx))
    return df


def demo_htf(df):
    """Group every 4 consecutive candles of a day into one HTF candle (demo only)."""
    pos = df.groupby(df.index.date).cumcount() // 4
    rows = []
    for _, g in df.groupby([df.index.date, pos], sort=True):
        rows.append((g.index[0], g["Open"].iloc[0], g["High"].max(), g["Low"].min(),
                     g["Close"].iloc[-1], g["Volume"].sum()))
    out = pd.DataFrame(rows, columns=["t", "Open", "High", "Low", "Close", "Volume"]).set_index("t")
    return out


# ───────────────────────── scan one symbol ─────────────────────────
def scan_symbol(sym, df, htf_df, cfg):
    htf_zones = None
    if cfg["use_htf_zone"]:
        if htf_df is None:
            return {"symbol": sym, "error": "HTF data missing"}
        htf_zones = build_htf_zones(htf_df, cfg)

    res = simulate(df, cfg, htf_zones)
    n = len(df)
    close = float(df["Close"].iloc[-1])
    recent = [e for e in res["events"] if e["bar"] >= n - cfg["signal_bars"]]
    signals = [e for e in recent if e["type"] in ("BUY", "SELL")]
    exits = [e for e in recent if e["type"] in ("SL", "TP")]
    live = [z for z in res["zones"] if z["tested"] and not z["closed"]]

    watch = []
    for z in res["zones"]:
        if z["tested"]:
            continue
        dist = (close - z["top"]) / close * 100 if z["demand"] else (z["bottom"] - close) / close * 100
        if 0 <= dist <= cfg["watch_pct"]:
            watch.append({"side": "DEMAND" if z["demand"] else "SUPPLY", "pattern": z["pattern"],
                          "top": z["top"], "bottom": z["bottom"], "dist_pct": dist})
    watch.sort(key=lambda w: w["dist_pct"])
    return {"symbol": sym, "close": close, "last_bar": str(df.index[-1]), "signals": signals,
            "exits": exits, "live": live, "watch": watch, "stats": res["stats"]}


# ───────────────────────── report ─────────────────────────
def fmt(x):
    return f"{x:,.2f}"


def build_report(results, cfg):
    sig_rows, live_rows, watch_rows, exit_rows = [], [], [], []
    for r in results:
        if "error" in r:
            continue
        s = r["symbol"].replace(".NS", "")
        for e in r["signals"]:
            sig_rows.append(f"| {s} | **{e['type']}** | {e['pattern']} | {str(e['time'])[:16]} | "
                            f"{fmt(e['entry'])} | {fmt(e['sl'])} | {fmt(e['tp'])} |")
        for e in r["exits"]:
            exit_rows.append(f"| {s} | {e['type']} | {e['pattern']} | {str(e['time'])[:16]} | "
                             f"{fmt(e['entry'])} | {fmt(e['sl'])} | {fmt(e['tp'])} |")
        for z in r["live"]:
            live_rows.append(f"| {s} | {'BUY' if z['demand'] else 'SELL'} | {z['pattern']} | "
                             f"{fmt(z['entry'])} | {fmt(z['sl'])} | {fmt(z['tp'])} | {fmt(r['close'])} |")
        for w in r["watch"]:
            watch_rows.append(f"| {s} | {w['side']} {w['pattern']} | {fmt(w['bottom'])} - {fmt(w['top'])} | "
                              f"{fmt(r['close'])} | {w['dist_pct']:.2f}% |")

    head = "| Stock | Signal | Pattern | Time (IST) | Entry | SL | Target |\n|---|---|---|---|---|---|---|\n"
    out = [f"# Supply/Demand Scan ({cfg['interval']}"
           + (f", HTF zone {cfg['htf_interval']}" if cfg["use_htf_zone"] else "") + ")\n"]
    out.append("## New signals\n" + (head + "\n".join(sig_rows) if sig_rows else "_Koi naya signal nahi_"))
    if exit_rows:
        out.append("\n## Recent SL / Target hits\n" + head + "\n".join(exit_rows))
    out.append("\n## Live trades (SL / Target abhi hit nahi)\n" +
               ("| Stock | Side | Pattern | Entry | SL | Target | CMP |\n|---|---|---|---|---|---|---|\n" + "\n".join(live_rows)
                if live_rows else "_Koi live trade nahi_"))
    out.append(f"\n## Watchlist (fresh zone price ke {cfg['watch_pct']}% ke andar)\n" +
               ("| Stock | Zone | Range | CMP | Distance |\n|---|---|---|---|---|\n" + "\n".join(watch_rows)
                if watch_rows else "_Koi zone paas nahi_"))
    errs = [r["symbol"] for r in results if "error" in r]
    if errs:
        out.append("\n_Data nahi mila:_ " + ", ".join(errs))
    return "\n".join(out), bool(sig_rows)


def telegram_text(results, cfg):
    lines = []
    for r in results:
        if "error" in r:
            continue
        s = r["symbol"].replace(".NS", "")
        for e in r["signals"]:
            lines.append(f"{'🟢 BUY' if e['demand'] else '🔴 SELL'} {s} ({e['pattern']}) "
                         f"[{cfg['interval']}]\nEntry {fmt(e['entry'])} | SL {fmt(e['sl'])} | TP {fmt(e['tp'])}")
    return "\n\n".join(lines)


def send_telegram(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat and text):
        return
    import requests
    for k in range(0, len(text), 3900):
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": text[k:k + 3900]}, timeout=20)
        except Exception as e:  # noqa: BLE001
            print(f"Telegram error: {e}", file=sys.stderr)


# ───────────────────────── HTML dashboard ─────────────────────────
def build_html(results, cfg):
    from html import escape
    from urllib.parse import quote
    repo = os.getenv("GITHUB_REPOSITORY", "")
    run_url = f"https://github.com/{repo}/actions/workflows/scan.yml" if repo else ""
    now = pd.Timestamp.now(tz=IST).strftime("%d %b %Y, %H:%M IST")

    def link(sym):
        base = sym.rsplit(".", 1)[0]
        ex = "BSE" if sym.endswith(".BO") else "NSE"
        url = f"https://in.tradingview.com/chart/?symbol={ex}:{quote(base)}"
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{escape(base)}</a>'

    def side(t):
        return "buy" if t in ("BUY", "TP") or t == "DEMAND" else "sell"

    sig, ext, live, watch = [], [], [], []
    for r in results:
        if "error" in r:
            continue
        sy = r["symbol"]
        for e in r["signals"]:
            sig.append(f'<tr><td>{link(sy)}</td><td><span class="b {side(e["type"])}">{e["type"]}</span></td>'
                       f'<td>{e["pattern"]}</td><td>{escape(str(e["time"])[:16])}</td><td>{fmt(e["entry"])}</td>'
                       f'<td>{fmt(e["sl"])}</td><td>{fmt(e["tp"])}</td></tr>')
        for e in r["exits"]:
            cls = "buy" if e["type"] == "TP" else "sell"
            ext.append(f'<tr><td>{link(sy)}</td><td><span class="b {cls}">{e["type"]}</span></td>'
                       f'<td>{e["pattern"]}</td><td>{escape(str(e["time"])[:16])}</td><td>{fmt(e["entry"])}</td>'
                       f'<td>{fmt(e["sl"])}</td><td>{fmt(e["tp"])}</td></tr>')
        for z in r["live"]:
            t = "BUY" if z["demand"] else "SELL"
            live.append(f'<tr><td>{link(sy)}</td><td><span class="b {side(t)}">{t}</span></td><td>{z["pattern"]}</td>'
                        f'<td>{fmt(z["entry"])}</td><td>{fmt(z["sl"])}</td><td>{fmt(z["tp"])}</td><td>{fmt(r["close"])}</td></tr>')
        for w in r["watch"]:
            watch.append(f'<tr><td>{link(sy)}</td><td><span class="b {side(w["side"])}">{w["side"]}</span> {w["pattern"]}</td>'
                         f'<td>{fmt(w["bottom"])} - {fmt(w["top"])}</td><td>{fmt(r["close"])}</td>'
                         f'<td>{w["dist_pct"]:.2f}%</td></tr>')

    def table(rows, cols, empty):
        if not rows:
            return f'<p class="empty">{empty}</p>'
        head = "".join(f"<th>{c}</th>" for c in cols)
        return f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'

    c_trade = ["Stock", "Signal", "Pattern", "Time (IST)", "Entry", "SL", "Target"]
    c_live = ["Stock", "Side", "Pattern", "Entry", "SL", "Target", "CMP"]
    c_watch = ["Stock", "Zone", "Range", "CMP", "Distance"]
    errs = [r["symbol"].rsplit(".", 1)[0] for r in results if "error" in r]
    htf = f' &middot; HTF zone {cfg["htf_interval"]} ({cfg["htf_zone_mode"]})' if cfg["use_htf_zone"] else ""
    run_btn = (f'<a class="btn" href="{run_url}" target="_blank" rel="noopener noreferrer">Run scan now &#8599;</a>'
               if run_url else "")

    panels = {
        "signals": table(sig, c_trade, "Koi naya signal nahi"),
        "live": table(live, c_live, "Koi live trade nahi"),
        "watch": table(watch, c_watch, "Koi zone paas nahi"),
        "exits": table(ext, c_trade, "Koi recent SL / Target hit nahi"),
    }
    counts = {"signals": len(sig), "live": len(live), "watch": len(watch), "exits": len(ext)}
    names = {"signals": "New Signals", "live": "Live Trades", "watch": "Watchlist", "exits": "SL / Target"}
    tabs = "".join(f'<button class="tab{" on" if k == "signals" else ""}" data-t="{k}">{names[k]} <i>{counts[k]}</i></button>'
                   for k in panels)
    body = "".join(f'<section id="p-{k}"{"" if k == "signals" else " hidden"}>{v}</section>' for k, v in panels.items())
    err_html = f'<p class="empty">Data nahi mila: {escape(", ".join(errs))}</p>' if errs else ""

    return f"""<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>Supply Demand Scanner</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--tx:#14181f;--mut:#6b7280;--bd:#e3e6ea;--buy:#0a8f55;--sell:#d33a3a;--acc:#2962ff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1218;--card:#171b23;--tx:#e6e9ef;--mut:#8b93a1;--bd:#262c37;--buy:#2ecc87;--sell:#ff6b6b;--acc:#6c9bff}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--tx);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:16px;max-width:1100px;margin-inline:auto}}
header{{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;margin-bottom:14px}}
h1{{font-size:18px;margin:0}} .sub{{color:var(--mut);font-size:12px}}
.btn{{background:var(--acc);color:#fff;text-decoration:none;padding:7px 12px;border-radius:8px;font-size:13px}}
.bar{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}}
.tab{{background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:7px 12px;cursor:pointer;font:inherit}}
.tab.on{{border-color:var(--acc);color:var(--acc)}} .tab i{{font-style:normal;color:var(--mut);margin-left:4px}}
input{{flex:1;min-width:140px;background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:7px 10px;font:inherit}}
.wrap{{overflow-x:auto;background:var(--card);border:1px solid var(--bd);border-radius:10px}}
table{{border-collapse:collapse;width:100%;white-space:nowrap}}
th,td{{padding:9px 12px;text-align:left;border-bottom:1px solid var(--bd)}}
th{{font-size:12px;color:var(--mut);font-weight:600}} tr:last-child td{{border-bottom:0}}
a{{color:var(--acc);text-decoration:none;font-weight:600}}
.b{{padding:2px 8px;border-radius:6px;font-size:12px;font-weight:700}}
.b.buy{{color:var(--buy);background:color-mix(in srgb,var(--buy) 15%,transparent)}}
.b.sell{{color:var(--sell);background:color-mix(in srgb,var(--sell) 15%,transparent)}}
.empty{{color:var(--mut);padding:18px;text-align:center;background:var(--card);border:1px solid var(--bd);border-radius:10px}}
footer{{color:var(--mut);font-size:12px;margin-top:14px}}
</style>
</head>
<body>
<header>
  <div><h1>Supply &amp; Demand Scanner</h1>
  <div class="sub">{escape(cfg["interval"])}{htf} &middot; Updated {now} &middot; {len(results)} stocks</div></div>
  {run_btn}
</header>
<div class="bar">{tabs}<input id="q" type="search" placeholder="Stock search..."></div>
{body}
{err_html}
<footer>Stock naam par click karo to TradingView chart naye tab me khulega. Page har 5 min me refresh hota hai. Ye trading advice nahi hai.</footer>
<script>
const tabs=document.querySelectorAll('.tab'),q=document.getElementById('q');
tabs.forEach(b=>b.onclick=()=>{{tabs.forEach(x=>x.classList.toggle('on',x===b));
document.querySelectorAll('section').forEach(s=>s.hidden=s.id!=='p-'+b.dataset.t);}});
q.oninput=()=>{{const v=q.value.trim().toLowerCase();
document.querySelectorAll('tbody tr').forEach(r=>r.hidden=v&&!r.cells[0].textContent.toLowerCase().includes(v));}};
</script>
</body>
</html>"""


# ───────────────────────── main ─────────────────────────
def load_symbols(path):
    syms = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.split("#")[0].strip()
            if not s:
                continue
            if "." not in s and not s.startswith("^"):
                s += ".NS"
            syms.append(s)
    return syms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--symbols")
    ap.add_argument("--interval")
    ap.add_argument("--period")
    ap.add_argument("--demo", action="store_true", help="synthetic data, no internet needed")
    args = ap.parse_args()

    cfg = dict(DEFAULTS)
    if os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if args.interval:
        cfg["interval"] = args.interval
    if args.period:
        cfg["period"] = args.period
    if args.symbols:
        cfg["symbols_file"] = args.symbols

    if args.demo:
        symbols = [f"DEMO{k}.NS" for k in range(1, 9)]
    else:
        symbols = load_symbols(cfg["symbols_file"])
    print(f"Scanning {len(symbols)} symbols | interval {cfg['interval']} | HTF zone: {cfg['use_htf_zone']}")

    def work(sym):
        if args.demo:
            df = demo_df(int(sym[4:-3]) * 7)
            htf = demo_htf(df) if cfg["use_htf_zone"] else None
            cfg["htf_interval"] = "60m"
        else:
            df = fetch(sym, cfg["interval"], cfg["period"])
            htf = fetch(sym, cfg["htf_interval"], cfg["htf_period"]) if (df is not None and cfg["use_htf_zone"]) else None
        if df is None:
            return {"symbol": sym, "error": "no data"}
        try:
            return scan_symbol(sym, df, htf, cfg)
        except Exception as e:  # noqa: BLE001
            return {"symbol": sym, "error": f"{type(e).__name__}: {e}"}

    workers = 1 if args.demo else 6
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(work, symbols))

    report, has_signal = build_report(results, cfg)
    os.makedirs("results", exist_ok=True)
    with open("results/report.md", "w", encoding="utf-8") as f:
        f.write(report)
    with open("results/signals.json", "w", encoding="utf-8") as f:
        json.dump([{k: v for k, v in r.items() if k in ("symbol", "close", "last_bar", "signals", "exits", "stats", "error")}
                   for r in results], f, indent=2, default=str)
    with open("results/index.html", "w", encoding="utf-8") as f:
        f.write(build_html(results, cfg))
    print(report)

    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(report + "\n")

    if cfg["telegram"] and has_signal and not args.demo:
        send_telegram(telegram_text(results, cfg))


if __name__ == "__main__":
    main()
