import os, tempfile
from main import DB, compute_totals, latest_pending, make_pdf

def test_totals():
    items=[{"name":"Sugar","qty":2,"price":120},{"name":"Tea","qty":1,"price":450}]
    assert compute_totals(items,100,500,2000)==(690,1090,-910)

def test_previous_balance_and_stock():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.conn.execute("INSERT INTO items(name,stock,purchase,sale) VALUES('Sugar 1kg',100,100,120)")
        db.conn.commit()
        db.save_bill("BILL-000001","13 Dec 2026","Ahmed Ali","0300",
                     [{"name":"Sugar 1kg","qty":2,"price":120,"purchase":100,"page":1}],0,500,200)
        assert db.previous_balance("Ahmed Ali","0300")==540
        assert db.conn.execute("SELECT stock FROM items").fetchone()[0]==98
        assert db.next_bill_no()=="BILL-000002"
        db.conn.close()

def test_pdf():
    with tempfile.TemporaryDirectory() as d:
        p=os.path.join(d,"bill.pdf")
        make_pdf(p,{"shop_name":"Test Shop","shop_phone":"123","shop_address":"Okara"},
                 {"bill_no":"BILL-1","bill_date":"13 Dec 2026","client":"Ahmed","phone":"0300",
                  "subtotal":240,"discount":0,"previous":0,"grand":240,"paid":240,"balance":0},
                 [{"name":"Sugar","qty":2,"price":120}])
        with open(p,"rb") as fh:
            assert fh.read(4)==b"%PDF"

def test_same_name_different_phone_are_separate_clients():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        item=[{"name":"Sugar","qty":1,"price":100}]
        db.save_bill("BILL-000001","13 Dec 2026","Ahmed","03001111111",item,0,0,0)
        db.save_bill("BILL-000002","14 Dec 2026","Ahmed","03212222222",item,0,0,0)
        clients=db.conn.execute("SELECT id,phone FROM clients ORDER BY id").fetchall()
        assert [(c[0],c[1]) for c in clients]==[(1,"03001111111"),(2,"03212222222")]
        assert db.previous_balance("Ahmed","03212222222")==100
        db.conn.close()

def test_latest_pending_counts_each_client_once():
    bills=[{"id":1,"client_id":1,"client":"Ahmed","phone":"0300","balance":100},
           {"id":2,"client_id":1,"client":"Ahmed","phone":"0300","balance":200},
           {"id":3,"client_id":2,"client":"Bilal","phone":"0321","balance":50}]
    assert latest_pending(bills)==250

import sqlite3
import pytest
from main import (add_scanned_item, looks_like_barcode, normalize_barcode,
                  pin_lockout_seconds, purchase_price_visible, report_profit,
                  valid_pin, machine_code, activation_key_for,
                  subscription_key_for, parse_license_key,
                  pin_reset_code_for, pin_reset_code_ok)

def test_barcode_lookup_search_and_duplicate_blocked():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("Soap Lifebuoy",1500,48,60,barcode="8964001234567")
        db.add_item("Loose Sugar",100,100,120)  # no barcode is fine
        db.add_item("Loose Rice",100,175,210)   # second empty barcode also fine
        assert db.find_item_by_barcode("8964001234567")["name"]=="Soap Lifebuoy"
        assert db.find_item_by_barcode(" 8964001234567 ")["sale"]==60
        assert [r["name"] for r in db.search_items("8964001234567")]==["Soap Lifebuoy"]
        assert [r["name"] for r in db.search_items("soap")]==["Soap Lifebuoy"]
        with pytest.raises(ValueError, match="already saved for 'Soap Lifebuoy'"):
            db.add_item("Other Soap",10,40,50,barcode="8964001234567")
        # updating the same item keeping its barcode is allowed
        row=db.find_item_by_barcode("8964001234567")
        db.update_item(row["id"],"Soap Lifebuoy",1400,48,65,barcode="8964001234567")
        assert db.find_item_by_barcode("8964001234567")["sale"]==65
        db.conn.close()

def test_repeat_scan_increments_qty_not_duplicate_line():
    saved={"name":"Soap Lifebuoy","sale":60,"purchase":48}
    bill=[]
    line,new=add_scanned_item(bill,saved)
    assert new and line["qty"]==1 and line["price"]==60
    line,new=add_scanned_item(bill,saved)
    assert not new and len(bill)==1 and bill[0]["qty"]==2
    add_scanned_item(bill,{"name":"Tea","sale":450,"purchase":380})
    assert len(bill)==2

def test_unknown_barcode_then_saved_and_scannable():
    assert looks_like_barcode("8964001234567")
    assert not looks_like_barcode("Sugar 1kg")
    assert normalize_barcode(" 8964 0012 ")=="89640012"
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        assert db.find_item_by_barcode("8964009999999") is None  # unknown scan
        # inline flow: name+price entered, saved with that barcode, billed
        db.add_item("New Biscuits",0,0,100,barcode="8964009999999")
        saved=db.find_item_by_barcode("8964009999999")
        bill=[]; add_scanned_item(bill,dict(saved))
        assert bill[0]=={"name":"New Biscuits","qty":1,"price":100.0,"purchase":0.0,"page":1,"unit":"Pcs"}
        db.conn.close()

def test_old_db_without_barcode_migrates_without_data_loss():
    with tempfile.TemporaryDirectory() as d:
        p=os.path.join(d,"billing_data.db")
        c=sqlite3.connect(p)
        c.executescript("""
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE items(id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE COLLATE NOCASE, stock REAL DEFAULT 0,
                purchase REAL DEFAULT 0, sale REAL DEFAULT 0);
            CREATE TABLE bills(id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT,
                bill_date TEXT, client TEXT, phone TEXT, subtotal REAL, discount REAL,
                previous REAL, grand REAL, paid REAL, balance REAL);
            INSERT INTO items(name,stock,purchase,sale) VALUES('Sugar 1kg',50,100,120);
            INSERT INTO bills(bill_no,bill_date,client,phone,subtotal,discount,previous,grand,paid,balance)
                VALUES('BILL-000001','13 Dec 2026','Ahmed','0300',240,0,0,240,100,140);
        """); c.commit(); c.close()
        db=DB(p)  # opening with new code upgrades in place
        cols=[r[1] for r in db.conn.execute("PRAGMA table_info(items)")]
        assert "barcode" in cols
        assert db.conn.execute("SELECT name,stock,barcode FROM items").fetchone()[:]==("Sugar 1kg",50.0,"")
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0]==1
        db.add_item("Soap",10,48,60,barcode="1234567890123")
        assert db.find_item_by_barcode("1234567890123")["name"]=="Soap"
        db.conn.close()

def test_report_total_profit_unaffected_by_saved_items_column_removal():
    rows=[{"name":"Sugar","qty":2,"price":120,"purchase":100},
          {"name":"Tea","qty":1,"price":450,"purchase":380}]
    assert report_profit(rows)==110
    # encoding must be explicit: main.py is UTF-8 (emoji/symbols), and
    # Windows Python defaults to cp1252, which cannot decode it.
    with open(os.path.join(os.path.dirname(__file__),"main.py"),
              encoding="utf-8") as fh:
        src=fh.read()
    assert "Profit / Item" not in src and "show_profit" not in src
    assert "Total Profit" in src  # dashboard/report keeps total profit

