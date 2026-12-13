# Billing App for Shops

Desktop billing software by **Samar Sunny** — samar.sunny34@gmail.com · 03052503676

## Use (Windows)
Double-click `BillingApp.exe`. Nothing to install. Data saves in `billing_data.db`
next to the app. Use **Backup Data** to copy it to a USB/folder.

First run: Windows may show "Windows protected your PC" — click **More info → Run anyway** once.

## Pages
- **Bill** — client row, inline add-item row (Enter adds, no popup), 15+ item rows,
  delete icon/key, summary row with editable Previous Balance (auto-filled from the
  client's last bill), + Add Page for 20+ items, print half A4 (A5) PDF.
- **Saved Items** — store inventory with purchase + sale price, low-stock alert row,
  whole purchase/profit columns hide from Settings.
- **Old Bills** — search, open, reprint, pending balances.
- **Report** — date range sale, profit, cash, pending, top items.
- **Settings** — shop name/phone/address, show/hide purchase price and profit on the
  product page, reduce stock on save, low-stock level, backup, sample items,
  and software contact card.

## Run from source
`python main.py` (Python 3.10+, no extra packages)

## Build Windows exe
GitHub Actions workflow `Build Windows App`, or locally:
`pip install pyinstaller && pyinstaller --onefile --windowed --name BillingApp main.py`
