import hashlib, hmac, json, os, secrets, time
from functools import wraps
from flask import Flask, g, jsonify, request, session, send_from_directory
from .db import connect, init_schema, tx, ERPError, cents, qty_of, money
from . import accounting as acc, inventory as inv, documents as docs, reports as rep, payroll as pay

ROLES = {
 "admin": {"*"},
 "manager": {"payroll.write","master.write","purchase.write","purchase.approve","sales.write","stock.write","finance.write","report.read","audit.read"},
 "accountant": {"payroll.write","finance.write","report.read","audit.read"},
 "purchasing": {"master.write","purchase.write","stock.write"},
 "sales": {"master.write","sales.write"},
 "warehouse": {"stock.write"},
 "auditor": {"report.read","audit.read"},
}
MONEY = {"total","subtotal","vat","paid","amount","wht","sale_price","stock_value","unit_cost","unit_price",
         "credit_limit","debit","credit","value","balance","outstanding","avg_cost","amt",
         "net_profit","total_income","total_expenses","output_vat","input_vat","taxable_sales","taxable_purchases",
         "net_vat_payable","revenue_this_month","receivables","payables","cash_and_bank","total_debit","total_credit",
         "current","1-30","31-60","61-90","90+",
         "unit_amount","refund","credited","basic","taxable_allow","nontaxable_allow","gross","paye","emp_pension","er_pension","net",
         "paye_owed","pension_owed","salaries_owed"}

def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + "$" + h.hex()

def check_pw(pw, stored):
    salt, h = stored.split("$")
    return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex(), h)

def fmt(x):
    if isinstance(x, dict):
        return {k: (money(v) if k in MONEY and isinstance(v, int) else fmt(v)) for k, v in x.items()}
    if isinstance(x, (list, tuple)): return [fmt(v) for v in x]
    return x

