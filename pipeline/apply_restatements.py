"""Apply files that changed on their host after this tool first read them.

  freshness.py --month 202609 --output /tmp/f.json          finds them, changes nothing
  apply_restatements.py --month 202609 --from /tmp/f.json   applies every content change it found
  apply_restatements.py --month 202609 --at TKNG detailed https://...    one file, at the address given
  apply_restatements.py --month 202609 --no-summary XGWD "reason"        a summary that is not this month's

First-filed bytes are copied to data/raw/<month>/first-filed/ before anything is replaced and are never
overwritten there. A file whose rows are the same under a new address only gets its address updated.
Rows for another month or another reporter code are refused. Every replacement is written to
restatement-ledger.json, which is what the pages read. Rebuild with `build.py --month M --restamp` after.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import freshness as f  # noqa: E402

PROJECT = Path(__file__).resolve().parent.parent
EMPTY_SUMMARY = ("DsgntParticipant,RprtEntityCd,RptDate,Sp500,OrderSize,OrderType,AvgOrderQty,AvgOrderSize,"
                 "ExctdOrderMidPtAvg,PctExctdAtQuotOrBetter,PctExctdPI,WghtdAvgPctPI,AvgEffctvSprdPct,"
                 "AvgPctQuotSprd,AvgEFQPct,AvgRealSprdPct15sec,AvgRealSprdPct1min,WghtdAvgExctnTime\n")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download(url, dest):
    """Bytes at `url` and the host's Last-Modified."""
    hdr = dest.with_suffix(".hdr")
    r = subprocess.run(["curl", "-sSL", "--proto", "=https,http", "--max-time", "600", "-A", "curl/8.5.0",
                        "-D", str(hdr), "-o", str(dest), "-w", "%{http_code}", url], capture_output=True, text=True)
    if r.stdout.strip() != "200" or not dest.exists() or not dest.stat().st_size:
        raise SystemExit(f"{url}: HTTP {r.stdout.strip()}; {r.stderr.strip()[:200]}")
    modified = None
    for line in hdr.read_text(errors="replace").splitlines():
        if line.lower().startswith("last-modified:"):
            modified = line.split(":", 1)[1].strip()
    return modified


def plain_zip(path):
    """True when the build can read this container as it was served."""
    if path.read_bytes()[:2] != b"PK":
        return False
    with zipfile.ZipFile(path) as z:
        return any(n.lower().endswith((".txt", ".dat")) for n in z.namelist())


class Month:
    def __init__(self, project, month):
        self.month = month
        self.raw = project / "data" / "raw" / month
        self.docs = {n: f.read(self.raw / n) for n in f.RECEIPTS if (self.raw / n).exists()}
        p = self.raw / "restatement-ledger.json"
        self.ledger = f.read(p) if p.exists() else {"month": month, "replaced": []}
        self.now = now_iso()
        self.header = f.conformant_header(self.raw)

    def receipt(self, ric, kind):
        for name, doc in self.docs.items():
            for rec in doc["files"]:
                if rec["ric"] == ric and rec["kind"] == kind:
                    return rec
        raise SystemExit(f"no receipt for {ric} {kind}")

    def replace(self, ric, kind, url, downloads, expect_sha=None):
        rec = self.receipt(ric, kind)
        got = downloads / f"{ric}-{kind}"
        modified = download(url, got)
        if expect_sha and sha256(got) != expect_sha:
            raise SystemExit(f"{ric} {kind}: the host served different bytes than the freshness check saw; run it again")
        data, _, codes = f.payload(got, kind, self.header, self.month)
        if codes - {ric}:
            raise SystemExit(f"{ric} {kind}: file carries codes {sorted(codes)}")
        path = f.filing_path(self.raw, rec)
        try:
            old = f.payload(path, kind, self.header, self.month)[0]
        except ValueError as exc:              # e.g. the copy in hand is dated for another month
            old = None
            print(f"[restate] {ric} {kind}: stored copy is not a {self.month} file ({exc})")
        if old is not None and f.content_hash(old, kind) == f.content_hash(data, kind):
            if rec.get("url") != url:
                rec.update(url=url, relocated_at=self.now)
                print(f"[restate] {ric} {kind}: same rows at a new address")
            else:
                print(f"[restate] {ric} {kind}: same rows; nothing to do")
            return
        prior = self._keep_first_filed(ric, path)
        if kind == "detailed" and plain_zip(got):
            shutil.copy2(got, path)
        else:
            f.install(path, data, kind)
        self._record(rec, path, prior, url=url, last_modified=modified, download_sha256=sha256(got))
        n_old = "?" if old is None else old.decode().count("\n")
        print(f"[restate] {ric} {kind}: {n_old} -> {data.decode().count(chr(10))} rows")

    def no_summary(self, ric, reason):
        rec = self.receipt(ric, "summary")
        path = f.filing_path(self.raw, rec)
        prior = self._keep_first_filed(ric, path)
        path.write_text(EMPTY_SUMMARY)
        self._record(rec, path, prior, url=None, last_modified=None, download_sha256=None)
        rec["note"] = f"no summary file located; empty summary written ({reason})"
        self.ledger["replaced"][-1]["note"] = reason
        print(f"[restate] {ric} summary: removed ({reason})")

    def _keep_first_filed(self, ric, path):
        kept = self.raw / "first-filed" / ric / path.name
        if not kept.exists():
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, kept)
        return {"prior_sha256": sha256(path), "prior_bytes": path.stat().st_size}

    def _record(self, rec, path, prior, url, last_modified, download_sha256):
        row = {"ric": rec["ric"], "kind": rec["kind"], "url": url, **prior, "prior_url": rec.get("url"),
               "prior_fetched_at": rec.get("fetched_at"), "new_sha256": sha256(path), "new_bytes": path.stat().st_size,
               "new_last_modified": last_modified, "fetched_at": self.now, "download_sha256": download_sha256}
        rec.update(url=url, bytes=row["new_bytes"], sha256=row["new_sha256"], fetched_at=self.now,
                   last_modified=last_modified, restated=True)
        self.ledger.setdefault("replaced", []).append(row)

    def save(self, checked_at=None, unread=None):
        if checked_at:
            self.ledger["files_as_of"] = self.ledger["recheck_checked_at"] = checked_at
        if unread is not None:
            self.ledger["recheck_incomplete"] = unread
            f.write(self.raw / "recheck-exceptions.json", {"checked_at": checked_at, "entries": [
                {k: g[k] for k in ("ric", "url", "last_fetched_at", "failure", "name")} for g in unread]})
        for name, doc in self.docs.items():
            f.write(self.raw / name, doc)
        f.write(self.raw / "restatement-ledger.json", self.ledger)