def test_old_bills_search_by_client_code():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        item=[{"name":"Sugar","qty":1,"price":100}]
        db.save_bill("BILL-000001","13 Dec 2026","Ahmed","03001111111",item,0,0,0)
        db.save_bill("BILL-000002","14 Dec 2026","Bilal","03212222222",item,0,0,0)
        assert [r["bill_no"] for r in db.search_bills("C-0001")]==["BILL-000001"]
        assert [r["bill_no"] for r in db.search_bills("c-0002")]==["BILL-000002"]
        assert [r["bill_no"] for r in db.search_bills("Bilal")]==["BILL-000002"]
        db.conn.close()

def test_pin_optional_off_by_default_and_set_verify_change_remove():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        assert not db.pin_is_set()  # optional, off by default
        assert valid_pin("1234") and not valid_pin("123") and not valid_pin("12345")
        assert not valid_pin("12a4") and not valid_pin("")
        with pytest.raises(ValueError):
            db.set_pin("123")
        code=db.set_pin("1234")
        assert len(code)==8 and code.isdigit()
        assert db.pin_is_set() and db.verify_pin("1234") and not db.verify_pin("9999")
        # only hashes stored, never the PIN/recovery code itself
        stored=" ".join(str(r[0]) for r in db.conn.execute(
            "SELECT value FROM settings WHERE key LIKE 'pin_%' OR key LIKE 'recovery_%'"))
        assert "1234" not in stored and code not in stored
        with pytest.raises(ValueError):
            db.set_pin("5678")  # already set
        with pytest.raises(ValueError):
            db.change_pin("0000","5678")  # wrong current PIN
        db.change_pin("1234","5678")
        assert db.verify_pin("5678") and not db.verify_pin("1234")
        with pytest.raises(ValueError):
            db.remove_pin("1234")
        db.remove_pin("5678")
        assert not db.pin_is_set() and not db.verify_pin("5678")
        db.conn.close()

def test_pin_recovery_reset_and_regenerate():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        code=db.set_pin("1234")
        with pytest.raises(ValueError):
            db.reset_pin_with_recovery("00000000","9999")  # wrong recovery code
        assert db.verify_pin("1234")  # unchanged
        new_code=db.reset_pin_with_recovery(code,"9999")
        assert db.verify_pin("9999") and not db.verify_pin("1234")
        assert new_code!=code
        with pytest.raises(ValueError):
            db.reset_pin_with_recovery(code,"1111")  # old code no longer works
        regen=db.regenerate_recovery("9999")
        with pytest.raises(ValueError):
            db.reset_pin_with_recovery(new_code,"1111")  # superseded code dead
        db.reset_pin_with_recovery(regen,"1111")
        assert db.verify_pin("1111")
        db.conn.close()

def test_pin_migration_from_pre_pin_db_no_data_loss():
    with tempfile.TemporaryDirectory() as d:
        p=os.path.join(d,"billing_data.db")
        c=sqlite3.connect(p)
        c.executescript("""
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO settings VALUES('shop_name','Okara Store');
            CREATE TABLE items(id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE COLLATE NOCASE, stock REAL DEFAULT 0,
                purchase REAL DEFAULT 0, sale REAL DEFAULT 0, barcode TEXT DEFAULT '');
            INSERT INTO items(name,stock,purchase,sale,barcode)
                VALUES('Soap',10,48,60,'8964001234567');
        """); c.commit(); c.close()
        db=DB(p)  # pre-PIN database opens fine, PIN off, data intact
        assert not db.pin_is_set()
        assert db.get("shop_name")=="Okara Store"
        assert db.find_item_by_barcode("8964001234567")["purchase"]==48
        db.set_pin("4321"); assert db.verify_pin("4321")
        db.conn.close()

def test_purchase_price_visibility_and_locked_update_preserves_purchase():
    # toggle ON + PIN set + locked -> hidden; unlocked -> shown;
    # no PIN -> toggle alone decides; toggle OFF -> always hidden
    assert purchase_price_visible(True, True, False) is False
    assert purchase_price_visible(True, True, True) is True
    assert purchase_price_visible(True, False, False) is True
    assert purchase_price_visible(False, False, True) is False
    assert purchase_price_visible(False, True, True) is False
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        iid=db.add_item("Soap",10,48,60,barcode="8964001234567")
        # editing while PIN-locked passes purchase=None: price must survive
        db.update_item(iid,"Soap",9,None,65,barcode="8964001234567")
        row=db.find_item_by_barcode("8964001234567")
        assert row["purchase"]==48 and row["sale"]==65 and row["stock"]==9
        db.conn.close()

def test_pin_lockout_grows():
    assert pin_lockout_seconds(0)==0 and pin_lockout_seconds(2)==0
    assert pin_lockout_seconds(3)==30 and pin_lockout_seconds(4)==60
    assert pin_lockout_seconds(50)==300

def test_seller_reset_clearing_pin_keys_keeps_all_data():
    # What Samar's private reset tool does: clear only the PIN/recovery
    # settings rows. Items, bills and clients must be untouched.
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("Soap",10,48,60,barcode="8964001234567")
        db.save_bill("BILL-000001","18 Dec 2026","Ahmed","03001111111",
                     [{"name":"Soap","qty":1,"price":60,"purchase":48}],0,0,60)
        db.set_pin("1234"); assert db.pin_is_set()
        for key in ("pin_salt","pin_hash","recovery_salt","recovery_hash"):
            db.set(key,"")
        assert not db.pin_is_set() and not db.verify_pin("1234")
        assert db.find_item_by_barcode("8964001234567")["name"]=="Soap"
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0]==1
        assert db.conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]==1
        db.set_pin("7777"); assert db.verify_pin("7777")  # shopkeeper sets new PIN
        db.conn.close()

def test_subscription_keys():
    from datetime import date, timedelta
    code = machine_code()
    for plan, days in (("M", 30), ("Q", 90), ("Y", 365)):
        exp = (date.today() + timedelta(days=days)).strftime("%Y%m%d")
        info = parse_license_key(subscription_key_for(code, plan, exp))
        assert info["plan"] == plan
        assert info["expiry"] == date.today() + timedelta(days=days)
    assert parse_license_key(activation_key_for(code))["plan"] == "L"
    assert parse_license_key("Y-20271223-XXXX-XXXX-XXXX") is None

