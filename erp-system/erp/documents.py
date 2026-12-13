"""Purchasing (PO -> goods receipt -> bill -> payment) and Sales (SO -> delivery -> invoice -> receipt).
Each step posts its own journal and stock movement in the caller's transaction."""
from datetime import date as _date, timedelta
from .db import ERPError, cents, qty_of
from . import accounting as acc, inventory as inv

def setting(db, key, default):
    r = db.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
    return r["value"] if r else default

def vat_for(db, item):
    return float(item["vat_rate"]) if setting(db,"vat_registered","1") == "1" else 0.0

def vat_amount(amount, rate):
    return round(amount * rate / 100)

def due(date, days):
    return (_date.fromisoformat(date) + timedelta(days=int(days))).isoformat()

def settle_status(total, paid, credited):
    """Status of an invoice/bill from what was paid in cash and what was credited back."""
    if credited >= total: return "credited"
    if paid + credited >= total: return "paid"
    return "partial" if paid + credited > 0 else "open"

def party(db, pid, kind):
    p = db.execute("SELECT * FROM parties WHERE id=? AND kind=? AND active=1",(pid,kind)).fetchone()
    if not p: raise ERPError(f"{kind.title()} not found",404)
    return p

def pay_account(method):
    if method not in ("cash","bank"): raise ERPError("Payment method must be 'cash' or 'bank'")
    return method

# ------------------------------------------------------------------ purchasing
def create_po(db, user, d):
    party(db, d.get("supplier_id"), "supplier")
    if not d.get("lines"): raise ERPError("A purchase order needs at least one line")
    date = acc.check_date(d.get("date"))
    prepared, total = [], 0
    for l in d["lines"]:
        it = inv.require_item(db, l.get("item_id"))
        q, cost = qty_of(l.get("qty")), cents(l.get("unit_cost"))
        rate = vat_for(db, it)
        amt = round(q * cost)
        total += amt + vat_amount(amt, rate)
        prepared.append((it["id"], q, cost, rate))
    no = acc.next_no(db, "PO")
    pid = db.execute("INSERT INTO purchase_orders(no,supplier_id,date,status,total,created_by,notes) VALUES(?,?,?,?,?,?,?)",
        (no, d["supplier_id"], date, "draft", total, user, d.get("notes"))).lastrowid
    for it_id, q, cost, rate in prepared:
        db.execute("INSERT INTO po_lines(po_id,item_id,qty,unit_cost,vat_rate) VALUES(?,?,?,?,?)",(pid,it_id,q,cost,rate))
    return pid

def get_po(db, po_id, status_in=None):
    po = db.execute("SELECT * FROM purchase_orders WHERE id=?",(po_id,)).fetchone()
    if not po: raise ERPError("Purchase order not found",404)
    if status_in and po["status"] not in status_in:
        raise ERPError(f"Purchase order is {po['status']}; expected {' or '.join(status_in)}")
    return po

def submit_po(db, user, po_id):
    po = get_po(db, po_id, ["draft"])
    limit = int(setting(db,"po_approval_limit","10000000"))
    status = "pending_approval" if po["total"] > limit else "approved"
    db.execute("UPDATE purchase_orders SET status=?, approved_by=? WHERE id=?",
               (status, "auto" if status=="approved" else None, po_id))
    return status

def approve_po(db, user, po_id):
    po = get_po(db, po_id, ["pending_approval"])
    if po["created_by"] == user and setting(db,"allow_self_approval","0") != "1":
        raise ERPError("Segregation of duties: you cannot approve your own purchase order",403)
    db.execute("UPDATE purchase_orders SET status='approved', approved_by=? WHERE id=?",(user,po_id))

def cancel_po(db, po_id):
    get_po(db, po_id, ["draft","pending_approval"])
    db.execute("UPDATE purchase_orders SET status='cancelled' WHERE id=?",(po_id,))

