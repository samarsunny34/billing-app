#!/usr/bin/env python3
"""Billing App for Shops — by Samar Sunny (samar.sunny34@gmail.com, 03052503676).

Single-file desktop app (Tkinter + SQLite, no extra installs).
Pages: Bill, Saved Items, Old Bills, Suppliers, Report, Settings.
"""
import csv
import hashlib
import io
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0])) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "billing_data.db")

AUTO_BACKUP_KEEP = 8
AUTO_BACKUP_EVERY_DAYS = 7
_AUTO_BACKUP_RE = re.compile(r"^billing_data_(\d{4}-\d{2}-\d{2})\.db$")


def resource_path(name):
    """Bundled file (icon) path: PyInstaller temp folder when frozen,
    otherwise beside main.py."""
    base = getattr(sys, "_MEIPASS", None) or APP_DIR
    return os.path.join(base, name)


def safe_filename_part(text, fallback="client"):
    """Filesystem-safe piece of a filename: 'hafiz kanwal' -> 'hafiz-kanwal'."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", str(text or "").strip())
    safe = re.sub(r"-{2,}", "-", safe).strip("-_")
    return safe or fallback


def _bill_date_value(bill, today=None):
    raw = str((bill or {}).get("bill_date") or "").strip()
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return today or date.today()


def bill_pdf_path(bill, app_dir=None, today=None, create=True):
    """Bills/YYYY-MM/YYYY-MM-DD_BILL-xxxxxx_client.pdf beside the exe.
    Deterministic, so reprinting the same bill overwrites the same file."""
    bill = bill or {}
    when = _bill_date_value(bill, today)
    folder = os.path.join(app_dir or APP_DIR, "Bills", when.strftime("%Y-%m"))
    if create:
        os.makedirs(folder, exist_ok=True)
    name = (f"{when.isoformat()}_{safe_filename_part(bill.get('bill_no'), 'BILL')}"
            f"_{safe_filename_part(bill.get('client'))}.pdf")
    return os.path.join(folder, name)


def list_auto_backups(backup_dir):
    """[(date, path)] of weekly auto backups, oldest first."""
    found = []
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return found
    for name in names:
        m = _AUTO_BACKUP_RE.match(name)
        if not m:
            continue
        try:
            found.append((date.fromisoformat(m.group(1)),
                          os.path.join(backup_dir, name)))
        except ValueError:
            continue
    return sorted(found)


def auto_backup_due(backup_dir, today=None):
    """True when there is no weekly backup, or the newest is over
    AUTO_BACKUP_EVERY_DAYS old."""
    backups = list_auto_backups(backup_dir)
    if not backups:
        return True
    return ((today or date.today()) - backups[-1][0]).days > AUTO_BACKUP_EVERY_DAYS


def prune_auto_backups(backup_dir, keep=AUTO_BACKUP_KEEP):
    """Delete oldest weekly backups beyond the newest `keep`. Returns
    the paths removed. Other files in the folder are never touched."""
    backups = list_auto_backups(backup_dir)
    removed = []
    for _when, path in backups[:-keep] if keep > 0 else backups:
        try:
            os.remove(path)
            removed.append(path)
        except OSError:
            pass
    return removed


def make_auto_backup(db_path=None, app_dir=None, today=None,
                     keep=AUTO_BACKUP_KEEP):
    """Weekly backup on startup: Backup/billing_data_YYYY-MM-DD.db,
    keeping the newest `keep`. Returns the new path, or None when a
    recent backup already exists (rotation still runs)."""
    db_path = db_path or DB_PATH
    backup_dir = os.path.join(app_dir or APP_DIR, "Backup")
    today = today or date.today()
    if not os.path.exists(db_path):
        return None
    os.makedirs(backup_dir, exist_ok=True)
    dest = os.path.join(backup_dir, f"billing_data_{today.isoformat()}.db")
    made = None
    if auto_backup_due(backup_dir, today) and not os.path.exists(dest):
        shutil.copyfile(db_path, dest)
        made = dest
    prune_auto_backups(backup_dir, keep)
    return made


def is_valid_backup(path):
    """True only for a real Billing App database file."""
    if not path or not os.path.isfile(path):
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return {"settings", "items", "bills"} <= tables


def restore_backup(src, db_path=None, app_dir=None, now=None):
    """Replace the live database with `src`. The current database is
    first copied to Backup/billing_data_before_restore_<stamp>.db so a
    wrong restore can be undone. Caller must close any open connection
    to db_path first (Windows locks the file). Returns safety path."""
    db_path = db_path or DB_PATH
    if not is_valid_backup(src):
        raise ValueError("That file is not a Billing App backup.")
    if os.path.abspath(src) == os.path.abspath(db_path):
        raise ValueError("That is the current data file, not a backup.")
    backup_dir = os.path.join(app_dir or APP_DIR, "Backup")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y-%m-%d_%H%M%S")
    safety = os.path.join(
        backup_dir, f"billing_data_before_restore_{stamp}.db")
    if os.path.exists(db_path):
        shutil.copyfile(db_path, safety)
    tmp = db_path + ".restore-tmp"
    shutil.copyfile(src, tmp)
    os.replace(tmp, db_path)
    return safety if os.path.exists(safety) else None


def _windows_desktop_dir():
    """Real Desktop folder (honours OneDrive redirection), no admin."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer"
                r"\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        folder = os.path.expandvars(value)
        if folder:
            return folder
    except Exception:
        pass
    profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(profile, "Desktop")


def _ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def ensure_desktop_shortcut(exe_path=None, desktop_dir=None, platform=None,
                            runner=None):
    """Create/update 'Billing App.lnk' on the Desktop pointing at the
    exe, with the exe folder as working directory (data stays beside
    the exe, e.g. on D:). Runs every startup, so moving the folder
    fixes the shortcut next launch. Windows + frozen exe only; returns
    (shortcut_path, existed_before) or None when not applicable."""
    platform = sys.platform if platform is None else platform
    if not platform.startswith("win"):
        return None
    if exe_path is None:
        if not getattr(sys, "frozen", False):
            return None
        exe_path = os.path.abspath(sys.executable)
    exe_path = os.path.abspath(exe_path)
    desktop_dir = desktop_dir or _windows_desktop_dir()
    os.makedirs(desktop_dir, exist_ok=True)
    shortcut = os.path.join(desktop_dir, "Billing App.lnk")
    existed = os.path.exists(shortcut)
    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
        f"{_ps_quote(shortcut)});"
        f"$s.TargetPath={_ps_quote(exe_path)};"
        f"$s.WorkingDirectory={_ps_quote(os.path.dirname(exe_path))};"
        f"$s.IconLocation={_ps_quote(exe_path + ',0')};"
        "$s.Description='Billing App for Shops';$s.Save()")
    run = runner or subprocess.run
    run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        check=True, capture_output=True, timeout=30)
    return shortcut, existed

NAVY = "#0d47a1"
GREY_BG = "#f0f2f5"
RED = "#c62828"
GREEN = "#2e7d32"

# Phone sync (Android companion): fixed protocol, see Phone Orders page.
SYNC_PORT = 8765
MAX_PHONE_DEVICES = 10  # ACTIVE mobiles at one time, not lifetime total
STALE_DEVICE_DAYS = 30
_PHONE_LOCK = threading.RLock()  # serialises register/sync/billing across threads


def device_is_stale(last_sync, today=None):
    """Active mobile not synced for 30+ days: suggest disabling it.
    Disabling frees one of the 10 active slots; order history stays."""
    try:
        seen = datetime.fromisoformat(str(last_sync or "")).date()
    except ValueError:
        return False
    return ((today or date.today()) - seen).days >= STALE_DEVICE_DAYS


class SyncError(Exception):
    """Phone-sync failure carrying the HTTP status to return."""

    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload or {}

SAMPLE_ITEMS = [
    ("Sugar 1kg", 12500, 100, 120), ("Tea Leaves 250g", 340, 380, 450),
    ("Cooking Oil 1L", 180, 540, 620), ("Washing Powder 500g", 520, 150, 180),
    ("Soap Lifebuoy", 1500, 48, 60), ("Biscuits Pack", 900, 82, 100),
    ("Milk 1L", 240, 115, 140), ("Rice 1kg", 3000, 175, 210),
    ("Salt 500g", 800, 38, 50), ("Black Pepper 100g", 150, 180, 220),
    ("Toothpaste", 420, 105, 130), ("Detergent Bar", 650, 36, 45),
    ("Noodles Pack", 1100, 55, 70), ("Matchbox", 5000, 10, 15),
    ("Chips Pack", 750, 64, 80),
]


