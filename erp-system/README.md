# ERP: trading and distribution (Ethiopia, ETB)

Flask + SQLite modular monolith with a single-page web UI.

## Run
    pip install -r requirements.txt
    ERP_ADMIN_PASSWORD='choose-a-long-password' python -m erp      # http://127.0.0.1:8000
    # production: set ERP_SECRET, ERP_HTTPS=1 and run behind gunicorn/HTTPS (see Dockerfile)
If ERP_ADMIN_PASSWORD is not set, a password is generated and printed once on first start.

## Test
    python3 -m unittest tests.test_flow -v

## What it does
Purchase orders (approval above a limit, no self-approval), partial goods receipts, supplier bills with 3-way match (GRN, GRNI, bill), supplier payments;
sales orders with credit-limit check, deliveries (COGS at moving-average cost), invoices (VAT 15%), receipts with customer withholding tax (3%);
multi-warehouse stock with negative-stock block; double-entry ledger with immutable journals; Ethiopian starter chart of accounts;
reports (trial balance, income statement, VAT, aging, stock valuation, dashboard); roles (admin, manager, accountant, purchasing, sales, warehouse, auditor); audit log.
Money is stored as integer cents.

## Not included (be honest before selling this)
Payroll/HR (PAYE, pension), manufacturing, fixed assets, sales returns/credit notes, purchase price variance, Amharic UI, Ethiopian calendar,
ERCA e-invoicing/fiscal machine integration, PostgreSQL, backups UI. Tax rules must be reviewed by a qualified Ethiopian accountant before real use.


## Added in version 2
- **Returns:** credit notes (customer returns, goods back to stock or written off as damaged, optional cash refund) and debit notes (goods back to the supplier). VAT, stock and ledger reverse correctly.
- **Payroll (Ethiopia):** employees, monthly PAYE brackets, pension 7% employee and 11% employer, payslips, salary payment, PAYE and pension remittance, void of unpaid runs. Rates live in `erp/payroll.py`; confirm them with your accountant.
- **Printing:** invoices, purchase orders, credit/debit notes and payslips print from the browser with your company header (set it in Settings). Invoices are internal copies, not ERCA fiscal invoices.
- **Phone layout** and **Amharic** menu and labels (switch in the header). Dates also show in the Ethiopian calendar. Amharic wording should be reviewed by a native speaker.
- Run all tests: `python3 -m unittest discover tests`
