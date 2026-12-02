"""CSVs for the Power BI dashboard, from the published snapshots (branch `snapshots`).
Run from the repo root: python powerbi/prepare.py  ->  powerbi/data/*.csv
"""
import csv, json, os, urllib.request

BASE = "https://raw.githubusercontent.com/Muhammad-Haris-3/GridCast/snapshots"
OUT = "powerbi/data"
os.makedirs(OUT, exist_ok=True)
snap = lambda n: json.load(urllib.request.urlopen(f"{BASE}/{n}.json"))["payload"]
acc, integ, cur = snap("accuracy"), snap("integrity"), snap("forecast_current")

NAMES = {"ESO_published": "National Grid ESO", "G2_gbm_v1": "Challenger (GBM)",
         "B1_seasonal_naive_q_v1": "Champion (seasonal naive)", "B0_persistence_v1": "Persistence"}
GROUPS = {"H1": ("0-3 h", 1), "H2": ("3-12 h", 2), "H3": ("12-24 h", 3), "H4": ("24-48 h", 4)}


def write(name, header, rows):
    with open(f"{OUT}/{name}", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


write("accuracy.csv", ["model", "horizon", "horizon_order", "n", "mae", "mase", "coverage_80"],
      [[NAMES[r["model_version"]], *GROUPS[r["horizon_group"]], r["n"], r["mae"], r["mase"],
        round(r["coverage_80"] * 100, 1) if r["interval_width_80"] else None] for r in acc["rows"]])
write("forecast.csv", ["target_utc", "point", "q10", "q90"],
      [[h["target_sp_start_utc"][:16].replace("T", " "), h["point_gco2_kwh"], h["q10_gco2_kwh"], h["q90_gco2_kwh"]]
       for h in cur["horizons"]])
write("months.csv", ["month", "forecasts_sealed"],
      [[s["period_month"][:7], s["row_count"]] for s in sorted(integ["seals"], key=lambda s: s["period_month"])])
write("facts.csv", ["forecasts", "scored", "captured_utc"],
      [[integ["register"]["forecasts"], acc["total_scored_points"], cur["run_at_utc"][:16]]])
print(integ["register"]["forecasts"], acc["total_scored_points"], len(cur["horizons"]), cur["run_at_utc"])