def money(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = 0
    return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"


def num(v, default=0.0):
    try:
        return float(str(v).replace(",", "").strip() or default)
    except (TypeError, ValueError):
        return default


def compute_totals(items, discount=0, previous=0, paid=0):
    subtotal = sum(num(i["qty"]) * num(i["price"]) for i in items)
    grand = subtotal - num(discount) + num(previous)
    balance = grand - num(paid)
    return subtotal, grand, balance


def name_starts_with(value, typed):
    """Starts-with search (Samar 2026-12-27): the name, or any word in
    the name, must START with the typed text. Typing 'a' matches
    'Ahmed' and 'Hafiz Ahmed' but NOT 'hafiz' (a is mid-word there),
    so search stays short and useful with hundreds of clients."""
    t = str(typed or "").strip().lower()
    if not t:
        return True
    low = str(value or "").strip().lower()
    if low.startswith(t):
        return True
    # any word (split on space / punctuation) starting with typed text;
    # also handles a typed phrase starting at a word boundary
    return (" " + t) in (" " + re.sub(r"[^0-9a-z]+", " ", low))


def prefix_match(value, typed):
    """Phone / ID / bill number / barcode: starts-with only."""
    t = str(typed or "").strip().lower()
    return not t or str(value or "").strip().lower().startswith(t)


def suggestion_matches(values, typed, limit=8):
    """Suggestions while typing: exact match first, then names starting
    with the typed text, then names with a word starting with it.
    Mid-word letters never match ('a' must not bring 'hafiz'). An exact
    match must stay visible (typing 'pen' keeps 'pen' before 'pencil')."""
    t = str(typed or "").strip().lower()
    if not t:
        return []
    exact, prefix, word = [], [], []
    for v in values:
        low = str(v).strip().lower()
        if low == t:
            exact.append(v)
        elif low.startswith(t):
            prefix.append(v)
        elif name_starts_with(v, t):
            word.append(v)
    return (exact + prefix + word)[:limit]


def suggestion_nav_index(current, key, count):
    """Arrow-key navigation in a suggestion dropdown. current is the
    highlighted row (-1 = none yet). Down moves into / down the list,
    Up moves back up; both stop at the ends (no wrap). Returns the new
    highlighted index, or -1 when there is nothing to highlight."""
    if count <= 0:
        return -1
    if key == "Down":
        return min(current + 1, count - 1)
    if key == "Up":
        return max(current - 1, 0) if current >= 0 else -1
    return current


def item_suggestion_label(name, stock):
    """Item suggestions show every item, even with no stock left, but
    say so plainly: 'pen (0 stock)'."""
    return f"{name} (0 stock)" if num(stock) <= 0 else str(name)


def strip_stock_label(value):
    """'pen (0 stock)' -> 'pen' (the real item name for the entry)."""
    s = str(value or "")
    return s[:-len(" (0 stock)")] if s.endswith(" (0 stock)") else s


def normalize_barcode(code):
    """Scanners type the code then Enter. Keep it as one clean token."""
    return "".join(str(code or "").split()).strip()


def looks_like_barcode(text):
    raw = str(text or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False  # item names have spaces; a scan never does
    return len(raw) >= 6 and raw.isalnum() and sum(ch.isdigit() for ch in raw) >= 6


def add_scanned_item(bill_items, saved, qty=1, page=1):
    """Add a scanned saved item to the bill. Scanning it again only
    increases the quantity on the same line (no duplicate line)."""
    qty = num(qty) or 1
    for line in bill_items:
        if line["name"].strip().lower() == str(saved["name"]).strip().lower():
            line["qty"] = num(line["qty"]) + qty
            return line, False
    line = {"name": saved["name"], "qty": qty, "price": num(saved["sale"]),
            "purchase": num(saved["purchase"]), "page": page,
            "unit": saved.get("unit") or "Pcs"}
    bill_items.append(line)
    return line, True


def report_profit(bill_item_rows):
    """Total profit for the Report/dashboard page."""
    return sum((num(i["price"]) - num(i["purchase"])) * num(i["qty"])
               for i in bill_item_rows)


# ----- optional 4-digit PIN (off by default) -----
def valid_pin(pin):
    pin = str(pin or "").strip()
    return len(pin) == 4 and pin.isdigit()


def _hash_secret(secret, salt_hex):
    return hashlib.pbkdf2_hmac(
        "sha256", str(secret).encode(), bytes.fromhex(salt_hex), 200_000).hex()


def _new_secret_hash(secret):
    salt = secrets.token_hex(16)
    return salt, _hash_secret(secret, salt)


def purchase_price_visible(show_purchase_toggle, pin_set, unlocked):
    """Purchase price shows only if the Settings toggle is ON and the
    PIN (when one is set) has been unlocked for this session."""
    return bool(show_purchase_toggle) and (not pin_set or unlocked)


def pin_lockout_seconds(failed_tries):
    """Slow down guessing: free for 2 mistakes, then a growing wait.
    The Bill page is never locked, so the shop keeps running."""
    if failed_tries < 3:
        return 0
    return min(300, 30 * (failed_tries - 2))


def latest_pending(bills):
    """Total still owed: each bill's balance already includes the previous
    balance, so count only the latest bill per client, never the sum."""
    latest = {}
    for b in bills:
        key = b["client_id"] if b["client_id"] else (b["client"], b["phone"])
        if key not in latest or b["id"] > latest[key]["id"]:
            latest[key] = b
    return sum(max(b["balance"], 0) for b in latest.values())


# ----- Import / Export (CSV + Excel .xlsx, standard library only) -----
# Migrating shops (e.g. from Pixemsoft POS) export products/customers to
# Excel or CSV; column names vary, so headers are matched flexibly.
_PRODUCT_ALIASES = {
    "name": ("productname", "itemname", "product", "item", "name",
             "productdescription", "itemdescription"),
    "stock": ("stock", "qty", "quantity", "stockqty", "stockquantity",
              "openingstock", "currentstock", "inventory", "stockinhand"),
    "purchase": ("purchaseprice", "purchase", "costprice", "cost",
                 "buyingprice", "purchaserate", "costrate"),
    "sale": ("saleprice", "sellingprice", "sale", "price", "salesprice",
             "retailprice", "salerate", "sellingrate", "mrp"),
    "unit": ("unit", "uom", "unitname"),
    "barcode": ("barcode", "barcodeno", "barcodenumber", "barcodecode",
                "ean", "upc"),
}
_CUSTOMER_ALIASES = {
    "name": ("customername", "clientname", "customer", "client", "name"),
    "phone": ("phone", "mobile", "phoneno", "phonenumber", "mobileno",
              "mobilenumber", "contact", "contactno", "telephone"),
    "address": ("address", "customeraddress", "clientaddress", "addr",
                "homeaddress", "location"),
    "balance": ("balance", "openingbalance", "due", "dues", "remaining",
                "remainingbalance", "amountdue", "previousbalance",
                "openingdues", "creditbalance", "udhar"),
}
_UNIT_ALIASES = {
    "pcs": "Pcs", "pc": "Pcs", "piece": "Pcs", "pieces": "Pcs",
    "kg": "Kg", "kgs": "Kg", "kilogram": "Kg", "kilograms": "Kg",
    "gram": "Gram", "grams": "Gram", "g": "Gram", "gm": "Gram",
    "mann": "Mann", "maund": "Mann", "litre": "Litre", "liter": "Litre",
    "litres": "Litre", "liters": "Litre", "ltr": "Litre",
    "dozen": "Dozen", "doz": "Dozen",
}


def _norm_header(value):
    h = re.sub(r"[^a-z0-9]", "", str(value or "").lower())
    for suffix in ("pkr", "rs"):
        if h.endswith(suffix) and len(h) > len(suffix):
            h = h[: -len(suffix)]
    return h


def _parse_number(value):
    """Strict number for import: '' -> None, junk -> ValueError.
    Accepts 1,250 / Rs 1,250 / (500) meaning -500."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    t = str(value).strip()
    if not t or t == "-":
        return None
    negative = t.startswith("(") and t.endswith(")")
    t = t.strip("()").replace(",", "").replace(" ", "")
    t = re.sub(r"(?i)^(rs\.?|pkr)", "", t)
    t = re.sub(r"(?i)(rs\.?|pkr)$", "", t)
    if not t:
        return None
    result = float(t)  # raises ValueError on junk, caller marks invalid
    return -result if negative else result


def _clean_code(value):
    """Barcode/phone from a sheet: keep leading zeros, drop the '.0'
    Excel adds to numbers, remove spaces and dashes in phones."""
    t = str(value or "").strip()
    if re.fullmatch(r"\d+\.0+", t):
        t = t.split(".")[0]
    return "".join(t.split())


def _clean_phone(value):
    t = _clean_code(value).replace("-", "")
    return "" if t and set(t) == {"0"} else t


def _col_index(ref):
    letters = re.match(r"[A-Z]+", str(ref or "")).group(0)
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _read_xlsx(path):
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(
                    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
        # First sheet via workbook + rels; fall back to sheet1.xml.
        sheet_path = "xl/worksheets/sheet1.xml"
        try:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {rel.get("Id"): rel.get("Target") for rel in rels}
            first = wb.find("m:sheets/m:sheet", ns)
            target = rel_map.get(first.get(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"), "")
            if target:
                sheet_path = target.lstrip("/")
                if not sheet_path.startswith("xl/"):
                    sheet_path = "xl/" + sheet_path
        except Exception:
            pass
        root = ET.fromstring(zf.read(sheet_path))
    rows = []
    for row in root.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row"):
        cells = {}
        for cell in row.findall("m:c", ns):
            idx = _col_index(cell.get("r", "A1"))
            kind = cell.get("t", "")
            if kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter(
                    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"))
            else:
                v = cell.find("m:v", ns)
                value = "" if v is None or v.text is None else v.text
                if kind == "s" and value != "":
                    value = shared[int(float(value))]
            cells[idx] = value
        if cells:
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
    return rows


def read_table_file(path):
    """Read a .csv or .xlsx file into rows of strings (first row may be
    a title; header detection happens in parse_import_rows)."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".xlsx":
        return _read_xlsx(path)
    if ext in (".csv", ".txt"):
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            text = fh.read()
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [row for row in csv.reader(io.StringIO(text), dialect)]
    raise ValueError("Choose a CSV or Excel (.xlsx) file.")


def _col_letter(idx):
    letters = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def write_table_file(path, headers, rows):
    """Write CSV or .xlsx (by extension) with no extra installs."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".csv":
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            writer.writerows(rows)
        return
    if ext != ".xlsx":
        raise ValueError("Save as CSV or Excel (.xlsx).")
    def cell_xml(r, c, value):
        ref = f"{_col_letter(c)}{r}"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f'<c r="{ref}"><v>{value}</v></c>'
        return (f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                f'{_xml_escape(str(value if value is not None else ""))}</t></is></c>')
    sheet_rows = []
    for r, row in enumerate([headers] + list(rows), start=1):
        sheet_rows.append(f'<row r="{r}">' + "".join(
            cell_xml(r, c, v) for c, v in enumerate(row)) + "</row>")
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>')
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


def parse_import_rows(rows, kind):
    """Map sheet rows to product/customer records using flexible headers.
    Returns (records, invalid_count). Raises ValueError when no usable
    header row (with a name column) is found in the first 10 rows."""
    aliases = _PRODUCT_ALIASES if kind == "products" else _CUSTOMER_ALIASES
    header_at, columns = None, {}
    for i, row in enumerate(rows[:10]):
        found = {}
        for idx, cell in enumerate(row):
            h = _norm_header(cell)
            for field, names in aliases.items():
                if h in names and field not in found:
                    found[field] = idx
        if "name" in found and len(found) >= 2:
            header_at, columns = i, found
            break
        if "name" in found and header_at is None:
            header_at, columns = i, found
    if header_at is None:
        raise ValueError(
            "No name column found in this file. The first row should have "
            "headings like Product Name, Stock, Purchase Price, Sale Price."
            if kind == "products" else
            "No name column found in this file. The first row should have "
            "headings like Customer Name, Phone, Balance.")

    def cell(row, field):
        idx = columns.get(field)
        return row[idx] if idx is not None and idx < len(row) else ""

    records, invalid = [], 0
    for row in rows[header_at + 1:]:
        if not any(str(c).strip() for c in row):
            continue  # blank line, not an error
        name = str(cell(row, "name") or "").strip()
        if not name:
            invalid += 1
            continue
        try:
            if kind == "products":
                stock = _parse_number(cell(row, "stock")) or 0
                purchase = _parse_number(cell(row, "purchase")) or 0
                sale = _parse_number(cell(row, "sale"))
                if sale is None or sale == 0:
                    sale = purchase
                if stock < 0 or purchase < 0 or sale < 0:
                    raise ValueError("negative")
                if purchase > 0 and sale < purchase:
                    raise ValueError("sale below purchase")
                unit_raw = str(cell(row, "unit") or "").strip()
                unit = _UNIT_ALIASES.get(unit_raw.lower(), unit_raw or "Pcs")
                records.append({"name": name, "stock": stock,
                                "purchase": purchase, "sale": sale,
                                "unit": unit,
                                "barcode": normalize_barcode(
                                    _clean_code(cell(row, "barcode")))})
            else:
                balance = _parse_number(cell(row, "balance")) or 0
                records.append({"name": name,
                                "phone": _clean_phone(cell(row, "phone")),
                                "address": str(cell(row, "address") or "").strip(),
                                "balance": balance})
        except (ValueError, TypeError):
            invalid += 1
    return records, invalid


class DB:
    def __init__(self, path=DB_PATH):
        self.path = path
        # Each sync-server request opens its own DB instance/connection in
        # its own thread; busy_timeout lets GUI + server share one file.
        self.conn = sqlite3.connect(path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.init()

    def init(self):
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE,
                stock REAL DEFAULT 0, purchase REAL DEFAULT 0, sale REAL DEFAULT 0,
                barcode TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS bills(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT, bill_date TEXT,
                client TEXT, phone TEXT, subtotal REAL, discount REAL, previous REAL,
                grand REAL, paid REAL, balance REAL);
            CREATE TABLE IF NOT EXISTS clients(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT COLLATE NOCASE, phone TEXT,
                address TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS expenses(
                id INTEGER PRIMARY KEY AUTOINCREMENT, exp_date TEXT,
                name TEXT, amount REAL);
            CREATE TABLE IF NOT EXISTS bill_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bill_id INTEGER, name TEXT,
                qty REAL, price REAL, purchase REAL DEFAULT 0, page INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS suppliers(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT COLLATE NOCASE,
                phone TEXT DEFAULT '', address TEXT DEFAULT '',
                cycle TEXT DEFAULT 'Weekly');
            CREATE TABLE IF NOT EXISTS supplier_bills(
                id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_id INTEGER,
                bill_no TEXT DEFAULT '', bill_date TEXT, total REAL DEFAULT 0,
                pdf_path TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS supplier_bill_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_bill_id INTEGER,
                name TEXT, qty REAL, purchase REAL, sale REAL DEFAULT 0, unit TEXT DEFAULT 'Pcs');
            CREATE TABLE IF NOT EXISTS supplier_payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_id INTEGER,
                pay_date TEXT, amount REAL, method TEXT DEFAULT 'Cash');
            CREATE TABLE IF NOT EXISTS phone_devices(
                id INTEGER PRIMARY KEY AUTOINCREMENT, device_uuid TEXT UNIQUE,
                code TEXT UNIQUE, name TEXT, active INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                created_at TEXT, last_sync TEXT);
            CREATE TABLE IF NOT EXISTS phone_orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT, uuid TEXT UNIQUE,
                order_no TEXT UNIQUE, kind TEXT, device_code TEXT,
                client_id INTEGER, client_name TEXT, client_phone TEXT,
                order_date TEXT, created_at TEXT, synced_at TEXT,
                status TEXT, reason TEXT DEFAULT '',
                original_bill_no TEXT DEFAULT '', total REAL DEFAULT 0,
                bill_id INTEGER, printed INTEGER DEFAULT 0,
                reject_reason TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS phone_order_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, phone_order_id INTEGER,
                item_id INTEGER, name TEXT, qty REAL, unit TEXT DEFAULT 'Pcs',
                price REAL);
            """
        )
        defaults = {
            "shop_name": "My Shop", "shop_phone": "", "shop_address": "",
            "show_purchase": "0", "reduce_stock": "1", "save_whatsapp_btn": "1", "save_print_btn": "1", "theme": "white", "enter_action": "whatsapp",
            "low_stock": "20", "next_bill": "1", "next_return": "1",
            "pairing_code": "",
            # Optional PIN: empty = no PIN (default). Only salted hashes
            # are ever stored, never the PIN or recovery code itself.
            "pin_salt": "", "pin_hash": "",
            "recovery_salt": "", "recovery_hash": "",
        }
        # Migration: old databases have no client address. Add it in
        # place so every saved client/bill/balance is preserved.
        client_cols = [r[1] for r in c.execute("PRAGMA table_info(clients)")]
        if "address" not in client_cols:
            c.execute("ALTER TABLE clients ADD COLUMN address TEXT DEFAULT ''")
        c.execute("UPDATE clients SET address='' WHERE address IS NULL")
        # Migration: old databases (beside the old exe) have no barcode
        # column. Add it in place so every saved item/bill is preserved.
        item_cols = [r[1] for r in c.execute("PRAGMA table_info(items)")]
        if "barcode" not in item_cols:
            c.execute("ALTER TABLE items ADD COLUMN barcode TEXT DEFAULT ''")
        if "unit" not in item_cols:
            c.execute("ALTER TABLE items ADD COLUMN unit TEXT DEFAULT 'Pcs'")
        c.execute("UPDATE items SET unit='Pcs' WHERE unit IS NULL OR unit=''")
        bi_cols = [r[1] for r in c.execute("PRAGMA table_info(bill_items)")]
        if "unit" not in bi_cols:
            c.execute("ALTER TABLE bill_items ADD COLUMN unit TEXT DEFAULT 'Pcs'")
        c.execute("UPDATE items SET barcode='' WHERE barcode IS NULL")
        # One barcode = one item. Empty barcodes (loose items) are exempt.
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_items_barcode"
            " ON items(barcode) WHERE barcode <> ''")
        cols = [r[1] for r in c.execute("PRAGMA table_info(bills)")]
        if "client_id" not in cols:
            c.execute("ALTER TABLE bills ADD COLUMN client_id INTEGER")
        if "order_ref" not in cols:  # phone order/return number on the bill
            c.execute("ALTER TABLE bills ADD COLUMN order_ref TEXT DEFAULT ''")
        dev_cols = [r[1] for r in c.execute("PRAGMA table_info(phone_devices)")]
        if "status" not in dev_cols:  # pending / active / disabled
            c.execute("ALTER TABLE phone_devices ADD COLUMN status TEXT DEFAULT 'pending'")
            c.execute("UPDATE phone_devices SET status="
                      "CASE WHEN active=1 THEN 'active' ELSE 'disabled' END")
        for r in c.execute("SELECT id,client,phone FROM bills WHERE client_id IS NULL").fetchall():
            cid = self.find_or_create_client(r["client"] or "", r["phone"] or "", commit=False)
            c.execute("UPDATE bills SET client_id=? WHERE id=?", (cid, r["id"]))
        sbi_cols = [r[1] for r in c.execute("PRAGMA table_info(supplier_bill_items)")]
        if "sale" not in sbi_cols:
            c.execute("ALTER TABLE supplier_bill_items ADD COLUMN sale REAL DEFAULT 0")
        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        c.commit()

    def get(self, key, default=""):
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key, value):
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    # ----- optional PIN lock -----
    def pin_is_set(self):
        return bool(self.get("pin_hash"))

    def _store_secret(self, prefix, secret):
        salt, digest = _new_secret_hash(secret)
        self.set(prefix + "_salt", salt)
        self.set(prefix + "_hash", digest)

    def _check_secret(self, prefix, secret):
        salt, digest = self.get(prefix + "_salt"), self.get(prefix + "_hash")
        if not salt or not digest:
            return False
        return hmac.compare_digest(_hash_secret(str(secret).strip(), salt), digest)

    def _issue_recovery_code(self):
        code = f"{secrets.randbelow(90_000_000) + 10_000_000:08d}"
        self._store_secret("recovery", code)
        return code

    def set_pin(self, pin):
        """First-time PIN. Returns the one-time-shown recovery code."""
        if not valid_pin(pin):
            raise ValueError("PIN must be exactly 4 numbers.")
        if self.pin_is_set():
            raise ValueError("PIN is already set. Use Change PIN.")
        self._store_secret("pin", str(pin).strip())
        return self._issue_recovery_code()

    def verify_pin(self, pin):
        return self.pin_is_set() and valid_pin(pin) and self._check_secret("pin", pin)

    def change_pin(self, old_pin, new_pin):
        if not valid_pin(new_pin):
            raise ValueError("New PIN must be exactly 4 numbers.")
        if not self.verify_pin(old_pin):
            raise ValueError("Current PIN is wrong.")
        self._store_secret("pin", str(new_pin).strip())

    def remove_pin(self, pin):
        if not self.verify_pin(pin):
            raise ValueError("Current PIN is wrong.")
        for key in ("pin_salt", "pin_hash", "recovery_salt", "recovery_hash"):
            self.set(key, "")

    def regenerate_recovery(self, pin):
        if not self.verify_pin(pin):
            raise ValueError("Current PIN is wrong.")
        return self._issue_recovery_code()

    def reset_pin_with_recovery(self, recovery_code, new_pin):
        """Forgot PIN: recovery code sets a new PIN and is replaced by a
        fresh recovery code (the old code stops working)."""
        if not valid_pin(new_pin):
            raise ValueError("New PIN must be exactly 4 numbers.")
        code = "".join(str(recovery_code or "").split())
        if not (len(code) == 8 and code.isdigit()) or not self._check_secret("recovery", code):
            raise ValueError("Recovery code is wrong.")
        self._store_secret("pin", str(new_pin).strip())
        return self._issue_recovery_code()

    def reset_pin_with_reset_code(self, reset_code, new_pin, today=None):
        """Forgot PIN and recovery code both lost: Samar's dated reset
        code for this computer sets a new PIN and a fresh recovery code
        is issued (same as the recovery flow). pin_reset_code_ok and
        machine_code are defined later in this file; runtime lookup."""
        if not valid_pin(new_pin):
            raise ValueError("New PIN must be exactly 4 numbers.")
        if not pin_reset_code_ok(reset_code, machine_code(), today=today):
            raise ValueError("Reset code is wrong.")
        self._store_secret("pin", str(new_pin).strip())
        return self._issue_recovery_code()

    # ----- saved items / barcode -----
    def find_item_by_barcode(self, code):
        code = normalize_barcode(code)
        if not code:
            return None
        return self.conn.execute(
            "SELECT * FROM items WHERE barcode=? LIMIT 1", (code,)).fetchone()

    def search_items(self, query=""):
        q = str(query or "").strip()
        rows = self.conn.execute("SELECT * FROM items ORDER BY name").fetchall()
        if not q:
            return rows
        hits = [r for r in rows if name_starts_with(r["name"], q)
                or prefix_match(r["barcode"], normalize_barcode(q))]
        # exact name first, then name-start, then word-start
        hits.sort(key=lambda r: (0 if r["name"].strip().lower() == q.lower()
                                 else 1 if r["name"].strip().lower().startswith(q.lower())
                                 else 2, r["name"].lower()))
        return hits

    def _check_barcode_free(self, barcode, exclude_id=None):
        barcode = normalize_barcode(barcode)
        if not barcode:
            return ""
        row = self.find_item_by_barcode(barcode)
        if row is not None and (exclude_id is None or int(row["id"]) != int(exclude_id)):
            raise ValueError(
                f"Barcode {barcode} is already saved for '{row['name']}'. "
                "One barcode can belong to only one item.")
        return barcode

    def add_item(self, name, stock=0, purchase=0, sale=0, barcode="", unit="Pcs"):
        name = str(name or "").strip()
        if not name:
            raise ValueError("Write item name first.")
        if num(purchase) > 0 and num(sale) < num(purchase):
            raise ValueError("Sale price is less than purchase price.")
        barcode = self._check_barcode_free(barcode)
        try:
            cur = self.conn.execute(
                "INSERT INTO items(name,stock,purchase,sale,barcode,unit) VALUES(?,?,?,?,?,?)",
                (name, num(stock), num(purchase), num(sale), barcode, unit or "Pcs"))
        except sqlite3.IntegrityError:
            raise ValueError("This item name or barcode already exists. Use Update Selected Item.")
        self.conn.commit()
        return cur.lastrowid

    def update_item(self, item_id, name, stock=0, purchase=0, sale=0, barcode="", unit="Pcs"):
        name = str(name or "").strip()
        if not name:
            raise ValueError("Write item name first.")
        if purchase is None:
            # PIN locked: purchase price field is hidden, so keep the
            # stored purchase price instead of wiping it to zero.
            row = self.conn.execute(
                "SELECT purchase FROM items WHERE id=?", (item_id,)).fetchone()
            purchase = row["purchase"] if row else 0
        barcode = self._check_barcode_free(barcode, exclude_id=item_id)
        try:
            self.conn.execute(
                "UPDATE items SET name=?,stock=?,purchase=?,sale=?,barcode=?,unit=? WHERE id=?",
                (name, num(stock), num(purchase), num(sale), barcode, unit or "Pcs", item_id))
        except sqlite3.IntegrityError:
            raise ValueError("This item name or barcode already exists on another item.")
        self.conn.commit()

    def next_bill_no(self):
        return f"BILL-{int(self.get('next_bill', '1')):06d}"

    def find_client(self, client="", phone=""):
        phone = phone.strip()
        if phone and phone not in ("0", "00", "000", "0000"):
            row = self.conn.execute(
                "SELECT * FROM clients WHERE phone=? ORDER BY id LIMIT 1", (phone,)).fetchone()
            if row is not None:
                return row
            # A real phone that matches nobody is a different person, even
            # with the same name. Only adopt a same-name client who has no
            # phone yet, so two Ahmeds never merge into one ID/balance.
            if client.strip():
                return self.conn.execute(
                    "SELECT * FROM clients WHERE name=? COLLATE NOCASE"
                    " AND (phone IS NULL OR TRIM(phone)='') ORDER BY id LIMIT 1",
                    (client.strip(),)).fetchone()
            return None
        if client.strip():
            return self.conn.execute(
                "SELECT * FROM clients WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1",
                (client.strip(),)).fetchone()
        return None

    def find_or_create_client(self, client="", phone="", commit=True, address=""):
        phone = str(phone or "")
        address = str(address or "").strip()
        row = self.find_client(client, phone)
        if row:
            if phone.strip() and not (row["phone"] or "").strip():
                self.conn.execute("UPDATE clients SET phone=? WHERE id=?", (phone.strip(), row["id"]))
            if address and not (row["address"] or "").strip():
                self.conn.execute("UPDATE clients SET address=? WHERE id=?",
                                  (address, row["id"]))
            if commit:
                self.conn.commit()
            return row["id"]
        cur = self.conn.execute("INSERT INTO clients(name,phone,address) VALUES(?,?,?)",
                                (str(client or "").strip() or "Walk-in Client",
                                 phone.strip(), address))
        if commit:
            self.conn.commit()
        return cur.lastrowid

    def update_client(self, client_id, name, phone, address=None):
        # address=None keeps the saved address (old callers); the Edit
        # Client window passes the field text, so clearing it saves ''.
        name, phone = str(name or "").strip(), str(phone or "").strip()
        if not name:
            raise ValueError("Write client name first.")
        if phone and phone not in ("0", "00", "000", "0000"):
            other = self.conn.execute(
                "SELECT * FROM clients WHERE phone=? AND id<>? LIMIT 1",
                (phone, client_id)).fetchone()
            if other is not None:
                raise ValueError(f"This phone number already belongs to {other['name']} "
                                 f"({self.client_code(other['id'])}).")
        if address is None:
            self.conn.execute("UPDATE clients SET name=?, phone=? WHERE id=?",
                              (name, phone, client_id))
        else:
            self.conn.execute(
                "UPDATE clients SET name=?, phone=?, address=? WHERE id=?",
                (name, phone, str(address).strip(), client_id))
        self.conn.execute("UPDATE bills SET client=?, phone=? WHERE client_id=?", (name, phone, client_id))
        self.conn.commit()

    def search_bills(self, query="", bill_no=""):
        q, bn = str(query or "").strip(), str(bill_no or "").strip()
        rows = self.conn.execute(
            "SELECT b.*, COALESCE(c.address,'') AS client_address"
            " FROM bills b LEFT JOIN clients c ON c.id=b.client_id"
            " ORDER BY b.id DESC").fetchall()
        def bill_no_hit(value, typed):
            # 'BILL-000' or just the number part '000' both work
            v = str(value or "").strip().lower()
            return prefix_match(v, typed) or prefix_match(v.split("-", 1)[-1], typed)
        hits = []
        for r in rows:
            if q and not (name_starts_with(r["client"], q)
                          or prefix_match(r["phone"], q)
                          or name_starts_with(r["client_address"], q)
                          or prefix_match(self.client_code(r["client_id"]), q)):
                continue
            if bn and not bill_no_hit(r["bill_no"], bn):
                continue
            hits.append(r)
        if q:  # exact client name first, newest first inside each group
            hits.sort(key=lambda r: (0 if str(r["client"] or "").strip().lower() == q.lower()
                                     else 1, -int(r["id"])))
        return hits

    def client_balances(self, query=""):
        """ALL clients, including imported customers with no bills yet
        (Total Bills 0, Total Remaining 0). LEFT JOIN from clients, so
        a client row alone is enough; OPENING import bills are not
        counted as real bills. Optional starts-with search on name
        (or any name word), phone, address (or any address word) and
        client code. Always balance descending, then name."""
        rows = self.conn.execute(
            "SELECT c.id, c.name, c.phone, COALESCE(c.address,'') AS address,"
            " (SELECT COUNT(*) FROM bills WHERE client_id=c.id"
            "   AND bill_no<>'OPENING') AS n,"
            " COALESCE((SELECT balance FROM bills WHERE client_id=c.id"
            "   ORDER BY id DESC LIMIT 1), 0) AS remaining"
            " FROM clients c ORDER BY remaining DESC, c.name COLLATE NOCASE,"
            " c.id").fetchall()
        q = str(query or "").strip()
        if not q:
            return rows
        hits = [r for r in rows if name_starts_with(r["name"], q)
                or prefix_match(r["phone"], q)
                or name_starts_with(r["address"], q)
                or prefix_match(self.client_code(r["id"]), q)]
        hits.sort(key=lambda r: (-float(r["remaining"] or 0),
                                 str(r["name"] or "").lower(), int(r["id"])))
        return hits

    def customer_panel(self, query=""):
        """Old Bills side panel: every client (imported zero-balance
        included) with name, address + remaining balance, starts-with
        search on name/phone/address. Balance descending, then name.
        UI shows 2 columns only (address under the name)."""
        return self.client_balances(query)

    def bills_for_client(self, client_id):
        """Exact client's real bills only (panel click filter).
        Same-name clients with different phones never mix; the
        OPENING import entry is not a real bill."""
        return self.conn.execute(
            "SELECT * FROM bills WHERE client_id=? AND bill_no<>'OPENING'"
            " ORDER BY id DESC", (int(client_id),)).fetchall()

    def client_suggestion_values(self):
        """Bill page client suggestions: every client, imported ones
        included, even with no phone and no bills."""
        return [f"{c['name']} ({c['phone']})" if c["phone"] else c["name"]
                for c in self.conn.execute(
                    "SELECT name, phone FROM clients ORDER BY name COLLATE NOCASE")]

    def client_code(self, client_id):
        return f"C-{int(client_id):04d}" if client_id else ""

    def previous_balance(self, client="", phone=""):
        row = self.find_client(client, phone)
        if not row:
            return 0.0
        bill = self.conn.execute(
            "SELECT balance FROM bills WHERE client_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],)).fetchone()
        return float(bill["balance"]) if bill else 0.0

    def save_bill(self, bill_no, bill_date, client, phone, items, discount, previous, paid,
                  order_ref="", client_id=None):
        subtotal, grand, balance = compute_totals(items, discount, previous, paid)
        if client_id and self.conn.execute(
                "SELECT id FROM clients WHERE id=?", (client_id,)).fetchone():
            client_id = int(client_id)
        else:
            client_id = self.find_or_create_client(client, phone, commit=False)
        cur = self.conn.execute(
            "INSERT INTO bills(bill_no,bill_date,client,phone,subtotal,discount,previous,grand,paid,balance,client_id,order_ref)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (bill_no, bill_date, client, phone, subtotal, discount, previous, grand, paid, balance, client_id,
             str(order_ref or "")),
        )
        bill_id = cur.lastrowid
        for i in items:
            self.conn.execute(
                "INSERT INTO bill_items(bill_id,name,qty,price,purchase,page,unit) VALUES(?,?,?,?,?,?,?)",
                (bill_id, i["name"], num(i["qty"]), num(i["price"]), num(i.get("purchase", 0)), int(i.get("page", 1)), i.get("unit") or "Pcs"),
            )
            if self.get("reduce_stock", "1") == "1":
                self.conn.execute(
                    "UPDATE items SET stock=stock-? WHERE name=? COLLATE NOCASE",
                    (num(i["qty"]), i["name"]),
                )
        self.conn.commit()
        # Only the normal BILL- series advances its counter; RET- return
        # bills have their own next_return counter.
        if str(bill_no).startswith("BILL-"):
            self.set("next_bill", int(self.get("next_bill", "1")) + 1)
        return bill_id

    def previous_balance_for_client(self, client_id):
        if not client_id:
            return 0.0
        bill = self.conn.execute(
            "SELECT balance FROM bills WHERE client_id=? ORDER BY id DESC LIMIT 1",
            (client_id,)).fetchone()
        return float(bill["balance"]) if bill else 0.0

    # ----- Import / Export (products & customers) -----
    def _dedupe_products(self, records):
        """Last row wins inside one file (by barcode, else name+unit)."""
        seen, order = {}, []
        for rec in records:
            key = ("b", rec["barcode"]) if rec.get("barcode") else (
                "n", rec["name"].strip().lower(), (rec.get("unit") or "Pcs").lower())
            if key not in seen:
                order.append(key)
            seen[key] = rec
        return [seen[k] for k in order], len(records) - len(order)

    def _match_product(self, rec):
        """Existing item for an import row, or 'conflict' when barcode and
        name point at two different items. items.name is unique, so a
        same-name row updates that item even if the unit differs."""
        by_barcode = self.find_item_by_barcode(rec.get("barcode", ""))
        by_name = self.conn.execute(
            "SELECT * FROM items WHERE name=? COLLATE NOCASE LIMIT 1",
            (rec["name"].strip(),)).fetchone()
        if by_barcode is not None and by_name is not None \
                and int(by_barcode["id"]) != int(by_name["id"]):
            return "conflict"
        return by_barcode or by_name

    def preview_import_products(self, records, invalid=0):
        deduped, merged = self._dedupe_products(records)
        new = update = conflict = 0
        for rec in deduped:
            match = self._match_product(rec)
            if match == "conflict":
                conflict += 1
            elif match is not None:
                update += 1
            else:
                new += 1
        return {"new": new, "update": update, "invalid": invalid + conflict,
                "merged": merged, "total": len(records)}

    def apply_import_products(self, records, invalid=0):
        """One transaction: any failure rolls the whole import back."""
        preview = self.preview_import_products(records, invalid)
        deduped, _merged = self._dedupe_products(records)
        try:
            for rec in deduped:
                match = self._match_product(rec)
                if match == "conflict":
                    continue
                if match is not None:
                    self.conn.execute(
                        "UPDATE items SET name=?,stock=?,purchase=?,sale=?,"
                        "barcode=?,unit=? WHERE id=?",
                        (rec["name"].strip(), num(rec["stock"]),
                         num(rec["purchase"]), num(rec["sale"]),
                         rec.get("barcode", ""), rec.get("unit") or "Pcs",
                         match["id"]))
                else:
                    self.conn.execute(
                        "INSERT INTO items(name,stock,purchase,sale,barcode,unit)"
                        " VALUES(?,?,?,?,?,?)",
                        (rec["name"].strip(), num(rec["stock"]),
                         num(rec["purchase"]), num(rec["sale"]),
                         rec.get("barcode", ""), rec.get("unit") or "Pcs"))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return preview

    def _dedupe_customers(self, records):
        seen, order = {}, []
        for rec in records:
            phone = _clean_phone(rec.get("phone", ""))
            key = ("p", phone) if phone else ("n", rec["name"].strip().lower())
            if key not in seen:
                order.append(key)
            seen[key] = rec
        return [seen[k] for k in order], len(records) - len(order)

    def _match_customer(self, rec):
        phone = _clean_phone(rec.get("phone", ""))
        if phone:
            row = self.conn.execute(
                "SELECT * FROM clients WHERE phone=? ORDER BY id LIMIT 1",
                (phone,)).fetchone()
            if row is not None:
                return row
            # Same rule as find_client: a real phone matching nobody is a
            # different person; only adopt a same-name client with no phone.
            return self.conn.execute(
                "SELECT * FROM clients WHERE name=? COLLATE NOCASE"
                " AND (phone IS NULL OR TRIM(phone)='') ORDER BY id LIMIT 1",
                (rec["name"].strip(),)).fetchone()
        return self.conn.execute(
            "SELECT * FROM clients WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1",
            (rec["name"].strip(),)).fetchone()

    def preview_import_customers(self, records, invalid=0):
        deduped, merged = self._dedupe_customers(records)
        new = update = 0
        for rec in deduped:
            if self._match_customer(rec) is not None:
                update += 1
            else:
                new += 1
        return {"new": new, "update": update, "invalid": invalid,
                "merged": merged, "total": len(records)}

    def _set_opening_balance(self, client_id, name, phone, balance):
        """Make the imported balance the client's previous balance.
        An OPENING bill with previous=grand=balance adds 0 to Total Sale
        (grand-previous) and shows in Client Balances / Bill previous.
        Re-importing the same balance changes nothing; correcting it
        updates the OPENING bill in place when it is still the latest."""
        balance = num(balance)
        latest = self.conn.execute(
            "SELECT * FROM bills WHERE client_id=? ORDER BY id DESC LIMIT 1",
            (client_id,)).fetchone()
        current = float(latest["balance"]) if latest else 0.0
        if current == balance:
            return
        today = date.today().strftime("%d-%m-%Y")
        if latest is not None and str(latest["bill_no"]) == "OPENING":
            self.conn.execute(
                "UPDATE bills SET bill_date=?,client=?,phone=?,previous=?,"
                "grand=?,balance=? WHERE id=?",
                (today, name, phone, balance, balance, balance, latest["id"]))
        else:
            self.conn.execute(
                "INSERT INTO bills(bill_no,bill_date,client,phone,subtotal,"
                "discount,previous,grand,paid,balance,client_id,order_ref)"
                " VALUES('OPENING',?,?,?,0,0,?,?,0,?,?,'')",
                (today, name, phone, balance, balance, balance, client_id))

    def apply_import_customers(self, records, invalid=0):
        preview = self.preview_import_customers(records, invalid)
        deduped, _merged = self._dedupe_customers(records)
        try:
            for rec in deduped:
                name = rec["name"].strip()
                phone = _clean_phone(rec.get("phone", ""))
                address = str(rec.get("address") or "").strip()
                match = self._match_customer(rec)
                if match is not None:
                    client_id = int(match["id"])
                    # Empty imported phone/address never wipes saved data.
                    self.conn.execute(
                        "UPDATE clients SET name=?,phone=?,address=? WHERE id=?",
                        (name, phone or (match["phone"] or ""),
                         address or (match["address"] or ""), client_id))
                    self.conn.execute(
                        "UPDATE bills SET client=?,phone=? WHERE client_id=?",
                        (name, phone or (match["phone"] or ""), client_id))
                    phone = phone or (match["phone"] or "")
                else:
                    cur = self.conn.execute(
                        "INSERT INTO clients(name,phone,address) VALUES(?,?,?)",
                        (name, phone, address))
                    client_id = cur.lastrowid
                self._set_opening_balance(client_id, name, phone,
                                          rec.get("balance", 0))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return preview

    def export_products(self):
        headers = ["Product Name", "Stock", "Purchase Price", "Sale Price",
                   "Unit", "Barcode"]
        rows = [[r["name"], r["stock"], r["purchase"], r["sale"],
                 r["unit"] or "Pcs", r["barcode"] or ""]
                for r in self.conn.execute("SELECT * FROM items ORDER BY name")]
        return headers, rows

    def export_customers(self):
        headers = ["Customer Name", "Phone", "Address", "Balance"]
        rows = []
        for r in self.conn.execute("SELECT * FROM clients ORDER BY name"):
            rows.append([r["name"], r["phone"] or "", r["address"] or "",
                         self.previous_balance_for_client(r["id"])])
        return headers, rows


    def bill_with_items(self, bill_id):
        row = self.conn.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row:
            return None, []
        items = [dict(r) for r in self.conn.execute(
            "SELECT name,qty,price,purchase,page,unit FROM bill_items"
            " WHERE bill_id=? ORDER BY id", (bill_id,))]
        return dict(row), items

    # ----- phone sync (Android companion) -----
    def pairing_code(self):
        code = str(self.get("pairing_code", "") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            code = f"{secrets.randbelow(900000) + 100000:06d}"
            self.set("pairing_code", code)
        return code

    def regenerate_pairing_code(self):
        code = f"{secrets.randbelow(900000) + 100000:06d}"
        self.set("pairing_code", code)
        return code

    def phone_devices(self):
        return self.conn.execute(
            "SELECT * FROM phone_devices ORDER BY id").fetchall()

    def _device_by_uuid(self, device_uuid):
        if not str(device_uuid or "").strip():
            return None
        return self.conn.execute(
            "SELECT * FROM phone_devices WHERE device_uuid=?",
            (str(device_uuid).strip(),)).fetchone()

    def _require_active_device(self, device_uuid):
        dev = self._device_by_uuid(device_uuid)
        if dev is not None and dev["status"] == "pending":
            raise SyncError(403, "Waiting for owner approval on PC",
                            {"pending_approval": True})
        if dev is None or dev["status"] != "active" or not dev["active"]:
            raise SyncError(403, "Mobile is not registered or is disabled")
        return dev

    def _pending_response(self):
        return {"pending_approval": True, "status": "pending_approval",
                "device_code": None,
                "message": "Waiting for owner approval on PC",
                "shop_name": self.get("shop_name", "My Shop")}

    def register_device(self, pairing_code, mobile_name, device_uuid):
        """Correct pairing code alone never connects a phone: a new (or
        reinstalled) phone stays 'pending' with NO device code until the
        owner approves it on the PC Phone Orders page. The phone polls by
        re-registering with the same device_uuid; after approval that
        returns its M-code. An already-approved phone re-registering
        returns its existing code straight away."""
        with _PHONE_LOCK:
            device_uuid = str(device_uuid or "").strip()
            if not device_uuid:
                raise SyncError(400, "Missing device_uuid")
            if not hmac.compare_digest(str(pairing_code or "").strip(),
                                       self.pairing_code()):
                raise SyncError(403, "Wrong pairing code")
            now = datetime.now().isoformat(timespec="seconds")
            name = str(mobile_name or "").strip() or "Mobile"
            dev = self._device_by_uuid(device_uuid)
            if dev is not None:
                if dev["status"] == "disabled":
                    raise SyncError(403, "This mobile is disabled")
                self.conn.execute(
                    "UPDATE phone_devices SET name=?, last_sync=? WHERE id=?",
                    (name, now, dev["id"]))
                self.conn.commit()
                if dev["status"] == "pending":
                    return self._pending_response()
                # Approved phone hello: shop + clients + items at once.
                # A pending phone gets none of this (see above).
                cat = self.catalog()
                return {"device_code": dev["code"], "status": "active",
                        "pending_approval": False,
                        "shop_name": cat["shop_name"],
                        "clients": cat["clients"], "items": cat["items"],
                        "catalog": cat}
            self.conn.execute(
                "INSERT INTO phone_devices(device_uuid,code,name,active,status,"
                "created_at,last_sync) VALUES(?,NULL,?,0,'pending',?,?)",
                (device_uuid, name, now, now))
            self.conn.commit()
            return self._pending_response()

    def approve_phone_device(self, device_id, restore_code=None):
        """Owner approval on PC. Default: next new M-code (never reused).
        With restore_code, the owner manually gives an old DISABLED
        device's code to this new registration (same phone after
        uninstall/reinstall; Flet has no stable Android ID, so this is
        an owner-verified choice, never automatic). Old orders/history
        keep that device_code either way. Max 10 ACTIVE enforced here."""
        with _PHONE_LOCK:
            dev = self.conn.execute("SELECT * FROM phone_devices WHERE id=?",
                                    (device_id,)).fetchone()
            if not dev:
                raise ValueError("Select a mobile first.")
            if dev["status"] == "active" and not restore_code:
                return dev["code"]
            if dev["status"] != "pending":
                raise ValueError("This mobile is disabled and cannot be approved.")
            active = self.conn.execute(
                "SELECT COUNT(*) c FROM phone_devices WHERE status='active'"
            ).fetchone()["c"]
            if active >= MAX_PHONE_DEVICES:
                raise ValueError(
                    "10 mobiles are already active. "
                    "Disable an old one first, then approve this one. "
                    "Disabling frees a slot; its order history stays.")
            restore_from_id = None
            if restore_code:
                code = str(restore_code).strip().upper()
                old = self.conn.execute(
                    "SELECT * FROM phone_devices WHERE code=?", (code,)).fetchone()
                if not old:
                    raise ValueError(f"Mobile code {code} does not exist.")
                if old["status"] == "active":
                    raise ValueError(
                        f"{code} is still active on another phone. "
                        "Disable that mobile first, then restore its code.")
                # Free the code from the old (disabled) row, then give it
                # to the new registration. Past orders keep device_code.
                restore_from_id = old["id"]
            else:
                nums = [int(r["code"][1:]) for r in self.phone_devices()
                        if re.fullmatch(r"M\d+", str(r["code"] or ""))]
                code = f"M{(max(nums) + 1) if nums else 1}"  # never reused
            try:
                if restore_code:
                    self.conn.execute(
                        "UPDATE phone_devices SET code=NULL WHERE id=?",
                        (restore_from_id,))
                self.conn.execute(
                    "UPDATE phone_devices SET code=?, active=1, status='active',"
                    " last_sync=? WHERE id=?",
                    (code, datetime.now().isoformat(timespec="seconds"), device_id))
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            return code

    def reject_phone_device(self, device_id):
        """Reject a pending registration: that device_uuid stays blocked."""
        dev = self.conn.execute("SELECT * FROM phone_devices WHERE id=?",
                                (device_id,)).fetchone()
        if not dev or dev["status"] != "pending":
            raise ValueError("Select a pending mobile first.")
        self.conn.execute(
            "UPDATE phone_devices SET active=0, status='disabled' WHERE id=?",
            (device_id,))
        self.conn.commit()

    def disable_phone_device(self, device_id):
        self.conn.execute(
            "UPDATE phone_devices SET active=0, status='disabled' WHERE id=?",
            (device_id,))
        self.conn.commit()

    def catalog(self):
        """Sync/hello payload for an approved phone: shop name from
        Settings, every client (id/code, name, phone, address,
        balance) and items with stock. No purchase price, ever."""
        clients = [{"id": r["id"], "code": self.client_code(r["id"]),
                    "name": r["name"] or "", "phone": r["phone"] or "",
                    "address": r["address"] or "",
                    "balance": float(r["remaining"] or 0)}
                   for r in self.conn.execute(
                       "SELECT c.id,c.name,c.phone,"
                       " COALESCE(c.address,'') AS address,"
                       " COALESCE((SELECT balance FROM bills"
                       "   WHERE client_id=c.id ORDER BY id DESC LIMIT 1),0)"
                       "   AS remaining"
                       " FROM clients c ORDER BY c.name COLLATE NOCASE, c.id")]
        # Purchase price is NEVER sent to a phone.
        items = [{"id": r["id"], "name": r["name"], "sale": float(r["sale"] or 0),
                  "unit": r["unit"] or "Pcs", "barcode": r["barcode"] or "",
                  "stock": float(r["stock"] or 0)}
                 for r in self.conn.execute(
                     "SELECT id,name,sale,unit,barcode,stock FROM items ORDER BY name")]
        return {"shop_name": self.get("shop_name", "My Shop"),
                "clients": clients, "items": items,
                "server_time": datetime.now().isoformat(timespec="seconds")}

    def catalog_for_device(self, device_uuid):
        with _PHONE_LOCK:
            dev = self._require_active_device(device_uuid)
            self.conn.execute(
                "UPDATE phone_devices SET last_sync=? WHERE id=?",
                (datetime.now().isoformat(timespec="seconds"), dev["id"]))
            self.conn.commit()
            return self.catalog()

    def _update_client_contact(self, client_id, phone="", address=""):
        """Mobile order sync: a non-empty phone/address from the phone
        is saved on that client; empty values never wipe saved data.
        Caller commits."""
        phone = str(phone or "").strip()
        address = str(address or "").strip()
        if not client_id or not (phone or address):
            return
        if phone:
            self.conn.execute("UPDATE clients SET phone=? WHERE id=?",
                              (phone, int(client_id)))
        if address:
            self.conn.execute("UPDATE clients SET address=? WHERE id=?",
                              (address, int(client_id)))

    def _sync_one_order(self, dev, order):
        """Returns None when confirmed, else an error string."""
        if not isinstance(order, dict):
            return "Order is not valid"
        uuid = str(order.get("uuid") or "").strip()
        if not uuid:
            return "Missing order uuid"
        existing = self.conn.execute(
            "SELECT id, client_id FROM phone_orders WHERE uuid=?",
            (uuid,)).fetchone()
        if existing:  # idempotent re-sync: confirmed again, never duplicated
            self._update_client_contact(existing["client_id"],
                                        order.get("client_phone"),
                                        order.get("client_address"))
            self.conn.commit()
            return None
        kind = str(order.get("kind") or "order").strip()
        order_no = str(order.get("order_no") or "").strip()
        pattern = (r"\d{2}-\d{2}-R-(M\d+)-\d+" if kind == "return"
                   else r"\d{2}-\d{2}-(M\d+)-\d+")
        m = re.fullmatch(pattern, order_no)
        if kind not in ("order", "return") or not m or m.group(1) != dev["code"]:
            return "Order number does not match this mobile"
        client_name = str(order.get("client_name") or "").strip()
        if not client_name:
            return "Client name is missing"
        items = order.get("items")
        if not isinstance(items, list) or not items:
            return "Order has no items"
        clean = []
        for i in items:
            if not isinstance(i, dict):
                return "Order item is not valid"
            name = str(i.get("name") or "").strip()
            qty, price = num(i.get("qty")), num(i.get("price"), -1)
            if not name or qty <= 0 or price < 0:
                return "Every item needs a name, quantity above 0 and price 0 or more"
            item_id = i.get("item_id")
            try:
                item_id = int(item_id) if item_id is not None else None
            except (TypeError, ValueError):
                item_id = None
            if item_id is not None and not self.conn.execute(
                    "SELECT id FROM items WHERE id=?", (item_id,)).fetchone():
                item_id = None
            clean.append({"item_id": item_id, "name": name, "qty": qty,
                          "unit": str(i.get("unit") or "Pcs"), "price": price})
        order_date = str(order.get("date") or "").strip()
        if parse_date(order_date) is None:
            order_date = date.today().isoformat()
        else:
            order_date = parse_date(order_date).isoformat()
        client_id = order.get("client_id")
        try:
            client_id = int(client_id) if client_id is not None else None
        except (TypeError, ValueError):
            client_id = None
        client_phone = str(order.get("client_phone") or "").strip()
        client_address = str(order.get("client_address") or "").strip()
        if client_id is None or not self.conn.execute(
                "SELECT id FROM clients WHERE id=?", (client_id,)).fetchone():
            client_id = self.find_or_create_client(
                client_name, client_phone, commit=False,
                address=client_address)
        # Phone/address typed on mobile update that client (non-empty
        # only); committed together with the order insert below.
        self._update_client_contact(client_id, client_phone, client_address)
        total = sum(i["qty"] * i["price"] for i in clean)
        try:
            cur = self.conn.execute(
                "INSERT INTO phone_orders(uuid,order_no,kind,device_code,client_id,"
                "client_name,client_phone,order_date,created_at,synced_at,status,"
                "reason,original_bill_no,total) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid, order_no, kind, dev["code"], client_id, client_name,
                 client_phone, order_date,
                 str(order.get("created_at") or ""),
                 datetime.now().isoformat(timespec="seconds"),
                 "return_pending" if kind == "return" else "synced",
                 str(order.get("reason") or ""),
                 str(order.get("original_bill_no") or ""), total))
            oid = cur.lastrowid
            for i in clean:
                self.conn.execute(
                    "INSERT INTO phone_order_items(phone_order_id,item_id,name,qty,unit,price)"
                    " VALUES(?,?,?,?,?,?)",
                    (oid, i["item_id"], i["name"], i["qty"], i["unit"], i["price"]))
            self.conn.commit()
        except sqlite3.IntegrityError:
            self.conn.rollback()
            if self.conn.execute("SELECT id FROM phone_orders WHERE uuid=?",
                                 (uuid,)).fetchone():
                return None
            return "Order number already exists"
        return None

    def sync_orders(self, device_uuid, orders):
        with _PHONE_LOCK:
            dev = self._require_active_device(device_uuid)
            confirmed, rejected = [], []
            for order in orders or []:
                uuid = str(order.get("uuid") or "") if isinstance(order, dict) else ""
                error = self._sync_one_order(dev, order)
                if error:
                    rejected.append({"uuid": uuid, "error": error})
                else:
                    confirmed.append(uuid)
            self.conn.execute(
                "UPDATE phone_devices SET last_sync=? WHERE id=?",
                (datetime.now().isoformat(timespec="seconds"), dev["id"]))
            self.conn.commit()
            cat = self.catalog()  # fresh shop/clients/items after sync
            return {"confirmed": confirmed, "rejected": rejected,
                    "shop_name": cat["shop_name"],
                    "clients": cat["clients"], "items": cat["items"],
                    "catalog": cat}

    def phone_order_items(self, phone_order_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM phone_order_items WHERE phone_order_id=? ORDER BY id",
            (phone_order_id,))]

    def phone_orders(self, kind=None, order_date=None, device_code=None, search=""):
        rows = self.conn.execute(
            "SELECT * FROM phone_orders ORDER BY id").fetchall()
        out = []
        q = str(search or "").strip().lower()
        for r in rows:
            d = dict(r)
            if kind and d["kind"] != kind:
                continue
            if order_date and d["order_date"] != order_date:
                continue
            if device_code and d["device_code"] != device_code:
                continue
            if q and not name_starts_with(d["client_name"], q) \
                    and not prefix_match(d["client_phone"], q) \
                    and not prefix_match(d["order_no"], q):
                continue
            d["items"] = self.phone_order_items(d["id"])
            out.append(d)
        return out

    def client_phone_orders(self, client_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM phone_orders WHERE client_id=? ORDER BY id",
            (client_id,))]

    def _saved_item_for(self, line):
        if line.get("item_id"):
            row = self.conn.execute("SELECT * FROM items WHERE id=?",
                                    (line["item_id"],)).fetchone()
            if row:
                return row
        return self.conn.execute(
            "SELECT * FROM items WHERE name=? COLLATE NOCASE",
            (line["name"],)).fetchone()

    def make_bills_from_phone_orders(self, order_ids):
        """Batch-bill synced phone orders. Stock-short orders are flagged
        and skipped; the rest still bill. Already-billed orders are skipped,
        so calling this twice never makes a duplicate bill."""
        made, flagged = [], []
        with _PHONE_LOCK:
            for oid in order_ids or []:
                row = self.conn.execute(
                    "SELECT * FROM phone_orders WHERE id=?", (oid,)).fetchone()
                if not row or row["kind"] != "order" or row["status"] != "synced":
                    continue
                lines = self.phone_order_items(oid)
                if self.get("reduce_stock", "1") == "1":
                    need = {}
                    for line in lines:
                        saved = self._saved_item_for(line)
                        if saved:
                            need[saved["id"]] = need.get(saved["id"], 0) + num(line["qty"])
                    short = None
                    for item_id, qty in need.items():
                        saved = self.conn.execute(
                            "SELECT name,stock FROM items WHERE id=?",
                            (item_id,)).fetchone()
                        if saved and qty > float(saved["stock"] or 0):
                            short = (f"Stock Short: {saved['name']} need {money(qty)}, "
                                     f"stock {money(saved['stock'])}")
                            break
                    if short:
                        self.conn.execute(
                            "UPDATE phone_orders SET reject_reason=? WHERE id=?",
                            (short, oid))
                        self.conn.commit()
                        flagged.append({"order_id": oid, "order_no": row["order_no"],
                                        "reason": short})
                        continue
                bill_items = []
                for line in lines:
                    saved = self._saved_item_for(line)
                    bill_items.append({
                        "name": line["name"], "qty": num(line["qty"]),
                        "price": num(line["price"]),
                        "purchase": float(saved["purchase"] or 0) if saved else 0,
                        "unit": line["unit"] or "Pcs", "page": 1})
                previous = self.previous_balance_for_client(row["client_id"])
                bill_no = self.next_bill_no()
                bill_id = self.save_bill(
                    bill_no, date.today().strftime("%d %b %Y"),
                    row["client_name"], row["client_phone"] or "", bill_items,
                    0, previous, 0, order_ref=row["order_no"],
                    client_id=row["client_id"])
                self.conn.execute(
                    "UPDATE phone_orders SET status='bill_made', bill_id=?,"
                    " reject_reason='' WHERE id=?", (bill_id, oid))
                self.conn.commit()
                made.append({"order_id": oid, "bill_id": bill_id,
                             "bill_no": bill_no})
        return {"made": made, "flagged": flagged}

    def mark_phone_orders_printed(self, order_ids):
        done = []
        for oid in order_ids or []:
            row = self.conn.execute(
                "SELECT status FROM phone_orders WHERE id=?", (oid,)).fetchone()
            if row and row["status"] in ("bill_made", "printed"):
                self.conn.execute(
                    "UPDATE phone_orders SET status='printed', printed=1 WHERE id=?",
                    (oid,))
                done.append(oid)
        self.conn.commit()
        return done

    def approve_phone_return(self, order_id, cash_refund=False):
        """Separate RET- credit bill; the original bill is never touched.
        Approving twice returns the same bill, never a duplicate."""
        with _PHONE_LOCK:
            row = self.conn.execute(
                "SELECT * FROM phone_orders WHERE id=?", (order_id,)).fetchone()
            if not row or row["kind"] != "return":
                raise ValueError("Select a return first.")
            if row["status"] == "return_approved" and row["bill_id"]:
                bill = self.conn.execute("SELECT bill_no FROM bills WHERE id=?",
                                         (row["bill_id"],)).fetchone()
                return {"order_id": order_id, "bill_id": row["bill_id"],
                        "bill_no": bill["bill_no"] if bill else "",
                        "already": True}
            if row["status"] != "return_pending":
                raise ValueError("This return is not pending.")
            lines = self.phone_order_items(order_id)
            bill_items = []
            for line in lines:
                saved = self._saved_item_for(line)
                bill_items.append({
                    "name": line["name"], "qty": -num(line["qty"]),
                    "price": num(line["price"]),
                    "purchase": float(saved["purchase"] or 0) if saved else 0,
                    "unit": line["unit"] or "Pcs", "page": 1})
            total = sum(num(l["qty"]) * num(l["price"]) for l in lines)
            previous = self.previous_balance_for_client(row["client_id"])
            bill_no = f"RET-{int(self.get('next_return', '1')):06d}"
            # Negative qty puts stock back through save_bill; paid=-total on a
            # cash refund keeps a settled client's balance at 0.
            bill_id = self.save_bill(
                bill_no, date.today().strftime("%d %b %Y"),
                row["client_name"], row["client_phone"] or "", bill_items,
                0, previous, -total if cash_refund else 0,
                order_ref=row["order_no"], client_id=row["client_id"])
            self.set("next_return", int(self.get("next_return", "1")) + 1)
            if self.get("reduce_stock", "1") != "1":
                for line in lines:  # goods physically came back
                    saved = self._saved_item_for(line)
                    if saved:
                        self.conn.execute(
                            "UPDATE items SET stock=stock+? WHERE id=?",
                            (num(line["qty"]), saved["id"]))
            self.conn.execute(
                "UPDATE phone_orders SET status='return_approved', bill_id=?,"
                " reject_reason='' WHERE id=?", (bill_id, order_id))
            self.conn.commit()
            return {"order_id": order_id, "bill_id": bill_id,
                    "bill_no": bill_no, "already": False}

    def reject_phone_return(self, order_id, reason=""):
        row = self.conn.execute(
            "SELECT * FROM phone_orders WHERE id=?", (order_id,)).fetchone()
        if not row or row["kind"] != "return":
            raise ValueError("Select a return first.")
        if row["status"] == "return_approved":
            raise ValueError("This return is already approved.")
        self.conn.execute(
            "UPDATE phone_orders SET status='return_rejected', reject_reason=?"
            " WHERE id=?", (str(reason or "").strip(), order_id))
        self.conn.commit()

    # ----- suppliers (maal lene wali parties) -----
    def add_supplier(self, name, phone="", address="", cycle="Weekly"):
        name = str(name or "").strip()
        if not name:
            raise ValueError("Write supplier name first.")
        phone = str(phone or "").strip()
        existing = self.conn.execute(
            "SELECT id FROM suppliers WHERE name=? COLLATE NOCASE AND phone=?",
            (name, phone)).fetchone()
        if existing:  # same supplier saved again: update, never duplicate
            self.update_supplier(existing["id"], name, phone, address, cycle)
            return existing["id"]
        cur = self.conn.execute(
            "INSERT INTO suppliers(name,phone,address,cycle) VALUES(?,?,?,?)",
            (name, phone, str(address or "").strip(), cycle))
        self.conn.commit()
        return cur.lastrowid

    def update_supplier(self, supplier_id, name, phone="", address="", cycle="Weekly"):
        name = str(name or "").strip()
        if not name:
            raise ValueError("Write supplier name first.")
        self.conn.execute(
            "UPDATE suppliers SET name=?,phone=?,address=?,cycle=? WHERE id=?",
            (name, str(phone or "").strip(), str(address or "").strip(), cycle, supplier_id))
        self.conn.commit()

    def suppliers(self):
        return self.conn.execute("SELECT * FROM suppliers ORDER BY name").fetchall()

    def supplier(self, supplier_id):
        return self.conn.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()

    def supplier_balance(self, supplier_id):
        bills = self.conn.execute(
            "SELECT COALESCE(SUM(total),0) s FROM supplier_bills WHERE supplier_id=?",
            (supplier_id,)).fetchone()["s"]
        paid = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) s FROM supplier_payments WHERE supplier_id=?",
            (supplier_id,)).fetchone()["s"]
        return float(bills) - float(paid)

    def _clean_supplier_items(self, items):
        clean = []
        for i in items or []:
            name = str(i.get("name") or "").strip()
            qty, price = num(i.get("qty")), num(i.get("purchase", i.get("price", 0)))
            sale = num(i.get("sale", 0))
            if not name or qty <= 0 or price < 0:
                raise ValueError("Every bill item needs a name, quantity and purchase price.")
            if sale and sale < price:
                raise ValueError("Sale price is less than purchase price.")
            clean.append({"name": name, "qty": qty, "purchase": price,
                          "sale": sale, "unit": i.get("unit") or "Pcs"})
        if not clean:
            raise ValueError("Add at least one item to the supplier bill.")
        return clean

    def _apply_supplier_items(self, sb_id, clean):
        for i in clean:
            self.conn.execute(
                "INSERT INTO supplier_bill_items(supplier_bill_id,name,qty,purchase,sale,unit)"
                " VALUES(?,?,?,?,?,?)", (sb_id, i["name"], i["qty"], i["purchase"], i["sale"], i["unit"]))
            row = self.conn.execute(
                "SELECT * FROM items WHERE name=? COLLATE NOCASE", (i["name"],)).fetchone()
            if row:
                sale = i["sale"] or (row["sale"] if num(row["sale"]) >= i["purchase"] else i["purchase"])
                self.conn.execute(
                    "UPDATE items SET stock=stock+?, purchase=?, sale=?, unit=? WHERE id=?",
                    (i["qty"], i["purchase"], sale, i["unit"], row["id"]))
            else:
                self.conn.execute(
                    "INSERT INTO items(name,stock,purchase,sale,barcode,unit) VALUES(?,?,?,?,?,?)",
                    (i["name"], i["qty"], i["purchase"], i["sale"] or i["purchase"], "", i["unit"]))

    def _reverse_supplier_bill_stock(self, sb_id, new_items=None):
        """Check final stock stays >=0 after removing old bill (and adding
        new_items on edit); raise before changing anything if not."""
        delta = {}
        for r in self.supplier_bill_items(sb_id):
            delta[r["name"].lower()] = delta.get(r["name"].lower(), 0) - float(r["qty"])
        for i in new_items or []:
            delta[i["name"].lower()] = delta.get(i["name"].lower(), 0) + i["qty"]
        for key, d in delta.items():
            row = self.conn.execute(
                "SELECT * FROM items WHERE name=? COLLATE NOCASE", (key,)).fetchone()
            if row and float(row["stock"]) + d < -1e-9:
                raise ValueError(
                    f"Stock of '{row['name']}' would go below zero "
                    f"(only {money(row['stock'])} in stock). "
                    "Correct the sold quantity first, or edit instead of delete.")
        for r in self.supplier_bill_items(sb_id):
            self.conn.execute(
                "UPDATE items SET stock=stock-? WHERE name=? COLLATE NOCASE",
                (float(r["qty"]), r["name"]))

    def save_supplier_bill(self, supplier_id, bill_no, bill_date, items):
        """One transaction: stock increases, purchase/sale price update (new
        product auto-created), supplier balance increases, bill recorded."""
        clean = self._clean_supplier_items(items)
        if not self.supplier(supplier_id):
            raise ValueError("Select a supplier first.")
        total = sum(i["qty"] * i["purchase"] for i in clean)
        previous = self.supplier_balance(supplier_id)
        try:
            cur = self.conn.execute(
                "INSERT INTO supplier_bills(supplier_id,bill_no,bill_date,total) VALUES(?,?,?,?)",
                (supplier_id, str(bill_no or "").strip(), bill_date, total))
            sb_id = cur.lastrowid
            self._apply_supplier_items(sb_id, clean)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"id": sb_id, "total": total, "previous": previous,
                "balance": previous + total, "items": clean}

    def update_supplier_bill(self, sb_id, bill_no, bill_date, items):
        """Edit a supplier bill: reverse old stock, apply new items, one
        transaction; balance recomputes from bills minus payments."""
        bill = self.conn.execute(
            "SELECT * FROM supplier_bills WHERE id=?", (sb_id,)).fetchone()
        if not bill:
            raise ValueError("Supplier bill not found.")
        clean = self._clean_supplier_items(items)
        total = sum(i["qty"] * i["purchase"] for i in clean)
        previous = self.supplier_balance(bill["supplier_id"]) - float(bill["total"])
        try:
            self._reverse_supplier_bill_stock(sb_id, clean)
            self.conn.execute("DELETE FROM supplier_bill_items WHERE supplier_bill_id=?", (sb_id,))
            self.conn.execute(
                "UPDATE supplier_bills SET bill_no=?, bill_date=?, total=? WHERE id=?",
                (str(bill_no or "").strip(), bill_date, total, sb_id))
            self._apply_supplier_items(sb_id, clean)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"id": sb_id, "total": total, "previous": previous,
                "balance": previous + total, "items": clean}

    def delete_supplier_bill(self, sb_id):
        bill = self.conn.execute(
            "SELECT * FROM supplier_bills WHERE id=?", (sb_id,)).fetchone()
        if not bill:
            raise ValueError("Supplier bill not found.")
        try:
            self._reverse_supplier_bill_stock(sb_id)
            self.conn.execute("DELETE FROM supplier_bill_items WHERE supplier_bill_id=?", (sb_id,))
            self.conn.execute("DELETE FROM supplier_bills WHERE id=?", (sb_id,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def add_supplier_payment(self, supplier_id, pay_date, amount, method="Cash"):
        if num(amount) <= 0:
            raise ValueError("Write payment amount first.")
        if not self.supplier(supplier_id):
            raise ValueError("Select a supplier first.")
        method = "Online" if str(method or "Cash").strip().lower() in ("bank", "online") else "Cash"
        cur = self.conn.execute(
            "INSERT INTO supplier_payments(supplier_id,pay_date,amount,method) VALUES(?,?,?,?)",
            (supplier_id, pay_date, num(amount), method))
        self.conn.commit()
        return cur.lastrowid

    def update_supplier_payment(self, payment_id, pay_date, amount, method="Cash"):
        if num(amount) <= 0:
            raise ValueError("Write payment amount first.")
        method = "Online" if str(method or "Cash").strip().lower() in ("bank", "online") else "Cash"
        cur = self.conn.execute(
            "UPDATE supplier_payments SET pay_date=?, amount=?, method=? WHERE id=?",
            (pay_date, num(amount), method, payment_id))
        if not cur.rowcount:
            raise ValueError("Payment not found.")
        self.conn.commit()

    def delete_supplier_payment(self, payment_id):
        cur = self.conn.execute(
            "DELETE FROM supplier_payments WHERE id=?", (payment_id,))
        if not cur.rowcount:
            raise ValueError("Payment not found.")
        self.conn.commit()

    def supplier_ledger(self, supplier_id):
        rows = []
        for b in self.conn.execute(
                "SELECT * FROM supplier_bills WHERE supplier_id=?", (supplier_id,)):
            rows.append({"date": b["bill_date"], "kind": "Bill", "id": b["id"],
                         "detail": f"Bill {b['bill_no'] or b['id']} - Goods Received",
                         "amount": float(b["total"]), "goods": float(b["total"]),
                         "paid": 0.0, "pdf_path": b["pdf_path"] or ""})
        for pm in self.conn.execute(
                "SELECT * FROM supplier_payments WHERE supplier_id=?", (supplier_id,)):
            rows.append({"date": pm["pay_date"], "kind": "Payment", "id": pm["id"],
                         "detail": "Payment Paid (%s)" % ("Online" if str(pm["method"] or "Cash").strip().lower() in ("bank", "online") else "Cash"),
                         "amount": -float(pm["amount"]), "goods": 0.0,
                         "paid": float(pm["amount"]), "pdf_path": ""})
        rows.sort(key=lambda r: (parse_date(r["date"]) or date.min, r["kind"] == "Payment", r["id"]))
        bal = 0.0
        for r in rows:
            bal += r["amount"]
            r["balance"] = bal
        return rows

    def supplier_bill_items(self, supplier_bill_id):
        return self.conn.execute(
            "SELECT * FROM supplier_bill_items WHERE supplier_bill_id=? ORDER BY id",
            (supplier_bill_id,)).fetchall()



# --- QR code (pure stdlib, byte mode, error correction M, versions 1-10) ---
_QR_M = {  # version: (total codewords, ec per block, ((blocks, data cw), ...))
    1: (26, 10, ((1, 16),)), 2: (44, 16, ((1, 28),)),
    3: (70, 26, ((1, 44),)), 4: (100, 18, ((2, 32),)),
    5: (134, 24, ((2, 43),)), 6: (172, 16, ((4, 27),)),
    7: (196, 18, ((4, 31),)), 8: (242, 22, ((2, 38), (2, 39))),
    9: (292, 22, ((3, 36), (2, 37))), 10: (346, 26, ((4, 43), (1, 44))),
}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
             6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42],
             9: [6, 26, 46], 10: [6, 28, 50]}
