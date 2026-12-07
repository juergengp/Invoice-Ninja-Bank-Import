#!/usr/bin/env python3
"""Attach scanned receipts (Belege) to the matching expenses in Invoice Ninja.

Input:
  Belege*/ *.zip     scanned PDFs (Adobe Scan export), read straight from the zips
  belege.json        what is on each receipt (date, merchant, address, UID, total, VAT lines),
                     one record per receipt: {"file", "pages", "kind", "skip_reason", "date",
                     "merchant_name", "legal_name", "street", "postal_code", "city", "country",
                     "vat_number", "invoice_no", "gross", "vat": [{"rate","net","tax","gross"}],
                     "address_confidence": "high"|"low"|"none", ...}

Usage:
  ./belege2ninja.py                                   # match + write belege.html (review page)
  ./belege2ninja.py --apply belege_selection.json     # dry run of the saved review decisions
  ./belege2ninja.py --apply belege_selection.json --commit
  ./belege2ninja.py --runs | --rollback last [--commit]

Per receipt the matching expense is the one with the same amount, booked 2 days before to
10 days after the receipt date (card payments are booked later). On commit:
  - the PDF (only the receipt's pages for merged scans) is attached to the expense,
  - "Beleg <date> <no> <issuer>" is added to the expense's private notes,
  - VAT is corrected only where ticked (never on "kein Vorsteuerabzug"/exempt/reverse-charge expenses),
  - the vendor gets address, country and UID from a legible receipt (where ticked).
Every change is logged in runs/belege/ and can be rolled back.
"""
import argparse
import collections
import datetime as dt
import html
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.request
import uuid
import zipfile
from pathlib import Path

from camt2ninja import api_from_env, load_env

HERE = Path(__file__).resolve().parent
DATA = HERE / "belege.json"   # --data mail_belege_data.json for invoices from Apple Mail (see mail2belege.py)
HTML, SELNAME = HERE / "belege.html", "belege_selection.json"
RUNS = HERE / "runs" / "belege"  # own folder: camt2ninja --runs only reads runs/*.json
DAYS_BEFORE, DAYS_AFTER = 2, 10
FIRST_DATE = "2023-01-01"  # older receipts are not booked in Invoice Ninja
SKIP_FILES = re.compile(r"testament|hundeanzeige|strafe|tader", re.I)
# receipts with cigarettes are private; fuel + cigarettes: only the fuel is booked
# (set "gross"/"vat" to the fuel part and "private_share" to the rest in belege.json)
TOBACCO = re.compile(r"zigarett|tabak|marlboro|camel|winston|chesterfield|lucky strike|parisienne|memphis|sigarett", re.I)
FUEL = re.compile(r"diesel|benzin|super|bleifrei|treibstoff|kraftstoff|gasoil|adblue", re.I)
VENDOR_FIELDS = ("address1", "postal_code", "city", "country_id", "vat_number")
TAX_FIELDS = ("tax_name1", "tax_rate1", "tax_amount1", "tax_name2", "tax_rate2", "tax_amount2",
              "tax_name3", "tax_rate3", "tax_amount3", "uses_inclusive_taxes", "calculate_tax_by_amount")


def d(s):
    return dt.date.fromisoformat(s[:10])


def key_of(r):
    return f"{r['file']}#{','.join(map(str, r.get('pages') or [1]))}"


def words(s):
    s = unicodedata.normalize("NFKD", (s or "").lower()).encode("ascii", "ignore").decode()
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) > 2} - STOP


STOP = {"gmbh", "ges", "kg", "og", "the", "und", "der", "die", "das", "station", "service", "filiale", "wien", "vienna",
        "austria", "osterreich", "oesterreich", "net", "com", "store", "shop", "srl", "spa", "sas", "inc", "ltd", "versicherung",
        # trade and place words: "Ristorante X" is not "Ristorante Y", "... Firenze" is not every Florence vendor
        "ristorante", "restaurant", "cafe", "bar", "pizza", "pasta", "pizzeria", "trattoria", "osteria", "hotel", "gasthaus",
        "tankstelle", "scuola", "schule", "firenze", "roma", "milano", "venezia", "berlin", "muenchen", "graz", "linz",
        "salzburg", "villach", "innsbruck", "design", "electronic", "electronics"}
ALIASES = {"vignette": "ASFINAG", "asfinag": "ASFINAG"}  # word on the receipt -> vendor


# ---------------------------------------------------------------- PDFs from the zips
def zip_index():
    idx = {}
    for z in sorted(HERE.glob("Belege*/*.zip")):
        with zipfile.ZipFile(z) as zf:
            for i in zf.infolist():
                n = i.filename
                if not i.flag_bits & 0x800:  # not flagged UTF-8: Adobe writes UTF-8 anyway, else cp850
                    raw = n.encode("cp437")
                    for enc in ("utf-8", "cp850"):
                        try:
                            n = raw.decode(enc)
                            break
                        except UnicodeDecodeError:
                            pass
                idx[unicodedata.normalize("NFC", Path(n).name)] = (z, i.filename)
    return idx


def pdf_bytes(idx, rec, n_records_in_file):
    if rec.get("path"):  # exported mail invoice
        return (HERE / rec["path"]).read_bytes()
    z, member = idx[unicodedata.normalize("NFC", rec["file"])]
    with zipfile.ZipFile(z) as zf:
        data = zf.read(member)
    if n_records_in_file <= 1:
        return data
    with tempfile.TemporaryDirectory() as t:  # merged scan: only this receipt's pages
        src = Path(t) / "src.pdf"
        src.write_bytes(data)
        parts = []
        for p in rec["pages"]:
            out = Path(t) / f"p{p}.pdf"
            subprocess.run(["pdfseparate", "-f", str(p), "-l", str(p), str(src), str(out)], check=True)
            parts.append(str(out))
        if len(parts) == 1:
            return Path(parts[0]).read_bytes()
        subprocess.run(["pdfunite", *parts, str(Path(t) / "out.pdf")], check=True)
        return (Path(t) / "out.pdf").read_bytes()


def attach_name(rec):
    if rec.get("path"):
        return rec["file"]
    m = re.sub(r"[^\w .,&+-]", "", rec.get("merchant_name") or rec.get("legal_name") or "Beleg").strip()
    return f"Beleg {rec.get('date') or 'ohne Datum'} {m[:40]}.pdf"


