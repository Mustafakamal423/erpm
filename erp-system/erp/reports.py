from datetime import date as _date
from . import accounting as acc
from .db import money

def trial_balance(db, as_of=None):
    as_of = acc.check_date(as_of)
    rows = db.execute("""SELECT a.id,a.code,a.name,a.type,COALESCE(SUM(jl.debit),0) debit,COALESCE(SUM(jl.credit),0) credit
        FROM accounts a LEFT JOIN journal_lines jl ON jl.account_id=a.id
        LEFT JOIN journals j ON j.id=jl.journal_id AND j.date<=?
        WHERE jl.id IS NULL OR j.id IS NOT NULL GROUP BY a.id ORDER BY a.code""",(as_of,)).fetchall()
    out = [dict(r) for r in rows]
    for r in out: r["balance"] = r["debit"] - r["credit"]
    return out

def income_statement(db, start, end):
    rows = db.execute("""SELECT a.code,a.name,a.type,COALESCE(SUM(jl.credit-jl.debit),0) amt FROM journal_lines jl
        JOIN journals j ON j.id=jl.journal_id JOIN accounts a ON a.id=jl.account_id
        WHERE a.type IN('income','expense') AND j.date BETWEEN ? AND ? GROUP BY a.id ORDER BY a.code""",(start,end)).fetchall()
    income = [dict(r) for r in rows if r["type"]=="income"]
    expense = [{**dict(r),"amt":-r["amt"]} for r in rows if r["type"]=="expense"]
    ti, te = sum(r["amt"] for r in income), sum(r["amt"] for r in expense)
    return {"income":income,"expenses":expense,"total_income":ti,"total_expenses":te,"net_profit":ti-te}

def stock_valuation(db):
    rows = db.execute("""SELECT i.id,i.sku,i.name,i.unit,i.qty_on_hand,i.stock_value,i.reorder_level,
        CASE WHEN i.qty_on_hand>0 THEN CAST(ROUND(i.stock_value*1.0/i.qty_on_hand) AS INTEGER) ELSE 0 END avg_cost
        FROM items i WHERE i.active=1 ORDER BY i.sku""").fetchall()
    return [dict(r) for r in rows]

def stock_by_warehouse(db):
    return [dict(r) for r in db.execute("""SELECT i.sku,i.name,w.name warehouse,ROUND(SUM(m.qty),3) qty
        FROM stock_moves m JOIN items i ON i.id=m.item_id JOIN warehouses w ON w.id=m.warehouse_id
        GROUP BY m.item_id,m.warehouse_id HAVING ROUND(SUM(m.qty),3)<>0 ORDER BY i.sku,w.name""").fetchall()]

def aging(db, kind, as_of=None):
    as_of = _date.fromisoformat(acc.check_date(as_of))
    if kind == "ar":
        sql = """SELECT d.id,d.no,p.name party,d.due_date,d.total-d.paid-d.credited outstanding FROM invoices d JOIN parties p ON p.id=d.customer_id WHERE d.total>d.paid+d.credited"""
    else:
        sql = """SELECT d.id,d.no,p.name party,d.due_date,d.total-d.paid-d.credited outstanding FROM bills d JOIN parties p ON p.id=d.supplier_id WHERE d.total>d.paid+d.credited"""
    buckets = {"current":0,"1-30":0,"31-60":0,"61-90":0,"90+":0}
    items = []
    for r in db.execute(sql).fetchall():
        days = (as_of - _date.fromisoformat(r["due_date"])).days
        b = "current" if days<=0 else "1-30" if days<=30 else "31-60" if days<=60 else "61-90" if days<=90 else "90+"
        buckets[b] += r["outstanding"]
        items.append({**dict(r),"days_overdue":max(days,0),"bucket":b})
    return {"buckets":buckets,"total":sum(buckets.values()),"items":items}

def vat_report(db, start, end):
    out = db.execute("SELECT COALESCE(SUM(vat),0),COALESCE(SUM(subtotal),0) FROM invoices WHERE date BETWEEN ? AND ?",(start,end)).fetchone()
    inn = db.execute("SELECT COALESCE(SUM(vat),0),COALESCE(SUM(subtotal),0) FROM bills WHERE date BETWEEN ? AND ?",(start,end)).fetchone()
    rs = db.execute("SELECT COALESCE(SUM(vat),0),COALESCE(SUM(subtotal),0) FROM returns WHERE kind='sales' AND date BETWEEN ? AND ?",(start,end)).fetchone()
    rp = db.execute("SELECT COALESCE(SUM(vat),0),COALESCE(SUM(subtotal),0) FROM returns WHERE kind='purchase' AND date BETWEEN ? AND ?",(start,end)).fetchone()
    o, t_s, i_, t_p = out[0]-rs[0], out[1]-rs[1], inn[0]-rp[0], inn[1]-rp[1]
    return {"output_vat":o,"taxable_sales":t_s,"input_vat":i_,"taxable_purchases":t_p,"net_vat_payable":o-i_}

def sales_by_item(db, start, end):
    return [dict(r) for r in db.execute("""SELECT i.sku,i.name,ROUND(SUM(l.qty-l.returned_qty),3) qty,
        SUM(l.amount - CASE WHEN l.qty>0 THEN CAST(ROUND(l.amount*1.0*l.returned_qty/l.qty) AS INTEGER) ELSE 0 END) amount
        FROM invoice_lines l JOIN invoices v ON v.id=l.invoice_id JOIN items i ON i.id=l.item_id
        WHERE v.date BETWEEN ? AND ? GROUP BY i.id ORDER BY amount DESC""",(start,end)).fetchall()]

def dashboard(db):
    today = _date.today()
    m0 = today.replace(day=1).isoformat()
    rev = db.execute("SELECT COALESCE(SUM(subtotal),0) FROM invoices WHERE date>=?",(m0,)).fetchone()[0] \
        - db.execute("SELECT COALESCE(SUM(subtotal),0) FROM returns WHERE kind='sales' AND date>=?",(m0,)).fetchone()[0]
    low = [dict(r) for r in db.execute("SELECT sku,name,qty_on_hand,reorder_level FROM items WHERE active=1 AND reorder_level>0 AND qty_on_hand<=reorder_level")]
    return {"revenue_this_month":rev,
            "receivables":db.execute("SELECT COALESCE(SUM(total-paid-credited),0) FROM invoices").fetchone()[0],
            "payables":db.execute("SELECT COALESCE(SUM(total-paid-credited),0) FROM bills").fetchone()[0],
            "stock_value":db.execute("SELECT COALESCE(SUM(stock_value),0) FROM items").fetchone()[0],
            "cash_and_bank":acc.balance(db,"cash")+acc.balance(db,"bank"),
            "pending_po_approvals":db.execute("SELECT COUNT(*) FROM purchase_orders WHERE status='pending_approval'").fetchone()[0],
            "low_stock":low}
