"""Registry sanity: unique reporter codes, usable URLs, harvested roster agrees with the receipts."""
import json
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "pipeline"))
import reporters  # noqa: E402


def test_live_registry_unique_and_complete():
    rics = [r["ric"] for r in reporters.LIVE]
    assert len(rics) == len(set(rics))
    for r in reporters.LIVE:
        for k in ("name", "short", "org", "kind", "detailed_url", "summary_url", "link_site"):
            assert r.get(k), (r["ric"], k)
        assert r["efq_percent_points"] in (True, False)


def test_percent_point_reporters_are_exactly_cboe():
    pp = {r["ric"] for r in reporters._exchanges_for("202608") if r["efq_percent_points"]}
    assert pp == {"BATS", "BYXX", "EDGJ", "EDGK"}


def test_month_flag_is_not_a_firm_filter():
    import harvest_firms
    assert harvest_firms.firm_filter(["--month", "202609"]) == set()
    assert harvest_firms.firm_filter(["--month", "202609", "HOOD"]) == {"HOOD"}


@pytest.fixture
def firms(monkeypatch):
    import harvest_firms
    monkeypatch.setattr(harvest_firms, "MONTH", "202610")
    return harvest_firms


HEADER = "|".join(["DsgntParticipant", "RprtEntityCd", "RptDate", "Symbol", "LotSizeFlag", "OrderSize", "OrderType"]
                  + [f"F{i}" for i in range(48)])
ROW = "|".join(["T", "TLQNT", "202610", "EVR", "ROUND", "200000", "MXXNN"] + ["1"] * 48)


def test_rows_ending_in_a_separator_are_read(firms):
    """Liquidnet ends every row with '|'. That was read as a 56th field and the filing as unreadable, for two months."""
    got = firms.describe_rows(HEADER, ROW + "|")
    assert got["kind"] == "detailed" and got["ric"] == "TLQNT"


def test_file_for_another_month_is_refused(firms):
    assert firms.describe_rows(HEADER, ROW.replace("202610", "202609"))["kind"] == "wrong_month"
    summary = b"DsgntParticipant,RprtEntityCd,RptDate,Sp500,OrderSize,OrderType,AvgEFQPct\nT,XGWD,202609,N,0,M,1\n"
    assert firms._summary_info(summary)["kind"] == "wrong_month"


def test_no_covered_orders_is_a_statement_not_a_legacy_layout(firms):
    for text in ("No Covered Orders", "Zero Covered Orders\n", "king - No covered orders for period: 202610\n"):
        assert firms.describe_rows(text, "")["kind"] == "nil_statement"
    page = "<td>November 2026</td><td>SUFI had no covered orders</td><td>October 2026</td><td>SUFI had no covered orders under</td>"
    assert firms.page_nil_statement(page).startswith("October 2026")
    assert firms.page_nil_statement("<td>October 2026</td><td>file</td><td>September 2026</td><td>no covered orders</td>") is None


def test_links_named_only_in_their_text(firms):
    html = '<a href="/documents/october-2026-data-file-zip">October 2026 Data File (.zip)</a><a href="/q">October 2026 Rule 606</a>'
    assert firms.text_links(firms.anchors(html, "https://x.test/")) == ["https://x.test/documents/october-2026-data-file-zip"]
    more = firms.anchors('<a href="/disclosures/605-reports">Execution reports</a>', "https://x.test/disclosures")
    assert firms.follow_links(more, "https://x.test/disclosures") == ["https://x.test/disclosures/605-reports"]


def test_stray_spaces_in_a_registered_address(firms):
    assert firms.clean_url("https://x.test/interchange-clearing- llc/rule-605 ") == "https://x.test/interchange-clearing-llc/rule-605"


def test_harvest_roster_matches_receipts():
    path = PROJECT / "data" / "raw" / reporters.MONTH / "harvest-receipts.json"
    if not path.exists():
        import pytest
        pytest.skip("harvest receipts live with the source build, not the published site")
    h = json.loads(path.read_text())
    harvested = {f["ric"] for f in h["files"] if f["ok"]}
    live_h = {r["ric"] for r in reporters.LIVE if r.get("harvested")}
    curated = {r["ric"] for r in reporters.LIVE if not r.get("harvested")}
    assert live_h | curated >= harvested
