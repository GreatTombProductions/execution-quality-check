"""Harvest one month's amended-format Rule 605 files from firm-hosted Download Sites.

Many FINRA-registered firms publish on their own sites (or a vendor's) rather than the shared host.
For every registered firm that is not already in the build, this reads the firm's registered Current
Report URL (from the FINRA sweep, data/raw/<month>/finra-crawl.json), collects links that name the
reporting month, downloads the candidates, and keeps only files that pass a content check: a
pipe-delimited detailed file whose header carries the 55 amended-format fields (OES summary CSVs are
paired by the reporter code inside them). Everything else is recorded, not guessed: PDF-only
publication, legacy-format files, "no covered orders" statements, unreachable pages, unsupported
containers.

A page can name the month in the link address, only in the link text ("October 2026"), one page
further on ("Rule 605 reports"), or only after its scripts run. Those four are tried in that order.

  harvest_firms.py --month 202610              every registered firm not on the shared host
  harvest_firms.py --month 202609 LQNT IBBD    fill gaps for these firms only: a reporter that
                                               already has a file keeps it, and a page re-read that
                                               finds nothing new does not replace the earlier record

Writes raw files under data/raw/<month>/<RIC>/ (detailed.zip + summary.csv — the layout fetch.py and
harvest_s3.py use) and the tracked receipts data/raw/<month>/firm-harvest-receipts.json.
Resumable: files already on disk with the recorded size are not re-downloaded.
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import gzip
import html as htmllib
import io
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import reporters  # noqa: E402
reporters.activate(reporters.month_from_argv())
MONTH = reporters.MONTH

RAW = PROJECT_DIR / "data" / "raw" / MONTH
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
# Transport divergence is real (a CDN may refuse the browser UA yet serve curl's default, or the reverse):
# try each before recording a page as unreachable.
UAS = ("curl/8.5.0", UA)
SKIP_HOSTS = ("public.s3.com", "vista-one-solutions.com")
# A link names the reporting month as 202608, 2026-08, a "<month>...605" file name, or a year=2026&month=8 query.
# The name alternative is built from the month, and for August it is aug(?:ust)? — the first-harvest pattern.
_full = reporters._MONTH_NAMES[int(MONTH[4:]) - 1].lower()
_name = rf"{_full[:3]}(?:{_full[3:]})?" if len(_full) > 3 else _full[:3]
MONTH_RE = re.compile(rf"{MONTH}|{MONTH[:4]}[-_/]{MONTH[4:]}|{_name}[-_]?(?:{MONTH[:4]})?[-_a-z]*605"
                      rf"|year={MONTH[:4]}&month=0?{int(MONTH[4:])}(?!\d)", re.I)
EXTS = (".zip", ".csv", ".gz", ".txt", ".dat", ".pdf")
# The same month as people write it in link text or a sentence: "October 2026", "Oct 2026", "202610".
MONTH_TEXT_RE = re.compile(rf"{MONTH}|\b{_full[:3]}(?:{_full[3:]})?\.?[\s,_-]*{MONTH[:4]}\b", re.I)
# A whole filing can be one sentence: "No Covered Orders", "Zero Covered Orders",
# "king - No covered orders for period: 202610".
NIL_TEXT_RE = re.compile(r"\b(?:no|zero)\s+covered\s+orders\b", re.I)
MAX_FOLLOW, MAX_LINKS = 6, 24
REQUIRED = ("DsgntParticipant", "RprtEntityCd", "RptDate", "Symbol", "OrderSize", "OrderType")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def curl_text(url, timeout=40):
    code, final, body = "000", url, ""
    for ua in UAS:
        r = subprocess.run(["curl", "-s", "-L", "--max-time", str(timeout), "-A", ua, "-w", "\n---STATUS:%{http_code}|%{url_effective}", url],
                           capture_output=True, text=True, errors="replace")
        m = re.search(r"---STATUS:(\d+)\|(.*)$", r.stdout.strip())
        if not m:
            continue
        code, final, body = m.group(1), m.group(2), r.stdout[:m.start()]
        if code == "200":
            break
    return code, final, body


def failure_reason(url):
    """Why there was no HTTP answer at all, in words. TLS verification stays on; this only names the fault."""
    err = subprocess.run(["curl", "-sS", "-L", "--max-time", "40", "-o", "/dev/null", "-A", UAS[0], url],
                         capture_output=True, text=True).stderr.lower()
    for key, words in (("certificate has expired", "its TLS certificate has expired"),
                       ("unable to get local issuer", "its TLS certificate chain is incomplete"),
                       ("no alternative certificate subject", "its TLS certificate is for a different host name"),
                       ("could not resolve", "its host name does not resolve"),
                       ("timed out", "the connection timed out"),
                       ("http/2 stream", "the server closed the connection without an answer")):
        if key in err:
            return words
    return None


def curl_file(url, dest, timeout=900):
    hdr = dest.with_suffix(dest.suffix + ".hdr")
    code, lm = "000", None
    for ua in UAS:
        r = subprocess.run(["curl", "-s", "-L", "--max-time", str(timeout), "-A", ua, "-D", str(hdr), "-o", str(dest),
                            "-w", "%{http_code}", url], capture_output=True, text=True)
        code = (r.stdout or "").strip()
        lm = None
        if hdr.exists():
            for line in hdr.read_text(errors="replace").splitlines():
                if line.lower().startswith("last-modified:"):
                    lm = line.split(":", 1)[1].strip()
            hdr.unlink()
        if code == "200":
            break
    return code, lm


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def url_name(url):
    """File name of a link: the path's last segment, or a name=/file=/filename= query value when the
    path is an opaque download route (e.g. /file/<id>?name=BFEC202608.zip)."""
    u = urlparse(url)
    q = parse_qs(u.query)
    for key in ("name", "file", "filename", "fn"):
        if q.get(key):
            return q[key][0]
    return Path(u.path).name or "file"


def is_download_route(href):
    return "action=download" in href.lower() or "/download" in href.lower().split("?")[0]


def sniff_ext(path):
    """Effective extension from content when the link's name carries none we know."""
    head = path.read_bytes()[:512]
    if head[:2] == b"PK":
        return ".zip"
    if head[:2] == b"\x1f\x8b":
        return ".gz"
    if head[:4] == b"%PDF":
        return ".pdf"
    text = head.decode("utf-8-sig", "replace")
    first = text.split("\n", 1)[0]
    if "RprtEntityCd" in first and "," in first and "|" not in first:
        return ".csv"
    if "|" in first:
        return ".txt"
    return ""