def receive_po(db, user, po_id, d):
    po = get_po(db, po_id, ["approved","partially_received"])
    inv.require_wh(db, d.get("warehouse_id"))
    date = acc.check_date(d.get("date"))
    plines = {l["id"]: l for l in db.execute("SELECT * FROM po_lines WHERE po_id=?",(po_id,)).fetchall()}
    req = d.get("lines") or [{"line_id": i, "qty": l["qty"]-l["received_qty"]} for i,l in plines.items() if l["qty"]-l["received_qty"] > 1e-9]
    if not req: raise ERPError("Nothing left to receive")
    gr_no = acc.next_no(db, "GRN")
    gr = db.execute("INSERT INTO goods_receipts(no,po_id,warehouse_id,date,created_by) VALUES(?,?,?,?,?)",
                    (gr_no, po_id, d["warehouse_id"], date, user)).lastrowid
    total = 0
    for r in req:
        l = plines.get(r.get("line_id"))
        if not l: raise ERPError("Line does not belong to this purchase order")
        q = qty_of(r.get("qty"))
        remaining = round(l["qty"] - l["received_qty"], 3)
        if q > remaining + 1e-9: raise ERPError(f"Cannot receive {q}; only {remaining} remaining on a line")
        full = abs(q - remaining) < 1e-9
        value = (round(l["qty"] * l["unit_cost"]) - l["received_value"]) if full else round(q * l["unit_cost"])
        inv.receive(db, date, l["item_id"], d["warehouse_id"], q, value, "GRN", gr)
        db.execute("INSERT INTO gr_lines(gr_id,po_line_id,item_id,qty,value) VALUES(?,?,?,?,?)",(gr,l["id"],l["item_id"],q,value))
        db.execute("UPDATE po_lines SET received_qty=ROUND(received_qty+?,3), received_value=received_value+? WHERE id=?",(q,value,l["id"]))
        total += value
    acc.post_journal(db, date, f"Goods received {gr_no} for {po['no']}",
                     [("inventory", total, 0), ("grni", 0, total)], "GRN", gr, user)
    done = db.execute("SELECT COUNT(*) FROM po_lines WHERE po_id=? AND qty-received_qty>0.0005",(po_id,)).fetchone()[0] == 0
    db.execute("UPDATE purchase_orders SET status=? WHERE id=?",("received" if done else "partially_received", po_id))
    return gr