def receipt_tag(r):
    tag = " ".join(filter(None, ["Beleg", r.get("date"), r.get("invoice_no") and f"Nr. {r['invoice_no']}",
                                 r.get("legal_name") or r.get("merchant_name")]))
    if r.get("private_share"):
        tag += f" (Gesamt {float(r.get('receipt_total') or 0):.2f}, davon privat {float(r['private_share']):.2f} nicht gebucht)"
    return tag


def upload(api, expense_id, name, data):
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"_method\"\r\n\r\nPUT\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"documents[]\"; filename=\"{name}\"\r\n"
            f"Content-Type: application/pdf\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"{api.url}/api/v1/expenses/{expense_id}/upload", data=body, method="POST", headers={
        "X-API-TOKEN": api.token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=120, context=api.ctx) as r:
        return json.loads(r.read() or b"{}").get("data", {})


# ---------------------------------------------------------------- receipts + matching
def load_receipts():
    if not DATA.exists():
        sys.exit(f"{DATA.name} missing")
    recs = json.loads(DATA.read_text())
    per_file = collections.Counter(r["file"] for r in recs)
    for r in recs:
        r["key"], r["_n"] = key_of(r), per_file[r["file"]]
        if SKIP_FILES.search(r["file"]):
            r["status"] = "skip"
            r["why"] = "privat / nicht absetzbar"
        elif r.get("kind") == "not_a_receipt" or r.get("skip_reason"):
            r["status"], r["why"] = "skip", r.get("skip_reason") or "kein Beleg"
        elif TOBACCO.search(r.get("items") or "") and not r.get("private_share"):
            if FUEL.search(r.get("items") or ""):
                r["status"], r["why"] = "skip", ("Treibstoff + Zigaretten: Treibstoffanteil in belege.json eintragen "
                                                 "(gross, vat, private_share), dann wird nur der gebucht")
            else:
                r["status"], r["why"] = "skip", "Zigaretten – privat"
        else:
            r["status"], r["why"] = "open", ""
    # the same receipt as single scan and inside a merged scan: keep the single scan
    # (different receipt numbers on the same day and amount = two receipts, e.g. two Fielmann invoices)
    seen = collections.defaultdict(list)
    for r in sorted(recs, key=lambda r: r["_n"]):
        if r["status"] != "open" or not r.get("date") or r.get("gross") is None:
            continue
        no = re.sub(r"\W", "", r.get("invoice_no") or "")
        k = (r["date"], round(float(r["gross"]), 2))
        same = [(n, key) for n, key, dt in seen[k] if dt == r.get("doc_type") and (not n or not no or n in no or no in n)]
        if same:
            r["status"], r["why"] = "dup", f"doppelt, siehe {same[0][1]}"
        else:
            seen[k].append((no, r["key"], r.get("doc_type")))
    return recs


def done_keys():
    out = {}
    for f in sorted(RUNS.glob("*.json")) if RUNS.exists() else []:
        run = json.loads(f.read_text())
        if not run.get("rolled_back"):
            out.update({a["key"]: a["expense_id"] for a in run.get("attached", []) + run.get("created", [])})
    return out


class Ctx:
    def __init__(self, api):
        self.api = api
        cs = api.req("GET", "statics")["countries"]
        self.cid = {c["iso_3166_2"]: c["id"] for c in cs}
        self.cname = {c["id"]: c["name"] for c in cs}
        self.vendors = {v["id"]: v for v in api.all("vendors") if not v.get("is_deleted")}
        self.expenses = [e for e in api.all("expenses") if not e.get("is_deleted")]
        self.by_id = {e["id"]: e for e in self.expenses}
        self.by_no = {e.get("number"): e for e in self.expenses if e.get("number")}
        rates = [r for r in api.all("tax_rates") if not r.get("is_deleted")]
        self.tax_name = {float(r["rate"]): r["name"] for r in rates if float(r["rate"]) > 0}
        self.cats = {x["id"]: x["name"] for x in api.all("expense_categories") if not x.get("is_deleted")}

    def vname(self, e):
        return self.vendors.get(e.get("vendor_id"), {}).get("name", "")

    def cand(self, e):
        return {"id": e["id"], "number": e.get("number"), "date": e["date"], "amount": e["amount"],
                "vendor": self.vname(e), "tax": f"{e.get('tax_rate1') or 0:g} %" if e.get("tax_rate1") else
                ((e.get("private_notes") or "").split(" · ")[0][:30] or "keine USt"),
                "docs": len(e.get("documents") or [])}