def test_pin_reset_code_known_vector_and_date_window():
    from datetime import date
    # Known vector: locks the exact format/message MakeKey must match.
    assert pin_reset_code_for("AAAA-BBBB-CCCC", "20261228") == "R-20261228-3B16-9B87-60DA"
    assert pin_reset_code_for("1234-ABCD-5678", "20260101") == "R-20260101-E05E-A57C-9CEB"
    code = "AAAA-BBBB-CCCC"
    today = date(2026, 12, 28)
    todays = pin_reset_code_for(code, "20261228")
    yesterdays = pin_reset_code_for(code, "20261227")
    two_days_old = pin_reset_code_for(code, "20261226")
    tomorrows = pin_reset_code_for(code, "20261229")
    assert pin_reset_code_ok(todays, code, today=today)
    assert pin_reset_code_ok(yesterdays, code, today=today)  # yesterday still ok
    assert not pin_reset_code_ok(two_days_old, code, today=today)
    assert not pin_reset_code_ok(tomorrows, code, today=today)
    # Wrong machine, wrong code, empty
    assert not pin_reset_code_ok(todays, "ZZZZ-YYYY-XXXX", today=today)
    assert not pin_reset_code_ok("R-20261228-0000-0000-0000", code, today=today)
    assert not pin_reset_code_ok("", code, today=today)
    assert not pin_reset_code_ok(None, code, today=today)
    # Dashes optional, case and spaces ignored (typed from a phone call)
    assert pin_reset_code_ok(todays.replace("-", ""), code, today=today)
    assert pin_reset_code_ok(todays.lower(), code, today=today)
    assert pin_reset_code_ok(" " + todays.replace("-", " ") + " ", code, today=today)
    # Machine code case does not matter when generating
    assert pin_reset_code_for(code.lower(), "20261228") == todays

def test_pin_reset_with_samar_code_db_flow():
    import main as billing_main
    from datetime import date
    real_machine_code = billing_main.machine_code
    billing_main.machine_code = lambda: "AAAA-BBBB-CCCC"
    try:
        with tempfile.TemporaryDirectory() as d:
            db = DB(os.path.join(d, "t.db"))
            old_recovery = db.set_pin("1234")
            today = date(2026, 12, 28)
            # Wrong code and bad PIN leave the PIN unchanged
            with pytest.raises(ValueError):
                db.reset_pin_with_reset_code("R-20261228-0000-0000-0000", "9999", today=today)
            with pytest.raises(ValueError):
                db.reset_pin_with_reset_code(
                    pin_reset_code_for("AAAA-BBBB-CCCC", "20261228"), "99", today=today)
            # A code for another computer does not work here
            with pytest.raises(ValueError):
                db.reset_pin_with_reset_code(
                    pin_reset_code_for("ZZZZ-YYYY-XXXX", "20261228"), "9999", today=today)
            assert db.verify_pin("1234")
            # Yesterday's code, typed without dashes, resets the PIN and
            # issues a fresh recovery code; the old recovery code dies.
            yesterdays = pin_reset_code_for("AAAA-BBBB-CCCC", "20261227")
            new_recovery = db.reset_pin_with_reset_code(
                yesterdays.replace("-", ""), "9999", today=today)
            assert db.verify_pin("9999") and not db.verify_pin("1234")
            assert len(new_recovery) == 8 and new_recovery.isdigit()
            assert new_recovery != old_recovery
            with pytest.raises(ValueError):
                db.reset_pin_with_recovery(old_recovery, "1111")
            db.reset_pin_with_recovery(new_recovery, "1111")
            assert db.verify_pin("1111")
            db.conn.close()
    finally:
        billing_main.machine_code = real_machine_code

def test_supplier_bill_stock_and_balance():
    from main import make_supplier_pdf, supplier_bill_text
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("Sugar 1kg",10,100,120)
        sid=db.add_supplier("Ahmed Traders","03001234567","Okara")
        res=db.save_supplier_bill(sid,"S-1","2026-12-23",[
            {"name":"Sugar 1kg","qty":50,"purchase":110,"unit":"Pcs"},
            {"name":"New Soap","qty":20,"purchase":40,"unit":"Pcs"}])
        assert res["total"]==6300 and db.supplier_balance(sid)==6300
        sugar=db.search_items("Sugar")[0]
        assert sugar["stock"]==60 and sugar["purchase"]==110 and sugar["sale"]==120
        soap=db.search_items("New Soap")[0]
        assert soap["stock"]==20 and soap["purchase"]==40
        # payment any time, any amount: partial, before and after bill date
        db.add_supplier_payment(sid,"2026-12-20",1000,"Cash")
        db.add_supplier_payment(sid,"2027-02-01",500,"Online")
        assert db.supplier_balance(sid)==4800
        ledger=db.supplier_ledger(sid)
        assert ledger[-1]["balance"]==4800
        assert any("Payment Paid (Online)" in r["detail"] for r in ledger)
        pdf=os.path.join(d,"sup.pdf")
        make_supplier_pdf(pdf,"My Shop",db.supplier(sid),"S-1","2026-12-23",res["items"],0,res["total"])
        assert os.path.getsize(pdf)>200
        txt=supplier_bill_text("My Shop",db.supplier(sid),"S-1","2026-12-23",res["items"],0,res["total"])
        assert "Total Payable: 6,300 PKR" in txt and "Sugar 1kg" in txt
        db.conn.close()

def test_suggestion_exact_match_stays_visible():
    from main import suggestion_matches
    values = ["pen", "pencil", "copy"]
    # Samar's bug: typing full "pen" hid pen, only pencil remained
    assert suggestion_matches(values, "pen") == ["pen", "pencil"]
    assert suggestion_matches(values, "p") == ["pen", "pencil"]  # copy: p is mid-word, no match
    assert suggestion_matches(values, "PEN") == ["pen", "pencil"]
    assert suggestion_matches(values, "pencil") == ["pencil"]
    assert suggestion_matches(values, "") == []
    assert suggestion_matches(["Ahmed Traders", "ahmed"], "ahmed") == ["ahmed", "Ahmed Traders"]

def test_supplier_ledger_goods_paid_no_minus_and_sale_price():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("pen",10,80,100)
        sid=db.add_supplier("sahiwal","","sahiwal")
        res=db.save_supplier_bill(sid,"1","2026-12-27",[
            {"name":"pen","qty":100,"purchase":90,"sale":130,"unit":"Pcs"}])
        assert res["total"]==9000
        pen=db.search_items("pen")[0]
        assert pen["stock"]==110 and pen["purchase"]==90 and pen["sale"]==130
        db.add_supplier_payment(sid,"2026-12-27",3000,"Cash")
        db.add_supplier_payment(sid,"2026-12-27",1000,"Cash")
        ledger=db.supplier_ledger(sid)
        assert ledger[0]["goods"]==9000 and ledger[0]["paid"]==0
        assert ledger[1]["paid"]==3000 and ledger[1]["goods"]==0
        assert ledger[-1]["balance"]==5000 and db.supplier_balance(sid)==5000
        # sale below purchase blocked with exact line, nothing saved
        try:
            db.save_supplier_bill(sid,"2","2026-12-27",[
                {"name":"pen","qty":1,"purchase":90,"sale":50,"unit":"Pcs"}])
            assert False
        except ValueError as ex:
            assert str(ex)=="Sale price is less than purchase price."
        assert db.supplier_balance(sid)==5000
        db.conn.close()

