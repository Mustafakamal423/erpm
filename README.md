# erpm

A complete ERP for a trading and distribution company in Ethiopia, built from scratch with Flask and SQLite. The code is in the [erp-system](erp-system) folder.

## Features
- Purchasing: purchase orders with approval limits, goods receipts, supplier bills and payments
- Sales: sales orders, deliveries, invoices, payments with 3% withholding tax, and customer credit limits
- Returns: credit notes for customers and debit notes for suppliers
- Stock: multiple warehouses and moving-average valuation, and negative stock is blocked
- Accounting: double-entry ledger with Ethiopian chart of accounts, 15% VAT, trial balance, income statement, and receivables and payables aging
- Payroll: Ethiopian PAYE brackets, pension (7% and 11%), and payslips
- Security: 7 user roles, audit log, hashed passwords, login throttling
- Languages: English, Amharic and Arabic (right-to-left), with Ethiopian calendar dates
- Printing: invoices, purchase orders, credit and debit notes, and payslips

## Run it
cd erp-system
pip install -r requirements.txt
set ERP_ADMIN_PASSWORD=choose-a-strong-password
python -m erp
Open http://127.0.0.1:8000 and sign in as admin.

On PowerShell use $env:ERP_ADMIN_PASSWORD="..." instead of set.

## Test it
python -m unittest discover tests
## Before real business use
Have an accountant review the accounts, tax and payroll rates. Run it behind HTTPS, back up the database daily, and add ERCA e-invoicing if your customers need it. Printed invoices are internal copies, not fiscal invoices.

## License
MIT
