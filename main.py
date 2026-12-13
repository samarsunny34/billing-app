#!/usr/bin/env python3
"""Billing App for Shops — by Samar Sunny (samar.sunny34@gmail.com, 03052503676).

Single-file desktop app (Tkinter + SQLite, no extra installs).
Pages: Bill, Saved Items, Old Bills, Report, Settings.
"""
import os
import shutil
import sqlite3
import sys
from datetime import date, datetime

APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0])) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "billing_data.db")

NAVY = "#0d47a1"
GREY_BG = "#f0f2f5"
RED = "#c62828"
GREEN = "#2e7d32"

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


class DB:
    def __init__(self, path=DB_PATH):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.init()

    def init(self):
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE,
                stock REAL DEFAULT 0, purchase REAL DEFAULT 0, sale REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS bills(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT, bill_date TEXT,
                client TEXT, phone TEXT, subtotal REAL, discount REAL, previous REAL,
                grand REAL, paid REAL, balance REAL);
            CREATE TABLE IF NOT EXISTS clients(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT COLLATE NOCASE, phone TEXT);
            CREATE TABLE IF NOT EXISTS bill_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bill_id INTEGER, name TEXT,
                qty REAL, price REAL, purchase REAL DEFAULT 0, page INTEGER DEFAULT 1);
            """
        )
        defaults = {
            "shop_name": "My Shop", "shop_phone": "", "shop_address": "",
            "show_purchase": "0", "show_profit": "0", "reduce_stock": "1",
            "low_stock": "20", "next_bill": "1",
        }
        cols = [r[1] for r in c.execute("PRAGMA table_info(bills)")]
        if "client_id" not in cols:
            c.execute("ALTER TABLE bills ADD COLUMN client_id INTEGER")
        for r in c.execute("SELECT id,client,phone FROM bills WHERE client_id IS NULL").fetchall():
            cid = self.find_or_create_client(r["client"] or "", r["phone"] or "", commit=False)
            c.execute("UPDATE bills SET client_id=? WHERE id=?", (cid, r["id"]))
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

    def next_bill_no(self):
        return f"BILL-{int(self.get('next_bill', '1')):06d}"

    def find_client(self, client="", phone=""):
        row = None
        if phone.strip() and phone.strip() not in ("0", "00", "000", "0000"):
            row = self.conn.execute(
                "SELECT * FROM clients WHERE phone=? ORDER BY id LIMIT 1", (phone.strip(),)).fetchone()
        if row is None and client.strip():
            row = self.conn.execute(
                "SELECT * FROM clients WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1",
                (client.strip(),)).fetchone()
        return row

    def find_or_create_client(self, client="", phone="", commit=True):
        row = self.find_client(client, phone)
        if row:
            if phone.strip() and not (row["phone"] or "").strip():
                self.conn.execute("UPDATE clients SET phone=? WHERE id=?", (phone.strip(), row["id"]))
            if commit:
                self.conn.commit()
            return row["id"]
        cur = self.conn.execute("INSERT INTO clients(name,phone) VALUES(?,?)",
                                (client.strip() or "Walk-in Client", phone.strip()))
        if commit:
            self.conn.commit()
        return cur.lastrowid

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

    def save_bill(self, bill_no, bill_date, client, phone, items, discount, previous, paid):
        subtotal, grand, balance = compute_totals(items, discount, previous, paid)
        client_id = self.find_or_create_client(client, phone, commit=False)
        cur = self.conn.execute(
            "INSERT INTO bills(bill_no,bill_date,client,phone,subtotal,discount,previous,grand,paid,balance,client_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (bill_no, bill_date, client, phone, subtotal, discount, previous, grand, paid, balance, client_id),
        )
        bill_id = cur.lastrowid
        for i in items:
            self.conn.execute(
                "INSERT INTO bill_items(bill_id,name,qty,price,purchase,page) VALUES(?,?,?,?,?,?)",
                (bill_id, i["name"], num(i["qty"]), num(i["price"]), num(i.get("purchase", 0)), int(i.get("page", 1))),
            )
            if self.get("reduce_stock", "1") == "1":
                self.conn.execute(
                    "UPDATE items SET stock=stock-? WHERE name=? COLLATE NOCASE",
                    (num(i["qty"]), i["name"]),
                )
        self.conn.commit()
        self.set("next_bill", int(self.get("next_bill", "1")) + 1)
        return bill_id


def make_pdf(path, shop, bill, items):
    """Minimal A5 (half A4) PDF, one page per 20 items. No external libraries."""
    def esc(s):
        return str(s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    pages = [items[i:i + 20] for i in range(0, max(len(items), 1), 20)] or [[]]
    objects = []

    def add(obj):
        objects.append(obj if isinstance(obj, bytes) else obj.encode("latin-1", "replace"))
        return len(objects)

    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_b = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    page_ids = []
    content_ids = []
    for pi, page_items in enumerate(pages):
        lines = []

        def text(x, y, s, size=10, bold=False):
            lines.append(f"BT /{'FB' if bold else 'F'} {size} Tf {x} {y} Td ({esc(s)}) Tj ET")

        def right(x, y, s, size=10, bold=False):
            w = len(str(s)) * size * 0.52
            text(x - w, y, s, size, bold)

        def center(y, s, size=10, bold=False):
            w = len(str(s)) * size * 0.52
            text((420 - w) / 2, y, s, size, bold)

        y = 555
        center(y, shop.get("shop_name", ""), 18, True); y -= 18
        if shop.get("shop_address"):
            center(y, shop["shop_address"], 10); y -= 14
        if shop.get("shop_phone"):
            center(y, f"Phone: {shop['shop_phone']}", 10); y -= 14
        lines.append(f"0.05 0.28 0.63 RG 2 w 36 {y} m 384 {y} l S"); y -= 20
        text(36, y, f"Bill No: {bill['bill_no']}" + (f"  (Page {pi+1})" if len(pages) > 1 else ""), 10, True)
        right(384, y, f"Date: {bill['bill_date']}", 10, True); y -= 16
        text(36, y, f"Client: {bill['client']}", 10)
        right(384, y, f"Phone: {bill['phone']}", 10); y -= 22
        text(36, y, "Item", 10, True); text(240, y, "Qty", 10, True)
        text(300, y, "Price", 10, True); right(384, y, "Total", 10, True); y -= 8
        lines.append(f"0.7 g 36 {y} m 384 {y} l S"); y -= 16
        for i in page_items:
            text(36, y, str(i["name"])[:34], 10)
            text(240, y, money(i["qty"]), 10)
            text(300, y, money(i["price"]), 10)
            right(384, y, money(num(i["qty"]) * num(i["price"])), 10)
            y -= 15
        if pi == len(pages) - 1:
            y -= 6
            lines.append(f"0.7 g 36 {y} m 384 {y} l S"); y -= 18
            for label, val in [("Subtotal", f"{money(bill['subtotal'])} PKR"),
                               ("Discount", f"- {money(bill['discount'])} PKR"),
                               ("Previous Balance", f"+ {money(bill['previous'])} PKR")]:
                text(220, y, label, 10); right(384, y, val, 10); y -= 16
            text(220, y, "Grand Total", 12, True); right(384, y, f"{money(bill['grand'])} PKR", 12, True); y -= 18
            text(220, y, "Amount Paid", 10); right(384, y, f"{money(bill['paid'])} PKR", 10); y -= 16
            text(220, y, "Balance Remaining", 11, True); right(384, y, f"{money(bill['balance'])} PKR", 11, True); y -= 30
            center(y, "Thank you for shopping with us!", 10); y -= 15
            center(y, "Software by Samar Sunny - 03052503676", 8)
        stream = "\n".join(lines).encode("latin-1", "replace")
        cid = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        content_ids.append(cid)
        page_ids.append(None)
    pages_id = len(objects) + len(pages) + 1
    for idx, cid in enumerate(content_ids):
        pid = add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 420 595] "
            f"/Contents {cid} 0 R /Resources << /Font << /F {font} 0 R /FB {font_b} 0 R >> >> >>"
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


def run_app():
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    db = DB()
    root = tk.Tk()
    root.title("Billing App for Shops — by Samar Sunny")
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
    style.configure("Treeview", font=("Segoe UI", 11), rowheight=24)
    style.configure("Treeview.Heading", font=("Segoe UI", 11, "bold"))
    style.configure("TButton", font=("Segoe UI", 11), padding=6)
    style.configure("Primary.TButton", font=("Segoe UI", 11, "bold"))

    header = tk.Frame(root, bg=NAVY)
    header.pack(fill="x")
    shop_title = tk.Label(header, text="", bg=NAVY, fg="white", font=("Segoe UI", 17, "bold"))
    shop_title.pack(side="left", padx=16, pady=5)
    shop_phone_lbl = tk.Label(header, text="", bg=NAVY, fg="white", font=("Segoe UI", 11))
    shop_phone_lbl.pack(side="right", padx=16)

    nav = tk.Frame(root, bg=GREY_BG)
    nav.pack(fill="x", padx=12, pady=(10, 4))
    pages = {}
    nav_btns = {}
    content = tk.Frame(root, bg=GREY_BG)
    content.pack(fill="both", expand=True, padx=12, pady=6)

    def refresh_header():
        shop_title.config(text=db.get("shop_name", "My Shop"))
        phone = db.get("shop_phone", "")
        shop_phone_lbl.config(text=f"Shop Phone: {phone}  ·  Saved once" if phone else "")

    def show(name):
        for p in pages.values():
            p.pack_forget()
        pages[name].pack(fill="both", expand=True)
        for n, b in nav_btns.items():
            b.config(bg=NAVY if n == name else "white", fg="white" if n == name else "black")
        refreshers.get(name, lambda: None)()

    for name in ["Bill", "Saved Items", "Old Bills", "Report", "Settings"]:
        b = tk.Button(nav, text=name, font=("Segoe UI", 12, "bold"), relief="solid", bd=1,
                      command=lambda n=name: show(n))
        b.pack(side="left", expand=True, fill="x", padx=3)
        nav_btns[name] = b
        pages[name] = tk.Frame(content, bg=GREY_BG)

    def field(parent, label, width=18):
        f = tk.Frame(parent, bg=GREY_BG)
        tk.Label(f, text=label, bg=GREY_BG, font=("Segoe UI", 11, "bold")).pack()
        e = tk.Entry(f, font=("Segoe UI", 12), width=width)
        e.pack(fill="x", ipady=3)
        return f, e

    def tree(parent, cols, widths):
        rows = max(3, min(10, (root.winfo_screenheight() - 780) // 26))
        t = ttk.Treeview(parent, columns=cols, show="headings", height=rows)
        for c, w in zip(cols, widths):
            t.heading(c, text=c)
            t.column(c, width=w, anchor="center" if c != cols[0] else "w")
        sb = ttk.Scrollbar(parent, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return t

    # ---------------- Bill page ----------------
    bill_page = pages["Bill"]
    row = tk.Frame(bill_page, bg=GREY_BG); row.pack(fill="x")
    f, client_e = field(row, "Client Name"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, phone_e = field(row, "Client Phone"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, billno_e = field(row, "Bill Number"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, billdate_e = field(row, "Bill Date"); f.pack(side="left", expand=True, fill="x", padx=3)
    billdate_e.insert(0, date.today().strftime("%d %b %Y"))

    client_id_lbl = tk.Label(bill_page, text="", bg=GREY_BG, fg=NAVY, font=("Segoe UI", 10, "bold"))
    client_id_lbl.pack(anchor="w", padx=4)
    row = tk.Frame(bill_page, bg=GREY_BG); row.pack(fill="x", pady=(2, 4))
    f = tk.Frame(row, bg=GREY_BG)
    tk.Label(f, text="Item Name", bg=GREY_BG, font=("Segoe UI", 11, "bold")).pack()
    item_e = ttk.Combobox(f, font=("Segoe UI", 12))
    item_e.pack(fill="x", ipady=3)
    f.pack(side="left", expand=True, fill="x", padx=3)
    f, qty_e = field(row, "Qty"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, price_e = field(row, "Price (PKR)"); f.pack(side="left", expand=True, fill="x", padx=3)
    add_btn = tk.Button(row, text="+ Add Item", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"))
    add_btn.pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=14)

    tf_bill = tk.Frame(bill_page, bg=GREY_BG); tf_bill.pack(fill="both", expand=True, pady=4)
    bill_tree = tree(tf_bill, ["Item Name", "Quantity", "Price (PKR)", "Total (PKR)", "Page"], [520, 180, 180, 200, 90])

    summary = tk.Frame(bill_page, bg="white", bd=1, relief="solid")
    summary.pack(fill="x", pady=6)
    sum_vars = {}
    for label in ["Subtotal", "Discount", "Previous Balance", "Grand Total Payable", "Amount Paid", "Balance Remaining"]:
        f = tk.Frame(summary, bg="white"); f.pack(side="left", expand=True, fill="x", padx=6, pady=6)
        tk.Label(f, text=label, bg="white", font=("Segoe UI", 10, "bold")).pack()
        if label in ("Discount", "Previous Balance", "Amount Paid"):
            e = tk.Entry(f, font=("Segoe UI", 12, "bold"), justify="center"); e.insert(0, "0"); e.pack(fill="x", ipady=4)
            sum_vars[label] = e
        else:
            v = tk.StringVar(value="0 PKR")
            tk.Label(f, textvariable=v, bg="white", font=("Segoe UI", 12, "bold"),
                     fg=RED if label == "Balance Remaining" else NAVY).pack(ipady=4)
            sum_vars[label] = v

    bill_items = []
    state = {"page": 1, "saved_id": None}

    def bill_totals():
        return compute_totals(bill_items, num(sum_vars["Discount"].get()),
                              num(sum_vars["Previous Balance"].get()), num(sum_vars["Amount Paid"].get()))

    def refresh_bill():
        bill_tree.delete(*bill_tree.get_children())
        for i in bill_items:
            bill_tree.insert("", "end", values=(i["name"], money(i["qty"]), money(i["price"]),
                                                money(num(i["qty"]) * num(i["price"])), i["page"]))
        sub, grand, bal = bill_totals()
        sum_vars["Subtotal"].set(f"{money(sub)} PKR")
        sum_vars["Grand Total Payable"].set(f"{money(grand)} PKR")
        sum_vars["Balance Remaining"].set(f"{money(bal)} PKR")
        names = [r["name"] for r in db.conn.execute("SELECT name FROM items ORDER BY name")]
        item_e["values"] = names

    def fill_price(_=None):
        row = db.conn.execute("SELECT sale FROM items WHERE name=? COLLATE NOCASE", (item_e.get().strip(),)).fetchone()
        if row:
            price_e.delete(0, "end"); price_e.insert(0, money(row["sale"]))

    def add_item(_=None):
        name, qty, price = item_e.get().strip(), num(qty_e.get()), num(price_e.get())
        if not name or qty <= 0:
            messagebox.showwarning("Add Item", "Write item name and quantity first.")
            return
        saved = db.conn.execute("SELECT purchase FROM items WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        bill_items.append({"name": name, "qty": qty, "price": price,
                           "purchase": saved["purchase"] if saved else 0, "page": state["page"]})
        item_e.delete(0, "end"); qty_e.delete(0, "end"); price_e.delete(0, "end")
        refresh_bill(); item_e.focus_set()

    add_btn.config(command=add_item)
    item_e.bind("<<ComboboxSelected>>", fill_price)
    item_e.bind("<FocusOut>", fill_price)
    for e in (item_e, qty_e, price_e):
        e.bind("<Return>", add_item)
    for label in ("Discount", "Previous Balance", "Amount Paid"):
        sum_vars[label].bind("<KeyRelease>", lambda _e: refresh_bill())

    def auto_previous(_=None):
        bal = db.previous_balance(client_e.get(), phone_e.get())
        crow = db.find_client(client_e.get(), phone_e.get())
        client_id_lbl.config(text=f"Client ID: {db.client_code(crow['id'])}" if crow else "New client - ID will be created on save")
        sum_vars["Previous Balance"].delete(0, "end")
        sum_vars["Previous Balance"].insert(0, money(bal))
        refresh_bill()

    client_e.bind("<FocusOut>", auto_previous)
    phone_e.bind("<FocusOut>", auto_previous)

    def delete_selected(_=None):
        sel = bill_tree.selection()
        if sel:
            idx = bill_tree.index(sel[0])
            del bill_items[idx]
            refresh_bill()

    bill_tree.bind("<Delete>", delete_selected)
    bill_tree.bind("<Double-1>", delete_selected)

    def current_bill_dict():
        sub, grand, bal = bill_totals()
        return {"bill_no": billno_e.get().strip() or db.next_bill_no(), "bill_date": billdate_e.get().strip(),
                "client": client_e.get().strip(), "phone": phone_e.get().strip(), "subtotal": sub,
                "discount": num(sum_vars["Discount"].get()), "previous": num(sum_vars["Previous Balance"].get()),
                "grand": grand, "paid": num(sum_vars["Amount Paid"].get()), "balance": bal}

    def clear_bill():
        bill_items.clear(); state["page"] = 1; state["saved_id"] = None
        for e in (client_e, phone_e, item_e, qty_e, price_e):
            e.delete(0, "end")
        billno_e.delete(0, "end"); billno_e.insert(0, db.next_bill_no())
        billdate_e.delete(0, "end"); billdate_e.insert(0, date.today().strftime("%d %b %Y"))
        for label in ("Discount", "Previous Balance", "Amount Paid"):
            sum_vars[label].delete(0, "end"); sum_vars[label].insert(0, "0")
        refresh_bill()

    def save_bill():
        if not bill_items:
            messagebox.showwarning("Save Bill", "Add at least one item first.")
            return None
        b = current_bill_dict()
        bid = db.save_bill(b["bill_no"], b["bill_date"], b["client"], b["phone"], bill_items,
                           b["discount"], b["previous"], b["paid"])
        state["saved_id"] = bid
        messagebox.showinfo("Saved", f"Bill {b['bill_no']} saved.")
        clear_bill()
        return bid

    def print_bill(items=None, bill=None):
        items = bill_items if items is None else items
        bill = current_bill_dict() if bill is None else bill
        if not items:
            messagebox.showwarning("Print", "Add at least one item first.")
            return
        shop = {"shop_name": db.get("shop_name"), "shop_phone": db.get("shop_phone"),
                "shop_address": db.get("shop_address")}
        path = os.path.join(APP_DIR, f"{bill['bill_no']}.pdf")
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
        messagebox.showinfo("Print Half A4 (A5)", f"Bill PDF created:\n{path}\n\nPrint it with paper size A5 (half of A4).")

    btns = tk.Frame(bill_page, bg=GREY_BG); btns.pack(fill="x", pady=4)
    tk.Button(btns, text="Save Bill", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=save_bill).pack(side="left", padx=3, ipady=4, ipadx=16)
    tk.Button(btns, text="Print Half A4 (A5)", font=("Segoe UI", 12),
              command=lambda: print_bill()).pack(side="left", padx=3, ipady=4, ipadx=10)
    tk.Button(btns, text="Delete Selected Item", font=("Segoe UI", 12),
              command=delete_selected).pack(side="left", padx=3, ipady=4, ipadx=10)
    tk.Button(btns, text="New Bill", font=("Segoe UI", 12),
              command=clear_bill).pack(side="left", padx=3, ipady=4, ipadx=10)
    page_lbl = tk.Label(btns, text="Page 1", bg=GREY_BG, font=("Segoe UI", 11, "bold"))
    page_lbl.pack(side="right", padx=8)

    def add_page():
        state["page"] += 1
        page_lbl.config(text=f"Page {state['page']}")
        item_e.focus_set()

    tk.Button(btns, text="+ Add Page", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=add_page).pack(side="right", padx=3, ipady=4, ipadx=16)

    # ---------------- Saved Items page ----------------
    items_page = pages["Saved Items"]
    row = tk.Frame(items_page, bg=GREY_BG); row.pack(fill="x")
    f, s_name = field(row, "Item Name"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, s_stock = field(row, "Qty in Stock"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, s_purchase = field(row, "Purchase Price (PKR)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, s_sale = field(row, "Sale Price (PKR)"); f.pack(side="left", expand=True, fill="x", padx=3)
    row = tk.Frame(items_page, bg=GREY_BG); row.pack(fill="x", pady=4)
    f, s_search = field(row, "Search Item"); f.pack(side="left", expand=True, fill="x", padx=3)
    alert_lbl = tk.Label(items_page, text="", bg="#ffebee", fg=RED, font=("Segoe UI", 11, "bold"), anchor="w")
    tf_items = tk.Frame(items_page, bg=GREY_BG); tf_items.pack(fill="both", expand=True)
    items_tree = None

    def refresh_items():
        nonlocal items_tree
        for w in tf_items.winfo_children():
            w.destroy()
        cols = ["Item Name", "Qty in Stock"]
        widths = [520, 220]
        if db.get("show_purchase") == "1":
            cols.append("Purchase Price"); widths.append(220)
        cols.append("Sale Price (PKR)"); widths.append(220)
        if db.get("show_profit") == "1":
            cols.append("Profit / Item"); widths.append(200)
        items_tree = tree(tf_items, cols, widths)
        items_tree.tag_configure("low", background="#ffebee", foreground=RED)
        q = s_search.get().strip()
        rows = db.conn.execute(
            "SELECT * FROM items WHERE name LIKE ? ORDER BY name", (f"%{q}%",)).fetchall()
        threshold = num(db.get("low_stock", "20"))
        low = []
        for r in rows:
            vals = [r["name"], money(r["stock"])]
            if db.get("show_purchase") == "1":
                vals.append(money(r["purchase"]))
            vals.append(money(r["sale"]))
            if db.get("show_profit") == "1":
                vals.append(money(r["sale"] - r["purchase"]))
            is_low = r["stock"] <= threshold
            if is_low:
                low.append(f"{r['name']} ({money(r['stock'])} left)")
            items_tree.insert("", "end", iid=str(r["id"]), values=vals, tags=("low",) if is_low else ())
        if low:
            alert_lbl.config(text="Low Stock Alert:  " + "   ·   ".join(low))
            alert_lbl.pack(fill="x", pady=(0, 6), before=tf_items)
        else:
            alert_lbl.pack_forget()
        items_tree.bind("<<TreeviewSelect>>", load_selected_item)
        items_tree.bind("<Delete>", lambda _e: delete_item())

    def load_selected_item(_=None):
        sel = items_tree.selection() if items_tree else []
        if not sel:
            return
        r = db.conn.execute("SELECT * FROM items WHERE id=?", (sel[0],)).fetchone()
        if r:
            for e, v in [(s_name, r["name"]), (s_stock, money(r["stock"])),
                         (s_purchase, money(r["purchase"])), (s_sale, money(r["sale"]))]:
                e.delete(0, "end"); e.insert(0, v)

    def save_item(update=False):
        name = s_name.get().strip()
        if not name:
            messagebox.showwarning("Saved Items", "Write item name first.")
            return
        vals = (name, num(s_stock.get()), num(s_purchase.get()), num(s_sale.get()))
        try:
            if update:
                sel = items_tree.selection()
                if not sel:
                    messagebox.showwarning("Saved Items", "Select an item from the list first.")
                    return
                db.conn.execute("UPDATE items SET name=?,stock=?,purchase=?,sale=? WHERE id=?",
                                vals + (sel[0],))
            else:
                db.conn.execute("INSERT INTO items(name,stock,purchase,sale) VALUES(?,?,?,?)", vals)
            db.conn.commit()
        except sqlite3.IntegrityError:
            messagebox.showwarning("Saved Items", "This item name already exists. Use Update Selected Item.")
            return
        for e in (s_name, s_stock, s_purchase, s_sale):
            e.delete(0, "end")
        refresh_items(); refresh_bill(); s_name.focus_set()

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
    s_search.bind("<KeyRelease>", lambda _e: refresh_items())
    for e in (s_name, s_stock, s_purchase, s_sale):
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
    row = tk.Frame(old_page, bg=GREY_BG); row.pack(fill="x")
    f, o_search = field(row, "Search Client / Phone"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, o_billno = field(row, "Bill Number"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, o_from = field(row, "From Date (YYYY-MM-DD)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, o_to = field(row, "To Date (YYYY-MM-DD)"); f.pack(side="left", expand=True, fill="x", padx=3)
    tf_old = tk.Frame(old_page, bg=GREY_BG); tf_old.pack(fill="both", expand=True, pady=8)
    old_tree = tree(tf_old, ["Bill No", "Date", "Client ID", "Client Name", "Phone", "Grand Total", "Paid", "Balance"],
                    [150, 130, 110, 240, 180, 160, 140, 140])
    old_tree.tag_configure("due", foreground=RED)
    pending_lbl = tk.Label(old_page, text="", bg=GREY_BG, fg=RED, font=("Segoe UI", 12, "bold"))
    pending_lbl.pack(anchor="e")

    def refresh_old():
        old_tree.delete(*old_tree.get_children())
        q, bn = o_search.get().strip(), o_billno.get().strip()
        frm, to = o_from.get().strip(), o_to.get().strip()
        rows = db.conn.execute(
            "SELECT * FROM bills WHERE (client LIKE ? OR phone LIKE ? OR CAST(client_id AS TEXT) LIKE ?) AND bill_no LIKE ? ORDER BY id DESC",
            (f"%{q}%", f"%{q}%", f"%{q.lstrip('Cc-')}%", f"%{bn}%")).fetchall()
        if frm or to:
            rows = [r for r in rows if (not frm or bill_date_iso(r["bill_date"]) >= frm)
                    and (not to or bill_date_iso(r["bill_date"]) <= to)]
        total_pending = 0
        for r in rows:
            total_pending += max(r["balance"], 0)
            old_tree.insert("", "end", iid=str(r["id"]),
                            values=(r["bill_no"], r["bill_date"], db.client_code(r["client_id"]), r["client"], r["phone"],
                                    money(r["grand"]), money(r["paid"]),
                                    money(r["balance"]) if r["balance"] else "—"),
                            tags=("due",) if r["balance"] > 0 else ())
        pending_lbl.config(text=f"Total pending: {money(total_pending)} PKR")

    o_search.bind("<KeyRelease>", lambda _e: refresh_old())
    o_billno.bind("<KeyRelease>", lambda _e: refresh_old())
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

    btns = tk.Frame(old_page, bg=GREY_BG); btns.pack(fill="x", pady=6)
    tk.Button(btns, text="Open Selected Bill", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=open_old).pack(side="left", padx=3, ipady=4, ipadx=12)
    def client_balances():
        win = tk.Toplevel(root)
        win.title("Client Balances - Total Remaining Per Client")
        win.geometry("760x460")
        cols = ["Client ID", "Client Name", "Phone", "Total Bills", "Total Remaining (PKR)"]
        t = ttk.Treeview(win, columns=cols, show="headings", height=14)
        for c, w in zip(cols, [110, 240, 180, 110, 200]):
            t.heading(c, text=c); t.column(c, width=w, anchor="center" if c != "Client Name" else "w")
        t.tag_configure("due", foreground=RED)
        rows = db.conn.execute(
            "SELECT c.id, c.name, c.phone, COUNT(b.id) AS n,"
            " (SELECT balance FROM bills WHERE client_id=c.id ORDER BY id DESC LIMIT 1) AS remaining"
            " FROM clients c LEFT JOIN bills b ON b.client_id=c.id GROUP BY c.id ORDER BY remaining DESC").fetchall()
        for r in rows:
            rem = r["remaining"] or 0
            t.insert("", "end", values=(db.client_code(r["id"]), r["name"], r["phone"] or "",
                                         r["n"], money(rem)), tags=("due",) if rem > 0 else ())
        t.pack(fill="both", expand=True, padx=10, pady=10)
        tk.Label(win, text="Double-click a client to see only that client's bills.",
                 font=("Segoe UI", 10)).pack(pady=(0, 10))
        def pick(_e):
            sel = t.selection()
            if sel:
                vals = t.item(sel[0], "values")
                o_search.delete(0, "end"); o_search.insert(0, vals[1])
                refresh_old(); win.destroy()
        t.bind("<Double-1>", pick)

    tk.Button(btns, text="Client Balances", font=("Segoe UI", 12, "bold"),
              command=client_balances).pack(side="left", padx=3, ipady=4, ipadx=12)
    tk.Button(btns, text="Reprint Bill", font=("Segoe UI", 12),
              command=lambda: (lambda bi: print_bill(bi[1], bi[0]) if bi[0] else None)(selected_bill())
              ).pack(side="left", padx=3, ipady=4, ipadx=12)

    # ---------------- Report page ----------------
    report_page = pages["Report"]
    row = tk.Frame(report_page, bg=GREY_BG); row.pack(fill="x")
    f, r_from = field(row, "From Date (YYYY-MM-DD)"); f.pack(side="left", expand=True, fill="x", padx=3)
    f, r_to = field(row, "To Date (YYYY-MM-DD)"); f.pack(side="left", expand=True, fill="x", padx=3)
    r_from.insert(0, date.today().replace(day=1).isoformat())
    r_to.insert(0, date.today().isoformat())
    cards = tk.Frame(report_page, bg=GREY_BG); cards.pack(fill="x", pady=6)
    card_vars = {}
    for i, label in enumerate(["Total Sale", "Total Profit", "Cash Received", "Balance Pending", "Total Bills", "Items Sold"]):
        f = tk.Frame(cards, bg="white", bd=1, relief="solid")
        f.grid(row=i // 3, column=i % 3, sticky="nsew", padx=5, pady=5)
        tk.Label(f, text=label, bg="white", fg="#666666", font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(8, 0))
        v = tk.StringVar(value="0")
        tk.Label(f, textvariable=v, bg="white", fg=NAVY, font=("Segoe UI", 15, "bold")).pack(anchor="w", padx=12, pady=(0, 6))
        card_vars[label] = v
    for c in range(3):
        cards.columnconfigure(c, weight=1)
    tk.Label(report_page, text="Top Selling Items", bg=GREY_BG, font=("Segoe UI", 14, "bold")).pack(anchor="w")
    tf_report = tk.Frame(report_page, bg=GREY_BG); tf_report.pack(fill="both", expand=True, pady=6)
    report_tree = tree(tf_report, ["Item Name", "Qty Sold", "Sale Amount", "Profit"], [520, 220, 260, 260])

    def bill_date_iso(s):
        for fmt in ("%d %b %Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(s.strip(), fmt).date().isoformat()
            except ValueError:
                continue
        return s

    def refresh_report():
        frm, to = r_from.get().strip(), r_to.get().strip()
        bills = [dict(r) for r in db.conn.execute("SELECT * FROM bills")
                 if frm <= bill_date_iso(r["bill_date"]) <= to]
        ids = [b["id"] for b in bills]
        items = []
        if ids:
            marks = ",".join("?" * len(ids))
            items = [dict(r) for r in db.conn.execute(
                f"SELECT * FROM bill_items WHERE bill_id IN ({marks})", ids)]
        profit = sum((i["price"] - i["purchase"]) * i["qty"] for i in items)
        card_vars["Total Sale"].set(f"{money(sum(b['grand'] - b['previous'] + b['discount'] for b in bills))} PKR")
        card_vars["Total Profit"].set(f"{money(profit)} PKR" if db.get("show_profit") == "1" else "Hidden")
        card_vars["Cash Received"].set(f"{money(sum(b['paid'] for b in bills))} PKR")
        card_vars["Balance Pending"].set(f"{money(sum(max(b['balance'], 0) for b in bills))} PKR")
        card_vars["Total Bills"].set(str(len(bills)))
        card_vars["Items Sold"].set(money(sum(i["qty"] for i in items)))
        report_tree.delete(*report_tree.get_children())
        agg = {}
        for i in items:
            a = agg.setdefault(i["name"], [0, 0, 0])
            a[0] += i["qty"]; a[1] += i["qty"] * i["price"]; a[2] += (i["price"] - i["purchase"]) * i["qty"]
        for name, a in sorted(agg.items(), key=lambda kv: -kv[1][0])[:15]:
            report_tree.insert("", "end", values=(name, money(a[0]), money(a[1]),
                                                  money(a[2]) if db.get("show_profit") == "1" else "—"))

    tk.Button(row, text="Show Report", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=refresh_report).pack(side="left", padx=3, pady=(18, 0), ipady=4, ipadx=14)

    # ---------------- Settings page ----------------
    set_page = pages["Settings"]
    left = tk.Frame(set_page, bg=GREY_BG); left.pack(side="left", fill="both", expand=True)
    right = tk.Frame(set_page, bg="white", bd=1, relief="solid")
    right.pack(side="right", anchor="n", padx=12, pady=8, ipadx=16, ipady=12)
    tk.Label(right, text="Software by", bg="white", fg="#666666", font=("Segoe UI", 11, "bold")).pack(anchor="w")
    tk.Label(right, text="Samar Sunny", bg="white", fg=NAVY, font=("Segoe UI", 22, "bold")).pack(anchor="w", pady=4)
    tk.Label(right, text="To purchase this software, contact:", bg="white", font=("Segoe UI", 11)).pack(anchor="w", pady=(10, 4))
    tk.Label(right, text="samar.sunny34@gmail.com", bg="white", font=("Segoe UI", 12, "bold")).pack(anchor="w")
    tk.Label(right, text="03052503676", bg="white", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=4)
    tk.Label(right, text="Billing App for Shops", bg="white", fg="#666666", font=("Segoe UI", 11)).pack(anchor="w", pady=(10, 0))

    set_entries = {}
    for label, key in [("Shop Name", "shop_name"), ("Shop Phone", "shop_phone"), ("Shop Address", "shop_address")]:
        tk.Label(left, text=label, bg=GREY_BG, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(6, 1))
        e = tk.Entry(left, font=("Segoe UI", 11), width=52); e.pack(anchor="w", ipady=3)
        set_entries[key] = e
    toggles = {}
    for label, desc, key in [
        ("Show Purchase Price on Product Page", "OFF hides the whole purchase price column on Saved Items page", "show_purchase"),
        ("Show Profit on Product Page", "OFF hides the whole profit column on Saved Items page", "show_profit"),
        ("Reduce Stock on Save Bill", "Stock quantity decreases automatically when bill is saved", "reduce_stock"),
    ]:
        v = tk.BooleanVar()
        tk.Checkbutton(left, text=label, variable=v, bg=GREY_BG,
                       font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(8, 0))
        tk.Label(left, text=desc, bg=GREY_BG, fg="#666666", font=("Segoe UI", 10)).pack(anchor="w", padx=24)
        toggles[key] = v
    tk.Label(left, text="Low Stock Alert When Qty Is Or Less", bg=GREY_BG,
             font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(8, 1))
    low_e = tk.Entry(left, font=("Segoe UI", 11), width=16); low_e.pack(anchor="w", ipady=3)

    def refresh_settings():
        for key, e in set_entries.items():
            e.delete(0, "end"); e.insert(0, db.get(key))
        for key, v in toggles.items():
            v.set(db.get(key) == "1")
        low_e.delete(0, "end"); low_e.insert(0, db.get("low_stock", "20"))

    def save_settings():
        for key, e in set_entries.items():
            db.set(key, e.get().strip())
        for key, v in toggles.items():
            db.set(key, "1" if v.get() else "0")
        db.set("low_stock", str(int(num(low_e.get(), 20))))
        refresh_header(); refresh_items()
        messagebox.showinfo("Settings", "Settings saved.")

    def load_sample():
        for name, stock, purchase, sale in SAMPLE_ITEMS:
            db.conn.execute("INSERT OR IGNORE INTO items(name,stock,purchase,sale) VALUES(?,?,?,?)",
                            (name, stock, purchase, sale))
        db.conn.commit(); refresh_items(); refresh_bill()
        messagebox.showinfo("Sample Items", "Sample items loaded. Delete them anytime from Saved Items.")

    btns = tk.Frame(left, bg=GREY_BG); btns.pack(anchor="w", pady=10)
    tk.Button(btns, text="Save Settings", bg=NAVY, fg="white", font=("Segoe UI", 12, "bold"),
              command=save_settings).pack(side="left", padx=3, ipady=4, ipadx=14)
    tk.Button(btns, text="Backup Data", bg=GREEN, fg="white", font=("Segoe UI", 12, "bold"),
              command=backup).pack(side="left", padx=3, ipady=4, ipadx=14)
    tk.Button(btns, text="Load Sample Items", font=("Segoe UI", 12),
              command=load_sample).pack(side="left", padx=3, ipady=4, ipadx=10)

    refreshers = {"Bill": refresh_bill, "Saved Items": refresh_items, "Old Bills": refresh_old,
                  "Report": refresh_report, "Settings": refresh_settings}
    refresh_header()
    billno_e.insert(0, db.next_bill_no())
    refresh_bill()
    show("Bill")
    root.mainloop()


if __name__ == "__main__":
    run_app()
