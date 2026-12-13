"""Ethiopian payroll: monthly PAYE brackets, pension (7% employee, 11% employer on basic salary),
payslips and journals. Rates are constants here; check them against current ERCA / Pension Authority
rules with your accountant before real use."""
from .db import ERPError, cents
from . import accounting as acc

EMP_PENSION_PCT = 7
ER_PENSION_PCT = 11
# (upper limit of bracket in ETB per month or None, rate %, fixed deduction in ETB)
PAYE_BRACKETS = [(2000, 0, 0), (4000, 15, 300), (7000, 20, 500), (10000, 25, 850), (14000, 30, 1350), (None, 35, 2050)]

def paye(taxable_cents):
    """Monthly employment income tax on taxable pay (cents)."""
    for limit, rate, ded in PAYE_BRACKETS:
        if limit is None or taxable_cents <= limit * 100:
            return max(0, round(taxable_cents * rate / 100) - ded * 100)

def compute(emp):
    taxable = emp["basic"] + emp["taxable_allow"]
    gross = taxable + emp["nontaxable_allow"]
    ep = round(emp["basic"] * EMP_PENSION_PCT / 100) if emp["pension"] else 0
    rp = round(emp["basic"] * ER_PENSION_PCT / 100) if emp["pension"] else 0
    tax = paye(taxable)
    return {"basic": emp["basic"], "taxable_allow": emp["taxable_allow"], "nontaxable_allow": emp["nontaxable_allow"],
            "gross": gross, "paye": tax, "emp_pension": ep, "er_pension": rp, "net": gross - tax - ep}

def run_payroll(db, user, d):
    period = str(d.get("period",""))
    if len(period) != 7 or period[4] != "-" or not (period[:4] + period[5:]).isdigit() or not 1 <= int(period[5:]) <= 12:
        raise ERPError("Period must look like 2026-12")
    if db.execute("SELECT 1 FROM payroll_runs WHERE period=? AND status<>'void'",(period,)).fetchone():
        raise ERPError("Payroll for this month already exists. Void it first to run again.", 409)
    emps = db.execute("SELECT * FROM employees WHERE active=1 ORDER BY name").fetchall()
    if not emps: raise ERPError("Add at least one active employee first")
    date = acc.check_date(d.get("date"))
    slips = [(e["id"], compute(e)) for e in emps]
    tot = {k: sum(s[k] for _, s in slips) for k in ("gross","paye","emp_pension","er_pension","net")}
    no = acc.next_no(db, "PAYROLL")
    rid = db.execute("INSERT INTO payroll_runs(no,period,date,gross,paye,emp_pension,er_pension,net,status,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (no,period,date,tot["gross"],tot["paye"],tot["emp_pension"],tot["er_pension"],tot["net"],"posted",user)).lastrowid
    for eid, s in slips:
        db.execute("INSERT INTO payslips(run_id,employee_id,basic,taxable_allow,nontaxable_allow,gross,paye,emp_pension,er_pension,net) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (rid,eid,s["basic"],s["taxable_allow"],s["nontaxable_allow"],s["gross"],s["paye"],s["emp_pension"],s["er_pension"],s["net"]))
    jid = acc.post_journal(db, date, f"Payroll {no} for {period}",
        [("salaries_exp", tot["gross"], 0), ("pension_exp", tot["er_pension"], 0), ("paye", 0, tot["paye"]),
         ("pension", 0, tot["emp_pension"] + tot["er_pension"]), ("salaries_pay", 0, tot["net"])], "PAYROLL", rid, user)
    db.execute("UPDATE payroll_runs SET journal_id=? WHERE id=?",(jid,rid))
    return rid

def _run(db, rid):
    r = db.execute("SELECT * FROM payroll_runs WHERE id=?",(rid,)).fetchone()
    if not r: raise ERPError("Payroll run not found",404)
    return r

def pay_run(db, user, rid, d):
    r = _run(db, rid)
    if r["status"] != "posted": raise ERPError(f"Payroll is {r['status']}; only posted payroll can be paid")
    method = d.get("method","bank")
    if method not in ("cash","bank"): raise ERPError("Payment method must be 'cash' or 'bank'")
    acc.post_journal(db, acc.check_date(d.get("date")), f"Salaries paid {r['no']}", [("salaries_pay", r["net"], 0), (method, 0, r["net"])], "PAYROLL", rid, user)
    db.execute("UPDATE payroll_runs SET status='paid' WHERE id=?",(rid,))

def void_run(db, user, rid):
    r = _run(db, rid)
    if r["status"] != "posted": raise ERPError("Only unpaid payroll can be voided")
    j = db.execute("SELECT * FROM journals WHERE id=?",(r["journal_id"],)).fetchone()
    lines = db.execute("SELECT account_id,debit,credit FROM journal_lines WHERE journal_id=?",(j["id"],)).fetchall()
    acc.post_journal(db, acc.today(), f"Void of {r['no']}", [(l["account_id"], l["credit"], l["debit"]) for l in lines],
                     "PAYROLL", rid, user, reversal_of=j["id"])
    db.execute("UPDATE payroll_runs SET status='void' WHERE id=?",(rid,))

def remit(db, user, d):
    """Pay PAYE or pension over to the authority."""
    kind = d.get("kind")
    if kind not in ("paye","pension"): raise ERPError("kind must be 'paye' or 'pension'")
    method = d.get("method","bank")
    if method not in ("cash","bank"): raise ERPError("Payment method must be 'cash' or 'bank'")
    amount = cents(d.get("amount"))
    if amount <= 0: raise ERPError("Amount must be greater than zero")
    if amount > -acc.balance(db, kind): raise ERPError("Amount is more than what is owed")
    label = "PAYE" if kind == "paye" else "Pension"
    return acc.post_journal(db, acc.check_date(d.get("date")), f"{label} remitted", [(kind, amount, 0), (method, 0, amount)], "PAYROLL", 0, user)

def liabilities(db):
    return {"paye_owed": -acc.balance(db,"paye"), "pension_owed": -acc.balance(db,"pension"), "salaries_owed": -acc.balance(db,"salaries_pay")}
