#!/usr/bin/env python3
"""Export outgoing invoices from Invoice Ninja as a BMD import file (Excel), plus the invoice PDFs.

  ./ninja2bmd.py --init "<advisor workbook>.xlsx"   # build bmd_config.json from the advisor's debtor list
  ./ninja2bmd.py 2025-01                            # one month  -> BMD-Export-2025-01/
  ./ninja2bmd.py 2025                               # whole year -> BMD-Export-2025/

bmd_config.json (local, not in git) holds revenue accounts, tax codes and the debtor account per client.
Clients without a debtor account get the next free number and are listed on the sheet "Neue Debitoren".
Columns follow the BMD booking import: satzart, konto, gkonto, belegnr, belegdatum, buchsymbol,
buchcode, prozent, steuercode, betrag, steuer, text, dokument.
"""
import json
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import camt2ninja as c  # noqa: E402

CONFIG = HERE / "bmd_config.json"
DEFAULT = {
    "revenue": {  # tax class -> revenue account, BMD tax code, percent
        "AT20": {"gkonto": 4000, "steuercode": 1, "prozent": 20, "name": "Inland 20 %"},
        "RC_EU": {"gkonto": 4113, "steuercode": 77, "prozent": 0, "name": "EU sonstige Leistung, Reverse Charge"},
    },
    "country_no": {"40": 1, "276": 2, "56": 4, "348": 16},  # Invoice Ninja country id -> BMD Land-Nr
    "debtor_first_new": 200021,
    "invoice_class": {},  # invoice number -> tax class for the whole invoice (advisor's decision)
    "debtors": {},  # client id -> {"konto": 200001, "name": "...", "new": false, "revenue_class": optional override}
}
PAID_OR_SENT = ("2", "3", "4")  # sent, partial, paid; drafts (1) and cancelled (5) / reversed (6) are left out


def norm(s):
    s = re.sub(r"\b(gmbh|e\.?\s?u\.?|kg|og|bvba|kft|co)\b", "", (s or "").lower())
    return re.sub(r"[^a-z0-9]", "", s)


def tax_class(name):
    name = (name or "").lower()
    if "reverse" in name:
        return "RC_EU"
    if "steuerbefreit" in name:
        return "EXEMPT"
    return "AT20"


def init(workbook, api):
    from openpyxl import load_workbook
    ws = load_workbook(workbook)["Debitoren"]
    deb = [(r[0], r[1], r[2], r[3]) for r in ws.iter_rows(min_row=2, values_only=True) if r[0]]
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else DEFAULT
    clients = sorted((x for x in api.all("clients") if not x.get("is_deleted")), key=lambda x: x["name"].lower())
    nxt = max([cfg["debtor_first_new"] - 1] + [v["konto"] for v in cfg["debtors"].values()]) + 1
    for cl in clients:
        if cl["id"] in cfg["debtors"]:
            continue
        hit = None
        uid = (cl.get("vat_number") or "").replace(" ", "")
        for k, n, u, vn in deb:
            if uid and u and uid == u.replace(" ", ""):
                hit = k
                break
        if not hit:
            a = norm(cl["name"])
            for k, n, u, vn in deb:
                b, b2 = norm(f"{n}{vn or ''}"), norm(f"{vn or ''}{n}")
                if a and (a in (b, b2) or (len(a) > 5 and (a in b or b in a)) or (len(b) > 5 and a.startswith(b[:8]))):
                    hit = k
                    break
        if hit:
            cfg["debtors"][cl["id"]] = {"konto": hit, "name": cl["name"], "new": False}
        else:
            cfg["debtors"][cl["id"]] = {"konto": nxt, "name": cl["name"], "new": True}
            nxt += 1
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
    old = sum(1 for v in cfg["debtors"].values() if not v["new"])
    print(f"{old} clients matched to existing debtor accounts, {len(cfg['debtors']) - old} new -> {CONFIG}")


def pdf(api, inv, dest):
    r = urllib.request.Request(f"{api.url}/api/v1/invoices/{inv['id']}/download",
                               headers={"X-API-TOKEN": api.token, "X-Requested-With": "XMLHttpRequest"})
    with urllib.request.urlopen(r, timeout=120, context=api.ctx) as resp:
        dest.write_bytes(resp.read())