def test_supplier_payment_and_bill_edit_delete():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        sid=db.add_supplier("lahore","","")
        res=db.save_supplier_bill(sid,"1","2026-12-27",[
            {"name":"copy","qty":50,"purchase":100,"sale":150,"unit":"Pcs"}])
        pid=db.add_supplier_payment(sid,"2026-12-27",2000,"Cash")
        assert db.supplier_balance(sid)==3000
        # payment edit + delete
        db.update_supplier_payment(pid,"2026-12-28",2500,"Online")
        assert db.supplier_balance(sid)==2500
        assert "Payment Paid (Online)" in db.supplier_ledger(sid)[-1]["detail"]
        db.delete_supplier_payment(pid)
        assert db.supplier_balance(sid)==5000
        # bill edit: qty 50->40, purchase 100->120, sale 150->180
        db.update_supplier_bill(res["id"],"1","2026-12-27",[
            {"name":"copy","qty":40,"purchase":120,"sale":180,"unit":"Pcs"}])
        copy=db.search_items("copy")[0]
        assert copy["stock"]==40 and copy["purchase"]==120 and copy["sale"]==180
        assert db.supplier_balance(sid)==4800
        # sell 35, then delete would take stock negative -> blocked
        db.conn.execute("UPDATE items SET stock=5 WHERE name='copy'"); db.conn.commit()
        try:
            db.delete_supplier_bill(res["id"]); assert False
        except ValueError as ex:
            assert "below zero" in str(ex)
        assert db.supplier_balance(sid)==4800
        # stock back up: delete reverses stock and balance
        db.conn.execute("UPDATE items SET stock=40 WHERE name='copy'"); db.conn.commit()
        db.delete_supplier_bill(res["id"])
        assert db.search_items("copy")[0]["stock"]==0
        assert db.supplier_balance(sid)==0 and db.supplier_ledger(sid)==[]
        db.conn.close()


# ----- Import / Export (Pixemsoft migration) -----
from main import parse_import_rows, read_table_file, write_table_file

def test_import_products_csv_flexible_headers_duplicates_invalid():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("pen",10,70,90,barcode="111")
        path=os.path.join(d,"products.csv")
        with open(path,"w",encoding="utf-8") as fh:
            fh.write("Pixemsoft Products Export\n")
            fh.write("Item Name,Quantity,Cost Price,Selling Price,Unit,Barcode\n")
            fh.write("Pen,100,80,100,Pcs,111\n")          # update by barcode/name
            fh.write("Copy,50,120,150,Pcs,222\n")          # new
            fh.write("Copy,60,125,155,Pcs,222\n")          # dup in file, last wins
            fh.write("Bad Stock,xyz,10,20,Pcs,\n")         # invalid number
            fh.write(",5,10,20,Pcs,\n")                    # invalid no name
            fh.write("Cheap,5,100,50,Pcs,\n")              # invalid sale<purchase
        records,invalid=parse_import_rows(read_table_file(path),"products")
        preview=db.preview_import_products(records,invalid)
        assert preview=={"new":1,"update":1,"invalid":3,"merged":1,"total":3},preview
        # preview/cancel changes nothing at DB layer
        assert db.search_items("pen")[0]["stock"]==10
        assert db.search_items("copy")==[]
        result=db.apply_import_products(records,invalid)
        assert result["new"]==1 and result["update"]==1
        pen=db.search_items("pen")[0]; copy=db.search_items("copy")[0]
        assert (pen["stock"],pen["purchase"],pen["sale"])==(100,80,100)
        assert (copy["stock"],copy["purchase"],copy["sale"],copy["barcode"])==(60,125,155,"222")
        assert db.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]==2
        db.close() if hasattr(db,"close") else db.conn.close()

def test_import_customers_xlsx_opening_balance_and_reimport():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        path=os.path.join(d,"customers.xlsx")
        write_table_file(path,["Customer Name","Mobile","Opening Balance"],[
            ["Ahmed Ali","03001234567",35000],
            ["Bilal","03219876543",0],
            ["Ahmed Ali","03001234567",35000],   # duplicate in file
            ["","03000000000",500],               # invalid no name
        ])
        records,invalid=parse_import_rows(read_table_file(path),"customers")
        preview=db.preview_import_customers(records,invalid)
        assert preview["new"]==2 and preview["update"]==0 and preview["invalid"]==1
        db.apply_import_customers(records,invalid)
        # opening balance = previous balance for Bill + Client Balances
        assert db.previous_balance("Ahmed Ali","03001234567")==35000
        opening=db.conn.execute("SELECT * FROM bills WHERE bill_no='OPENING'").fetchall()
        assert len(opening)==1 and opening[0]["grand"]-opening[0]["previous"]==0  # no fake sale
        # re-import same file: update, balance NOT doubled, no new bill
        result=db.apply_import_customers(records,invalid)
        assert result["new"]==0 and result["update"]==2
        assert db.previous_balance("Ahmed Ali","03001234567")==35000
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0]==1
        assert db.conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]==2
        # corrected balance updates opening bill in place
        rec2,_=parse_import_rows([["Client Name","Phone","Due"],
                                  ["Ahmed Ali","03001234567","30,000"]],"customers")
        db.apply_import_customers(rec2)
        assert db.previous_balance("Ahmed Ali","03001234567")==30000
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0]==1
        db.conn.close()

def test_export_round_trip_products_customers_csv_and_xlsx():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("Sugar 1kg",12500,100,120,unit="Kg",barcode="8964001234567")
        db.add_item("Loose Tea",40,380,450)
        rec,_=parse_import_rows([["Customer Name","Phone","Balance"],
                                 ["Ahmed","03001234567",5000]],"customers")
        db.apply_import_customers(rec)
        for ext in ("xlsx","csv"):
            ppath=os.path.join(d,f"products.{ext}")
            write_table_file(ppath,*db.export_products())
            records,invalid=parse_import_rows(read_table_file(ppath),"products")
            assert invalid==0 and len(records)==2
            sugar=[r for r in records if r["name"]=="Sugar 1kg"][0]
            assert sugar["stock"]==12500 and sugar["unit"]=="Kg"
            assert sugar["barcode"]=="8964001234567"
            cpath=os.path.join(d,f"customers.{ext}")
            write_table_file(cpath,*db.export_customers())
            crec,cinv=parse_import_rows(read_table_file(cpath),"customers")
            assert cinv==0 and crec[0]["phone"]=="03001234567" and crec[0]["balance"]==5000
        # round-trip into a fresh DB keeps balance
        db2=DB(os.path.join(d,"t2.db"))
        db2.apply_import_products(records)
        db2.apply_import_customers(crec)
        assert db2.previous_balance("Ahmed","03001234567")==5000
        assert db2.search_items("sugar")[0]["stock"]==12500
        db.conn.close(); db2.conn.close()

