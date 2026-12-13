"""General ledger. Every business document posts a balanced journal; posted journals are immutable
(database triggers) and corrected only by reversal."""
from datetime import date as _date, datetime, timezone
from .db import ERPError

# code, name, type, system_key  (Ethiopian trading company starter chart)
CHART = [
 ("1000","Cash on Hand","asset","cash"),("1010","Bank Accounts","asset","bank"),
 ("1100","Accounts Receivable","asset","ar"),("1200","Inventory","asset","inventory"),
 ("1300","VAT Input (15%)","asset","vat_in"),("1310","Withholding Tax Receivable","asset","wht_recv"),
 ("2000","Accounts Payable","liability","ap"),("2100","Goods Received Not Billed","liability","grni"),
 ("2200","VAT Output (15%)","liability","vat_out"),("2300","Employment Income Tax (PAYE) Payable","liability","paye"),
 ("2310","Pension Payable","liability","pension"),("2320","Salaries Payable","liability","salaries_pay"),("2400","Business Profit Tax Payable","liability","profit_tax"),
 ("3000","Owner's Equity","equity","equity"),("3100","Opening Balance Equity","equity","opening"),
 ("4000","Sales Revenue","income","sales"),("4100","Other Income","income","other_income"),
 ("5000","Cost of Goods Sold","expense","cogs"),("5100","Stock Adjustment","expense","stock_adj"),
 ("6000","Salaries","expense","salaries_exp"),("6010","Employer Pension Contribution","expense","pension_exp"),("6100","Rent","expense",None),("6200","Utilities","expense",None),
 ("6300","Transport and Delivery","expense",None),("6900","Other Operating Expenses","expense",None),
]

def seed_chart(db):
    for code, name, typ, key in CHART:
        db.execute("INSERT OR IGNORE INTO accounts(code,name,type,system_key) VALUES(?,?,?,?)",(code,name,typ,key))
    # databases created before payroll existed have Salaries without its system key
    db.execute("UPDATE accounts SET system_key='salaries_exp' WHERE code='6000' AND system_key IS NULL")

def today():
    return _date.today().isoformat()

def check_date(d):
    try:
        return _date.fromisoformat(d or today()).isoformat()
    except ValueError:
        raise ERPError("Invalid date; use YYYY-MM-DD")

def next_no(db, prefix):
    db.execute("INSERT INTO sequences(prefix,last) VALUES(?,0) ON CONFLICT(prefix) DO NOTHING",(prefix,))
    db.execute("UPDATE sequences SET last=last+1 WHERE prefix=?",(prefix,))
    n = db.execute("SELECT last FROM sequences WHERE prefix=?",(prefix,)).fetchone()[0]
    return f"{prefix}-{n:06d}"

def acct(db, key):
    r = db.execute("SELECT id FROM accounts WHERE system_key=?",(key,)).fetchone()
    if not r: raise ERPError(f"Missing system account: {key}", 500)
    return r["id"]

def post_journal(db, date, memo, lines, ref_type=None, ref_id=None, user=None, reversal_of=None):
    """lines: [(account_id_or_key, debit_cents, credit_cents)]. Must balance."""
    clean = []
    for a, d, c in lines:
        if d == 0 and c == 0: continue
        aid = acct(db, a) if isinstance(a, str) else a
        clean.append((aid, int(d), int(c)))
    if len(clean) < 2: raise ERPError("A journal needs at least two lines")
    if sum(l[1] for l in clean) != sum(l[2] for l in clean):
        raise ERPError("Journal is not balanced (debits must equal credits)")
    if sum(l[1] for l in clean) <= 0: raise ERPError("Journal total must be greater than zero")
    no = next_no(db, "JV")
    cur = db.execute("INSERT INTO journals(no,date,memo,ref_type,ref_id,created_by,reversal_of,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (no, check_date(date), memo, ref_type, ref_id, user, reversal_of, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    jid = cur.lastrowid
    for aid, d, c in clean:
        db.execute("INSERT INTO journal_lines(journal_id,account_id,debit,credit) VALUES(?,?,?,?)",(jid,aid,d,c))
    return jid

def reverse_journal(db, jid, user):
    j = db.execute("SELECT * FROM journals WHERE id=?",(jid,)).fetchone()
    if not j: raise ERPError("Journal not found",404)
    if j["reversal_of"]: raise ERPError("A reversal cannot be reversed")
    if db.execute("SELECT 1 FROM journals WHERE reversal_of=?",(jid,)).fetchone():
        raise ERPError("Journal already reversed")
    if j["ref_type"]: raise ERPError("System-generated journals are corrected by reversing the source document, not directly")
    lines = db.execute("SELECT account_id,debit,credit FROM journal_lines WHERE journal_id=?",(jid,)).fetchall()
    return post_journal(db, today(), f"Reversal of {j['no']}", [(l["account_id"], l["credit"], l["debit"]) for l in lines],
                        user=user, reversal_of=jid)

def balance(db, key):
    """Debit-positive balance of a system account."""
    r = db.execute("""SELECT COALESCE(SUM(debit),0)-COALESCE(SUM(credit),0) FROM journal_lines jl
        JOIN accounts a ON a.id=jl.account_id WHERE a.system_key=?""",(key,)).fetchone()
    return r[0]
