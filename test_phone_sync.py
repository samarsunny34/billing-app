from pathlib import Path
import json
import os
import tempfile
import urllib.error
import urllib.request
import uuid as uuidlib
from datetime import date

import pytest

from main import DB, SyncError, device_is_stale, make_pdf, start_sync_server

TODAY = date.today()
DM = TODAY.strftime("%d-%m")


def make_db(d):
    return DB(os.path.join(d, "t.db"))


def device_id(db, device_uuid):
    return db.conn.execute("SELECT id FROM phone_devices WHERE device_uuid=?",
                           (device_uuid,)).fetchone()[0]


def register(db, name="Ahmed Mobile", device_uuid=None):
    """Register + owner-approve (the normal connected-phone path)."""
    device_uuid = device_uuid or str(uuidlib.uuid4())
    res = db.register_device(db.pairing_code(), name, device_uuid)
    assert res["pending_approval"] is True and res["device_code"] is None
    code = db.approve_phone_device(device_id(db, device_uuid))
    return device_uuid, code


def order(code="M1", seq=1, kind="order", client="Ahmed", phone="03001111111",
          items=None, client_id=None, oid=None, reason="", address=""):
    items = items if items is not None else [
        {"item_id": None, "name": "Sugar 1kg", "qty": 2, "unit": "Pcs", "price": 120}]
    no = f"{DM}-R-{code}-{seq:03d}" if kind == "return" else f"{DM}-{code}-{seq:03d}"
    return {"uuid": oid or str(uuidlib.uuid4()), "order_no": no, "kind": kind,
            "client_id": client_id, "client_name": client, "client_phone": phone,
            "client_address": address,
            "date": TODAY.isoformat(), "created_at": TODAY.isoformat(),
            "reason": reason, "original_bill_no": "", "items": items}


def synced_order_id(db, device_uuid, o):
    res = db.sync_orders(device_uuid, [o])
    assert res["confirmed"] == [o["uuid"]] and res["rejected"] == []
    return db.conn.execute("SELECT id FROM phone_orders WHERE uuid=?",
                           (o["uuid"],)).fetchone()[0]


def test_register_pairing_codes_and_reregister():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        with pytest.raises(SyncError) as e:
            db.register_device("000000" if db.pairing_code() != "000000" else "111111",
                               "X", str(uuidlib.uuid4()))
        assert e.value.status == 403
        codes = []
        first_uuid = None
        for i in range(5):
            u, code = register(db, f"Mobile {i + 1}")
            first_uuid = first_uuid or u
            codes.append(code)
        assert codes == ["M1", "M2", "M3", "M4", "M5"]
        # same device again: same code, name updated, no new device
        res = db.register_device(db.pairing_code(), "Ahmed New Name", first_uuid)
        assert res["device_code"] == "M1"
        assert len(db.phone_devices()) == 5
        assert db.phone_devices()[0]["name"] == "Ahmed New Name"
        db.conn.close()


def test_max_10_active_disabled_rejected_code_never_reused():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        uuids = [register(db)[0] for _ in range(10)]
        eleventh = str(uuidlib.uuid4())
        res = db.register_device(db.pairing_code(), "Eleventh", eleventh)
        assert res["pending_approval"] is True  # waits, does not connect
        with pytest.raises(ValueError, match="10 mobiles are already active"):
            db.approve_phone_device(device_id(db, eleventh))
        db.disable_phone_device(db.phone_devices()[0]["id"])  # M1 disabled
        # disabled device cannot catalog, sync or re-register
        with pytest.raises(SyncError) as e:
            db.catalog_for_device(uuids[0])
        assert e.value.status == 403
        with pytest.raises(SyncError):
            db.sync_orders(uuids[0], [order()])
        with pytest.raises(SyncError):
            db.register_device(db.pairing_code(), "Again", uuids[0])
        with pytest.raises(SyncError):  # unknown device
            db.catalog_for_device(str(uuidlib.uuid4()))
        # the waiting mobile may now be approved, but gets M11, never M1
        assert db.approve_phone_device(device_id(db, eleventh)) == "M11"
        db.conn.close()