def export(period, api):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    cfg = json.loads(CONFIG.read_text())
    clients = {x["id"]: x for x in api.all("clients")}
    invoices = sorted((i for i in api.all("invoices") if i["date"].startswith(period) and not i.get("is_deleted")),
                      key=lambda i: i["number"])
    out = HERE / f"BMD-Export-{period}"
    (out / "Belege").mkdir(parents=True, exist_ok=True)

    rows, skipped, new_debtors = [], [], {}
    for inv in invoices:
        cl = clients.get(inv["client_id"], {})
        if str(inv["status_id"]) not in PAID_OR_SENT:
            why = {"1": "Entwurf", "5": "storniert", "6": "storniert (reversed)"}.get(str(inv["status_id"]), "Status " + str(inv["status_id"]))
            skipped.append((inv["number"], inv["date"], cl.get("name", ""), float(inv["amount"]), why))
            continue
        deb = cfg["debtors"].get(inv["client_id"])
        if not deb:
            sys.exit(f"client {cl.get('name')} has no debtor account - run --init again")
        if deb["new"]:
            new_debtors[deb["konto"]] = cl
        # split net by tax class (invoice-level tax applies to all lines)
        net = {}
        for li in inv["line_items"]:
            k = (cfg.get("invoice_class", {}).get(inv["number"]) or deb.get("revenue_class")
                 or tax_class(li.get("tax_name1") or inv.get("tax_name1")))
            net[k] = net.get(k, 0) + float(li.get("line_total") or 0)
        total_net = sum(net.values()) or 1
        inv_net = float(inv["amount"]) - float(inv.get("total_taxes") or 0)
        num = int(re.sub(r"\D", "", inv["number"].split("/")[-1]) or 0)
        doc = inv["number"].replace("/", "-") + ".pdf"
        for k, n in net.items():
            if k not in cfg["revenue"]:
                sys.exit(f"{inv['number']}: tax class {k} has no revenue account in bmd_config.json")
            rv = cfg["revenue"][k]
            n = round(inv_net * n / total_net, 2)  # keeps invoice discounts
            forced = inv["number"] in cfg.get("invoice_class", {}) or "revenue_class" in deb
            if rv["prozent"] and (forced or not float(inv.get("total_taxes") or 0)):
                # tax class set by the advisor (whole invoice taxable): the VAT is contained in the amount
                n = round(n + float(inv.get("total_taxes") or 0) * (n / inv_net if inv_net else 0), 2)
                tax = round(n * rv["prozent"] / (100 + rv["prozent"]), 2)
                n = round(n - tax, 2)
            else:
                tax = round(n * rv["prozent"] / 100, 2)
            rows.append([0, deb["konto"], rv["gkonto"], num, date.fromisoformat(inv["date"]), "AR", 1,
                         rv["prozent"], rv["steuercode"], round(n + tax, 2), -tax,
                         f"{inv['number']} {cl.get('name', '')}"[:60], doc])
        # rounding check against the invoice total
        diff = round(float(inv["amount"]) - sum(r[9] for r in rows if r[3] == num), 2)
        if diff:
            rows[-1][9] = round(rows[-1][9] + diff, 2)
            rows[-1][10] = round(rows[-1][10] - diff, 2)
        pdf(api, inv, out / "Belege" / doc)

    wb = Workbook()
    ws = wb.active
    ws.title = "AR"
    head = ["satzart", "konto", "gkonto", "belegnr", "belegdatum", "buchsymbol", "buchcode", "prozent",
            "steuercode", "betrag", "steuer", "text", "dokument"]
    ws.append(head)
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows(min_row=2):
        row[4].number_format = "DD.MM.YYYY"
        row[9].number_format = row[10].number_format = "0.00"  # BMD: 2 decimals, no thousands separator
    for col, w in zip("ABCDEFGHIJKLM", [8, 10, 9, 9, 12, 11, 10, 9, 11, 12, 11, 48, 22]):
        ws.column_dimensions[col].width = w

    ws2 = wb.create_sheet("Neue Debitoren")
    ws2.append(["Kto-Nr", "Nachname", "UID-Nummer", "Vorname", "Plz", "Ort", "Straße", "Land-Nr"])
    for k, cl in sorted(new_debtors.items()):
        ws2.append([k, cl.get("name"), cl.get("vat_number") or None, None, cl.get("postal_code") or None,
                    cl.get("city") or None, cl.get("address1") or None, cfg["country_no"].get(str(cl.get("country_id")))])
    ws3 = wb.create_sheet("Nicht exportiert")
    ws3.append(["Rechnung", "Datum", "Kunde", "Betrag", "Grund"])
    for s in skipped:
        ws3.append(list(s))
    for s in wb.worksheets:
        for cell in s[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
    f = out / f"BMD-AR-{period}.xlsx"
    wb.save(f)
    gross = sum(r[9] for r in rows)
    print(f"{len({r[3] for r in rows})} invoices, {len(rows)} booking lines, {gross:,.2f} gross, "
          f"{len(new_debtors)} new debtors, {len(skipped)} skipped -> {f}")


def main():
    c.load_env()
    api = c.api_from_env()
    if len(sys.argv) >= 3 and sys.argv[1] == "--init":
        return init(sys.argv[2], api)
    if len(sys.argv) == 2 and re.fullmatch(r"\d{4}(-\d\d)?", sys.argv[1]):
        if not CONFIG.exists():
            sys.exit("bmd_config.json missing - run --init first")
        return export(sys.argv[1], api)
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
