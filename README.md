# Execution Quality Check

**August 2026 is the first published month of the amended SEC Rule 605 regime**: covered market
centers and large brokers must publish standardized, machine-readable monthly reports on
the quality of their order executions — effective and quoted spreads, price improvement, fill
behavior — for every NMS stock, in every order-size band.

The reports exist so execution quality can be **compared**. This tool does the comparison:
it downloads the published files, verifies their hashes, and presents the numbers side by side —
reporter by reporter, size band by size band, stock by stock — exactly as filed, with the
receipts and the data-quality notes attached.

**Live site:** https://greattombproductions.github.io/execution-quality-check/

## What it shows

- **Reporter comparison** — pick an order-size band, a stock universe (S&P 500 or not) and an
  order type (market / marketable limit) and read the published statistics across reporters:
  price-improvement rate, execution-at-quote rate, effective vs quoted spread, the
  effective-to-quoted ratio (EFQ), and 15-second / 1-minute realized spreads. Sort by any
  column; filter by reporter type (exchange, broker-dealer, OTC market maker, trading system)
  or find a firm by name.
- **Symbol explorer** — look up a symbol in the selected month and see covered orders,
  executed shares, price-improvement and spread statistics at each reporter that filed records
  for it, computed from the detailed per-symbol records. October 2026 has 14,800 symbols.
- **Coverage** — who has published for the selected month and who hasn't. October: 186 reporters,
  171 of 223 FINRA-registered firms. September: 188 and 171. August: 186 and 168. A firm in one
  month and not another is missing from that month, not filled in. Every other registered firm is
  listed with what was found: a statement that it had no covered orders, a page that refused or
  could not be read, or a page with no file on it.
- **Method & sources** — file receipts (SHA-256), column semantics, per-reporter unit checks,
  sanity filters, and the filing anomalies found during the build.

## Data

| Month | Reporters | Detailed rows | Summary rows |
|---|---|---|---|
| October 2026 (opens on this) | 186 | 17,032,206 | 4,321 |
| September 2026 | 188 | 18,862,044 | 4,383 |
| August 2026 | 186 | 19,151,543 | 4,498 |

October has no Cboe rows: Cboe withdrew those reports (see Notes). Each month has its own coverage
ledger. Sources:

