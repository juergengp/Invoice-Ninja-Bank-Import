#!/usr/bin/env python3
"""Export invoices from Apple Mail into Mail-Belege/ (read-only on the Mail side).

  ./mail2belege.py [--since 2023-01-01] [--accounts you@example.com,office@example.com]

mail2belege.json (local, not in git) holds the defaults:
  {"accounts": ["you@example.com"], "own_domains": ["@example.com"], "own_invoice_pattern": "\\[example\\]"}

Finds mails whose subject or attachment name looks like an invoice/receipt, in the accounts given
(Apple Mail account folders are recognised by the address most of their mail is sent to),
skipping sent/draft/trash/junk folders and mail sent from the own domains.
  - PDF attachments are copied as they are,
  - mails without PDF from senders that put the receipt into the mail body (PayPal, Apple, ...)
    are printed to PDF with headless Chrome.
Identical PDFs (same mail in two accounts) are stored once.
Index: Mail-Belege/mail_belege.json  [{file, path, sha256, account, mail_date, from, subject, source}]
"""
import argparse
import email
import email.policy
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "Mail-Belege"
INDEX = OUT / "mail_belege.json"
MAIL = Path.home() / "Library" / "Mail"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CONFIG = HERE / "mail2belege.json"
CFG = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
OWN_DOMAINS = tuple(CFG.get("own_domains", []))  # mail sent from these domains is not a receipt
SUBJECT_WORDS = ["rechnung", "invoice", "receipt", "quittung", "beleg", "faktura", "fattura", "billing",
                 "zahlungsbest", "payment confirm", "your order", "bestellbest"]
ATTACH_WORDS = ["rechnung", "invoice", "receipt", "beleg", "faktura", "fattura"]
BODY_SENDERS = ("paypal", "email.apple.com")  # receipt is the mail itself
OWN_INVOICE = re.compile(CFG.get("own_invoice_pattern") or r"(?!x)x", re.I)  # subject of own outgoing invoices - not receipts


def fetch_attachments(url, message_id, tmp):
    """let Mail download the attachments of one message from the server; returns [(name, bytes)]"""
    acct = re.search(r"//([0-9A-F-]{36})/", url).group(1)
    box = urllib.parse.unquote(url.split(acct + "/", 1)[1])
    out = Path(tmp) / "fetch"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    script = f'''tell application "Mail"
  set m to item 1 of (messages of mailbox "{box}" of (first account whose id is "{acct}") whose message id is "{message_id.strip("<>")}")
  repeat with a in (mail attachments of m)
    if name of a ends with ".pdf" or name of a ends with ".PDF" or name of a ends with ".tif" then save a in POSIX file ("{out}/" & (name of a))
  end repeat
end tell'''
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    if r.returncode:
        print(f"    fetch failed: {r.stderr.strip()[:120]}")
    return [(f.name, f.read_bytes()) if f.suffix.lower() == ".pdf" else (f.stem + ".pdf", tiff_to_pdf(f.read_bytes()))
            for f in sorted(out.iterdir()) if f.read_bytes()[:5].lstrip()[:4] == b"%PDF" or f.read_bytes()[:2] in (b"II", b"MM")]


def mail_dir():
    vs = sorted(MAIL.glob("V*"), key=lambda p: int(p.name[1:]) if p.name[1:].isdigit() else 0)
    if not vs:
        sys.exit("Apple Mail data not found (Full Disk Access for the terminal?)")
    return vs[-1]


def open_index(vdir, tmp):
    for f in vdir.glob("MailData/Envelope Index*"):  # copy: Mail keeps the db open
        shutil.copy2(f, Path(tmp) / f.name)
    return sqlite3.connect(Path(tmp) / "Envelope Index")


def account_ids(db, wanted):
    """account folder id -> address, by the address most of its INBOX mail is sent to"""
    rows = db.execute("""
        select substr(mb.url, instr(mb.url,'//')+2, 36) acct, lower(a.address), count(*) n
        from messages m join mailboxes mb on mb.ROWID=m.mailbox join recipients r on r.message=m.ROWID
        join addresses a on a.ROWID=r.address where mb.url like '%/INBOX%' group by acct, a.address""").fetchall()
    best = {}
    for acct, addr, n in rows:
        if n > best.get(acct, ("", 0))[1]:
            best[acct] = (addr, n)
    return {acct: addr for acct, (addr, _) in best.items() if addr in wanted}