def test_import_bad_file_and_barcode_conflict_change_nothing():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.add_item("Pen",10,80,100,barcode="111")
        db.add_item("Copy",10,120,150,barcode="222")
        try:
            parse_import_rows([["Foo","Bar"],["x","1"]],"products"); assert False
        except ValueError as ex:
            assert "No name column" in str(ex)
        # barcode of Pen with name of Copy = conflict, skipped as invalid
        records,invalid=parse_import_rows(
            [["Product Name","Stock","Purchase Price","Sale Price","Barcode"],
             ["Copy","999","1","2","111"]],"products")
        preview=db.preview_import_products(records,invalid)
        assert preview["invalid"]==1 and preview["new"]==0 and preview["update"]==0
        db.apply_import_products(records,invalid)
        assert db.search_items("copy")[0]["stock"]==10
        assert db.search_items("pen")[0]["stock"]==10
        db.conn.close()

def test_imported_zero_balance_customers_show_in_balances_and_suggestions():
    from main import suggestion_matches
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        # existing client with a real bill + balance
        db.save_bill("BILL-000001","27 Dec 2026","hafiz kanwal","03017344621",
                     [{"name":"pen","qty":1,"price":100,"purchase":80}],0,0,0)
        # imported customers: balance 0, no phone, no bills (Pixemsoft case)
        rec,_=parse_import_rows(
            [["Customer Name","Phone","Balance"],
             ["Umair Manzoor","","0"],["Ahmed Ali","","0"],
             ["Bilal Ahmed","03001234567","5000"]],"customers")
        db.apply_import_customers(rec)
        rows=db.client_balances()
        by_name={r["name"]:r for r in rows}
        assert len(rows)==4  # ALL clients, imported included
        assert by_name["Umair Manzoor"]["n"]==0
        assert by_name["Umair Manzoor"]["remaining"]==0
        assert by_name["Ahmed Ali"]["n"]==0 and by_name["Ahmed Ali"]["remaining"]==0
        # OPENING import bill is not counted as a real bill
        assert by_name["Bilal Ahmed"]["n"]==0 and by_name["Bilal Ahmed"]["remaining"]==5000
        assert by_name["hafiz kanwal"]["n"]==1 and by_name["hafiz kanwal"]["remaining"]==100
        # Bill page suggestions include imported customers
        values=db.client_suggestion_values()
        assert "Umair Manzoor" in values and "Ahmed Ali" in values
        assert suggestion_matches(values,"umair")==["Umair Manzoor"]
        assert suggestion_matches(values,"0300")==["Bilal Ahmed (03001234567)"]
        # Client Balances search is starts-with too
        assert [r["name"] for r in db.client_balances("a")]==["Bilal Ahmed","Ahmed Ali"]  # balance first
        assert db.client_balances("hafiz")[0]["name"]=="hafiz kanwal"
        db.conn.close()

def test_search_starts_with_not_mid_word():
    from main import suggestion_matches, name_starts_with
    # Samar's bug: typing "a" matched hafiz because a is inside the name
    assert not name_starts_with("hafiz kanwal","a")
    assert name_starts_with("Ahmed Ali","a")
    assert name_starts_with("hafiz Ahmed","a")      # second word starts with a
    assert name_starts_with("hafiz kanwal","kan")
    assert not name_starts_with("hafiz kanwal","anwal")
    values=["hafiz kanwal","Ahmed Ali","Ali Raza","Bilal Ahmed"]
    assert suggestion_matches(values,"a")==["Ahmed Ali","Ali Raza","Bilal Ahmed"]
    assert suggestion_matches(values,"hafiz")==["hafiz kanwal"]
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.save_bill("BILL-000001","27 Dec 2026","hafiz kanwal","03017344621",
                     [{"name":"pen","qty":1,"price":100,"purchase":80}],0,0,0)
        db.save_bill("BILL-000002","27 Dec 2026","Ahmed Ali","03001234567",
                     [{"name":"pen","qty":1,"price":50,"purchase":40}],0,0,0)
        # Old Bills search "a": no hafiz, only names/words starting with a
        assert [r["client"] for r in db.search_bills("a")]==["Ahmed Ali"]
        assert [r["client"] for r in db.search_bills("kan")]==["hafiz kanwal"]
        # phone prefix works, mid-phone does not
        assert [r["client"] for r in db.search_bills("03017")]==["hafiz kanwal"]
        assert db.search_bills("7344621")==[]
        # client ID + bill number prefix
        assert [r["bill_no"] for r in db.search_bills("C-0002")]==["BILL-000002"]
        assert [r["bill_no"] for r in db.search_bills("","BILL-000002")]==["BILL-000002"]
        assert [r["bill_no"] for r in db.search_bills("","000001")]==["BILL-000001"]
        assert db.search_bills("","00000x")==[]
        # Saved Items search starts-with, barcode prefix
        db.add_item("Ballpoint Pen",10,80,100,barcode="8964001234567")
        db.add_item("Pencil",10,20,30)
        assert [r["name"] for r in db.search_items("p")]==["Pencil","Ballpoint Pen"]
        assert db.search_items("en")==[]          # mid-word en in Pen/Pencil
        assert [r["name"] for r in db.search_items("8964")]==["Ballpoint Pen"]
        assert db.search_items("001234567")==[]   # mid-barcode no match
        db.conn.close()

def test_customer_panel_and_exact_click_filter():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        # two same-name clients, different phones: must never mix
        db.save_bill("BILL-000001","27 Dec 2026","Ahmed Ali","03001111111",
                     [{"name":"pen","qty":1,"price":100,"purchase":80}],0,0,0)
        db.save_bill("BILL-000002","27 Dec 2026","Ahmed Ali","03002222222",
                     [{"name":"pen","qty":1,"price":50,"purchase":40}],0,0,50)
        db.save_bill("BILL-000003","27 Dec 2026","hafiz kanwal","03017344621",
                     [{"name":"pen","qty":1,"price":7095,"purchase":80}],0,0,0)
        # imported zero-balance + opening-balance customers
        rec,_=parse_import_rows(
            [["Customer Name","Phone","Balance"],
             ["Umair Manzoor","","0"],["Bilal Ahmed","03001234567","5000"]],"customers")
        db.apply_import_customers(rec)
        panel=db.customer_panel()
        by_name={}
        for r in panel: by_name.setdefault(r["name"],[]).append(r)
        assert len(panel)==5  # ALL clients incl imported zero balance
        assert by_name["Umair Manzoor"][0]["remaining"]==0
        assert by_name["Bilal Ahmed"][0]["remaining"]==5000
        assert by_name["hafiz kanwal"][0]["remaining"]==7095
        # panel search starts-with, mid-word no match
        assert [r["name"] for r in db.customer_panel("a")]==["Bilal Ahmed","Ahmed Ali","Ahmed Ali"]  # balance first
        assert db.customer_panel("afiz")==[]
        assert [r["name"] for r in db.customer_panel("umair")]==["Umair Manzoor"]
        # single-click exact client: only his bills, same name other phone excluded
        ahmeds=sorted(by_name["Ahmed Ali"],key=lambda r:r["id"])
        assert [r["bill_no"] for r in db.bills_for_client(ahmeds[0]["id"])]==["BILL-000001"]
        assert [r["bill_no"] for r in db.bills_for_client(ahmeds[1]["id"])]==["BILL-000002"]
        # imported opening balance is not a real bill in the filter
        assert db.bills_for_client(by_name["Bilal Ahmed"][0]["id"])==[]
        assert db.bills_for_client(by_name["Umair Manzoor"][0]["id"])==[]
        db.conn.close()

