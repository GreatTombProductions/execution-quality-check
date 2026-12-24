"""Data-contract tests: verify the generated static dataset against the shapes the
frontend depends on. Run after pipeline/build.py."""
import json
import sys
import zipfile
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "pipeline"))
from build import shard_id  # noqa: E402

# Floors are per published month. A later month adds its own entry; it does not
# inherit August's counts.
FLOORS = {
    "202608": {"venues": 180, "symbols": 14000, "detailed_rows": 17000000, "summary_rows": 4000, "reporters": 200, "dirs": 70},
    "202609": {"venues": 180, "symbols": 14000, "detailed_rows": 17000000, "summary_rows": 4000, "reporters": 200, "dirs": 80},
    "202610": {"venues": 180, "symbols": 14000, "detailed_rows": 16500000, "summary_rows": 4000, "reporters": 200, "dirs": 80},
}
CBOE = {"BATS", "BYXX", "EDGJ", "EDGK"}


def month_root(month):
    """Source tree keeps data/generated/<month>/. The published tree serves data/<month>/."""
    for candidate in (PROJECT / "data" / "generated" / month, PROJECT / "data" / month):
        if (candidate / "meta.json").exists():
            return candidate
    pytest.skip(f"{month} not built")


def published_months():
    for p in (PROJECT / "data" / "generated" / "months.json", PROJECT / "data" / "months.json"):
        if p.exists():
            return [m["id"] for m in json.loads(p.read_text())["months"] if m["published"]]
    return sorted(FLOORS)


@pytest.fixture(params=published_months())
def load(request):
    root = month_root(request.param)
    return lambda name: json.loads((root / name).read_text())


def test_every_published_month_has_floors():
    assert set(published_months()) <= set(FLOORS)


def test_nested_zip_detailed_member_is_the_known_shape(tmp_path):
    from build import open_detailed_stream
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("IEXG202609.txt", "DsgntParticipant|RprtEntityCd\n")
    outer = tmp_path / "detailed.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.write(inner, "IEXG202609.zip")
        zf.writestr("IEXG202609.csv", "RprtEntityCd\n")
    zf, member = open_detailed_stream(outer)
    try:
        assert member.readline().startswith(b"DsgntParticipant")
    finally:
        zf.close()


def test_unseen_zip_layout_fails_closed(tmp_path):
    from build import open_detailed_stream
    outer = tmp_path / "detailed.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("notes.pdf", b"%PDF")
        zf.writestr("a.zip", b"not-a-zip")
        zf.writestr("b.zip", b"also-not")
    with pytest.raises(RuntimeError):
        open_detailed_stream(outer)


def test_meta_contract(load):
    meta = load("meta.json")
    assert meta["month"] in FLOORS
    floor = FLOORS[meta["month"]]
    n_venues = len(meta["venues"])
    assert n_venues >= floor["venues"]
    assert meta["counts"]["venues"] == n_venues
    assert len({v["ric"] for v in meta["venues"]}) == n_venues     # reporter codes are unique
    assert [v["idx"] for v in meta["venues"]] == list(range(n_venues))
    assert len(meta["sizes"]) == 8
    assert meta["summary_stat_fields"][0] == "AvgOrderQty"
    assert meta["counts"]["symbols"] > floor["symbols"]
    assert meta["counts"]["detailed_rows"] > floor["detailed_rows"]
    for v in meta["venues"]:
        assert v["kind"] in ("exchange", "broker-dealer", "otc-market-maker", "ats",
                             "single-dealer-system", "exchange-market-maker", "other")
        assert v["participant"]
        assert v["nil_report"] == (v["detailed_rows"] == 0)
    recs = meta["receipts"]["files"]
    assert len(recs) == 2 * n_venues          # detailed + summary per venue
    assert all(r.get("sha256") for r in recs)


def test_summary_contract(load):
    meta = load("meta.json")
    n_venues = len(meta["venues"])
    d = load("summary.json")
    rows = d["rows"]
    assert len(rows) >= FLOORS[meta["month"]]["summary_rows"]
    for r in rows:
        assert len(r) == 4 + 12 + 1          # venue, sp500, size, type + 12 stats + flags
        assert 0 <= r[0] < n_venues
        assert r[1] in ("N", "Y")
        assert isinstance(r[-1], int)
    keys = [tuple(r[:4]) for r in rows]
    assert len(keys) == len(set(keys))       # one published answer per combination, or none