def match(ctx, recs, done):
    used = set(done.values())
    kinds = collections.defaultdict(set)  # expense -> document types attached in this run (and "scan" for earlier runs)
    for eid in used:
        kinds[eid].add("scan")
    for r in sorted(recs, key=lambda r: r.get("date") or ""):
        r["cands"], r["pick"] = [], None
        if r["key"] in done:
            r["status"], r["pick"] = "done", done[r["key"]]
            r["why"] = "schon angehängt"
            continue
        if r["status"] != "open":
            continue
        if not r.get("date") or r.get("gross") is None:
            r["status"], r["why"] = "none", "Datum/Betrag unleserlich"
            continue
        rd, g, mw = d(r["date"]), round(float(r["gross"]), 2), words(f"{r.get('merchant_name')} {r.get('legal_name')}")
        no = re.sub(r"\D", "", r.get("invoice_no") or "")
        if r.get("path") and len(no) >= 8:  # invoice number in the payment reference: that payment, whatever the amount
            ref = [e for e in ctx.expenses if no in re.sub(r"\D", "", e.get("transaction_reference") or "")
                   and vendor_ok(ctx, r, e) and d(e["date"]) >= rd - dt.timedelta(days=5)]
            if ref:
                ref.sort(key=lambda e: (e["id"] in used, e["date"]))
                r["cands"], r["pick"] = [ctx.cand(e) for e in ref], ref[0]["id"]
                r["status"] = "match" if abs(float(ref[0]["amount"]) - g) < 0.005 else "ambiguous"
                r["why"] = "" if r["status"] == "match" else \
                    f"Rechnungsnummer in Zahlung {float(ref[0]['amount']):.2f} (Sammelzahlung/Rückstand)"
                used.add(ref[0]["id"])
                kinds[ref[0]["id"]].add(r.get("doc_type"))
                continue
        before, after = r.get("window") or (DAYS_BEFORE, DAYS_AFTER)  # invoices paid by transfer/debit: weeks later
        cs = [e for e in ctx.expenses if abs(float(e["amount"]) - g) < 0.005
              and -before <= (d(e["date"]) - rd).days <= after and (not r.get("path") or vendor_ok(ctx, r, e))]
        cs.sort(key=lambda e: (e["id"] in used, -len(mw & words(ctx.vname(e))), abs((d(e["date"]) - rd).days)))
        r["cands"] = [ctx.cand(e) for e in cs]
        free = [e for e in cs if e["id"] not in used]
        if not free and mw:  # amount differs (tip, several receipts on one card payment): same vendor, up to +25 %
            near = [e for e in ctx.expenses if e["id"] not in used and mw & words(ctx.vname(e))
                    and g <= float(e["amount"]) <= g * 1.25 and -before <= (d(e["date"]) - rd).days <= after]
            near.sort(key=lambda e: abs((d(e["date"]) - rd).days))
            if near:
                r["cands"] = [ctx.cand(e) for e in near] + r["cands"]
                r["pick"], r["status"] = near[0]["id"], "ambiguous"
                kinds[near[0]["id"]].add(r.get("doc_type"))
                r["why"] = f"Betrag weicht ab: Beleg {g:.2f}, Ausgabe {float(near[0]['amount']):.2f} (Trinkgeld?) – bitte prüfen"
                used.add(near[0]["id"])
                continue
        # invoice + receipt of the same payment (Anthropic, PayPal + merchant invoice, scan + mail) - but not two
        # monthly invoices of the same amount
        again = [e for e in cs if e["id"] in used and mw & words(ctx.vname(e)) and r.get("doc_type") not in kinds[e["id"]]]
        if not free and again:
            kinds[again[0]["id"]].add(r.get("doc_type"))
            r["pick"], r["status"] = again[0]["id"], "match"
            r["why"] = "weiterer Beleg zur selben Zahlung"
            continue
        if not free:
            r["status"], r["why"] = "none", "keine Ausgabe mit diesem Betrag" + (" (schon vergeben)" if cs else "")
            continue
        best = free[0]
        tie = [e for e in free[1:] if abs((d(e["date"]) - rd).days) == abs((d(best["date"]) - rd).days)
               and len(mw & words(ctx.vname(e))) == len(mw & words(ctx.vname(best)))]
        r["pick"], r["status"] = best["id"], ("ambiguous" if tie else "match")
        r["why"] = "mehrere passende Ausgaben – bitte prüfen" if tie else ""
        used.add(best["id"])
        kinds[best["id"]].add(r.get("doc_type"))
    # second pass for receipts without an expense
    matched = [r for r in recs if r["status"] in ("match", "ambiguous", "done")]
    for r in recs:
        if r["status"] != "none" or not r.get("date") or r.get("gross") is None:
            continue
        mw = words(f"{r.get('merchant_name')} {r.get('legal_name')}")
        # part of a larger payment on the same day (e.g. two Fielmann invoices paid with one receipt)
        whole = [m for m in matched if m.get("date") == r["date"] and not r.get("path") and mw & words(f"{m.get('merchant_name')} {m.get('legal_name')}")
                 and float(m.get("gross") or 0) > float(r["gross"])]
        if whole:
            e = ctx.by_id.get(whole[0]["pick"])
            r["pick"], r["status"], r["cands"] = whole[0]["pick"], "ambiguous", [ctx.cand(e)] if e else []
            r["why"] = f"Teil der Zahlung {float(whole[0]['gross']):.2f} – an dieselbe Ausgabe hängen?"
        elif r["date"] < FIRST_DATE:
            r["status"], r["why"] = "skip", f"vor {FIRST_DATE[:4]} – nicht in Invoice Ninja"
        else:  # paid from another account, privately or cash: create the expense from the receipt
            r["status"], r["why"], r["new"] = "new", "nicht über das Geschäftskonto bezahlt – neue Ausgabe aus dem Beleg", new_proposal(ctx, r)
            r["new"]["create"] = r.get("create_default", True)


CAT_WORDS = [("Tanken", "tank tankstelle diesel eni shell omv esso aral benzin carburante"),
             ("Bewirtung", "restaurant ristorante bar cafe pizza pizzeria trattoria gasthaus hotel bistro osteria"),
             ("KFZ", "autoservice werkstatt reifen pickerl kfz auto"),
             ("Baumarkt", "obi hornbach bauhaus baumax"), ("Hardware", "mediamarkt saturn tec electronic")]
VAT_MODES = {  # mode -> (label, note on the expense)
    "receipt": ("USt laut Beleg", ""),
    "nodeduct": ("Kein Vorsteuerabzug (PKW)", "PKW – kein Vorsteuerabzug"),
    "foreign": ("Ausländische USt – nicht abzugsfähig", "ausländische USt, kein Vorsteuerabzug in AT"),
    "none": ("Keine USt", ""),
}


GENERIC_VENDORS = ("paypal", "klarna", "unbekannt")
# issuer on the invoice -> word in the vendor name, e.g. {"t-mobile": "magenta"}; your own list, local only
ALIAS_FILE = HERE / "issuer_aliases.json"
ISSUER_ALIASES = json.loads(ALIAS_FILE.read_text()) if ALIAS_FILE.exists() else {}


def vendor_ok(ctx, r, e):
    """mail invoices: the expense's vendor must fit the issuer (same amount alone is not enough:
    Apple 8.99 vs. Amazon Prime 8.99); catch-all vendors like 'PayPal (Händler unbekannt)' always fit"""
    vn = ctx.vname(e).lower()
    issuer = f"{r.get('merchant_name')} {r.get('legal_name')}".lower()
    return bool(words(issuer) & words(vn)) or any(g in vn for g in GENERIC_VENDORS) or \
        any(k in issuer and v in vn for k, v in ISSUER_ALIASES.items())