def test_supplier_item_cross_removal_and_no_low_stock_banner():
    from main import remove_supplier_item
    items=[{"name":"pen","qty":100,"purchase":80},
           {"name":"pencil","qty":50,"purchase":20},
           {"name":"copy","qty":10,"purchase":150}]
    # ✕ on pencil: only that row goes, total updates 8000+1500
    assert remove_supplier_item(items,1)==9500
    assert [i["name"] for i in items]==["pen","copy"]
    # ✕ on first row, then out-of-range changes nothing
    assert remove_supplier_item(items,0)==1500
    assert remove_supplier_item(items,5)==1500
    assert [i["name"] for i in items]==["copy"]
    # Saved Items: Low Stock Alert red line removed (Settings threshold
    # label "Low Stock Alert When Qty..." is a different, kept setting)
    src=open(os.path.join(os.path.dirname(__file__),"main.py"),encoding="utf-8").read()
    assert "alert_lbl" not in src
    assert 'Low Stock Alert:  ' not in src
    # Save buttons are created in the Step 2 heading row, not bottom
    assert 'tk.Button(step2_bar, text="Save Supplier Bill"' in src
    assert 'tk.Button(step2_bar, text="Save Bill + WhatsApp"' in src
    assert 'bill_btns' not in src

def test_bill_enter_flow_qty_to_price_price_adds():
    from main import bill_enter_action
    # Item Enter picks suggestion (then Qty); typed name also goes Qty
    assert bill_enter_action("item", has_suggestion=True)=="pick"
    assert bill_enter_action("item", has_suggestion=False)=="qty"
    # Qty Enter goes to Price to change it; Price Enter adds to list
    assert bill_enter_action("qty")=="price"
    assert bill_enter_action("price")=="add"
    assert bill_enter_action("discount")=="none"
    src=open(os.path.join(os.path.dirname(__file__),"main.py"),encoding="utf-8").read()
    # Qty/Price Enter bound (incl. keypad), price text selected on Qty Enter
    assert 'qty_e.bind("<Return>", qty_enter)' in src
    assert 'qty_e.bind("<KP_Enter>", qty_enter)' in src
    assert 'price_e.bind("<Return>", price_enter)' in src
    assert 'price_e.bind("<KP_Enter>", price_enter)' in src
    assert "return focus_select(price_e)" in src
    assert "on_enter_fallback=item_enter_fallback" in src
    # Barcode scan in Item Name still adds directly
    assert "db.find_item_by_barcode(name) is not None" in src

def test_supplier_enter_adds_item_and_add_items_button():
    from main import supplier_enter_action
    # Item Name Enter picks first suggestion; no suggestion = go to Qty
    assert supplier_enter_action("item", has_suggestion=True)=="pick"
    assert supplier_enter_action("item", has_suggestion=False)=="qty"
    # Same flow as Bill: Qty -> Purchase -> Sale -> add; Unit adds
    assert supplier_enter_action("qty")=="purchase"
    assert supplier_enter_action("purchase")=="sale"
    assert supplier_enter_action("sale")=="add"
    assert supplier_enter_action("unit")=="add"
    assert supplier_enter_action("bill_no")=="none"
    src=open(os.path.join(os.path.dirname(__file__),"main.py"),encoding="utf-8").read()
    # Enter + keypad Enter bound on all four fields, focus back to Item Name
    assert '(sup_qty, "qty"), (sup_price, "purchase")' in src
    assert '(sup_sale, "sale"), (sup_unit, "unit")' in src
    assert 'bind("<KP_Enter>"' in src
    # Bottom-right Add Items Into This Bill button + supplier-first message
    assert 'text="Add Items Into This Bill"' in src
    assert "Select a supplier first, then add items into this bill." in src
    assert "sup_add_items_btn.config(command=sup_add_items_into_bill)" in src

from main import (suggestion_nav_index, item_suggestion_label,
                  strip_stock_label, suggestion_matches)

def test_suggestion_arrow_navigation():
    # Down moves into the list, then down; stops at the last row.
    assert suggestion_nav_index(-1, "Down", 3) == 0
    assert suggestion_nav_index(0, "Down", 3) == 1
    assert suggestion_nav_index(2, "Down", 3) == 2
    # Up moves back; stops at the first row; nothing highlighted stays none.
    assert suggestion_nav_index(2, "Up", 3) == 1
    assert suggestion_nav_index(0, "Up", 3) == 0
    assert suggestion_nav_index(-1, "Up", 3) == -1
    assert suggestion_nav_index(-1, "Down", 0) == -1

def test_zero_stock_items_still_suggested_with_label():
    assert item_suggestion_label("pen", 0) == "pen (0 stock)"
    assert item_suggestion_label("pen", -5) == "pen (0 stock)"
    assert item_suggestion_label("pen", 12) == "pen"
    assert strip_stock_label("pen (0 stock)") == "pen"
    assert strip_stock_label("pen") == "pen"
    vals = [item_suggestion_label("pen", 0), item_suggestion_label("pencil", 9)]
    assert suggestion_matches(vals, "pen") == ["pen (0 stock)", "pencil"]

def test_bill_pdf_safe_margins(tmp_path=None):
    import tempfile, re
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "bill.pdf")
        make_pdf(p, {"shop_name": "Manzoor Traders",
                     "shop_address": "Stadium road near church okara",
                     "shop_phone": "03052503676"},
                 {"bill_no": "BILL-000006", "bill_date": "27 Dec 2026",
                  "client": "hafiz kanwal", "phone": "03017344000",
                  "order_ref": "27-12-M1-004",
                  "subtotal": 1200, "discount": 0, "previous": 5895,
                  "grand": 7095, "paid": 0, "balance": 7095},
                 [{"name": "copy", "qty": 2, "price": 600, "unit": "Pcs"}])
        data = open(p, "rb").read().decode("latin-1")
        assert "/MediaBox [0 0 420 595]" in data  # A5 page
        # Every text x and rule endpoint inside 36..384 safe margins.
        xs = [float(x) for x in re.findall(r"BT /F\w* [\d.]+ Tf ([\d.]+) [\d.]+ Td", data)]
        assert xs and min(xs) >= 36
        rules = [(float(a), float(b)) for a, b in
                 re.findall(r"([\d.]+) [\d.]+ m ([\d.]+) [\d.]+ l S", data)]
        assert rules and all(a == 36 and b == 384 for a, b in rules)
        assert "Previous Balance:" in data and "Balance Remaining:" in data