def test_catalog_never_contains_purchase_price():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        # direct insert: add_item rightly blocks sale below purchase
        db.conn.execute("INSERT INTO items(name,stock,purchase,sale,barcode,unit)"
                        " VALUES('Sugar 1kg',100,987654,120,'8964001234567','Pcs')")
        db.conn.commit()
        db.find_or_create_client("Ahmed", "03001111111")
        u, _ = register(db)
        cat = db.catalog_for_device(u)
        blob = json.dumps(cat)
        assert "purchase" not in blob and "987654" not in blob
        assert cat["items"][0] == {"id": 1, "name": "Sugar 1kg", "sale": 120.0,
                                   "unit": "Pcs", "barcode": "8964001234567",
                                   "stock": 100.0}
        assert cat["clients"][0]["name"] == "Ahmed" and cat["server_time"]
        db.conn.close()


def test_sync_idempotent_mismatch_and_validation():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 100, 120)
        u, code = register(db)
        o = order(code)
        oid = synced_order_id(db, u, o)
        # re-sync same uuid: confirmed again, no duplicate row
        res = db.sync_orders(u, [o])
        assert res["confirmed"] == [o["uuid"]]
        assert db.conn.execute("SELECT COUNT(*) FROM phone_orders").fetchone()[0] == 1
        # order number of another mobile is rejected
        bad = order("M2", seq=2)
        res = db.sync_orders(u, [bad])
        assert res["confirmed"] == [] and res["rejected"][0]["uuid"] == bad["uuid"]
        # empty items / zero qty / missing client rejected
        for bad in (order(code, 3, items=[]),
                    order(code, 4, items=[{"name": "Sugar 1kg", "qty": 0, "price": 120}]),
                    order(code, 5, client="")):
            assert db.sync_orders(u, [bad])["rejected"]
        # status preserved on re-sync even after the bill is made
        db.make_bills_from_phone_orders([oid])
        assert db.sync_orders(u, [o])["confirmed"] == [o["uuid"]]
        row = db.conn.execute("SELECT status FROM phone_orders WHERE id=?",
                              (oid,)).fetchone()
        assert row[0] == "bill_made"
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 1
        db.conn.close()


def test_batch_bills_balance_chain_stock_and_no_duplicates():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        sugar = db.add_item("Sugar 1kg", 100, 100, 120)
        db.save_bill("BILL-000001", "20 Dec 2026", "Ahmed", "03001111111",
                     [{"name": "Sugar 1kg", "qty": 1, "price": 5000, "purchase": 100}],
                     0, 0, 0)  # existing balance 5000, stock 99
        u, code = register(db)
        client_id = db.find_client("Ahmed", "03001111111")["id"]
        o1 = order(code, 1, client_id=client_id, items=[
            {"item_id": sugar, "name": "Sugar 1kg", "qty": 2, "unit": "Pcs", "price": 120}])
        o2 = order(code, 2, client_id=client_id, items=[
            {"item_id": sugar, "name": "Sugar 1kg", "qty": 3, "unit": "Pcs", "price": 120}])
        ids = [synced_order_id(db, u, o1), synced_order_id(db, u, o2)]
        result = db.make_bills_from_phone_orders(ids)
        assert [m["bill_no"] for m in result["made"]] == ["BILL-000002", "BILL-000003"]
        assert result["flagged"] == []
        bills = db.conn.execute(
            "SELECT * FROM bills WHERE order_ref<>'' ORDER BY id").fetchall()
        assert [(b["subtotal"], b["previous"], b["balance"]) for b in bills] == [
            (240, 5000, 5240), (360, 5240, 5600)]  # balance chains per client
        assert [b["order_ref"] for b in bills] == [o1["order_no"], o2["order_no"]]
        assert db.search_items("Sugar")[0]["stock"] == 94  # 99 - 2 - 3
        assert db.next_bill_no() == "BILL-000004"
        # second batch call: no duplicate bills
        assert db.make_bills_from_phone_orders(ids) == {"made": [], "flagged": []}
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 3
        # printed marking, reprint keeps printed
        db.mark_phone_orders_printed(ids)
        db.mark_phone_orders_printed(ids)
        assert [r[0] for r in db.conn.execute(
            "SELECT status FROM phone_orders ORDER BY id")] == ["printed", "printed"]
        db.conn.close()