_QR_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x; _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if a == 0 or b == 0 else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_divisor(deg):
    result = [0] * (deg - 1) + [1]
    root = 1
    for _ in range(deg):
        for j in range(len(result)):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < len(result):
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def qr_matrix(text):
    """QR modules for text as list of rows of 0/1 (no quiet zone)."""
    data = str(text).encode("utf-8")
    version = None
    for v in range(1, 11):
        total, ec, groups = _QR_M[v]
        data_cw = sum(n * d for n, d in groups)
        count_bits = 8 if v <= 9 else 16
        if 4 + count_bits + 8 * len(data) <= data_cw * 8:
            version = v
            break
    if version is None:
        raise ValueError("Text too long for QR code")
    total, ec_len, groups = _QR_M[version]
    data_cw = sum(n * d for n, d in groups)
    bits = []

    def put(val, n):
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)
    put(0b0100, 4)
    put(len(data), 8 if version <= 9 else 16)
    for b in data:
        put(b, 8)
    put(0, min(4, data_cw * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        byte = 0
        for bit in bits[i:i + 8]:
            byte = (byte << 1) | bit
        codewords.append(byte)
    pad = 0xEC
    while len(codewords) < data_cw:
        codewords.append(pad)
        pad ^= 0xEC ^ 0x11
    # split into blocks, EC, interleave
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(codewords[pos:pos + size]); pos += size
    divisor = _rs_divisor(ec_len)
    ecs = [_rs_remainder(b, divisor) for b in blocks]
    final = []
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i < len(b):
                final.append(b[i])
    for i in range(ec_len):
        for e in ecs:
            final.append(e[i])
    data_bits = []
    for b in final:
        for i in range(7, -1, -1):
            data_bits.append((b >> i) & 1)
    data_bits += [0] * _QR_REMAINDER[version]

    size = version * 4 + 17
    modules = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(x, y, dark):
        if 0 <= x < size and 0 <= y < size:
            modules[y][x] = 1 if dark else 0
            is_func[y][x] = True

    # timing
    for i in range(size):
        set_func(i, 6, i % 2 == 0)
        set_func(6, i, i % 2 == 0)
    # finders + separators
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                set_func(cx + dx, cy + dy, dist != 2 and dist != 4)
    # alignment
    centers = _QR_ALIGN[version]
    for cy in centers:
        for cx in centers:
            if (cx, cy) in ((centers[0], centers[0]),
                            (centers[-1], centers[0]),
                            (centers[0], centers[-1])):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    set_func(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    # reserve format areas + dark module
    for i in range(9):
        if not is_func[8][i]:
            set_func(i, 8, False)
        if not is_func[i][8]:
            set_func(8, i, False)
    for i in range(8):
        set_func(size - 1 - i, 8, False)
        set_func(8, size - 1 - i, False)
    set_func(8, size - 8, True)
    # version info
    if version >= 7:
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vbits = version << 12 | rem
        for i in range(18):
            dark = ((vbits >> i) & 1) != 0
            set_func(size - 11 + i % 3, i // 3, dark)
            set_func(i // 3, size - 11 + i % 3, dark)
    # place data zigzag
    i = 0
    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col = 5
        rows = range(size - 1, -1, -1) if upward else range(size)
        for y in rows:
            for x in (col, col - 1):
                if not is_func[y][x]:
                    modules[y][x] = data_bits[i] if i < len(data_bits) else 0
                    i += 1
        col -= 2
        upward = not upward

    def apply_mask(mask):
        out = [row[:] for row in modules]
        for y in range(size):
            for x in range(size):
                if is_func[y][x]:
                    continue
                if mask == 0:
                    flip = (x + y) % 2 == 0
                elif mask == 1:
                    flip = y % 2 == 0
                elif mask == 2:
                    flip = x % 3 == 0
                elif mask == 3:
                    flip = (x + y) % 3 == 0
                elif mask == 4:
                    flip = (x // 3 + y // 2) % 2 == 0
                elif mask == 5:
                    flip = (x * y) % 2 + (x * y) % 3 == 0
                elif mask == 6:
                    flip = ((x * y) % 2 + (x * y) % 3) % 2 == 0
                else:
                    flip = ((x + y) % 2 + (x * y) % 3) % 2 == 0
                if flip:
                    out[y][x] ^= 1
        return out

    def draw_format(m, mask):
        data5 = (0b00 << 3) | mask  # EC level M = 00
        rem = data5
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        fbits = ((data5 << 10) | rem) ^ 0x5412
        for i in range(6):
            m[i][8] = (fbits >> i) & 1
        m[7][8] = (fbits >> 6) & 1
        m[8][8] = (fbits >> 7) & 1
        m[8][7] = (fbits >> 8) & 1
        for i in range(9, 15):
            m[8][14 - i] = (fbits >> i) & 1
        for i in range(8):
            m[8][size - 1 - i] = (fbits >> i) & 1
        for i in range(8, 15):
            m[size - 15 + i][8] = (fbits >> i) & 1
        m[size - 8][8] = 1
        return m

    def penalty(m):
        score = 0
        lines = m + [[m[y][x] for y in range(size)] for x in range(size)]
        for line in lines:
            run_color, run_len = line[0], 1
            for c in line[1:] + [None]:
                if c == run_color:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color, run_len = c, 1
            s = "".join(str(c) for c in line)
            for pat in ("10111010000", "00001011101"):
                start = 0
                while True:
                    idx = s.find(pat, start)
                    if idx < 0:
                        break
                    score += 40
                    start = idx + 1
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(sum(r) for r in m)
        percent = dark * 100 // (size * size)
        score += (abs(percent - 50) // 5) * 10
        return score

    best, best_score = None, None
    for mask in range(8):
        cand = draw_format(apply_mask(mask), mask)
        s = penalty(cand)
        if best_score is None or s < best_score:
            best, best_score = cand, s
    return best


def deep_link_url(ip, code, shop="", port=8765):
    """billing:// link that opens Billing Mobile. Host is fixed 'pair'
    (Android intent filter); IP travels in query because Flet route
    drops the host. Phone Cameras ignore custom-scheme QR codes, so
    this link is only used on the /pair web page button."""
    q = urllib.parse.urlencode(
        {"ip": ip, "port": port, "code": code, "shop": shop or ""})
    return f"billing://pair?{q}"


def pairing_url(ip, code, shop="", port=8765):
    """QR payload: plain http URL every phone Camera recognises.
    Scanning opens this PC's /pair page in the phone browser; the big
    Connect button there deep-links into Billing Mobile."""
    q = urllib.parse.urlencode({"code": code, "shop": shop or ""})
    return f"http://{ip}:{port}/pair?{q}"


def pair_page_html(ip, code, shop="", port=8765, valid=True):
    """Simple phone page served at GET /pair. Big Connect button +
    auto-redirect attempt into Billing Mobile (billing:// deep link).
    No registration happens on the web page itself: the app registers
    with the pairing code and the owner still approves on the PC."""
    import html as _html
    shop_e = _html.escape(shop or "Billing App")
    if not valid:
        body = ("<h1>Ye QR purana hai</h1>"
                "<p>PC par Phone Orders mein <b>Show QR Code</b> dabao "
                "aur naya QR scan karo.</p>")
        script = ""
    else:
        link = _html.escape(deep_link_url(ip, code, shop, port),
                            quote=True)
        body = (f"<h1>{shop_e}</h1>"
                "<p>Phone connect karne ke liye neeche wala button "
                "dabao.</p>"
                f'<a class="btn" href="{link}">Connect</a>'
                "<p class='small'>Billing Mobile app khulegi. PC par "
                "owner Approve karega, phir clients/items aa "
                "jayenge.</p>")
        # Auto-open attempt; many browsers need a tap for custom
        # schemes, so the big button above is the reliable route.
        raw_link = deep_link_url(ip, code, shop, port)
        script = ("<script>setTimeout(function(){"
                  f"window.location.href={json.dumps(raw_link)};"
                  "},600);</script>")
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,"
            "initial-scale=1'><title>Connect Phone</title><style>"
            "body{font-family:sans-serif;margin:0;padding:32px 20px;"
            "text-align:center;color:#10243e;background:#f4f7fb}"
            "h1{font-size:26px;margin:12px 0}p{font-size:17px;"
            "line-height:1.5}.btn{display:block;margin:28px auto;"
            "max-width:320px;padding:20px;font-size:24px;font-weight:700;"
            "color:#fff;background:#2e7d32;border-radius:10px;"
            "text-decoration:none}.small{font-size:14px;color:#555}"
            "</style></head><body>" + body + script +
            "</body></html>")


def _ip_kind(ip):
    """Guess label for QR window IP buttons. USB tethering usually
    gives the PC a 192.168.42.x (Android) or 172.20.10.x address;
    Windows hotspot is 192.168.137.1. Everything else = WiFi/LAN."""
    if ip.startswith("192.168.42.") or ip.startswith("172.20.10.") \
            or ip == "192.168.137.1":
        return "Wire"
    return "WiFi"


def local_ips(candidates=None):
    """All usable IPv4 addresses of this PC, best first: the default
    route IP (local_ip) first, then private LAN addresses. The QR
    window offers each as a small WiFi/Wire button so a USB-tethered
    phone can scan a QR carrying the wire-network IP."""
    found = []
    if candidates is None:
        candidates = [local_ip()]
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None,
                                           socket.AF_INET):
                candidates.append(info[4][0])
        except OSError:
            pass
    for ip in candidates:
        ip = str(ip or "").strip()
        if not ip or ip in found:
            continue
        parts = ip.split(".")
        if len(parts) != 4 or not all(x.isdigit() for x in parts):
            continue
        if ip.startswith(("127.", "169.254.", "0.")):
            continue
        found.append(ip)
    def rank(ip):
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            try:
                return 2 if 16 <= int(ip.split(".")[1]) <= 31 else 4
            except ValueError:
                return 4
        return 3
    # Keep default-route IP first, sort the rest private-first.
    if found:
        head, tail = found[:1], sorted(found[1:], key=rank)
        found = head + tail
    return found or ["127.0.0.1"]


def ensure_firewall_rule(db=None, platform=None, frozen=None, runner=None,
                         elevate=None):
    """Add inbound TCP 8765 (Private) firewall rule once, Windows exe
    only. Elevates once via UAC if netsh is refused. Never raises.
    Returns 'done'/'exists'/'elevated'/'skipped'/'failed'."""
    platform = sys.platform if platform is None else platform
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if not platform.startswith("win") or not frozen:
        return "skipped"
    try:
        if db is not None and db.get("firewall_rule_done", "") == "1":
            return "done"
    except Exception:
        pass
    name = "Billing App Sync"
    run = runner or (lambda args: subprocess.run(
        args, capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    try:
        shown = run(["netsh", "advfirewall", "firewall", "show", "rule",
                     f"name={name}"])
        if shown.returncode == 0 and name in (shown.stdout or ""):
            if db is not None:
                db.set("firewall_rule_done", "1")
            return "exists"
        add_args = ["netsh", "advfirewall", "firewall", "add", "rule",
                    f"name={name}", "dir=in", "action=allow",
                    "protocol=TCP", "localport=8765", "profile=private"]
        added = run(add_args)
        if added.returncode == 0:
            if db is not None:
                db.set("firewall_rule_done", "1")
            return "done"
        # Refused (not admin): one UAC prompt, remembered either way so
        # the user is never nagged on every startup.
        if elevate is None:
            import ctypes
            params = " ".join(add_args[1:])
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "netsh", params, None, 0)
            ok = rc > 32
        else:
            ok = bool(elevate(add_args))
        if db is not None:
            db.set("firewall_rule_done", "1")
        return "elevated" if ok else "failed"
    except Exception:
        return "failed"


# ----- phone sync HTTP server (stdlib only, daemon thread) -----
def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


class _SyncHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status, text):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        db = DB(self.server.db_path)  # own connection per request/thread
        try:
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if method == "GET" and parsed.path == "/pair":
                # QR scan lands here (plain http, every Camera opens
                # it). The IP the phone actually reached us on is in
                # the Host header - that is the reachable WiFi/Wire
                # IP, so the Connect deep link carries exactly that.
                code = (query.get("code") or [""])[0].strip()
                host = (self.headers.get("Host") or "").split(":")[0]
                ip = host or local_ip()
                shop = db.get("shop_name", "") or ""
                valid = bool(code) and hmac.compare_digest(
                    code, db.pairing_code())
                self._send_html(200, pair_page_html(
                    ip, code, shop, SYNC_PORT, valid=valid))
            elif method == "GET" and parsed.path == "/api/health":
                self._send(200, {"ok": True,
                                 "shop_name": db.get("shop_name", "My Shop")})
            elif method == "GET" and parsed.path in ("/api/catalog", "/api/hello"):
                # hello = approved phone asking for shop/clients/items
                uuid = (query.get("device_uuid") or [""])[0]
                self._send(200, db.catalog_for_device(uuid))
            elif method == "POST" and parsed.path in ("/api/register", "/api/sync",
                                                      "/api/hello"):
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except (ValueError, UnicodeDecodeError):
                    raise SyncError(400, "Invalid JSON")
                if not isinstance(body, dict):
                    raise SyncError(400, "Invalid JSON")
                if parsed.path == "/api/register":
                    self._send(200, db.register_device(
                        body.get("pairing_code"), body.get("mobile_name"),
                        body.get("device_uuid")))
                elif parsed.path == "/api/hello":
                    self._send(200, db.catalog_for_device(
                        body.get("device_uuid")))
                else:
                    self._send(200, db.sync_orders(
                        body.get("device_uuid"), body.get("orders") or []))
            else:
                self._send(404, {"error": "Not found"})
        except SyncError as exc:
            self._send(exc.status, {"error": exc.message, **exc.payload})
        except Exception:
            self._send(500, {"error": "Server error"})
        finally:
            db.conn.close()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def make_sync_server(db_path=DB_PATH, host="0.0.0.0", port=SYNC_PORT):
    server = ThreadingHTTPServer((host, port), _SyncHandler)
    server.daemon_threads = True
    server.db_path = db_path
    return server


def start_sync_server(db_path=DB_PATH, host="0.0.0.0", port=SYNC_PORT):
    """Start in a daemon thread; raises OSError if the port is busy."""
    server = make_sync_server(db_path, host, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="phone-sync")
    thread.start()
    return server, thread


def make_pdf(path, shop, bill, items):
    """Minimal A5 (half A4) PDF, one page per 28 items. No external libraries.
    Safe 36pt margins on both sides so nothing is cut off when printed."""
    def esc(s):
        return str(s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    pages = [items[i:i + 28] for i in range(0, max(len(items), 1), 28)] or [[]]
    objects = []

    def add(obj):
        objects.append(obj if isinstance(obj, bytes) else obj.encode("latin-1", "replace"))
        return len(objects)

    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_b = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    font_bi = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-BoldOblique >>")
    page_ids = []
    content_ids = []
    for pi, page_items in enumerate(pages):
        lines = []

        def text(x, y, s, size=10, bold=True, italic=False):
            fname = "FBI" if italic else ("FB" if bold else "F")
            lines.append(f"0 g BT /{fname} {size} Tf {x} {y} Td ({esc(s)}) Tj ET")

        def right(x, y, s, size=10, bold=True, italic=False):
            w = len(str(s)) * size * 0.52
            text(x - w, y, s, size, bold, italic)

        def center(y, s, size=10, bold=False):
            w = len(str(s)) * size * 0.52
            text((420 - w) / 2, y, s, size, bold)

        def fit(s, max_w, size=10):
            """Shorten text so it stays inside the safe margins."""
            s = str(s)
            max_chars = max(4, int(max_w / (size * 0.55)))
            return s if len(s) <= max_chars else s[:max_chars - 2].rstrip() + ".."

        y = 562
        center(y, fit(shop.get("shop_name", ""), 348, 17), 17, True); y -= 15
        shop_line = "  |  ".join(x for x in [shop.get("shop_address", ""),
                                             f"Phone: {shop['shop_phone']}" if shop.get("shop_phone") else ""] if x)
        if shop_line:
            center(y, fit(shop_line, 348, 10), 10, True); y -= 13
        lines.append(f"0.05 0.28 0.63 RG 2 w 36 {y} m 384 {y} l S"); y -= 16
        text(36, y, f"Bill No: {bill['bill_no']}" + (f"  (Page {pi+1})" if len(pages) > 1 else ""), 10, True)
        right(384, y, f"Date: {bill['bill_date']}", 10, True); y -= 14
        text(36, y, fit(f"Client: {bill['client']}", 205, 10), 10, True)
        right(384, y, f"Phone: {bill['phone']}", 10, True); y -= 14
        order_ref = bill.get("order_ref") if isinstance(bill, dict) else None
        if order_ref:
            text(36, y, f"Order: {order_ref}", 10, True); y -= 14
        y -= 3
        text(36, y, "Item", 10, True); text(235, y, "Qty", 10, True)
        right(340, y, "Price", 10, True); right(384, y, "Total", 10, True); y -= 6
        lines.append(f"0 g 36 {y} m 384 {y} l S"); y -= 14
        for i in page_items:
            text(36, y, fit(i["name"], 193, 10), 10)
            text(235, y, f"{money(i['qty'])} {i.get('unit') or 'Pcs'}", 10, True, True)
            right(340, y, money(i["price"]), 10, True, True)
            right(384, y, money(num(i["qty"]) * num(i["price"])), 10, True, True)
            y -= 13.5
        if pi == len(pages) - 1:
            y -= 4
            lines.append(f"0 g 36 {y} m 384 {y} l S"); y -= 16
            # Summary in full-width rows, no empty left side.
            text(36, y, "Previous Balance: ", 9, True)
            text(124, y, f"+{money(bill['previous'])} PKR", 9, True, True)
            text(195, y, "Discount: ", 9, True)
            text(242, y, f"-{money(bill['discount'])} PKR", 9, True, True)
            right(384, y, f"{money(bill['subtotal'])} PKR", 9, True, True)
            right(384 - len(f"{money(bill['subtotal'])} PKR") * 9 * 0.52 - 4, y, "Subtotal: ", 9, True); y -= 16
            text(36, y, "Grand Total: ", 12, True)
            text(118, y, f"{money(bill['grand'])} PKR", 12, True, True)
            right(384, y, f"{money(bill['paid'])} PKR", 10, True, True)
            right(384 - len(f"{money(bill['paid'])} PKR") * 10 * 0.52 - 4, y, "Amount Paid: ", 10, True); y -= 17
            right(384, y, f"{money(bill['balance'])} PKR", 12, True, True)
            right(384 - len(f"{money(bill['balance'])} PKR") * 12 * 0.52 - 4, y, "Balance Remaining: ", 12, True); y -= 22
            center(y, "Thank you for shopping with us!", 8, True); y -= 11
            center(y, "Software by Samar Sunny - 03052503676", 7, True)
        stream = "\n".join(lines).encode("latin-1", "replace")
        cid = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        content_ids.append(cid)
        page_ids.append(None)
    pages_id = len(objects) + len(pages) + 1
    for idx, cid in enumerate(content_ids):
        pid = add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 420 595] "
            f"/Contents {cid} 0 R /Resources << /Font << /F {font} 0 R /FB {font_b} 0 R /FBI {font_bi} 0 R >> >> >>"
        )
        page_ids[idx] = pid
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    real_pages = add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>")
    catalog = add(f"<< /Type /Catalog /Pages {real_pages} 0 R >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects)+1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    with open(path, "wb") as f:
        f.write(out)
    return path


def make_report_pdf(path, title_lines, body_lines):
    """A4 report PDF from text lines. body_lines: (text, size, bold)."""
    def esc(s):
        return str(s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    per_page = 48
    chunks = [body_lines[i:i + per_page] for i in range(0, max(len(body_lines), 1), per_page)] or [[]]
    objects = []
    def add(obj):
        objects.append(obj if isinstance(obj, bytes) else obj.encode("latin-1", "replace"))
        return len(objects)
    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_b = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    content_ids = []
    for chunk in chunks:
        lines = []
        y = 800
        for t in title_lines:
            w = len(str(t)) * 8
            lines.append(f"0 g BT /FB 15 Tf {(595 - w) / 2:.0f} {y} Td ({esc(t)}) Tj ET")
            y -= 20
        y -= 6
        lines.append(f"0.05 0.28 0.63 RG 2 w 40 {y} m 555 {y} l S")
        y -= 22
        for text, size, bold in chunk:
            fname = "FB" if bold else "F"
            lines.append(f"0 g BT /{fname} {size} Tf 40 {y} Td ({esc(text)}) Tj ET")
            y -= size + 5
        stream = "\n".join(lines).encode("latin-1", "replace")
        content_ids.append(add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"))
    pages_id = len(objects) + len(chunks) + 1
    page_ids = []
    for cid in content_ids:
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
            f"/Contents {cid} 0 R /Resources << /Font << /F {font} 0 R /FB {font_b} 0 R >> >> >>"))
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    real_pages = add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>")
    catalog = add(f"<< /Type /Catalog /Pages {real_pages} 0 R >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects)+1} /Root {catalog} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF").encode()
    with open(path, "wb") as fh:
        fh.write(out)
    return path


def parse_date(s):
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(s or "").strip(), fmt).date()
        except ValueError:
            continue
    return None


def remove_supplier_item(items, index):
    """Remove one not-yet-saved supplier bill item (the ✕ click).
    Returns the new bill total. Out-of-range index changes nothing."""
    if 0 <= index < len(items):
        del items[index]
    return sum(num(i["qty"]) * num(i["purchase"]) for i in items)


def supplier_enter_action(field_name, has_suggestion=False):
    """Enter key on Suppliers Step 2 fields: Item Name picks the first
    suggestion; Qty / Purchase / Sale / Unit add the item (same as
    pressing + Add Item)."""
    if field_name == "item":
        return "pick" if has_suggestion else "add"
    if field_name in ("qty", "purchase", "sale", "unit"):
        return "add"
    return "none"


def supplier_bill_text(shop_name, supplier, bill_no, bill_date, items, previous, total):
    lines = [f"Hello {supplier['name']},",
             f"*{shop_name}* - Supplier Bill {bill_no} ({bill_date})",
             "----------------"]
    for i in items:
        lines.append(f"{i['name']} x {money(i['qty'])} {i.get('unit') or 'Pcs'} @ "
                     f"{money(i['purchase'])} = {money(num(i['qty']) * num(i['purchase']))} PKR")
    lines += ["----------------",
              f"Bill Total: {money(total)} PKR",
              f"Previous Balance: {money(previous)} PKR",
              f"*Total Payable: {money(previous + total)} PKR*",
              "Thank you."]
    return "\n".join(lines)


def make_supplier_pdf(path, shop_name, supplier, bill_no, bill_date, items, previous, total):
    body = [(f"Supplier: {supplier['name']}", 12, True),
            (f"Phone: {supplier['phone'] or ''}   Address: {supplier['address'] or ''}", 11, False),
            (f"Bill No: {bill_no}   Date: {bill_date}", 11, False), ("", 10, False)]
    for i in items:
        body.append((f"{i['name']}  x {money(i['qty'])} {i.get('unit') or 'Pcs'} @ "
                     f"{money(i['purchase'])} = {money(num(i['qty']) * num(i['purchase']))} PKR", 11, False))
    body += [("", 10, False), (f"Bill Total: {money(total)} PKR", 12, True),
             (f"Previous Balance: {money(previous)} PKR", 11, False),
             (f"Total Payable: {money(previous + total)} PKR", 12, True),
             ("", 10, False), ("Software by Samar Sunny - 03052503676", 9, True)]
    return make_report_pdf(path, [shop_name, "Supplier Bill"], body)


# ----- license: one activation key per computer -----
_LIC_PARTS = ["Samar", "Sunny", "Billing", "App", "Shops", "2026", "Okara", "License"]
def _lic_secret():
    return "-".join(_LIC_PARTS).encode()
def machine_code():
    import platform, uuid
    raw = f"{uuid.getnode()}|{platform.node()}|{platform.machine()}"
    h = hashlib.sha256(raw.encode()).hexdigest().upper()
    return f"{h[:4]}-{h[4:8]}-{h[8:12]}"
def activation_key_for(code):
    mac = hmac.new(_lic_secret(), code.strip().upper().encode(), hashlib.sha256).hexdigest().upper()
    return f"{mac[:4]}-{mac[4:8]}-{mac[8:12]}-{mac[12:16]}"
def license_ok(stored_key):
    return hmac.compare_digest(str(stored_key or "").strip().upper(),
                               activation_key_for(machine_code()))


PLANS = {"M": (30, 5, "Monthly"), "Q": (90, 10, "Quarterly"),
         "Y": (365, 15, "Yearly"), "L": (None, None, "Lifetime")}

def subscription_key_for(code, plan, expiry_yyyymmdd):
    msg = f"{code.strip().upper()}|{plan}|{expiry_yyyymmdd}"
    mac = hmac.new(_lic_secret(), msg.encode(), hashlib.sha256).hexdigest().upper()
    return f"{plan}-{expiry_yyyymmdd}-{mac[:4]}-{mac[4:8]}-{mac[8:12]}"

def pin_reset_code_for(code, yyyymmdd):
    """Samar's PIN reset code for one computer on one date, e.g.
    R-20261228-XXXX-XXXX-XXXX. Given out by phone when the shopkeeper
    has lost both the PIN and the recovery code."""
    msg = f"{code.strip().upper()}|PINRESET|{yyyymmdd}"
    mac = hmac.new(_lic_secret(), msg.encode(), hashlib.sha256).hexdigest().upper()
    return f"R-{yyyymmdd}-{mac[:4]}-{mac[4:8]}-{mac[8:12]}"

def pin_reset_code_ok(reset_code, code=None, today=None):
    """True only for this computer's reset code dated today or
    yesterday (so a code given late at night still works next
    morning). Spaces are ignored, dashes are optional."""
    from datetime import datetime
    k = "".join(str(reset_code or "").split()).upper()
    if not k:
        return False
    code = code or machine_code()
    if today is None:
        today = date.today()
    elif isinstance(today, str):
        try:
            today = datetime.strptime(today.strip(), "%Y%m%d").date()
        except ValueError:
            return False
    elif isinstance(today, datetime):
        today = today.date()
    for days_ago in (0, 1):
        expected = pin_reset_code_for(
            code, (today - timedelta(days=days_ago)).strftime("%Y%m%d"))
        if hmac.compare_digest(k, expected) or \
                hmac.compare_digest(k.replace("-", ""), expected.replace("-", "")):
            return True
    return False

def parse_license_key(key, code=None):
    """Return {'plan','expiry'(date or None)} or None if key is invalid.
    Old keys (no plan prefix) are Lifetime."""
    from datetime import datetime
    k = str(key or "").strip().upper().replace(" ", "")
    code = code or machine_code()
    parts = k.split("-")
    if len(parts) == 5 and parts[0] in PLANS and len(parts[1]) == 8 and parts[1].isdigit():
        plan, exp = parts[0], parts[1]
        if hmac.compare_digest(k, subscription_key_for(code, plan, exp)):
            try:
                expiry = datetime.strptime(exp, "%Y%m%d").date()
            except ValueError:
                return None
            return {"plan": plan, "expiry": None if plan == "L" else expiry}
        return None
    expected = activation_key_for(code)
    if hmac.compare_digest(k, expected) or hmac.compare_digest(k.replace("-", ""), expected.replace("-", "")):
        return {"plan": "L", "expiry": None}
    return None

def license_status(db):
    """(ok, plan_name, expiry, days_left, warn_days)"""
    from datetime import date as _date
    info = parse_license_key(db.get("license_key", ""))
    if not info:
        return (False, "", None, None, None)
    days, warn, name = PLANS[info["plan"]]
    if info["expiry"] is None:
        return (True, name, None, None, None)
    left = (info["expiry"] - _date.today()).days
    return (left >= 0, name, info["expiry"], left, warn)

def store_license(db, key):
    info = parse_license_key(key)
    if not info:
        return None
    from datetime import date as _date
    if info["expiry"] is not None and info["expiry"] < _date.today():
        return "expired"
    db.set("license_key", str(key).strip().upper())
    db.set("license_plan", info["plan"])
    db.set("license_expiry", info["expiry"].isoformat() if info["expiry"] else "")
    return info


def run_app():
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import ttk, messagebox, filedialog, simpledialog

    db = DB()
    # Weekly auto backup (Backup/ folder beside the exe, last 8 kept)
    # and Desktop shortcut pointing here, so the app can live on D:
    # while its icon sits on the Desktop / taskbar. Never block startup.
    try:
        db.conn.commit()
        make_auto_backup(DB_PATH, APP_DIR)
    except Exception:
        pass
    try:
        ensure_desktop_shortcut()
    except Exception:
        pass
    # One-time Windows Firewall allow for phone sync (UAC once max).
    threading.Thread(target=lambda: ensure_firewall_rule(db),
                     daemon=True).start()
    root = tk.Tk()
    root.title("Billing App for Shops — by Samar Sunny")
    try:
        # Icon is generated at build time (make_icon.py); if it is
        # missing for any reason the app still starts with the
        # default window icon.
        if sys.platform.startswith("win"):
            ico = resource_path("icon.ico")
            if os.path.exists(ico):
                root.iconbitmap(ico)
        else:
            png = resource_path("icon.png")
            if os.path.exists(png):
                root._app_icon = tk.PhotoImage(file=png)
                root.iconphoto(True, root._app_icon)
    except Exception:
        pass
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{min(1280, sw)}x{min(820, sh - 60)}")
    root.minsize(900, 560)
    try:
        root.state("zoomed")
    except tk.TclError:
        pass
    root.configure(bg=GREY_BG)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("Treeview", font=("Segoe UI", 9), rowheight=17)
    style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))
    style.configure("TButton", font=("Segoe UI", 8, "bold"), padding=(8, 1))
    style.configure("Primary.TButton", font=("Segoe UI", 8, "bold"), padding=(8, 1))

    SIDEBAR = NAVY
    sidebar = tk.Frame(root, bg=SIDEBAR, width=240)
    sidebar.pack(side="left", fill="y")
    sidebar.pack_propagate(False)
    main_area = tk.Frame(root, bg=GREY_BG)
    main_area.pack(side="left", fill="both", expand=True)
    header = tk.Frame(main_area, bg=NAVY)
    header.pack(fill="x")
    page_title = tk.Label(header, text="Bill", bg=NAVY, fg="white",
                          font=("Segoe UI", 18, "bold"))
    page_title.pack(side="left", padx=18, pady=8)
    shop_title = tk.Label(header, text="", bg=NAVY, fg="white", font=("Segoe UI", 13, "bold"))
    shop_title.pack(side="right", padx=(6, 18), pady=8)
    shop_phone_lbl = tk.Label(header, text="", bg=NAVY, fg="#cfd8dc", font=("Segoe UI", 10))
    shop_phone_lbl.pack(side="right", pady=8)
    nav = tk.Frame(sidebar, bg=SIDEBAR)
    nav.pack(fill="both", expand=True, padx=12, pady=12)
    pages = {}
    nav_btns = {}
    content = tk.Frame(main_area, bg=GREY_BG)
    content.pack(fill="both", expand=True, padx=14, pady=10)
    sidebar_state = {"collapsed": False}
    NAV_ICONS = {"Bill": "🧾", "Saved Items": "📦", "Old Bills": "🗂", "Phone Orders": "📱", "Suppliers": "🚚", "Report": "📊", "Settings": "⚙"}
    brand_lbl = tk.Label(nav, text="▣ Billing App", bg=SIDEBAR, fg="white",
                         font=("Segoe UI", 15, "bold"), anchor="w")
    brand_lbl.pack(fill="x", pady=(6, 16), padx=8)

    # Nav items drawn as rounded rectangles on Canvas (Tk buttons cannot
    # do rounded corners), same approved design as Mandi Khata: thin light
    # outline, icon left + label, generous padding, selected item filled
    # lighter blue, Collapse rounded outlined pinned at the bottom.
    NAV_BORDER = "#7fb0e0"
    NAV_SELECTED = "#1976d2"
    NAV_HOVER = "#1256b3"

    class NavItem(tk.Canvas):
        def __init__(self, parent, icon, label, command, height=46, center=False):
            super().__init__(parent, bg=NAVY, height=height, highlightthickness=0, bd=0)
            self.icon, self.label, self.command = icon, label, command
            self.center = center
            self.selected = False
            self.hover = False
            self.bind("<Configure>", lambda e: self.draw())
            self.bind("<Button-1>", lambda e: self.command())
            self.bind("<Enter>", lambda e: self._hover(True))
            self.bind("<Leave>", lambda e: self._hover(False))
            self.configure(cursor="hand2")

        def _hover(self, on):
            self.hover = on
            self.draw()

        def set_selected(self, on):
            self.selected = on
            self.draw()

        def set_label(self, icon, label, center=False):
            self.icon, self.label, self.center = icon, label, center
            self.draw()

        def _round_rect(self, x1, y1, x2, y2, r, **kw):
            pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r,
                   x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r,
                   x1, y1 + r, x1, y1]
            return self.create_polygon(pts, smooth=True, **kw)

        def draw(self):
            self.delete("all")
            w, h = self.winfo_width(), self.winfo_height()
            if w < 10 or h < 10:
                return
            fill = NAV_SELECTED if self.selected else (NAV_HOVER if self.hover else NAVY)
            border = "#a8c8ec" if self.selected else NAV_BORDER
            self._round_rect(1, 1, w - 2, h - 2, 7, fill=fill, outline=border, width=1)
            font = ("Segoe UI", 12, "bold")
            if self.center or not self.label:
                text = self.icon or self.label
                self.create_text(w / 2, h / 2, text=text, fill="white", font=font)
            elif self.icon:
                self.create_text(16, h / 2, text=self.icon, fill="white",
                                 font=("Segoe UI", 13), anchor="w")
                self.create_text(46, h / 2, text=self.label, fill="white",
                                 font=font, anchor="w")
            else:
                self.create_text(w / 2, h / 2, text=self.label, fill="white", font=font)

    def toggle_sidebar():
        sidebar_state["collapsed"] = not sidebar_state["collapsed"]
        if sidebar_state["collapsed"]:
            sidebar.config(width=64)
            brand_lbl.config(text="▣", anchor="center")
            for n, b in nav_btns.items():
                b.set_label(NAV_ICONS[n], "", center=True)
            lock_btn.set_label("🔒", "", center=True)
            toggle_btn.set_label("", "»", center=True)
        else:
            sidebar.config(width=240)
            brand_lbl.config(text="▣ Billing App", anchor="w")
            for n, b in nav_btns.items():
                b.set_label(NAV_ICONS[n], n)
            lock_btn.set_label("🔒", "Lock")
            toggle_btn.set_label("", "« Collapse")
    toggle_btn = NavItem(sidebar, "", "« Collapse", toggle_sidebar, height=42)
    toggle_btn.pack(side="bottom", fill="x", padx=12, pady=(6, 14))

    def refresh_header():
        shop_title.config(text=db.get("shop_name", "My Shop"))
        phone = db.get("shop_phone", "")
        shop_phone_lbl.config(text=f"Shop Phone: {phone}" if phone and set(phone.strip()) != {"0"} else "")

    current_page = {"name": "Bill"}
    # PIN unlock lasts for this session only; restarting the app locks again.
    pin_state = {"unlocked": False, "fails": 0, "wait_until": 0.0}

    def show(name):
        current_page["name"] = name
        for p in pages.values():
            p.pack_forget()
        pages[name].pack(fill="both", expand=True)
        page_title.config(text=name)
        for n, b in nav_btns.items():
            b.set_selected(n == name)
        refresh_lock_ui()
        refreshers.get(name, lambda: None)()

    for name in ["Bill", "Saved Items", "Old Bills", "Phone Orders", "Suppliers", "Report", "Settings"]:
        b = NavItem(nav, NAV_ICONS[name], name, lambda n=name: show(n), height=46)
        b.pack(fill="x", pady=3)
        nav_btns[name] = b
        pages[name] = tk.Frame(content, bg=GREY_BG)
    lock_btn = NavItem(nav, "🔒", "Lock", lambda: lock_app(), height=46)

    def field(parent, label, width=18):
        f = tk.Frame(parent, bg=GREY_BG)
        tk.Label(f, text=label, bg=GREY_BG, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        e = tk.Entry(f, font=("Segoe UI", 10), width=width)
        e.pack(fill="x", ipady=3)
        return f, e


    def fmt_dmy(iso):
        try:
            return datetime.strptime(str(iso).strip(), "%Y-%m-%d").strftime("%d-%m-%Y")
        except Exception:
            return str(iso or "")

    def parse_date_iso(text, default_today=False):
        t = str(text or "").strip()
        if not t:
            return date.today().isoformat() if default_today else ""
        for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d %b %Y"):
            try:
                return datetime.strptime(t, fmt).date().isoformat()
            except ValueError:
                continue
        raise ValueError("Date must be DD-MM-YYYY, like 23-12-2026.")

    def clean_phone(v):
        v = str(v or "").strip()
        return "" if v and set(v) == {"0"} else v

    def open_calendar(entry):
        import calendar as _cal
        try:
            cur = datetime.strptime(parse_date_iso(entry.get(), True), "%Y-%m-%d").date()
        except Exception:
            cur = date.today()
        state = {"y": cur.year, "m": cur.month}
        top = tk.Toplevel(root)
        top.title("Select Date")
        top.transient(root)
        top.resizable(False, False)
        # open directly under the date field, clamped to screen
        x = entry.winfo_rootx(); y = entry.winfo_rooty() + entry.winfo_height() + 2
        x = max(0, min(x, root.winfo_screenwidth() - 280))
        y = max(0, min(y, root.winfo_screenheight() - 300))
        top.geometry(f"+{x}+{y}")
        head = tk.Frame(top); head.pack(fill="x", padx=6, pady=6)
        title = tk.Label(head, font=("Segoe UI", 11, "bold"), fg=NAVY)
        def draw():
            for w in grid.winfo_children():
                w.destroy()
            title.config(text=f"{_cal.month_name[state['m']]} {state['y']}")
            for i, dname in enumerate(["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]):
                tk.Label(grid, text=dname, font=("Segoe UI", 9, "bold"), width=4).grid(row=0, column=i)
            r = 1
            for week in _cal.monthcalendar(state["y"], state["m"]):
                for i, d in enumerate(week):
                    if d:
                        tk.Button(grid, text=str(d), width=4, relief="flat",
                                  font=("Segoe UI", 9, "bold") if (state["y"], state["m"], d) == (cur.year, cur.month, cur.day) else ("Segoe UI", 10),
                                  command=lambda d=d: pick(d)).grid(row=r, column=i, padx=1, pady=1)
                r += 1
        def pick(d):
            entry.delete(0, "end")
            entry.insert(0, f"{d:02d}-{state['m']:02d}-{state['y']}")
            top.destroy(); entry.focus_set()
        def move(delta):
            m = state["m"] + delta
            state["y"] += (m - 1) // 12; state["m"] = (m - 1) % 12 + 1
            draw()
        tk.Button(head, text="<", width=3, command=lambda: move(-1)).pack(side="left")
        title.pack(side="left", expand=True)
        tk.Button(head, text=">", width=3, command=lambda: move(1)).pack(side="right")
        grid = tk.Frame(top); grid.pack(padx=6, pady=(0, 6))
        draw()
        top.focus_set()

    def date_field(parent, label, width=13, value=None):
        f = tk.Frame(parent, bg=GREY_BG)
        tk.Label(f, text=label, bg=GREY_BG, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        inner = tk.Frame(f, bg=GREY_BG); inner.pack(fill="x")
        e = tk.Entry(inner, font=("Segoe UI", 10), width=width)
        e.pack(side="left", ipady=3)
        tk.Button(inner, text="📅", font=("Segoe UI", 10), relief="flat", bg=GREY_BG,
                  command=lambda: open_calendar(e)).pack(side="left", padx=2)
        if value:
            e.insert(0, value)
        return f, e

    def tree(parent, cols, widths, rows=None):
        rows = rows or max(3, min(10, (root.winfo_screenheight() - 780) // 26))
        t = ttk.Treeview(parent, columns=cols, show="headings", height=rows)
        # Scale columns down on smaller screens so the last column and
        # buttons never get cut off (checked at 1024 and 1280 wide).
        available = max(600, min(root.winfo_screenwidth(), 1280) - 340)
        if sum(widths) > available:
            scale = available / sum(widths)
            widths = [max(70, int(w * scale)) for w in widths]
        for c, w in zip(cols, widths):
            t.heading(c, text=c)
            t.column(c, width=w, minwidth=min(60, w), stretch=True,
                     anchor="center" if c != cols[0] else "w")
        sb = ttk.Scrollbar(parent, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return t

    # One compact button size on every page: same as Suppliers "+ Add Item".
    # Sidebar navigation and Login/Activate stay larger; calendar icon excluded.
    def compact_buttons(parent):
        for w in parent.winfo_children():
            if w.winfo_class() == "Button" and str(w.cget("text")) != "📅":
                w.config(font=("Segoe UI", 8, "bold"))
                try:
                    mgr = w.winfo_manager()
                    if mgr == "pack":
                        w.pack_configure(ipadx=8, ipady=1)
                    elif mgr == "grid":
                        w.grid_configure(ipadx=8, ipady=1)
                except tk.TclError:
                    pass
            compact_buttons(w)

    # ---------------- PIN lock (optional, off by default) ----------------
    def pin_locked():
        return db.pin_is_set() and not pin_state["unlocked"]

    def purchase_visible():
        return purchase_price_visible(db.get("show_purchase") == "1",
                                      db.pin_is_set(), pin_state["unlocked"])

    def refresh_lock_ui():
        if db.pin_is_set() and pin_state["unlocked"]:
            lock_btn.pack(fill="x", pady=3)
        else:
            lock_btn.pack_forget()

    def lock_app():
        pin_state["unlocked"] = False
        recovery_lbl.config(text="")
        refresh_lock_ui()
        show(current_page["name"])

    def unlock_session():
        pin_state["unlocked"] = True
        pin_state["fails"] = 0
        pin_state["wait_until"] = 0.0
        refresh_lock_ui()
        show(current_page["name"])

    def pin_wait_left():
        return max(0, int(pin_state["wait_until"] - time.time() + 0.999))

    def register_pin_fail(msg_lbl):
        pin_state["fails"] += 1
        wait = pin_lockout_seconds(pin_state["fails"])
        if wait:
            pin_state["wait_until"] = time.time() + wait
            msg_lbl.config(text=f"Wrong PIN / code. Wait {wait} seconds and try again.")
        else:
            msg_lbl.config(text="Wrong PIN / code. Try again.")

    def try_unlock(pin, msg_lbl):
        wait = pin_wait_left()
        if wait:
            msg_lbl.config(text=f"Please wait. Try again in {wait} seconds.")
            return False
        if db.verify_pin(pin):
            unlock_session()
            return True
        register_pin_fail(msg_lbl)
        return False

    def digits_only(max_len):
        return (root.register(lambda p: p == "" or (p.isdigit() and len(p) <= max_len)), "%P")

    def reset_code_only():
        # Samar reset code: letters, digits and dashes, e.g.
        # R-20261228-XXXX-XXXX-XXXX (25 chars; dashes optional).
        return (root.register(
            lambda p: len(p) <= 25 and re.fullmatch(r"[A-Za-z0-9-]*", p) is not None), "%P")

    def make_lock_panel(parent, heading):
        """Inline lock screen (no popup): PIN entry, forgot-PIN recovery
        flow, and the new recovery code shown once after a reset."""
        panel = tk.Frame(parent, bg="white", bd=1, relief="solid")
        inner = tk.Frame(panel, bg="white")
        inner.pack(expand=True, pady=30)
        tk.Label(inner, text="🔒 " + heading, bg="white", fg=NAVY,
                 font=("Segoe UI", 16, "bold")).pack(pady=(0, 4))
        tk.Label(inner, bg="white", fg="#666666", font=("Segoe UI", 11),
                 text="This page is locked with a PIN. Bill and Old Bills are always open.").pack(pady=(0, 12))
        main_box = tk.Frame(inner, bg="white"); main_box.pack()
        pin_e = tk.Entry(main_box, font=("Segoe UI", 18, "bold"), width=10, justify="center",
                         show="•", validate="key", validatecommand=digits_only(4))
        pin_e.pack(ipady=6)
        msg_lbl = tk.Label(inner, text="", bg="white", fg=RED, font=("Segoe UI", 11, "bold"),
                           wraplength=520, justify="center")
        msg_lbl.pack(pady=8)
        btn_row = tk.Frame(main_box, bg="white"); btn_row.pack()
        tk.Button(btn_row, text="Unlock", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
                  command=lambda: (try_unlock(pin_e.get(), msg_lbl),
                                   pin_e.delete(0, "end"))).pack(side="left", padx=4, ipady=4, ipadx=18)
        forgot_box = tk.Frame(inner, bg="white")
        tk.Label(forgot_box, bg="white", font=("Segoe UI", 11, "bold"),
                 text="Recovery code (8 digits, from your paper)").pack()
        rec_e = tk.Entry(forgot_box, font=("Segoe UI", 14, "bold"), width=14, justify="center",
                         validate="key", validatecommand=digits_only(8))
        rec_e.pack(ipady=4, pady=(2, 8))
        tk.Label(forgot_box, bg="white", font=("Segoe UI", 11, "bold"),
                 text="New PIN (4 digits)").pack()
        new_pin_e = tk.Entry(forgot_box, font=("Segoe UI", 14, "bold"), width=10, justify="center",
                             show="•", validate="key", validatecommand=digits_only(4))
        new_pin_e.pack(ipady=4, pady=(2, 8))
        # Buttons row for the recovery flow (filled in below, once
        # try_reset exists) so it stays above the Samar-code section.
        rec_btns = tk.Frame(forgot_box, bg="white"); rec_btns.pack()
        # PIN and recovery code both lost: Samar gives a dated reset
        # code by phone for the Machine Code shown here. It uses the
        # same New PIN entry above.
        tk.Frame(forgot_box, bg="#cccccc", height=1).pack(fill="x", pady=(10, 8), padx=6)
        tk.Label(forgot_box, bg="white", fg=NAVY, font=("Segoe UI", 11, "bold"),
                 text="Recovery code bhi nahi hai? Samar ko call karo: 03052503676").pack()
        tk.Label(forgot_box, bg="white", fg=NAVY, font=("Segoe UI", 12, "bold"),
                 text=f"Machine Code: {machine_code()}").pack(pady=(2, 6))
        tk.Label(forgot_box, bg="white", font=("Segoe UI", 11, "bold"),
                 text="Reset Code (Samar se mila hua)").pack()
        reset_e = tk.Entry(forgot_box, font=("Segoe UI", 13, "bold"), width=24, justify="center",
                           validate="key", validatecommand=reset_code_only())
        reset_e.pack(ipady=4, pady=(2, 8))
        samar_btns = tk.Frame(forgot_box, bg="white"); samar_btns.pack()
        success_box = tk.Frame(inner, bg="white")
        success_lbl = tk.Label(success_box, bg="white", fg=GREEN, font=("Segoe UI", 12, "bold"),
                               wraplength=520, justify="center")
        success_lbl.pack(pady=(0, 10))
        tk.Button(success_box, text="Continue", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
                  command=unlock_session).pack(ipady=4, ipadx=18)

        def show_forgot():
            main_box.pack_forget(); success_box.pack_forget()
            msg_lbl.config(text="")
            forgot_box.pack(); rec_e.focus_set()

        def show_main():
            forgot_box.pack_forget(); success_box.pack_forget()
            msg_lbl.config(text="")
            main_box.pack(); pin_e.focus_set()

        def do_reset(reset_fn):
            wait = pin_wait_left()
            if wait:
                msg_lbl.config(text=f"Please wait. Try again in {wait} seconds.")
                return
            try:
                code = reset_fn()
            except ValueError as exc:
                if "exactly 4" in str(exc):
                    msg_lbl.config(text="New PIN must be exactly 4 digits.")
                else:
                    register_pin_fail(msg_lbl)
                return
            pin_state["fails"] = 0; pin_state["wait_until"] = 0.0
            rec_e.delete(0, "end"); reset_e.delete(0, "end")
            new_pin_e.delete(0, "end"); pin_e.delete(0, "end")
            forgot_box.pack_forget(); main_box.pack_forget(); msg_lbl.config(text="")
            success_lbl.config(
                text="PIN has been reset. Your NEW recovery code is:\n\n"
                     f"{code}\n\nWrite it on paper and keep it in a safe place. "
                     "The old recovery code will no longer work.")
            success_box.pack()

        def try_reset():
            do_reset(lambda: db.reset_pin_with_recovery(rec_e.get(), new_pin_e.get()))

        def try_samar_reset():
            do_reset(lambda: db.reset_pin_with_reset_code(reset_e.get(), new_pin_e.get()))

        tk.Button(btn_row, text="Forgot PIN?", font=("Segoe UI", 11),
                  command=show_forgot).pack(side="left", padx=4, ipady=4, ipadx=10)
        tk.Button(rec_btns, text="Reset PIN With Recovery Code", bg=NAVY, fg="white",
                  font=("Segoe UI", 11, "bold"), command=try_reset).pack(side="left", padx=4, ipady=4, ipadx=10)
        tk.Button(rec_btns, text="Back", font=("Segoe UI", 11),
                  command=show_main).pack(side="left", padx=4, ipady=4, ipadx=10)
        tk.Button(samar_btns, text="Reset PIN With Samar Code", bg=NAVY, fg="white",
                  font=("Segoe UI", 11, "bold"), command=try_samar_reset).pack(ipady=4, ipadx=10)
        pin_e.bind("<Return>", lambda _e: (try_unlock(pin_e.get(), msg_lbl),
                                           pin_e.delete(0, "end")))
        new_pin_e.bind("<Return>", lambda _e: try_reset())
        reset_e.bind("<Return>", lambda _e: try_samar_reset())
        panel._pin_entry = pin_e
        panel._show_main = show_main
        return panel

    # ---------------- Bill page ----------------
    bill_page = pages["Bill"]
    row = tk.Frame(bill_page, bg=GREY_BG); row.pack(fill="x")
    f = tk.Frame(row, bg=GREY_BG)
    tk.Label(f, text="Client Name", bg=GREY_BG, font=("Segoe UI", 11, "bold")).pack(anchor="w")
    client_e = tk.Entry(f, font=("Segoe UI", 12))
    client_e.pack(fill="x", ipady=3)
    f.pack(side="left", expand=True, fill="x", padx=3)
    f, phone_e = field(row, "Client Phone"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, billno_e = field(row, "Bill Number"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, billdate_e = field(row, "Bill Date"); f.pack(side="left", expand=True, fill="x", padx=3)
    billdate_e.insert(0, date.today().strftime("%d %b %Y"))

    client_id_lbl = tk.Label(bill_page, text="", bg=GREY_BG, fg=NAVY, font=("Segoe UI", 10, "bold"))
    client_id_lbl.pack(anchor="w", padx=4)
    row = tk.Frame(bill_page, bg=GREY_BG); row.pack(fill="x", pady=(2, 4))
    f = tk.Frame(row, bg=GREY_BG)
    tk.Label(f, text="Item Name", bg=GREY_BG, font=("Segoe UI", 11, "bold")).pack(anchor="w")
    item_e = tk.Entry(f, font=("Segoe UI", 12))
    item_e.pack(fill="x", ipady=3)
    f.pack(side="left", expand=True, fill="x", padx=3)
    f, qty_e = field(row, "Qty"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, price_e = field(row, "Price (PKR)"); f.pack(side="left", expand=True, fill="x", padx=3)
    add_btn = tk.Button(row, text="+ Add Item", bg=NAVY, fg="white", font=("Segoe UI", 11, "bold"))
    add_btn.pack(side="left", padx=3, pady=(16, 0), ipady=2, ipadx=10)
    add_page_btn = tk.Button(row, text="+ Add Page", bg=NAVY, fg="white", font=("Segoe UI", 11, "bold"))
    add_page_btn.pack(side="left", padx=3, pady=(16, 0), ipady=2, ipadx=10)
    scan_lbl = tk.Label(bill_page, bg=GREY_BG, fg=NAVY, font=("Segoe UI", 10, "bold"), anchor="w",
                        text="Barcode: click Item Name box and scan (or type the barcode number and press Enter).")
    scan_lbl.pack(fill="x", padx=4)

    tf_bill = tk.Frame(bill_page, bg=GREY_BG); tf_bill.pack(fill="both", expand=True, pady=4)
    bill_tree = tree(tf_bill, ["Item Name", "Quantity", "Price (PKR)", "Total (PKR)", "Page", "✕"], [500, 170, 170, 190, 80, 60])

    summary = tk.Frame(bill_page, bg="white", bd=1, relief="solid")
    summary.pack(fill="x", pady=6)
    sum_vars = {}
    for label in ["Subtotal", "Discount", "Previous Balance", "Grand Total Payable", "Amount Paid", "Balance Remaining"]:
        f = tk.Frame(summary, bg="white"); f.pack(side="left", expand=True, fill="x", padx=6, pady=6)
        tk.Label(f, text=label, bg="white", font=("Segoe UI", 10, "bold")).pack()
        if label in ("Discount", "Previous Balance", "Amount Paid"):
            e = tk.Entry(f, font=("Segoe UI", 12, "bold"), justify="center", width=10); e.insert(0, "0"); e.pack(fill="x", ipady=4)
            sum_vars[label] = e
        else:
            v = tk.StringVar(value="0 PKR")
            tk.Label(f, textvariable=v, bg="white", font=("Segoe UI", 12, "bold"),
                     fg=RED if label == "Balance Remaining" else NAVY).pack(ipady=4)
            sum_vars[label] = v

    bill_items = []
    state = {"page": 1, "saved_id": None, "pending_barcode": ""}

    def bill_totals():
        return compute_totals(bill_items, num(sum_vars["Discount"].get()),
                              num(sum_vars["Previous Balance"].get()), num(sum_vars["Amount Paid"].get()))

    def refresh_bill():
        bill_tree.delete(*bill_tree.get_children())
        for i in bill_items:
            bill_tree.insert("", "end", values=(i["name"], f"{money(i['qty'])} {i.get('unit') or 'Pcs'}", money(i["price"]),
                                                money(num(i["qty"]) * num(i["price"])), i["page"], "✕"))
        sub, grand, bal = bill_totals()
        sum_vars["Subtotal"].set(f"{money(sub)} PKR")
        sum_vars["Grand Total Payable"].set(f"{money(grand)} PKR")
        sum_vars["Balance Remaining"].set(f"{money(bal)} PKR")
        names = [r["name"] for r in db.conn.execute("SELECT name FROM items ORDER BY name")]
        clients = db.conn.execute("SELECT name, phone FROM clients ORDER BY name").fetchall()
        if "refresh_save_buttons" in globals():
            pass
        try:
            refresh_save_buttons()
        except NameError:
            pass

    def fill_price(_=None):
        row = db.conn.execute("SELECT sale FROM items WHERE name=? COLLATE NOCASE", (item_e.get().strip(),)).fetchone()
        if row is None:
            row = db.find_item_by_barcode(item_e.get())
        if row:
            price_e.delete(0, "end"); price_e.insert(0, money(row["sale"]))

    def clear_add_row():
        item_e.delete(0, "end"); qty_e.delete(0, "end"); price_e.delete(0, "end")
        refresh_bill(); item_e.focus_set()

    def stock_ok(name, add_qty):
        row = db.conn.execute("SELECT stock FROM items WHERE name=? COLLATE NOCASE",
                              (name,)).fetchone()
        if row is None:
            return True
        already = sum(num(i["qty"]) for i in bill_items
                      if i["name"].lower() == name.lower())
        if already + add_qty > num(row["stock"]):
            scan_lbl.config(fg=RED, text=f"Only {money(row['stock'])} in stock for "
                                         f"'{name}'. Quantity cannot be more than stock.")
            qty_e.focus_set(); qty_e.select_range(0, "end")
            return False
        return True

    def add_item(_=None):
        name, qty, price = item_e.get().strip(), num(qty_e.get()), num(price_e.get())

        # 1) A scan (or typed barcode + Enter) of a saved item.
        saved = db.find_item_by_barcode(name)
        if saved is not None:
            if not stock_ok(saved["name"], qty if qty > 0 else 1):
                return
            line, _new = add_scanned_item(bill_items, dict(saved),
                                          qty=qty if qty > 0 else 1, page=state["page"])
            state["pending_barcode"] = ""
            scan_lbl.config(fg=GREEN, text=f"Scanned: {line['name']}  x  {money(line['qty'])}"
                                           "   — scan again to add one more.")
            clear_add_row()
            return

        # 2) Finishing an unknown barcode: name + price typed inline,
        #    save it as a new saved item with that barcode, then bill it.
        if state["pending_barcode"]:
            if not name or price <= 0:
                scan_lbl.config(fg=RED, text=f"New barcode {state['pending_barcode']}: "
                                             "write item name and sale price, then press Enter.")
                item_e.focus_set()
                return
            try:
                db.add_item(name, stock=0, purchase=0, sale=price,
                            barcode=state["pending_barcode"])
            except ValueError as exc:
                scan_lbl.config(fg=RED, text=str(exc))
                return
            saved = db.find_item_by_barcode(state["pending_barcode"])
            line, _new = add_scanned_item(bill_items, dict(saved),
                                          qty=qty if qty > 0 else 1, page=state["page"])
            scan_lbl.config(fg=GREEN, text=f"Saved new item '{line['name']}' with barcode "
                                           f"{state['pending_barcode']} and added to bill.")
            state["pending_barcode"] = ""
            clear_add_row()
            return

        # 3) Unknown barcode scanned: ask inline (no popup) for name/price.
        if looks_like_barcode(name) and price <= 0:
            state["pending_barcode"] = normalize_barcode(name)
            scan_lbl.config(fg=RED, text=f"New barcode {state['pending_barcode']} is not saved yet. "
                                         "Write item name and sale price above, then press Enter.")
            item_e.delete(0, "end"); item_e.focus_set()
            return

        # 4) Normal manual add, exactly as before.
        if not name or qty <= 0:
            scan_lbl.config(fg=RED, text="Write item name and quantity first, or scan a barcode.")
            item_e.focus_set()
            return
        if not stock_ok(name, qty):
            return
        saved = db.conn.execute("SELECT purchase, unit FROM items WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if saved and num(saved["purchase"]) > 0 and price < num(saved["purchase"]):
            scan_lbl.config(fg=RED, text="Sale price is less than purchase price.")
            price_e.focus_set(); price_e.select_range(0, "end")
            return
        bill_items.append({"name": name, "qty": qty, "price": price,
                           "purchase": saved["purchase"] if saved else 0, "page": state["page"],
                           "unit": (saved["unit"] if saved else None) or "Pcs"})
        scan_lbl.config(fg=NAVY, text="Barcode: click Item Name box and scan "
                                      "(or type the barcode number and press Enter).")
        clear_add_row()

    add_btn.config(command=add_item)
    item_e.bind("<<ComboboxSelected>>", fill_price)
    item_e.bind("<FocusOut>", fill_price)
    for e in (item_e, qty_e, price_e):
        e.bind("<Return>", add_item)
    for label in ("Discount", "Previous Balance", "Amount Paid"):
        sum_vars[label].bind("<KeyRelease>", lambda _e: refresh_bill())

    def clean_client_name():
        raw = client_e.get().strip()
        if raw.endswith(")") and " (" in raw:
            name, phone = raw.rsplit(" (", 1)
            phone = phone[:-1].strip()
            if db.find_client(name.strip(), phone):
                return name.strip(), phone
        return raw, phone_e.get().strip()

    def auto_previous(_=None):
        cname, cphone = clean_client_name()
        if cname != client_e.get().strip():
            client_e.delete(0, "end"); client_e.insert(0, cname)
            phone_e.delete(0, "end"); phone_e.insert(0, cphone)
        bal = db.previous_balance(cname, cphone)
        crow = db.find_client(cname, cphone)
        client_id_lbl.config(text=f"Client ID: {db.client_code(crow['id'])}" if crow else "New client - ID will be created on save")
        sum_vars["Previous Balance"].delete(0, "end")
        sum_vars["Previous Balance"].insert(0, money(bal))
        refresh_bill()

    client_e.bind("<FocusOut>", auto_previous)
    client_e.bind("<<ComboboxSelected>>", auto_previous)

    # Auto suggestions: list opens by itself while typing, click a name.
    def attach_suggestions(entry, get_values, on_pick, on_enter_fallback=None, after_pick=None):
        box = {"win": None, "list": None, "hi": -1}
        def hide():
            if box["win"] is not None:
                box["win"].destroy(); box["win"] = None; box["list"] = None
            box["hi"] = -1
        def show(event=None):
            # Arrow / Enter / Escape are handled separately; do not let
            # their KeyRelease rebuild the list and lose the highlight.
            if event is not None and getattr(event, "keysym", "") in (
                    "Down", "Up", "Return", "KP_Enter", "Escape"):
                return
            typed = entry.get().strip().lower()
            if not typed:
                hide(); return
            matches = suggestion_matches(get_values(), typed)
            if not matches:
                hide(); return
            if box["win"] is None:
                win = tk.Toplevel(root); win.overrideredirect(True)
                win.attributes("-topmost", True)
                lst = tk.Listbox(win, font=("Segoe UI", 12), activestyle="none",
                                 selectbackground=NAVY, selectforeground="white")
                lst.pack(fill="both", expand=True)
                box["win"], box["list"] = win, lst
                lst.bind("<ButtonPress-1>", pick)
            lst = box["list"]
            lst.delete(0, "end")
            for m in matches:
                lst.insert("end", m)
            lst.config(height=len(matches))
            box["hi"] = -1
            x = entry.winfo_rootx(); y = entry.winfo_rooty() + entry.winfo_height()
            box["win"].geometry(f"{entry.winfo_width()}x{len(matches)*26+4}+{x}+{y}")
            box["win"].lift()
        def choose(idx):
            value = strip_stock_label(box["list"].get(idx))
            entry.delete(0, "end"); entry.insert(0, value)
            hide(); on_pick()
            if after_pick:
                after_pick()
        def pick(event=None):
            if not box["list"]:
                return
            idx = box["list"].nearest(event.y) if event is not None else -1
            sel = (idx,) if idx >= 0 else box["list"].curselection()
            if sel:
                choose(sel[0])
        def arrow(key):
            def handler(_e=None):
                if box["list"] is None:
                    show()
                    if box["list"] is None:
                        return "break"
                box["hi"] = suggestion_nav_index(box["hi"], key, box["list"].size())
                if box["hi"] >= 0:
                    box["list"].selection_clear(0, "end")
                    box["list"].selection_set(box["hi"])
                    box["list"].activate(box["hi"])
                    box["list"].see(box["hi"])
                return "break"
            return handler
        def enter_pick(_e=None):
            if box["list"] is not None and box["list"].size() > 0:
                # Highlighted row (arrow keys) wins; otherwise first match.
                choose(box["hi"] if box["hi"] >= 0 else 0)
                return "break"
            if on_enter_fallback:
                return on_enter_fallback()
            return "break"
        entry.bind("<Return>", enter_pick)
        entry.bind("<KP_Enter>", enter_pick)
        entry.bind("<Down>", arrow("Down"))
        entry.bind("<Up>", arrow("Up"))
        entry.bind("<KeyRelease>", show, add="+")
        entry.bind("<Escape>", lambda _e: (hide(), "break")[1], add="+")
        entry.bind("<FocusOut>", lambda _e: root.after(600, hide), add="+")

    attach_suggestions(client_e, db.client_suggestion_values,
                       auto_previous, after_pick=lambda: item_e.focus_set())
    attach_suggestions(item_e,
                       lambda: [item_suggestion_label(r["name"], r["stock"]) for r in
                                db.conn.execute("SELECT name, stock FROM items ORDER BY name")],
                       fill_price, on_enter_fallback=add_item,
                       after_pick=lambda: qty_e.focus_set())
    phone_e.bind("<FocusOut>", auto_previous)

    def delete_selected(_=None):
        sel = bill_tree.selection()
        if sel:
            idx = bill_tree.index(sel[0])
            del bill_items[idx]
            refresh_bill()

    bill_tree.bind("<Delete>", delete_selected)
    def cross_click(event):
        if bill_tree.identify_column(event.x) == "#6":
            row_id = bill_tree.identify_row(event.y)
            if row_id:
                del bill_items[bill_tree.index(row_id)]
                refresh_bill()
    bill_tree.bind("<ButtonRelease-1>", cross_click)

    def current_bill_dict():
        sub, grand, bal = bill_totals()
        return {"bill_no": billno_e.get().strip() or db.next_bill_no(), "bill_date": billdate_e.get().strip(),
                "client": client_e.get().strip(), "phone": phone_e.get().strip(), "subtotal": sub,
                "discount": num(sum_vars["Discount"].get()), "previous": num(sum_vars["Previous Balance"].get()),
                "grand": grand, "paid": num(sum_vars["Amount Paid"].get()), "balance": bal}

    def clear_bill():
        bill_items.clear(); state["page"] = 1; state["saved_id"] = None
        state["pending_barcode"] = ""
        scan_lbl.config(fg=NAVY, text="Barcode: click Item Name box and scan "
                                      "(or type the barcode number and press Enter).")
        for e in (client_e, phone_e, item_e, qty_e, price_e):
            e.delete(0, "end")
        billno_e.delete(0, "end"); billno_e.insert(0, db.next_bill_no())
        billdate_e.delete(0, "end"); billdate_e.insert(0, date.today().strftime("%d %b %Y"))
        for label in ("Discount", "Previous Balance", "Amount Paid"):
            sum_vars[label].delete(0, "end"); sum_vars[label].insert(0, "0")
        refresh_bill()

    def save_bill(action=None):
        if not bill_items:
            messagebox.showwarning("Save Bill", "Add at least one item first.")
            return None
        b = current_bill_dict()
        bid = db.save_bill(b["bill_no"], b["bill_date"], b["client"], b["phone"], bill_items,
                           b["discount"], b["previous"], b["paid"])
        state["saved_id"] = bid
        saved_items = list(bill_items)
        clear_bill()
        refresh_old()  # Old Bills list + Customers panel balance stay current
        if action == "whatsapp" and db.get("save_whatsapp_btn", "1") == "1":
            whatsapp_bill(saved_items, b)
        elif action == "whatsapp":
            # WhatsApp OFF in Settings: this button only saves the bill.
            messagebox.showinfo("Saved", f"Bill {b['bill_no']} saved.")
        elif action == "print":
            print_bill(saved_items, b)
        else:
            messagebox.showinfo("Saved", f"Bill {b['bill_no']} saved.")
        return bid

    def print_bill(items=None, bill=None):
        items = bill_items if items is None else items
        bill = current_bill_dict() if bill is None else bill
        if not items:
            messagebox.showwarning("Print", "Add at least one item first.")
            return
        shop = {"shop_name": db.get("shop_name"), "shop_phone": db.get("shop_phone"),
                "shop_address": db.get("shop_address")}
        path = bill_pdf_path(bill)
        make_pdf(path, shop, bill, items)
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # noqa
            elif sys.platform == "darwin":
                os.system(f'open "{path}"')
            else:
                os.system(f'xdg-open "{path}" >/dev/null 2>&1 &')
        except Exception:
            pass
        messagebox.showinfo("Print Half A4 (A5)", f"Bill PDF created:\n{path}\n\nPrint it with paper size A5 (half of A4), scale Actual Size / 100%.")

    def bill_text(shop, bill, items):
        lines = [f"Hello {bill['client']},",
                 f"*{shop['shop_name']}* - Bill {bill['bill_no']} ({bill['bill_date']})",
                 "----------------"]
        for i in items:
            lines.append(f"{i['name']} x {money(i['qty'])} {i.get('unit') or 'Pcs'} @ {money(i['price'])} = "
                         f"{money(num(i['qty']) * num(i['price']))} PKR")
        lines += ["----------------",
                  f"Subtotal: {money(bill['subtotal'])} PKR",
                  f"Discount: -{money(bill['discount'])} PKR",
                  f"Previous Balance: +{money(bill['previous'])} PKR",
                  f"*Grand Total: {money(bill['grand'])} PKR*",
                  f"Amount Paid: {money(bill['paid'])} PKR",
                  f"*Balance Remaining: {money(bill['balance'])} PKR*",
                  "Thank you for shopping with us!"]
        return "\n".join(lines)

    def whatsapp_bill(items=None, bill=None):
        items = bill_items if items is None else items
        bill = current_bill_dict() if bill is None else bill
        if not items:
            messagebox.showwarning("WhatsApp", "Add at least one item first.")
            return
        digits = "".join(ch for ch in str(bill.get("phone", "")) if ch.isdigit())
        if digits.startswith("0"):
            digits = "92" + digits[1:]
        if len(digits) < 11:
            messagebox.showwarning("WhatsApp", "Write the client phone number first (like 03001234567).")
            return
        shop = {"shop_name": db.get("shop_name"), "shop_phone": db.get("shop_phone"),
                "shop_address": db.get("shop_address")}
        msg = bill_text(shop, bill, items)
        webbrowser.open(f"https://wa.me/{digits}?text={urllib.parse.quote(msg)}")

    btns = tk.Frame(bill_page, bg=GREY_BG); btns.pack(fill="x", pady=4)
    save_wa_btn = tk.Button(btns, text="Save + WhatsApp", bg="#1FA855", fg="white",
                            font=("Segoe UI", 11, "bold"), command=lambda: save_bill("whatsapp"))
    save_print_btn = tk.Button(btns, text="Save + Print", bg="#5B4CAD", fg="white",
                               font=("Segoe UI", 11, "bold"), command=lambda: save_bill("print"))
    def refresh_save_buttons():
        save_wa_btn.pack_forget(); save_print_btn.pack_forget()
        # Only two save buttons: Save + WhatsApp (Settings se ON/OFF)
        # and Save + Print (hamesha).
        save_print_btn.pack(side="right", padx=3, ipady=2, ipadx=10)
        save_wa_btn.pack(side="right", padx=3, ipady=2, ipadx=10, before=save_print_btn)
    tk.Button(btns, text="New Bill", font=("Segoe UI", 12),
              command=clear_bill).pack(side="left", padx=3, ipady=4, ipadx=10)
    page_lbl = tk.Label(btns, text="Page 1", bg=GREY_BG, font=("Segoe UI", 11, "bold"))
    page_lbl.pack(side="right", padx=8)

    def add_page():
        state["page"] += 1
        page_lbl.config(text=f"Page {state['page']}")
        item_e.focus_set()

    add_page_btn.config(command=add_page)

    def enter_save(_=None):
        action = db.get("enter_action", "whatsapp")
        if action in ("whatsapp", "print") and bill_items:
            save_bill(action)
        return "break"
    for _e in (phone_e, billno_e, billdate_e,
               sum_vars["Discount"], sum_vars["Previous Balance"], sum_vars["Amount Paid"]):
        _e.bind("<Return>", enter_save)

    # ---------------- Saved Items page ----------------
    items_page = pages["Saved Items"]
    row = tk.Frame(items_page, bg=GREY_BG); row.pack(fill="x")
    f, s_name = field(row, "Item Name"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, s_barcode = field(row, "Barcode (scan here)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, s_stock = field(row, "Qty in Stock"); f.pack(side="left", expand=True, fill="x", padx=3)
    f = tk.Frame(row, bg=GREY_BG)
    tk.Label(f, text="Unit", bg=GREY_BG, font=("Segoe UI", 10, "bold")).pack(anchor="w")
    s_unit = ttk.Combobox(f, values=["Pcs", "Kg", "Gram", "Mann", "Litre", "Dozen"],
                          state="readonly", font=("Segoe UI", 11))
    s_unit.set("Pcs"); s_unit.pack(fill="x", ipady=3)
    f.pack(side="left", expand=True, fill="x", padx=3)
    s_purchase_frame, s_purchase = field(row, "Purchase Price (PKR)")
    s_purchase_frame.pack(side="left", expand=True, fill="x", padx=3)
    s_sale_frame, s_sale = field(row, "Sale Price (PKR)")
    s_sale_frame.pack(side="left", expand=True, fill="x", padx=3)
    row = tk.Frame(items_page, bg=GREY_BG); row.pack(fill="x", pady=4)
    f, s_search = field(row, "Search Item / Barcode"); f.pack(side="left", expand=True, fill="x", padx=3)
    s_search_btn = tk.Button(row, text="Search", bg=NAVY, fg="white",
                             font=("Segoe UI", 8, "bold"),
                             command=lambda: refresh_items())
    s_search_btn.pack(side="left", padx=3, pady=(18, 0), ipady=1, ipadx=8)
    item_status_lbl = tk.Label(items_page, text="", bg=GREY_BG, fg=RED,
                               font=("Segoe UI", 10, "bold"), anchor="w")
    item_status_lbl.pack(fill="x", padx=4)
    # Shown only while PIN-locked: purchase price stays hidden, the rest
    # of Saved Items (add/edit/barcode) keeps working without the PIN.
    saved_lock_bar = tk.Frame(items_page, bg="#fff3e0", bd=1, relief="solid")
    tk.Label(saved_lock_bar, bg="#fff3e0", font=("Segoe UI", 11, "bold"),
             text="🔒 Purchase price is locked with a PIN. Unlock:").pack(side="left", padx=8, pady=6)
    saved_pin_e = tk.Entry(saved_lock_bar, font=("Segoe UI", 13, "bold"), width=8,
                           justify="center", show="•", validate="key",
                           validatecommand=digits_only(4))
    saved_pin_e.pack(side="left", padx=4, ipady=3)
    saved_lock_msg = tk.Label(saved_lock_bar, text="", bg="#fff3e0", fg=RED,
                              font=("Segoe UI", 10, "bold"))
    tk.Button(saved_lock_bar, text="Unlock", bg=NAVY, fg="white", font=("Segoe UI", 11, "bold"),
              command=lambda: (try_unlock(saved_pin_e.get(), saved_lock_msg),
                               saved_pin_e.delete(0, "end"))).pack(side="left", padx=4, ipady=3, ipadx=12)
    tk.Button(saved_lock_bar, text="Forgot PIN?", font=("Segoe UI", 10),
              command=lambda: show("Settings")).pack(side="left", padx=4, ipady=3, ipadx=8)
    saved_lock_msg.pack(side="left", padx=6)
    saved_pin_e.bind("<Return>", lambda _e: (try_unlock(saved_pin_e.get(), saved_lock_msg),
                                             saved_pin_e.delete(0, "end")))
    tf_items = tk.Frame(items_page, bg=GREY_BG); tf_items.pack(fill="both", expand=True)
    items_tree = None

    def refresh_items():
        nonlocal items_tree
        for w in tf_items.winfo_children():
            w.destroy()
        if pin_locked():
            s_purchase_frame.pack_forget()
            s_purchase.delete(0, "end")
            saved_lock_bar.pack(fill="x", pady=(0, 6), before=tf_items)
        else:
            saved_lock_bar.pack_forget()
            saved_lock_msg.config(text="")
            s_purchase_frame.pack(side="left", expand=True, fill="x", padx=3,
                                  before=s_sale_frame)
        # No per-item Profit column here: total profit lives on Report.
        cols = ["Item Name", "Barcode", "Qty in Stock", "Unit"]
        widths = [380, 220, 160, 100]
        if purchase_visible():
            cols.append("Purchase Price"); widths.append(200)
        cols.append("Sale Price (PKR)"); widths.append(200)
        items_tree = tree(tf_items, cols, widths)
        items_tree.tag_configure("low", background="#ffebee", foreground=RED)
        rows = db.search_items(s_search.get())
        threshold = num(db.get("low_stock", "20"))
        for r in rows:
            vals = [r["name"], r["barcode"] or "", money(r["stock"]), r["unit"] or "Pcs"]
            if purchase_visible():
                vals.append(money(r["purchase"]))
            vals.append(money(r["sale"]))
            is_low = r["stock"] <= threshold
            items_tree.insert("", "end", iid=str(r["id"]), values=vals, tags=("low",) if is_low else ())
        items_tree.bind("<<TreeviewSelect>>", load_selected_item)
        items_tree.bind("<Delete>", lambda _e: delete_item())

    def load_selected_item(_=None):
        sel = items_tree.selection() if items_tree else []
        if not sel:
            return
        r = db.conn.execute("SELECT * FROM items WHERE id=?", (sel[0],)).fetchone()
        if r:
            for e, v in [(s_name, r["name"]), (s_barcode, r["barcode"] or ""),
                         (s_stock, money(r["stock"])),
                         (s_purchase, "" if pin_locked() else money(r["purchase"])),
                         (s_sale, money(r["sale"]))]:
                e.delete(0, "end"); e.insert(0, v)
            s_unit.set(r["unit"] or "Pcs")

    def save_item(update=False):
        name = s_name.get().strip()
        if not name:
            item_status_lbl.config(text="Write item name first.")
            s_name.focus_set()
            return
        try:
            if update:
                sel = items_tree.selection()
                if not sel:
                    item_status_lbl.config(text="Select an item from the list first, then press Update.")
                    return
                # Locked: purchase=None keeps the stored purchase price.
                db.update_item(sel[0], name, s_stock.get(),
                               None if pin_locked() else s_purchase.get(),
                               s_sale.get(), s_barcode.get(), s_unit.get())
            else:
                db.add_item(name, s_stock.get(),
                            0 if pin_locked() else s_purchase.get(),
                            s_sale.get(), s_barcode.get(), s_unit.get())
        except ValueError as exc:
            # Inline message, no popup (duplicate name/barcode etc.).
            item_status_lbl.config(text=str(exc))
            return
        item_status_lbl.config(text="")
        for e in (s_name, s_barcode, s_stock, s_purchase, s_sale):
            e.delete(0, "end")
        refresh_items(); refresh_bill(); s_name.focus_set()

    def scan_into_saved(_=None):
        """Enter in the Barcode box: a known barcode loads that item for
        editing; a new one just moves on so the form can be completed."""
        row = db.find_item_by_barcode(s_barcode.get())
        if row is not None and s_name.get().strip().lower() in ("", row["name"].lower()):
            for e, v in [(s_name, row["name"]), (s_stock, money(row["stock"])),
                         (s_purchase, "" if pin_locked() else money(row["purchase"])),
                         (s_sale, money(row["sale"]))]:
                e.delete(0, "end"); e.insert(0, v)
            s_unit.set(r["unit"] or "Pcs")
            item_status_lbl.config(
                text=f"Barcode already saved for '{row['name']}'. "
                     "Change anything and press Update Selected Item.")
            refresh_items()
            if items_tree.exists(str(row["id"])):
                items_tree.selection_set(str(row["id"]))
            return
        if s_name.get().strip():
            save_item(False)
        else:
            item_status_lbl.config(text="New barcode. Now write item name, stock and prices, "
                                        "then press + Save New Item.")
            s_name.focus_set()

    def delete_item():
        sel = items_tree.selection() if items_tree else []
        if sel and messagebox.askyesno("Delete Item", "Delete this saved item?"):
            db.conn.execute("DELETE FROM items WHERE id=?", (sel[0],)); db.conn.commit()
            refresh_items(); refresh_bill()

    def backup():
        folder = filedialog.askdirectory(title="Choose backup folder (USB / folder)")
        if not folder:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(folder, f"billing-backup-{stamp}.db")
        db.conn.commit(); shutil.copyfile(DB_PATH, dest)
        messagebox.showinfo("Backup Data", f"Backup saved:\n{dest}")

    tk.Button(row, text="+ Save New Item", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=lambda: save_item(False)).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=12)
    tk.Button(row, text="Update Selected Item", font=("Segoe UI", 12),
              command=lambda: save_item(True)).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=10)
    def pick_saved_suggestion():
        row = db.conn.execute("SELECT id FROM items WHERE name=? COLLATE NOCASE",
                              (s_name.get().strip(),)).fetchone()
        if row and items_tree.exists(str(row["id"])):
            items_tree.selection_set(str(row["id"]))
            load_selected_item()
    attach_suggestions(s_name,
                       lambda: [item_suggestion_label(r["name"], r["stock"]) for r in
                                db.conn.execute("SELECT name, stock FROM items ORDER BY name")],
                       pick_saved_suggestion,
                       on_enter_fallback=lambda: (save_item(False), "break")[1])
    s_search.bind("<KeyRelease>", lambda _e: refresh_items())
    s_search.bind("<Return>", lambda _e: refresh_items())
    s_barcode.bind("<Return>", scan_into_saved)
    for e in (s_stock, s_purchase, s_sale):
        e.bind("<Return>", lambda _e: save_item(False))
    btns = tk.Frame(items_page, bg=GREY_BG); btns.pack(fill="x", pady=6)
    tk.Button(btns, text="Delete Selected Item", font=("Segoe UI", 12),
              command=delete_item).pack(side="left", padx=3, ipady=4, ipadx=10)
    tk.Button(btns, text="Backup Data", bg=GREEN, fg="white", font=("Segoe UI", 12, "bold"),
              command=backup).pack(side="left", padx=3, ipady=4, ipadx=16)

    def bill_date_iso(s):
        for fmt in ("%d %b %Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(str(s).strip(), fmt).date().isoformat()
            except ValueError:
                continue
        return str(s)

    # ---------------- Old Bills page ----------------
    old_page = pages["Old Bills"]
    # Approved split: bills left (~68%), Customers panel right (~32%)
    # with only Customer Name | Balance, like the preview Samar approved.
    old_page.columnconfigure(0, weight=68, uniform="oldbills")
    old_page.columnconfigure(1, weight=32, uniform="oldbills")
    old_page.rowconfigure(0, weight=1)
    old_left = tk.Frame(old_page, bg=GREY_BG)
    old_left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    cust_panel = tk.Frame(old_page, bg=GREY_BG)
    cust_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
    row = tk.Frame(old_left, bg=GREY_BG); row.pack(fill="x")
    f, o_search = field(row, "Search Client / Phone / Address"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, o_billno = field(row, "Bill Number"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, o_from = date_field(row, "From Date", width=10); f.pack(side="left", padx=3)
    f, o_to = date_field(row, "To Date", width=10); f.pack(side="left", padx=3)
    o_search_btn = tk.Button(row, text="Search", bg=NAVY, fg="white",
                             font=("Segoe UI", 8, "bold"),
                             command=lambda: refresh_old())
    o_search_btn.pack(side="left", padx=3, pady=(18, 0), ipady=1, ipadx=8)
    tf_old = tk.Frame(old_left, bg=GREY_BG); tf_old.pack(fill="both", expand=True, pady=8)
    old_tree = tree(tf_old, ["Bill No", "Date", "Client Name", "Phone", "Grand Total", "Paid", "Balance"],
                    [105, 82, 130, 105, 82, 62, 72], rows=24)
    old_tree.column("Client Name", anchor="w")
    old_tree.column("Grand Total", anchor="e")
    old_tree.column("Paid", anchor="e")
    old_tree.column("Balance", anchor="e")
    old_tree.tag_configure("due", foreground=RED)
    pending_lbl = tk.Label(old_left, text="", bg=GREY_BG, fg=RED, font=("Segoe UI", 12, "bold"))
    pending_lbl.pack(anchor="e")

    cust_head = tk.Label(cust_panel, text="Customers (0)", bg=GREY_BG, fg=NAVY,
                         font=("Segoe UI", 13, "bold"), anchor="w")
    cust_head.pack(fill="x", pady=(2, 4))
    cust_row = tk.Frame(cust_panel, bg=GREY_BG); cust_row.pack(fill="x")
    cust_search = tk.Entry(cust_row, font=("Segoe UI", 10))
    cust_search.pack(side="left", expand=True, fill="x", padx=(0, 3), ipady=3)
    cust_search_btn = tk.Button(cust_row, text="Search", bg=NAVY, fg="white",
                                font=("Segoe UI", 8, "bold"),
                                command=lambda: refresh_customers())
    cust_search_btn.pack(side="left", ipady=1, ipadx=8)
    # Customers panel: 2 columns (Customer Name / Address | Balance).
    # Treeview cannot show a small grey second line inside a cell, so
    # rows are drawn on a canvas: bold name, small grey address under
    # it, balance on the right. Single click still filters the bills.
    tf_cust = tk.Frame(cust_panel, bg=GREY_BG); tf_cust.pack(fill="both", expand=True, pady=8)
    cust_cols = tk.Frame(tf_cust, bg="#dbe4f0")
    cust_cols.pack(fill="x", padx=(0, 16))
    cust_cols.columnconfigure(0, weight=215, uniform="custcols")
    cust_cols.columnconfigure(1, weight=90, uniform="custcols")
    cust_col_lbls = []
    for _col, _txt in enumerate(["Customer Name / Address", "Balance"]):
        _lbl = tk.Label(cust_cols, text=_txt, bg="#dbe4f0", fg=NAVY,
                        font=("Segoe UI", 9, "bold"), pady=4)
        _lbl.grid(row=0, column=_col, sticky="ew")
        cust_col_lbls.append(_lbl)
    cust_body = tk.Frame(tf_cust, bg=GREY_BG)
    cust_body.pack(fill="both", expand=True)
    cust_canvas = tk.Canvas(cust_body, bg="white", highlightthickness=1,
                            highlightbackground="#c9d4e4", bd=0)
    cust_sb = ttk.Scrollbar(cust_body, orient="vertical",
                            command=cust_canvas.yview)
    cust_canvas.configure(yscrollcommand=cust_sb.set)
    cust_canvas.pack(side="left", fill="both", expand=True)
    cust_sb.pack(side="right", fill="y")
    tk.Label(cust_panel, bg=GREY_BG, fg="#666666", font=("Segoe UI", 8),
             text="Click a customer to see only his bills on the left. "
                  "Address shows same-name clients separately.",
             wraplength=300, justify="left", anchor="w").pack(fill="x", pady=(0, 4))
    old_filter = {"client_id": None}
    CUST_ROW_H = 36
    cust_state = {"rows": [], "selected": None, "draw_pending": False}
    _cust_fonts = {
        "name": tkfont.Font(family="Segoe UI", size=10, weight="bold"),
        "addr": tkfont.Font(family="Segoe UI", size=8),
        "bal": tkfont.Font(family="Segoe UI", size=10, weight="bold"),
    }

    def _cust_fit(text, font, max_w):
        text = str(text or "")
        if max_w <= 10 or font.measure(text) <= max_w:
            return text
        while text and font.measure(text + "…") > max_w:
            text = text[:-1]
        return text + "…" if text else "…"

    def cust_draw():
        cust_state["draw_pending"] = False
        rows = cust_state["rows"]
        w = cust_canvas.winfo_width()
        if w < 60:
            return
        dark = db.get("theme", "white") == "dark"
        bg = "#262c36" if dark else "white"
        cust_canvas.config(bg=bg,
                           highlightbackground="#3a4353" if dark else "#c9d4e4")
        for lbl in cust_col_lbls:
            lbl.config(bg="#0d47a1" if dark else "#dbe4f0",
                       fg="white" if dark else NAVY)
        cust_canvas.delete("all")
        bal_w = max(76, int(w * 90 / 305))
        name_w = w - bal_w - 16
        due_fg = "#ff8a80" if dark else RED
        plain_fg = "#e8ecf1" if dark else "#111111"
        addr_fg = "#a7b0bc" if dark else "#666666"
        line_fg = "#3a4353" if dark else "#e3e9f2"
        for i, r in enumerate(rows):
            y = i * CUST_ROW_H
            rem = float(r.get("remaining") or 0)
            selected = cust_state["selected"] == int(r["id"])
            if selected:
                cust_canvas.create_rectangle(
                    0, y, w, y + CUST_ROW_H, fill="#1976d2", outline="")
            name_fg = "white" if selected else (due_fg if rem > 0 else plain_fg)
            bal_fg = name_fg
            a_fg = "#dbeafe" if selected else addr_fg
            address = str(r.get("address") or "").strip()
            name_y = y + (13 if address else CUST_ROW_H // 2)
            cust_canvas.create_text(
                8, name_y, anchor="w", fill=name_fg, font=_cust_fonts["name"],
                text=_cust_fit(r.get("name"), _cust_fonts["name"], name_w))
            if address:
                cust_canvas.create_text(
                    8, y + 27, anchor="w", fill=a_fg, font=_cust_fonts["addr"],
                    text=_cust_fit(address, _cust_fonts["addr"], name_w))
            cust_canvas.create_text(
                w - 8, y + CUST_ROW_H // 2, anchor="e", fill=bal_fg,
                font=_cust_fonts["bal"], text=money(rem))
            cust_canvas.create_line(w - bal_w, y, w - bal_w, y + CUST_ROW_H,
                                    fill=line_fg)
            cust_canvas.create_line(0, y + CUST_ROW_H - 1, w,
                                    y + CUST_ROW_H - 1, fill=line_fg)
        cust_canvas.configure(
            scrollregion=(0, 0, w, max(len(rows) * CUST_ROW_H, 1)))

    def _cust_draw_later(_e=None):
        if not cust_state["draw_pending"]:
            cust_state["draw_pending"] = True
            cust_canvas.after_idle(cust_draw)

    def _cust_see(client_id):
        rows = cust_state["rows"]
        idx = next((i for i, r in enumerate(rows)
                    if int(r["id"]) == int(client_id)), None)
        if idx is None:
            return
        total = max(len(rows) * CUST_ROW_H, 1)
        top, bottom = cust_canvas.yview()
        row_top = idx * CUST_ROW_H / total
        row_bot = (idx + 1) * CUST_ROW_H / total
        if row_top < top:
            cust_canvas.yview_moveto(row_top)
        elif row_bot > bottom:
            cust_canvas.yview_moveto(
                max(0.0, row_bot - (bottom - top)))

    def refresh_customers():
        keep = cust_state["selected"]
        total = db.conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        cust_head.config(text=f"Customers ({total})")
        cust_state["rows"] = [dict(r) for r in
                              db.customer_panel(cust_search.get())]
        if keep is not None and not any(
                int(r["id"]) == int(keep) for r in cust_state["rows"]):
            cust_state["selected"] = None
            keep = None
        cust_draw()
        if keep is not None:
            _cust_see(keep)

    def cust_click(client_id=None):
        # SINGLE click (Samar): show this customer's bills on the left.
        if client_id is None:
            client_id = cust_state["selected"]
        if client_id is None or old_filter["client_id"] == int(client_id):
            return  # already filtered; also stops refresh loop
        row = next((r for r in cust_state["rows"]
                    if int(r["id"]) == int(client_id)), None)
        if row is None:
            return
        old_filter["client_id"] = int(client_id)
        o_search.delete(0, "end"); o_search.insert(0, row["name"])
        refresh_old()

    def _cust_pick(event):
        idx = int(cust_canvas.canvasy(event.y) // CUST_ROW_H)
        rows = cust_state["rows"]
        if 0 <= idx < len(rows):
            cust_canvas.focus_set()
            cust_state["selected"] = int(rows[idx]["id"])
            cust_draw()
            cust_click(cust_state["selected"])

    def _cust_key(event):
        rows = cust_state["rows"]
        if not rows:
            return
        idx = next((i for i, r in enumerate(rows)
                    if cust_state["selected"] is not None
                    and int(r["id"]) == int(cust_state["selected"])), -1)
        idx = min(len(rows) - 1, idx + 1) if event.keysym == "Down" \
            else max(0, idx - 1)
        cust_state["selected"] = int(rows[idx]["id"])
        cust_draw(); _cust_see(cust_state["selected"])
        cust_click(cust_state["selected"])

    cust_canvas.bind("<Button-1>", _cust_pick)
    cust_canvas.bind("<Double-1>", _cust_pick)
    cust_canvas.bind("<Down>", _cust_key)
    cust_canvas.bind("<Up>", _cust_key)
    cust_canvas.bind("<Configure>", _cust_draw_later)
    cust_canvas.bind("<MouseWheel>", lambda e: cust_canvas.yview_scroll(
        -1 if e.delta > 0 else 1, "units"))
    cust_canvas.bind("<Button-4>",
                     lambda _e: cust_canvas.yview_scroll(-1, "units"))
    cust_canvas.bind("<Button-5>",
                     lambda _e: cust_canvas.yview_scroll(1, "units"))
    cust_search.bind("<KeyRelease>", lambda _e: refresh_customers())
    cust_search.bind("<Return>", lambda _e: refresh_customers())

    def refresh_old():
        old_tree.delete(*old_tree.get_children())
        try:
            frm, to = parse_date_iso(o_from.get()), parse_date_iso(o_to.get())
        except ValueError:
            frm = to = ""
        if old_filter["client_id"]:
            rows = db.bills_for_client(old_filter["client_id"])
            bn = o_billno.get().strip().lower()
            if bn:
                rows = [r for r in rows if str(r["bill_no"]).lower().startswith(bn)
                        or str(r["bill_no"]).lower().split("-", 1)[-1].startswith(bn)]
        else:
            rows = db.search_bills(o_search.get(), o_billno.get())
        if frm or to:
            rows = [r for r in rows if (not frm or bill_date_iso(r["bill_date"]) >= frm)
                    and (not to or bill_date_iso(r["bill_date"]) <= to)]
        total_pending = latest_pending([dict(r) for r in rows])
        for r in rows:
            old_tree.insert("", "end", iid=str(r["id"]),
                            values=(r["bill_no"], r["bill_date"], r["client"], r["phone"],
                                    money(r["grand"]), money(r["paid"]),
                                    money(r["balance"]) if r["balance"] else "—"),
                            tags=("due",) if r["balance"] > 0 else ())
        pending_lbl.config(text=f"Total pending: {money(total_pending)} PKR")
        refresh_customers()

    def o_search_typed(_e=None):
        old_filter["client_id"] = None
        refresh_old()
    o_search.bind("<KeyRelease>", o_search_typed)
    o_search.bind("<Return>", o_search_typed)
    o_billno.bind("<KeyRelease>", lambda _e: refresh_old())
    o_billno.bind("<Return>", lambda _e: refresh_old())
    o_from.bind("<KeyRelease>", lambda _e: refresh_old())
    o_to.bind("<KeyRelease>", lambda _e: refresh_old())

    def selected_bill():
        sel = old_tree.selection()
        if not sel:
            messagebox.showwarning("Old Bills", "Select a bill first.")
            return None, []
        bill = dict(db.conn.execute("SELECT * FROM bills WHERE id=?", (sel[0],)).fetchone())
        items = [dict(r) for r in db.conn.execute(
            "SELECT name,qty,price,purchase,page FROM bill_items WHERE bill_id=? ORDER BY id", (sel[0],))]
        return bill, items

    def open_old():
        bill, items = selected_bill()
        if not bill:
            return
        clear_bill()
        bill_items.extend(items)
        for e, v in [(client_e, bill["client"]), (phone_e, bill["phone"]),
                     (billno_e, bill["bill_no"]), (billdate_e, bill["bill_date"])]:
            e.delete(0, "end"); e.insert(0, v)
        for label, v in [("Discount", bill["discount"]), ("Previous Balance", bill["previous"]),
                         ("Amount Paid", bill["paid"])]:
            sum_vars[label].delete(0, "end"); sum_vars[label].insert(0, money(v))
        state["page"] = max([i["page"] for i in items], default=1)
        page_lbl.config(text=f"Page {state['page']}")
        refresh_bill(); show("Bill")

    btns = tk.Frame(old_left, bg=GREY_BG); btns.pack(fill="x", pady=6)
    tk.Button(btns, text="Open Selected Bill", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=open_old).pack(side="left", padx=3, ipady=4, ipadx=12)
    def whatsapp_old():
        sel = old_tree.selection()
        if not sel:
            messagebox.showwarning("Old Bills", "Select a bill first. Hold Ctrl and click to select many bills.")
            return
        shop = {"shop_name": db.get("shop_name"), "shop_phone": db.get("shop_phone"),
                "shop_address": db.get("shop_address")}
        by_client = {}
        skipped = []
        for bid in sel:
            bill = dict(db.conn.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone())
            items = [dict(r) for r in db.conn.execute(
                "SELECT name,qty,price,purchase,page FROM bill_items WHERE bill_id=? ORDER BY id", (bid,))]
            digits = "".join(ch for ch in str(bill.get("phone", "")) if ch.isdigit())
            if digits.startswith("0"):
                digits = "92" + digits[1:]
            if len(digits) < 11:
                skipped.append(bill["bill_no"]); continue
            by_client.setdefault(digits, {"client": bill["client"], "bills": []})["bills"].append((bill, items))
        if not by_client:
            messagebox.showwarning("WhatsApp", "No selected bill has a proper client phone number.")
            return
        for digits, data in by_client.items():
            lines = []
            for bill, items in data["bills"]:
                lines.append(bill_text(shop, bill, items))
            webbrowser.open(f"https://wa.me/{digits}?text={urllib.parse.quote((chr(10)+chr(10)).join(lines))}")
        if skipped:
            messagebox.showwarning("WhatsApp", f"Skipped (no proper number): {', '.join(skipped)}")
    tk.Button(btns, text="WhatsApp Bill", bg="#1FA855", fg="white", font=("Segoe UI", 12, "bold"),
              command=whatsapp_old).pack(side="left", padx=3, ipady=4, ipadx=12)
    def client_balances():
        win = tk.Toplevel(root)
        win.title("Client Balances - Total Remaining Per Client")
        win.geometry("860x620+%d+%d" % (max(0, (root.winfo_screenwidth() - 860) // 2),
                                        max(0, (root.winfo_screenheight() - 620) // 2)))
        # Search + count on top: with 376 imported customers the list
        # is long, so Samar must see the total and find a client fast.
        top = tk.Frame(win); top.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(top, text="Search Client / Phone / Address / ID:",
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        e_search = tk.Entry(top, font=("Segoe UI", 12), width=28)
        e_search.pack(side="left", padx=4, ipady=3)
        count_lbl = tk.Label(top, text="", font=("Segoe UI", 11, "bold"), fg=NAVY)
        count_lbl.pack(side="right")
        cols = ["Client ID", "Client Name", "Phone", "Total Bills", "Total Remaining (PKR)"]
        tf = tk.Frame(win); tf.pack(fill="both", expand=True, padx=10, pady=6)
        t = ttk.Treeview(tf, columns=cols, show="headings", height=14)
        for c, w in zip(cols, [100, 250, 170, 100, 190]):  # room for scrollbar
            t.heading(c, text=c); t.column(c, width=w, anchor="center" if c != "Client Name" else "w")
        t.tag_configure("due", foreground=RED)
        sb = ttk.Scrollbar(tf, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        def fill_balances(_=None):
            total = db.conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
            rows = db.client_balances(e_search.get())
            t.delete(*t.get_children())
            for r in rows:
                rem = r["remaining"] or 0
                t.insert("", "end", iid=str(r["id"]), values=(db.client_code(r["id"]), r["name"], r["phone"] or "",
                                             r["n"], money(rem)), tags=("due",) if rem > 0 else ())
            count_lbl.config(text=f"Showing {len(rows)} of {total} clients")
        e_search.bind("<KeyRelease>", fill_balances)
        tk.Button(top, text="Search", bg=NAVY, fg="white",
                  font=("Segoe UI", 11, "bold"),
                  command=fill_balances).pack(side="left", padx=3, ipady=3, ipadx=10)
        fill_balances()
        edit_row = tk.Frame(win); edit_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(edit_row, text="Edit Client - Name:", font=("Segoe UI", 11, "bold")).pack(side="left")
        e_name = tk.Entry(edit_row, font=("Segoe UI", 12)); e_name.pack(side="left", expand=True, fill="x", padx=4, ipady=3)
        tk.Label(edit_row, text="Phone:", font=("Segoe UI", 11, "bold")).pack(side="left")
        e_phone = tk.Entry(edit_row, font=("Segoe UI", 12), width=16); e_phone.pack(side="left", padx=4, ipady=3)
        address_row = tk.Frame(win); address_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(address_row, text="Edit Client - Address:",
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        e_address = tk.Entry(address_row, font=("Segoe UI", 12))
        e_address.pack(side="left", expand=True, fill="x", padx=4, ipady=3)
        def fill_edit(_=None):
            sel = t.selection()
            if sel:
                vals = t.item(sel[0], "values")
                e_name.delete(0, "end"); e_name.insert(0, vals[1])
                e_phone.delete(0, "end"); e_phone.insert(0, vals[2])
                row = db.conn.execute(
                    "SELECT COALESCE(address,'') FROM clients WHERE id=?",
                    (int(sel[0]),)).fetchone()
                e_address.delete(0, "end")
                e_address.insert(0, row[0] if row else "")
        def save_edit():
            sel = t.selection()
            if not sel:
                messagebox.showwarning("Edit Client", "Select a client first.", parent=win); return
            try:
                db.update_client(int(sel[0]), e_name.get(), e_phone.get(),
                                 e_address.get())
            except ValueError as exc:
                messagebox.showwarning("Edit Client", str(exc), parent=win); return
            fill_balances()
            t.selection_set(sel[0]); t.see(sel[0]); fill_edit()
            refresh_old(); refresh_bill()
            messagebox.showinfo("Edit Client", "Client updated. All old bills now show the new name/number, and the address is saved.", parent=win)
        tk.Button(address_row, text="Save Client", bg=NAVY, fg="white", font=("Segoe UI", 11, "bold"),
                  command=save_edit).pack(side="left", padx=4, ipady=3, ipadx=10)
        t.bind("<<TreeviewSelect>>", fill_edit)
        tk.Label(win, text="All clients show here, imported customers also (0 bills, 0 balance). "
                           "Select to edit name/phone/address. Double-click to see only that client's bills.",
                 font=("Segoe UI", 10), wraplength=820, justify="center").pack(pady=(0, 10))
        compact_buttons(win)
        def pick(_e):
            sel = t.selection()
            if sel:
                vals = t.item(sel[0], "values")
                old_filter["client_id"] = int(sel[0])
                o_search.delete(0, "end"); o_search.insert(0, vals[1])
                refresh_old(); win.destroy()
        t.bind("<Double-1>", pick)
        e_search.focus_set()

    tk.Button(btns, text="Client Balances", font=("Segoe UI", 12, "bold"),
              command=client_balances).pack(side="left", padx=3, ipady=4, ipadx=12)
    tk.Button(btns, text="Reprint Bill", font=("Segoe UI", 12),
              command=lambda: (lambda bi: print_bill(bi[1], bi[0]) if bi[0] else None)(selected_bill())
              ).pack(side="left", padx=3, ipady=4, ipadx=12)

    # ---------------- Phone Orders page (Android companion) ----------------
    # Not PIN locked, like Bill / Old Bills: no purchase price or report here.
    # Client search on this page is the phone-order history per client.
    phone_page = pages["Phone Orders"]
    sync_state = {"text": "Sync server: starting..."}
    po_ticked = set()
    po_seen = set()
    po_view = {"name": "orders"}
    po_orders_now = []
    po_returns_now = []

    po_top = tk.Frame(phone_page, bg=GREY_BG); po_top.pack(fill="x")
    po_status_lbl = tk.Label(po_top, text=sync_state["text"], bg=GREY_BG, fg=NAVY,
                             font=("Segoe UI", 10, "bold"))
    po_status_lbl.pack(side="left", padx=3)
    tk.Button(po_top, text="Show QR Code", bg="#2e7d32", fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: show_qr_window()).pack(side="left", padx=4)
    tk.Button(po_top, text="Refresh", bg=NAVY, fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: refresh_phone()).pack(side="right", padx=3)
    tk.Label(phone_page, bg=GREY_BG, fg="#666666", font=("Segoe UI", 8),
             text="First time: if Windows Firewall asks, click Allow. "
                  "Phone and PC must be on same shop WiFi.").pack(anchor="w", padx=3)


    def show_qr_window():
        win = tk.Toplevel(root)
        win.title("Pair Phone - QR Code")
        win.resizable(False, False)
        win.transient(root)
        tk.Label(win, text="Phone camera se ye QR scan karo",
                 font=("Segoe UI", 14, "bold"), fg=NAVY).pack(pady=(12, 2))
        tk.Label(win, text="Scan karne se phone mein page khulega, "
                           "wahan Connect dabao.\nWiFi band ho to Wire "
                           "wala button chuno (USB tethering ON karke).",
                 font=("Segoe UI", 10), justify="center").pack(pady=2)
        canvas = tk.Canvas(win, bg="white", highlightthickness=0)
        canvas.pack(padx=16, pady=8)
        info = tk.Label(win, font=("Segoe UI", 10), fg="#555555")
        info.pack(pady=2)
        ip_row = tk.Frame(win); ip_row.pack(pady=2)
        ips = local_ips()
        chosen = {"ip": ips[0]}
        ip_btns = {}

        def draw():
            ip = chosen["ip"]
            for addr, btn in ip_btns.items():
                btn.config(bg="#2e7d32" if addr == ip else "white",
                           fg="white" if addr == ip else "black")
            code = db.pairing_code()
            shop = db.get("shop_name", "") or ""
            url = pairing_url(ip, code, shop, SYNC_PORT)
            matrix = qr_matrix(url)
            n = len(matrix); scale = max(6, 360 // n); quiet = 4
            px = (n + 2 * quiet) * scale
            canvas.config(width=px, height=px)
            canvas.delete("all")
            for y, row in enumerate(matrix):
                for x, dark in enumerate(row):
                    if dark:
                        x0 = (x + quiet) * scale; y0 = (y + quiet) * scale
                        canvas.create_rectangle(
                            x0, y0, x0 + scale, y0 + scale,
                            fill="black", outline="black")
            info.config(text=shop)
        for addr in ips:
            btn = tk.Button(ip_row, text=f"{_ip_kind(addr)} {addr}",
                            font=("Segoe UI", 8, "bold"),
                            command=lambda a=addr: (chosen.update(ip=a),
                                                    draw()))
            btn.pack(side="left", padx=3, ipadx=6, ipady=2)
            ip_btns[addr] = btn
        draw()
        btns = tk.Frame(win); btns.pack(pady=(4, 12))
        tk.Button(btns, text="New QR", bg=NAVY, fg="white",
                  font=("Segoe UI", 10, "bold"),
                  command=lambda: (db.regenerate_pairing_code(), draw())
                  ).pack(side="left", padx=6, ipadx=14, ipady=5)
        tk.Button(btns, text="Close", bg="white", fg="black",
                  font=("Segoe UI", 10, "bold"), command=win.destroy
                  ).pack(side="left", padx=6, ipadx=14, ipady=5)
        win.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - win.winfo_width()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - win.winfo_height()) // 2
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        win.grab_set()
        win.focus_set()

    po_filter = tk.Frame(phone_page, bg=GREY_BG); po_filter.pack(fill="x", pady=3)
    tk.Label(po_filter, text="Date:", bg=GREY_BG,
             font=("Segoe UI", 9, "bold")).pack(side="left", padx=3)
    po_date = tk.Entry(po_filter, font=("Segoe UI", 10), width=12)
    po_date.insert(0, date.today().strftime("%d-%m-%Y"))
    po_date.pack(side="left", ipady=2)
    tk.Button(po_filter, text="📅", font=("Segoe UI", 10), relief="flat", bg=GREY_BG,
              command=lambda: open_calendar(po_date)).pack(side="left", padx=2)
    tk.Label(po_filter, text="Mobile:", bg=GREY_BG,
             font=("Segoe UI", 9, "bold")).pack(side="left", padx=(10, 3))
    po_mobile = ttk.Combobox(po_filter, values=["All Mobiles"], width=13,
                             state="readonly", font=("Segoe UI", 10))
    po_mobile.set("All Mobiles"); po_mobile.pack(side="left")
    tk.Label(po_filter, text="Search Client:", bg=GREY_BG,
             font=("Segoe UI", 9, "bold")).pack(side="left", padx=(10, 3))
    po_search = tk.Entry(po_filter, font=("Segoe UI", 10), width=24)
    po_search.pack(side="left", expand=True, fill="x", ipady=2, padx=(0, 3))
    tk.Button(po_filter, text="Search", bg=NAVY, fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: refresh_phone()).pack(side="left", padx=3)
    po_orders_btn = tk.Button(po_filter, text="Orders", bg=NAVY, fg="white",
                              font=("Segoe UI", 8, "bold"),
                              command=lambda: po_show_view("orders"))
    po_orders_btn.pack(side="left", padx=3)
    po_returns_btn = tk.Button(po_filter, text="Returns", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
                               command=lambda: po_show_view("returns"))
    po_returns_btn.pack(side="left", padx=3)

    po_body = tk.Frame(phone_page, bg=GREY_BG)
    po_body.pack(fill="both", expand=True, pady=3)
    # Right panel packed first so its width is guaranteed; the orders
    # table then takes whatever space is left.
    po_right = tk.Frame(po_body, bg=GREY_BG, width=310)
    po_right.pack(side="right", fill="y", padx=(8, 0))
    po_right.pack_propagate(False)
    po_left = tk.Frame(po_body, bg=GREY_BG)
    po_left.pack(side="left", fill="both", expand=True)

    po_orders_frame = tk.Frame(po_left, bg=GREY_BG)
    po_orders_frame.pack(fill="both", expand=True)
    tf_po = tk.Frame(po_orders_frame, bg=GREY_BG)
    tf_po.pack(fill="both", expand=True)
    po_tree = tree(tf_po, ["Tick", "Order No", "Mobile", "Client", "Items", "Total", "Status"],
                   [38, 112, 52, 122, 185, 72, 98], rows=10)
    po_detail = tk.Label(po_orders_frame, text="Select an order to see its items. "
                          "Click the tick box to select or remove an order.",
                         bg=GREY_BG, font=("Segoe UI", 9), anchor="w",
                         justify="left", wraplength=760)
    po_detail.pack(fill="x", pady=3)
    po_btns = tk.Frame(po_orders_frame, bg=GREY_BG); po_btns.pack(fill="x")
    tk.Button(po_btns, text="Make All Bills and Print", bg=NAVY, fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: po_make_bills(print_them=True)).pack(side="left", padx=3)
    tk.Button(po_btns, text="Make Bills Only (No Print)", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
              command=lambda: po_make_bills(print_them=False)).pack(side="left", padx=3)
    tk.Button(po_btns, text="Reprint Selected Bills", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
              command=lambda: po_reprint()).pack(side="left", padx=3)

    po_returns_frame = tk.Frame(po_left, bg=GREY_BG)
    tf_pr = tk.Frame(po_returns_frame, bg=GREY_BG)
    tf_pr.pack(fill="both", expand=True)
    pr_tree = tree(tf_pr, ["Return No", "Mobile", "Client", "Items", "Total", "Reason", "Status"],
                   [118, 52, 118, 175, 72, 105, 92], rows=10)
    pr_detail = tk.Label(po_returns_frame, text="Select a return to see its items.",
                         bg=GREY_BG, font=("Segoe UI", 9), anchor="w",
                         justify="left", wraplength=760)
    pr_detail.pack(fill="x", pady=3)
    pr_btns = tk.Frame(po_returns_frame, bg=GREY_BG); pr_btns.pack(fill="x")
    po_cash_var = tk.BooleanVar(value=False)
    tk.Checkbutton(pr_btns, text="Cash Refund", variable=po_cash_var, bg=GREY_BG,
                   font=("Segoe UI", 9, "bold")).pack(side="left", padx=3)
    tk.Button(pr_btns, text="Approve Return", bg=NAVY, fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: po_approve_return()).pack(side="left", padx=3)
    tk.Button(pr_btns, text="Reject Return", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
              command=lambda: po_reject_return()).pack(side="left", padx=3)

    tk.Label(po_right, text="Mobiles (max 10 active)", bg=GREY_BG, fg=NAVY,
             font=("Segoe UI", 11, "bold")).pack(anchor="w")
    tk.Label(po_right, text="Disable? = not synced for 30+ days. "
                            "Disabling frees a slot; history stays.",
             bg=GREY_BG, fg="#666666", font=("Segoe UI", 8),
             wraplength=280, justify="left").pack(anchor="w")
    tf_pm = tk.Frame(po_right, bg=GREY_BG); tf_pm.pack(fill="both", expand=True)
    # Built by hand (not tree()): the narrow side panel needs exact column
    # widths so Last Sync / Status are never cut off.
    pm_tree = ttk.Treeview(tf_pm, columns=["Code", "Name", "Last Sync", "Status"],
                           show="headings", height=10)
    for _c, _w in zip(["Code", "Name", "Last Sync", "Status"], [42, 96, 82, 62]):
        pm_tree.heading(_c, text=_c)
        pm_tree.column(_c, width=_w, minwidth=30, stretch=False,
                       anchor="w" if _c == "Name" else "center")
    _pm_sb = ttk.Scrollbar(tf_pm, orient="vertical", command=pm_tree.yview)
    pm_tree.configure(yscrollcommand=_pm_sb.set)
    pm_tree.pack(side="left", fill="both", expand=True)
    _pm_sb.pack(side="right", fill="y")
    tk.Button(po_right, text="Approve Mobile", bg=NAVY, fg="white",
              font=("Segoe UI", 8, "bold"),
              command=lambda: po_approve_mobile()).pack(fill="x", pady=(4, 2))
    po_restore_row = tk.Frame(po_right, bg=GREY_BG)
    po_restore_row.pack(fill="x", pady=2)
    tk.Label(po_restore_row, text="Old Code:", bg=GREY_BG,
             font=("Segoe UI", 9, "bold")).pack(side="left")
    po_restore_code = ttk.Combobox(po_restore_row, values=[], width=8,
                                   state="readonly", font=("Segoe UI", 10))
    po_restore_code.pack(side="left", padx=4)
    tk.Button(po_restore_row, text="Restore Old Code", bg="white", fg="black",
              font=("Segoe UI", 8, "bold"),
              command=lambda: po_approve_mobile(restore=True)).pack(
                  side="left", expand=True, fill="x")
    tk.Button(po_right, text="Reject Selected Mobile", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
              command=lambda: po_reject_mobile()).pack(fill="x", pady=2)
    tk.Button(po_right, text="Disable Selected Mobile", bg="white", fg="black", font=("Segoe UI", 8, "bold"),
              command=lambda: po_disable_mobile()).pack(fill="x", pady=2)

    def po_show_view(name):
        po_view["name"] = name
        po_orders_frame.pack_forget(); po_returns_frame.pack_forget()
        (po_orders_frame if name == "orders" else po_returns_frame).pack(
            fill="both", expand=True)
        dark = db.get("theme", "white") == "dark"
        off_bg, off_fg = ("#262c36", "#e8ecf1") if dark else (GREY_BG, "black")
        po_orders_btn.config(bg=NAVY if name == "orders" else off_bg,
                             fg="white" if name == "orders" else off_fg)
        po_returns_btn.config(bg=NAVY if name == "returns" else off_bg,
                              fg="white" if name == "returns" else off_fg)

    def po_items_summary(order):
        parts = [f"{i['name']} x{money(i['qty'])}" for i in order["items"]]
        text = ", ".join(parts)
        return f"{len(parts)}: {text[:60]}" if len(text) > 60 else f"{len(parts)}: {text}"

    def po_status_text(order):
        if order["status"] == "synced" and (order["reject_reason"] or "").startswith("Stock Short"):
            return "Stock Short"
        return {"synced": "Synced", "bill_made": "Bill Made", "printed": "Printed",
                "return_pending": "Pending", "return_approved": "Approved",
                "return_rejected": "Rejected"}.get(order["status"], order["status"])

    def refresh_phone():
        po_status_lbl.config(text=sync_state["text"])
        devices = db.phone_devices()
        current = po_mobile.get()
        po_mobile.config(values=["All Mobiles"] +
                         [d["code"] for d in devices if d["code"]])
        po_mobile.set(current if current in po_mobile["values"] else "All Mobiles")
        try:
            day = parse_date_iso(po_date.get())
        except ValueError:
            day = ""
        code = None if po_mobile.get() == "All Mobiles" else po_mobile.get()
        search = po_search.get()
        po_orders_now[:] = db.phone_orders("order", day or None, code, search)
        po_returns_now[:] = db.phone_orders("return", day or None, code, search)
        po_tree.delete(*po_tree.get_children())
        for o in po_orders_now:
            if o["id"] not in po_seen:
                po_seen.add(o["id"])
                if o["status"] == "synced":
                    po_ticked.add(o["id"])
            if o["status"] != "synced":
                po_ticked.discard(o["id"])
            po_tree.insert("", "end", iid=str(o["id"]), values=(
                "☑" if o["id"] in po_ticked else "☐", o["order_no"],
                o["device_code"], o["client_name"], po_items_summary(o),
                money(o["total"]), po_status_text(o)))
        pr_tree.delete(*pr_tree.get_children())
        for o in po_returns_now:
            pr_tree.insert("", "end", iid=str(o["id"]), values=(
                o["order_no"], o["device_code"], o["client_name"],
                po_items_summary(o), money(o["total"]),
                o["reason"] or o["reject_reason"] or "", po_status_text(o)))
        pm_tree.delete(*pm_tree.get_children())
        for d in devices:
            stamp = (d["created_at"] if d["status"] == "pending"
                     else d["last_sync"]) or ""
            short = (f"{stamp[8:10]}-{stamp[5:7]} {stamp[11:16]}"
                     if len(stamp) >= 16 else stamp)
            status_text = {"pending": "Pending", "active": "Active"}.get(
                d["status"], "Disabled")
            if d["status"] == "active" and device_is_stale(d["last_sync"]):
                status_text = "Disable?"
            pm_tree.insert("", "end", iid=str(d["id"]), values=(
                d["code"] or "—", d["name"] or "", short, status_text))
        # Restore choices: old codes whose phone is disabled (not active).
        restore_values = [d["code"] for d in devices
                          if d["code"] and d["status"] == "disabled"]
        current_restore = po_restore_code.get()
        po_restore_code.config(values=restore_values)
        po_restore_code.set(current_restore if current_restore in restore_values
                            else (restore_values[0] if restore_values else ""))

    def po_detail_text(order):
        lines = [f"{i['name']} x {money(i['qty'])} {i['unit'] or 'Pcs'} @ "
                 f"{money(i['price'])} = {money(num(i['qty']) * num(i['price']))}"
                 for i in order["items"]]
        extra = order["reject_reason"] or order["reason"] or ""
        if order["original_bill_no"]:
            extra = (extra + "  " if extra else "") + f"Original Bill: {order['original_bill_no']}"
        return " | ".join(lines) + (f"   [{extra}]" if extra else "")

    def po_click(event):
        row = po_tree.identify_row(event.y)
        if not row:
            return
        order = next((o for o in po_orders_now if str(o["id"]) == row), None)
        if order:
            po_detail.config(text=po_detail_text(order))
        if po_tree.identify_column(event.x) == "#1" and order \
                and order["status"] == "synced":
            oid = int(row)
            po_ticked.discard(oid) if oid in po_ticked else po_ticked.add(oid)
            vals = list(po_tree.item(row, "values"))
            vals[0] = "☑" if oid in po_ticked else "☐"
            po_tree.item(row, values=vals)
    po_tree.bind("<ButtonRelease-1>", po_click)

    def pr_click(_event=None):
        sel = pr_tree.selection()
        if sel:
            order = next((o for o in po_returns_now if str(o["id"]) == sel[0]), None)
            if order:
                pr_detail.config(text=po_detail_text(order))
    pr_tree.bind("<<TreeviewSelect>>", pr_click)
    po_date.bind("<KeyRelease>", lambda _e: refresh_phone())
    po_search.bind("<KeyRelease>", lambda _e: refresh_phone())
    po_mobile.bind("<<ComboboxSelected>>", lambda _e: refresh_phone())

    def po_dispatch_print(bill_id):
        """Make the A5 PDF and send it to the printer (fallback: open it).
        Returns True only when dispatched/opened, so 'printed' stays true."""
        bill, items = db.bill_with_items(bill_id)
        if not bill:
            return False
        shop = {"shop_name": db.get("shop_name"), "shop_phone": db.get("shop_phone"),
                "shop_address": db.get("shop_address")}
        path = bill_pdf_path(bill)
        try:
            make_pdf(path, shop, bill, items)
            if sys.platform.startswith("win"):
                try:
                    os.startfile(path, "print")  # noqa
                except Exception:
                    os.startfile(path)  # noqa
            elif sys.platform == "darwin":
                os.system(f'open "{path}"')
            else:
                os.system(f'xdg-open "{path}" >/dev/null 2>&1 &')
            return True
        except Exception:
            return False

    def po_sync_bill_no():
        if not bill_items:
            billno_e.delete(0, "end"); billno_e.insert(0, db.next_bill_no())

    def po_make_bills(print_them):
        ids = [o["id"] for o in po_orders_now
               if o["id"] in po_ticked and o["status"] == "synced"]
        if not ids:
            messagebox.showwarning("Phone Orders", "Tick at least one synced order first.")
            return
        result = db.make_bills_from_phone_orders(ids)
        printed = 0
        if print_them:
            done = [m["order_id"] for m in result["made"]
                    if po_dispatch_print(m["bill_id"])]
            printed = len(db.mark_phone_orders_printed(done))
        po_sync_bill_no(); refresh_phone()
        lines = [f"Bills made: {len(result['made'])}"]
        if print_them:
            lines.append(f"Printed: {printed}")
        if result["flagged"]:
            lines.append(f"Stock Short (not billed): {len(result['flagged'])}")
            lines += [f"{f['order_no']}: {f['reason']}" for f in result["flagged"]]
        messagebox.showinfo("Phone Orders", "\n".join(lines))

    def po_reprint():
        sel = [int(s) for s in po_tree.selection()]
        ids = [o["id"] for o in po_orders_now if o["id"] in sel
               and o["status"] in ("bill_made", "printed") and o["bill_id"]]
        if not ids:
            messagebox.showwarning("Phone Orders",
                                   "Select a Bill Made / Printed order first.")
            return
        done = []
        for o in po_orders_now:
            if o["id"] in ids and po_dispatch_print(o["bill_id"]):
                done.append(o["id"])
        db.mark_phone_orders_printed(done)
        refresh_phone()
        messagebox.showinfo("Phone Orders", f"Reprinted: {len(done)} bill(s).")

    def po_selected_return():
        sel = pr_tree.selection()
        if not sel:
            messagebox.showwarning("Phone Orders", "Select a return first.")
            return None
        return int(sel[0])

    def po_approve_return():
        oid = po_selected_return()
        if oid is None:
            return
        try:
            result = db.approve_phone_return(oid, cash_refund=po_cash_var.get())
        except ValueError as exc:
            messagebox.showwarning("Phone Orders", str(exc)); return
        printed = po_dispatch_print(result["bill_id"])
        po_sync_bill_no(); refresh_phone()
        messagebox.showinfo("Phone Orders",
                            f"Return approved. Credit bill {result['bill_no']} made"
                            + (" and sent to print." if printed else " (print failed)."))

    def po_reject_return():
        oid = po_selected_return()
        if oid is None:
            return
        reason = simpledialog.askstring("Reject Return", "Reason for rejecting:",
                                        parent=root)
        if reason is None:
            return
        try:
            db.reject_phone_return(oid, reason)
        except ValueError as exc:
            messagebox.showwarning("Phone Orders", str(exc)); return
        refresh_phone()

    def po_approve_mobile(restore=False):
        sel = pm_tree.selection()
        if not sel:
            messagebox.showwarning("Phone Orders",
                                   "Select a pending mobile first.")
            return
        restore_code = po_restore_code.get() if restore else None
        if restore and not restore_code:
            messagebox.showwarning(
                "Phone Orders",
                "No disabled old code to restore. Disable the old mobile "
                "first, or use Approve Mobile.")
            return
        try:
            code = db.approve_phone_device(int(sel[0]),
                                           restore_code=restore_code)
        except ValueError as exc:
            messagebox.showwarning("Phone Orders", str(exc)); return
        refresh_phone()
        messagebox.showinfo("Phone Orders",
                            f"Mobile approved. Its code is {code}. "
                            "It will connect on its next sync.")

    def po_reject_mobile():
        sel = pm_tree.selection()
        if not sel:
            messagebox.showwarning("Phone Orders",
                                   "Select a pending mobile first.")
            return
        if messagebox.askyesno("Phone Orders",
                               "Reject this mobile? It will stay blocked."):
            try:
                db.reject_phone_device(int(sel[0]))
            except ValueError as exc:
                messagebox.showwarning("Phone Orders", str(exc)); return
            refresh_phone()

    def po_disable_mobile():
        sel = pm_tree.selection()
        if not sel:
            messagebox.showwarning("Phone Orders", "Select a mobile first.")
            return
        if messagebox.askyesno("Phone Orders",
                               "Disable this mobile? It will not be able to sync."):
            db.disable_phone_device(int(sel[0]))
            refresh_phone()

    # ---------------- Report page ----------------
    report_page = pages["Report"]
    report_lock = make_lock_panel(report_page, "Report Is Locked")
    report_content = tk.Frame(report_page, bg=GREY_BG)
    row = tk.Frame(report_content, bg=GREY_BG); row.pack(fill="x")
    f, r_from = date_field(row, "From Date", value=date.today().replace(day=1).strftime("%d-%m-%Y")); f.pack(side="left", padx=3)
    f, r_to = date_field(row, "To Date", value=date.today().strftime("%d-%m-%Y")); f.pack(side="left", padx=3)
    cards = tk.Frame(report_content, bg=GREY_BG); cards.pack(fill="x", pady=6)
    card_vars = {}
    for i, label in enumerate(["Total Sale", "Total Profit", "Total Expenses", "Net Profit", "Cash Received", "Balance Pending", "Total Bills", "Items Sold"]):
        f = tk.Frame(cards, bg="white", bd=1, relief="solid")
        f.grid(row=0, column=i, sticky="nsew", padx=3, pady=3)
        tk.Label(f, text=label, bg="white", fg="#666666", font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=8, pady=(6, 0))
        v = tk.StringVar(value="0")
        tk.Label(f, textvariable=v, bg="white", fg=NAVY, font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=8, pady=(0, 4))
        card_vars[label] = v
    for c in range(8):
        cards.columnconfigure(c, weight=1)
    tf_report = tk.Frame(report_content, bg=GREY_BG); tf_report.pack(fill="both", expand=True, pady=6)
    report_tree = tree(tf_report, ["Item Name", "Qty Sold", "Sale Amount", "Profit"], [420, 160, 200, 180], rows=8 if root.winfo_screenheight() < 1100 else 10)
    erow = tk.Frame(report_content, bg=GREY_BG); erow.pack(fill="x")
    def small_field(parent, label):
        fr = tk.Frame(parent, bg=GREY_BG)
        tk.Label(fr, text=label, bg=GREY_BG, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        e = tk.Entry(fr, font=("Segoe UI", 11)); e.pack(fill="x", ipady=2)
        return fr, e
    f, exp_name = small_field(erow, "Expense Name (write your own)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, exp_amt = small_field(erow, "Amount (PKR)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, exp_date = date_field(erow, "Date", value=date.today().strftime("%d-%m-%Y")); f.pack(side="left", padx=3)
    exp_msg = tk.Label(report_content, text="", bg=GREY_BG, fg=RED, font=("Segoe UI", 10, "bold"))
    exp_msg.pack(anchor="w")
    tf_exp = tk.Frame(report_content, bg=GREY_BG); tf_exp.pack(fill="both", expand=True, pady=4)
    exp_tree = tree(tf_exp, ["Date", "Expense Name", "Amount (PKR)"], [180, 520, 220], rows=10 if root.winfo_screenheight() < 1100 else 14)
    def expense_names():
        return [r[0] for r in db.conn.execute("SELECT DISTINCT name FROM expenses ORDER BY name")]
    def add_expense():
        name, amt = exp_name.get().strip(), num(exp_amt.get())
        try:
            dt = parse_date_iso(exp_date.get(), True)
        except ValueError as ex:
            exp_msg.config(text=str(ex)); return
        if not name or amt <= 0:
            exp_msg.config(text="Write expense name and amount first."); return
        db.conn.execute("INSERT INTO expenses(exp_date,name,amount) VALUES(?,?,?)", (dt, name, amt))
        db.conn.commit(); exp_msg.config(text="")
        exp_name.delete(0, "end"); exp_amt.delete(0, "end"); refresh_report()
    def delete_expense():
        sel = exp_tree.selection()
        if sel:
            db.conn.execute("DELETE FROM expenses WHERE id=?", (sel[0],)); db.conn.commit(); refresh_report()
    tk.Button(erow, text="Add Expense", bg=NAVY, fg="white", font=("Segoe UI", 11, "bold"),
              command=add_expense).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=12)
    attach_suggestions(exp_name, expense_names, lambda: None,
                       after_pick=lambda: exp_amt.focus_set())
    tk.Button(erow, text="Delete Selected", font=("Segoe UI", 11),
              command=delete_expense).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=10)

    def bill_date_iso(s):
        for fmt in ("%d %b %Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(s.strip(), fmt).date().isoformat()
            except ValueError:
                continue
        return s

    def refresh_report():
        if pin_locked():
            report_content.pack_forget()
            report_lock.pack(fill="both", expand=True, padx=40, pady=30)
            report_lock._show_main()
            report_lock._pin_entry.focus_set()
            return
        report_lock.pack_forget()
        report_content.pack(fill="both", expand=True)
        try:
            frm, to = parse_date_iso(r_from.get(), True), parse_date_iso(r_to.get(), True)
        except ValueError:
            frm, to = date.today().replace(day=1).isoformat(), date.today().isoformat()
        bills = [dict(r) for r in db.conn.execute("SELECT * FROM bills")
                 if frm <= bill_date_iso(r["bill_date"]) <= to]
        ids = [b["id"] for b in bills]
        items = []
        if ids:
            marks = ",".join("?" * len(ids))
            items = [dict(r) for r in db.conn.execute(
                f"SELECT * FROM bill_items WHERE bill_id IN ({marks})", ids)]
        profit = report_profit(items)
        card_vars["Total Sale"].set(f"{money(sum(b['grand'] - b['previous'] + b['discount'] for b in bills))} PKR")
        card_vars["Total Profit"].set(f"{money(profit)} PKR")
        card_vars["Cash Received"].set(f"{money(sum(b['paid'] for b in bills))} PKR")
        card_vars["Balance Pending"].set(f"{money(latest_pending(bills))} PKR")
        card_vars["Total Bills"].set(str(len(bills)))
        card_vars["Items Sold"].set(money(sum(i["qty"] for i in items)))
        report_tree.delete(*report_tree.get_children())
        agg = {}
        for i in items:
            a = agg.setdefault(i["name"], [0, 0, 0])
            a[0] += i["qty"]; a[1] += i["qty"] * i["price"]; a[2] += (i["price"] - i["purchase"]) * i["qty"]
        for name, a in sorted(agg.items(), key=lambda kv: -kv[1][0])[:15]:
            report_tree.insert("", "end", values=(name, money(a[0]), money(a[1]), money(a[2])))
        exps = [dict(r) for r in db.conn.execute("SELECT * FROM expenses ORDER BY exp_date DESC, id DESC")
                if frm <= bill_date_iso(r["exp_date"]) <= to]
        total_exp = sum(e["amount"] for e in exps)
        card_vars["Total Expenses"].set(f"{money(total_exp)} PKR")
        card_vars["Net Profit"].set(f"{money(profit - total_exp)} PKR")
        exp_tree.delete(*exp_tree.get_children())
        for e in exps:
            exp_tree.insert("", "end", iid=str(e["id"]),
                            values=(e["exp_date"], e["name"], money(e["amount"])))

    tk.Button(row, text="Show Report", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=refresh_report).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=14)
    def print_report():
        refresh_report()
        try:
            frm, to = parse_date_iso(r_from.get(), True), parse_date_iso(r_to.get(), True)
        except ValueError:
            frm, to = date.today().replace(day=1).isoformat(), date.today().isoformat()
        body = [(f"Report: {frm}  to  {to}", 12, True), ("", 10, False)]
        for label in ["Total Sale", "Total Profit", "Total Expenses", "Net Profit",
                      "Cash Received", "Balance Pending", "Total Bills", "Items Sold"]:
            body.append((f"{label}:  {card_vars[label].get()}", 12, label in ("Net Profit", "Total Sale")))
        body += [("", 10, False), ("Expenses", 13, True)]
        for iid in exp_tree.get_children():
            d, n, a = exp_tree.item(iid, "values")
            body.append((f"{d}   {n}   {a} PKR", 11, False))
        body += [("", 10, False), ("Top Selling Items", 13, True)]
        for iid in report_tree.get_children():
            n, q, sa, pr = report_tree.item(iid, "values")
            body.append((f"{n}   Qty {q}   Sale {sa} PKR   Profit {pr} PKR", 11, False))
        body += [("", 10, False), ("Software by Samar Sunny - 03052503676", 9, True)]
        path = os.path.join(APP_DIR, f"Report-{frm}-to-{to}.pdf")
        make_report_pdf(path, [db.get("shop_name", "My Shop")], body)
        txt_path = os.path.join(APP_DIR, f"Report-{frm}-to-{to}.txt")
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(db.get("shop_name", "My Shop") + "\n")
            fh.write("\n".join(t for t, _sz, _b in body) + "\n")
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception:
            pass
        messagebox.showinfo("Report PDF", f"Report saved as {os.path.basename(path)} and {os.path.basename(txt_path)}, PDF opened. Print it from there (A4).")
    tk.Button(row, text="Print Report (PDF)", bg="#2e7d32", fg="white", font=("Segoe UI", 12, "bold"),
              command=print_report).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=14)

    # ---------------- Settings page ----------------
    set_page = pages["Settings"]
    settings_lock = make_lock_panel(set_page, "Settings Are Locked")
    settings_content = tk.Frame(set_page, bg=GREY_BG)
    shop_holder = tk.Frame(settings_content, bg=GREY_BG); shop_holder.pack(fill="x", padx=6)
    cols = tk.Frame(settings_content, bg=GREY_BG); cols.pack(fill="both", expand=True, padx=6, pady=(10, 0))
    left = tk.Frame(cols, bg="white", bd=1, relief="solid"); left.pack(side="left", fill="both", expand=True, ipadx=14, ipady=10)
    tk.Label(left, text="General Settings", bg="white", fg="#111111",
             font=("Segoe UI", 15, "bold")).pack(anchor="w", pady=(4, 8))
    right_col = tk.Frame(cols, bg=GREY_BG)
    right_col.pack(side="left", fill="both", expand=True, padx=(30, 0))
    pin_box = tk.Frame(right_col, bg="white", bd=1, relief="solid"); pin_box.pack(fill="x", ipadx=14, ipady=10)
    right = tk.Frame(settings_content, bg="white", bd=1, relief="solid")
    right.pack(fill="x", padx=6, pady=(8, 4), ipady=4)
    tk.Label(right, text="Software by  Samar Sunny   ·   To purchase this software, contact:  "
                         "samar.sunny34@gmail.com   ·   03052503676   ·   Billing App for Shops",
             bg="white", fg=NAVY, font=("Segoe UI", 10, "bold")).pack()

    set_entries = {}
    shop_row = tk.Frame(shop_holder, bg=GREY_BG); shop_row.pack(fill="x")
    for label, key in [("Shop Name", "shop_name"), ("Shop Phone", "shop_phone"), ("Shop Address", "shop_address")]:
        f = tk.Frame(shop_row, bg=GREY_BG); f.pack(side="left", expand=True, fill="x", padx=3)
        tk.Label(f, text=label, bg=GREY_BG, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        e = tk.Entry(f, font=("Segoe UI", 10)); e.pack(fill="x", ipady=2)
        set_entries[key] = e
    toggles = {}
    for label, desc, key in [
        ("Show Purchase Price on Product Page", "OFF hides the whole purchase price column on Saved Items page", "show_purchase"),
        ("Reduce Stock on Save Bill", "Stock quantity decreases automatically when bill is saved", "reduce_stock"),
        ("Send WhatsApp ON/OFF (Save + WhatsApp Button)", "ON: Save + WhatsApp saves the bill and sends it on WhatsApp. OFF: the same button only saves the bill", "save_whatsapp_btn"),
    ]:
        v = tk.BooleanVar()
        tk.Checkbutton(left, text=label, variable=v, bg="white",
                       font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(4, 0))
        tk.Label(left, text=desc, bg="white", fg="#666666", font=("Segoe UI", 9)).pack(anchor="w", padx=24)
        toggles[key] = v
    tk.Label(left, text="Low Stock Alert When Qty Is Or Less", bg="white",
             font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(8, 1))
    low_e = tk.Entry(left, font=("Segoe UI", 11), width=16); low_e.pack(anchor="w", ipady=3)
    theme_row = tk.Frame(left, bg="white"); theme_row.pack(anchor="w", pady=(6, 0))
    tk.Label(theme_row, text="Theme:", bg="white", font=("Segoe UI", 10, "bold")).pack(side="left")
    theme_e = ttk.Combobox(theme_row, values=["White Theme", "Dark Theme"], state="readonly",
                           font=("Segoe UI", 10), width=16)
    theme_e.pack(side="left", padx=4, ipady=2)
    tk.Label(theme_row, text="On Pressing Enter:", bg="white",
             font=("Segoe UI", 10, "bold")).pack(side="left", padx=(14, 0))
    enter_e = ttk.Combobox(theme_row, values=["Save + WhatsApp", "Save + Print", "Off (Do Nothing)"],
                           state="readonly", font=("Segoe UI", 10), width=18)
    enter_e.pack(side="left", padx=4, ipady=2)

    def refresh_settings():
        if pin_locked():
            settings_content.pack_forget()
            settings_lock.pack(fill="both", expand=True, padx=40, pady=30)
            settings_lock._show_main()
            settings_lock._pin_entry.focus_set()
            return
        settings_lock.pack_forget()
        settings_content.pack(fill="both", expand=True)
        refresh_pin_section()
        for key, e in set_entries.items():
            e.delete(0, "end"); e.insert(0, db.get(key))
        for key, v in toggles.items():
            v.set(db.get(key, "1" if key in ("save_whatsapp_btn", "save_print_btn") else "0") == "1")
        low_e.delete(0, "end"); low_e.insert(0, db.get("low_stock", "20"))
        theme_e.set("Dark Theme" if db.get("theme", "white") == "dark" else "White Theme")
        enter_e.set({"whatsapp": "Save + WhatsApp", "print": "Save + Print"}.get(
            db.get("enter_action", "whatsapp"), "Off (Do Nothing)"))

    def save_settings():
        for key, e in set_entries.items():
            db.set(key, e.get().strip())
        for key, v in toggles.items():
            db.set(key, "1" if v.get() else "0")
        db.set("low_stock", str(int(num(low_e.get(), 20))))
        db.set("theme", "dark" if theme_e.get() == "Dark Theme" else "white")
        db.set("enter_action", {"Save + WhatsApp": "whatsapp", "Save + Print": "print"}.get(
            enter_e.get(), "off"))
        apply_theme()
        refresh_header(); refresh_items(); refresh_bill()
        messagebox.showinfo("Settings", "Settings saved.")

    def load_sample():
        for name, stock, purchase, sale in SAMPLE_ITEMS:
            db.conn.execute("INSERT OR IGNORE INTO items(name,stock,purchase,sale) VALUES(?,?,?,?)",
                            (name, stock, purchase, sale))
        db.conn.commit(); refresh_items(); refresh_bill()
        messagebox.showinfo("Sample Items", "Sample items loaded. Delete them anytime from Saved Items.")

    btns = tk.Frame(left, bg="white"); btns.pack(anchor="w", pady=10)
    tk.Button(btns, text="Save Settings", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=save_settings).pack(side="left", padx=3, ipady=4, ipadx=14)
    tk.Button(btns, text="Backup Data", bg=GREEN, fg="white", font=("Segoe UI", 12, "bold"),
              command=backup).pack(side="left", padx=3, ipady=4, ipadx=14)
    tk.Button(btns, text="Load Sample Items", font=("Segoe UI", 12),
              command=load_sample).pack(side="left", padx=3, ipady=4, ipadx=10)

    def restore_backup_ui():
        backup_dir = os.path.join(APP_DIR, "Backup")
        path = filedialog.askopenfilename(
            title="Choose backup file to restore",
            initialdir=backup_dir if os.path.isdir(backup_dir) else APP_DIR,
            filetypes=[("Billing backup", "*.db"), ("All files", "*.*")])
        if not path:
            return
        if not is_valid_backup(path):
            messagebox.showwarning(
                "Restore Backup",
                "That file is not a Billing App backup. Nothing was changed.")
            return
        if not messagebox.askyesno(
                "Restore Backup",
                f"Restore this backup?\n\n{path}\n\n"
                "Current data will be replaced. A safety copy of the "
                "current data is saved in the Backup folder first.\n\n"
                "The app will close. Open it again after restoring."):
            return
        try:
            db.conn.commit(); db.conn.close()
            safety = restore_backup(path, DB_PATH, APP_DIR)
        except Exception as exc:
            messagebox.showerror(
                "Restore Backup",
                f"Restore failed:\n{exc}\n\nClose the app and open it again.")
            root.destroy()
            return
        messagebox.showinfo(
            "Restore Backup",
            "Backup restored.\n"
            + (f"Safety copy of old data:\n{safety}\n\n" if safety else "")
            + "The app will close now. Open it again to use the restored data.")
        root.destroy()

    def desktop_shortcut_ui():
        try:
            result = ensure_desktop_shortcut()
        except Exception as exc:
            messagebox.showwarning(
                "Desktop Shortcut", f"Could not create the shortcut:\n{exc}")
            return
        if result is None:
            messagebox.showinfo(
                "Desktop Shortcut",
                "Desktop shortcut is created by the Windows app (BillingApp.exe). "
                "It appears on the Desktop automatically when the app opens.")
            return
        shortcut, existed = result
        messagebox.showinfo(
            "Desktop Shortcut",
            f"{'Updated' if existed else 'Created'}:\n{shortcut}\n\n"
            "You can pin it to the taskbar (right-click > Pin to taskbar).")

    btns2 = tk.Frame(left, bg="white"); btns2.pack(anchor="w", pady=(0, 4))
    tk.Button(btns2, text="Restore Backup", font=("Segoe UI", 12, "bold"),
              bg="#ef6c00", fg="white",
              command=restore_backup_ui).pack(side="left", padx=3, ipady=4, ipadx=14)
    tk.Button(btns2, text="Create Desktop Shortcut", font=("Segoe UI", 12),
              command=desktop_shortcut_ui).pack(side="left", padx=3, ipady=4, ipadx=10)
    tk.Label(left, text="Auto backup: weekly copy in the Backup folder "
                        "(last 8 kept). Bill PDFs: Bills folder, month by month.",
             bg="white", fg="#666666", font=("Segoe UI", 9),
             wraplength=420, justify="left").pack(anchor="w", padx=3)

    # ----- PIN management (inside Settings, so it is itself locked) -----
    tk.Label(pin_box, text="PIN Lock (Optional)", bg="white", fg=NAVY,
             font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(2, 0))
    pin_status_lbl = tk.Label(pin_box, text="", bg="white", fg="#666666",
                              font=("Segoe UI", 10), wraplength=260, justify="left")
    pin_status_lbl.pack(anchor="w", fill="x", padx=10)
    pin_row = tk.Frame(pin_box, bg="white"); pin_row.pack(anchor="w", pady=4, padx=10)
    pin_entries = {}
    for label, key in [("Current PIN", "current"), ("New PIN", "new"), ("Confirm PIN", "confirm")]:
        f = tk.Frame(pin_row, bg="white"); f.pack(side="left", padx=3)
        tk.Label(f, text=label, bg="white", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        e = tk.Entry(f, font=("Segoe UI", 11, "bold"), width=7, justify="center",
                     show="•", validate="key", validatecommand=digits_only(4))
        e.pack(ipady=3)
        pin_entries[key] = e
    pin_msg_lbl = tk.Label(pin_box, text="", bg="white", fg=RED,
                           font=("Segoe UI", 10, "bold"), wraplength=260, justify="left")
    pin_msg_lbl.pack(anchor="w", padx=10)
    recovery_lbl = tk.Label(pin_box, text="", bg="#e8f5e9", fg=GREEN,
                            font=("Segoe UI", 12, "bold"), wraplength=260, justify="left")

    def show_recovery_code(code):
        recovery_lbl.config(
            text=f"Recovery code: {code}\n"
                 "Write it on paper now and keep it in a safe place. "
                 "If you forget the PIN, this code will create a new PIN. "
                 "This code will not be shown again.")
        recovery_lbl.pack(anchor="w", pady=6, padx=10, ipadx=10, ipady=8)

    def refresh_pin_section():
        if db.pin_is_set():
            pin_status_lbl.config(
                text="A PIN is set. To change it, remove it, or get a new recovery code, "
                     "enter your Current PIN.")
        else:
            pin_status_lbl.config(
                text="PIN is off (optional). Enter a 4-digit New PIN, "
                     "enter it again, then press Set PIN. The recovery code "
                     "must be written on paper and kept safe.")

    def pin_action(action):
        cur = pin_entries["current"].get().strip()
        new = pin_entries["new"].get().strip()
        confirm = pin_entries["confirm"].get().strip()
        try:
            if action == "set":
                if db.pin_is_set():
                    raise ValueError("A PIN is already set. Use Change PIN to change it.")
                if new != confirm:
                    raise ValueError("Enter the same New PIN in both boxes.")
                code = db.set_pin(new)
                pin_state["unlocked"] = True
                pin_msg_lbl.config(fg=GREEN, text="PIN is set. Report, Settings and "
                                                  "purchase price will now be locked with the PIN.")
                show_recovery_code(code)
            elif action == "change":
                if new != confirm:
                    raise ValueError("Enter the same New PIN in both boxes.")
                db.change_pin(cur, new)
                pin_msg_lbl.config(fg=GREEN, text="PIN has been changed.")
            elif action == "remove":
                db.remove_pin(cur)
                pin_state["unlocked"] = False
                recovery_lbl.config(text=""); recovery_lbl.pack_forget()
                pin_msg_lbl.config(fg=GREEN, text="PIN removed. No page will be locked now.")
            elif action == "recovery":
                code = db.regenerate_recovery(cur)
                pin_msg_lbl.config(fg=GREEN, text="New recovery code created. The old one will no longer work.")
                show_recovery_code(code)
        except ValueError as exc:
            text = str(exc)
            if "exactly 4" in text:
                text = "PIN must be exactly 4 digits."
            elif "wrong" in text:
                text = "Current PIN is wrong."
            pin_msg_lbl.config(fg=RED, text=text)
            return
        for e in pin_entries.values():
            e.delete(0, "end")
        refresh_pin_section(); refresh_lock_ui(); refresh_items()

    pin_btns = tk.Frame(pin_box, bg="white"); pin_btns.pack(anchor="w", pady=4, padx=10)
    for i, (text, action) in enumerate([("Set PIN", "set"), ("Change", "change"),
                                        ("Remove", "remove"), ("Recovery Code", "recovery")]):
        tk.Button(pin_btns, text=text, font=("Segoe UI", 10, "bold"),
                  bg=NAVY if action == "set" else "white",
                  fg="white" if action == "set" else "black",
                  command=lambda a=action: pin_action(a)).grid(
                      row=0, column=i, sticky="ew", padx=2, ipady=4, ipadx=4)
        pin_btns.columnconfigure(i, weight=1)

    # ----- Import / Export (inside Settings, so PIN-locked with it) -----
    import_box = tk.Frame(right_col, bg="white", bd=1, relief="solid")
    import_box.pack(fill="x", pady=(10, 0), ipadx=14, ipady=8)
    tk.Label(import_box, text="Import / Export", bg="white", fg=NAVY,
             font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(2, 0), padx=10)
    tk.Label(import_box, text="Bring products/customers from old software "
                              "(Excel or CSV), or export this data. "
                              "Import shows counts first; nothing changes "
                              "until you confirm.",
             bg="white", fg="#666666", font=("Segoe UI", 9),
             wraplength=340, justify="left").pack(anchor="w", padx=10)

    def import_data(kind):
        path = filedialog.askopenfilename(
            title=f"Choose {kind} file (Excel or CSV)",
            filetypes=[("Excel / CSV", "*.xlsx *.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            records, invalid = parse_import_rows(read_table_file(path), kind)
            preview = (db.preview_import_products(records, invalid)
                       if kind == "products"
                       else db.preview_import_customers(records, invalid))
        except Exception as exc:
            messagebox.showwarning(
                "Import", f"Could not read this file. Nothing was changed.\n\n{exc}")
            return
        label = "Products" if kind == "products" else "Customers"
        extra = ("\nCustomer balance will be set as previous balance."
                 if kind == "customers" else "")
        if not messagebox.askyesno(
                f"Import {label}",
                f"File: {os.path.basename(path)}\n\n"
                f"New {label.lower()}: {preview['new']}\n"
                f"Already exist, will update: {preview['update']}\n"
                f"Invalid rows, will skip: {preview['invalid']}\n"
                f"{extra}\n\nImport now?"):
            return  # cancel: nothing was written
        try:
            result = (db.apply_import_products(records, invalid)
                      if kind == "products"
                      else db.apply_import_customers(records, invalid))
        except Exception as exc:
            messagebox.showwarning(
                "Import", f"Import failed. Nothing was changed.\n\n{exc}")
            return
        refresh_items(); refresh_old(); refresh_bill()
        messagebox.showinfo(
            f"Import {label}",
            f"Done.\nNew: {result['new']}\nUpdated: {result['update']}\n"
            f"Skipped invalid rows: {result['invalid']}")

    def export_data(kind):
        headers, rows = (db.export_products() if kind == "products"
                         else db.export_customers())
        path = filedialog.asksaveasfilename(
            title=f"Export {kind}",
            initialfile=f"{kind}.xlsx", defaultextension=".xlsx",
            filetypes=[("Excel (.xlsx)", "*.xlsx"), ("CSV (.csv)", "*.csv")])
        if not path:
            return
        try:
            write_table_file(path, headers, rows)
        except Exception as exc:
            messagebox.showwarning("Export", f"Could not save the file.\n\n{exc}")
            return
        messagebox.showinfo(
            "Export", f"{len(rows)} {kind} exported to:\n{path}")

    import_btns = tk.Frame(import_box, bg="white")
    import_btns.pack(anchor="w", fill="x", pady=4, padx=10)
    for i, (text, command) in enumerate([
            ("Import Products", lambda: import_data("products")),
            ("Import Customers", lambda: import_data("customers")),
            ("Export Products", lambda: export_data("products")),
            ("Export Customers", lambda: export_data("customers"))]):
        tk.Button(import_btns, text=text, font=("Segoe UI", 10, "bold"),
                  bg=NAVY if text.startswith("Import") else GREEN, fg="white",
                  command=command).grid(row=i // 2, column=i % 2, sticky="ew",
                                        padx=2, pady=2, ipady=4, ipadx=4)
        import_btns.columnconfigure(i % 2, weight=1)


    # ---------------- Suppliers page ----------------
    sup_page = pages["Suppliers"]
    sup_state = {"sid": None, "items": [], "edit_bill_id": None, "edit_payment_id": None}
    # Lists expand to fill the page; Step 3 sits directly below Step 2.
    list_rows = 6
    # Step 1: supplier details + Save beside the fields
    tk.Label(sup_page, text="Step 1: Supplier  —  add new, or select from the list below", bg=GREY_BG, fg=NAVY,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 2))
    row = tk.Frame(sup_page, bg=GREY_BG); row.pack(fill="x")
    f, sup_name = field(row, "Supplier Name", 24); f.pack(side="left", padx=3)
    f, sup_phone = field(row, "Supplier Phone", 16); f.pack(side="left", padx=3)
    f, sup_address = field(row, "Supplier Address", 24); f.pack(side="left", padx=3)
    sup_save_btn = tk.Button(row, text="Save Supplier", bg=NAVY, fg="white",
                             font=("Segoe UI", 10, "bold"))
    sup_save_btn.pack(side="left", padx=6, pady=(18, 0), ipady=4, ipadx=14)
    f, sup_search = field(row, "Search Supplier", 16); f.pack(side="left", padx=(18, 3))
    sup_search_btn = tk.Button(row, text="Search", bg=NAVY, fg="white",
                               font=("Segoe UI", 8, "bold"))
    sup_search_btn.pack(side="left", padx=3, pady=(18, 0), ipady=1, ipadx=8)
    sup_msg = tk.Label(row, text="", bg=GREY_BG, fg=RED, font=("Segoe UI", 9, "bold"), anchor="w")
    sup_msg.pack(side="left", padx=8, pady=(18, 0))
    # Two boxes EQUAL size: grid uniform columns, same heading height,
    # same list rows, and a spacer under the left box matching the
    # button row under the right box.
    mid = tk.Frame(sup_page, bg=GREY_BG); mid.pack(fill="both", expand=True, pady=1)
    mid.columnconfigure(0, weight=1, uniform="supboxes")
    mid.columnconfigure(1, weight=1, uniform="supboxes")
    mid.rowconfigure(0, weight=1)
    left = tk.Frame(mid, bg=GREY_BG); left.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
    tk.Label(left, text="Suppliers", bg=GREY_BG, fg=NAVY,
             font=("Segoe UI", 10, "bold")).pack(anchor="w")
    tf_sup = tk.Frame(left, bg=GREY_BG); tf_sup.pack(fill="both", expand=True)
    sup_tree = tree(tf_sup, ["Supplier", "Phone", "Payable (PKR)"], [220, 140, 150], rows=list_rows)
    # Step 2 heading sits in the bar under the left box (same row as the
    # ledger buttons on the right), so there is no empty gap above it.
    step2_bar = tk.Frame(left, bg=GREY_BG, height=26)
    step2_bar.pack(fill="x", pady=2)
    step2_bar.pack_propagate(False)
    tk.Label(step2_bar, text="Step 2: Supplier Bill",
             bg=GREY_BG, fg=NAVY, font=("Segoe UI", 10, "bold"),
             anchor="w").pack(side="left", fill="y")
    # Save buttons live in this Step 2 heading row (same row as the
    # ledger Edit/Delete buttons on the right). The bar height is the
    # same 26px as before, so no box/table height changes.
    sup_save_wa_btn = tk.Button(step2_bar, text="Save Bill + WhatsApp", bg="#1FA855", fg="white",
                                font=("Segoe UI", 8, "bold"))
    sup_save_wa_btn.pack(side="right", padx=(3, 0), ipady=1, ipadx=8)
    sup_save_bill_btn = tk.Button(step2_bar, text="Save Supplier Bill", bg=NAVY, fg="white",
                                  font=("Segoe UI", 8, "bold"))
    sup_save_bill_btn.pack(side="right", padx=3, ipady=1, ipadx=8)
    right = tk.Frame(mid, bg=GREY_BG); right.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
    # Blank heading spacer (same height as "Suppliers" on the left) so
    # both boxes stay equal; Total Payable sits below the ledger instead.
    sup_bal_lbl = tk.Label(right, text="Select a supplier", bg=GREY_BG, fg=NAVY,
                           font=("Segoe UI", 10, "bold"), anchor="e")
    sup_bal_lbl.pack(fill="x")
    tf_led = tk.Frame(right, bg=GREY_BG); tf_led.pack(fill="both", expand=True)
    sup_ledger_tree = tree(tf_led, ["Date", "Detail", "Goods Amount",
                                    "Paid Amount", "Balance (PKR)"],
                           [74, 152, 104, 104, 100], rows=list_rows)
    sup_ledger_tree.tag_configure("paid", foreground=GREEN)
    led_btns = tk.Frame(right, bg=GREY_BG, height=26); led_btns.pack(fill="x", pady=2)
    led_btns.pack_propagate(False)
    sup_wa_led_btn = tk.Button(led_btns, text="WhatsApp Ledger", bg="#1FA855", fg="white",
                               font=("Segoe UI", 8, "bold"))
    sup_wa_led_btn.pack(side="right", padx=(3, 0), ipady=1, ipadx=8)
    sup_pdf_btn = tk.Button(led_btns, text="Open Bill PDF", bg=NAVY, fg="white",
                            font=("Segoe UI", 8, "bold"))
    sup_pdf_btn.pack(side="right", padx=3, ipady=1, ipadx=8)
    sup_del_led_btn = tk.Button(led_btns, text="Delete Selected", bg=RED, fg="white",
                                font=("Segoe UI", 8, "bold"))
    sup_del_led_btn.pack(side="right", padx=3, ipady=1, ipadx=8)
    sup_edit_led_btn = tk.Button(led_btns, text="Edit Selected", bg=NAVY, fg="white",
                                 font=("Segoe UI", 8, "bold"))
    sup_edit_led_btn.pack(side="right", padx=3, ipady=1, ipadx=8)
    # Inline edit panel: hidden normally so page fit is unchanged; when
    # editing a payment (or a bill) it appears and the lists shrink.
    sup_edit_panel = tk.Frame(sup_page, bg=GREY_BG, highlightthickness=1,
                              highlightbackground=NAVY)
    sup_edit_title = tk.Label(sup_edit_panel, text="Edit Payment", bg=GREY_BG,
                              fg=NAVY, font=("Segoe UI", 10, "bold"))
    sup_edit_title.pack(side="left", padx=6)
    f, sup_edit_amt = field(sup_edit_panel, "Payment Amount (PKR)", 15)
    f.configure(bg=GREY_BG); f.pack(side="left", padx=3)
    f, sup_edit_date = date_field(sup_edit_panel, "Payment Date")
    f.configure(bg=GREY_BG); f.pack(side="left", padx=3)
    f = tk.Frame(sup_edit_panel, bg=GREY_BG)
    tk.Label(f, text="Payment Method", bg=GREY_BG,
             font=("Segoe UI", 10, "bold")).pack(anchor="w")
    sup_edit_method = ttk.Combobox(f, values=["Cash", "Online"], state="readonly",
                                   font=("Segoe UI", 10), width=11)
    sup_edit_method.set("Cash"); sup_edit_method.pack(ipady=3)
    f.pack(side="left", padx=3)
    sup_edit_save_btn = tk.Button(sup_edit_panel, text="Save Changes", bg=GREEN,
                                  fg="white", font=("Segoe UI", 8, "bold"))
    sup_edit_save_btn.pack(side="left", padx=6, pady=(18, 0), ipady=1, ipadx=8)
    sup_edit_cancel_btn = tk.Button(sup_edit_panel, text="Cancel", bg=NAVY,
                                    fg="white", font=("Segoe UI", 8, "bold"))
    sup_edit_cancel_btn.pack(side="left", padx=3, pady=(18, 0), ipady=1, ipadx=8)
    sup_edit_widgets = [w for w in sup_edit_panel.winfo_children()
                        if w not in (sup_edit_title, sup_edit_cancel_btn)]
    # Step 2 fields follow immediately (heading is in the bar above).
    row = tk.Frame(sup_page, bg=GREY_BG); row.pack(fill="x")
    sup_step2_row = row
    # Fields share the full row width (Item Name narrower than before), so
    # "+ Add Item" sits immediately beside Unit with no empty gap.
    for _col, _weight in enumerate((2, 2, 4, 2, 3, 3, 2, 0)):
        row.columnconfigure(_col, weight=_weight)
    f, sup_bill_no = field(row, "Supplier Bill No", 14); f.grid(row=0, column=0, sticky="ew", padx=3)
    f, sup_bill_date = date_field(row, "Bill Date", value=date.today().strftime("%d-%m-%Y"))
    f.grid(row=0, column=1, sticky="ew", padx=3)
    sup_bill_date.pack_configure(fill="x", expand=True)
    f, sup_item = field(row, "Item Name", 26); f.grid(row=0, column=2, sticky="ew", padx=3)
    f, sup_qty = field(row, "Qty", 11); f.grid(row=0, column=3, sticky="ew", padx=3)
    f, sup_price = field(row, "Purchase Price (PKR)", 18); f.grid(row=0, column=4, sticky="ew", padx=3)
    f, sup_sale = field(row, "Sale Price (PKR)", 18); f.grid(row=0, column=5, sticky="ew", padx=3)
    f = tk.Frame(row, bg=GREY_BG)
    tk.Label(f, text="Unit", bg=GREY_BG, font=("Segoe UI", 10, "bold")).pack(anchor="w")
    sup_unit = ttk.Combobox(f, values=["Pcs", "Kg", "Gram", "Mann", "Litre", "Dozen"],
                            state="readonly", font=("Segoe UI", 10), width=9)
    sup_unit.set("Pcs"); sup_unit.pack(fill="x", ipady=3)
    f.grid(row=0, column=6, sticky="ew", padx=3)
    sup_add_btn = tk.Button(row, text="+ Add Item", bg=NAVY, fg="white",
                            font=("Segoe UI", 8, "bold"))
    sup_add_btn.grid(row=0, column=7, padx=(6, 3), pady=(18, 0), ipady=1, ipadx=8)
    tf_sitems = tk.Frame(sup_page, bg=GREY_BG); tf_sitems.pack(fill="both", expand=True, pady=2)
    sup_items_tree = tree(tf_sitems, ["Item Name", "Qty", "Unit", "Purchase Price (PKR)",
                                      "Sale Price (PKR)", "Total (PKR)", "✕"],
                          [310, 110, 90, 180, 160, 160, 50], rows=4)
    # Bottom area: Step 3 payment on the left; Bill Total sits in the
    # empty space above the save buttons on the right.
    bottom = tk.Frame(sup_page, bg=GREY_BG); bottom.pack(fill="x", pady=(6, 0))
    bottom.columnconfigure(0, weight=1)
    bottom.columnconfigure(1, weight=0)
    step3_box = tk.Frame(bottom, bg=GREY_BG)
    step3_box.grid(row=0, column=0, rowspan=2, sticky="nw")
    tk.Label(step3_box, text="Step 3: Pay Supplier  —  any time, any amount", bg=GREY_BG, fg=NAVY,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(2, 0))
    pay_row = tk.Frame(step3_box, bg=GREY_BG); pay_row.pack(fill="x")
    f, sup_pay_amt = field(pay_row, "Payment Amount (PKR)", 17); f.pack(side="left", padx=3)
    f, sup_pay_date = date_field(pay_row, "Payment Date", value=date.today().strftime("%d-%m-%Y")); f.pack(side="left", padx=3)
    f = tk.Frame(pay_row, bg=GREY_BG)
    tk.Label(f, text="Payment Method", bg=GREY_BG, font=("Segoe UI", 10, "bold")).pack(anchor="w")
    sup_pay_method = ttk.Combobox(f, values=["Cash", "Online"], state="readonly",
                                  font=("Segoe UI", 10), width=11)
    sup_pay_method.set("Cash"); sup_pay_method.pack(ipady=3)
    f.pack(side="left", padx=3)
    sup_pay_btn = tk.Button(pay_row, text="Add Payment", bg=GREEN, fg="white",
                            font=("Segoe UI", 10, "bold"))
    sup_pay_btn.pack(side="left", padx=6, pady=(18, 0), ipady=4, ipadx=14)
    sup_total_lbl = tk.Label(bottom, text="Bill Total: 0 PKR", bg=GREY_BG, fg=NAVY,
                             font=("Segoe UI", 11, "bold"), anchor="e")
    sup_total_lbl.grid(row=0, column=1, sticky="e", padx=4, pady=(2, 4))
    # Where the Save buttons used to be: takes the user to Step 2 item
    # entry. Compact height, bottom height still set by Step 3 box.
    sup_add_items_btn = tk.Button(bottom, text="Add Items Into This Bill", bg=GREEN,
                                  fg="white", font=("Segoe UI", 8, "bold"))
    sup_add_items_btn.grid(row=1, column=1, sticky="e", padx=4, ipady=1, ipadx=8)
    # Save buttons moved up into the Step 2 heading row; bottom height
    # is still set by the Step 3 box, so table heights are unchanged.

    def sup_selected_id():
        sel = sup_tree.selection()
        return int(sel[0]) if sel else sup_state["sid"]

    def refresh_suppliers():
        keep = sup_state["sid"]
        sup_tree.delete(*sup_tree.get_children())
        q = sup_search.get().strip().lower()
        for sup in db.suppliers():
            if q and not name_starts_with(sup["name"], q) \
                    and not prefix_match(clean_phone(sup["phone"]), q):
                continue
            bal = db.supplier_balance(sup["id"])
            sup_tree.insert("", "end", iid=str(sup["id"]),
                            values=(sup["name"], clean_phone(sup["phone"]), money(bal)))
        if keep and db.supplier(keep):
            sup_tree.selection_set(str(keep))
        elif db.suppliers():
            sup_state["sid"] = db.suppliers()[0]["id"]
            sup_tree.selection_set(str(sup_state["sid"]))
        refresh_sup_ledger()

    def refresh_sup_ledger():
        sid = sup_selected_id()
        sup_state["sid"] = sid
        sup_ledger_tree.delete(*sup_ledger_tree.get_children())
        if not sid or not db.supplier(sid):
            sup_bal_lbl.config(text="Select a supplier")
            return
        sup = db.supplier(sid)
        bal = db.supplier_balance(sid)
        sup_bal_lbl.config(text=f"Total Payable: {money(bal)} PKR",
                           fg=RED if bal > 0 else NAVY)
        for r in db.supplier_ledger(sid):
            sup_ledger_tree.insert("", "end", iid=f"{r['kind']}-{r['id']}",
                                   values=(fmt_dmy(r["date"]), r["detail"],
                                           money(r["goods"]) if r["goods"] else "-",
                                           money(r["paid"]) if r["paid"] else "-",
                                           money(r["balance"])),
                                   tags=("paid",) if r["paid"] else ())

    def sup_pick(_=None):
        sid = sup_selected_id()
        if sid and db.supplier(sid):
            sup = db.supplier(sid)
            for e, v in ((sup_name, sup["name"]), (sup_phone, clean_phone(sup["phone"])),
                         (sup_address, sup["address"] or "")):
                e.delete(0, "end"); e.insert(0, v)
        refresh_sup_ledger()
    sup_tree.bind("<<TreeviewSelect>>", sup_pick)

    def save_supplier():
        try:
            sid = sup_selected_id()
            if sid and db.supplier(sid) and sup_name.get().strip().lower() == db.supplier(sid)["name"].lower():
                db.update_supplier(sid, sup_name.get(), clean_phone(sup_phone.get()), sup_address.get())
            else:
                sid = db.add_supplier(sup_name.get(), clean_phone(sup_phone.get()), sup_address.get())
            sup_state["sid"] = sid
            sup_msg.config(fg=GREEN, text="Supplier saved.")
            refresh_suppliers()
        except ValueError as ex:
            sup_msg.config(fg=RED, text=str(ex))

    def sup_fill_item():
        row = db.conn.execute("SELECT * FROM items WHERE name=? COLLATE NOCASE",
                              (sup_item.get().strip(),)).fetchone()
        if row:
            sup_price.delete(0, "end"); sup_price.insert(0, money(row["purchase"]))
            sup_sale.delete(0, "end"); sup_sale.insert(0, money(row["sale"]))
            sup_unit.set(row["unit"] or "Pcs")
    attach_suggestions(sup_item,
                       lambda: [item_suggestion_label(r["name"], r["stock"]) for r in
                                db.conn.execute("SELECT name, stock FROM items ORDER BY name")],
                       sup_fill_item, on_enter_fallback=lambda: (sup_add_item(), "break")[1],
                       after_pick=lambda: sup_qty.focus_set())

    def sup_add_item():
        name, qty, price = sup_item.get().strip(), num(sup_qty.get()), num(sup_price.get())
        sale = num(sup_sale.get())
        if not name or qty <= 0:
            sup_msg.config(fg=RED, text="Write item name and quantity first.")
            (sup_item if not name else sup_qty).focus_set(); return
        if sale and sale < price:
            sup_msg.config(fg=RED, text="Sale price is less than purchase price.")
            sup_sale.focus_set(); return
        sup_state["items"].append({"name": name, "qty": qty, "purchase": price,
                                   "sale": sale, "unit": sup_unit.get() or "Pcs"})
        sup_items_tree.insert("", "end", values=(name, money(qty), sup_unit.get(),
                                                 money(price), money(sale) if sale else "-",
                                                 money(qty * price), "✕"))
        sup_total_lbl.config(text=f"Bill Total: {money(sum(i['qty']*i['purchase'] for i in sup_state['items']))} PKR")
        sup_msg.config(fg=GREEN, text="")
        for e in (sup_item, sup_qty, sup_price, sup_sale):
            e.delete(0, "end")
        sup_item.focus_set()

    def sup_cross_click(event):
        # Red ✕ at the end of the row: one click removes that item only.
        if sup_items_tree.identify_column(event.x) == "#7":
            row_id = sup_items_tree.identify_row(event.y)
            if row_id:
                total = remove_supplier_item(
                    sup_state["items"], sup_items_tree.index(row_id))
                sup_items_tree.delete(row_id)
                sup_total_lbl.config(text=f"Bill Total: {money(total)} PKR")
    sup_items_tree.bind("<ButtonRelease-1>", sup_cross_click)

    def sup_enter_add(field_name):
        # Enter in Qty/Purchase/Sale/Unit = + Add Item; focus returns
        # to Item Name (sup_add_item does that) for the next item.
        if supplier_enter_action(field_name) == "add":
            sup_add_item()
        return "break"
    for _w, _f in ((sup_qty, "qty"), (sup_price, "purchase"),
                   (sup_sale, "sale"), (sup_unit, "unit")):
        _w.bind("<Return>", lambda _e, f=_f: sup_enter_add(f))
        _w.bind("<KP_Enter>", lambda _e, f=_f: sup_enter_add(f))

    def sup_add_items_into_bill():
        sid = sup_selected_id()
        if not sid or not db.supplier(sid):
            sup_msg.config(fg=RED, text="Select a supplier first, then add items into this bill.")
            sup_name.focus_set(); return False
        sup_msg.config(fg=GREEN, text="Add items into this bill, then press Save Supplier Bill.")
        sup_item.focus_set(); return True
    sup_add_items_btn.config(command=sup_add_items_into_bill)

    def sup_whatsapp_text(sup, bill_no, bill_date, items, previous, total):
        digits = "".join(ch for ch in str(sup["phone"] or "") if ch.isdigit())
        if digits.startswith("0"):
            digits = "92" + digits[1:]
        if len(digits) < 11:
            messagebox.showwarning("WhatsApp", "Write the supplier phone number first (like 03001234567).")
            return
        msg = supplier_bill_text(db.get("shop_name", "My Shop"), sup, bill_no, bill_date,
                                 items, previous, total)
        webbrowser.open(f"https://wa.me/{digits}?text={urllib.parse.quote(msg)}")

    def save_supplier_bill_ui(action=None):
        sid = sup_selected_id()
        if not sid:
            sup_msg.config(fg=RED, text="Select or save a supplier first."); return
        bill_no = sup_bill_no.get().strip() or f"SUP-{int(time.time())}"
        try:
            bill_date = parse_date_iso(sup_bill_date.get(), True)
        except ValueError as ex:
            sup_msg.config(fg=RED, text=str(ex)); return
        try:
            if sup_state["edit_bill_id"]:
                res = db.update_supplier_bill(sup_state["edit_bill_id"], bill_no,
                                              bill_date, sup_state["items"])
            else:
                res = db.save_supplier_bill(sid, bill_no, bill_date, sup_state["items"])
        except ValueError as ex:
            sup_msg.config(fg=RED, text=str(ex)); return
        sup = db.supplier(sid)
        folder = os.path.join(APP_DIR, "Supplier Bills")
        os.makedirs(folder, exist_ok=True)
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in f"{sup['name']}-{bill_no}")
        pdf_path = os.path.join(folder, safe + ".pdf")
        make_supplier_pdf(pdf_path, db.get("shop_name", "My Shop"), sup, bill_no, bill_date,
                          res["items"], res["previous"], res["total"])
        db.conn.execute("UPDATE supplier_bills SET pdf_path=? WHERE id=?", (pdf_path, res["id"]))
        db.conn.commit()
        sup_state["items"] = []
        sup_items_tree.delete(*sup_items_tree.get_children())
        sup_total_lbl.config(text="Bill Total: 0 PKR")
        sup_msg.config(fg=GREEN, text=f"Supplier bill saved. Stock updated. PDF: {pdf_path}")
        cancel_sup_edit()
        refresh_suppliers()
        if action == "whatsapp":
            sup_whatsapp_text(sup, bill_no, bill_date, res["items"], res["previous"], res["total"])
        else:
            messagebox.showinfo("Supplier Bill Saved",
                                f"Bill {bill_no} saved. Stock updated.\nPDF saved:\n{pdf_path}")

    def add_supplier_payment_ui():
        sid = sup_selected_id()
        if not sid:
            sup_msg.config(fg=RED, text="Select a supplier first."); return
        try:
            db.add_supplier_payment(sid, parse_date_iso(sup_pay_date.get(), True),
                                    num(sup_pay_amt.get()), sup_pay_method.get())
        except ValueError as ex:
            sup_msg.config(fg=RED, text=str(ex)); return
        sup_pay_amt.delete(0, "end")
        sup_msg.config(fg=GREEN, text="Payment saved.")
        refresh_suppliers()

    def open_supplier_pdf():
        sel = sup_ledger_tree.selection()
        if sel and str(sel[0]).startswith("Bill-"):
            bid = int(str(sel[0]).split("-")[1])
            row = db.conn.execute("SELECT * FROM supplier_bills WHERE id=?", (bid,)).fetchone()
            if row and row["pdf_path"] and os.path.exists(row["pdf_path"]):
                try:
                    os.startfile(row["pdf_path"]) if sys.platform.startswith("win") else webbrowser.open("file://" + row["pdf_path"])
                except Exception:
                    pass
                return
        messagebox.showinfo("Supplier Bill PDF", "Select a Bill row in the ledger first.")

    def whatsapp_supplier_ledger():
        sid = sup_selected_id()
        if not sid or not db.supplier(sid):
            sup_msg.config(fg=RED, text="Select a supplier first."); return
        sup = db.supplier(sid)
        lines = [f"Hello {sup['name']},", f"*{db.get('shop_name', 'My Shop')}* - Supplier Ledger",
                 "----------------"]
        for r in db.supplier_ledger(sid):
            if r["paid"]:
                lines.append(f"{fmt_dmy(r['date'])}  {r['detail']}  Paid {money(r['paid'])} PKR  Balance {money(r['balance'])} PKR")
            else:
                lines.append(f"{fmt_dmy(r['date'])}  {r['detail']}  Goods {money(r['goods'])} PKR  Balance {money(r['balance'])} PKR")
        lines += ["----------------", f"*Total Payable: {money(db.supplier_balance(sid))} PKR*", "Thank you."]
        digits = "".join(ch for ch in str(sup["phone"] or "") if ch.isdigit())
        if digits.startswith("0"):
            digits = "92" + digits[1:]
        if len(digits) < 11:
            messagebox.showwarning("WhatsApp", "Write the supplier phone number first (like 03001234567).")
            return
        webbrowser.open(f"https://wa.me/{digits}?text={urllib.parse.quote(chr(10).join(lines))}")

    def show_sup_edit_panel(title, payment=True):
        sup_edit_title.config(text=title)
        for w in sup_edit_widgets:
            if payment:
                w.pack(side="left", padx=3)
            else:
                w.pack_forget()
        sup_edit_panel.pack(fill="x", pady=2, before=sup_step2_row)

    def cancel_sup_edit():
        sup_state["edit_bill_id"] = None
        sup_state["edit_payment_id"] = None
        sup_edit_panel.pack_forget()
        sup_save_bill_btn.config(text="Save Supplier Bill")

    def sup_ledger_selected():
        sel = sup_ledger_tree.selection()
        if not sel:
            sup_msg.config(fg=RED, text="Select a ledger row first.")
            return None, None
        kind, rid = str(sel[0]).split("-", 1)
        return kind, int(rid)

    def edit_sup_ledger():
        kind, rid = sup_ledger_selected()
        if not kind:
            return
        if kind == "Payment":
            row = db.conn.execute(
                "SELECT * FROM supplier_payments WHERE id=?", (rid,)).fetchone()
            if not row:
                return
            sup_state["edit_payment_id"] = rid
            sup_state["edit_bill_id"] = None
            sup_edit_amt.delete(0, "end"); sup_edit_amt.insert(0, money(row["amount"]))
            sup_edit_date.delete(0, "end"); sup_edit_date.insert(0, fmt_dmy(row["pay_date"]))
            sup_edit_method.set("Online" if str(row["method"] or "Cash").lower() in ("bank", "online") else "Cash")
            show_sup_edit_panel("Edit Payment", payment=True)
            sup_edit_amt.focus_set()
        else:
            bill = db.conn.execute(
                "SELECT * FROM supplier_bills WHERE id=?", (rid,)).fetchone()
            if not bill:
                return
            sup_state["edit_bill_id"] = rid
            sup_state["edit_payment_id"] = None
            sup_bill_no.delete(0, "end"); sup_bill_no.insert(0, bill["bill_no"] or "")
            sup_bill_date.delete(0, "end"); sup_bill_date.insert(0, fmt_dmy(bill["bill_date"]))
            sup_state["items"] = [
                {"name": r["name"], "qty": float(r["qty"]),
                 "purchase": float(r["purchase"]),
                 "sale": float(r["sale"] or 0), "unit": r["unit"] or "Pcs"}
                for r in db.supplier_bill_items(rid)]
            sup_items_tree.delete(*sup_items_tree.get_children())
            for i in sup_state["items"]:
                sup_items_tree.insert("", "end", values=(
                    i["name"], money(i["qty"]), i["unit"], money(i["purchase"]),
                    money(i["sale"]) if i["sale"] else "-",
                    money(i["qty"] * i["purchase"]), "✕"))
            sup_total_lbl.config(
                text=f"Bill Total: {money(sum(i['qty']*i['purchase'] for i in sup_state['items']))} PKR")
            sup_save_bill_btn.config(text="Update Supplier Bill")
            show_sup_edit_panel(
                f"Editing Bill {bill['bill_no'] or rid} - change items in Step 2, then Update",
                payment=False)
            sup_msg.config(fg=NAVY, text="Editing supplier bill. Stock and balance update on save.")

    def save_sup_edit():
        rid = sup_state["edit_payment_id"]
        if not rid:
            return
        try:
            db.update_supplier_payment(
                rid, parse_date_iso(sup_edit_date.get(), True),
                num(sup_edit_amt.get()), sup_edit_method.get())
        except ValueError as ex:
            sup_msg.config(fg=RED, text=str(ex)); return
        cancel_sup_edit()
        sup_msg.config(fg=GREEN, text="Payment updated.")
        refresh_suppliers()

    def delete_sup_ledger():
        kind, rid = sup_ledger_selected()
        if not kind:
            return
        if kind == "Payment":
            if not messagebox.askyesno("Delete Payment",
                                       "Are you sure? This payment will be deleted."):
                return
            try:
                db.delete_supplier_payment(rid)
            except ValueError as ex:
                sup_msg.config(fg=RED, text=str(ex)); return
            sup_msg.config(fg=GREEN, text="Payment deleted.")
        else:
            if not messagebox.askyesno(
                    "Delete Supplier Bill",
                    "Are you sure? This bill will be deleted and its stock taken back out."):
                return
            try:
                db.delete_supplier_bill(rid)
            except ValueError as ex:
                sup_msg.config(fg=RED, text=str(ex)); return
            if sup_state["edit_bill_id"] == rid:
                sup_state["items"] = []
                sup_items_tree.delete(*sup_items_tree.get_children())
                sup_total_lbl.config(text="Bill Total: 0 PKR")
            sup_msg.config(fg=GREEN, text="Supplier bill deleted. Stock taken back.")
        cancel_sup_edit()
        refresh_suppliers()

    sup_save_btn.config(command=save_supplier)
    sup_add_btn.config(command=sup_add_item)
    sup_save_bill_btn.config(command=lambda: save_supplier_bill_ui())
    sup_save_wa_btn.config(command=lambda: save_supplier_bill_ui("whatsapp"))
    sup_pay_btn.config(command=add_supplier_payment_ui)
    sup_pdf_btn.config(command=open_supplier_pdf)
    sup_edit_led_btn.config(command=edit_sup_ledger)
    sup_del_led_btn.config(command=delete_sup_ledger)
    sup_edit_save_btn.config(command=save_sup_edit)
    sup_edit_cancel_btn.config(command=cancel_sup_edit)
    sup_wa_led_btn.config(command=whatsapp_supplier_ledger)
    # Search button + live typing + Enter all filter the list;
    # empty search box + Search shows all suppliers again.
    sup_search_btn.config(command=refresh_suppliers)
    sup_search.bind("<KeyRelease>", lambda _e: refresh_suppliers())
    sup_search.bind("<Return>", lambda _e: refresh_suppliers())


    # ---------------- Theme (White / Dark) ----------------
    DARK_MAP = {"#f0f2f5": "#1b1f26", "white": "#262c36", "#ffffff": "#262c36",
                "black": "#e8ecf1", "#000000": "#e8ecf1", "#111111": "#e8ecf1",
                "#666666": "#a7b0bc", "systemwindow": "#262c36",
                "systemwindowtext": "#e8ecf1", "systembuttonface": "#262c36",
                "systembuttontext": "#e8ecf1", "#d9d9d9": "#262c36"}
    LIGHT_MAP = {"#1b1f26": "#f0f2f5", "#262c36": "white", "#e8ecf1": "black",
                 "#a7b0bc": "#666666"}

    def apply_theme():
        dark = db.get("theme", "white") == "dark"
        mapping = DARK_MAP if dark else LIGHT_MAP
        def walk(w):
            for opt in ("bg", "fg", "activebackground", "activeforeground",
                        "selectbackground", "selectforeground", "insertbackground"):
                try:
                    cur = str(w.cget(opt)).lower()
                except Exception:
                    continue
                if cur in mapping:
                    try:
                        w.config(**{opt: mapping[cur]})
                    except Exception:
                        pass
            cls = w.winfo_class()
            if cls == "Button":
                try:
                    _bg = str(w.cget("bg")).lower()
                    if _bg in ("#0d47a1", "#1565c0", "#1fa855", "#5b4cad", "#2e7d32"):
                        w.config(fg="white", activeforeground="white")
                    elif dark:
                        w.config(fg="#e8ecf1", activeforeground="#e8ecf1")
                    else:
                        w.config(fg="black", activeforeground="black")
                except Exception:
                    pass
            if cls in ("Entry", "Listbox", "Text"):
                try:
                    w.config(bg="#262c36" if dark else "white",
                             fg="#e8ecf1" if dark else "black",
                             insertbackground="#e8ecf1" if dark else "black")
                except Exception:
                    pass
            if cls in ("Label", "Checkbutton", "Radiobutton"):
                try:
                    cur_fg = str(w.cget("fg")).lower()
                    if cur_fg in ("black", "#000000", "#111111", "systemwindowtext",
                                  "#e8ecf1"):
                        w.config(fg="#e8ecf1" if dark else "black")
                    if dark and cur_fg in ("#0d47a1",):
                        w.config(fg="#7fb3e8")
                    if not dark and cur_fg == "#7fb3e8":
                        w.config(fg="#0d47a1")
                except Exception:
                    pass
            for child in w.winfo_children():
                walk(child)
        walk(root)
        bg = "#1b1f26" if dark else "#f0f2f5"
        fg = "#e8ecf1" if dark else "#111111"
        field_bg = "#262c36" if dark else "white"
        style.configure("Treeview", background=field_bg, fieldbackground=field_bg, foreground=fg)
        style.configure("Treeview.Heading", background="#0d47a1" if dark else "#dbe4f0",
                        foreground="white" if dark else "#0d47a1")
        style.configure("TCombobox", fieldbackground=field_bg, background=field_bg, foreground=fg)
        root.configure(bg=bg)
        for _w in (page_title, shop_title):
            _w.config(bg=NAVY, fg="white")
        shop_phone_lbl.config(bg=NAVY, fg="#cfd8dc")
        header.config(bg=NAVY); sidebar.config(bg=NAVY); nav.config(bg=NAVY)
        brand_lbl.config(bg=NAVY, fg="white"); toggle_btn.draw(); lock_btn.draw()
        for _n, _b in nav_btns.items():
            _b.set_selected(_n == current_page["name"])
        try:
            old_tree.tag_configure("due", foreground="#ff8a80" if dark else RED)
            cust_draw()  # panel rows recolour for the theme
        except Exception:
            pass
        style.map("TCombobox", fieldbackground=[("readonly", field_bg)],
                  background=[("readonly", field_bg)],
                  foreground=[("readonly", fg)],
                  selectbackground=[("readonly", field_bg)],
                  selectforeground=[("readonly", fg)])
        show(current_page["name"])

    # ---------------- Login front page (optional, PIN only) ----------------
    login_page = tk.Frame(root, bg=GREY_BG)
    login_inner = tk.Frame(login_page, bg="white", bd=1, relief="solid")
    login_inner.place(relx=0.5, rely=0.5, anchor="center", width=440)
    tk.Label(login_inner, text=db.get("shop_name", "My Shop"), bg="white", fg=NAVY,
             font=("Segoe UI", 22, "bold"), wraplength=400,
             justify="center").pack(pady=(28, 2), padx=16)
    tk.Label(login_inner, text="Billing App for Shops", bg="white", fg="#666666",
             font=("Segoe UI", 12)).pack()
    tk.Label(login_inner, text="Enter PIN", bg="white", font=("Segoe UI", 12, "bold")).pack(pady=(22, 4))
    login_pin = tk.Entry(login_inner, font=("Segoe UI", 20, "bold"), width=10,
                         justify="center", show="\u2022",
                         validate="key", validatecommand=digits_only(4))
    login_pin.pack(ipady=6)
    login_msg = tk.Label(login_inner, text="", bg="white", fg=RED, font=("Segoe UI", 11, "bold"))
    login_msg.pack(pady=6)
    login_rec_box = tk.Frame(login_inner, bg="white")
    tk.Label(login_rec_box, text="Recovery code (8 digits)", bg="white",
             font=("Segoe UI", 11, "bold")).pack()
    login_rec = tk.Entry(login_rec_box, font=("Segoe UI", 14, "bold"), width=14,
                         justify="center", validate="key", validatecommand=digits_only(8))
    login_rec.pack(ipady=3, pady=(2, 4))
    tk.Label(login_rec_box, text="New PIN (4 digits)", bg="white",
             font=("Segoe UI", 11, "bold")).pack()
    login_new_pin = tk.Entry(login_rec_box, font=("Segoe UI", 14, "bold"), width=10,
                             justify="center", show="\u2022",
                             validate="key", validatecommand=digits_only(4))
    login_new_pin.pack(ipady=3, pady=(2, 4))
    # Recovery button row (filled in below) stays above this section.
    login_rec_btns = tk.Frame(login_rec_box, bg="white"); login_rec_btns.pack()
    # PIN and recovery code both lost: Samar gives a dated reset code
    # by phone for the Machine Code shown here. Same New PIN entry.
    tk.Frame(login_rec_box, bg="#cccccc", height=1).pack(fill="x", pady=(6, 4), padx=6)
    tk.Label(login_rec_box, bg="white", fg=NAVY, font=("Segoe UI", 10, "bold"),
             wraplength=400, justify="center",
             text="Recovery code bhi nahi hai? Samar ko call karo: 03052503676").pack()
    tk.Label(login_rec_box, bg="white", fg=NAVY, font=("Segoe UI", 11, "bold"),
             text=f"Machine Code: {machine_code()}").pack(pady=(2, 4))
    tk.Label(login_rec_box, bg="white", font=("Segoe UI", 11, "bold"),
             text="Reset Code (Samar se mila hua)").pack()
    login_reset = tk.Entry(login_rec_box, font=("Segoe UI", 13, "bold"), width=24,
                           justify="center", validate="key",
                           validatecommand=reset_code_only())
    login_reset.pack(ipady=3, pady=(2, 4))
    login_samar_btns = tk.Frame(login_rec_box, bg="white"); login_samar_btns.pack()

    def close_login():
        login_page.place_forget()
        pin_state["unlocked"] = True
        refresh_lock_ui(); show("Bill")

    def try_login(_=None):
        wait = pin_wait_left()
        if wait:
            login_msg.config(fg=RED, text=f"Please wait. Try again in {wait} seconds.")
            return
        if db.verify_pin(login_pin.get()):
            pin_state["fails"] = 0; pin_state["wait_until"] = 0.0
            login_pin.delete(0, "end"); close_login()
        else:
            login_msg.config(fg=RED)
            register_pin_fail(login_msg)
            login_pin.delete(0, "end")

    def do_login_reset(reset_fn):
        wait = pin_wait_left()
        if wait:
            login_msg.config(fg=RED, text=f"Please wait. Try again in {wait} seconds.")
            return
        try:
            code = reset_fn()
        except ValueError as exc:
            if "exactly 4" in str(exc):
                login_msg.config(fg=RED, text="New PIN must be exactly 4 digits.")
            else:
                login_msg.config(fg=RED)
                register_pin_fail(login_msg)
            return
        pin_state["fails"] = 0; pin_state["wait_until"] = 0.0
        login_msg.config(fg=GREEN, text=f"PIN has been reset. New recovery code: {code} - write it on paper.")
        login_rec_box.pack_forget()
        root.after(2500, close_login)

    def try_login_recovery():
        do_login_reset(lambda: db.reset_pin_with_recovery(login_rec.get(), login_new_pin.get()))

    def try_login_samar_reset():
        do_login_reset(lambda: db.reset_pin_with_reset_code(login_reset.get(), login_new_pin.get()))

    login_footer = tk.Frame(login_inner, bg="white")
    tk.Label(login_footer, text="Software by Samar Sunny", bg="white", fg=NAVY,
             font=("Segoe UI", 10, "bold")).pack(pady=(14, 0))
    tk.Label(login_footer, text="To purchase this software, contact:\n"
                               "samar.sunny34@gmail.com \u00b7 03052503676",
             bg="white", fg="#666666", font=("Segoe UI", 10),
             justify="center").pack(pady=(2, 22))

    def show_login_forgot():
        # The expanded reset box (recovery + Samar code) is tall: hide
        # the footer so everything fits on a 1366x768 screen.
        login_footer.pack_forget()
        login_rec_box.pack(pady=(2, 10))

    tk.Button(login_inner, text="Login", bg=NAVY, fg="white", font=("Segoe UI", 14, "bold"),
              command=try_login).pack(pady=(4, 6), ipady=6, ipadx=60)
    tk.Button(login_inner, text="Forgot PIN?", font=("Segoe UI", 11),
              command=show_login_forgot).pack(pady=(0, 4))
    login_footer.pack()
    tk.Button(login_rec_btns, text="Reset PIN With Recovery Code", bg=NAVY, fg="white",
              font=("Segoe UI", 11, "bold"), command=try_login_recovery).pack(pady=4, ipady=4, ipadx=10)
    tk.Button(login_samar_btns, text="Reset PIN With Samar Code", bg=NAVY, fg="white",
              font=("Segoe UI", 11, "bold"), command=try_login_samar_reset).pack(pady=(0, 4), ipady=4, ipadx=10)
    login_reset.bind("<Return>", lambda _e: try_login_samar_reset())
    login_pin.bind("<Return>", try_login)

    # Activation page: shown until this computer's key is entered.
    act_page = tk.Frame(root, bg=GREY_BG)
    act_inner = tk.Frame(act_page, bg="white", bd=1, relief="solid")
    act_inner.place(relx=0.5, rely=0.5, anchor="center", width=480)
    tk.Label(act_inner, text="Billing App for Shops", bg="white", fg=NAVY,
             font=("Segoe UI", 22, "bold")).pack(pady=(26, 2))
    tk.Label(act_inner, text="This computer is not activated yet.", bg="white",
             font=("Segoe UI", 12)).pack()
    tk.Label(act_inner, text="Send this Machine Code to Samar Sunny (03052503676) on WhatsApp and enter the Activation Key you receive.",
             bg="white", fg="#666666", font=("Segoe UI", 11), justify="center").pack(pady=(14, 4))
    tk.Label(act_inner, text=machine_code(), bg="white", fg=NAVY,
             font=("Segoe UI", 20, "bold")).pack(pady=4)
    act_key = tk.Entry(act_inner, font=("Segoe UI", 14, "bold"), width=34, justify="center")
    act_key.pack(ipady=6, pady=(8, 2))
    act_msg = tk.Label(act_inner, text="", bg="white", fg=RED, font=("Segoe UI", 11, "bold"))
    act_msg.pack(pady=4)
    def try_activate(_=None):
        res = store_license(db, act_key.get())
        if res == "expired":
            act_msg.config(text="This key has expired. Please contact Samar Sunny: 03052503676")
        elif res:
            act_page.place_forget()
            if db.pin_is_set():
                login_page.place(relx=0, rely=0, relwidth=1, relheight=1)
                login_page.lift(); login_pin.focus_set()
        else:
            act_msg.config(text="Wrong Activation Key. Check and try again.")
    tk.Button(act_inner, text="Activate", bg=NAVY, fg="white", font=("Segoe UI", 14, "bold"),
              command=try_activate).pack(pady=(4, 6), ipady=6, ipadx=60)
    tk.Label(act_inner, text="Software by Samar Sunny \u00b7 03052503676", bg="white",
             fg="#666666", font=("Segoe UI", 10)).pack(pady=(10, 22))
    act_key.bind("<Return>", try_activate)

    for _page in pages.values():
        compact_buttons(_page)
    refreshers = {"Bill": refresh_bill, "Saved Items": refresh_items, "Old Bills": refresh_old,
                  "Phone Orders": refresh_phone,
                  "Suppliers": refresh_suppliers, "Report": refresh_report, "Settings": refresh_settings}
    refresh_header()
    billno_e.insert(0, db.next_bill_no())
    refresh_bill()
    show("Bill")
    apply_theme()
    _ok, _plan, _exp, _left, _warn = license_status(db)
    if not _ok:
        if _plan:
            act_msg.config(text="Your subscription has ended. Please contact Samar Sunny: 03052503676")
        act_page.place(relx=0, rely=0, relwidth=1, relheight=1)
        act_page.lift(); act_key.focus_set()
    elif db.pin_is_set():
        login_page.place(relx=0, rely=0, relwidth=1, relheight=1)
        login_page.lift()
        login_pin.focus_set()
    # Phone sync server: daemon thread, never blocks the GUI. A busy port
    # (e.g. app already open) only changes the Phone Orders status text.
    if _ok:
        try:
            start_sync_server(DB_PATH)
            sync_state["text"] = "Sync server: On"
        except OSError:
            sync_state["text"] = (f"Sync server: Off — port {SYNC_PORT} is busy. "
                                  "Close the other copy of this app and restart.")
        refresh_phone()
    else:
        sync_state["text"] = "Sync server: Off — activate this computer first."
    if _ok and _left is not None and _warn is not None and _left <= _warn:
        root.after(600, lambda: messagebox.showwarning(
            "Subscription",
            f"Your {_plan} subscription will end in {_left} day(s) on {_exp}. "
            "Please contact Samar Sunny: 03052503676"))
    root.mainloop()


if __name__ == "__main__":
    run_app()
