"""Stock ledger with moving-average valuation. Stock value is kept in integer cents so inventory
subledger always equals the Inventory GL account."""
from .db import ERPError

def wh_qty(db, item_id, wh_id):
    return round(db.execute("SELECT COALESCE(SUM(qty),0) FROM stock_moves WHERE item_id=? AND warehouse_id=?",
                            (item_id, wh_id)).fetchone()[0], 3)

def require_item(db, item_id):
    it = db.execute("SELECT * FROM items WHERE id=? AND active=1",(item_id,)).fetchone()
    if not it: raise ERPError(f"Item {item_id} not found or inactive",404)
    return it

def require_wh(db, wh_id):
    w = db.execute("SELECT * FROM warehouses WHERE id=?",(wh_id,)).fetchone()
    if not w: raise ERPError(f"Warehouse {wh_id} not found",404)
    return w

def receive(db, date, item_id, wh_id, qty, value, ref_type, ref_id, memo=None):
    """Stock in with a total value (cents)."""
    db.execute("INSERT INTO stock_moves(date,item_id,warehouse_id,qty,value,ref_type,ref_id,memo) VALUES(?,?,?,?,?,?,?,?)",
               (date,item_id,wh_id,qty,value,ref_type,ref_id,memo))
    db.execute("UPDATE items SET qty_on_hand=ROUND(qty_on_hand+?,3), stock_value=stock_value+? WHERE id=?",(qty,value,item_id))

def issue(db, date, item_id, wh_id, qty, ref_type, ref_id, memo=None):
    """Stock out at moving-average cost. Returns cost in cents. Refuses negative stock."""
    it = require_item(db, item_id)
    if wh_qty(db, item_id, wh_id) < qty - 1e-9:
        raise ERPError(f"Insufficient stock for {it['sku']} in this warehouse")
    on_hand = it["qty_on_hand"]
    cost = it["stock_value"] if abs(on_hand - qty) < 1e-9 else round(it["stock_value"] * qty / on_hand)
    db.execute("INSERT INTO stock_moves(date,item_id,warehouse_id,qty,value,ref_type,ref_id,memo) VALUES(?,?,?,?,?,?,?,?)",
               (date,item_id,wh_id,-qty,-cost,ref_type,ref_id,memo))
    db.execute("UPDATE items SET qty_on_hand=ROUND(qty_on_hand-?,3), stock_value=stock_value-? WHERE id=?",(qty,cost,item_id))
    return cost