def test_stock_short_order_flagged_others_still_billed():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 5, 100, 120)
        db.add_item("Tea Leaves 250g", 10, 380, 450)
        u, code = register(db)
        big = order(code, 1, items=[
            {"name": "Sugar 1kg", "qty": 10, "unit": "Pcs", "price": 120}])
        small = order(code, 2, client="Bilal", phone="03212222222", items=[
            {"name": "Tea Leaves 250g", "qty": 1, "unit": "Pcs", "price": 450}])
        ids = [synced_order_id(db, u, big), synced_order_id(db, u, small)]
        result = db.make_bills_from_phone_orders(ids)
        assert [m["order_id"] for m in result["made"]] == [ids[1]]
        assert result["flagged"][0]["order_id"] == ids[0]
        assert "Stock Short" in result["flagged"][0]["reason"]
        row = db.conn.execute("SELECT status,reject_reason FROM phone_orders WHERE id=?",
                              (ids[0],)).fetchone()
        assert row[0] == "synced" and "Stock Short" in row[1]
        assert db.search_items("Sugar")[0]["stock"] == 5  # untouched
        # with reduce_stock off there is no stock flag
        db.set("reduce_stock", "0")
        result = db.make_bills_from_phone_orders([ids[0]])
        assert len(result["made"]) == 1 and result["flagged"] == []
        db.conn.close()


def _return_setup(db):
    db.add_item("Sugar 1kg", 100, 100, 120)
    u, code = register(db)
    return u, code


def test_return_approve_credit_bill_balance_and_stock():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        u, code = _return_setup(db)
        db.save_bill("BILL-000001", "20 Dec 2026", "Ahmed", "03001111111",
                     [{"name": "Sugar 1kg", "qty": 1, "price": 50000, "purchase": 100}],
                     0, 0, 0)  # balance 50000, stock 99
        old_bill = tuple(db.conn.execute("SELECT * FROM bills WHERE id=1").fetchone())
        ret = order(code, 1, kind="return", reason="Damaged", items=[
            {"name": "Sugar 1kg", "qty": 2, "unit": "Pcs", "price": 2500}])  # 5000
        oid = synced_order_id(db, u, ret)
        assert db.conn.execute("SELECT status FROM phone_orders WHERE id=?",
                               (oid,)).fetchone()[0] == "return_pending"
        result = db.approve_phone_return(oid)
        assert result["bill_no"] == "RET-000001"
        bill = db.conn.execute("SELECT * FROM bills WHERE id=?",
                               (result["bill_id"],)).fetchone()
        assert (bill["subtotal"], bill["previous"], bill["paid"], bill["balance"]) == \
            (-5000, 50000, 0, 45000)
        assert bill["order_ref"] == ret["order_no"]
        assert db.search_items("Sugar")[0]["stock"] == 101  # 99 + 2 back in
        assert db.next_bill_no() == "BILL-000002"  # RET does not eat BILL series
        # original bill row completely unchanged
        assert tuple(db.conn.execute("SELECT * FROM bills WHERE id=1").fetchone()) == old_bill
        # double approve: same bill, no duplicate, stock not added twice
        again = db.approve_phone_return(oid)
        assert again["bill_id"] == result["bill_id"] and again["already"]
        assert db.conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 2
        assert db.search_items("Sugar")[0]["stock"] == 101
        db.conn.close()


def test_return_cash_refund_keeps_zero_balance_and_reject():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        u, code = _return_setup(db)
        db.save_bill("BILL-000001", "20 Dec 2026", "Ahmed", "03001111111",
                     [{"name": "Sugar 1kg", "qty": 1, "price": 5000, "purchase": 100}],
                     0, 0, 5000)  # fully paid, balance 0
        ret = order(code, 1, kind="return", items=[
            {"name": "Sugar 1kg", "qty": 1, "unit": "Pcs", "price": 5000}])
        oid = synced_order_id(db, u, ret)
        result = db.approve_phone_return(oid, cash_refund=True)
        bill = db.conn.execute("SELECT * FROM bills WHERE id=?",
                               (result["bill_id"],)).fetchone()
        assert bill["paid"] == -5000 and bill["balance"] == 0
        # reject flow
        ret2 = order(code, 2, kind="return", items=[
            {"name": "Sugar 1kg", "qty": 1, "unit": "Pcs", "price": 120}])
        oid2 = synced_order_id(db, u, ret2)
        db.reject_phone_return(oid2, "Item used")
        row = db.conn.execute("SELECT status,reject_reason FROM phone_orders WHERE id=?",
                              (oid2,)).fetchone()
        assert tuple(row) == ("return_rejected", "Item used")
        with pytest.raises(ValueError):
            db.approve_phone_return(oid2)
        db.conn.close()


