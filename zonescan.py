#!/usr/bin/env python3
"""
Multi-timeframe Zone Scanner.
Pine indicator ka zone engine (scanner.py) har timeframe par chalta hai aur
results/data/<tf>.json likhta hai. results/index.html (site/index.html) un JSON ko padhta hai.

  python zonescan.py --tfs intraday      # 5m,10m,15m,30m,1h,2h,4h
  python zonescan.py --tfs htf           # Daily,Weekly,Monthly,Quarterly,Half Yearly,Yearly
  python zonescan.py --tfs all
  python zonescan.py --tfs "15m,Daily"
  python zonescan.py --demo --tfs 15m    # synthetic data, internet nahi chahiye
"""
import argparse
import csv
import io
import json
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import time as dtime
from functools import partial

import pandas as pd

import scanner as S

# name: (yahoo interval, period, kind, param)   kind: None | "min" (resample) | "mon" (months)
TFS = {
    "5m": ("5m", "59d", None, None),
    "10m": ("5m", "59d", "min", "10min"),
    "15m": ("15m", "59d", None, None),
    "30m": ("30m", "59d", None, None),
    "1h": ("60m", "700d", None, None),
    "2h": ("60m", "700d", "min", "120min"),
    "4h": ("60m", "700d", "min", "240min"),
    "Daily": ("1d", "5y", None, None),
    "Weekly": ("1wk", "10y", None, None),
    "Monthly": ("1mo", "max", None, None),
    "Quarterly": ("1mo", "max", "mon", 3),
    "Half Yearly": ("1mo", "max", "mon", 6),
    "Yearly": ("1mo", "max", "mon", 12),
}
GROUPS = {"intraday": ["5m", "10m", "15m", "30m", "1h", "2h", "4h"],
          "htf": ["Daily", "Weekly", "Monthly", "Quarterly", "Half Yearly", "Yearly"]}
GROUPS["all"] = GROUPS["intraday"] + GROUPS["htf"]

N500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
FNO_URL = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
INDEX_NAMES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
OUT = "results"


def fname(tf):
    return tf.lower().replace(" ", "-")


# ───────────────────────── universe ─────────────────────────
def load_universe(cfg):
    import requests
    uni = {}
    try:
        r = requests.get(N500_URL, headers=UA, timeout=30)
        r.raise_for_status()
        for row in csv.DictReader(io.StringIO(r.text)):
            sym = (row.get("Symbol") or "").strip()
            if sym:
                uni.setdefault(sym, {"n": False, "f": False})["n"] = True
    except Exception as e:  # noqa: BLE001
        print(f"Nifty500 list nahi mili: {e}", file=sys.stderr)
    try:
        r = requests.get(FNO_URL, headers=UA, timeout=30)
        r.raise_for_status()
        col = None
        for row in csv.reader(io.StringIO(r.text)):
            cells = [c.strip().upper() for c in row]
            if col is None:
                if "SYMBOL" in cells:
                    col = cells.index("SYMBOL")
                continue
            if len(row) > col:
                sym = row[col].strip()
                if sym and sym.upper() not in INDEX_NAMES and " " not in sym:
                    uni.setdefault(sym, {"n": False, "f": False})["f"] = True
    except Exception as e:  # noqa: BLE001
        print(f"F&O list nahi mili: {e}", file=sys.stderr)
    if not uni:
        print("NSE lists nahi mili, stocks.txt use ho raha hai", file=sys.stderr)
        for t in S.load_symbols(cfg["symbols_file"]):
            uni[t.rsplit(".", 1)[0]] = {"n": True, "f": False}
    return uni


# ───────────────────────── data ─────────────────────────
def download(tickers, interval, period, demo=False):
    out = {}
    if demo:
        for k, t in enumerate(tickers):
            out[t] = S.demo_df(k * 7 + 3)
        return out
    import yfinance as yf
    for k in range(0, len(tickers), 50):
        batch = tickers[k:k + 50]
        data = None
        for attempt in range(2):
            try:
                data = yf.download(batch, period=period, interval=interval, group_by="ticker",
                                   auto_adjust=False, threads=True, progress=False)
                if data is not None and not data.empty:
                    break
            except Exception as e:  # noqa: BLE001
                print(f"  batch error: {e}", file=sys.stderr)
            time.sleep(3)
        if data is None or data.empty:
            continue
        for t in batch:
            try:
                d = data[t] if isinstance(data.columns, pd.MultiIndex) else data
                d = d.dropna(subset=["Open", "High", "Low", "Close"])
                if len(d) > 30:
                    out[t] = d
            except KeyError:
                pass
        time.sleep(1)
    return out