def clean_url(url):
    """Registered URLs arrive with stray spaces, trailing or mid-path; a URL never contains one."""
    return re.sub(r"\s+", "", url or "")


def candidate_links(html, base):
    seen, out = set(), []
    for m in re.finditer(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", html, re.I):
        href = m.group(1).strip().replace("&amp;", "&")
        if MONTH_RE.search(href) and (url_name(href).lower().endswith(EXTS) or is_download_route(href)):
            url = urljoin(base, href)
            if url not in seen:
                seen.add(url)
                out.append(url)
    return out


def anchors(html, base):
    """(absolute url, link text) for every <a href>, including markup a CMS ships HTML-escaped."""
    out = []
    for text in (html, htmllib.unescape(html)):
        for m in re.finditer(r"""<a\b[^>]*?href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", text, re.I | re.S):
            href = htmllib.unescape(m.group(1)).strip()
            if href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            label = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
            pair = (urljoin(base, href), label)
            if pair not in out:
                out.append(pair)
    return out


def text_links(pairs):
    """Links whose text, not address, names the month. The content check decides what each one is."""
    return list(dict.fromkeys(u for u, label in pairs
                              if MONTH_TEXT_RE.search(label) and "606" not in label))[:MAX_LINKS]


def follow_links(pairs, page_url):
    """Links from a disclosures page to the page that holds its Rule 605 reports."""
    here = page_url.split("#")[0].rstrip("/")
    out = []
    for u, label in pairs:
        hit = "605" in label or re.search(r"(?<!\d)605(?!\d)", urlparse(u).path) or "karngroup.com/" in u
        if hit and "606" not in label and u.split("#")[0].rstrip("/") != here \
                and not url_name(u).lower().endswith(EXTS) and u not in out:
            out.append(u)
    return out[:MAX_FOLLOW]


def written_urls(html):
    """An address a page prints as text beside a Rule 605 mention ("copy and paste the following URL")."""
    text = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", html)))
    out = []
    for m in re.finditer(r"605", text):
        for hit in re.finditer(r"https?://[^\s\"'<>]+", text[m.end():m.end() + 800]):
            u = hit.group(0).rstrip(".,;)")
            if hit.start() < 300 and u not in out:
                out.append(u)
    return out[:MAX_FOLLOW]


def page_nil_statement(html):
    """'October 2026  SUFI had no covered orders under SEC Rule 605 for this month.' in the page itself."""
    text = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", html)))
    for m in MONTH_TEXT_RE.finditer(text):
        near = text[m.end():m.end() + 140]
        hit = NIL_TEXT_RE.search(near)
        if hit and not re.search(r"\b20\d\d\b", near[:hit.start()]):
            return text[m.start():m.end() + hit.end()].strip()
    return None


def rendered(url):
    """The page after its scripts have run. Returns (final url, html), or None without a browser."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    try:
        with sync_playwright() as p:
            b = p.chromium.launch()
            try:
                page = b.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(6000)
                return page.url, page.content()
            finally:
                b.close()
    except Exception:  # noqa: BLE001 — a page that will not render is a page without links
        return None


def discover(page_url, final, html):
    """Every way this page can lead to the month's files, cheapest first.
    Returns (links, how, pages followed, nil sentence)."""
    followed = []
    for how, base, body in _views(page_url, final, html):
        links = candidate_links(body, base)
        pairs = anchors(body, base)
        links = links or text_links(pairs)
        if links:
            return links, how, followed, None
        queue = [(u, 1) for u in follow_links(pairs, base) or written_urls(body)]
        while queue:                       # at most two pages on: disclosures -> best execution -> one firm's reports
            u, depth = queue.pop(0)
            if u in followed or len(followed) >= 2 * MAX_FOLLOW:
                continue
            followed.append(u)
            code, f2, h2 = curl_text(u)
            if code == "200":
                pairs2 = anchors(h2, f2)
                sub = candidate_links(h2, f2) or text_links(pairs2)
                links += [x for x in sub if x not in links]
                if not sub and depth < 2:
                    queue += [(v, 2) for v in follow_links(pairs2, f2)]
        if links:
            return links, how + "_then_605_page", followed, None
        nil = page_nil_statement(body)
        if nil:
            return [], how, followed, nil
    return [], None, followed, None


def _views(page_url, final, html):
    yield "page", final, html
    if not html.lstrip().startswith("%PDF"):
        r = rendered(page_url)
        if r:
            yield "rendered_page", r[0], r[1]


_CANON = []


def canonical_header():
    """The 55 Exhibit A field names in order, read from a conformant file already in the build."""
    if not _CANON:
        for d in sorted(RAW.iterdir()):
            z = d / "detailed.zip"
            if d.is_dir() and z.exists():
                with zipfile.ZipFile(z) as zf:
                    txt = [n for n in zf.namelist() if n.lower().endswith((".txt", ".dat"))]
                    with zf.open(txt[0]) as f:
                        cols = f.readline().decode("utf-8", "replace").rstrip("\r\n").split("|")
                if len(cols) == 55 and all(c in cols for c in REQUIRED):
                    _CANON.extend(cols)
                    break
    return _CANON


def split_row(line):
    """55 fields. Some filers end every line with a separator, which reads as an empty 56th."""
    cols = line.rstrip("\r\n").split("|")
    return cols[:55] if len(cols) == 56 and not cols[55].strip() else cols


def nil_statement(first_line):
    return first_line.strip()[:160] if len(first_line) < 400 and NIL_TEXT_RE.search(first_line) else None


def field(cols, row, name):
    """Value of one named column, header case ignored (some filers write 100Microsec for 100microsec)."""
    low = [c.strip().lower() for c in cols]
    return row[low.index(name.lower())].strip() if len(row) == 55 else None


def describe_rows(first, second):
    """Kind, reporter code and report month from the first two lines of a detailed file."""
    nil = nil_statement(first)
    if nil:
        return {"kind": "nil_statement", "why": nil}
    lk = line_kind(first, second)
    if lk == "legacy":
        return {"kind": "legacy", "why": f"{len(split_row(first))}-field first line"}
    row = split_row(second if lk == "header" else first)
    cols = split_row(first) if lk == "header" else canonical_header()
    month = field(cols, row, "RptDate")
    if month and month != MONTH:
        return {"kind": "wrong_month", "why": f"rows are dated {month}, not {MONTH}"}
    return {"kind": "detailed", "ric": field(cols, row, "RprtEntityCd"), "headerless": lk == "headerless",
            "header_only": lk == "header" and not second.strip()}


def line_kind(first_line, second_line=""):
    """'header' (named 55-field header), 'headerless' (data rows in the 55-field layout, no header row), or 'legacy'."""
    cols = split_row(first_line)
    if len(cols) == 55 and {c.lower() for c in REQUIRED} <= {c.strip().lower() for c in cols}:
        return "header"
    if len(cols) == 55 and re.fullmatch(r"[A-Z0-9]", cols[0] or "") and cols[2] == MONTH and cols[1]:
        return "headerless"
    return "legacy"


def _zip_detailed_info(zf, label=""):
    names = zf.namelist()
    txt = [n for n in names if n.lower().endswith((".txt", ".dat")) and not n.startswith("__MACOSX")]
    if not txt:
        return None
    with zf.open(txt[0]) as f:
        first = f.readline().decode("utf-8-sig", "replace")
        second = f.readline().decode("utf-8", "replace")
    info = describe_rows(first, second)
    if info["kind"] != "detailed":
        return info
    csvs = [n for n in names if n.lower().endswith(".csv") and not n.startswith("__MACOSX")]
    return {**info, "zip_csv": csvs[0] if csvs else None, "txt": txt[0]}


def _summary_info(raw):
    rows = list(csv.reader(io.StringIO(raw[:4000].decode("utf-8-sig", "replace"))))
    cols = [c.strip() for c in rows[0]] if rows else []
    if "RprtEntityCd" not in cols or "AvgEFQPct" not in cols:
        return {"kind": "unsupported", "why": "csv is not an OES summary"}
    first = rows[1] if len(rows) > 1 and len(rows[1]) == len(cols) else None
    month = first[cols.index("RptDate")].strip() if first and "RptDate" in cols else None
    if month and month != MONTH:
        return {"kind": "wrong_month", "why": f"summary rows are dated {month}, not {MONTH}"}
    return {"kind": "summary", "ric": first[cols.index("RprtEntityCd")].strip() if first else None, "empty": len(rows) < 2}


def _raw_detailed_info(raw, gz):
    lines = raw.decode("utf-8-sig", "replace").split("\n")
    if re.match(r"\s*<(?:!doctype|html|\?xml)", lines[0] or (lines[1] if len(lines) > 1 else ""), re.I) \
            or "<!doctype html" in raw[:400].decode("utf-8", "replace").lower():
        return {"kind": "unsupported", "why": "the link answers with a web page, not a file"}
    info = describe_rows(lines[0], lines[1] if len(lines) > 1 else "")
    return {**info, "kind": "detailed_raw", "gz": gz} if info["kind"] == "detailed" else info


def classify(path, url):
    """Classify a downloaded candidate: detailed (zip / nested zip / gz / txt), summary, pdf, legacy, unsupported."""
    low = url_name(url).lower()
    if not low.endswith(EXTS):
        low += sniff_ext(path)          # opaque download route: decide the container from the bytes
    if low.endswith(".pdf"):
        return {"kind": "pdf"}
    try:
        if low.endswith(".zip"):
            zf = zipfile.ZipFile(path)
            info = _zip_detailed_info(zf)
            if info is not None:
                return info
            inner = [n for n in zf.namelist() if n.lower().endswith(".zip")]
            if inner:                      # e.g. an outer zip bundling inner zip + summary csv + pdf
                with zipfile.ZipFile(io.BytesIO(zf.read(inner[0]))) as izf:
                    info = _zip_detailed_info(izf)
                if info is not None:
                    info["nested_zip"] = inner[0]
                    outer_csv = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                    info["zip_csv_outer"] = outer_csv[0] if outer_csv else None
                    return info
            csvs = [n for n in zf.namelist() if n.lower().endswith(".csv") and not n.startswith("__MACOSX")]
            if len(csvs) == 1:             # the summary, zipped on its own
                c = _summary_info(zf.read(csvs[0]))
                return {**c, "summary_member": csvs[0]} if c["kind"] == "summary" else c
            return {"kind": "unsupported", "why": f"zip without .txt/.dat member ({zf.namelist()[:4]})"}
        if low.endswith((".gz", ".txt", ".dat")):
            raw = gzip.open(path).read(1 << 20) if low.endswith(".gz") else path.read_bytes()[:1 << 20]
            return _raw_detailed_info(raw, low.endswith(".gz"))
        if low.endswith(".csv"):
            head = path.read_bytes()[:4000].decode("utf-8-sig", "replace")
            if head.split("\n", 1)[0].count("|") >= 54:      # a detailed file under a .csv name
                return _raw_detailed_info(path.read_bytes()[:1 << 20], False)
            return _summary_info(path.read_bytes())
    except Exception as e:  # noqa: BLE001 — recorded, not fatal
        return {"kind": "unsupported", "why": repr(e)[:120]}
    return {"kind": "unsupported", "why": "extension"}


def process_firm(job):
    slug, rec = job
    page_url = rec["report_url"]
    out = {"slug": slug, "ric": rec["ric"], "name": rec["name"], "page_url": page_url, "checked_at": now_iso(),
           "also_registered_here": rec.get("also", []), "files": [], "notes": []}
    code, final, html = curl_text(page_url)
    out["http_status"] = code
    if urlparse(final).netloc.removeprefix("www.") != urlparse(page_url).netloc.removeprefix("www."):
        out["redirects_to"] = urlparse(final).netloc
    if code != "200":
        why = failure_reason(page_url) if code == "000" else None
        out["notes"].append(f"page answered HTTP {code}" + (f": {why}" if why else ""))
        if why:
            out["failure"] = why
        return out
    links, how, followed, nil = discover(page_url, final, html)
    out["candidates"] = links
    if how and how != "page":
        out["found_via"] = how
    if followed:
        out["followed"] = followed
    if nil:
        out["files"].append({"url": page_url, "http_status": code, "kind": "nil_statement", "why": nil, "ric": rec["ric"]})
        return out
    if not links:
        out["notes"].append("page carries no link naming the month")
        return out
    tmp = RAW / "_firm_tmp" / slug
    tmp.mkdir(parents=True, exist_ok=True)
    detailed, summaries = [], []
    codes = [rec["ric"], *rec.get("also", [])]
    for i, u in enumerate(links):
        name = url_name(u)
        dest = tmp / f"{i:02d}-{name[-80:]}"      # two links can share a name; opaque ids can be long
        status, lm = curl_file(u, dest)
        info = {"url": u, "http_status": status, "last_modified": lm}
        if status != "200" or not dest.exists() or dest.stat().st_size == 0:
            info["kind"] = "unreachable"
            out["files"].append(info)
            continue
        c = classify(dest, u)
        info.update(c)
        info["bytes"] = dest.stat().st_size
        info["_path"] = str(dest)
        if c["kind"] == "nil_statement" or c.get("header_only"):
            # No row carries the reporter code, so it has to come from the file's name or sentence, and it
            # has to be a code registered to this page (or, where the page has one code, a file named for
            # that firm: "..._Guggenheim_202610.csv"). Otherwise it is not attached to anyone.
            named = [k for k in codes if k.lower() in (name + " " + (c.get("why") or "")).lower()]
            firm = re.split(r"[\s,&]+", htmllib.unescape(rec["name"]))[0].lower()
            own = len(codes) == 1 and len(firm) >= 5 and firm in name.lower()
            info["ric"] = named[0] if named else (codes[0] if own else None)
        out["files"].append(info)
        if c["kind"] in ("detailed", "detailed_raw"):
            detailed.append(info)
        elif c["kind"] == "summary":
            summaries.append(info)
    return out


def install(results, kept=None):
    """Move verified files into data/raw/<month>/<RIC>/ and write receipts. `kept` maps reporter codes
    that already have a file (a gap-filling run) to its URL: they are never overwritten here."""
    receipts = {"month": MONTH, "harvested_at": now_iso(), "files": [], "pages": []}
    claimed = dict(kept or {})
    for res in results:
        page = {k: v for k, v in res.items() if k != "files"}
        page["findings"] = []
        det = [f for f in res["files"] if f.get("kind") in ("detailed", "detailed_raw")]
        summ = {f["ric"]: f for f in res["files"] if f.get("kind") == "summary" and f.get("ric")}
        for f in res["files"]:
            if f.get("kind") in ("pdf", "legacy", "unsupported", "unreachable", "wrong_month", "nil_statement"):
                page["findings"].append({"url": f["url"], "kind": f["kind"], "why": f.get("why"), "http_status": f.get("http_status"),
                                         **({"ric": f.get("ric")} if f["kind"] == "nil_statement" else {})})
        for f in det:
            src = Path(f["_path"])
            ric = f.get("ric")
            if not ric:
                page["findings"].append({"url": f["url"], "kind": "nil_or_unreadable", "why": "no data row to read the reporter code from"})
                continue
            if ric in claimed:
                page["findings"].append({"url": f["url"], "kind": "duplicate", "why": f"{ric} already taken from {claimed[ric]}"})
                continue
            claimed[ric] = f["url"]
            d = RAW / ric
            d.mkdir(parents=True, exist_ok=True)
            dest = d / "detailed.zip"
            notes = []
            if f["kind"] == "detailed" and not f.get("nested_zip") and not f.get("headerless"):
                dest.write_bytes(src.read_bytes())
            else:
                # Repackage as a plain detailed zip: unwrap nested zips, decompress gz, supply the canonical
                # Exhibit A header when the file ships data rows only.
                if f["kind"] == "detailed":
                    outer = zipfile.ZipFile(src)
                    zf = zipfile.ZipFile(io.BytesIO(outer.read(f["nested_zip"]))) if f.get("nested_zip") else outer
                    data = zf.read(f["txt"])
                    if f.get("nested_zip"):
                        notes.append(f"unwrapped from nested zip {f['nested_zip']}")
                else:
                    data = gzip.open(src).read() if f.get("gz") else src.read_bytes()
                    notes.append("repackaged from " + ("gz" if f.get("gz") else "plain text"))
                if f.get("header_only"):
                    notes.append("header row only; the reporter code comes from the file's name")
                if f.get("headerless"):
                    data = ("|".join(canonical_header()) + "\n").encode() + data
                    notes.append("file ships data rows without a header row; canonical Exhibit A column order applied")
                with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf2:
                    zf2.writestr(f"{ric}{MONTH}.txt", data)
            receipts["files"].append({"ric": ric, "kind": "detailed", "url": f["url"], "ok": True, "bytes": dest.stat().st_size,
                                      "sha256": sha256(dest), "last_modified": f.get("last_modified"), "fetched_at": now_iso(),
                                      "page": res["page_url"], "slug": res["slug"], "headerless": bool(f.get("headerless")),
                                      "note": "; ".join(notes) or None})
            sdest = d / "summary.csv"
            s = summ.get(ric)
            if s:
                member = s.get("summary_member")
                if member:
                    with zipfile.ZipFile(s["_path"]) as zf:
                        sdest.write_bytes(zf.read(member))
                else:
                    sdest.write_bytes(Path(s["_path"]).read_bytes())
                s_url, s_lm, s_note = s["url"], s.get("last_modified"), f"extracted from zip member {member}" if member else None
            elif f["kind"] == "detailed" and (f.get("zip_csv") or f.get("zip_csv_outer")):
                with zipfile.ZipFile(src) as zf:
                    member = f.get("zip_csv_outer") or f["zip_csv"]
                    sdest.write_bytes(zf.read(member))
                s_url, s_lm, s_note = f["url"], f.get("last_modified"), f"extracted from zip member {member}"
            else:
                sdest.write_text("DsgntParticipant,RprtEntityCd,RptDate,Sp500,OrderSize,OrderType,AvgOrderQty,AvgOrderSize,"
                                 "ExctdOrderMidPtAvg,PctExctdAtQuotOrBetter,PctExctdPI,WghtdAvgPctPI,AvgEffctvSprdPct,"
                                 "AvgPctQuotSprd,AvgEFQPct,AvgRealSprdPct15sec,AvgRealSprdPct1min,WghtdAvgExctnTime\n")
                s_url, s_lm, s_note = None, None, "no summary file located; empty summary written (detailed file is authoritative)"
            receipts["files"].append({"ric": ric, "kind": "summary", "url": s_url, "ok": True, "bytes": sdest.stat().st_size,
                                      "sha256": sha256(sdest), "last_modified": s_lm, "fetched_at": now_iso(),
                                      "page": res["page_url"], "slug": res["slug"], "note": s_note})
            page["findings"].append({"url": f["url"], "kind": "amended_detailed", "ric": ric})
        receipts["pages"].append(page)
    return receipts


def registered_now():
    """Where each firm says its reports are today, from the newest month's FINRA crawl. Firms move their
    pages and keep earlier months on the new one, so filling an old gap starts from the new address."""
    newest = max(RAW.parent.glob("20????/finra-crawl.json"))
    return {s: r["report_url"] for s, r in json.loads(newest.read_text()).items() if r.get("ok") and r.get("report_url")}


def firm_filter(argv=None):
    """RICs or slugs to limit this run. `--month YYYYMM` is not a firm filter."""
    return set(reporters.positionals(argv))


def main():
    crawl = json.loads((RAW / "finra-crawl.json").read_text())
    now_at = registered_now() if firm_filter() else {}
    s3 = json.loads((RAW / "harvest-receipts.json").read_text())
    taken = {f["ric"] for f in s3["files"] if f["ok"]}
    only = firm_filter()
    jobs = []
    for slug, rec in crawl.items():
        if not rec.get("ok"):
            continue
        ric = rec.get("Reporter ID")
        url = clean_url(now_at.get(slug) or rec.get("report_url"))
        if not url or ric in taken or any(h in urlparse(url).netloc for h in SKIP_HOSTS):
            continue
        if only and ric not in only and slug not in only:
            continue
        jobs.append((slug, {"ric": ric, "name": rec["name"], "report_url": url}))
    # firms sharing one page (several codes at one URL) are processed once
    by_url, uniq = {}, []
    for slug, rec in jobs:
        if rec["report_url"] in by_url:
            by_url[rec["report_url"]]["also"].append(rec["ric"])
            continue
        rec["also"] = []
        by_url[rec["report_url"]] = rec
        uniq.append((slug, rec))
    print(f"[firms] {len(uniq)} distinct firm pages to read ({len(jobs)} firms)", flush=True)
    with cf.ThreadPoolExecutor(6) as ex:
        results = list(ex.map(process_firm, uniq))
    # merge with prior receipts (keep earlier pages for firms not re-read this run)
    path = RAW / "firm-harvest-receipts.json"
    prev = json.loads(path.read_text()) if path.exists() and only else None
    kept = {f["ric"]: f["url"] for f in prev["files"] if f["kind"] == "detailed"} if prev else None
    receipts = install(results, kept)
    if prev:
        # A later re-read can find less than the first one did (months roll off, hosts start refusing).
        # It replaces the earlier page record only where it found a filing.
        was = {clean_url(p["page_url"]): p for p in prev["pages"]}
        useful = [p for p in receipts["pages"]
                  if any(x["kind"] in ("amended_detailed", "nil_statement") for x in p["findings"])
                  or (was.get(p["page_url"], {}).get("http_status") not in (None, "200")
                      and was[p["page_url"]]["http_status"] == p.get("http_status"))]      # same refusal, better described
        moved = {clean_url(crawl[p["slug"]].get("report_url")): p["page_url"] for p in useful}
        for p in useful:
            was = clean_url(crawl[p["slug"]].get("report_url"))
            if was != p["page_url"]:
                p["registered_then"] = was
        done = {clean_url(p["page_url"]) for p in useful} | set(moved)
        receipts["harvested_at"] = prev["harvested_at"]
        receipts["gap_filled_at"] = now_iso()
        receipts["gap_filled"] = sorted({*prev.get("gap_filled", []), *(f["ric"] for f in receipts["files"])})
        receipts["pages"] = useful + [p for p in prev["pages"] if clean_url(p["page_url"]) not in done]
        receipts["files"] += prev["files"]
    path.write_text(json.dumps(receipts, indent=1) + "\n")
    tmp = RAW / "_firm_tmp"
    if tmp.exists():
        import shutil
        shutil.rmtree(tmp)
    n = len({f["ric"] for f in receipts["files"]})
    print(f"[firms] {n} reporters with amended-format files; receipts -> {path}")


if __name__ == "__main__":
    main()