def test_client_phone_orders_history():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        u, code = register(db)
        oid = synced_order_id(db, u, order(code, 1))
        client_id = db.conn.execute("SELECT client_id FROM phone_orders WHERE id=?",
                                    (oid,)).fetchone()[0]
        rows = db.client_phone_orders(client_id)
        assert [r["id"] for r in rows] == [oid]
        assert db.client_phone_orders(99999) == []
        db.conn.close()


def test_pdf_shows_order_ref_and_negative_return():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "ret.pdf")
        make_pdf(p, {"shop_name": "Test Shop", "shop_phone": "", "shop_address": ""},
                 {"bill_no": "RET-000001", "bill_date": "24 Dec 2026",
                  "client": "Ahmed", "phone": "0300", "subtotal": -5000,
                  "discount": 0, "previous": 0, "grand": -5000, "paid": -5000,
                  "balance": 0, "order_ref": f"{DM}-R-M1-001"},
                 [{"name": "Sugar", "qty": -2, "price": 2500, "unit": "Pcs"}])
        with open(p, "rb") as fh:  # close before temp-dir cleanup (Windows)
            data = fh.read()
        assert data[:4] == b"%PDF"
        assert f"Order: {DM}-R-M1-001".encode() in data
        assert b"-5,000" in data


def _http(method, url, body=None):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        finally:
            e.close()


def test_http_server_end_to_end_ephemeral_port():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = DB(path)
        db.add_item("Sugar 1kg", 100, 100, 120)
        code = db.pairing_code()
        db.conn.close()
        server, thread = start_sync_server(path, host="127.0.0.1", port=0)
        # Non-daemon handler threads: server_close() then joins them, so
        # every per-request DB connection is closed before the temp dir
        # is removed (Windows locks files that are still open).
        server.daemon_threads = False
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            status, body = _http("GET", base + "/api/health")
            assert status == 200 and body["ok"] is True and body["shop_name"]
            device_uuid = str(uuidlib.uuid4())
            status, body = _http("POST", base + "/api/register",
                                 {"pairing_code": "000000" if code != "000000" else "111111",
                                  "mobile_name": "Ahmed Mobile",
                                  "device_uuid": device_uuid})
            assert status == 403 and body["error"] == "Wrong pairing code"
            status, _ = _http("GET", base + f"/api/catalog?device_uuid={device_uuid}")
            assert status == 403  # not registered yet
            status, body = _http("POST", base + "/api/register",
                                 {"pairing_code": code, "mobile_name": "Ahmed Mobile",
                                  "device_uuid": device_uuid})
            assert status == 200 and body["pending_approval"] is True
            assert body["device_code"] is None
            status, body = _http("GET", base + f"/api/catalog?device_uuid={device_uuid}")
            assert status == 403 and body["pending_approval"] is True
            assert body["error"] == "Waiting for owner approval on PC"
            db2 = DB(path)  # owner approves on the PC
            assert db2.approve_phone_device(device_id(db2, device_uuid)) == "M1"
            db2.conn.close()
            status, body = _http("POST", base + "/api/register",
                                 {"pairing_code": code, "mobile_name": "Ahmed Mobile",
                                  "device_uuid": device_uuid})
            assert status == 200 and body["device_code"] == "M1"
            status, body = _http("GET", base + f"/api/catalog?device_uuid={device_uuid}")
            assert status == 200 and body["items"][0]["name"] == "Sugar 1kg"
            assert "purchase" not in json.dumps(body)
            o = order("M1", 1)
            status, body = _http("POST", base + "/api/sync",
                                 {"device_uuid": device_uuid, "orders": [o]})
            assert status == 200 and body["confirmed"] == [o["uuid"]]
            assert body["catalog"]["items"]
            status, _ = _http("GET", base + "/api/nope")
            assert status == 404
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_pending_approval_blocks_until_owner_approves():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 100, 120)
        u = str(uuidlib.uuid4())
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", u)
        assert res["pending_approval"] is True and res["device_code"] is None
        # correct pairing code alone: catalog and sync both blocked
        with pytest.raises(SyncError) as e:
            db.catalog_for_device(u)
        assert e.value.status == 403 and e.value.payload["pending_approval"]
        with pytest.raises(SyncError):
            db.sync_orders(u, [order("M1", 1)])
        # polling re-register while pending: same state, no duplicate row
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", u)
        assert res["pending_approval"] is True
        assert len(db.phone_devices()) == 1
        assert db.phone_devices()[0]["code"] is None  # no code burned
        # owner approves -> code assigned, sync works, re-register gives code
        assert db.approve_phone_device(device_id(db, u)) == "M1"
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", u)
        assert res["device_code"] == "M1" and res["pending_approval"] is False
        synced_order_id(db, u, order("M1", 1))
        db.conn.close()


