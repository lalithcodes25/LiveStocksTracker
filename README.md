# Test

cd <to the project path>
python -m venv .venv
.\.venv\Scripts\Activate

# (if not installed)

pip install -r requirements.txt
python fetch_live_stocks.py --force --once

# Store in github secrets

GDRIVE_SERVICE_ACCOUNT_JSON -> entire value as service_account.json

Angel One live stock fetcher + watchlist automation
This package updates the existing fetch_live_stocks.py flow and adds GitHub Actions watchlist management. It continues to write to your existing Google spreadsheet through the Google Sheets API.
Files to place in your repository
Copy these files to the matching paths:
File in this package Destination in your repository
fetch_live_stocks.py fetch_live_stocks.py
fetch_live_stocks.py Optional compatibility launcher; lets you use the python fetch_live_stocks.py ... command while keeping all implementation in fetch_live_stocks.py
.github/workflows/livestocks.yml .github/workflows/livestocks.yml (replace the old file)
.github/workflows/manage_watchlist.yml .github/workflows/manage_watchlist.yml (new)
.github/workflows/sync_watchlist_csv.yml .github/workflows/sync_watchlist_csv.yml (new)
watchlist.example.csv Use as a reference only; do not overwrite your real watchlist.csv blindly

Important filename correction: the supplied workflow called fetch_live_stocks.py, but the Python file you supplied is named fetch_live_stocks.py. The updated workflows consistently call fetch_live_stocks.py.

1. Watchlist CSV format
   The CSV remains deliberately simple and ordered:
   Exchange,Symbol
   NSE,RELIANCE-EQ
   NSE,TCS-EQ
   BSE,RELIANCE
   NFO,NIFTY28DEC26FUT
   Use the exact Trading Symbol displayed by the search result for BSE and derivative instruments. For NSE cash equities, both NSE,RELIANCE and NSE,RELIANCE-EQ are supported; the script resolves the shorthand to the Scrip Master entry ending in -EQ when that exact symbol exists.

The two columns mean:

- Exchange: the Angel One exchange segment, such as NSE, BSE, NFO, BFO, MCX, CDS, or NCX.
- Symbol: normally the exact Angel One trading symbol. You do not enter token, LTP, or company name separately.
  Keep the row order as the order you want to see in Live_Watchlist. The script preserves that order, resolves each token dynamically from Angel One's Scrip Master, and ignores duplicate exchange/trading-symbol combinations.

Do not put the full company name into the CSV unless it exactly matches a Scrip Master name; the CSV is best kept to symbols. Use the GitHub search workflow to turn a company-name query into a canonical trading symbol. 2. Required GitHub repository secrets
In Repository → Settings → Secrets and variables → Actions, make sure these secrets exist:
Secret Purpose
ANGEL_API_KEY Angel One API key
ANGEL_CLIENT_ID Angel One client ID
ANGEL_MPIN Angel One MPIN
ANGEL_TOTP_SECRET TOTP seed used by pyotp
LIVE_SHEET_ID Google spreadsheet ID for LiveStocksTracker
GDRIVE_SERVICE_ACCOUNT_JSON Full Google service-account JSON content

The service-account email must have edit access to the Google spreadsheet. The Live_Watchlist and Price_History tab names default to Live_Watchlist and Price_History; they can be changed with the LIVE_TAB_NAME and HISTORY_TAB_NAME environment variables.

For the GitHub management workflow to commit a modified CSV, set Settings → Actions → General → Workflow permissions to Read and write permissions. The workflow itself requests contents: write.

Your existing requirements.txt should include the same libraries already used by your current script: pandas, pyotp, requests, python-dotenv, google-api-python-client, google-auth, and smartapi-python. No new third-party library was added by the management feature. 3. GitHub Actions: add a stock by company name
After committing the new workflow files to the repository's default branch:

1. Open Actions → Manage Angel One Watchlist → Run workflow.
2. Choose add.
3. Enter a query such as Reliance, TCS, HDFC Bank, or an exact trading symbol.
4. Enter the exchange, e.g. NSE or BSE. Use ALL to search all exchange segments in the Scrip Master.
5. Run the workflow.
   If there is one safe equity match, it is selected automatically. If several instruments match, the run prints a numbered candidate list and fails without changing the CSV. Re-run the workflow with the exact trading_symbol from the log, or use the numbered selection field. For derivatives, use the exact symbol or explicit selection so you do not accidentally add the wrong expiry or strike.

On a successful add, the workflow:

1. Resolves the instrument against Angel One's Scrip Master / Search Scrip results.
2. Appends the exact trading symbol to watchlist.csv if it is not already present.
3. Commits and pushes the CSV change.
4. Fetches a one-shot quote snapshot and immediately refreshes Google Sheets.
   The Live_Watchlist tab is overwritten in the same order as the CSV. Price_History gets a new row only when the quote status is OK. The history tab is capped at 1,000 data entries (the header is additional): after every history flush, the oldest excess rows are physically deleted and the newest 1,000 entries remain. Set HISTORY_MAX_ENTRIES to change the cap.