def find_hits(db, accts, since, mailbox=None):
    like = lambda col, ws: " or ".join(f"lower({col}) like '%{w}%'" for w in ws)
    q = f"""
      select m.ROWID, mb.url, datetime(m.date_received,'unixepoch'), s.subject, coalesce(a.address,''),
             (select group_concat(name, '|') from attachments t where t.message=m.ROWID) att
      from messages m join mailboxes mb on mb.ROWID=m.mailbox join subjects s on s.ROWID=m.subject
      left join addresses a on a.ROWID=m.sender
      where m.deleted=0 and m.date_received >= strftime('%s', ?)"""
    out = []
    for rid, url, d, subj, frm, att in db.execute(q, (since,)):
        acct = next((addr for aid, addr in accts.items() if aid in url), None)
        if not acct or re.search(r"sent|gesendet|trash|deleted|junk|draft|entw", url, re.I):
            continue
        if mailbox:  # whole folder (e.g. "Scans" from the office printer), no subject filter
            if not url.rstrip("/").lower().endswith("/" + mailbox.lower()):
                continue
        elif any(frm.lower().endswith(o) for o in OWN_DOMAINS):
            continue
        s, at = (subj or "").lower(), (att or "").lower()
        if mailbox or any(w in s for w in SUBJECT_WORDS) or any(w in at for w in ATTACH_WORDS):
            out.append({"rowid": rid, "account": acct, "mail_date": d, "subject": subj, "from": frm,
                        "attachments": [x for x in (att or "").split("|") if x]})
    return out


def body_html(msg):
    part = msg.get_body(preferencelist=("html", "plain"))
    if part is None:
        return None
    txt = part.get_content()
    if part.get_content_type() == "text/plain":
        txt = "<pre style='white-space:pre-wrap;font:13px sans-serif'>" + \
              txt.replace("&", "&amp;").replace("<", "&lt;") + "</pre>"
    return txt


def html_to_pdf(html, header, dest):
    with tempfile.TemporaryDirectory() as t:
        src = Path(t) / "mail.html"
        head = "<div style='font:12px sans-serif;border-bottom:1px solid #999;margin-bottom:8px;padding-bottom:6px'>" + \
               "<br>".join(h.replace("&", "&amp;").replace("<", "&lt;") for h in header) + "</div>"
        src.write_text("<meta charset='utf-8'>" + head + html, encoding="utf-8")
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", "--blink-settings=imagesEnabled=false",
                        f"--print-to-pdf={dest}", src.as_uri()], check=True, capture_output=True, timeout=120)


def tiff_to_pdf(data):
    with tempfile.TemporaryDirectory() as t:
        src, out = Path(t) / "scan.tif", Path(t) / "scan.pdf"
        src.write_bytes(data)
        subprocess.run(["magick", str(src), str(out)], check=True, capture_output=True)  # old-style JPEG TIFFs from the office printer
        return out.read_bytes()


def unique(dest):
    """never overwrite: several mails with the same subject on one day (Apple, PayPal)"""
    k, out = 2, dest
    while out.exists():
        out = dest.with_name(f"{dest.stem} ({k}){dest.suffix}")
        k += 1
    return out


def safe(s, n=60):
    return re.sub(r"[^\w .,&()+-]", "_", s).strip()[:n]


SKIP_TYPES = {"delivery_note": "Lieferschein", "order_confirmation": "Bestellbestätigung", "reminder": "Mahnung",
              "other": "kein Beleg", "credit_note": "Gutschrift/Storno – bitte manuell"}