def test_symbol_shards_contract(load):
    a = load(f"symbols/{shard_id('AAL')}.json")
    assert "AAL" in a
    rec = a["AAL"]
    assert len(rec) >= 20                       # most reporters cover a large-cap symbol
    # every symbol sits in the shard its id names
    import random
    names = sorted(a)
    for sym in random.Random(7).sample(names, min(50, len(names))):
        assert shard_id(sym) == shard_id(sym.upper())
    for ric in rec:
        sizes = rec[ric]["s"]
        assert isinstance(sizes, list) and len(sizes) >= 1
        for row in sizes:
            assert len(row) == 6
            assert isinstance(row[0], str)          # size code
            assert row[1] >= 0 and row[2] >= 0
        assert len(rec[ric]["a"]) == 5
    # every referenced size code must be a known bucket
    meta = load("meta.json")
    known = {c for c, _l in meta["sizes"]}
    for ric in rec:
        for row in rec[ric]["s"]:
            assert row[0] in known


def test_search_index_contract(load):
    meta = load("meta.json")
    d = load("search_index.json")
    assert len(d["venues"]) == len(meta["venues"])
    assert len(d["venues"]) >= 100
    assert len(d["rows"]) > 10000
    n = len(meta["venues"])
    for r in d["rows"][:500]:
        assert len(r) == 6
        assert isinstance(r[0], str) and isinstance(r[1], list) and r[1]
        assert all(isinstance(i, int) and 0 <= i < n for i in r[1])
        assert r[1] == sorted(set(r[1]))


def test_coverage_contract(load):
    d = load("coverage.json")
    meta = load("meta.json")
    # every exchange group is listed, wherever its files are hosted
    orgs = " | ".join(e["org"] for e in d["entries"])
    for name in ("Cboe", "IEX", "MIAX", "MEMX", "Nasdaq", "NYSE", "24X", "LTSE", "FINRA"):
        assert name in orgs, (name, orgs)
    statuses = {e["status"] for e in d["entries"]}
    assert "live_amended" in statuses
    assert d["month"] == meta["month"]
    reps = d["reporters"]
    assert len(reps) >= FLOORS[meta["month"]]["reporters"]   # FINRA-registered reporters
    assert len({r["ric"] for r in reps}) == len(reps)
    assert sum(d["reporter_counts"].values()) == len(reps)
    live_rics = {v["ric"] for v in meta["venues"]}
    for r in reps:
        in_build = r["ric"] in live_rics or r.get("filed_as") in live_rics   # filed_as: code filed with a prefix
        assert (r["status"] == "live_amended") == in_build                  # ledger agrees with the build
        assert r["status"] in ("live_amended", "registered_only", "surface_unresolved", "legacy_only",
                               "published_legacy", "published_pdf_only", "no_covered_orders")
        if r["status"] != "live_amended":
            assert r["note"]                                 # every gap says what was (not) checked
    census = d["census"]["shared_host_public_s3_com"]
    assert census[f"directories_with_{meta['month']}"] >= FLOORS[meta["month"]]["dirs"]