def bill_po(db, user, po_id, d):
    po = get_po(db, po_id, ["partially_received","received"])
    date = acc.check_date(d.get("date"))
    sub = vat = 0
    todo = []
    for l in db.execute("SELECT * FROM po_lines WHERE po_id=?",(po_id,)).fetchall():
        amt = l["received_value"] - l["billed_value"]
        if amt > 0:
            v = vat_amount(amt, l["vat_rate"]); sub += amt; vat += v; todo.append((l["id"], amt))
    if not todo: raise ERPError("Nothing to bill: all received goods are already billed")
    no = acc.next_no(db, "BILL")
    bid = db.execute("INSERT INTO bills(no,supplier_id,po_id,supplier_ref,date,due_date,subtotal,vat,total,status) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (no, po["supplier_id"], po_id, d.get("supplier_ref"), date, due(date, d.get("due_days", 30)), sub, vat, sub+vat, "open")).lastrowid
    for lid, amt in todo:
        db.execute("UPDATE po_lines SET billed_value=billed_value+? WHERE id=?",(amt,lid))
    acc.post_journal(db, date, f"Supplier bill {no} for {po['no']}",
                     [("grni", sub, 0), ("vat_in", vat, 0), ("ap", 0, sub+vat)], "BILL", bid, user)
    return bid

def pay_bill(db, user, bill_id, d):
    b = db.execute("SELECT * FROM bills WHERE id=?",(bill_id,)).fetchone()
    if not b: raise ERPError("Bill not found",404)
    amount = cents(d.get("amount")); method = pay_account(d.get("method","bank")); date = acc.check_date(d.get("date"))
    if amount <= 0: raise ERPError("Payment must be greater than zero")
    if amount > b["total"] - b["paid"] - b["credited"]: raise ERPError("Payment exceeds the outstanding balance")
    no = acc.next_no(db, "PAY")
    jid = acc.post_journal(db, date, f"Payment {no} for {b['no']}", [("ap", amount, 0), (method, 0, amount)], "PAY", bill_id, user)
    db.execute("INSERT INTO payments(no,kind,party_id,doc_type,doc_id,date,amount,wht,method,journal_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (no,"disbursement",b["supplier_id"],"bill",bill_id,date,amount,0,method,jid,user))
    paid = b["paid"] + amount
    db.execute("UPDATE bills SET paid=?, status=? WHERE id=?",(paid, settle_status(b["total"], paid, b["credited"]), bill_id))
    return no

# ----------------------------------------------------------------------- sales
def create_so(db, user, d):
    party(db, d.get("customer_id"), "customer")
    if not d.get("lines"): raise ERPError("A sales order needs at least one line")
    date = acc.check_date(d.get("date"))
    prepared, total = [], 0
    for l in d["lines"]:
        it = inv.require_item(db, l.get("item_id"))
        q = qty_of(l.get("qty"))
        price = cents(l["unit_price"]) if l.get("unit_price") not in (None,"") else it["sale_price"]
        rate = vat_for(db, it)
        amt = round(q * price)
        total += amt + vat_amount(amt, rate)
        prepared.append((it["id"], q, price, rate))
    no = acc.next_no(db, "SO")
    sid = db.execute("INSERT INTO sales_orders(no,customer_id,date,status,total,created_by,notes) VALUES(?,?,?,?,?,?,?)",
        (no, d["customer_id"], date, "draft", total, user, d.get("notes"))).lastrowid
    for it_id, q, price, rate in prepared:
        db.execute("INSERT INTO so_lines(so_id,item_id,qty,unit_price,vat_rate) VALUES(?,?,?,?,?)",(sid,it_id,q,price,rate))
    return sid

def get_so(db, so_id, status_in=None):
    so = db.execute("SELECT * FROM sales_orders WHERE id=?",(so_id,)).fetchone()
    if not so: raise ERPError("Sales order not found",404)
    if status_in and so["status"] not in status_in:
        raise ERPError(f"Sales order is {so['status']}; expected {' or '.join(status_in)}")
    return so

def customer_outstanding(db, cid):
    return db.execute("SELECT COALESCE(SUM(total-paid-credited),0) FROM invoices WHERE customer_id=?",(cid,)).fetchone()[0]

def confirm_so(db, so_id):
    so = get_so(db, so_id, ["draft"])
    c = db.execute("SELECT credit_limit FROM parties WHERE id=?",(so["customer_id"],)).fetchone()
    if c["credit_limit"] > 0 and customer_outstanding(db, so["customer_id"]) + so["total"] > c["credit_limit"]:
        raise ERPError("Credit limit exceeded for this customer",409)
    db.execute("UPDATE sales_orders SET status='confirmed' WHERE id=?",(so_id,))

def cancel_so(db, so_id):
    get_so(db, so_id, ["draft","confirmed"])
    if db.execute("SELECT 1 FROM so_lines WHERE so_id=? AND delivered_qty>0",(so_id,)).fetchone():
        raise ERPError("Cannot cancel: goods already delivered")
    db.execute("UPDATE sales_orders SET status='cancelled' WHERE id=?",(so_id,))

def deliver_so(db, user, so_id, d):
    so = get_so(db, so_id, ["confirmed","partially_delivered"])
    inv.require_wh(db, d.get("warehouse_id"))
    date = acc.check_date(d.get("date"))
    lines = {l["id"]: l for l in db.execute("SELECT * FROM so_lines WHERE so_id=?",(so_id,)).fetchall()}
    req = d.get("lines") or [{"line_id": i, "qty": l["qty"]-l["delivered_qty"]} for i,l in lines.items() if l["qty"]-l["delivered_qty"] > 1e-9]
    if not req: raise ERPError("Nothing left to deliver")
    no = acc.next_no(db, "DN")
    dn = db.execute("INSERT INTO deliveries(no,so_id,warehouse_id,date,created_by) VALUES(?,?,?,?,?)",
                    (no, so_id, d["warehouse_id"], date, user)).lastrowid
    cost_total = 0
    for r in req:
        l = lines.get(r.get("line_id"))
        if not l: raise ERPError("Line does not belong to this sales order")
        q = qty_of(r.get("qty"))
        if q > round(l["qty"]-l["delivered_qty"],3) + 1e-9: raise ERPError("Cannot deliver more than ordered")
        cost_total += inv.issue(db, date, l["item_id"], d["warehouse_id"], q, "DN", dn)
        db.execute("UPDATE so_lines SET delivered_qty=ROUND(delivered_qty+?,3) WHERE id=?",(q,l["id"]))
    if cost_total > 0:
        acc.post_journal(db, date, f"Delivery {no} for {so['no']}", [("cogs", cost_total, 0), ("inventory", 0, cost_total)], "DN", dn, user)
    done = db.execute("SELECT COUNT(*) FROM so_lines WHERE so_id=? AND qty-delivered_qty>0.0005",(so_id,)).fetchone()[0] == 0
    db.execute("UPDATE sales_orders SET status=? WHERE id=?",("delivered" if done else "partially_delivered", so_id))
    return dn

def invoice_so(db, user, so_id, d):
    so = get_so(db, so_id, ["partially_delivered","delivered"])
    date = acc.check_date(d.get("date"))
    rows, sub, vat = [], 0, 0
    for l in db.execute("SELECT * FROM so_lines WHERE so_id=?",(so_id,)).fetchall():
        q = round(l["delivered_qty"] - l["invoiced_qty"], 3)
        if q > 0:
            amt = round(q * l["unit_price"]); sub += amt; vat += vat_amount(amt, l["vat_rate"]); rows.append((l, q, amt))
    if not rows: raise ERPError("Nothing to invoice: all delivered goods are already invoiced")
    no = acc.next_no(db, "INV")
    iid = db.execute("INSERT INTO invoices(no,customer_id,so_id,date,due_date,subtotal,vat,total,status) VALUES(?,?,?,?,?,?,?,?,?)",
        (no, so["customer_id"], so_id, date, due(date, d.get("due_days", 30)), sub, vat, sub+vat, "open")).lastrowid
    for l, q, amt in rows:
        db.execute("INSERT INTO invoice_lines(invoice_id,item_id,qty,unit_price,vat_rate,amount) VALUES(?,?,?,?,?,?)",
                   (iid,l["item_id"],q,l["unit_price"],l["vat_rate"],amt))
        db.execute("UPDATE so_lines SET invoiced_qty=ROUND(invoiced_qty+?,3) WHERE id=?",(q,l["id"]))
    acc.post_journal(db, date, f"Sales invoice {no} for {so['no']}",
                     [("ar", sub+vat, 0), ("sales", 0, sub), ("vat_out", 0, vat)], "INV", iid, user)
    fully = db.execute("SELECT COUNT(*) FROM so_lines WHERE so_id=? AND qty-invoiced_qty>0.0005",(so_id,)).fetchone()[0] == 0
    if fully: db.execute("UPDATE sales_orders SET status='invoiced' WHERE id=?",(so_id,))
    return iid

def pay_invoice(db, user, inv_id, d):
    i = db.execute("SELECT * FROM invoices WHERE id=?",(inv_id,)).fetchone()
    if not i: raise ERPError("Invoice not found",404)
    amount = cents(d.get("amount")); wht = cents(d.get("wht", 0)); method = pay_account(d.get("method","bank"))
    date = acc.check_date(d.get("date"))
    if amount + wht <= 0: raise ERPError("Receipt must be greater than zero")
    if amount + wht > i["total"] - i["paid"] - i["credited"]: raise ERPError("Receipt exceeds the outstanding balance")
    no = acc.next_no(db, "RCT")
    jid = acc.post_journal(db, date, f"Receipt {no} for {i['no']}",
        [(method, amount, 0), ("wht_recv", wht, 0), ("ar", 0, amount+wht)], "RCT", inv_id, user)
    db.execute("INSERT INTO payments(no,kind,party_id,doc_type,doc_id,date,amount,wht,method,journal_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (no,"receipt",i["customer_id"],"invoice",inv_id,date,amount,wht,method,jid,user))
    paid = i["paid"] + amount + wht
    db.execute("UPDATE invoices SET paid=?, status=? WHERE id=?",(paid, settle_status(i["total"], paid, i["credited"]), inv_id))
    return no


# --------------------------------------------------------------------- returns
def _refund_cap(total, paid, credited, new_credit):
    """Money already received/paid that is no longer owed after the credit (may be refunded now)."""
    return max(0, paid + credited + new_credit - total)

def sales_return(db, user, inv_id, d):
    """Credit note against a sales invoice. Lines: [{line_id (invoice line), qty}].
    Reverses sales + VAT, reduces the customer's balance, optionally puts goods back in stock and refunds cash."""
    i = db.execute("SELECT * FROM invoices WHERE id=?",(inv_id,)).fetchone()
    if not i: raise ERPError("Invoice not found",404)
    if not d.get("lines"): raise ERPError("Choose at least one line to return")
    date = acc.check_date(d.get("date"))
    restock = str(d.get("restock","1")) not in ("0","false","False","")
    wh = d.get("warehouse_id")
    if restock: inv.require_wh(db, wh)
    lines = {l["id"]: l for l in db.execute("SELECT * FROM invoice_lines WHERE invoice_id=?",(inv_id,)).fetchall()}
    rows, sub, vat, cost_total = [], 0, 0, 0
    seen = set()
    for r in d["lines"]:
        l = lines.get(r.get("line_id"))
        if not l: raise ERPError("Line does not belong to this invoice")
        if l["id"] in seen: raise ERPError("A line can only appear once")
        seen.add(l["id"])
        q = qty_of(r.get("qty"))
        left = round(l["qty"] - l["returned_qty"], 3)
        if q > left + 1e-9: raise ERPError(f"Cannot return {q}; only {left} left to return on a line")
        amt = l["amount"] if abs(q - l["qty"]) < 1e-9 else round(q * l["unit_price"])
        v = vat_amount(amt, l["vat_rate"])
        # cost = average cost at which this item left stock for the same sales order
        c = db.execute("""SELECT COALESCE(SUM(-m.value),0) v, COALESCE(SUM(-m.qty),0) q FROM stock_moves m
            JOIN deliveries dn ON dn.id=m.ref_id AND m.ref_type='DN' WHERE dn.so_id=? AND m.item_id=?""",(i["so_id"], l["item_id"])).fetchone()
        cost = round(q * c["v"] / c["q"]) if restock and c["q"] > 0 else 0
        sub += amt; vat += v; cost_total += cost; rows.append((l, q, amt, cost))
    total = sub + vat
    if total > i["total"] - i["credited"]: raise ERPError("Credit exceeds what is left on this invoice")
    refund = cents(d.get("refund", 0)); method = pay_account(d.get("method","bank"))
    if refund > _refund_cap(i["total"], i["paid"], i["credited"], total):
        raise ERPError("Refund is more than the customer has overpaid after this credit")
    no = acc.next_no(db, "CN")
    rid = db.execute("INSERT INTO returns(no,kind,party_id,doc_id,date,subtotal,vat,total,refund,warehouse_id,restock,reason,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (no,"sales",i["customer_id"],inv_id,date,sub,vat,total,refund,wh if restock else None,int(restock),d.get("reason"),user)).lastrowid
    jl = [("sales", sub, 0), ("vat_out", vat, 0), ("ar", 0, total)]
    for l, q, amt, cost in rows:
        db.execute("INSERT INTO return_lines(return_id,line_ref,item_id,qty,unit_amount,vat_rate,amount,cost) VALUES(?,?,?,?,?,?,?,?)",
                   (rid,l["id"],l["item_id"],q,l["unit_price"],l["vat_rate"],amt,cost))
        db.execute("UPDATE invoice_lines SET returned_qty=ROUND(returned_qty+?,3) WHERE id=?",(q,l["id"]))
        if cost: inv.receive(db, date, l["item_id"], wh, q, cost, "CN", rid)
    if cost_total: jl += [("inventory", cost_total, 0), ("cogs", 0, cost_total)]
    acc.post_journal(db, date, f"Credit note {no} for {i['no']}", jl, "CN", rid, user)
    paid = i["paid"]
    if refund:
        acc.post_journal(db, date, f"Refund for {no}", [("ar", refund, 0), (method, 0, refund)], "CN", rid, user)
        paid -= refund
    credited = i["credited"] + total
    db.execute("UPDATE invoices SET credited=?, paid=?, status=? WHERE id=?",(credited, paid, settle_status(i["total"], paid, credited), inv_id))
    return rid

def purchase_return(db, user, bill_id, d):
    """Debit note against a supplier bill: goods go back to the supplier. Lines: [{line_id (PO line), qty}]."""
    b = db.execute("SELECT * FROM bills WHERE id=?",(bill_id,)).fetchone()
    if not b: raise ERPError("Bill not found",404)
    if not b["po_id"]: raise ERPError("This bill is not linked to a purchase order")
    if not d.get("lines"): raise ERPError("Choose at least one line to return")
    date = acc.check_date(d.get("date"))
    wh = d.get("warehouse_id"); inv.require_wh(db, wh)
    plines = {l["id"]: l for l in db.execute("SELECT * FROM po_lines WHERE po_id=?",(b["po_id"],)).fetchall()}
    sub = vat = cost_total = 0; rows = []; seen = set()
    for r in d["lines"]:
        l = plines.get(r.get("line_id"))
        if not l: raise ERPError("Line does not belong to this bill's purchase order")
        if l["id"] in seen: raise ERPError("A line can only appear once")
        seen.add(l["id"])
        q = qty_of(r.get("qty"))
        if q > l["received_qty"] + 1e-9: raise ERPError(f"Cannot return {q}; only {l['received_qty']} received on a line")
        amt = l["received_value"] if abs(q - l["received_qty"]) < 1e-9 else round(q * l["unit_cost"])
        if amt > l["billed_value"]: raise ERPError("Only billed goods can be returned against a bill")
        sub += amt; vat += vat_amount(amt, l["vat_rate"]); rows.append((l, q, amt))
    total = sub + vat
    if total > b["total"] - b["credited"]: raise ERPError("Credit exceeds what is left on this bill")
    refund = cents(d.get("refund", 0)); method = pay_account(d.get("method","bank"))
    if refund > _refund_cap(b["total"], b["paid"], b["credited"], total):
        raise ERPError("Refund is more than you have overpaid the supplier after this credit")
    no = acc.next_no(db, "PR")
    rid = db.execute("INSERT INTO returns(no,kind,party_id,doc_id,date,subtotal,vat,total,refund,warehouse_id,restock,reason,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (no,"purchase",b["supplier_id"],bill_id,date,sub,vat,total,refund,wh,1,d.get("reason"),user)).lastrowid
    for l, q, amt in rows:
        cost = inv.issue(db, date, l["item_id"], wh, q, "PR", rid)
        cost_total += cost
        db.execute("INSERT INTO return_lines(return_id,line_ref,item_id,qty,unit_amount,vat_rate,amount,cost) VALUES(?,?,?,?,?,?,?,?)",
                   (rid,l["id"],l["item_id"],q,l["unit_cost"],l["vat_rate"],amt,cost))
        db.execute("UPDATE po_lines SET received_qty=ROUND(received_qty-?,3), received_value=received_value-?, billed_value=billed_value-? WHERE id=?",
                   (q,amt,amt,l["id"]))
    diff = sub - cost_total          # price vs. average cost of what left stock
    jl = [("ap", total, 0), ("inventory", 0, cost_total), ("vat_in", 0, vat)]
    jl.append(("stock_adj", 0, diff) if diff > 0 else ("stock_adj", -diff, 0))
    acc.post_journal(db, date, f"Debit note {no} for {b['no']}", jl, "PR", rid, user)
    paid = b["paid"]
    if refund:
        acc.post_journal(db, date, f"Refund received for {no}", [(method, refund, 0), ("ap", 0, refund)], "PR", rid, user)
        paid -= refund
    credited = b["credited"] + total
    db.execute("UPDATE bills SET credited=?, paid=?, status=? WHERE id=?",(credited, paid, settle_status(b["total"], paid, credited), bill_id))
    po = b["po_id"]
    got = db.execute("SELECT COALESCE(SUM(received_qty),0) FROM po_lines WHERE po_id=?",(po,)).fetchone()[0]
    full = db.execute("SELECT COUNT(*) FROM po_lines WHERE po_id=? AND qty-received_qty>0.0005",(po,)).fetchone()[0] == 0
    db.execute("UPDATE purchase_orders SET status=? WHERE id=? AND status IN('received','partially_received')",
               ("received" if full else "partially_received" if got > 0 else "approved", po))
    return rid