def merge(files):
    """extracted data (one JSON array per batch, fields as in the extraction prompt) -> mail_belege_data.json
    in the record format of belege2ninja.py (run: ./belege2ninja.py --data mail_belege_data.json)"""
    idx = {x["file"]: x for x in json.loads(INDEX.read_text())}
    got = {}
    for f in files:
        for r in json.loads(Path(f).read_text()):
            got[r["file"]] = r
    out = []
    for name, x in sorted(idx.items(), key=lambda t: t[1]["mail_date"]):
        r = got.get(name)
        if not r:
            print(f"  not extracted yet: {name}")
            continue
        skip = None
        if r.get("direction") == "outgoing":
            skip = "eigene Ausgangsrechnung / Zahlungseingang"
        elif r.get("direction") != "incoming":
            skip = "nicht an dich adressiert / kein Beleg"
        elif r.get("doc_type") in SKIP_TYPES:
            skip = SKIP_TYPES[r["doc_type"]]
        elif "duplikat" in (r.get("notes") or "").lower():
            skip = "Duplikat"
        gross = r.get("gross") if (r.get("currency") or "EUR") == "EUR" else r.get("gross_eur")
        slow = r.get("payment") in ("sepa_debit", "transfer", "unknown")
        out.append({
            "file": name, "path": x["path"], "pages": [1], "doc_type": r.get("doc_type"),
            "kind": "invoice", "skip_reason": skip, "date": r.get("date"),
            "merchant_name": r.get("issuer"), "legal_name": r.get("issuer"),
            "street": r.get("street"), "postal_code": r.get("postal_code"), "city": r.get("city"),
            "country": r.get("country"), "vat_number": r.get("vat_number"), "invoice_no": r.get("invoice_no"),
            "gross": gross, "currency": "EUR", "vat": [] if r.get("reverse_charge") else (r.get("vat") or []),
            "payment": r.get("payment"), "items": r.get("service"),
            "address_confidence": r.get("address_confidence") or "none",
            "notes": " · ".join(filter(None, [
                "vermutlich privat" if r.get("private_hint") else None,
                "Reverse Charge" if r.get("reverse_charge") else None,
                f"{r.get('gross')} {r.get('currency')}, EUR-Betrag unbekannt" if gross is None and r.get("gross") else None,
                f"Mail {x['mail_date'][:10]} von {x['from']}", r.get("notes")])),
            "window": [5, 45] if slow else [2, 10],
            "attach_default": not r.get("private_hint"),
            "create_default": False,  # mail invoices without an expense: decide on the review page
        })
    (HERE / "mail_belege_data.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"{len(out)} records -> mail_belege_data.json ({sum(1 for r in out if r['skip_reason'])} skipped)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2023-01-01")
    ap.add_argument("--accounts", default=",".join(CFG.get("accounts", [])), help="mail addresses of the accounts to search")
    ap.add_argument("--fetch", action="store_true", help="let Mail download attachments that are only on the server")
    ap.add_argument("--merge", nargs="+", metavar="JSON", help="build mail_belege_data.json from extracted data")
    ap.add_argument("--mailbox", help="export every mail of this folder (e.g. Scans), PDF and TIFF attachments")
    a = ap.parse_args()
    if a.merge:
        return merge(a.merge)
    if not a.accounts:
        sys.exit("no accounts: --accounts you@example.com or set them in mail2belege.json")
    vdir = mail_dir()
    idx = json.loads(INDEX.read_text()) if INDEX.exists() else []
    have_sha = {x["sha256"] for x in idx}
    have_msg = {(x["from"], x["mail_date"], x["subject"]) for x in idx}
    with tempfile.TemporaryDirectory() as tmp:
        db = open_index(vdir, tmp)
        accts = account_ids(db, {x.strip().lower() for x in a.accounts.split(",")})
        print("accounts:", ", ".join(sorted(set(accts.values()))))
        hits = find_hits(db, accts, a.since, a.mailbox)
        urls = dict(db.execute("select m.ROWID, mb.url from messages m join mailboxes mb on mb.ROWID=m.mailbox"))
    print(f"{len(hits)} invoice-like mails since {a.since}")
    files = {}
    for p in vdir.rglob("*.emlx"):
        files[p.name.split(".")[0]] = p
    new, missing = 0, []
    for h in sorted(hits, key=lambda h: h["mail_date"]):
        if (h["from"], h["mail_date"], h["subject"]) in have_msg or OWN_INVOICE.search(h["subject"] or ""):
            continue
        p = files.get(str(h["rowid"]))
        if not p:
            print(f"  -- not downloaded by Mail: {h['mail_date']} {h['from']} {h['subject'][:50]}")
            continue
        raw = p.read_bytes()
        raw = raw[raw.index(b"\n") + 1:]  # emlx: first line = byte count
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        pdfs = []
        for part in msg.walk():
            fn = part.get_filename() or ""
            if part.get_content_type() == "application/pdf" or fn.lower().endswith(".pdf"):
                data = part.get_payload(decode=True)
                if data and data.lstrip()[:4] == b"%PDF":  # partial.emlx: part present, content not downloaded
                    pdfs.append((fn or "anhang.pdf", data))
            elif a.mailbox and (part.get_content_type() == "image/tiff" or fn.lower().endswith((".tif", ".tiff"))):
                data = part.get_payload(decode=True)
                if data and data[:2] in (b"II", b"MM"):
                    pdfs.append((Path(fn).stem + ".pdf", tiff_to_pdf(data)))
        if not pdfs:  # partial.emlx: attachments stored next to the message
            adir = p.parent.parent / "Attachments" / str(h["rowid"])
            pdfs = [(f.name, f.read_bytes()) for f in sorted(adir.rglob("*")) if f.is_file() and f.suffix.lower() == ".pdf"]
            if a.mailbox:
                pdfs += [(f.stem + ".pdf", tiff_to_pdf(f.read_bytes())) for f in sorted(adir.rglob("*"))
                         if f.is_file() and f.suffix.lower() in (".tif", ".tiff")]
        if not pdfs and any(x.lower().endswith((".pdf", ".tif", ".tiff")) for x in h["attachments"]) and a.fetch and msg["Message-ID"]:
            with tempfile.TemporaryDirectory() as t:
                pdfs = fetch_attachments(urls[h["rowid"]], msg["Message-ID"], t)
            print(f"  fetched {len(pdfs)} PDF(s): {h['mail_date'][:10]} {h['from']} {h['subject'][:50]}")
        if not pdfs and any(x.lower().endswith(".pdf") for x in h["attachments"]):
            missing.append(h)  # attachment only on the server: open the mail in Mail (or --fetch) and run again
            continue
        year = h["mail_date"][:4]
        dom = h["from"].split("@")[-1]
        (OUT / year).mkdir(parents=True, exist_ok=True)
        stored = []
        if pdfs:
            for fn, data in pdfs:
                sha = hashlib.sha256(data).hexdigest()
                if sha in have_sha:
                    continue
                dest = unique(OUT / year / f"{h['mail_date'][:10]} {safe(dom, 30)} {safe(Path(fn).stem)}.pdf")
                dest.write_bytes(data)
                stored.append((dest, sha, "attachment"))
        elif any(s in h["from"].lower() for s in BODY_SENDERS):
            html = body_html(msg)
            if html:
                dest = unique(OUT / year / f"{h['mail_date'][:10]} {h['mail_date'][11:16].replace(':', '')} {safe(dom, 30)} "
                                             f"{safe(h['subject'])}.pdf")
                html_to_pdf(html, [f"Von: {h['from']}", f"Datum: {h['mail_date']} (UTC)", f"Betreff: {h['subject']}",
                                   f"An: {h['account']}"], dest)
                stored.append((dest, hashlib.sha256(dest.read_bytes()).hexdigest(), "mail"))
        for dest, sha, src in stored:
            idx.append({"file": dest.name, "path": str(dest.relative_to(HERE)), "sha256": sha, "account": h["account"],
                        "mail_date": h["mail_date"], "from": h["from"], "subject": h["subject"],
                        "source": "scan" if a.mailbox else src})
            have_sha.add(sha)
            new += 1
        have_msg.add((h["from"], h["mail_date"], h["subject"]))
        INDEX.write_text(json.dumps(idx, ensure_ascii=False, indent=1))
    print(f"{new} new files in {OUT.name}/ ({len(idx)} total)")
    if missing:
        print(f"{len(missing)} mails have a PDF that Mail has not downloaded yet:")
        for dom, n in sorted(__import__("collections").Counter(h["from"].split("@")[-1] for h in missing).items(), key=lambda t: -t[1]):
            print(f"  {n:4}  {dom}")


if __name__ == "__main__":
    main()
