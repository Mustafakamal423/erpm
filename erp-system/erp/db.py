"""Database layer. SQLite now; plain SQL so it can move to PostgreSQL later.
Money is stored as integer cents (1 ETB = 100 cents). Never floats."""
import sqlite3
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
  pw_hash TEXT NOT NULL, role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY, ts TEXT NOT NULL, username TEXT,
  action TEXT NOT NULL, entity TEXT, entity_id INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS sequences(prefix TEXT PRIMARY KEY, last INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  type TEXT NOT NULL CHECK(type IN('asset','liability','equity','income','expense')),
  system_key TEXT UNIQUE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS journals(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL, date TEXT NOT NULL,
  memo TEXT, ref_type TEXT, ref_id INTEGER, created_by TEXT,
  reversal_of INTEGER REFERENCES journals(id), created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_lines(id INTEGER PRIMARY KEY,
  journal_id INTEGER NOT NULL REFERENCES journals(id),
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  debit INTEGER NOT NULL DEFAULT 0 CHECK(debit>=0), credit INTEGER NOT NULL DEFAULT 0 CHECK(credit>=0),
  CHECK(debit=0 OR credit=0));
CREATE TRIGGER IF NOT EXISTS journals_no_update BEFORE UPDATE ON journals
  BEGIN SELECT RAISE(ABORT,'posted journals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS journals_no_delete BEFORE DELETE ON journals
  BEGIN SELECT RAISE(ABORT,'posted journals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS jlines_no_update BEFORE UPDATE ON journal_lines
  BEGIN SELECT RAISE(ABORT,'posted journals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS jlines_no_delete BEFORE DELETE ON journal_lines
  BEGIN SELECT RAISE(ABORT,'posted journals are immutable'); END;
CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  unit TEXT NOT NULL DEFAULT 'pcs', sale_price INTEGER NOT NULL DEFAULT 0, vat_rate REAL NOT NULL DEFAULT 15,
  reorder_level REAL NOT NULL DEFAULT 0, qty_on_hand REAL NOT NULL DEFAULT 0,
  stock_value INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS warehouses(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS stock_moves(id INTEGER PRIMARY KEY, date TEXT NOT NULL,
  item_id INTEGER NOT NULL REFERENCES items(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
  qty REAL NOT NULL, value INTEGER NOT NULL, ref_type TEXT, ref_id INTEGER, memo TEXT);
CREATE TABLE IF NOT EXISTS parties(id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN('customer','supplier')),
  name TEXT NOT NULL, tin TEXT, phone TEXT, email TEXT, address TEXT,
  credit_limit INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, UNIQUE(kind,name));
CREATE TABLE IF NOT EXISTS purchase_orders(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  supplier_id INTEGER NOT NULL REFERENCES parties(id), date TEXT NOT NULL, status TEXT NOT NULL,
  total INTEGER NOT NULL, created_by TEXT, approved_by TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS po_lines(id INTEGER PRIMARY KEY, po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
  item_id INTEGER NOT NULL REFERENCES items(id), qty REAL NOT NULL, unit_cost INTEGER NOT NULL,
  vat_rate REAL NOT NULL, received_qty REAL NOT NULL DEFAULT 0, received_value INTEGER NOT NULL DEFAULT 0,
  billed_value INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS goods_receipts(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  po_id INTEGER NOT NULL REFERENCES purchase_orders(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
  date TEXT NOT NULL, created_by TEXT);
CREATE TABLE IF NOT EXISTS gr_lines(id INTEGER PRIMARY KEY, gr_id INTEGER NOT NULL REFERENCES goods_receipts(id),
  po_line_id INTEGER NOT NULL REFERENCES po_lines(id), item_id INTEGER NOT NULL, qty REAL NOT NULL, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bills(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  supplier_id INTEGER NOT NULL REFERENCES parties(id), po_id INTEGER REFERENCES purchase_orders(id),
  supplier_ref TEXT, date TEXT NOT NULL, due_date TEXT NOT NULL, subtotal INTEGER NOT NULL, vat INTEGER NOT NULL,
  total INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sales_orders(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  customer_id INTEGER NOT NULL REFERENCES parties(id), date TEXT NOT NULL, status TEXT NOT NULL,
  total INTEGER NOT NULL, created_by TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS so_lines(id INTEGER PRIMARY KEY, so_id INTEGER NOT NULL REFERENCES sales_orders(id),
  item_id INTEGER NOT NULL REFERENCES items(id), qty REAL NOT NULL, unit_price INTEGER NOT NULL,
  vat_rate REAL NOT NULL, delivered_qty REAL NOT NULL DEFAULT 0, invoiced_qty REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  so_id INTEGER NOT NULL REFERENCES sales_orders(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
  date TEXT NOT NULL, created_by TEXT);
CREATE TABLE IF NOT EXISTS invoices(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  customer_id INTEGER NOT NULL REFERENCES parties(id), so_id INTEGER REFERENCES sales_orders(id),
  date TEXT NOT NULL, due_date TEXT NOT NULL, subtotal INTEGER NOT NULL, vat INTEGER NOT NULL,
  total INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invoice_lines(id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id),
  item_id INTEGER NOT NULL REFERENCES items(id), qty REAL NOT NULL, unit_price INTEGER NOT NULL,
  vat_rate REAL NOT NULL, amount INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN('receipt','disbursement')), party_id INTEGER NOT NULL REFERENCES parties(id),
  doc_type TEXT NOT NULL, doc_id INTEGER NOT NULL, date TEXT NOT NULL, amount INTEGER NOT NULL,
  wht INTEGER NOT NULL DEFAULT 0, method TEXT NOT NULL, journal_id INTEGER REFERENCES journals(id), created_by TEXT);
CREATE TABLE IF NOT EXISTS returns(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN('sales','purchase')), party_id INTEGER NOT NULL REFERENCES parties(id),
  doc_id INTEGER NOT NULL, date TEXT NOT NULL, subtotal INTEGER NOT NULL, vat INTEGER NOT NULL, total INTEGER NOT NULL,
  refund INTEGER NOT NULL DEFAULT 0, warehouse_id INTEGER REFERENCES warehouses(id), restock INTEGER NOT NULL DEFAULT 1,
  reason TEXT, created_by TEXT);
CREATE TABLE IF NOT EXISTS return_lines(id INTEGER PRIMARY KEY, return_id INTEGER NOT NULL REFERENCES returns(id),
  line_ref INTEGER NOT NULL, item_id INTEGER NOT NULL REFERENCES items(id), qty REAL NOT NULL,
  unit_amount INTEGER NOT NULL, vat_rate REAL NOT NULL, amount INTEGER NOT NULL, cost INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS employees(id INTEGER PRIMARY KEY, name TEXT NOT NULL, tin TEXT, position TEXT,
  hire_date TEXT, basic INTEGER NOT NULL, taxable_allow INTEGER NOT NULL DEFAULT 0,
  nontaxable_allow INTEGER NOT NULL DEFAULT 0, pension INTEGER NOT NULL DEFAULT 1, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS payroll_runs(id INTEGER PRIMARY KEY, no TEXT UNIQUE NOT NULL, period TEXT NOT NULL,
  date TEXT NOT NULL, gross INTEGER NOT NULL, paye INTEGER NOT NULL, emp_pension INTEGER NOT NULL,
  er_pension INTEGER NOT NULL, net INTEGER NOT NULL, status TEXT NOT NULL, journal_id INTEGER, created_by TEXT);
CREATE TABLE IF NOT EXISTS payslips(id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES payroll_runs(id),
  employee_id INTEGER NOT NULL REFERENCES employees(id), basic INTEGER NOT NULL, taxable_allow INTEGER NOT NULL,
  nontaxable_allow INTEGER NOT NULL, gross INTEGER NOT NULL, paye INTEGER NOT NULL, emp_pension INTEGER NOT NULL,
  er_pension INTEGER NOT NULL, net INTEGER NOT NULL);
"""

# columns added after the first release: (table, column, definition)
MIGRATIONS = [("invoices","credited","INTEGER NOT NULL DEFAULT 0"),
              ("bills","credited","INTEGER NOT NULL DEFAULT 0"),
              ("invoice_lines","returned_qty","REAL NOT NULL DEFAULT 0")]

class ERPError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message); self.status = status

def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
    return conn

@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

def init_schema(conn):
    conn.executescript(SCHEMA)
    for table, col, ddl in MIGRATIONS:
        if col not in [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

def cents(value, allow_negative=False):
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ERPError(f"Invalid amount: {value!r}")
    if d != d.quantize(Decimal("0.01")):
        raise ERPError("Amounts can have at most 2 decimals")
    if d < 0 and not allow_negative:
        raise ERPError("Amount cannot be negative")
    return int(d * 100)

def qty_of(value):
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ERPError(f"Invalid quantity: {value!r}")
    if d <= 0:
        raise ERPError("Quantity must be greater than zero")
    return float(round(d, 3))

def money(c):
    return f"{c/100:.2f}"