5. GitHub Actions: remove, move, search, list, and refresh
   Use Actions → Manage Angel One Watchlist → Run workflow:
   Operation Inputs Effect
   search query, exchange Prints at most 20 matches, showing only Exchange and Trading Symbol; does not modify CSV or Sheets
   add query or trading_symbol, exchange, optionally selection Adds instrument, commits CSV, refreshes Sheets
   remove trading_symbol or query, exchange, confirm_remove=true Removes matching CSV row, commits, refreshes Sheets
   move trading_symbol or query, exchange, position Moves instrument to the requested 1-based CSV position, commits, refreshes Sheets
   list none Prints current CSV order and resolved token details
   refresh_sheet none Re-fetches current watchlist and refreshes Google Sheets without editing CSV

Removal intentionally requires confirm_remove=true in GitHub Actions. This avoids deleting an instrument just because the operation dropdown was changed accidentally.
Two-run selection example
Run 1: choose search, query NIFTY, exchange NFO. The action log shows at most 20 candidates, and each candidate contains only Exchange and Trading Symbol. Copy the exact trading symbol for the contract you want.

Run 2: choose add, enter the same exchange and paste that value into trading_symbol. The script will add that exact contract. The displayed candidate index can also be passed through selection, but the exact trading symbol is less likely to become ambiguous if results are reordered. 5. Direct CSV changes from VS Code
You can still manage the watchlist manually. Open watchlist.csv in VS Code and:

- Add a row to add an instrument.
- Delete a row to remove an instrument.
- Move rows up or down to change the displayed order.
- Change the exchange column when moving to a different exchange segment.
  Save and commit/push watchlist.csv. The Sync Direct Watchlist CSV Changes to Google Sheets workflow runs on a push that changes this file, then fetches one snapshot and updates the sheet. If you do not want to push yet, run locally:
  python fetch_live_stocks.py --once --force
  That command reads the current CSV and refreshes Google Sheets directly.
  Search output format and history retention
  A search such as python fetch_live_stocks.py --manage search --query "Reliance" --exchange NSE returns no more than 20 candidates. Each candidate prints only these two fields:
  Showing 2 matching instrument(s) (maximum 20):

[1]
Exchange : NSE
Trading Symbol : RELIANCE-EQ

[2]
Exchange : NSE
Trading Symbol : RELIANCE-BE
The exact candidates depend on the current Angel One Scrip Master; this is an example of the layout, not a promise that both instruments will be returned.

To discover current MCX futures contracts, search by the commodity name and let the Scrip Master return the exact expiry-specific trading symbols:
python fetch_live_stocks.py --manage search --query "CRUDEOIL" --exchange MCX --refresh-master
python fetch_live_stocks.py --manage search --query "GOLD" --exchange MCX --refresh-master
python fetch_live_stocks.py --manage search --query "SILVER" --exchange MCX --refresh-master
python fetch_live_stocks.py --manage search --query "NATURALGAS" --exchange MCX --refresh-master
python fetch_live_stocks.py --manage search --query "COPPER" --exchange MCX --refresh-master
These are underlying search terms, not fixed contract symbols: expiry-specific trading symbols change, so copy the exact symbol returned by the current Scrip Master. An after-hours quote may be the last traded price rather than a live market update.

Price_History retention is controlled by HISTORY_MAX_ENTRIES (default 1000). The limit means 1,000 data rows plus the one header row. On each history flush, the script deletes the oldest extra data rows from the Google Sheets tab. It does not delete history just because a stock is removed from watchlist.csv. 6. VS Code / local terminal commands
Put your existing secrets in a local .env beside fetch_live_stocks.py (do not commit .env). For Google Sheets authentication, either set GDRIVE_SERVICE_ACCOUNT_JSON in .env or place service_account.json beside the script.

# Search for a company or symbol

python fetch_live_stocks.py --manage search --query "Reliance" --exchange NSE

# Equivalent command (the implementation file):

python fetch_live_stocks.py --manage search --query "Reliance" --exchange NSE

# Add. If a unique equity is found, it is added and Sheets refreshes automatically.

python fetch_live_stocks.py --manage add --query "Reliance" --exchange NSE

# Add using an exact symbol from the search results

python fetch_live_stocks.py --manage add --exchange NSE --trading-symbol RELIANCE-EQ

# Remove; --yes is mandatory

python fetch_live_stocks.py --manage remove --exchange NSE --trading-symbol RELIANCE-EQ --yes

# Move a stock to the first position

python fetch_live_stocks.py --manage move --exchange NSE --trading-symbol RELIANCE-EQ --position 1

# Show current watchlist and token resolution

python fetch_live_stocks.py --manage list

# Change CSV but do not update Sheets yet

python fetch_live_stocks.py --manage add --query "Reliance" --exchange NSE --no-sheet-sync

# Refresh current CSV into Google Sheets

python fetch_live_stocks.py --once --force

# Normal polling for the configured MAX_RUNTIME_SECONDS

python fetch_live_stocks.py

# One snapshot even outside market hours