def new_proposal(ctx, r):
    """vendor / category / VAT treatment for a new expense, from earlier expenses of the same vendor"""
    mw = words(f"{r.get('merchant_name')} {r.get('legal_name')}")
    hits = sorted(((len(mw & words(v["name"])), v) for v in ctx.vendors.values()), key=lambda t: -t[0])
    vendor = hits[0][1] if hits and hits[0][0] else None
    alias = next((n for w, n in ALIASES.items() if w in f"{r.get('items')} {r.get('notes')} {r.get('merchant_name')}".lower()), None)
    vendor = next((v for v in ctx.vendors.values() if alias and v["name"].lower() == alias.lower()), vendor)
    past = [e for e in ctx.expenses if vendor and e.get("vendor_id") == vendor["id"]]
    cat = collections.Counter(ctx.cats.get(e.get("category_id"), "") for e in past if e.get("category_id")).most_common(1)
    raw = words(f"{r.get('merchant_name')} {r.get('legal_name')} {r.get('items')}") | (STOP & set(
        re.findall(r"[a-z]+", unicodedata.normalize("NFKD", f"{r.get('merchant_name')} {r.get('legal_name')}".lower())
                   .encode("ascii", "ignore").decode())))
    cat = r.get("category") or (cat[0][0] if cat else next((c for c, ws in CAT_WORDS if raw & set(ws.split())), "Sonstiges"))
    if past:
        nod = sum("kein Vorsteuerabzug" in (e.get("private_notes") or "") for e in past)
        vat = "nodeduct" if nod > len(past) / 2 else "receipt"
    else:
        vat = "nodeduct" if cat in ("Tanken", "KFZ") else "foreign" if (r.get("country") or "AT") != "AT" else "receipt"
    if not [v for v in r.get("vat") or [] if v.get("rate")] and vat == "receipt":
        vat = "none"
    name = vendor["name"] if vendor else re.sub(r"\s+", " ", r.get("merchant_name") or r.get("legal_name") or "").strip()
    return {"vendor": name, "vendor_exists": bool(vendor), "category": cat, "vat": vat}


def tax_fields(ctx, r, mode):
    """expense tax fields for a receipt and VAT mode"""
    empty = {f"tax_{k}{i}": ("" if k == "name" else 0) for i in (1, 2, 3) for k in ("name", "rate", "amount")}
    lines = [v for v in r.get("vat") or [] if v.get("rate")]
    if mode != "receipt" or not lines:
        return {**empty, "uses_inclusive_taxes": True, "calculate_tax_by_amount": False}
    p = {**empty, "uses_inclusive_taxes": True, "calculate_tax_by_amount": len(lines) > 1}
    for i, v in enumerate(lines[:3], 1):
        rate = float(v["rate"])
        p.update({f"tax_name{i}": ctx.tax_name.get(rate, f"USt {rate:g}%"), f"tax_rate{i}": rate})
        if len(lines) > 1:
            p[f"tax_amount{i}"] = float(v["tax"] or 0)
    return p


def vat_proposal(ctx, r, e):
    """VAT change for expense e from receipt r, or None. Never touches expenses without input VAT."""
    lines = [v for v in r.get("vat") or [] if v.get("rate")]
    if not lines or not (e.get("tax_rate1") or 0) > 0:
        return None
    if r.get("gross") is None or abs(float(e["amount"]) - float(r["gross"])) > 0.005:
        return None  # receipt covers only part of the payment (tip, several invoices): keep the expense's VAT
    if len(lines) == 1:
        rate = float(lines[0]["rate"])
        if float(e["tax_rate1"]) == rate and not e.get("tax_name2"):
            return None
        return {"uses_inclusive_taxes": True, "calculate_tax_by_amount": False,
                "tax_name1": ctx.tax_name.get(rate, f"USt {rate:g}%"), "tax_rate1": rate,
                "tax_name2": "", "tax_rate2": 0, "tax_name3": "", "tax_rate3": 0}
    if any(v.get("tax") is None for v in lines):
        return None
    p = {"uses_inclusive_taxes": True, "calculate_tax_by_amount": True}
    for i, v in enumerate(lines[:3], 1):
        rate = float(v["rate"])
        p.update({f"tax_name{i}": ctx.tax_name.get(rate, f"USt {rate:g}%"), f"tax_rate{i}": rate,
                  f"tax_amount{i}": float(v["tax"])})
    return p


def vat_text(p):
    if not p:
        return ""
    return " + ".join(f"{p[f'tax_rate{i}']:g} %" + (f" ({p[f'tax_amount{i}']:.2f})" if p.get("calculate_tax_by_amount") else "")
                      for i in (1, 2, 3) if p.get(f"tax_rate{i}"))


def vendor_proposals(ctx, recs, picks, extra=None):
    """vendor_id -> proposed address/country/UID from the legible receipts attached to its expenses
    (extra: vendor_id -> receipts of new expenses for that existing vendor)"""
    per = collections.defaultdict(list)
    for r in recs:
        e = ctx.by_id.get(picks.get(r["key"]) or "")
        if e and e.get("vendor_id") in ctx.vendors and r.get("country"):
            per[e["vendor_id"]].append(r)
    for vid, rs in (extra or {}).items():
        per[vid] += [r for r in rs if r.get("country")]
    out = {}
    for vid, rs in per.items():
        v = ctx.vendors[vid]
        good = [r for r in rs if r.get("address_confidence") == "high" and r.get("street") and r.get("city")]
        new = {}
        if good:  # most frequent address, latest receipt on a tie (chains: e.g. the station you use most)
            cnt = collections.Counter((r["street"], r.get("postal_code") or "", r["city"]) for r in good)
            best = max(good, key=lambda r: (cnt[(r["street"], r.get("postal_code") or "", r["city"])], r.get("date") or ""))
            new = {"address1": best["street"], "postal_code": best.get("postal_code") or "", "city": best["city"],
                   "country_id": ctx.cid.get(best["country"], "")}
            if best.get("vat_number"):
                new["vat_number"] = best["vat_number"]
            src = best["key"]
        else:  # address not legible: at least the country
            cc = collections.Counter(r["country"] for r in rs).most_common(1)[0][0]
            new, src = {"country_id": ctx.cid.get(cc, "")}, rs[0]["key"]
        new = {k: val for k, val in new.items() if val and str(val) != str(v.get(k) or "")}
        if not new:
            continue
        empty = not v.get("address1") and str(v.get("country_id") or "") in ("", "0", "4")
        out[vid] = {"vendor_id": vid, "name": v["name"], "src": src, "on": empty or set(new) == {"country_id"},
                    "old": {k: v.get(k) or "" for k in VENDOR_FIELDS}, "new": new,
                    "show_old": ", ".join(filter(None, [v.get("address1"), v.get("postal_code"), v.get("city"),
                                                        ctx.cname.get(str(v.get("country_id")), ""), v.get("vat_number")])),
                    "show_new": ", ".join(filter(None, [new.get("address1"), new.get("postal_code"), new.get("city"),
                                                        ctx.cname.get(new.get("country_id", ""), ""), new.get("vat_number")]))}
    return out


