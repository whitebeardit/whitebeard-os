# Expenses add-on (in development)

Personal spending from the documents you send to the bot: statements, card bills, receipts and invoices, classified and
shown in a dashboard with drill-down. It can't be installed yet: the reader, the local database, the classification and
the totals work from the command line; the bot and the dashboard come next.

`ofx_reader.py` reads Nubank's OFX exports (checking account statement and credit card bill), types each entry and
checks that the bill adds up. When `problems` is not empty, the file must not be stored.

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
```

- **Cash** (default) counts card purchases on the day the bill was paid; unpaid bills and future installments are a
  forecast. **Accrual** counts the whole purchase on the day it was made.
- A category comes from, in order: your choice for that entry, your rules, `keywords.json`. What is left goes to `pending`.
- `undetailed` in the report is money that left the account for purchases the database hasn't seen (a card bill that was
  not imported, or a transfer to a family member). It is not part of the total.
- `taxonomy.json` holds the categories. Your rules live in the database, never in this repository.

Never commit a real statement, not even an anonymized one: tests use invented data only.
