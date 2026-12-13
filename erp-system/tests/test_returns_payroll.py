import os, tempfile, unittest
from erp.app import create_app
from decimal import Decimal as D
from erp import payroll

PW = "correct-horse-battery"

class ReturnsPayroll(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = tempfile.mkdtemp()
        cls.app = create_app(os.path.join(d, "t.db"), secret="s")
        cls.app.init_db(PW)
        cls.c = cls.app.test_client()
        assert cls.c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 200

    def A(self, m, url, body=None, expect=None):
        r = self.c.get(url) if m == "get" else getattr(self.c, m)(url, json=body or {})
        if expect is not None:
            ok = r.status_code in (200, 201) if expect in (200, 201) else r.status_code == expect
            self.assertTrue(ok, f"expected {expect}: {m} {url} -> {r.status_code} {r.get_json()}")
        return r.get_json()

    def tb(self):
        t = self.A("get", "/api/reports/trial-balance", expect=200)
        self.assertEqual(t["total_debit"], t["total_credit"])
        return {r["code"]: D(r["debit"]) - D(r["credit"]) for r in t["rows"]}

    def test_paye_brackets(self):
        self.assertEqual(payroll.paye(200000), 0)           # 2,000 -> 0
        self.assertEqual(payroll.paye(500000), 50000)       # 5,000 -> 500
        self.assertEqual(payroll.paye(1500000), 320000)     # 15,000 -> 3,200
        self.assertEqual(payroll.paye(1200000), 225000)     # 12,000 -> 2,250

    def test_returns_and_payroll(self):
        A = self.A
        item = A("post", "/api/items", {"sku": "A", "name": "Item", "sale_price": "100", "vat_rate": 15}, 201)["id"]
        sup = A("post", "/api/parties", {"kind": "supplier", "name": "S"}, 201)["id"]
        cus = A("post", "/api/parties", {"kind": "customer", "name": "C"}, 201)["id"]
        wh = A("post", "/api/warehouses", {"name": "Main"}, 201)["id"]
        po = A("post", "/api/purchase-orders", {"supplier_id": sup, "lines": [{"item_id": item, "qty": 10, "unit_cost": "50"}]}, 201)["id"]
        A("post", f"/api/purchase-orders/{po}/submit", {}, 201)
        A("post", f"/api/purchase-orders/{po}/receive", {"warehouse_id": wh}, 201)
        bill = A("post", f"/api/purchase-orders/{po}/bill", {}, 201)["id"]
        A("post", f"/api/bills/{bill}/pay", {"amount": "575"}, 200)
        so = A("post", "/api/sales-orders", {"customer_id": cus, "lines": [{"item_id": item, "qty": 4}]}, 201)["id"]
        A("post", f"/api/sales-orders/{so}/confirm", {}, 200)
        A("post", f"/api/sales-orders/{so}/deliver", {"warehouse_id": wh}, 201)
        invid = A("post", f"/api/sales-orders/{so}/invoice", {}, 201)["id"]
        A("post", f"/api/invoices/{invid}/pay", {"amount": "460"}, 200)
        line = A("get", f"/api/invoices/{invid}")["lines"][0]["id"]

        # ---- sales return
        A("post", f"/api/invoices/{invid}/return", {"lines": [{"line_id": line, "qty": 5}], "warehouse_id": wh}, 400)   # more than sold
        A("post", f"/api/invoices/{invid}/return", {"lines": [{"line_id": line, "qty": 1}], "warehouse_id": wh, "refund": "500"}, 400)  # refund too big
        cn = A("post", f"/api/invoices/{invid}/return", {"lines": [{"line_id": line, "qty": 1}], "warehouse_id": wh, "refund": "115"}, 201)["id"]
        r = A("get", f"/api/returns/{cn}")
        self.assertEqual((r["subtotal"], r["vat"], r["total"]), ("100.00", "15.00", "115.00"))
        v = [x for x in A("get", "/api/invoices") if x["id"] == invid][0]
        self.assertEqual(v["paid"], "345.00"); self.assertEqual(v["status"], "paid")
        A("post", f"/api/invoices/{invid}/return", {"lines": [{"line_id": line, "qty": 3.5}], "warehouse_id": wh}, 400)  # only 3 left
        stock = {x["sku"]: x for x in A("get", "/api/stock")["items"]}["A"]
        self.assertEqual((stock["qty_on_hand"], stock["stock_value"]), (7, "350.00"))
        bal = self.tb()
        self.assertEqual(bal["1100"], 0)           # receivable settled
        inc = A("get", "/api/reports/income-statement?start=2000-01-01")
        self.assertEqual(inc["net_profit"], "150.00")                     # 300 sales - 150 cogs

        # ---- purchase return (bill already paid -> supplier refunds)
        bl = A("get", f"/api/bills/{bill}")["lines"][0]
        A("post", f"/api/bills/{bill}/return", {"lines": [{"line_id": bl["id"], "qty": 2}], "warehouse_id": wh, "refund": "999"}, 400)
        pr = A("post", f"/api/bills/{bill}/return", {"lines": [{"line_id": bl["id"], "qty": 2}], "warehouse_id": wh, "refund": "115"}, 201)["id"]
        self.assertEqual(A("get", f"/api/returns/{pr}")["total"], "115.00")
        b = [x for x in A("get", "/api/bills") if x["id"] == bill][0]
        self.assertEqual((b["paid"], b["status"]), ("460.00", "paid"))
        stock = {x["sku"]: x for x in A("get", "/api/stock")["items"]}["A"]
        self.assertEqual((stock["qty_on_hand"], stock["stock_value"]), (5, "250.00"))
        bal = self.tb()
        self.assertEqual(bal["2000"], 0)             # payable settled
        self.assertEqual(bal["1200"], D("250.00"))         # inventory GL = stock subledger
        vat = A("get", "/api/reports/vat?start=2000-01-01")
        self.assertEqual((vat["output_vat"], vat["input_vat"]), ("45.00", "60.00"))

        # ---- payroll
        A("post", "/api/users", {"username": "sal", "password": PW, "role": "sales"}, 201)
        other = self.app.test_client(); other.post("/api/login", json={"username": "sal", "password": PW})
        self.assertEqual(other.get("/api/employees").status_code, 403)
        A("post", "/api/employees", {"name": "Abebe", "basic": "10000", "taxable_allow": "2000", "nontaxable_allow": "500"}, 201)
        A("post", "/api/payroll", {"period": "2026-13"}, 400)
        run = A("post", "/api/payroll", {"period": "2026-12", "date": "2026-12-25"}, 201)["id"]
        A("post", "/api/payroll", {"period": "2026-12"}, 409)
        p = A("get", f"/api/payroll/{run}")
        s = p["slips"][0]
        self.assertEqual((s["gross"], s["paye"], s["emp_pension"], s["er_pension"], s["net"]),
                         ("12500.00", "2250.00", "700.00", "1100.00", "9550.00"))
        self.tb()
        A("post", f"/api/payroll/{run}/pay", {"method": "bank"}, 200)
        A("post", f"/api/payroll/{run}/void", {}, 400)                   # paid runs cannot be voided
        A("post", "/api/payroll/remit", {"kind": "paye", "amount": "9999"}, 400)
        A("post", "/api/payroll/remit", {"kind": "paye", "amount": "2250"}, 201)
        A("post", "/api/payroll/remit", {"kind": "pension", "amount": "1800"}, 201)
        liab = A("get", "/api/payroll/liabilities")
        self.assertEqual((liab["paye_owed"], liab["pension_owed"], liab["salaries_owed"]), ("0.00", "0.00", "0.00"))
        run2 = A("post", "/api/payroll", {"period": "2027-01"}, 201)["id"]
        A("post", f"/api/payroll/{run2}/void", {}, 200)
        self.tb()
        A("post", "/api/payroll", {"period": "2027-01"}, 201)           # period can be re-run after void

if __name__ == "__main__":
    unittest.main()