# ---------------------------------------------------------------- review page
def write_review(ctx, recs, path):
    picks = {r["key"]: r["pick"] for r in recs if r.get("pick")}
    rows = []
    for r in sorted(recs, key=lambda r: (r.get("date") or "9999", r["file"])):
        e = ctx.by_id.get(r.get("pick") or "")
        vp = vat_proposal(ctx, r, e) if e and r["status"] in ("match", "ambiguous") else None
        rows.append({"key": r["key"], "file": r["file"], "pages": r.get("pages"), "date": r.get("date"),
                     "merchant": r.get("merchant_name") or r.get("legal_name") or "?", "legal": r.get("legal_name"),
                     "gross": r.get("gross"), "vat": ", ".join(f"{v['rate']:g} %" for v in r.get("vat") or [] if v.get("rate")),
                     "status": r["status"], "why": r.get("why") or "", "notes": r.get("notes") or "",
                     "cands": r.get("cands") or [], "pick": r.get("pick"), "vat_prop": vat_text(vp), "vat_on": bool(vp),
                     "new": r.get("new"), "payment": r.get("payment"), "attach_default": r.get("attach_default", True)})
    vnames = {v["name"].strip().lower(): vid for vid, v in ctx.vendors.items()}
    extra = collections.defaultdict(list)
    for r in recs:
        if r["status"] == "new" and r["new"]["vendor"].strip().lower() in vnames:
            extra[vnames[r["new"]["vendor"].strip().lower()]].append(r)
    vendors = sorted(vendor_proposals(ctx, recs, picks, extra).values(), key=lambda v: v["name"].lower())
    js = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
    page = (PAGE.replace("__ROWS__", js(rows)).replace("__VENDORS__", js(vendors))
            .replace("__VENDORLIST__", js(sorted({v["name"] for v in ctx.vendors.values()}, key=str.lower)))
            .replace("__CATS__", js(sorted(set(ctx.cats.values()) | {r["new"]["category"] for r in recs if r.get("new")},
                                           key=str.lower)))
            .replace("__CATSNEW__", js(sorted({r["new"]["category"] for r in recs if r.get("new")} - set(ctx.cats.values()))))
            .replace("__SELNAME__", SELNAME)
            .replace("__VATMODES__", js({k: v[0] for k, v in VAT_MODES.items()})))
    path.write_text(page)
    st = collections.Counter(r["status"] for r in rows)
    print(f"{len(rows)} receipts: {st['match']} matched, {st['ambiguous']} ambiguous, {st['new']} new expenses, "
          f"{st['none']} unreadable, {st['done']} already attached, {st['dup']} duplicates, {st['skip']} skipped")
    print(f"{len(vendors)} vendor updates proposed ({sum(v['on'] for v in vendors)} ticked)")
    print(f"-> open {path.name}, decide, click 'Auswahl speichern', move {SELNAME} here, then --apply")