def create_app(db_path=None, secret=None):
    app = Flask(__name__, static_folder=None)
    app.config["DB_PATH"] = db_path or os.environ.get("ERP_DB", "instance/erp.db")
    if app.config["DB_PATH"] != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(app.config["DB_PATH"])), exist_ok=True)
    key = secret or os.environ.get("ERP_SECRET")
    if not key:
        kf = os.path.join(os.path.dirname(os.path.abspath(app.config["DB_PATH"])), "secret.key")
        if not os.path.exists(kf):
            with open(kf, "w") as f: f.write(secrets.token_hex(32))
            os.chmod(kf, 0o600)
        key = open(kf).read()
    app.config.update(SECRET_KEY=key, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=os.environ.get("ERP_HTTPS","0")=="1", MAX_CONTENT_LENGTH=1_000_000)
    attempts = {}

    def db():
        if "db" not in g:
            g.db = connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close(_):
        d = g.pop("db", None)
        if d: d.close()

    @app.errorhandler(ERPError)
    def erp_err(e): return jsonify(error=str(e)), e.status

    @app.errorhandler(404)
    def nf(e): return jsonify(error="Not found"), 404

    @app.errorhandler(Exception)
    def boom(e):
        if hasattr(e, "code") and isinstance(e.code, int): return jsonify(error=getattr(e, "description", "Error")), e.code
        app.logger.exception(e)
        return jsonify(error="Internal server error"), 500

    def init_db(admin_password=None):
        c = connect(app.config["DB_PATH"]); init_schema(c)
        with tx(c):
            acc.seed_chart(c)
            for k, v in (("vat_registered","1"),("po_approval_limit","10000000"),("allow_self_approval","0"),
                         ("company_name","My Company"),("currency","ETB"),("company_tin",""),("company_address",""),("company_phone","")):
                c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",(k,v))
            if not c.execute("SELECT 1 FROM users").fetchone():
                pw = admin_password or secrets.token_urlsafe(12)
                c.execute("INSERT INTO users(username,pw_hash,role) VALUES('admin',?,'admin')",(hash_pw(pw),))
                if not admin_password: print(f"Created user 'admin' with password: {pw}  (change it after first login)")
        c.close()
    app.init_db = init_db

    def api(rule, cap=None, methods=("GET",)):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                u = session.get("user")
                if not u: return jsonify(error="Login required"), 401
                role = session.get("role")
                perms = ROLES.get(role, set())
                writing = request.method != "GET"
                if cap and "*" not in perms and cap not in perms:
                    raise ERPError("Your role is not allowed to do this", 403)
                if writing and request.content_type and "json" not in request.content_type:
                    raise ERPError("Content-Type must be application/json", 415)
                body = request.get_json(silent=True) or {} if writing else {}
                if writing and not isinstance(body, dict): raise ERPError("JSON object expected")
                if not writing:
                    return jsonify(fmt(fn(db(), u, body, *a, **kw)))
                with tx(db()) as c:
                    res = fn(c, u, body, *a, **kw)
                    safe = {k: v for k, v in body.items() if k != "password"}
                    c.execute("INSERT INTO audit_log(ts,username,action,entity,entity_id,detail) VALUES(datetime('now'),?,?,?,?,?)",
                              (u, f"{request.method} {request.path}", request.path.split("/")[2] if request.path.count("/")>1 else "",
                               res.get("id") if isinstance(res, dict) else None, json.dumps(safe)[:2000]))
                return jsonify(fmt(res)), (201 if request.method == "POST" and isinstance(res, dict) and "id" in res else 200)
            app.add_url_rule(rule, fn.__name__ + rule, wrapper, methods=list(methods))
            return wrapper
        return deco

    def one(c, sql, *a):
        r = c.execute(sql, a).fetchone()
        if not r: raise ERPError("Not found", 404)
        return dict(r)
    def many(c, sql, *a): return [dict(r) for r in c.execute(sql, a).fetchall()]
    def need(d, *keys):
        for k in keys:
            if d.get(k) in (None, ""): raise ERPError(f"'{k}' is required")

    # ---- auth ----
    @app.post("/api/login")
    def login():
        b = request.get_json(silent=True) or {}
        u = str(b.get("username",""))[:64]
        t = [x for x in attempts.get(u, []) if time.time()-x < 300]
        if len(t) >= 5: return jsonify(error="Too many attempts. Try again in a few minutes."), 429
        r = db().execute("SELECT * FROM users WHERE username=? AND active=1",(u,)).fetchone()
        if not r or not check_pw(str(b.get("password","")), r["pw_hash"]):
            attempts[u] = t + [time.time()]
            return jsonify(error="Wrong username or password"), 401
        attempts.pop(u, None)
        session.clear(); session["user"] = r["username"]; session["role"] = r["role"]
        return jsonify(user=r["username"], role=r["role"])

    @app.post("/api/logout")
    def logout(): session.clear(); return jsonify(ok=True)

    @app.get("/api/me")
    def me():
        if not session.get("user"): return jsonify(error="Login required"), 401
        return jsonify(user=session["user"], role=session["role"], permissions=sorted(ROLES[session["role"]]))

    @app.get("/")
    def index(): return send_from_directory(os.path.join(os.path.dirname(__file__), "static"), "index.html")

    # ---- users & settings ----
    @api("/api/users", "user.admin")
    def users(c, u, b): return many(c, "SELECT id,username,role,active FROM users ORDER BY username")

    @api("/api/users", "user.admin", ("POST",))
    def user_new(c, u, b):
        need(b, "username", "password", "role")
        if b["role"] not in ROLES: raise ERPError("Unknown role")
        if len(b["password"]) < 10: raise ERPError("Password must be at least 10 characters")
        try: i = c.execute("INSERT INTO users(username,pw_hash,role) VALUES(?,?,?)",(b["username"],hash_pw(b["password"]),b["role"])).lastrowid
        except Exception: raise ERPError("Username already exists", 409)
        return {"id": i}

    @api("/api/users/<int:uid>", "user.admin", ("PUT",))
    def user_edit(c, u, b, uid):
        r = one(c, "SELECT * FROM users WHERE id=?", uid)
        role = b.get("role", r["role"]); active = int(b.get("active", r["active"]))
        if role not in ROLES: raise ERPError("Unknown role")
        if r["username"] == u and (not active or role != "admin"): raise ERPError("You cannot lock yourself out")
        pw = r["pw_hash"]
        if b.get("password"):
            if len(b["password"]) < 10: raise ERPError("Password must be at least 10 characters")
            pw = hash_pw(b["password"])
        c.execute("UPDATE users SET role=?,active=?,pw_hash=? WHERE id=?",(role,active,pw,uid)); return {"id": uid}

    @api("/api/settings", None)
    def settings(c, u, b): return {r["key"]: r["value"] for r in c.execute("SELECT * FROM settings")}

    @api("/api/settings", "user.admin", ("PUT",))
    def settings_put(c, u, b):
        for k, v in b.items():
            if k not in ("vat_registered","po_approval_limit","allow_self_approval","company_name","company_tin","company_address","company_phone"): raise ERPError(f"Unknown setting {k}")
            if k == "po_approval_limit": v = str(cents(v))
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(k,str(v)))
        return {"ok": True, "id": 0}

    # ---- master data ----
    @api("/api/items")
    def items(c, u, b): return many(c, "SELECT * FROM items WHERE active=1 ORDER BY sku")

    @api("/api/items", "master.write", ("POST",))
    def item_new(c, u, b):
        need(b, "sku", "name")
        try: i = c.execute("INSERT INTO items(sku,name,unit,sale_price,vat_rate,reorder_level) VALUES(?,?,?,?,?,?)",
            (b["sku"].strip(), b["name"].strip(), b.get("unit","pcs"), cents(b.get("sale_price",0)), float(b.get("vat_rate",15)),
             float(b.get("reorder_level",0)))).lastrowid
        except Exception as e:
            if isinstance(e, ERPError): raise
            raise ERPError("SKU already exists or data invalid", 409)
        return {"id": i}

    @api("/api/items/<int:iid>", "master.write", ("PUT",))
    def item_edit(c, u, b, iid):
        r = one(c, "SELECT * FROM items WHERE id=?", iid)
        c.execute("UPDATE items SET name=?,unit=?,sale_price=?,vat_rate=?,reorder_level=?,active=? WHERE id=?",
            (b.get("name",r["name"]), b.get("unit",r["unit"]), cents(b["sale_price"]) if "sale_price" in b else r["sale_price"],
             float(b.get("vat_rate",r["vat_rate"])), float(b.get("reorder_level",r["reorder_level"])), int(b.get("active",r["active"])), iid))
        return {"id": iid}

    @api("/api/parties")
    def parties(c, u, b):
        k = request.args.get("kind")
        return many(c, "SELECT * FROM parties WHERE active=1 AND (? IS NULL OR kind=?) ORDER BY name", k, k)

    @api("/api/parties", "master.write", ("POST",))
    def party_new(c, u, b):
        need(b, "kind", "name")
        if b["kind"] not in ("customer","supplier"): raise ERPError("kind must be customer or supplier")
        try: i = c.execute("INSERT INTO parties(kind,name,tin,phone,email,address,credit_limit) VALUES(?,?,?,?,?,?,?)",
            (b["kind"], b["name"].strip(), b.get("tin"), b.get("phone"), b.get("email"), b.get("address"), cents(b.get("credit_limit",0)))).lastrowid
        except Exception as e:
            if isinstance(e, ERPError): raise
            raise ERPError("A party with this name already exists", 409)
        return {"id": i}

    @api("/api/warehouses")
    def whs(c, u, b): return many(c, "SELECT * FROM warehouses ORDER BY name")

    @api("/api/warehouses", "master.write", ("POST",))
    def wh_new(c, u, b):
        need(b, "name")
        try: return {"id": c.execute("INSERT INTO warehouses(name) VALUES(?)",(b["name"].strip(),)).lastrowid}
        except Exception: raise ERPError("Warehouse already exists", 409)

    @api("/api/accounts")
    def accounts(c, u, b): return many(c, "SELECT id,code,name,type,system_key FROM accounts WHERE active=1 ORDER BY code")

    # ---- stock ----
    @api("/api/stock")
    def stock(c, u, b): return {"items": rep.stock_valuation(c), "by_warehouse": rep.stock_by_warehouse(c)}

    @api("/api/stock/adjust", "stock.write", ("POST",))
    def stock_adjust(c, u, b):
        need(b, "item_id", "warehouse_id", "direction", "qty")
        it = inv.require_item(c, b["item_id"]); inv.require_wh(c, b["warehouse_id"])
        q = qty_of(b["qty"]); date = acc.check_date(b.get("date")); reason = b.get("reason","adjustment")
        if b["direction"] == "in":
            value = round(q * cents(b.get("unit_cost", 0)))
            inv.receive(c, date, it["id"], b["warehouse_id"], q, value, "ADJ", 0, reason)
            if value: acc.post_journal(c, date, f"Stock in: {reason}", [("inventory", value, 0), ("opening" if reason=="opening" else "stock_adj", 0, value)], "ADJ", 0, u)
        elif b["direction"] == "out":
            value = inv.issue(c, date, it["id"], b["warehouse_id"], q, "ADJ", 0, reason)
            if value: acc.post_journal(c, date, f"Stock out: {reason}", [("stock_adj", value, 0), ("inventory", 0, value)], "ADJ", 0, u)
        else: raise ERPError("direction must be 'in' or 'out'")
        return {"id": it["id"]}

    # ---- purchasing ----
    @api("/api/purchase-orders")
    def pos(c, u, b): return many(c, "SELECT o.*,p.name supplier FROM purchase_orders o JOIN parties p ON p.id=o.supplier_id ORDER BY o.id DESC LIMIT 200")

    @api("/api/purchase-orders/<int:i>")
    def po_get(c, u, b, i):
        o = one(c, "SELECT o.*,p.name supplier FROM purchase_orders o JOIN parties p ON p.id=o.supplier_id WHERE o.id=?", i)
        o["lines"] = many(c, "SELECT l.*,it.sku,it.name FROM po_lines l JOIN items it ON it.id=l.item_id WHERE po_id=?", i)
        return o

    @api("/api/purchase-orders", "purchase.write", ("POST",))
    def po_new(c, u, b): return {"id": docs.create_po(c, u, b)}

    @api("/api/purchase-orders/<int:i>/submit", "purchase.write", ("POST",))
    def po_submit(c, u, b, i): return {"id": i, "status": docs.submit_po(c, u, i)}

    @api("/api/purchase-orders/<int:i>/approve", "purchase.approve", ("POST",))
    def po_approve(c, u, b, i): docs.approve_po(c, u, i); return {"id": i, "status": "approved"}

    @api("/api/purchase-orders/<int:i>/cancel", "purchase.write", ("POST",))
    def po_cancel(c, u, b, i): docs.cancel_po(c, i); return {"id": i, "status": "cancelled"}

    @api("/api/purchase-orders/<int:i>/receive", "stock.write", ("POST",))
    def po_receive(c, u, b, i): return {"id": docs.receive_po(c, u, i, b)}

    @api("/api/purchase-orders/<int:i>/bill", "finance.write", ("POST",))
    def po_bill(c, u, b, i): return {"id": docs.bill_po(c, u, i, b)}

    @api("/api/bills")
    def bills(c, u, b): return many(c, "SELECT b.*,p.name supplier FROM bills b JOIN parties p ON p.id=b.supplier_id ORDER BY b.id DESC LIMIT 200")

    @api("/api/bills/<int:i>/pay", "finance.write", ("POST",))
    def bill_pay(c, u, b, i): docs.pay_bill(c, u, i, b); return {"id": i}

    # ---- sales ----
    @api("/api/sales-orders")
    def sos(c, u, b): return many(c, "SELECT o.*,p.name customer FROM sales_orders o JOIN parties p ON p.id=o.customer_id ORDER BY o.id DESC LIMIT 200")

    @api("/api/sales-orders/<int:i>")
    def so_get(c, u, b, i):
        o = one(c, "SELECT o.*,p.name customer FROM sales_orders o JOIN parties p ON p.id=o.customer_id WHERE o.id=?", i)
        o["lines"] = many(c, "SELECT l.*,it.sku,it.name FROM so_lines l JOIN items it ON it.id=l.item_id WHERE so_id=?", i)
        return o

    @api("/api/sales-orders", "sales.write", ("POST",))
    def so_new(c, u, b): return {"id": docs.create_so(c, u, b)}

    @api("/api/sales-orders/<int:i>/confirm", "sales.write", ("POST",))
    def so_confirm(c, u, b, i): docs.confirm_so(c, i); return {"id": i, "status": "confirmed"}

    @api("/api/sales-orders/<int:i>/cancel", "sales.write", ("POST",))
    def so_cancel(c, u, b, i): docs.cancel_so(c, i); return {"id": i, "status": "cancelled"}

    @api("/api/sales-orders/<int:i>/deliver", "stock.write", ("POST",))
    def so_deliver(c, u, b, i): return {"id": docs.deliver_so(c, u, i, b)}

    @api("/api/sales-orders/<int:i>/invoice", "sales.write", ("POST",))
    def so_invoice(c, u, b, i): return {"id": docs.invoice_so(c, u, i, b)}

    @api("/api/invoices")
    def invoices(c, u, b): return many(c, "SELECT v.*,p.name customer FROM invoices v JOIN parties p ON p.id=v.customer_id ORDER BY v.id DESC LIMIT 200")

    @api("/api/invoices/<int:i>")
    def invoice_get(c, u, b, i):
        v = one(c, "SELECT v.*,p.name customer,p.tin customer_tin FROM invoices v JOIN parties p ON p.id=v.customer_id WHERE v.id=?", i)
        v["lines"] = many(c, "SELECT l.*,it.sku,it.name FROM invoice_lines l JOIN items it ON it.id=l.item_id WHERE invoice_id=?", i)
        return v

    @api("/api/invoices/<int:i>/pay", "finance.write", ("POST",))
    def invoice_pay(c, u, b, i): docs.pay_invoice(c, u, i, b); return {"id": i}

    # ---- returns / credit notes ----
    @api("/api/returns")
    def returns_list(c, u, b):
        return many(c, """SELECT r.*,p.name party,
            CASE r.kind WHEN 'sales' THEN (SELECT no FROM invoices WHERE id=r.doc_id) ELSE (SELECT no FROM bills WHERE id=r.doc_id) END doc_no
            FROM returns r JOIN parties p ON p.id=r.party_id ORDER BY r.id DESC LIMIT 200""")

    @api("/api/returns/<int:i>")
    def return_get(c, u, b, i):
        r = one(c, "SELECT r.*,p.name party,p.tin party_tin FROM returns r JOIN parties p ON p.id=r.party_id WHERE r.id=?", i)
        r["lines"] = many(c, "SELECT l.*,it.sku,it.name FROM return_lines l JOIN items it ON it.id=l.item_id WHERE return_id=?", i)
        return r

    @api("/api/invoices/<int:i>/return", "sales.write", ("POST",))
    def invoice_return(c, u, b, i): return {"id": docs.sales_return(c, u, i, b)}

    @api("/api/bills/<int:i>/return", "purchase.write", ("POST",))
    def bill_return(c, u, b, i): return {"id": docs.purchase_return(c, u, i, b)}

    @api("/api/bills/<int:i>")
    def bill_get(c, u, b, i):
        v = one(c, "SELECT b.*,p.name supplier,p.tin supplier_tin FROM bills b JOIN parties p ON p.id=b.supplier_id WHERE b.id=?", i)
        v["lines"] = many(c, """SELECT l.id,l.item_id,it.sku,it.name,l.received_qty qty,l.unit_cost unit_price,l.vat_rate,l.billed_value amount
            FROM po_lines l JOIN items it ON it.id=l.item_id WHERE po_id=? AND billed_value>0""", v["po_id"] or 0)
        return v

    # ---- payroll ----
    @api("/api/employees", "payroll.write")
    def employees(c, u, b): return many(c, "SELECT * FROM employees WHERE active=1 ORDER BY name")

    @api("/api/employees", "payroll.write", ("POST",))
    def employee_new(c, u, b):
        need(b, "name", "basic")
        return {"id": c.execute("INSERT INTO employees(name,tin,position,hire_date,basic,taxable_allow,nontaxable_allow,pension) VALUES(?,?,?,?,?,?,?,?)",
            (b["name"].strip(), b.get("tin"), b.get("position"), b.get("hire_date") or None, cents(b["basic"]),
             cents(b.get("taxable_allow",0)), cents(b.get("nontaxable_allow",0)), 0 if str(b.get("pension","1")) in ("0","false") else 1)).lastrowid}

    @api("/api/employees/<int:i>", "payroll.write", ("PUT",))
    def employee_edit(c, u, b, i):
        r = one(c, "SELECT * FROM employees WHERE id=?", i)
        c.execute("UPDATE employees SET name=?,tin=?,position=?,basic=?,taxable_allow=?,nontaxable_allow=?,pension=?,active=? WHERE id=?",
            (b.get("name",r["name"]), b.get("tin",r["tin"]), b.get("position",r["position"]),
             cents(b["basic"]) if "basic" in b else r["basic"], cents(b["taxable_allow"]) if "taxable_allow" in b else r["taxable_allow"],
             cents(b["nontaxable_allow"]) if "nontaxable_allow" in b else r["nontaxable_allow"],
             int(b.get("pension",r["pension"])), int(b.get("active",r["active"])), i))
        return {"id": i}

    @api("/api/payroll", "payroll.write")
    def payroll_list(c, u, b): return many(c, "SELECT * FROM payroll_runs ORDER BY id DESC LIMIT 60")

    @api("/api/payroll/liabilities", "payroll.write")
    def payroll_liab(c, u, b): return pay.liabilities(c)

    @api("/api/payroll", "payroll.write", ("POST",))
    def payroll_run(c, u, b): return {"id": pay.run_payroll(c, u, b)}

    @api("/api/payroll/<int:i>", "payroll.write")
    def payroll_get(c, u, b, i):
        r = one(c, "SELECT * FROM payroll_runs WHERE id=?", i)
        r["slips"] = many(c, "SELECT s.*,e.name,e.tin,e.position FROM payslips s JOIN employees e ON e.id=s.employee_id WHERE run_id=? ORDER BY e.name", i)
        return r

    @api("/api/payroll/<int:i>/pay", "payroll.write", ("POST",))
    def payroll_pay(c, u, b, i): pay.pay_run(c, u, i, b); return {"id": i}

    @api("/api/payroll/<int:i>/void", "payroll.write", ("POST",))
    def payroll_void(c, u, b, i): pay.void_run(c, u, i); return {"id": i}

    @api("/api/payroll/remit", "payroll.write", ("POST",))
    def payroll_remit(c, u, b): return {"id": pay.remit(c, u, b)}

    # ---- finance ----
    @api("/api/journals")
    def journals(c, u, b):
        js = many(c, "SELECT * FROM journals ORDER BY id DESC LIMIT 100")
        for j in js: j["lines"] = many(c, "SELECT a.code,a.name,l.debit,l.credit FROM journal_lines l JOIN accounts a ON a.id=l.account_id WHERE journal_id=?", j["id"])
        return js

    @api("/api/journals", "finance.write", ("POST",))
    def journal_new(c, u, b):
        lines = [(l.get("account_id"), cents(l.get("debit",0)), cents(l.get("credit",0))) for l in b.get("lines", [])]
        return {"id": acc.post_journal(c, b.get("date"), b.get("memo","Manual journal"), lines, user=u)}

    @api("/api/journals/<int:i>/reverse", "finance.write", ("POST",))
    def journal_rev(c, u, b, i): return {"id": acc.reverse_journal(c, i, u)}

    # ---- reports ----
    def period():
        s = request.args.get("start") or acc.today()[:8] + "01"
        return acc.check_date(s), acc.check_date(request.args.get("end"))

    @api("/api/reports/dashboard", "report.read")
    def r_dash(c, u, b): return rep.dashboard(c)
    @api("/api/reports/trial-balance", "report.read")
    def r_tb(c, u, b):
        rows = rep.trial_balance(c, request.args.get("as_of"))
        return {"rows": rows, "total_debit": sum(r["debit"] for r in rows), "total_credit": sum(r["credit"] for r in rows)}
    @api("/api/reports/income-statement", "report.read")
    def r_is(c, u, b): s, e = period(); return rep.income_statement(c, s, e)
    @api("/api/reports/ar-aging", "report.read")
    def r_ar(c, u, b): return rep.aging(c, "ar", request.args.get("as_of"))
    @api("/api/reports/ap-aging", "report.read")
    def r_ap(c, u, b): return rep.aging(c, "ap", request.args.get("as_of"))
    @api("/api/reports/vat", "report.read")
    def r_vat(c, u, b): s, e = period(); return rep.vat_report(c, s, e)
    @api("/api/reports/sales-by-item", "report.read")
    def r_sbi(c, u, b): s, e = period(); return rep.sales_by_item(c, s, e)
    @api("/api/audit", "audit.read")
    def audit(c, u, b): return many(c, "SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")

    return app
