# Expenses add-on

Personal spending from the bank statements and card bills you send to the bot, classified and added up by month. Reads
Nubank's OFX exports and payment receipts from a photo or a PDF; itemized invoices come next.

```sh
./bootstrap.sh --apply --addon expenses
```

Then send the OFX file to your assistant in a private chat, or ask "how much did I spend on restaurants in March?".

- `expenses_mcp.py` is the MCP server; `skills/expenses` tells the assistant how to use it. Only the owner's assistants
  get the server (`owner_only`), never team assistants or Office roles.
- An account the database hasn't seen is not stored until you say whose it is, so a company statement stays out.
- Company documents belong to the company's finance skill, if there is one. When it isn't clear, the assistant asks.
- The assistant suggests categories; a rule is only saved after you confirm it. Fixing one purchase offers the rule for the
  others with the same name (`same_name`).
- **Classified without asking**: for card purchases whose name makes the category obvious, the assistant may use
  `suggest_rule` and tell you afterwards. Such a rule never changes what already has a category, loses to your own rules,
  and is undone with `reject_suggestion`. Names of people, Pix, transfers and income are always asked.
- **Accounts status**: `accounts_status` (and the dashboard) shows, per account and card, until which day there is data and
  whether a file is late or a bill is missing in the middle.

- Receipts (Pix, boleto, card, cash): the assistant reads the picture and sends the fields. If the payment is already in a
  statement or bill, nothing is added; otherwise it counts as provisional until the file with it arrives. A scheduled
  payment or a card bill payment is not spending.
- "Send me the dashboard": a picture with the month's charts and an HTML file that opens offline and drills down to each
  store. The picture needs Chrome or Chromium on the machine (`EXPENSES_BROWSER` picks another one); without it, only the
  file is sent. `EXPENSES_OWNER_NAME` is the name shown for the owner.
- **Recurring charges and savings**: `recurring_charges` lists what comes back every month around the same day, with price
  changes and possible duplicates. A `savings` goal tracks money put aside (investments in minus out).
- **PDF receipts**: `read_pdf` needs `pdftotext` (poppler-utils). `EXPENSES_PDF_DIRS` limits the folders it may read from.
  Statements and card bills stay OFX-only.
- Goals are monthly limits for the family: the total, a group or a category. The assistant warns at 80% and at 100%, when an
  import or a new category makes a goal cross that line.
- `work` is for what a self-employed family member spends on their job. It is part of the spending, but not of the total goal.
- For a family group, run the server with `EXPENSES_SHARED=1`: income is never shown, and undoing an import or removing a
  rule is not available there. Everyone in the group sees all the spending.

## Command line

`ofx_reader.py` reads Nubank's OFX exports (checking account statement and credit card bill), types each entry and
checks that the bill adds up. When `problems` is not empty, the file is not stored, with one exception: the difference is
exactly what was left unpaid from the previous bill, already imported (or up to 2 cents of rounding).

```sh
python3 addons/expenses/ofx_reader.py statement.ofx          # counts and totals only
python3 addons/expenses/ofx_reader.py statement.ofx --json   # every entry
```

`expenses.py` keeps everything in a local SQLite database, in `$JARVIS_DATA/expenses` (or `--data DIR`), together with a
copy of each file. `wb_export` leaves that folder out unless you pass `--with-expenses`.

```sh
python3 addons/expenses/expenses.py import bill.ofx                  # same file twice changes nothing; `undo ID` reverts
python3 addons/expenses/expenses.py pending                          # what still needs a category
python3 addons/expenses/expenses.py rule-add "corner gym" health.gym_sports
python3 addons/expenses/expenses.py report --month 2026-03           # groups; add --path food, then --path food.restaurants
python3 addons/expenses/expenses.py report --month 2026-03 --basis accrual
python3 addons/expenses/expenses.py goal-set food 150000             # in cents; `goals` shows the progress
```

- **Cash** (default) counts card purchases on the day the bill was paid; unpaid bills and future installments are a
  forecast. **Accrual** counts the whole purchase on the day it was made.
- **Monthly** counts each purchase on the day it was made and only the month's installment. Goals use it, so a card
  purchase shows up before the bill is paid.
- A category comes from, in order: your choice for that entry, your rules, `keywords.json`. What is left goes to `pending`.
- `undetailed` in the report is money that left the account for purchases the database hasn't seen (a card bill that was
  not imported, or a transfer to a family member). It is not part of the total.
- `taxonomy.json` holds the categories. Your rules live in the database, never in this repository.

Never commit a real statement, not even an anonymized one: tests use invented data only.