# ---------------------------------------------------------------- apply / rollback
def apply(ctx, recs, sel, commit):
    idx = zip_index()
    by_key = {r["key"]: r for r in recs}
    todo, create = [], []
    vnames = {v["name"].strip().lower(): vid for vid, v in ctx.vendors.items()}
    cat_ids = {n.lower(): cid for cid, n in ctx.cats.items()}
    for k, s in sel["rows"].items():
        r = by_key.get(k)
        if not r or r["status"] in ("done", "skip", "dup"):
            continue
        if s.get("create"):
            if not s.get("vendor") or not s.get("category") or s.get("vat") not in VAT_MODES:
                print(f"  ?? {k}: vendor/category/VAT missing - skipped")
                continue
            create.append((r, s))
            continue
        if not s.get("attach"):
            continue
        e = ctx.by_id.get(s.get("expense_id") or "") or ctx.by_no.get(s.get("expense_no") or "")
        if not e:
            print(f"  ?? {k}: expense {s.get('expense_id') or s.get('expense_no')} not found - skipped")
            continue
        todo.append((r, e, vat_proposal(ctx, r, e) if s.get("vat") else None))
    picks = {r["key"]: e["id"] for r, e, _ in todo}
    extra = collections.defaultdict(list)
    for r, s in create:
        if s["vendor"].strip().lower() in vnames:
            extra[vnames[s["vendor"].strip().lower()]].append(r)
    vprops = vendor_proposals(ctx, recs, picks, extra)
    vtodo = [vp for vid, vp in vprops.items() if sel.get("vendors", {}).get(vid, vp["on"])]

    for r, e, vp in todo:
        print(f"  {r.get('date')} {float(r['gross']):>9.2f}  -> Ausgabe {e.get('number')} {e['date']} {ctx.vname(e)[:28]:28}"
              f"{'  USt ' + vat_text(vp) if vp else ''}   [{r['file']}{' S.' + ','.join(map(str, r['pages'])) if r['_n'] > 1 else ''}]")
    for r, s in create:
        isnew = s["vendor"].strip().lower() not in vnames
        print(f"  {r.get('date')} {float(r['gross']):>9.2f}  NEU  {s['vendor'][:30]:30}{' (neuer Lieferant)' if isnew else ''}"
              f"  [{s['category']}{' (neue Kategorie)' if s['category'].lower() not in cat_ids else ''}, "
              f"{VAT_MODES[s['vat']][0]}]   [{r['file']}]")
    for vp in vtodo:
        print(f"  Lieferant {vp['name']}: {vp['show_old'] or '-'}  ->  {vp['show_new']}")
    print(f"\n{len(todo)} receipts to attach, {len(create)} new expenses, {sum(1 for t in todo if t[2])} VAT corrections, "
          f"{len(vtodo)} vendor updates")
    if not commit:
        print("dry run - add --commit to write")
        return

    RUNS.mkdir(parents=True, exist_ok=True)
    run_id = dt.datetime.now().strftime("belege-%Y%m%d-%H%M%S")
    log = {"run": run_id, "attached": [], "created": [], "created_vendors": [], "created_categories": [], "vendors": []}
    path = RUNS / f"{run_id}.json"
    save = lambda: path.write_text(json.dumps(log, indent=1, ensure_ascii=False))
    for r, s in create:
        key = s["vendor"].strip().lower()
        if key not in vnames:  # new vendor with the receipt's address
            body = {"name": s["vendor"].strip(), "country_id": ctx.cid.get(r.get("country") or "AT", ctx.cid["AT"])}
            if r.get("vat_number"):
                body["vat_number"] = r["vat_number"]
            if r.get("address_confidence") == "high":
                body.update(address1=r.get("street") or "", postal_code=r.get("postal_code") or "", city=r.get("city") or "")
            vnames[key] = ctx.api.req("POST", "vendors", body)["data"]["id"]
            log["created_vendors"].append(vnames[key])
            save()
            print(f"  created vendor {body['name']}")
        if s["category"].lower() not in cat_ids:
            cat_ids[s["category"].lower()] = ctx.api.req("POST", "expense_categories",
                                                         {"name": s["category"], "color": "#2f6b4f"})["data"]["id"]
            log["created_categories"].append(cat_ids[s["category"].lower()])
            save()
            print(f"  created category {s['category']}")
        paid = {"cash": "bar bezahlt"}.get(r.get("payment"), "nicht über das Geschäftskonto bezahlt (anderes Konto/privat)")
        body = {"vendor_id": vnames[key], "category_id": cat_ids[s["category"].lower()], "amount": float(r["gross"]),
                "date": r["date"], "payment_date": r["date"], "currency_id": "3",
                "payment_type_id": "2" if r.get("payment") == "cash" else "",
                "transaction_reference": f"Beleg, {paid}",
                "private_notes": " · ".join(filter(None, [VAT_MODES[s["vat"]][1], f"Land: {r.get('country') or 'AT'}",
                                                         receipt_tag(r)])),
                **tax_fields(ctx, r, s["vat"])}
        e = ctx.api.req("POST", "expenses", body)["data"]
        after = upload(ctx.api, e["id"], attach_name(r), pdf_bytes(idx, r, r["_n"]))
        log["created"].append({"key": r["key"], "expense_id": e["id"],
                               "documents": [x["id"] for x in after.get("documents") or []]})
        save()
        print(f"  created expense {e.get('number')} {s['vendor']} {r['gross']} + receipt")
    for r, e, vp in todo:
        before = {x["id"] for x in ctx.api.req("GET", f"expenses/{e['id']}")["data"].get("documents") or []}
        after = upload(ctx.api, e["id"], attach_name(r), pdf_bytes(idx, r, r["_n"]))
        docs = [x["id"] for x in after.get("documents") or [] if x["id"] not in before]
        x = ctx.api.req("GET", f"expenses/{e['id']}")["data"]
        old = {k: x.get(k) for k in ("private_notes", *TAX_FIELDS)}
        tag = receipt_tag(r)
        if tag not in (x.get("private_notes") or ""):
            x["private_notes"] = " · ".join(filter(None, [x.get("private_notes"), tag]))
        if vp:
            x.update(vp)
        ctx.api.req("PUT", f"expenses/{e['id']}", x)
        log["attached"].append({"key": r["key"], "expense_id": e["id"], "documents": docs, "old": old})
        save()
        print(f"  attached {r['key']} -> {e.get('number')}")
    for vp in vtodo:
        v = ctx.api.req("GET", f"vendors/{vp['vendor_id']}")["data"]
        log["vendors"].append({"vendor_id": vp["vendor_id"], "old": {k: v.get(k) or "" for k in VENDOR_FIELDS}})
        save()
        ctx.api.req("PUT", f"vendors/{vp['vendor_id']}", vp["new"])
        print(f"  updated vendor {vp['name']}")
    save()
    print(f"done, logged as {run_id} (undo: --rollback {run_id} --commit)")


def rollback(api, run, commit):
    runs = sorted(RUNS.glob("*.json")) if RUNS.exists() else []
    active = [f for f in runs if not json.loads(f.read_text()).get("rolled_back")]
    f = (active[-1] if active else None) if run == "last" else RUNS / f"{run}.json"
    if not f or not f.exists():
        sys.exit(f"run not found: {run}")
    log = json.loads(f.read_text())
    print(f"{f.stem}: remove {sum(len(a['documents']) for a in log['attached'])} documents from "
          f"{len(log['attached'])} expenses (notes/VAT restored), delete {len(log.get('created', []))} created expenses "
          f"{len(log.get('created_vendors', []))} created vendors, {len(log.get('created_categories', []))} categories, restore {len(log['vendors'])} vendors")
    if not commit:
        print("dry run - add --commit")
        return
    created = [c["expense_id"] for c in log.get("created", [])]
    for k in range(0, len(created), 100):
        api.req("POST", "expenses/bulk", {"action": "delete", "ids": created[k:k + 100]})
    if log.get("created_vendors"):
        api.req("POST", "vendors/bulk", {"action": "delete", "ids": log["created_vendors"]})
    if log.get("created_categories"):
        api.req("POST", "expense_categories/bulk", {"action": "delete", "ids": log["created_categories"]})
    for a in log["attached"]:
        for doc in a["documents"]:
            api.req("DELETE", f"documents/{doc}")
        x = api.req("GET", f"expenses/{a['expense_id']}")["data"]
        x.update(a["old"])
        api.req("PUT", f"expenses/{a['expense_id']}", x)
    for v in reversed(log["vendors"]):
        api.req("PUT", f"vendors/{v['vendor_id']}", v["old"])
    log["rolled_back"] = True
    f.write_text(json.dumps(log, indent=1, ensure_ascii=False))
    print("rolled back")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", metavar="SELECTION")
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--runs", action="store_true")
    ap.add_argument("--rollback", metavar="RUN")
    ap.add_argument("--data", help="receipt data file (default belege.json; mail_belege_data.json for mail invoices)")
    a = ap.parse_args()
    load_env()
    api = api_from_env()
    if a.runs:
        for f in sorted(RUNS.glob("*.json")) if RUNS.exists() else []:
            log = json.loads(f.read_text())
            print(f"  {f.stem}  {len(log['attached']):3} attached  {len(log.get('created', [])):3} new expenses  "
                  f"{len(log['vendors']):3} vendors  "
                  f"{'ROLLED BACK' if log.get('rolled_back') else 'active'}")
        return
    if a.rollback:
        return rollback(api, a.rollback, a.commit)
    global DATA, HTML, SELNAME
    if a.data:
        DATA = HERE / a.data
        stem = Path(a.data).stem.replace("_data", "")
        HTML, SELNAME = HERE / f"{stem}.html", f"{stem}_selection.json"
    recs = load_receipts()
    ctx = Ctx(api)
    match(ctx, recs, done_keys())
    if a.apply:
        return apply(ctx, recs, json.loads(Path(a.apply).read_text()), a.commit)
    write_review(ctx, recs, HTML)