| Source | Reporters | Notes |
|---|---|---|
| Cboe CDN | BZX, BYX, EDGA, EDGX | August and September only; withdrawn by Cboe since |
| IEX report archive | IEX | one zip: detailed .txt + summary .csv + PDF (restated 2026-09-30) |
| MIAX | MIAX Pearl | amended format replaced the legacy file on 2026-09-29 |
| MEMX report API | MEMX | one zip per file; a restated file gets a new report id |
| Nasdaq | Nasdaq, PSX, and one report filed at the NTX path | one zip each |
| Shared Download Site host (https://public.s3.com/rule605/) | NYSE group (5), 24X, 105 broker-dealers / market makers / ATSs / trading systems | `<code>YYYYMM.zip` + `.csv` + `.pdf` per reporter code |
| Firm-hosted Download Sites (the URL each firm registered with FINRA) | 66 further reporter codes | zips, nested zips, gz and plain-text files; vendor portals; found by reading each registered page, the Rule 605 page it links to, or the page after its scripts run |

Properties of the filings (documented in each month's `validation.json` and on the method page):

- **Executed shares = executed at the reporter + executed away.** Routing brokers execute almost
  nothing themselves; the plan defines price-improved shares and the spread averages over
  executions generally. Weights and shares use the total (checked for October: implied price-improvement
  share lands inside the published S&P 500 / other bracket for 878 of 878 reporter-size cells).
- **One firm lists each execution twice.** Interactive Brokers (IBBD) writes the same shares as
  executed at the firm and executed away. They are counted once, and no "executed away" share is shown.
- **Units are checked per reporter and per column.** Some filers write a percentage as 31.4 where the
  SEC layout calls for 0.314: Cboe in the EFQ column, a few vendors' files in every percentage column,
  Liquidnet in quoted spread and EFQ. Each unit is detected from the filer's own rows (EFQ against
  effective ÷ quoted; effective spread against its own dollar value ÷ midpoint) and never inherited
  from another publisher. The method page names every file that was rescaled.
- **Filing-format variety.** Four files ship data rows without a header row (the canonical
  Exhibit A column order is applied and recorded), some zips are nested, one filer writes its
  reporter code with the participant letter prepended, some write order-size codes as "0.0".
- **Nil, IOC-only and summary-less reports.** 10 October reports are a header with no rows. Reporters
  whose detailed rows are all IOC order types have an empty summary by design (the summary covers
  market and marketable-limit orders), a few published no summary at all, and
  Principal gives two different rows for each combination, so neither is shown. These appear in the
  symbol explorer and scale table but not in the comparison table.
- **Notional-field anomalies.** A subset of rows carries sentinel-like values in the notional
  column (e.g., market-order round lots at the <$250 and ≥$200k boundaries). No notional values
  are published by this tool; quantity-based statistics are unaffected. Rows that are internally
  inconsistent (effective spread > 100% of midpoint, quoted spread wider than the midpoint) are
  excluded from weighted statistics only — exclusions are counted per reporter and reported.
- **Overlap.** A broker's order that executes on an exchange can appear in both reports; do not
  sum volumes across reporters.

## How it's built

```
pipeline/fetch.py        exchange-host downloads + SHA-256 receipts + coverage probes
pipeline/harvest_s3.py   shared-host census + downloads + receipts (one directory per firm)
pipeline/harvest_firms.py firm-hosted Download Sites: link discovery, content checks, receipts
pipeline/finra_sweep.py  per-firm registered-vs-published ledger for FINRA-registered reporters
pipeline/build.py        parse detailed files (header-driven, parallel per reporter), aggregate, emit site data
pipeline/stage_early.py  exchange-host downloads for later months
pipeline/apply_restatements.py  apply files their hosts have replaced, keeping the first-filed copy
pipeline/freshness.py    re-fetch receipted filings, scratch rebuild, compare against live or historical published data
pipeline/aggregate.py    parsing + accumulation core (unit-tested)
tests/                   Python tests (aggregation, data contract, shard parity, registry) + Playwright smoke
```

Rebuild (fetches if raw files are missing, then aggregates):

The published site is this repository. Rebuild commands that download the filings live with
the source checkout; the checks below run here, with no download:

```bash
python3 -m pytest tests/test_aggregate.py tests/test_data_contract.py tests/test_reporters.py tests/test_shard_parity.py tests/test_freshness.py -q
python3 tests/run_browser_smoke.py
```

### Check whether the published values still match the filings

For a maintainer's **source checkout with the raw filing inputs and all three receipt
collections already present**, one command re-fetches the filings and the live site's data:

```bash
python3 pipeline/freshness.py --month 202608 --output /tmp/execution-quality-freshness.json
```

The site-only repository does not include the raw inputs or discovery records. Without those,
the check reports incomplete (exit 2); it cannot certify freshness from the published JSON alone.
The command uses Python 3.11+ and curl, downloads every receipted filing (not just files with
changed length/date), normalizes nested zip/gzip and headerless files, rebuilds with the same
parser in a temporary tree, and compares all symbol shards plus comparison, scale, coverage,
method and search data. It does not overwrite inputs, generated data, or the public site.

- **Exit 0:** no differences in the numeric values and metadata backing the pages.
- **Exit 1:** differences, with reporter names/codes, field paths, and before/after examples.
- **Exit 2:** incomplete — unreachable or unparseable source, missing inputs, or failed rebuild.
  This takes precedence over a clean/changed result. A previously documented absent URL
  still returning 404 is counted separately, not silently passed off as a successful download.

Every result names the month and says how many unique filing URLs it opened out of the
receipt-defined total. Locally generated empty summaries and summaries extracted from an
already-fetched zip are identified separately. An unavailable URL is not automatically a
withdrawal: a replacement on its landing page is a recode only if every row matches after
excluding the reporter-code column. Differences in container hashes alone are not changes.
Numeric comparisons are exact at published-data precision, so they can conservatively flag
changes smaller than browser rounding. Transport timestamps and container receipts are excluded
from the value comparison; receipt identities (including URLs and availability flags) are compared.
Download-vs-stored-input hashes and container-only / harvester-wrapper differences are informational
in the JSON receipt; a stored hash pins the retained input, not a claim that the host still serves
that exact container. Source-content changes are also reported even when no displayed value changes.

**Scope limit:** this checks one month's receipted filings, not whether another firm has newly
published, or whether the month picker changed. The FINRA directory, earlier sweep, shared-host
census and coverage probes remain dated evidence; they are not re-crawled. Downloads and decompressed
members are bounded to 512 MiB per filing. No schedule or promise of ongoing monitoring is implied.

To compare with a historical published revision, point `--published` at that revision's
month-data directory (rather than the live Pages baseline):

```bash
python3 pipeline/freshness.py --month 202608 --published /tmp/published-revision/data/202608
```

`pipeline/restatement_check.py` is the earlier length-only diagnostic; it is not a substitute
for this full-content check.

## Notes

- All statistics are **self-published by the venues** — not audited or verified by the SEC.
- **Corrections made on 2026-12-23.** Reading October showed that this tool had been missing or misreading
  some files. August and September were corrected at the same time:
  - 17 August and 18 September reporter codes were already public and are now included, among them
    Interactive Brokers (IBBD), Instinet, Liquidnet, Osaic and Thrivent.
  - Effective spreads in the symbol explorer for TRAJA (Raymond James) and TAGIS were 100 times too wide.
  - September's comparison rows for Tower Research (XGWD, TPMG) were its August figures, and
    September's Ally (TKNG) figures came from a file of October rows posted under the September name.
  - Firms that post "no covered orders" are listed as saying so, not as filing an old layout.
  - Files that exchanges and brokers have replaced since November were applied, including all of Nasdaq's.
- **Cboe has withdrawn its August, September and October 2026 reports.** Read on 2026-12-23, its 605 pages say: "Cboe has identified an issue affecting the accuracy of the Rule 605 reports for August, September, and October 2026, and has removed these reports from this page. Users who previously downloaded these reports should not rely on them." For August and September, the Cboe BZX, BYX, EDGA and EDGX rows here are those reports as first published, labelled on every page. October was withdrawn before this tool read it, so the four exchanges are named as withdrawn by Cboe and have no figures. The notice and captures of the four pages are kept with the source build.
- Informational only; not investment advice.
- Static site, no accounts, no tracking, no backend.
