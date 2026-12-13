import os, tempfile
from main import DB, compute_totals, make_pdf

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
        assert open(p,"rb").read(4)==b"%PDF"