PAGE = r"""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Belege → Invoice Ninja</title>
<style>
:root{--bg:#fbfaf7;--card:#fff;--ink:#1d1d1b;--mute:#6b6a65;--line:#e6e3dc;--acc:#2f6b4f;--accbg:#eef5f0;--warn:#a05a00;--warnbg:#fff5e6;--neg:#a33}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecebe6;--mute:#9a988f;--line:#33322e;--acc:#7cc29b;--accbg:#1f2c24;--warn:#e0a050;--warnbg:#2c2416;--neg:#e77}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,system-ui,sans-serif}
header{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:14px 20px;z-index:2}
h1{font-size:18px;margin:0 0 4px}h2{font-size:15px;margin:22px 0 8px}.sub,.tw{color:var(--mute);font-size:12px}
.bar{display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap}
.btn{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:7px 14px;font-weight:600;cursor:pointer}
.seg button{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:5px 10px;cursor:pointer}.seg button.on{background:var(--accbg);border-color:var(--acc)}
main{padding:10px 20px 60px;max-width:1200px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden}
td,th{padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left;font-size:13px}th{font-size:12px;color:var(--mute);font-weight:600}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr.match td:first-child{box-shadow:inset 3px 0 var(--acc)}tr.ambiguous{background:var(--warnbg)}tr.none td:first-child{box-shadow:inset 3px 0 var(--neg)}
tr.new td:first-child{box-shadow:inset 3px 0 #3a6ea5}tr.skip,tr.dup,tr.done{color:var(--mute)}.newf{display:grid;gap:4px}.why{font-size:11px;color:var(--warn)}.note{font-size:11px;color:var(--mute)}
select,input[type=text]{font:inherit;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:5px;padding:3px 5px;max-width:100%}
input[type=checkbox]{width:16px;height:16px;accent-color:var(--acc)}
.toast{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--ink);color:var(--bg);padding:8px 14px;border-radius:8px;display:none}
</style></head><body>
<header><h1>Belege → Invoice Ninja</h1>
<div class="sub">Jeder Beleg wird an die gewählte Ausgabe gehängt. Grün = eindeutig, gelb = bitte prüfen, blau = nicht über das Geschäftskonto bezahlt: neue Ausgabe aus dem Beleg (Lieferant, Kategorie, USt prüfen) – oder eine Ausgabe-Nr. eintragen, dann wird nur angehängt. USt wird nur geändert, wo angehakt. Diese Seite lädt nichts hoch.</div>
<div class="bar"><div class="seg" id="flt"><button data-v="all" class="on">Alle</button><button data-v="todo">Zu prüfen</button><button data-v="new">Neue Ausgaben</button><button data-v="rest">Übersprungen</button></div>
<button class="btn" id="save">Auswahl speichern</button><span class="tw" id="stats"></span></div></header>
<main><table><thead><tr><th>Anhängen</th><th>Datum</th><th>Beleg</th><th>Betrag</th><th>USt Beleg</th><th>Ausgabe in Invoice Ninja</th><th>USt ändern</th></tr></thead><tbody id="rows"></tbody></table>
<h2>Lieferanten: Adresse, Land, UID aus den Belegen</h2>
<table><thead><tr><th>Ändern</th><th>Lieferant</th><th>bisher</th><th>neu (aus Beleg)</th></tr></thead><tbody id="vend"></tbody></table>
<p class="tw">Vorschläge gelten für die vorgeschlagene Zuordnung. Änderst du oben eine Zuordnung, berechnet <code>--apply</code> die Lieferanten-Vorschläge neu (Häkchen hier bleiben gültig).</p></main>
<datalist id="vl"></datalist><div class="toast" id="toast"></div>
<script>
const ROWS=__ROWS__, VENDORS=__VENDORS__, VLIST=__VENDORLIST__, CATS=__CATS__, CATS_NEW=__CATSNEW__, VATM=__VATMODES__;
const KEY='belege-review:'+ROWS.length;
let st={};try{st=JSON.parse(localStorage.getItem(KEY)||'{}')}catch(e){}
ROWS.forEach(r=>{const s=(st.rows||{})[r.key];r.attach=s?s.attach:(r.attach_default!==false&&['match','ambiguous'].includes(r.status));r.sel=s?s.sel:(r.pick||'');r.no=s?s.no:'';r.vat=s?s.vat:r.vat_on;if(r.new){r.create=s&&'create'in s?s.create:(r.new.create!==false);r.nv=s&&s.nv||r.new.vendor;r.nc=s&&s.nc||r.new.category;r.nvat=s&&s.nvat||r.new.vat}});
VENDORS.forEach(v=>{const s=(st.vendors||{})[v.vendor_id];if(s!==undefined)v.on=s});
const persist=()=>{try{localStorage.setItem(KEY,JSON.stringify({rows:Object.fromEntries(ROWS.map(r=>[r.key,{attach:r.attach,sel:r.sel,no:r.no,vat:r.vat,create:r.create,nv:r.nv,nc:r.nc,nvat:r.nvat}])),vendors:Object.fromEntries(VENDORS.map(v=>[v.vendor_id,v.on]))}))}catch(e){}};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=n=>n==null?'?':(+n).toLocaleString('de-AT',{minimumFractionDigits:2,maximumFractionDigits:2});
let flt='all';
function vis(r){if(flt==='todo')return ['ambiguous','none','new'].includes(r.status);if(flt==='new')return r.status==='new';if(flt==='rest')return ['skip','dup','done'].includes(r.status);return true}
function render(){
 document.getElementById('rows').innerHTML=ROWS.map((r,i)=>{if(!vis(r))return'';const passive=['skip','dup','done'].includes(r.status);
  const opts=r.cands.map(c=>`<option value="${c.id}" ${c.id===r.sel?'selected':''}>${esc(c.number)} · ${c.date} · ${fmt(c.amount)} · ${esc(c.vendor)} · ${esc(c.tax)}${c.docs?' · hat '+c.docs+' Dok.':''}</option>`).join('');
  const newf=r.new&&!r.no?`<div class="newf"><label><input type="checkbox" data-i="${i}" class="cre" ${r.create?'checked':''}> neue Ausgabe anlegen</label>
   <input type="text" list="vl" data-i="${i}" class="nv" value="${esc(r.nv)}" placeholder="Lieferant">${VLIST.includes(r.nv)?'':'<span class="why">neuer Lieferant</span>'}
   <select data-i="${i}" class="nc">${CATS.map(c=>`<option value="${esc(c)}" ${c===r.nc?'selected':''}>${esc(c)}${CATS_NEW.includes(c)?' (neu)':''}</option>`).join('')}</select>
   <select data-i="${i}" class="nvat">${Object.entries(VATM).map(([k,l])=>`<option value="${k}" ${k===r.nvat?'selected':''}>${esc(l)}</option>`).join('')}</select></div>`:'';
  const exp=passive?'':newf+`<select data-i="${i}" class="sel" ${r.new?'hidden':''}><option value="">— keine —</option>${opts}</select><br><input type="text" data-i="${i}" class="no" placeholder="${r.new?'statt dessen anhängen an Ausgabe-Nr.':'oder Ausgabe-Nr.'}" value="${esc(r.no)}" size="${r.new?24:12}">`;
  return `<tr class="${r.status}"><td>${passive||(r.new&&!r.no)?'':`<input type="checkbox" data-i="${i}" class="att" ${r.attach?'checked':''}>`}</td><td>${r.date||'?'}</td>
  <td><b>${esc(r.merchant)}</b>${r.legal&&r.legal!==r.merchant?'<br><span class="note">'+esc(r.legal)+'</span>':''}<br><span class="note">${esc(r.file)}${r.pages&&r.pages.length&&r.file.includes('zusammengef')?' · S. '+r.pages.join(','):''}</span>
  ${r.why?'<br><span class="why">'+esc(r.why)+'</span>':''}${r.notes?'<br><span class="note">'+esc(r.notes)+'</span>':''}</td>
  <td class="n">${fmt(r.gross)}</td><td>${esc(r.vat)}</td><td>${exp}</td>
  <td>${r.vat_prop?`<label><input type="checkbox" data-i="${i}" class="vat" ${r.vat?'checked':''}> → ${esc(r.vat_prop)}</label>`:''}</td></tr>`}).join('');
 document.getElementById('vend').innerHTML=VENDORS.map((v,i)=>`<tr><td><input type="checkbox" data-v="${i}" class="von" ${v.on?'checked':''}></td><td><b>${esc(v.name)}</b></td><td>${esc(v.show_old)||'<span class="note">leer / Afghanistan</span>'}</td><td>${esc(v.show_new)}</td></tr>`).join('')||'<tr><td colspan=4 class="tw">keine</td></tr>';
 const a=ROWS.filter(r=>!r.new&&r.attach&&(r.sel||r.no)||r.new&&r.no&&r.attach).length,c=ROWS.filter(r=>r.new&&!r.no&&r.create).length;document.getElementById('stats').textContent=`${a} Belege an bestehende Ausgaben · ${c} neue Ausgaben · ${VENDORS.filter(v=>v.on).length} Lieferanten aktualisiert`;
}
document.addEventListener('change',e=>{const t=e.target,r=ROWS[t.dataset.i];
 if(t.classList.contains('att'))r.attach=t.checked;else if(t.classList.contains('sel')){r.sel=t.value;if(t.value)r.attach=true}
 else if(t.classList.contains('no')){r.no=t.value.trim();if(r.no)r.attach=true}else if(t.classList.contains('vat'))r.vat=t.checked;
 else if(t.classList.contains('cre'))r.create=t.checked;else if(t.classList.contains('nv'))r.nv=t.value.trim();
 else if(t.classList.contains('nc'))r.nc=t.value;else if(t.classList.contains('nvat'))r.nvat=t.value;
 else if(t.classList.contains('von'))VENDORS[t.dataset.v].on=t.checked;persist();render()});
document.getElementById('flt').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;flt=b.dataset.v;[...b.parentNode.children].forEach(x=>x.classList.toggle('on',x===b));render()});
document.getElementById('save').addEventListener('click',()=>{
 const out={created:new Date().toISOString(),rows:Object.fromEntries(ROWS.filter(r=>!['skip','dup','done'].includes(r.status)).map(r=>[r.key,r.new&&!r.no?{create:!!r.create,vendor:r.nv,category:r.nc,vat:r.nvat}:{attach:r.attach&&!!(r.sel||r.no),expense_id:r.no?'':r.sel,expense_no:r.no,vat:r.vat}])),vendors:Object.fromEntries(VENDORS.map(v=>[v.vendor_id,v.on]))};
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(out,null,1)],{type:'application/json'}));a.download='__SELNAME__';a.click();
 const t=document.getElementById('toast');t.textContent='__SELNAME__ in Downloads gespeichert – in den Ninja-Ordner verschieben';t.style.display='block';setTimeout(()=>t.style.display='none',4000)});
document.getElementById('vl').innerHTML=VLIST.map(v=>`<option value="${esc(v)}">`).join('');
render();
</script></body></html>"""

if __name__ == "__main__":
    main()