def unread_files(report, m, skip):
    """What the check could not open: named on the page, once per reporter, as an earlier capture."""
    noticed = f.read(m.raw.parent / "producer-notices" / "notices.json")["notices"]
    withdrawn = {r for n in noticed if m.month in n["months"] for r in n["rics"]}
    prior = {g["ric"]: g for g in m.ledger.get("recheck_incomplete", [])}
    directory = f.read(m.raw.parent.parent / "reporter_directory.json")
    out = {}
    for e in report["events"]:
        if e["status"] not in ("unavailable", "recheck_incomplete") or e["ric"] in withdrawn | skip or e["ric"] in out:
            continue
        rec = m.receipt(e["ric"], e["kind"])
        error = e.get("recheck_error") or e.get("error") or ""
        failure = next((t for t in ("HTTP 403", "HTTP 404", "HTTP 400") if t in error), "the host did not answer")
        if "curl 60" in error:
            failure = "TLS certificate verification failed"
        name = (prior.get(e["ric"]) or {}).get("name") or directory.get(e["ric"], {}).get("name") or f"Reporter code {e['ric']}"
        at = report["checked_at"][:19] + "Z"
        out[e["ric"]] = {"ric": e["ric"], "name": name, "url": e["url"], "last_fetched_at": rec.get("fetched_at"),
                         "rechecked_at": at, "failure": failure,
                         "note": f"Could not reread on {at} ({failure}). The rows shown are the {rec.get('fetched_at')} "
                                 "capture, not a new fetch. The reporter was not withdrawn."}
    return list(out.values())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--month", required=True)
    p.add_argument("--from", dest="report", type=Path, help="freshness.py --output file for this month")
    p.add_argument("--at", nargs=3, action="append", default=[], metavar=("RIC", "KIND", "URL"))
    p.add_argument("--no-summary", nargs=2, action="append", default=[], metavar=("RIC", "REASON"))
    a = p.parse_args(argv)
    m = Month(PROJECT, a.month)
    report = json.loads(a.report.read_text()) if a.report else None
    if report and report["month"] != a.month:
        raise SystemExit(f"{a.report} is a check of {report['month']}")
    by_hand = {(ric, kind) for ric, kind, _ in a.at} | {(ric, "summary") for ric, _ in a.no_summary}
    with tempfile.TemporaryDirectory(prefix="eqc-restate-") as tmp:
        for e in (report or {}).get("events", []):
            if e["status"] == "content_changed" and (e["ric"], e["kind"]) not in by_hand:
                m.replace(e["ric"], e["kind"], e["url"], Path(tmp), e.get("download_sha256"))
        for ric, kind, url in a.at:
            m.replace(ric, kind, url, Path(tmp))
    for ric, reason in a.no_summary:
        m.no_summary(ric, reason)
    if report:
        m.save(report["checked_at"][:19] + "Z", unread_files(report, m, {ric for ric, _ in by_hand}))
    else:
        m.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