def test_rejected_registration_stays_blocked():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        u = str(uuidlib.uuid4())
        db.register_device(db.pairing_code(), "Unknown Mobile", u)
        db.reject_phone_device(device_id(db, u))
        with pytest.raises(SyncError):
            db.catalog_for_device(u)
        with pytest.raises(SyncError):  # cannot silently re-register
            db.register_device(db.pairing_code(), "Unknown Mobile", u)
        with pytest.raises(ValueError):  # and cannot be approved after reject
            db.approve_phone_device(device_id(db, u))
        db.conn.close()


def test_reinstall_new_uuid_new_code_history_unchanged():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 100, 120)
        old_uuid, old_code = register(db, "Ahmed Mobile")
        oid = synced_order_id(db, old_uuid, order(old_code, 1))
        # uninstall/reinstall: same phone, same name, NEW device_uuid
        new_uuid = str(uuidlib.uuid4())
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", new_uuid)
        assert res["pending_approval"] is True  # never connects silently
        assert db.approve_phone_device(device_id(db, new_uuid)) == "M2"
        synced_order_id(db, new_uuid, order("M2", 1))
        # old code/history stay on the PC, untouched
        rows = db.conn.execute(
            "SELECT order_no,device_code,status FROM phone_orders ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [(f"{DM}-M1-001", "M1", "synced"),
                                            (f"{DM}-M2-001", "M2", "synced")]
        # old device is disableable; its history still remains
        db.disable_phone_device(device_id(db, old_uuid))
        with pytest.raises(SyncError):
            db.sync_orders(old_uuid, [order("M1", 2)])
        assert db.conn.execute(
            "SELECT COUNT(*) FROM phone_orders WHERE id=?", (oid,)).fetchone()[0] == 1
        db.conn.close()


def test_restore_old_code_after_disable_blocked_while_active():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 100, 120)
        old_uuid, old_code = register(db, "Ahmed Mobile")
        assert old_code == "M1"
        synced_order_id(db, old_uuid, order("M1", 1))
        # reinstalled phone registers (new uuid), owner wants M1 back
        new_uuid = str(uuidlib.uuid4())
        db.register_device(db.pairing_code(), "Ahmed Mobile", new_uuid)
        # blocked while the old device is still active
        with pytest.raises(ValueError, match="still active"):
            db.approve_phone_device(device_id(db, new_uuid), restore_code="M1")
        with pytest.raises(ValueError, match="does not exist"):
            db.approve_phone_device(device_id(db, new_uuid), restore_code="M9")
        # owner disables old device, then restore succeeds
        db.disable_phone_device(device_id(db, old_uuid))
        assert db.approve_phone_device(device_id(db, new_uuid),
                                       restore_code="M1") == "M1"
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", new_uuid)
        assert res["device_code"] == "M1"
        # new orders continue under M1; history under M1 intact
        synced_order_id(db, new_uuid, order("M1", 2))
        rows = db.conn.execute(
            "SELECT order_no FROM phone_orders WHERE device_code='M1'"
            " ORDER BY id").fetchall()
        assert [r[0] for r in rows] == [f"{DM}-M1-001", f"{DM}-M1-002"]
        # default approval still gives a fresh new code (M2, not reused M1)
        third = str(uuidlib.uuid4())
        db.register_device(db.pairing_code(), "Bilal Mobile", third)
        assert db.approve_phone_device(device_id(db, third)) == "M2"
        db.conn.close()


