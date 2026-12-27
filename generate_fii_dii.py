import datetime
import io
import json
import os
import time
import pandas as pd
import requests

HISTORY_FILE = "participant_oi_history.json"
OUTPUT_FILE = "participant_oi_data.json"
BACKFILL_DAYS = 730  # ~2 years on initial run; increase to 1825 for 5 years
PARTICIPANTS = ["FII", "DII", "Pro", "Client"]
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

NSE_URLS = [
    "https://archives.nseindia.com/content/nsccl/fao_participant_oi_{date}.csv",
    "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{date}.csv",
]


def make_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/csv,application/octet-stream,*/*",
        "Referer": "https://www.nseindia.com/",
    })
    try:
        session.get("https://www.nseindia.com", timeout=10)
    except requests.RequestException:
        pass
    return session


def fetch_day(session, dt):
    date_str = dt.strftime("%d%m%Y")
    for template in NSE_URLS:
        url = template.format(date=date_str)
        try:
            resp = session.get(url, timeout=12)
            if resp.status_code != 200 or "<html" in resp.text[:300].lower():
                continue

            first_line = resp.text.splitlines()[0] if resp.text else ""
            skip_rows = 0 if "Client Type" in first_line else 1

            df = pd.read_csv(io.StringIO(resp.text), skiprows=skip_rows)
            df.columns = df.columns.str.strip()
            if "Client Type" not in df.columns:
                continue

            df["Client Type"] = df["Client Type"].astype(str).str.strip()
            day_record = {}

            for p in PARTICIPANTS:
                row = df[df["Client Type"].str.upper() == p.upper()]
                if row.empty:
                    continue
                long_c = int(float(row["Future Index Long"].iloc[0]))
                short_c = int(float(row["Future Index Short"].iloc[0]))
                total = long_c + short_c
                long_pct = round((long_c / total) * 100.0, 1) if total > 0 else 0.0
                short_pct = round(100.0 - long_pct, 1) if total > 0 else 0.0

                day_record[p] = {
                    "long": long_c,
                    "short": short_c,
                    "net": long_c - short_c,
                    "longPct": long_pct,
                    "shortPct": short_pct,
                }

            if len(day_record) == len(PARTICIPANTS):
                return day_record
        except Exception:
            continue
    return None


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r") as f:
            return json.load(f)
    return {}


def build_summary(history):
    sorted_dates = sorted(history.keys())
    if not sorted_dates:
        raise RuntimeError("No participant OI history available.")

    # Last 5 operational trading sessions, newest first
    recent_dates = sorted_dates[-5:][::-1]
    recent = []
    for d in recent_dates:
        prev_idx = sorted_dates.index(d) - 1
        prev_day = history[sorted_dates[prev_idx]] if prev_idx >= 0 else None
        entry = {"date": d, "participants": {}}
        for p in PARTICIPANTS:
            cur = history[d][p]
            net_chg = cur["net"] - prev_day[p]["net"] if prev_day else 0
            entry["participants"][p] = {**cur, "netChg": net_chg}
        recent.append(entry)

    # Historical Min & Max for both Long and Short (contracts and %)
    ranges = {}
    for p in PARTICIPANTS:
        series = [(d, history[d][p]) for d in sorted_dates if p in history[d]]

        min_long_d, min_long_v = min(series, key=lambda x: x[1]["long"])
        max_long_d, max_long_v = max(series, key=lambda x: x[1]["long"])
        min_short_d, min_short_v = min(series, key=lambda x: x[1]["short"])
        max_short_d, max_short_v = max(series, key=lambda x: x[1]["short"])

        min_net_d, min_net_v = min(series, key=lambda x: x[1]["net"])
        max_net_d, max_net_v = max(series, key=lambda x: x[1]["net"])

        min_lpct_d, min_lpct_v = min(series, key=lambda x: x[1]["longPct"])
        max_lpct_d, max_lpct_v = max(series, key=lambda x: x[1]["longPct"])
        min_spct_d, min_spct_v = min(series, key=lambda x: x[1]["shortPct"])
        max_spct_d, max_spct_v = max(series, key=lambda x: x[1]["shortPct"])

        ranges[p] = {
            "minLong": {"val": min_long_v["long"], "date": min_long_d},
            "maxLong": {"val": max_long_v["long"], "date": max_long_d},
            "minShort": {"val": min_short_v["short"], "date": min_short_d},
            "maxShort": {"val": max_short_v["short"], "date": max_short_d},
            "maxNetLong": {"val": max_net_v["net"], "date": max_net_d},
            "maxNetShort": {"val": min_net_v["net"], "date": min_net_d},
            "minLongPct": {"val": min_lpct_v["longPct"], "date": min_lpct_d},
            "maxLongPct": {"val": max_lpct_v["longPct"], "date": max_lpct_d},
            "minShortPct": {"val": min_spct_v["shortPct"], "date": min_spct_d},
            "maxShortPct": {"val": max_spct_v["shortPct"], "date": max_spct_d},
        }

    return {
        "lastUpdated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "latestDate": sorted_dates[-1],
        "historyFrom": sorted_dates[0],
        "totalSessions": len(sorted_dates),
        "recent": recent,
        "ranges": ranges,
    }


def main():
    history = load_history()
    today = datetime.datetime.now(IST).date()

    if history:
        last_saved = datetime.date.fromisoformat(max(history.keys()))
        start_dt = last_saved + datetime.timedelta(days=1)
    else:
        start_dt = today - datetime.timedelta(days=BACKFILL_DAYS)

    session = make_session()
    cur_dt = start_dt
    fetched = 0

    while cur_dt <= today:
        if cur_dt.weekday() < 5:  # Skip weekends
            iso = cur_dt.isoformat()
            if iso not in history:
                rec = fetch_day(session, cur_dt)
                if rec:
                    history[iso] = rec
                    fetched += 1
                    print(f"[OK] {iso}", flush=True)
                time.sleep(0.35)
        cur_dt += datetime.timedelta(days=1)

    if not history:
        print("Warning: No participant OI data fetched from NSE; skipping write.", flush=True)
        return

    # Always rebuild OUTPUT_FILE so schema updates (e.g. minLong/minShort) apply immediately
    if fetched > 0 or not os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "w") as f:
            json.dump(history, f, separators=(",", ":"))

    summary = build_summary(history)
    with open(OUTPUT_FILE, "w") as f:
        json.dump(summary, f, indent=2)
    print(f"Saved {len(history)} total sessions ({fetched} new).", flush=True)


if __name__ == "__main__":
    main()