# ----- Client address (2026-12-28) -----
def test_clients_address_migration_preserves_existing_data():
    with tempfile.TemporaryDirectory() as d:
        p=os.path.join(d,"billing_data.db")
        c=sqlite3.connect(p)
        c.executescript("""
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO settings VALUES('shop_name','Manzoor Traders');
            CREATE TABLE clients(id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT COLLATE NOCASE, phone TEXT);
            INSERT INTO clients(name,phone) VALUES('Ahmed Ali','03001111111');
            INSERT INTO clients(name,phone) VALUES('Ahmed Ali','03002222222');
            CREATE TABLE bills(id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT,
                bill_date TEXT, client TEXT, phone TEXT, subtotal REAL, discount REAL,
                previous REAL, grand REAL, paid REAL, balance REAL,
                client_id INTEGER, order_ref TEXT DEFAULT '');
            INSERT INTO bills(bill_no,bill_date,client,phone,subtotal,discount,
                previous,grand,paid,balance,client_id)
                VALUES('BILL-000001','27 Dec 2026','Ahmed Ali','03001111111',
                       1680,0,0,1680,0,1680,1);
        """); c.commit(); c.close()
        db=DB(p)  # opening with new code upgrades in place
        cols=[r[1] for r in db.conn.execute("PRAGMA table_info(clients)")]
        assert "address" in cols
        rows=db.conn.execute("SELECT id,name,phone,address FROM clients ORDER BY id").fetchall()
        assert [tuple(r) for r in rows]==[(1,"Ahmed Ali","03001111111",""),
                                          (2,"Ahmed Ali","03002222222","")]
        assert db.get("shop_name")=="Manzoor Traders"
        assert db.previous_balance_for_client(1)==1680  # balance preserved
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0]==1
        # address saved, then survives reopening (migration is idempotent)
        db.update_client(1,"Ahmed Ali","03001111111","Stadium Road, Okara")
        db.conn.close()
        db=DB(p)
        assert db.conn.execute("SELECT address FROM clients WHERE id=1").fetchone()[0]=="Stadium Road, Okara"
        assert db.conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]==2
        db.conn.close()

def test_import_customers_address_saved_and_empty_never_wipes():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        rec,invalid=parse_import_rows(
            [["Customer Name","Phone","Address","Balance"],
             ["Ahmed Ali","03001111111","Stadium Road, Okara","1680"],
             ["Ahmed Ali","03002222222","Church Road","920"],
             ["Bilal Ahmed","03001234567","Katchery Bazar","0"]],"customers")
        assert invalid==0
        assert [r["address"] for r in rec]==["Stadium Road, Okara","Church Road","Katchery Bazar"]
        db.apply_import_customers(rec,invalid)
        got={r["phone"]:r["address"] for r in db.conn.execute("SELECT phone,address FROM clients")}
        assert got=={"03001111111":"Stadium Road, Okara",
                     "03002222222":"Church Road","03001234567":"Katchery Bazar"}
        # re-import with a corrected address updates it
        rec2,_=parse_import_rows(
            [["Client Name","Mobile","Customer Address","Due"],
             ["Ahmed Ali","03001111111","Stadium Road near Church","1680"]],"customers")
        db.apply_import_customers(rec2)
        assert db.find_client("Ahmed Ali","03001111111")["address"]=="Stadium Road near Church"
        # re-import with NO address column / blank address keeps saved address
        rec3,_=parse_import_rows(
            [["Customer Name","Phone","Balance"],
             ["Ahmed Ali","03001111111","1680"]],"customers")
        db.apply_import_customers(rec3)
        assert db.find_client("Ahmed Ali","03001111111")["address"]=="Stadium Road near Church"
        # export carries address and round-trips through the importer
        headers,rows=db.export_customers()
        assert headers==["Customer Name","Phone","Address","Balance"]
        rec4,_=parse_import_rows([headers]+rows,"customers")
        assert {r["phone"]:r["address"] for r in rec4}["03002222222"]=="Church Road"
        db.conn.close()

def test_edit_client_address_logic():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        db.save_bill("BILL-000001","27 Dec 2026","Ahmed Ali","03001111111",
                     [{"name":"pen","qty":1,"price":100,"purchase":80}],0,0,0)
        cid=db.find_client("Ahmed Ali","03001111111")["id"]
        # Edit Client window save: name + phone + address together
        db.update_client(cid,"Ahmed Ali","03001111111","  Stadium Road, Okara  ")
        row=db.conn.execute("SELECT name,phone,address FROM clients WHERE id=?",(cid,)).fetchone()
        assert tuple(row)==("Ahmed Ali","03001111111","Stadium Road, Okara")
        # old 3-arg callers keep the saved address (address=None)
        db.update_client(cid,"Ahmed A.","03001111111")
        assert db.conn.execute("SELECT address FROM clients WHERE id=?",(cid,)).fetchone()[0]=="Stadium Road, Okara"
        # clearing the address field in the window saves empty
        db.update_client(cid,"Ahmed A.","03001111111","")
        assert db.conn.execute("SELECT address FROM clients WHERE id=?",(cid,)).fetchone()[0]==""
        # panel/balances rows expose the address for the second line
        db.update_client(cid,"Ahmed A.","03001111111","Church Road")
        assert db.customer_panel()[0]["address"]=="Church Road"
        assert db.client_balances()[0]["address"]=="Church Road"
        db.conn.close()

def test_customer_panel_address_search_and_balance_sort():
    with tempfile.TemporaryDirectory() as d:
        db=DB(os.path.join(d,"t.db"))
        rec,_=parse_import_rows(
            [["Customer Name","Phone","Address","Balance"],
             ["Zainab Bibi","03078889900","Depalpur Road","0"],
             ["Ahmed Ali","03001111111","Stadium Road, Okara","1680"],
             ["Ahmed Ali","03002222222","Church Road","920"],
             ["Bilal Ahmed","03001234567","Stadium Road","5000"],
             ["Usman Tariq","03053334444","College Road","1050"]],"customers")
        db.apply_import_customers(rec)
        # no search: balance descending, then name
        assert [(r["name"],r["remaining"]) for r in db.customer_panel()]==[
            ("Bilal Ahmed",5000),("Ahmed Ali",1680),("Usman Tariq",1050),
            ("Ahmed Ali",920),("Zainab Bibi",0)]
        # address starts-with / address-word starts-with, balance first
        assert [r["name"] for r in db.customer_panel("stadium")]==["Bilal Ahmed","Ahmed Ali"]
        assert [r["name"] for r in db.customer_panel("road")]==[
            "Bilal Ahmed","Ahmed Ali","Usman Tariq","Ahmed Ali","Zainab Bibi"]
        assert [r["address"] for r in db.customer_panel("church")]==["Church Road"]
        assert db.customer_panel("tadium")==[]   # mid-word address: no match
        assert db.customer_panel("oad")==[]
        # name word + phone prefix still work, same sort
        assert [r["remaining"] for r in db.customer_panel("ahmed")]==[5000,1680,920]
        assert [r["name"] for r in db.customer_panel("03002")]==["Ahmed Ali"]
        assert db.customer_panel("1111111")==[]  # mid-phone: no match
        # Old Bills left search also finds bills by client address
        db.save_bill("BILL-000001","27 Dec 2026","Ahmed Ali","03001111111",
                     [{"name":"pen","qty":1,"price":100,"purchase":80}],0,1680,0)
        hits=[r["bill_no"] for r in db.search_bills("stadium")]
        assert hits[0]=="BILL-000001" and "OPENING" in hits  # import row, as before
        assert db.search_bills("tadium")==[]
        db.conn.close()