def norm(df):
    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(S.IST)
    return df[~df.index.duplicated(keep="last")].dropna(subset=["Open", "High", "Low", "Close"])


def drop_running(df, yi):
    """Abhi chal rahi (incomplete) candle hata do."""
    now = pd.Timestamp.now(tz=S.IST)
    last = df.index[-1]
    if yi == "1d":
        if last.date() == now.date() and now.time() < dtime(15, 35):
            return df.iloc[:-1]
    elif yi == "1wk":
        same = tuple(last.isocalendar())[:2] == tuple(now.isocalendar())[:2]
        done = now.weekday() >= 5 or (now.weekday() == 4 and now.time() >= dtime(15, 35))
        if same and not done:
            return df.iloc[:-1]
    elif yi == "1mo":
        if (last.year, last.month) == (now.year, now.month):
            return df.iloc[:-1]
    else:
        mins = S.INTERVAL_MIN.get(yi, 15)
        closed_for_day = last.date() == now.date() and now.time() >= dtime(15, 30)
        if last + pd.Timedelta(minutes=mins) > now and not closed_for_day:
            return df.iloc[:-1]
    return df


AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}


def resample_intraday(df, rule, base_min):
    expected = int(pd.Timedelta(rule).total_seconds() / 60 // base_min)
    parts = []
    for _, g in df.groupby(df.index.date):
        r = g.resample(rule, origin="start").agg(AGG)
        r["n"] = g["Close"].resample(rule, origin="start").count()
        parts.append(r[r["n"] > 0])
    out = pd.concat(parts)
    now = pd.Timestamp.now(tz=S.IST)
    if out["n"].iloc[-1] < expected and out.index[-1].date() == now.date() and now.time() < dtime(15, 30):
        out = out.iloc[:-1]
    return out.drop(columns="n")


def resample_months(df, months):
    key = (df.index.year * 12 + df.index.month - 1) // months
    g = df.groupby(key)
    out = g.agg(AGG)
    out.index = pd.DatetimeIndex([d.index[0] for _, d in g])
    now = pd.Timestamp.now(tz=S.IST)
    if len(out) and key[-1] == (now.year * 12 + now.month - 1) // months:
        out = out.iloc[:-1]  # current (running) period
    return out


def prep(raw, tf):
    yi, _, kind, param = TFS[tf]
    cmp = float(raw["Close"].iloc[-1])
    df = drop_running(norm(raw), yi)
    if kind == "min":
        df = resample_intraday(df, param, S.INTERVAL_MIN.get(yi, 5))
    elif kind == "mon":
        df = resample_months(df, param)
    return df, cmp


# ───────────────────────── analysis ─────────────────────────
def analyze(item, cfg):
    sym, df, cmp = item
    try:
        df = df.tail(cfg["max_bars"])
        if len(df) < 30:
            return None
        res = S.simulate(df, cfg, None)
    except Exception:  # noqa: BLE001
        return None
    n = len(df)
    lo, hi = float(df["Low"].iloc[-1]), float(df["High"].iloc[-1])
    zs = []
    for z in res["zones"]:
        dem, top, bot = z["demand"], z["top"], z["bottom"]
        z_out = {"d": 1 if dem else 0, "p": z["pattern"], "t": round(top, 2), "b": round(bot, 2),
                 "a": n - 1 - z["created"]}
        if z["tested"]:
            if z["closed"] or n - 1 - z["entry_bar"] >= cfg["react_bars"]:
                continue
            z_out.update(st="i", ds=0, e=round(z["entry"], 2), s=round(z["sl"], 2), g=round(z["tp"], 2))
        elif (lo <= top and hi >= bot) or (bot <= cmp <= top):
            z_out.update(st="i", ds=0)
        else:
            dist = ((cmp - top) if dem else (bot - cmp)) / cmp * 100
            if dist < 0 or dist > cfg["approach_pct"]:
                continue
            z_out.update(st="a", ds=round(dist, 2))
        zs.append(z_out)
    if not zs:
        return None
    return {"s": sym.rsplit(".", 1)[0], "c": round(cmp, 2), "t": str(df.index[-1]).replace(" ", "T"), "z": zs}


def run_tf(tf, raws, uni, cfg, workers):
    items = []
    for sym, raw in raws.items():
        try:
            df, cmp = prep(raw, tf)
        except Exception as e:  # noqa: BLE001
            print(f"  [{sym}] {tf} prep error: {e}", file=sys.stderr)
            continue
        if df is not None and len(df) > 30:
            items.append((sym, df, cmp))
    if workers > 1 and len(items) > 20:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            res = list(ex.map(partial(analyze, cfg=cfg), items, chunksize=8))
    else:
        res = [analyze(it, cfg) for it in items]
    stocks = []
    for r in res:
        if r:
            u = uni.get(r["s"], {})
            r["n"], r["f"] = int(bool(u.get("n"))), int(bool(u.get("f")))
            stocks.append(r)
    last = max((it[1].index[-1] for it in items), default=None)
    return {"tf": tf, "updated": pd.Timestamp.now(tz=S.IST).isoformat(),
            "last_bar": str(last).replace(" ", "T") if last is not None else None,
            "scanned": len(items), "stocks": stocks}


# ───────────────────────── main ─────────────────────────
def carry_over(tf):
    """Is run me scan nahi hue timeframe ka purana data live site se utha lo."""
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if not repo or "/" not in repo:
        return
    import requests
    owner, name = repo.split("/", 1)
    url = f"https://{owner}.github.io/{name}/data/{fname(tf)}.json"
    try:
        r = requests.get(url, timeout=20)
        if r.ok:
            with open(f"{OUT}/data/{fname(tf)}.json", "w", encoding="utf-8") as f:
                f.write(r.text)
    except Exception as e:  # noqa: BLE001
        print(f"carry-over {tf}: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--tfs", default="intraday")
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()

    cfg = dict(S.DEFAULTS)
    cfg.update({"approach_pct": 2.0, "max_bars": 800, "react_bars": 3})
    if os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as f:
            cfg.update(json.load(f))
    # zone scanner: trend/trade-limit filters band, taaki saare valid zones dikhein
    cfg.update(use_htf_zone=False, use_ema_filter=False, one_trade_at_a_time=False, remove_zone_on_ema_fail=False)

    wanted = []
    for part in args.tfs.split(","):
        part = part.strip()
        wanted += GROUPS.get(part.lower(), [part])
    bad = [t for t in wanted if t not in TFS]
    if bad:
        sys.exit(f"Unknown timeframe: {bad}. Options: {list(TFS)}")

    os.makedirs(f"{OUT}/data", exist_ok=True)
    uni = {f"DEMO{k}": {"n": True, "f": k % 2 == 0} for k in range(1, 9)} if args.demo else load_universe(cfg)
    tickers = [f"{s}" if args.demo else f"{s}.NS" for s in uni]
    print(f"Universe: {len(tickers)} stocks | timeframes: {wanted}")

    # ek yahoo interval ek hi baar download (5m -> 5m+10m, 60m -> 1h+2h+4h, 1mo -> monthly..yearly)
    by_src = {}
    for tf in wanted:
        by_src.setdefault((TFS[tf][0], TFS[tf][1]), []).append(tf)
    for (yi, per), tf_list in by_src.items():
        print(f"Download {yi} / {per} for {tf_list} ...")
        raws = download(tickers, yi, per, args.demo)
        print(f"  got {len(raws)} stocks")
        for tf in tf_list:
            data = run_tf(tf, raws, uni, cfg, args.workers)
            with open(f"{OUT}/data/{fname(tf)}.json", "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            print(f"  {tf}: scanned {data['scanned']}, stocks with zones {len(data['stocks'])}")

    for tf in GROUPS["all"]:
        if tf not in wanted and not os.path.exists(f"{OUT}/data/{fname(tf)}.json"):
            carry_over(tf)

    meta = {"generated": pd.Timestamp.now(tz=S.IST).isoformat(), "approach_pct": cfg["approach_pct"], "tfs": []}
    for tf in GROUPS["all"]:
        p = f"{OUT}/data/{fname(tf)}.json"
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            meta["tfs"].append({"name": tf, "file": fname(tf), "updated": d.get("updated"),
                                "last_bar": d.get("last_bar"), "scanned": d.get("scanned", 0)})
        else:
            meta["tfs"].append({"name": tf, "file": fname(tf), "updated": None, "scanned": 0})
    with open(f"{OUT}/data/meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f)

    site = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site", "index.html")
    shutil.copy(site, f"{OUT}/index.html")
    print("Done -> results/index.html")


if __name__ == "__main__":
    main()