def test_active_limit_only_phone_changes_never_fill_it():
    """Changing phone 15 times: limit is 10 ACTIVE, not lifetime.
    Codes keep rising (M11, M12...), disabling frees a slot, and the
    disabled phone's order history stays on the PC."""
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 100, 120)
        codes = []
        for i in range(15):
            u, code = register(db, f"Phone {i + 1}")
            codes.append(code)
            if i == 0:  # history under M1 must survive disabling
                synced_order_id(db, u, order(code=code))
            # owner disables the old phone before the next change;
            # only one phone is ever active in this cycle
            db.disable_phone_device(device_id(db, u))
        assert codes == [f"M{i + 1}" for i in range(15)]
        active = db.conn.execute(
            "SELECT COUNT(*) FROM phone_devices WHERE status='active'"
        ).fetchone()[0]
        assert active == 0
        hist = db.phone_orders("order", None, "M1", "")
        assert len(hist) == 1 and hist[0]["device_code"] == "M1"
        db.conn.close()


def test_device_is_stale_30_days():
    from datetime import timedelta
    assert device_is_stale((TODAY - timedelta(days=30)).isoformat(), TODAY)
    assert device_is_stale((TODAY - timedelta(days=90)).isoformat(), TODAY)
    assert not device_is_stale((TODAY - timedelta(days=29)).isoformat(), TODAY)
    assert not device_is_stale("", TODAY)
    assert not device_is_stale("not-a-date", TODAY)


def test_sync_payload_shop_name_clients_address_balance_items_stock():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.set("shop_name", "Manzoor Traders")
        db.add_item("Sugar 1kg", 100, 80, 120)
        db.save_bill("BILL-000001", "27 Dec 2026", "Ahmed Ali", "03001111111",
                     [{"name": "Sugar 1kg", "qty": 1, "price": 1680,
                       "purchase": 80}], 0, 0, 0)
        cid = db.find_client("Ahmed Ali", "03001111111")["id"]
        db.update_client(cid, "Ahmed Ali", "03001111111", "Stadium Road, Okara")
        db.find_or_create_client("Bilal Ahmed", "03001234567",
                                 address="Katchery Bazar")
        u, code = register(db)
        # hello/catalog payload
        cat = db.catalog_for_device(u)
        assert cat["shop_name"] == "Manzoor Traders"
        by_name = {c["name"]: c for c in cat["clients"]}
        assert by_name["Ahmed Ali"] == {
            "id": cid, "code": db.client_code(cid), "name": "Ahmed Ali",
            "phone": "03001111111", "address": "Stadium Road, Okara",
            "balance": 1680.0}
        assert by_name["Bilal Ahmed"]["address"] == "Katchery Bazar"
        assert by_name["Bilal Ahmed"]["balance"] == 0.0
        assert by_name["Bilal Ahmed"]["code"].startswith("C-")
        assert cat["items"][0]["name"] == "Sugar 1kg"
        assert cat["items"][0]["stock"] == 99.0
        assert "purchase" not in json.dumps(cat)
        # approved re-register (hello) carries the same payload;
        # a pending phone still gets no clients/items
        res = db.register_device(db.pairing_code(), "Ahmed Mobile", u)
        assert res["shop_name"] == "Manzoor Traders"
        assert res["clients"] == cat["clients"] and res["items"] == cat["items"]
        pending = db.register_device(db.pairing_code(), "New Mobile",
                                     str(uuidlib.uuid4()))
        assert pending["shop_name"] == "Manzoor Traders"
        assert "clients" not in pending and "items" not in pending
        # sync response carries shop/clients/items at top level + catalog
        res = db.sync_orders(u, [order(code, 1, client_id=cid,
                                       client="Ahmed Ali")])
        assert res["confirmed"] and res["shop_name"] == "Manzoor Traders"
        assert res["clients"] == res["catalog"]["clients"]
        assert res["items"] == res["catalog"]["items"]
        db.conn.close()


