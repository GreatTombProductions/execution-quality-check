"""Compare one built month with the month before it, reporter by reporter, before publishing.

  compare_months.py 202609 202610

Prints what a reader would trip over; judges nothing. Reads data/generated/ only. Worth a look:
  gone / new        each needs a reason (a moved page, a withdrawal, a misread file)
  shift             orders or shares moved by more than 1.7x, or price improvement by 12 points
  out of range      a share above 100%, or an effective spread above half the price: usually a unit
  bracket miss      the detailed file's price-improvement share lands outside the firm's own published
                    S&P 500 / other pair: executions counted twice, or the wrong month's summary
  repeated rows     the same symbol, size and order type reported twice
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

GEN = Path(__file__).resolve().parent.parent / "data" / "generated"


def load(month, name):
    return json.loads((GEN / month / f"{name}.json").read_text())


def share(entry):
    return entry["pi"] / entry["exctd"] if entry["exctd"] else 0.0


def main(argv=None):
    before, after = (argv or sys.argv[1:])
    meta, roll, prior = load(after, "meta"), load(after, "rollup"), load(before, "rollup")
    names = {v["ric"]: v["short"] for v in meta["venues"]}
    names |= {v["ric"]: v["short"] for v in load(before, "meta")["venues"] if v["ric"] not in names}
    print(f"{before} -> {after}: {len(prior)} -> {len(roll)} reporters")
    print("withdrawn by producer:", ", ".join(w["ric"] for w in meta["producer_withdrawn"]) or "none")
    for ric in sorted(set(prior) - set(roll)):
        print(f"  gone   {ric} {names[ric]}")
    for ric in sorted(set(roll) - set(prior)):
        print(f"  new    {ric} {names[ric]}: {roll[ric]['cnt']:,} orders, {share(roll[ric]):.1%} price-improved")
    for ric in sorted(set(roll) & set(prior)):
        a, b = prior[ric], roll[ric]
        if max(a["cnt"], b["cnt"]) < 500:
            continue
        orders, shares = b["cnt"] / max(a["cnt"], 1), b["exctd"] / max(a["exctd"], 1)
        if not 0.6 < orders < 1.7 or not 0.6 < shares < 1.7 or abs(share(a) - share(b)) > 0.12:
            print(f"  shift  {ric} {names[ric]}: orders x{orders:.2f}, shares x{shares:.2f}, "
                  f"price-improved {share(a):.1%} -> {share(b):.1%}")

    fields = meta["summary_stat_fields"]
    ric_of = {v["idx"]: v["ric"] for v in meta["venues"]}
    for row in load(after, "summary")["rows"]:
        for f, v in zip(fields, row[4:]):
            if v is not None and ((f.startswith("Pct") and not -0.001 <= v <= 1.001)
                                  or (f == "AvgEffctvSprdPct" and abs(v) > 0.5)):
                print(f"  out of range  {ric_of[row[0]]} {row[1:4]} {f} = {v}")

    checked = missed = 0
    for c in load(after, "validation")["checks"]:
        if c["check"] == "family_mapping":
            market = next(r for r in c["results"] if r["summary_type"] == "M")
            for s in market["by_size"]:
                other, sp500, implied = (s["summary_pct_exctd_pi"], s["summary_pct_exctd_pi_sp500"],
                                         s["pi_share_of_executed_shares"])
                if None in (other, sp500, implied):
                    continue
                checked += 1
                if not min(other, sp500) - 0.05 <= implied <= max(other, sp500) + 0.05:
                    missed += 1
                    print(f"  bracket miss  {c['venue']} size {s['size']}: published {other:.3f} / {sp500:.3f}, detailed file gives {implied:.3f}")
        elif c["check"] == "file_integrity":
            for v in c["venues"]:
                if v["repeated_rows"] >= 100:
                    print(f"  repeated rows {v['venue']}: {v['repeated_rows']:,} "
                          f"({v['repeated_rows_same_orders_and_shares']:,} with the same orders and shares)")
    print(f"published price-improvement bracket: {checked - missed} of {checked} cells inside")


if __name__ == "__main__":
    main()
