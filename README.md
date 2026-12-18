# Billing App for Shops

Desktop billing software by **Samar Sunny** — samar.sunny34@gmail.com · 03052503676

## Use (Windows)
Double-click `BillingApp.exe`. Nothing to install. Data saves in `billing_data.db`
next to the app. Use **Backup Data** to copy it to a USB/folder.

First run: Windows may show "Windows protected your PC" — click **More info → Run anyway** once.
Replacing the exe keeps your data: old `billing_data.db` files upgrade automatically
(barcode column added, nothing deleted). A USB barcode scanner works like a keyboard —
no driver or internet needed; you can also type a barcode number and press Enter.

## Pages
- **Bill** — client row, inline add-item row (Enter adds, no popup), USB barcode
  scanner support (click Item Name and scan; repeat scan adds qty; unknown barcode
  asks name/price inline and saves the item), 15+ item rows,
  delete icon/key, summary row with editable Previous Balance (auto-filled from the
  client's last bill), + Add Page for 20+ items, print half A4 (A5) PDF.
- **Saved Items** — store inventory with barcode, purchase + sale price, search by
  name or barcode, low-stock alert row, whole purchase column hides from Settings.
  (No per-item profit column; total profit is on Report.)
- **Old Bills** — search, open, reprint, pending balances.
- **Report** — date range sale, profit, cash, pending, top items.
- **Settings** — shop name/phone/address, show/hide purchase price on the
  product page, reduce stock on save, low-stock level, backup, sample items,
  optional PIN lock, and software contact card.

## Optional PIN lock
Off by default. Set a 4-digit PIN in Settings and the Report page, Settings
page and purchase prices stay locked until the PIN is entered; Bill and Old
Bills always stay open. Setting a PIN shows an 8-digit recovery code once —
write it on paper and keep it safe. Forgot the PIN? Use "PIN bhool gaye?" on
the lock screen with the recovery code to set a new PIN (a fresh recovery
code is issued). Forgot both? Contact the seller:
samar.sunny34@gmail.com · 03052503676.

## Run from source
`python main.py` (Python 3.10+, no extra packages)

## Build Windows exe
GitHub Actions workflow `Build Windows App`, or locally:
`pip install pyinstaller && pyinstaller --onefile --windowed --name BillingApp main.py`