def test_order_sync_updates_client_phone_address_never_wipes_empty():
    with tempfile.TemporaryDirectory() as d:
        db = make_db(d)
        db.add_item("Sugar 1kg", 100, 80, 120)
        cid = db.find_or_create_client("Ahmed Ali", "03001111111",
                                       address="Old Address")
        u, code = register(db)
        # mobile sends new phone + address for the known client
        o1 = order(code, 1, client_id=cid, client="Ahmed Ali",
                   phone="03009998888", address="Stadium Road, Okara")
        res = db.sync_orders(u, [o1])
        assert res["confirmed"] == [o1["uuid"]]
        row = db.conn.execute(
            "SELECT phone,address FROM clients WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("03009998888", "Stadium Road, Okara")
        # sync response catalog already shows the updated client
        sent = [c for c in res["clients"] if c["id"] == cid][0]
        assert sent["phone"] == "03009998888"
        assert sent["address"] == "Stadium Road, Okara"
        # empty phone/address on a later order never wipes saved data
        o2 = order(code, 2, client_id=cid, client="Ahmed Ali",
                   phone="", address="")
        assert db.sync_orders(u, [o2])["confirmed"] == [o2["uuid"]]
        row = db.conn.execute(
            "SELECT phone,address FROM clients WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("03009998888", "Stadium Road, Okara")
        # only address sent: phone kept; only phone sent: address kept
        o3 = order(code, 3, client_id=cid, client="Ahmed Ali",
                   phone="", address="Church Road")
        db.sync_orders(u, [o3])
        o4 = order(code, 4, client_id=cid, client="Ahmed Ali",
                   phone="03007776666", address="")
        db.sync_orders(u, [o4])
        row = db.conn.execute(
            "SELECT phone,address FROM clients WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("03007776666", "Church Road")
        # brand-new client created from a mobile order keeps phone+address
        o5 = order(code, 5, client="New Client", phone="03210001111",
                   address="College Road")
        db.sync_orders(u, [o5])
        row = db.find_client("New Client", "03210001111")
        assert row is not None and row["address"] == "College Road"
        # rejected order (no items) must not change the client
        bad = order(code, 6, client_id=cid, client="Ahmed Ali",
                    phone="03000000001", address="Wrong Address", items=[])
        assert db.sync_orders(u, [bad])["rejected"]
        row = db.conn.execute(
            "SELECT phone,address FROM clients WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("03007776666", "Church Road")
        db.conn.close()


def test_http_hello_endpoint_returns_shop_clients_items():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = DB(path)
        db.set("shop_name", "Manzoor Traders")
        db.add_item("Sugar 1kg", 100, 80, 120)
        db.find_or_create_client("Ahmed Ali", "03001111111",
                                 address="Stadium Road, Okara")
        u, _code = register(db)
        db.conn.close()
        server, thread = start_sync_server(path, host="127.0.0.1", port=0)
        server.daemon_threads = False
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            status, body = _http("GET", base + f"/api/hello?device_uuid={u}")
            assert status == 200 and body["shop_name"] == "Manzoor Traders"
            assert body["clients"][0]["address"] == "Stadium Road, Okara"
            assert body["clients"][0]["balance"] == 0.0
            assert body["items"][0]["stock"] == 100.0
            status, body = _http("POST", base + "/api/hello",
                                 {"device_uuid": u})
            assert status == 200 and body["shop_name"] == "Manzoor Traders"
            # unknown device gets no client list
            status, body = _http(
                "GET", base + f"/api/hello?device_uuid={uuidlib.uuid4()}")
            assert status == 403 and "clients" not in body
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_qr_matrix_and_pairing_url():
    from main import deep_link_url, pairing_url, qr_matrix
    # QR payload is plain http - phone Cameras ignore billing:// QRs.
    url = pairing_url("192.168.100.205", "751488", "Manzoor Traders")
    assert url == ("http://192.168.100.205:8765/pair"
                   "?code=751488&shop=Manzoor+Traders")
    assert not url.startswith("billing://")
    # Deep link lives only on the /pair page Connect button.
    link = deep_link_url("192.168.100.205", "751488", "Manzoor Traders")
    assert link.startswith("billing://pair?ip=192.168.100.205")
    assert "code=751488" in link and "shop=Manzoor+Traders" in link
    m = qr_matrix(url)
    assert len(m) == len(m[0]) and len(m) >= 21
    assert m[0][:7] == [1, 1, 1, 1, 1, 1, 1]  # finder top row
    assert qr_matrix("HELLO") != qr_matrix("HELLO!")


def test_pair_page_connect_button_and_old_qr():
    from main import pair_page_html
    page = pair_page_html("192.168.42.55", "751488", "Manzoor Traders")
    assert ">Connect</a>" in page
    assert "billing://pair?ip=192.168.42.55" in page
    assert "code=751488" in page
    assert "window.location.href" in page  # auto-redirect attempt
    # JS redirect URL must carry real & separators, not &amp;
    assert "&code=751488" in page.split("window.location.href")[1]
    assert "Manzoor Traders" in page
    old = pair_page_html("192.168.42.55", "000000", "Shop", valid=False)
    assert ">Connect</a>" not in old and "billing://" not in old
    assert "purana" in old
    # Shop name is escaped, never raw HTML.
    xss = pair_page_html("192.168.1.2", "751488", "<b>Shop</b>")
    assert "<b>Shop</b>" not in xss and "&lt;b&gt;" in xss


def test_http_pair_endpoint_serves_connect_page():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = DB(path)
        db.set("shop_name", "Manzoor Traders")
        code = db.pairing_code()
        db.conn.close()
        server, thread = start_sync_server(path, host="127.0.0.1", port=0)
        server.daemon_threads = False
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(
                    base + f"/pair?code={code}&shop=X", timeout=5) as r:
                assert r.status == 200
                assert "text/html" in r.headers["Content-Type"]
                page = r.read().decode()
            assert ">Connect</a>" in page
            # Host header IP (the one phone reached) goes in deep link.
            assert "billing://pair?ip=127.0.0.1" in page
            assert f"code={code}" in page
            with urllib.request.urlopen(
                    base + "/pair?code=wrong", timeout=5) as r:
                page = r.read().decode()
            assert ">Connect</a>" not in page and "purana" in page
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_local_ips_wifi_wire_choice():
    from main import _ip_kind, local_ips
    ips = local_ips(["192.168.100.205", "192.168.42.55",
                     "192.168.100.205", "127.0.0.1", "169.254.1.1",
                     "10.0.0.5", "bad"])
    assert ips[0] == "192.168.100.205"          # default route first
    assert "192.168.42.55" in ips and "10.0.0.5" in ips
    assert "127.0.0.1" not in ips and len(ips) == len(set(ips))
    assert _ip_kind("192.168.42.55") == "Wire"   # USB tethering
    assert _ip_kind("172.20.10.3") == "Wire"
    assert _ip_kind("192.168.100.205") == "WiFi"


def test_firewall_rule_once_and_elevate():
    from main import ensure_firewall_rule
    calls = []

    class R:
        def __init__(self, rc, out=""):
            self.returncode, self.stdout = rc, out

    class FakeDB:
        def __init__(self):
            self.data = {}
        def get(self, k, d=""):
            return self.data.get(k, d)
        def set(self, k, v):
            self.data[k] = v

    db = FakeDB()
    def runner(args):
        calls.append(args)
        return R(1) if "show" in args else R(1)  # add refused
    out = ensure_firewall_rule(db, platform="win32", frozen=True,
                               runner=runner, elevate=lambda a: True)
    assert out == "elevated" and db.data["firewall_rule_done"] == "1"
    assert any("localport=8765" in " ".join(c) for c in calls)
    # remembered: no second attempt / UAC nag
    calls.clear()
    assert ensure_firewall_rule(db, platform="win32", frozen=True,
                                runner=runner) == "done"
    assert calls == []
    assert ensure_firewall_rule(None, platform="linux",
                                frozen=True) == "skipped"


def test_phone_orders_hides_ip_and_pairing_code():
    src = (Path(__file__).with_name("main.py")).read_text(encoding="utf-8")
    assert 'text="Show QR Code"' in src
    assert 'text="Pairing Code:"' not in src
    assert 'text="New Code"' not in src
    assert "po_code_lbl" not in src
    assert 'info.config(text=shop)' in src
    assert "_ip_kind(addr)" in src and "local_ips()" in src
    assert 'sync_state["text"] = "Sync server: On"' in src