python fetch_live_stocks.py --once --force
When a management operation changes the CSV, local runs refresh Sheets automatically unless --no-sheet-sync is supplied. The GitHub management workflow uses --no-sheet-sync during the edit, commits the CSV first, and then runs the one-shot sheet refresh. 7. End-to-end flow and dry-run cases
The outputs below are illustrative; actual matches, tokens, expiries, and prices come from the current Angel One Scrip Master and API response.
Case A — Add Reliance on NSE
Input in GitHub Actions: operation=add, query=Reliance, exchange=NSE.

Illustrative selection:
Found matching instrument(s):
[1] RELIANCE
Exchange : NSE
Trading Symbol : RELIANCE-EQ
Token : 2885
Instrument : EQ

ADDED: NSE | RELIANCE | RELIANCE-EQ | token 2885
CSV becomes:
Exchange,Symbol
NSE,RELIANCE-EQ
The workflow commits the CSV, then the one-shot fetcher resolves token 2885, requests market data, overwrites the Live_Watchlist tab, and appends an OK quote to Price_History if Angel One returns quote data.
Case B — Search an NFO instrument with multiple expiries
Input: operation=search, query=NIFTY, exchange=NFO.

If several futures/options match, the program prints each trading symbol, token, instrument type, expiry, strike, and lot size. It does not change the CSV. Re-run operation=add and provide the exact trading_symbol (or a numbered selection).
Case C — Remove one instrument through GitHub
Input: operation=remove, exchange=NSE, trading_symbol=RELIANCE-EQ, confirm_remove=true.

The code resolves the CSV row to its canonical exchange + trading symbol and removes it. The commit is pushed, then Live_Watchlist is rewritten without that instrument. The old row is cleared from the live tab if it had been at the end of the previous list.

Price_History is not cleared when an instrument is removed from the watchlist. It retains the newest 1,000 valid quote entries across all instruments; only entries older than the newest 1,000 are deleted by the retention routine.
Case D — Move a stock to the first row
Input: operation=move, exchange=NSE, trading_symbol=TCS-EQ, position=1.

The script moves that row to the first CSV position. The sheet is rewritten in that order on the immediate refresh.
Case E — Manually reorder/remove from VS Code
Before:
Exchange,Symbol
NSE,RELIANCE-EQ
NSE,TCS-EQ
NSE,INFY-EQ
After moving TCS to the top and deleting INFY:
Exchange,Symbol
NSE,TCS-EQ
NSE,RELIANCE-EQ
Commit and push. The CSV-sync workflow updates Live_Watchlist in this exact order and clears old trailing rows. Alternatively run python fetch_live_stocks.py --once --force locally.
Case F — Wrong symbol or no match
If the search finds no instrument, or an exact trading symbol is not present in the selected exchange, the command exits with an error and does not alter the CSV. Search with exchange=ALL or try the exchange's canonical trading symbol.
Case G — Add the same instrument twice
The script compares canonical exchange + trading symbol after resolving the CSV row. If the instrument already exists, it reports that and does not add a duplicate. 8. Important behavior and limitations

- CSV is the source of truth. Every fetch reads it again, so direct add/remove/reorder changes take effect without editing Python code.
- Exchange is part of the instrument identity. NSE and BSE entries are distinct even when the underlying company is the same.
- Derivatives must use exact trading symbols. For futures/options, select the expiry and strike shown by Angel One; do not enter only the underlying name in the CSV.
- Name search depends on Angel One's searchable Scrip Master/Search Scrip data. Many equity names are searchable by company name or ticker, but an informal alias or an abbreviation not present in Angel One's data cannot be guaranteed. Search by the familiar ticker (for example SBIN) when the full phrase produces no result.
- Live tab removal is immediate on refresh. The script clears the unused trailing A:N cells, including when the previous run was in a different process.
- Price history is append-only. Removing a ticker from the watchlist does not erase its previously collected history rows.
- Manual force outside market hours is not a promise of a fresh trade. Angel One may return the last available quote or no quote data depending on the instrument and market state.
- The continuous polling schedule is still equity-session oriented: the current loop runs Monday-Friday from 09:00 to 15:45 IST. NSE/BSE cash and equity derivatives fit this window. Although the resolver can find other Scrip Master segments such as MCX or CDS, this version does not continuously poll their full extended sessions. A --once --force run can request a single snapshot outside the window; for continuous MCX/CDS monitoring, exchange-specific active-hours and cron schedules would need to be added. MCX hours vary by commodity and US daylight-saving period.
- Workflow dispatch availability: GitHub requires a workflow_dispatch workflow file to be present on the repository's default branch before it appears in the Actions UI.

9. Source references

- Angel One's Python SDK exposes searchScrip(exchange, searchscrip) and getMarketData(mode, exchangeTokens): https://github.com/angel-one/smartapi-python/blob/main/SmartApi/smartConnect.py
- Angel One documents Search Scrip as the way to retrieve individual scrip tokens, and describes the Scrip Master fields: https://smartapi.angelone.in/docs
- GitHub documents manual workflow inputs and their supported types: https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax
