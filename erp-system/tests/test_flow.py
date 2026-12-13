import os, sqlite3, tempfile, unittest
from erp.app import create_app

PW = "correct-horse-battery"

class Flow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.path = os.path.join(cls.dir, "t.db")
        cls.app = create_app(cls.path, secret="test-secret")
        cls.app.init_db(PW)
        cls.clients = {}

    def cl(self, user):
        if user not in self.clients:
            c = self.app.test_client()
            r = c.post("/api/login", json={"username": user, "password": PW})
            assert r.status_code == 200, (user, r.get_json())
            self.clients[user] = c
        return self.clients[user]

    def call(self, user, method, url, body=None, expect=None):
        r = getattr(self.cl(user), method)(url, json=body) if method != "get" else self.cl(user).get(url)
        if expect is not None:
            self.assertEqual(r.status_code, expect, f"{method} {url} -> {r.status_code} {r.get_json()}")
        return r.get_json()

    def test_full_cycle(self):
        A = self.call
        for name, role in [("purchaser","purchasing"),("mgr","manager"),("acct","accountant"),
                           ("whs","warehouse"),("sal","sales"),("aud","auditor")]:
            A("admin","post","/api/users",{"username":name,"password":PW,"role":role},201)

        # security basics
        self.assertEqual(self.app.test_client().get("/api/items").status_code, 401)
        A("aud","post","/api/items",{"sku":"X","name":"X"},403)
        A("whs","post","/api/purchase-orders",{},403)
        bad = self.app.test_client().post("/api/login", json={"username":"admin","password":"nope"})
        self.assertEqual(bad.status_code, 401)

        # master data
        ia = A("admin","post","/api/items",{"sku":"A","name":"Item A","sale_price":"100.00","vat_rate":15},201)["id"]
        ib = A("admin","post","/api/items",{"sku":"B","name":"Item B zero-rated","sale_price":"50.00","vat_rate":0},201)["id"]
        sup = A("purchaser","post","/api/parties",{"kind":"supplier","name":"Supplier One"},201)["id"]
        cus = A("sal","post","/api/parties",{"kind":"customer","name":"Customer One","credit_limit":"5000.00"},201)["id"]
        wh = A("admin","post","/api/warehouses",{"name":"Main"},201)["id"]
        A("admin","put","/api/settings",{"po_approval_limit":"5000.00"},200)

        # purchase order needing approval
        po = A("purchaser","post","/api/purchase-orders",{"supplier_id":sup,"lines":[{"item_id":ia,"qty":100,"unit_cost":"60.00"}]},201)["id"]
        self.assertEqual(A("purchaser","post",f"/api/purchase-orders/{po}/submit",{},201)["status"], "pending_approval")
        A("purchaser","post",f"/api/purchase-orders/{po}/approve",{},403)           # role cannot approve
        A("whs","post",f"/api/purchase-orders/{po}/receive",{"warehouse_id":wh},400)  # not approved yet
        A("mgr","post",f"/api/purchase-orders/{po}/approve",{},201)
        # self-approval is blocked
        po2 = A("mgr","post","/api/purchase-orders",{"supplier_id":sup,"lines":[{"item_id":ia,"qty":100,"unit_cost":"60.00"}]},201)["id"]
        A("mgr","post",f"/api/purchase-orders/{po2}/submit",{},201)
        A("mgr","post",f"/api/purchase-orders/{po2}/approve",{},403)
        A("mgr","post",f"/api/purchase-orders/{po2}/cancel",{},201)

        # partial then full receipt
        lid = A("mgr","get",f"/api/purchase-orders/{po}")["lines"][0]["id"]
        A("whs","post",f"/api/purchase-orders/{po}/receive",{"warehouse_id":wh,"lines":[{"line_id":lid,"qty":40}]},201)
        A("whs","post",f"/api/purchase-orders/{po}/receive",{"warehouse_id":wh,"lines":[{"line_id":lid,"qty":70}]},400)  # too many
        A("whs","post",f"/api/purchase-orders/{po}/receive",{"warehouse_id":wh},201)
        self.assertEqual(A("mgr","get",f"/api/purchase-orders/{po}")["status"], "received")

        # supplier bill and payments
        bill = A("acct","post",f"/api/purchase-orders/{po}/bill",{"supplier_ref":"S-1"},201)["id"]
        A("acct","post",f"/api/purchase-orders/{po}/bill",{},400)                    # nothing left to bill
        bills = A("acct","get","/api/bills")
        self.assertEqual((bills[0]["subtotal"], bills[0]["vat"], bills[0]["total"]), ("6000.00","900.00","6900.00"))
        A("acct","post",f"/api/bills/{bill}/pay",{"amount":"3000.00","method":"bank"},201)
        A("acct","post",f"/api/bills/{bill}/pay",{"amount":"4000.00","method":"bank"},400)  # overpay
        A("acct","post",f"/api/bills/{bill}/pay",{"amount":"3900.00","method":"bank"},201)
        self.assertEqual(A("acct","get","/api/bills")[0]["status"], "paid")

        # opening stock for B, then a sale with delivery, invoice and receipt with withholding
        A("whs","post","/api/stock/adjust",{"item_id":ib,"warehouse_id":wh,"direction":"in","qty":20,"unit_cost":"30.00","reason":"opening"},201)
        so = A("sal","post","/api/sales-orders",{"customer_id":cus,"lines":[{"item_id":ia,"qty":30},{"item_id":ib,"qty":10}]},201)["id"]
        A("whs","post",f"/api/sales-orders/{so}/deliver",{"warehouse_id":wh},400)    # not confirmed
        A("sal","post",f"/api/sales-orders/{so}/confirm",{},201)
        A("whs","post",f"/api/sales-orders/{so}/deliver",{"warehouse_id":wh},201)
        inv_id = A("sal","post",f"/api/sales-orders/{so}/invoice",{},201)["id"]
        v = A("sal","get",f"/api/invoices/{inv_id}")
        self.assertEqual((v["subtotal"], v["vat"], v["total"]), ("3500.00","450.00","3950.00"))
        A("acct","post",f"/api/invoices/{inv_id}/pay",{"amount":"3845.00","wht":"105.00","method":"bank"},201)
        self.assertEqual(A("sal","get","/api/invoices")[0]["status"], "paid")

        # credit limit and stock guard
        so3 = A("sal","post","/api/sales-orders",{"customer_id":cus,"lines":[{"item_id":ia,"qty":70}]},201)["id"]  # 8050 > 5000
        A("sal","post",f"/api/sales-orders/{so3}/confirm",{},409)
        so4 = A("sal","post","/api/sales-orders",{"customer_id":cus,"lines":[{"item_id":ib,"qty":100}]},201)["id"]
        A("sal","post",f"/api/sales-orders/{so4}/confirm",{},201)
        A("whs","post",f"/api/sales-orders/{so4}/deliver",{"warehouse_id":wh},400)  # insufficient stock

        # books must balance and equal the subledgers
        tb = A("acct","get","/api/reports/trial-balance")
        self.assertEqual(tb["total_debit"], tb["total_credit"])
        bal = {r["code"]: r["balance"] for r in tb["rows"]}
        self.assertEqual(bal["1200"], "4500.00")      # inventory
        self.assertEqual(bal["1300"], "900.00")       # VAT input
        self.assertEqual(bal["2200"], "-450.00")      # VAT output (credit)
        self.assertEqual(bal["1310"], "105.00")       # WHT receivable
        self.assertEqual(bal["1010"], "-3055.00")     # bank
        self.assertEqual(bal["4000"], "-3500.00")     # sales
        self.assertEqual(bal["5000"], "2100.00")      # COGS
        self.assertEqual(bal["2100"], "0.00")         # GRNI cleared
        self.assertEqual(bal["2000"], "0.00")         # payables cleared
        self.assertEqual(bal["1100"], "0.00")         # receivables cleared
        stock = A("mgr","get","/api/stock")["items"]
        self.assertEqual(sum(float(i["stock_value"]) for i in stock), 4500.0)
        pl = A("acct","get","/api/reports/income-statement?start=2000-01-01")
        self.assertEqual(pl["net_profit"], "1400.00")
        vat = A("acct","get","/api/reports/vat?start=2000-01-01")
        self.assertEqual(vat["net_vat_payable"], "-450.00")
        A("acct","get","/api/reports/ar-aging",None,200); A("acct","get","/api/reports/ap-aging",None,200)
        A("aud","get","/api/reports/dashboard",None,200)
        A("whs","get","/api/reports/trial-balance",None,403)

        # manual journals: balanced only, reversible, system journals immutable
        cash = next(a["id"] for a in A("acct","get","/api/accounts") if a["code"]=="1000")
        eq = next(a["id"] for a in A("acct","get","/api/accounts") if a["code"]=="3000")
        A("acct","post","/api/journals",{"lines":[{"account_id":cash,"debit":"10.00"},{"account_id":eq,"credit":"9.00"}]},400)
        j = A("acct","post","/api/journals",{"memo":"capital","lines":[{"account_id":cash,"debit":"1000.00"},{"account_id":eq,"credit":"1000.00"}]},201)["id"]
        A("acct","post",f"/api/journals/{j}/reverse",{},201)
        A("acct","post",f"/api/journals/{j}/reverse",{},400)                        # already reversed
        sys_j = A("acct","get","/api/journals")
        sysid = next(x["id"] for x in sys_j if x["ref_type"])
        A("acct","post",f"/api/journals/{sysid}/reverse",{},400)
        con = sqlite3.connect(self.path)
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE journal_lines SET debit=debit+1")
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("DELETE FROM journals")
        con.close()

        # audit trail
        log = A("aud","get","/api/audit",None,200)
        self.assertTrue(any("/api/purchase-orders" in r["action"] for r in log))
        self.assertFalse(any(PW in (r["detail"] or "") for r in log))              # passwords never logged

if __name__ == "__main__":
    unittest.main()