def test_validation_contract(load):
    d = load("validation.json")
    meta = load("meta.json")
    checks = {c["check"] for c in d["checks"]}
    assert "efq_normalization" in checks
    assert "data_quality_findings" in checks
    assert "family_mapping" in checks
    efq = [c for c in d["checks"] if c["check"] == "efq_normalization"][0]
    for v in efq["venues"]:
        # the raw ratio must be close to 100 (percent-points) for every normalized reporter
        if v["median"] is not None:               # files without a summary have no independent ratio
            assert 99.0 <= v["median"] <= 101.0
    scan = efq["convention_scan"]
    assert {v["convention"] for v in scan} <= {"fraction", "percent_points", "unverifiable"}
    # detailed-row detection and the independent summary ratio never disagree
    assert not [v["venue"] for v in scan if v["summary_agrees"] is False]
    for v in scan:
        if v["convention"] == "fraction" and v["summary_ratio_median"] is not None:
            # Kestra and Principal average the ratio instead of dividing the averages, so theirs sits near 1,
            # not on it. A unit mistake is a factor of 100.
            assert 0.3 <= v["summary_ratio_median"] <= 3, v
    pp = {v["venue"] for v in scan if v["convention"] == "percent_points"}
    assert CBOE & {v["ric"] for v in meta["venues"]} <= pp      # Cboe where it has rows; some vendors' files too
    for v in scan:
        if v["basis"] == "row_spread_ratio":
            # row-level EFQ / (effective$ / quoted$): ~1 for fractions, ~100 for percent-points, nothing between
            m = v["row_ratio_median"]
            assert (m > 10) == (v["convention"] == "percent_points"), v
            assert m < 3 or m > 30, v
    integ = [c for c in d["checks"] if c["check"] == "file_integrity"][0]
    for v in integ["venues"]:
        assert not v["rows_with_other_ric"], v
    # after normalization a share of executed quantity is a fraction, in every month and for every reporter
    names = meta["summary_stat_fields"]
    for row in load("summary.json")["rows"]:
        assert row[2] and row[3], row                          # no blank size or order type reaches the pickers
        for f in ("PctExctdAtQuotOrBetter", "PctExctdPI"):
            v = row[4 + names.index(f)]
            assert v is None or -0.001 <= v <= 1.001, (row[:4], f, v)


def test_own_away_never_counted_twice(load):
    """Interactive Brokers (IBBD) writes each execution in both columns. Summed, it had executed
    more shares than its customers ordered."""
    units = [c for c in load("validation.json")["checks"] if c["check"] == "column_units"][0]
    rollup = load("rollup.json")
    twice = {v["venue"] for v in units["listed_twice"]}
    assert "IBBD" in twice
    for ric in twice:
        assert rollup[ric]["own"] is None and rollup[ric]["exctd"] <= rollup[ric]["qty"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_recoded_reporters_shown_once(load):
    """A filer that moved its file to a new reporter code appears once, under the new code,
    and every receipt names a code that is actually a venue in this build."""
    meta = load("meta.json")
    venues = {v["ric"] for v in meta["venues"]}
    for r in meta.get("recoded", []):
        assert r["to_ric"] in venues
        assert r["from_ric"] not in venues
    receipt_rics = {f["ric"] for f in meta["receipts"]["files"]}
    assert receipt_rics <= venues
    cov = load("coverage.json")
    for r in meta.get("recoded", []):
        rows = [x for x in cov["reporters"] if x["ric"] in (r["to_ric"], r["from_ric"])]
        assert len(rows) == 1 and rows[0]["status"] == "live_amended"


@pytest.mark.parametrize("month", ["202608", "202609", "202610"])
def test_cboe_notice_labels_its_rows(month):
    """Cboe said (read 2026-12-23) not to rely on its August-October 2026 files. August and September
    were read before that and stay, labelled. October was already gone, so Cboe is named as having withdrawn it."""
    root = month_root(month)
    meta = json.loads((root / "meta.json").read_text())
    notices = meta["producer_notices"]
    assert [n["producer"] for n in notices] == ["Cboe"]
    assert "should not rely on them" in notices[0]["quote"]
    by_ric = {v["ric"]: v for v in meta["venues"]}
    withdrawn = {w["ric"]: w for w in meta["producer_withdrawn"]}
    assert (set(by_ric) & CBOE) | set(withdrawn) == CBOE
    assert not set(by_ric) & set(withdrawn)
    for ric in CBOE & set(by_ric):
        assert by_ric[ric]["producer_notice"].startswith("Cboe says not to rely")
    entry = [e for e in json.loads((root / "coverage.json").read_text())["entries"] if e["org"].startswith("Cboe")]
    assert len(entry) == 1
    if withdrawn:
        assert entry[0]["status"] == "withdrawn_by_producer" and entry[0]["producer"] == "Cboe"
        assert "Cboe withdrew" in entry[0]["evidence"] and "inputs" not in entry[0]["evidence"]
    else:
        assert entry[0]["status"] == "live_amended"
    assert all(v.get("producer_notice") is None for r, v in by_ric.items() if r not in CBOE)