from datetime import date as _date, datetime as _datetime, timedelta as _td
from main import (auto_backup_due, bill_pdf_path, ensure_desktop_shortcut,
                  is_valid_backup, list_auto_backups, make_auto_backup,
                  restore_backup, safe_filename_part)

def test_bill_pdf_path_month_folder_and_reprint_same():
    with tempfile.TemporaryDirectory() as d:
        bill={"bill_no":"BILL-000006","bill_date":"27 Dec 2026","client":"hafiz kanwal"}
        p=bill_pdf_path(bill,app_dir=d)
        assert p==os.path.join(d,"Bills","2026-12","2026-12-27_BILL-000006_hafiz-kanwal.pdf")
        assert os.path.isdir(os.path.join(d,"Bills","2026-12"))
        assert bill_pdf_path(bill,app_dir=d)==p  # reprint: same file
        iso=bill_pdf_path({"bill_no":"BILL-000007","bill_date":"2027-01-03","client":"A/B: C"},
                          app_dir=d,create=False)
        assert iso.endswith(os.path.join("2027-01","2027-01-03_BILL-000007_A-B-C.pdf"))
        assert safe_filename_part("")=="client"
        assert safe_filename_part("  Ahmed   Ali  ")=="Ahmed-Ali"

def test_auto_backup_weekly_due_and_rotation_keeps_8():
    with tempfile.TemporaryDirectory() as d:
        dbp=os.path.join(d,"billing_data.db")
        with open(dbp,"wb") as fh: fh.write(b"data-v1")
        today=_date(2026,12,28)
        made=make_auto_backup(dbp,d,today=today)
        assert made==os.path.join(d,"Backup","billing_data_2026-12-28.db")
        assert open(made,"rb").read()==b"data-v1"
        # recent backup: not due again within 7 days, due after
        assert make_auto_backup(dbp,d,today=today+_td(days=7)) is None
        assert not auto_backup_due(os.path.join(d,"Backup"),today+_td(days=7))
        assert auto_backup_due(os.path.join(d,"Backup"),today+_td(days=8))
        assert make_auto_backup(dbp,d,today=today+_td(days=8)) is not None
        # rotation: seed 10 old weekly backups + a safety copy, keep newest 8
        bdir=os.path.join(d,"Backup")
        for i in range(10):
            old=today-_td(days=14+7*i)
            with open(os.path.join(bdir,f"billing_data_{old.isoformat()}.db"),"wb") as fh:
                fh.write(b"old")
        safety=os.path.join(bdir,"billing_data_before_restore_2026-12-01_120000.db")
        with open(safety,"wb") as fh: fh.write(b"safety")
        make_auto_backup(dbp,d,today=today+_td(days=9))  # not due, still prunes
        left=list_auto_backups(bdir)
        assert len(left)==8
        assert left[-1][0]==today+_td(days=8)
        assert os.path.exists(safety)  # safety copies never rotated away

def test_restore_backup_safety_copy_and_validation():
    with tempfile.TemporaryDirectory() as d:
        live=DB(os.path.join(d,"billing_data.db"))
        live.set("shop_name","Old Shop"); live.conn.commit(); live.conn.close()
        src_db=DB(os.path.join(d,"src.db"))
        src_db.set("shop_name","Restored Shop"); src_db.conn.commit(); src_db.conn.close()
        assert is_valid_backup(os.path.join(d,"src.db"))
        bad=os.path.join(d,"bad.db")
        with open(bad,"wb") as fh: fh.write(b"not a database")
        assert not is_valid_backup(bad)
        with pytest.raises(ValueError):
            restore_backup(bad,os.path.join(d,"billing_data.db"),d)
        safety=restore_backup(os.path.join(d,"src.db"),
                              os.path.join(d,"billing_data.db"),d,
                              now=_datetime(2026,12,28,6,30,0))
        assert safety==os.path.join(
            d,"Backup","billing_data_before_restore_2026-12-28_063000.db")
        assert is_valid_backup(safety)
        check=DB(os.path.join(d,"billing_data.db"))
        assert check.get("shop_name")=="Restored Shop"
        check.conn.close()
        old=DB(safety)
        assert old.get("shop_name")=="Old Shop"
        old.conn.close()

def test_desktop_shortcut_windows_mocked_and_guards():
    calls=[]
    def fake_runner(cmd,**kw):
        calls.append((cmd,kw))
    with tempfile.TemporaryDirectory() as d:
        exe=os.path.join(d,"BillingApp.exe")
        desktop=os.path.join(d,"Desktop")
        # non-Windows: no-op, runner never called
        assert ensure_desktop_shortcut(exe,desktop,platform="linux",
                                       runner=fake_runner) is None
        assert calls==[]
        shortcut,existed=ensure_desktop_shortcut(
            exe,desktop,platform="win32",runner=fake_runner)
        assert shortcut==os.path.join(desktop,"Billing App.lnk")
        assert existed is False
        cmd,kw=calls[-1]
        assert cmd[0]=="powershell.exe" and kw["check"] is True
        script=cmd[-1]
        assert "CreateShortcut" in script and "Billing App.lnk" in script
        assert f"$s.TargetPath='{exe}'" in script
        assert f"$s.WorkingDirectory='{d}'" in script
        assert f"$s.IconLocation='{exe},0'" in script
        # moved folder: next run rewrites the same shortcut (existed=True)
        with open(shortcut,"wb") as fh: fh.write(b"lnk")
        exe2=os.path.join(d,"Moved","BillingApp.exe")
        _s,existed2=ensure_desktop_shortcut(exe2,desktop,platform="win32",
                                            runner=fake_runner)
        assert existed2 is True
        assert f"$s.TargetPath='{exe2}'" in calls[-1][0][-1]

def test_make_icon_generates_ico_and_png():
    # Binary icon is generated at build time, never pushed.
    from make_icon import make_icons, SIZES
    with tempfile.TemporaryDirectory() as d:
        png, ico = make_icons(d)
        assert os.path.getsize(png) > 0 and os.path.getsize(ico) > 0
        with open(ico, "rb") as fh:
            header = fh.read(6)
        # ICO magic: reserved 0, type 1 (icon), count = number of sizes
        assert header[0:2] == b"\x00\x00" and header[2:4] == b"\x01\x00"
        assert int.from_bytes(header[4:6], "little") == len(SIZES)
        with open(png, "rb") as fh:
            assert fh.read(8) == b"\x89PNG\r\n\x1a\n"

def test_workflow_generates_icon_before_pyinstaller():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, ".github", "workflows",
                           "build-windows.yml")) as fh:
        wf = fh.read()
    assert "pillow" in wf
    assert wf.index("python make_icon.py") < wf.index("pyinstaller --onefile")
    assert "--icon icon.ico" in wf
