
"""Angel One SmartAPI live stock fetcher and watchlist manager.

Watchlist CSV format (preserve this order):
    Exchange,Symbol
    NSE,RELIANCE-EQ
    BSE,RELIANCE
    NFO,NIFTY28DEC26FUT

For compatibility, an NSE cash symbol may also be written without -EQ:
    NSE,RELIANCE

Management examples:
    python fetch_stocks.py --manage search --query "Reliance" --exchange NSE
    python fetch_stocks.py --manage add --query "Reliance" --exchange NSE
    python fetch_stocks.py --manage add --exchange NSE --trading-symbol RELIANCE-EQ
    python fetch_stocks.py --manage remove --exchange NSE --trading-symbol RELIANCE-EQ --yes
    python fetch_stocks.py --manage move --exchange NSE --trading-symbol RELIANCE-EQ --position 1
    python fetch_stocks.py --manage list

Polling examples:
    python fetch_stocks.py
    python fetch_stocks.py --once --force
"""

import os

# Set thread limits before importing pandas/numpy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import argparse
import difflib
import json
import logging
import re
import signal
import sys
import time
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pyotp
import requests
from logzero import logger as smartapi_logger
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from SmartApi import SmartConnect

# Load environment variables
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

# Angel One credentials
ANGEL_API_KEY = os.getenv("ANGEL_API_KEY")
ANGEL_CLIENT_ID = os.getenv("ANGEL_CLIENT_ID")
ANGEL_MPIN = os.getenv("ANGEL_MPIN")
ANGEL_TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET")

# Google Sheets credentials
LIVE_SHEET_ID = os.environ["LIVE_SHEET_ID"]
LIVE_TAB_NAME = "Live_Watchlist"
HISTORY_TAB_NAME = "Price_History"

LIVE_TABLE_NAME = "Live_Stocks_LTP"

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env")

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
IST = ZoneInfo("Asia/Kolkata")

# Google Sheet configuration. Credentials are read only when a Sheets operation runs.
LIVE_TAB_NAME = os.getenv("LIVE_TAB_NAME", "Live_Watchlist")
HISTORY_TAB_NAME = os.getenv("HISTORY_TAB_NAME", "Price_History")

# Watchlist and Angel One Scrip Master configuration.
WATCHLIST_FILE = BASE_DIR / "watchlist.csv"
SCRIP_MASTER_CACHE = BASE_DIR / "OpenAPIScripMaster.json"
SCRIP_MASTER_URL = (
    "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
)

# Polling configuration.
POLL_INTERVAL_SECONDS = max(5, int(os.getenv("POLL_INTERVAL_SECONDS", "15")))
MAX_RUNTIME_SECONDS = max(15, int(os.getenv("MAX_RUNTIME_SECONDS", "225")))
HISTORY_FLUSH_EVERY_N_TICKS = max(
    1, int(os.getenv("HISTORY_FLUSH_EVERY_N_TICKS", "4"))
)
BATCH_SIZE = 50

# Search is strictly limited to 20 results.
MAX_SEARCH_RESULTS = 20

# Keep the newest 1,000 data records in Price_History (header is additional).
HISTORY_MAX_ENTRIES = max(1, int(os.getenv("HISTORY_MAX_ENTRIES", "1000")))

SHEET_COLUMNS = [
    "Timestamp",
    "Exchange",
    "Symbol",
    "Trading_Symbol",
    "Token",
    "LTP",
    "Open",
    "High",
    "Low",
    "Prev_Close",
    "Change",
    "Pct_Change",
    "Volume",
    "Status",
]

WATCHLIST_COLUMNS = ["Exchange", "Symbol"]
SUPPORTED_MASTER_FIELDS = ["exch_seg", "symbol", "token"]

_STOP_REQUESTED = False


def _handle_stop_signal(signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    print(
        f"\nSignal {signum} received. Finishing current tick and flushing pending rows..."
    )


signal.signal(signal.SIGTERM, _handle_stop_signal)
signal.signal(signal.SIGINT, _handle_stop_signal)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Angel One SmartAPI live price fetcher and watchlist manager."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow fetch outside market hours.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Fetch one snapshot and exit.",
    )
    parser.add_argument(
        "--manage",
        choices=["search", "add", "remove", "move", "list"],
        help="Manage watchlist instruments instead of starting the polling loop.",
    )
    parser.add_argument(
        "--query",
        help="Company name, underlying name, or partial trading symbol.",
    )
    parser.add_argument(
        "--exchange",
        default="NSE",
        help="Exchange segment such as NSE, BSE, NFO, BFO, MCX, CDS, NCX, or ALL.",
    )
    parser.add_argument(
        "--trading-symbol",
        help="Exact Angel One trading symbol, useful when a search has multiple matches.",
    )
    parser.add_argument(
        "--selection",
        type=int,
        help="1-based candidate number printed by --manage search.",
    )
    parser.add_argument(
        "--position",
        type=int,
        help="New 1-based CSV position for --manage move.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm destructive operations such as removing a watchlist entry.",
    )
    parser.add_argument(
        "--no-sheet-sync",
        action="store_true",
        help="Change the CSV without immediately refreshing Google Sheets.",
    )
    parser.add_argument(
        "--refresh-master",
        action="store_true",
        help="Force-download the latest Angel One Scrip Master before operating.",
    )
    return parser.parse_args()


def is_market_open(now_ist: datetime) -> bool:
    """NSE/BSE trading window guard: weekdays, 09:00 to 15:45 IST."""
    if now_ist.weekday() >= 5:
        return False
    current_t = now_ist.time()
    return dt_time(9, 0) <= current_t <= dt_time(15, 45)


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable is missing: {name}")
    return value


def _angel_credentials_available() -> bool:
    required = [
        "ANGEL_API_KEY",
        "ANGEL_CLIENT_ID",
        "ANGEL_MPIN",
        "ANGEL_TOTP_SECRET",
    ]
    return all(os.getenv(key, "").strip() for key in required)


def login_smart_api() -> SmartConnect:
    """Login to Angel One using credentials loaded from .env or system environment."""

    api_key = os.getenv("ANGEL_API_KEY")
    client_id = os.getenv("ANGEL_CLIENT_ID")
    mpin = os.getenv("ANGEL_MPIN")
    totp_secret = os.getenv("ANGEL_TOTP_SECRET")

    missing = [
        name
        for name, value in {
            "ANGEL_API_KEY": api_key,
            "ANGEL_CLIENT_ID": client_id,
            "ANGEL_MPIN": mpin,
            "ANGEL_TOTP_SECRET": totp_secret,
        }.items()
        if not value
    ]

    if missing:
        raise RuntimeError(
            f"Missing environment variables: {', '.join(missing)}"
        )

    print("Initializing Angel One SmartAPI...")

    smart_api = SmartConnect(
        api_key=api_key,
        timeout=30
    )

    try:
        print("Generating TOTP...")
        totp = pyotp.TOTP(totp_secret).now()

        print("Connecting to Angel One...")

        session = smart_api.generateSession(
            client_id,
            mpin,
            totp
        )

        if not session or not session.get("status"):
            raise RuntimeError(
                f"Angel One login rejected: {session}"
            )

        print("Angel One authentication successful.")

        return smart_api

    except Exception as exc:
        raise RuntimeError(
            f"Angel One authentication failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    
def _get_sheets_service():
    """Build Google Sheets v4 service using JSON secret or local service account file."""
    creds_json = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    if creds_json:
        try:
            creds_dict = json.loads(creds_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError("GDRIVE_SERVICE_ACCOUNT_JSON is not valid JSON.") from exc
        creds = service_account.Credentials.from_service_account_info(
            creds_dict, scopes=SHEETS_SCOPES
        )
    else:
        local_creds_path = BASE_DIR / "service_account.json"
        if not local_creds_path.exists():
            raise FileNotFoundError(
                "Set GDRIVE_SERVICE_ACCOUNT_JSON or place service_account.json beside fetch_stocks.py."
            )
        creds = service_account.Credentials.from_service_account_file(
            str(local_creds_path), scopes=SHEETS_SCOPES
        )
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def _spreadsheet_id() -> str:
    return _required_env("LIVE_SHEET_ID")


def _execute_sheets_with_retry(request_obj, max_attempts: int = 4):
    """Retry transient Google Sheets API errors (429 / 5xx)."""
    for attempt in range(1, max_attempts + 1):
        try:
            return request_obj.execute()
        except HttpError as err:
            status_code = getattr(err.resp, "status", None)
            retryable = status_code in (429, 500, 502, 503, 504)
            if not retryable or attempt == max_attempts:
                raise
            sleep_sec = min(8.0, 0.75 * (2 ** (attempt - 1)))
            print(
                f"Sheets API HTTP {status_code} on attempt {attempt}/{max_attempts}. "
                f"Retrying in {sleep_sec:.1f}s..."
            )
            time.sleep(sleep_sec)


def ensure_tabs_exist(sheets_service, spreadsheet_id: str) -> None:
    """Create Live_Watchlist and Price_History tabs if they do not exist."""
    meta = _execute_sheets_with_retry(
        sheets_service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets.properties.title",
        )
    )
    existing_titles = {
        sheet.get("properties", {}).get("title") for sheet in meta.get("sheets", [])
    }
    missing = [
        title
        for title in (LIVE_TAB_NAME, HISTORY_TAB_NAME)
        if title not in existing_titles
    ]
    if not missing:
        return

    requests_body = [
        {"addSheet": {"properties": {"title": title}}} for title in missing
    ]
    _execute_sheets_with_retry(
        sheets_service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests_body},
        )
    )
    print(f"Created missing sheet tab(s): {', '.join(missing)}")


def load_scrip_master(force_refresh: bool = False) -> pd.DataFrame:
    """Load Angel One's Scrip Master, refreshing the local cache every 12 hours."""
    cache_exists = SCRIP_MASTER_CACHE.exists()
    should_refresh = force_refresh or not cache_exists

    if cache_exists and not force_refresh:
        age_hours = (
            datetime.now().timestamp() - SCRIP_MASTER_CACHE.stat().st_mtime
        ) / 3600
        should_refresh = age_hours >= 12

    if should_refresh:
        try:
            response = requests.get(SCRIP_MASTER_URL, timeout=45)
            response.raise_for_status()
            temp_path = SCRIP_MASTER_CACHE.with_suffix(".json.tmp")
            temp_path.write_bytes(response.content)
            temp_path.replace(SCRIP_MASTER_CACHE)
            print("Downloaded refreshed Angel One Scrip Master.")
        except Exception as exc:
            if not cache_exists:
                raise RuntimeError(
                    f"Could not download Angel One Scrip Master and no cache exists: {exc}"
                ) from exc
            print(
                f"WARNING: Scrip Master refresh failed ({exc}). Using existing cache."
            )

    with open(SCRIP_MASTER_CACHE, "r", encoding="utf-8") as handle:
        raw_data = json.load(handle)

    if not isinstance(raw_data, list) or not raw_data:
        raise RuntimeError("Angel One Scrip Master returned empty or invalid data.")

    master_df = pd.DataFrame(raw_data)
    missing = [field for field in SUPPORTED_MASTER_FIELDS if field not in master_df.columns]
    if missing:
        raise RuntimeError(
            "Scrip Master is missing required field(s): " + ", ".join(missing)
        )

    for field in [
        "exch_seg", "symbol", "token", "name", "instrumenttype", "expiry",
        "strike", "lotsize",
    ]:
        if field not in master_df.columns:
            master_df[field] = ""
        master_df[field] = master_df[field].fillna("").astype(str).str.strip()

    for field in ["exch_seg", "symbol", "name", "instrumenttype"]:
        master_df[field] = master_df[field].str.upper()

    master_df = master_df[
        (master_df["exch_seg"] != "")
        & (master_df["symbol"] != "")
        & (master_df["token"] != "")
    ].copy()
    return master_df


def _norm(value: Any) -> str:
    """Case/punctuation-insensitive form used for matching names and symbols."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _exchange_segments(master_df: pd.DataFrame) -> list[str]:
    return sorted(master_df["exch_seg"].dropna().astype(str).unique().tolist())


def _candidate_from_master(row: dict[str, Any], score: int = 0) -> dict[str, Any]:
    return {
        "exchange": str(row.get("exch_seg", row.get("exchange", ""))).upper(),
        "symbol": str(row.get("symbol", row.get("tradingsymbol", ""))).upper(),
        "token": str(row.get("token", row.get("symboltoken", ""))),
        "name": str(row.get("name", "")).upper(),
        "instrumenttype": str(row.get("instrumenttype", "")).upper(),
        "expiry": str(row.get("expiry", "")),
        "strike": str(row.get("strike", "")),
        "lotsize": str(row.get("lotsize", "")),
        "score": score,
    }


def _search_score(query: str, name: str, symbol: str) -> int:
    q = _norm(query)
    n = _norm(name)
    s = _norm(symbol)
    if not q:
        return 0
    if q == n or q == s:
        return 1000
    if q in n or q in s:
        return 900

    words = [
        _norm(word)
        for word in re.split(r"\s+", query)
        if len(_norm(word)) >= 3
    ]
    hits = sum(1 for word in words if word in n or word in s)
    if hits:
        return 600 + hits * 20

    best_ratio = max(
        difflib.SequenceMatcher(None, q, n).ratio() if n else 0,
        difflib.SequenceMatcher(None, q, s).ratio() if s else 0,
    )
    return int(best_ratio * 400) if best_ratio >= 0.52 else 0


def search_instruments(
    master_df: pd.DataFrame,
    query: str,
    exchange: str = "NSE",
    smart_api: SmartConnect | None = None,
) -> list[dict[str, Any]]:
    """Search local Scrip Master and supplement results with SmartAPI searchScrip."""
    query = (query or "").strip()
    if not query:
        raise ValueError("Enter a company name, underlying name, or trading symbol.")

    exchange = (exchange or "NSE").strip().upper()
    all_exchanges = _exchange_segments(master_df)
    exchanges = all_exchanges if exchange in ("ALL", "*") else [exchange]
    unknown = [item for item in exchanges if item not in all_exchanges]

    if unknown:
        raise ValueError(
            f"Exchange segment(s) not found in the current Scrip Master: {', '.join(unknown)}. "
            f"Available segments: {', '.join(all_exchanges)}. You can use ALL."
        )

    candidates: dict[tuple[str, str, str], dict[str, Any]] = {}
    master_subset = master_df[master_df["exch_seg"].isin(exchanges)]

    # Local search.
    for row in master_subset.to_dict("records"):
        score = _search_score(query, row.get("name", ""), row.get("symbol", ""))
        if score <= 0:
            continue

        candidate = _candidate_from_master(row, score)
        key = (
            candidate["exchange"],
            candidate["symbol"],
            candidate["token"],
        )
        candidates[key] = candidate

    # Official Search Scrip API supplements the local Scrip Master search.
    if smart_api is not None:
        for segment in exchanges:
            try:
                # Suppress SmartAPI's own INFO result listing.
                # Otherwise its logger produces a second copy of the search output.
                previous_log_level = smartapi_logger.level
                previous_global_disable = logging.root.manager.disable

                smartapi_logger.setLevel(logging.WARNING)
                logging.disable(logging.INFO)

                try:
                    response = smart_api.searchScrip(segment, query)
                finally:
                    logging.disable(previous_global_disable)
                    smartapi_logger.setLevel(previous_log_level)

                if not response or not response.get("status"):
                    continue

                for item in response.get("data") or []:
                    symbol = str(
                        item.get("tradingsymbol", "")
                    ).upper().strip()
                    token = str(item.get("symboltoken", "")).strip()
                    item_exchange = str(
                        item.get("exchange", segment)
                    ).upper().strip()

                    if not symbol or not token:
                        continue

                    master_match = master_df[
                        (master_df["exch_seg"] == item_exchange)
                        & (
                            (master_df["symbol"] == symbol)
                            | (master_df["token"] == token)
                        )
                    ]

                    if not master_match.empty:
                        base = master_match.iloc[0].to_dict()
                        candidate = _candidate_from_master(
                            base,
                            _search_score(
                                query,
                                base.get("name", ""),
                                symbol,
                            ) or 700,
                        )
                        candidate["symbol"] = symbol
                        candidate["token"] = token
                    else:
                        candidate = _candidate_from_master(
                            {
                                "exch_seg": item_exchange,
                                "symbol": symbol,
                                "token": token,
                                "name": "",
                            },
                            700,
                        )

                    key = (
                        candidate["exchange"],
                        candidate["symbol"],
                        candidate["token"],
                    )

                    if (
                        key not in candidates
                        or candidate["score"] > candidates[key]["score"]
                    ):
                        candidates[key] = candidate

            except Exception as exc:
                print(
                    f"WARNING: SmartAPI searchScrip failed for {segment}: {exc}"
                )

    results = list(candidates.values())

    def sort_key(item: dict[str, Any]):
        symbol = item["symbol"]
        instrument_type = item["instrumenttype"]

        equity_preference = 0

        if instrument_type == "EQ" or symbol.endswith("-EQ"):
            equity_preference = 3
        elif instrument_type == "FUT" or symbol.endswith("FUT"):
            equity_preference = 2
        elif instrument_type in ("CE", "PE") or symbol.endswith(("CE", "PE")):
            equity_preference = 1

        return (
            -item["score"],
            -equity_preference,
            item["exchange"],
            symbol,
        )

    # HARD LIMIT: No more than 20 search results can leave this function.
    return sorted(results, key=sort_key)[:MAX_SEARCH_RESULTS]


def find_exact_instrument(
    master_df: pd.DataFrame,
    exchange: str,
    trading_symbol: str,
) -> dict[str, Any] | None:
    """Find exact trading symbol, allowing NSE cash shorthand such as RELIANCE."""
    exchange = (exchange or "NSE").strip().upper()
    trading_symbol = (trading_symbol or "").strip().upper()

    if not trading_symbol:
        return None

    exchanges = (
        _exchange_segments(master_df)
        if exchange in ("ALL", "*")
        else [exchange]
    )

    possible_symbols = [trading_symbol]

    if exchange in ("NSE", "ALL", "*") and "-" not in trading_symbol:
        possible_symbols.append(trading_symbol + "-EQ")

    subset = master_df[
        master_df["exch_seg"].isin(exchanges)
        & master_df["symbol"].isin(possible_symbols)
    ]

    if subset.empty:
        subset = master_df[
            master_df["exch_seg"].isin(exchanges)
            & (master_df["name"].map(_norm) == _norm(trading_symbol))
        ]

    if subset.empty:
        return None

    rows = [
        _candidate_from_master(row, 1000)
        for row in subset.to_dict("records")
    ]

    if len(rows) > 1:
        equity_rows = [
            row
            for row in rows
            if row["instrumenttype"] == "EQ"
            or row["symbol"].endswith("-EQ")
        ]

        if len(equity_rows) == 1:
            return equity_rows[0]

        raise ValueError(
            f"'{trading_symbol}' matches multiple instruments. "
            "Specify its exact trading symbol and exchange."
        )

    return rows[0]


def print_search_results(results: list[dict[str, Any]]) -> None:
    """Print no more than 20 candidates, showing only exchange and symbol."""
    if not results:
        print("\nNo matching instruments found.")
        return

    displayed = results[:MAX_SEARCH_RESULTS]

    print(
        f"\nShowing {len(displayed)} matching instrument(s) "
        f"(maximum {MAX_SEARCH_RESULTS}):\n"
    )

    for index, item in enumerate(displayed, start=1):
        print(f"[{index}]")
        print(f"    Exchange       : {item['exchange']}")
        print(f"    Trading Symbol : {item['symbol']}\n")


def choose_instrument(
    results: list[dict[str, Any]],
    query: str,
    exchange: str,
    trading_symbol: str | None = None,
    selection: int | None = None,
) -> dict[str, Any]:
    """Choose an exact requested symbol, explicit result number, or safe equity default."""
    if not results:
        raise ValueError(
            "No matching instrument was found; watchlist was not changed."
        )

    if trading_symbol:
        wanted = trading_symbol.strip().upper()

        exact = [
            item for item in results
            if item["symbol"] == wanted
        ]

        if len(exact) == 1:
            return exact[0]

        if not exact:
            raise ValueError(
                f"Trading symbol '{wanted}' is not in the search results. "
                "Check the exchange and try again."
            )

        raise ValueError(
            f"Trading symbol '{wanted}' is not unique; narrow the exchange."
        )

    if selection is not None:
        if selection < 1 or selection > len(results):
            raise ValueError(
                f"Selection must be between 1 and {len(results)}."
            )
        return results[selection - 1]

    if len(results) == 1:
        return results[0]

    exchange = (exchange or "NSE").strip().upper()

    if exchange in ("NSE", "BSE"):
        equities = [
            item
            for item in results
            if item["instrumenttype"] == "EQ"
            or item["symbol"].endswith("-EQ")
        ]

        if len(equities) == 1:
            return equities[0]

    query_norm = _norm(query)

    exact = [
        item
        for item in results
        if query_norm in (
            _norm(item["name"]),
            _norm(item["symbol"]),
        )
    ]

    if len(exact) == 1:
        return exact[0]

    # Results have already been printed by _get_target_instrument().
    # Do not print them again here.
    raise ValueError(
        "Search is ambiguous. Re-run with --selection N or "
        "--trading-symbol EXACT_SYMBOL. "
        "The watchlist has not been changed."
    )


def read_watchlist_rows(
    watchlist_path: Path | None = None,
) -> list[dict[str, str]]:
    """Read CSV in its current order; create an empty two-column file if missing."""
    if watchlist_path is None:
        watchlist_path = WATCHLIST_FILE

    if not watchlist_path.exists():
        pd.DataFrame(
            columns=WATCHLIST_COLUMNS
        ).to_csv(watchlist_path, index=False)
        print(f"Created empty watchlist: {watchlist_path}")

    try:
        watchlist = pd.read_csv(
            watchlist_path,
            dtype=str,
            encoding="utf-8-sig",
        ).fillna("")
    except pd.errors.EmptyDataError:
        watchlist = pd.DataFrame(columns=WATCHLIST_COLUMNS)

    normalized_headers = {
        str(column).strip().lower(): column
        for column in watchlist.columns
    }

    if watchlist.empty and not watchlist.columns.tolist():
        watchlist = pd.DataFrame(columns=WATCHLIST_COLUMNS)
        normalized_headers = {
            "exchange": "Exchange",
            "symbol": "Symbol",
        }

    missing = [
        required
        for required in WATCHLIST_COLUMNS
        if required.lower() not in normalized_headers
    ]

    if missing:
        raise ValueError(
            f"{watchlist_path.name} must contain columns Exchange and Symbol. "
            f"Missing: {', '.join(missing)}"
        )

    watchlist = watchlist.rename(
        columns={
            normalized_headers["exchange"]: "Exchange",
            normalized_headers["symbol"]: "Symbol",
        }
    )

    rows: list[dict[str, str]] = []

    for _, row in watchlist.iterrows():
        exchange = str(row.get("Exchange", "")).strip().upper()
        symbol = str(row.get("Symbol", "")).strip().upper()

        if exchange and symbol:
            rows.append(
                {
                    "Exchange": exchange,
                    "Symbol": symbol,
                }
            )

    return rows


def write_watchlist_rows(
    rows: list[dict[str, str]],
    watchlist_path: Path | None = None,
) -> None:
    """Atomically write the canonical two-column watchlist CSV."""
    if watchlist_path is None:
        watchlist_path = WATCHLIST_FILE

    output = pd.DataFrame(rows, columns=WATCHLIST_COLUMNS)

    temp_path = watchlist_path.with_suffix(".csv.tmp")
    output.to_csv(temp_path, index=False)
    temp_path.replace(watchlist_path)


def _resolve_watchlist_row(
    row: dict[str, str],
    master_lookup: dict[tuple[str, str], dict[str, Any]],
    name_lookup: dict[tuple[str, str], list[dict[str, Any]]],
) -> dict[str, Any] | None:
    exchange = row["Exchange"].upper()
    raw_symbol = row["Symbol"].upper()

    possible = [raw_symbol]

    if exchange == "NSE" and "-" not in raw_symbol:
        possible.append(raw_symbol + "-EQ")

    for symbol in possible:
        match = master_lookup.get((exchange, symbol))
        if match:
            return match

    name_matches = name_lookup.get(
        (exchange, _norm(raw_symbol)),
        [],
    )

    if len(name_matches) == 1:
        return name_matches[0]

    return None


def build_master_lookups(master_df: pd.DataFrame):
    master_lookup: dict[
        tuple[str, str],
        dict[str, Any],
    ] = {}

    name_lookup: dict[
        tuple[str, str],
        list[dict[str, Any]],
    ] = {}

    for record in master_df.to_dict("records"):
        candidate = _candidate_from_master(record)

        master_lookup[
            (candidate["exchange"], candidate["symbol"])
        ] = candidate

        name_key = (
            candidate["exchange"],
            _norm(candidate["name"]),
        )

        if name_key[1]:
            name_lookup.setdefault(name_key, []).append(candidate)

    return master_lookup, name_lookup


def read_and_sync_watchlist(
    watchlist_path: Path,
    master_df: pd.DataFrame,
) -> pd.DataFrame:
    """Resolve the current ordered CSV against the Scrip Master.

    The CSV's Symbol may be a trading symbol (RELIANCE-EQ) or NSE shorthand
    (RELIANCE). Exact exchange + symbol matching is attempted first.
    """
    output_columns = [
        "Exchange",
        "Symbol",
        "Trading_Symbol",
        "token",
    ]

    rows = read_watchlist_rows(watchlist_path)

    if not rows:
        return pd.DataFrame(columns=output_columns)

    master_lookup, name_lookup = build_master_lookups(master_df)

    resolved_rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for row in rows:
        exchange = row["Exchange"]
        raw_symbol = row["Symbol"]

        resolved = _resolve_watchlist_row(
            row,
            master_lookup,
            name_lookup,
        )

        if resolved:
            display_name = resolved["name"] or raw_symbol
            trading_symbol = resolved["symbol"]
            token = resolved["token"]
        else:
            display_name = raw_symbol
            trading_symbol = raw_symbol
            token = ""

        key = (exchange, trading_symbol)

        if key in seen:
            continue

        seen.add(key)

        resolved_rows.append(
            {
                "Exchange": exchange,
                "Symbol": display_name,
                "Trading_Symbol": trading_symbol,
                "token": token,
            }
        )

    return pd.DataFrame(
        resolved_rows,
        columns=output_columns,
    )


def _row_matches_instrument(
    row: dict[str, str],
    target: dict[str, Any],
    master_lookup,
    name_lookup,
) -> bool:
    if row["Exchange"] != target["exchange"]:
        return False

    resolved = _resolve_watchlist_row(
        row,
        master_lookup,
        name_lookup,
    )

    if resolved:
        return (
            resolved["exchange"] == target["exchange"]
            and resolved["symbol"] == target["symbol"]
        )

    return _norm(row["Symbol"]) in {
        _norm(target["symbol"]),
        _norm(target["name"]),
    }


def _get_target_instrument(
    args,
    master_df: pd.DataFrame,
    smart_api=None,
):
    exchange = (args.exchange or "NSE").strip().upper()

    if args.trading_symbol:
        exact = find_exact_instrument(
            master_df,
            exchange,
            args.trading_symbol,
        )

        if exact:
            return exact

        raise ValueError(
            f"Trading symbol '{args.trading_symbol}' "
            f"was not found in exchange '{exchange}'."
        )

    if not args.query:
        raise ValueError(
            "Provide --query or --trading-symbol for this operation."
        )

    results = search_instruments(
        master_df,
        args.query,
        exchange,
        smart_api,
    )

    if args.manage == "search":
        print_search_results(results)
        return None

    # Print once before making the selection.
    print_search_results(results)

    return choose_instrument(
        results,
        args.query,
        exchange,
        trading_symbol=None,
        selection=args.selection,
    )


def _manage_watchlist(
    args,
    master_df: pd.DataFrame,
    smart_api=None,
) -> bool:
    """Run search/add/remove/move/list. Return True if CSV content changed."""
    action = args.manage
    rows = read_watchlist_rows(WATCHLIST_FILE)

    if action == "list":
        if not rows:
            print("watchlist.csv is empty.")
            return False

        master_lookup, name_lookup = build_master_lookups(master_df)

        print("\nCurrent watchlist order:\n")

        for index, row in enumerate(rows, start=1):
            resolved = _resolve_watchlist_row(
                row,
                master_lookup,
                name_lookup,
            )

            if resolved:
                print(
                    f"{index}. {row['Exchange']} | {resolved['name']} | "
                    f"{resolved['symbol']} | token {resolved['token']}"
                )
            else:
                print(
                    f"{index}. {row['Exchange']} | {row['Symbol']} | "
                    "NOT FOUND in Scrip Master"
                )

        return False

    if action == "search":
        if not args.query:
            raise ValueError(
                "Provide --query for --manage search."
            )

        results = search_instruments(
            master_df,
            args.query,
            args.exchange,
            smart_api,
        )

        # Only one display call. Result count is capped at 20.
        print_search_results(results)
        return False

    target = _get_target_instrument(
        args,
        master_df,
        smart_api,
    )

    if target is None:
        return False

    master_lookup, name_lookup = build_master_lookups(master_df)

    matching_indexes = [
        index
        for index, row in enumerate(rows)
        if _row_matches_instrument(
            row,
            target,
            master_lookup,
            name_lookup,
        )
    ]

    if action == "add":
        if matching_indexes:
            print(
                f"Already in watchlist: {target['exchange']} "
                f"{target['symbol']} (token {target['token']}). "
                "No change made."
            )
            return False

        rows.append(
            {
                "Exchange": target["exchange"],
                "Symbol": target["symbol"],
            }
        )

        write_watchlist_rows(rows)

        print(
            f"ADDED: {target['exchange']} | "
            f"{target['name'] or target['symbol']} | "
            f"{target['symbol']} | token {target['token']}"
        )

        return True

    if action == "remove":
        if not args.yes:
            raise ValueError(
                "Removal requires explicit confirmation. "
                "Re-run with --yes (or set confirm_remove=true in GitHub Actions)."
            )

        if not matching_indexes:
            print(
                f"Not in watchlist: {target['exchange']} "
                f"{target['symbol']}. No change made."
            )
            return False

        rows = [
            row
            for index, row in enumerate(rows)
            if index not in set(matching_indexes)
        ]

        write_watchlist_rows(rows)

        print(
            f"REMOVED: {target['exchange']} {target['symbol']}"
        )

        return True

    if action == "move":
        if not args.position or args.position < 1:
            raise ValueError(
                "--manage move requires --position with a value of 1 or greater."
            )

        if not matching_indexes:
            raise ValueError(
                f"Cannot move {target['exchange']} {target['symbol']}: "
                "it is not in watchlist.csv."
            )

        if args.position > len(rows):
            raise ValueError(
                f"Position must be between 1 and {len(rows)}."
            )

        before_move = [dict(row) for row in rows]

        old_index = matching_indexes[0]
        moved_row = rows.pop(old_index)
        rows.insert(args.position - 1, moved_row)

        if rows == before_move:
            print(
                "Instrument is already at that position. No change made."
            )
            return False

        write_watchlist_rows(rows)

        print(
            f"MOVED: {target['exchange']} {target['symbol']} "
            f"to position {args.position}."
        )

        return True

    raise ValueError(
        f"Unsupported watchlist operation: {action}"
    )


def _to_sheet_cell(value):
    """Convert scalar values to clean JSON-serializable Google Sheets cells."""
    if value is None:
        return ""

    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass

    if isinstance(value, (int, float, str, bool)):
        return value

    return str(value)


def fetch_quotes_in_batches(
    smart_api: SmartConnect,
    synced_df: pd.DataFrame,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Fetch FULL market data in batches of up to 50 tokens per exchange segment."""
    quotes_map: dict[
        tuple[str, str],
        dict[str, Any],
    ] = {}

    if synced_df.empty:
        return quotes_map

    valid_df = synced_df.dropna(subset=["token"]).copy()

    valid_df = valid_df[
        valid_df["token"].astype(str).str.strip() != ""
    ]

    if valid_df.empty:
        return quotes_map

    for exchange, group in valid_df.groupby("Exchange", sort=False):
        tokens = (
            group["token"]
            .astype(str)
            .drop_duplicates()
            .tolist()
        )

        for start_idx in range(0, len(tokens), BATCH_SIZE):
            chunk = tokens[start_idx:start_idx + BATCH_SIZE]

            response = smart_api.getMarketData(
                "FULL",
                {exchange: chunk},
            )

            if not response or not response.get("status"):
                raise RuntimeError(
                    f"getMarketData failed for {exchange}: {response}"
                )

            fetched = (
                response.get("data") or {}
            ).get("fetched", [])

            for item in fetched:
                token = str(
                    item.get("symbolToken", "")
                ).strip()

                if token:
                    quotes_map[(exchange, token)] = item

            if start_idx + BATCH_SIZE < len(tokens):
                time.sleep(0.25)

    return quotes_map


def build_snapshot_rows(
    synced_df: pd.DataFrame,
    quotes_map: dict[tuple[str, str], dict[str, Any]],
    fetched_at_str: str,
) -> tuple[list[list[Any]], list[list[Any]]]:
    """Build Live_Watchlist rows and valid Price_History rows."""
    all_rows: list[list[Any]] = []
    ok_rows: list[list[Any]] = []

    for _, row in synced_df.iterrows():
        exchange = str(row["Exchange"])
        display_name = str(row["Symbol"])
        trading_symbol = str(row["Trading_Symbol"])

        token = (
            str(row["token"]).strip()
            if pd.notna(row["token"])
            else ""
        )

        quote = (
            quotes_map.get((exchange, token), {})
            if token
            else {}
        )

        ltp_raw = quote.get("ltp")
        close_raw = quote.get("close")

        change = None
        pct_change = None

        try:
            if ltp_raw is not None and close_raw is not None:
                ltp_num = float(ltp_raw)
                close_num = float(close_raw)

                change = round(ltp_num - close_num, 2)

                if close_num != 0:
                    pct_change = round(
                        (change / close_num) * 100,
                        2,
                    )

        except (TypeError, ValueError):
            change = None
            pct_change = None

        if not token:
            status = "Symbol Not Found"
        elif not quote:
            status = "No Quote Data"
        else:
            status = "OK"

        record = [
            _to_sheet_cell(fetched_at_str),
            _to_sheet_cell(exchange),
            _to_sheet_cell(display_name),
            _to_sheet_cell(trading_symbol),
            _to_sheet_cell(token if token else "NOT_FOUND"),
            _to_sheet_cell(ltp_raw),
            _to_sheet_cell(quote.get("open")),
            _to_sheet_cell(quote.get("high")),
            _to_sheet_cell(quote.get("low")),
            _to_sheet_cell(close_raw),
            _to_sheet_cell(change),
            _to_sheet_cell(pct_change),
            _to_sheet_cell(quote.get("tradeVolume")),
            _to_sheet_cell(status),
        ]

        all_rows.append(record)

        if status == "OK":
            ok_rows.append(record)

    return all_rows, ok_rows



def sync_live_watchlist_tab(
    sheets_service,
    spreadsheet_id: str,
    live_rows: list[list],
) -> None:
    """
    Updates Live_Watchlist and automatically resizes the existing
    Google Sheets Table named Live_Stocks_LTP.

    All current watchlist rows become part of the actual Google Sheets
    Table, preserving its filters, header, and table formatting.
    """

    payload = [SHEET_COLUMNS] + live_rows
    new_total_rows = len(payload)

    # STEP 1: Update cell values.
    _execute_sheets_with_retry(
        sheets_service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{LIVE_TAB_NAME}!A1",
            valueInputOption="USER_ENTERED",
            body={"values": payload},
        )
    )

    # STEP 2: Retrieve sheet ID and existing table metadata.
    metadata = _execute_sheets_with_retry(
        sheets_service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId,title),tables(tableId,name,range))",
        )
    )

    target_sheet = None

    for sheet in metadata.get("sheets", []):
        properties = sheet.get("properties", {})

        if properties.get("title") == LIVE_TAB_NAME:
            target_sheet = sheet
            break

    if target_sheet is None:
        raise RuntimeError(
            f"Google Sheets tab '{LIVE_TAB_NAME}' was not found."
        )

    sheet_id = target_sheet["properties"]["sheetId"]

    # STEP 3: Locate the existing Google Sheets Table.
    tables = target_sheet.get("tables", [])

    table = next(
        (
            item for item in tables
            if item.get("name") == LIVE_TABLE_NAME
        ),
        None,
    )

    # Fallback: detect a table anchored at A1 if its name differs.
    if table is None:
        table = next(
            (
                item for item in tables
                if item.get("range", {}).get("startRowIndex", 0) == 0
                and item.get("range", {}).get("startColumnIndex", 0) == 0
            ),
            None,
        )

    if table is None:
        raise RuntimeError(
            f"Google Sheets Table '{LIVE_TABLE_NAME}' was not found "
            f"in tab '{LIVE_TAB_NAME}'. Values were written, "
            "but the table range could not be resized."
        )

    table_id = table["tableId"]
    old_range = table.get("range", {})

    old_total_rows = old_range.get(
        "endRowIndex",
        new_total_rows,
    )

    # STEP 4: Expand or shrink the actual table.
    new_table_range = {
        "sheetId": sheet_id,
        "startRowIndex": 0,
        "endRowIndex": new_total_rows,
        "startColumnIndex": 0,
        "endColumnIndex": len(SHEET_COLUMNS),
    }

    _execute_sheets_with_retry(
        sheets_service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "requests": [
                    {
                        "updateTable": {
                            "table": {
                                "tableId": table_id,
                                "range": new_table_range,
                            },
                            "fields": "range",
                        }
                    }
                ]
            },
        )
    )

    # STEP 5: Clear stale rows when watchlist entries are removed.
    if old_total_rows > new_total_rows:
        clear_start = new_total_rows + 1
        clear_end = old_total_rows

        if clear_start <= clear_end:
            _execute_sheets_with_retry(
                sheets_service.spreadsheets().values().clear(
                    spreadsheetId=spreadsheet_id,
                    range=(
                        f"{LIVE_TAB_NAME}!A{clear_start}:"
                        f"N{clear_end}"
                    ),
                )
            )

    print(
        f"Live_Watchlist updated: {len(live_rows)} instrument(s). "
        f"Google Sheets Table '{LIVE_TABLE_NAME}' resized to "
        f"A1:N{new_total_rows}."
    )


def trim_history_tab(
    sheets_service,
    spreadsheet_id: str,
    max_entries: int = HISTORY_MAX_ENTRIES,
) -> int:
    """Delete oldest Price_History data rows, preserving the header and newest N rows."""
    if max_entries < 1:
        raise ValueError(
            "HISTORY_MAX_ENTRIES must be at least 1."
        )

    column_response = _execute_sheets_with_retry(
        sheets_service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"{HISTORY_TAB_NAME}!A:A",
            majorDimension="ROWS",
            valueRenderOption="UNFORMATTED_VALUE",
        )
    )

    column_values = column_response.get("values", [])

    if not column_values:
        return 0

    first_cell = (
        str(column_values[0][0]).strip().casefold()
        if column_values[0]
        else ""
    )

    if first_cell != "timestamp":
        print(
            f"WARNING: {HISTORY_TAB_NAME}!A1 is not the expected 'Timestamp' header; "
            "skipping automatic history trimming to avoid deleting the wrong rows."
        )
        return 0

    data_entries = max(0, len(column_values) - 1)
    excess_entries = data_entries - max_entries

    if excess_entries <= 0:
        return 0

    metadata = _execute_sheets_with_retry(
        sheets_service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets.properties(sheetId,title)",
        )
    )

    history_sheet_id = None

    for sheet in metadata.get("sheets", []):
        properties = sheet.get("properties", {})

        if properties.get("title") == HISTORY_TAB_NAME:
            history_sheet_id = properties.get("sheetId")
            break

    if history_sheet_id is None:
        raise RuntimeError(
            f"Could not find Google Sheets tab '{HISTORY_TAB_NAME}'."
        )

    # Row 1 is the header (0-based index 0).
    # Delete oldest records immediately below it.
    _execute_sheets_with_retry(
        sheets_service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "requests": [
                    {
                        "deleteDimension": {
                            "range": {
                                "sheetId": history_sheet_id,
                                "dimension": "ROWS",
                                "startIndex": 1,
                                "endIndex": 1 + excess_entries,
                            }
                        }
                    }
                ]
            },
        )
    )

    print(
        f"Price_History retention: deleted {excess_entries} oldest entries; "
        f"kept the newest {max_entries} data entries plus the header."
    )

    return excess_entries



def flush_history_tab(
    sheets_service, spreadsheet_id: str, history_buffer: list[list]
) -> None:
    """
    Appends buffered rows to Price_History and automatically
    sorts all entries by Timestamp (newest first).

    Header always remains in row 1.
    """

    if not history_buffer:
        return

    # STEP 1: Check whether header already exists.
    existing = _execute_sheets_with_retry(
        sheets_service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"{HISTORY_TAB_NAME}!A1:N1",
        )
    )

    has_header = bool(existing.get("values"))

    rows_to_append = (
        history_buffer
        if has_header
        else [SHEET_COLUMNS] + history_buffer
    )

    # STEP 2: Append new history entries.
    _execute_sheets_with_retry(
        sheets_service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"{HISTORY_TAB_NAME}!A:N",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows_to_append},
        )
    )

    # STEP 3: Get Price_History sheet ID.
    metadata = _execute_sheets_with_retry(
        sheets_service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets.properties(sheetId,title)",
        )
    )

    sheet_id = next(
        (
            sheet["properties"]["sheetId"]
            for sheet in metadata.get("sheets", [])
            if sheet["properties"]["title"] == HISTORY_TAB_NAME
        ),
        None,
    )

    if sheet_id is None:
        raise RuntimeError(
            f"Could not find sheet tab: {HISTORY_TAB_NAME}"
        )

    # STEP 4: Find the last populated row.
    timestamp_values = _execute_sheets_with_retry(
        sheets_service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"{HISTORY_TAB_NAME}!A:A",
        )
    )

    last_row = len(timestamp_values.get("values", []))

    # STEP 5: Sort all data rows by Timestamp, newest first.
    if last_row > 2:
        _execute_sheets_with_retry(
            sheets_service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={
                    "requests": [
                        {
                            "sortRange": {
                                "range": {
                                    "sheetId": sheet_id,
                                    "startRowIndex": 1,
                                    "endRowIndex": last_row,
                                    "startColumnIndex": 0,
                                    "endColumnIndex": len(SHEET_COLUMNS),
                                },
                                "sortSpecs": [
                                    {
                                        "dimensionIndex": 0,
                                        "sortOrder": "DESCENDING",
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        )

    print(
        f"Price_History updated and sorted: "
        f"{last_row - 1} entries (newest first)."
    )

    # STEP 6: Clear buffer after successful append and sort.
    history_buffer.clear()


def _run_single_snapshot(
    master_df: pd.DataFrame | None = None,
    smart_api: SmartConnect | None = None,
) -> None:
    """Fetch one quote snapshot and sync both Google Sheet tabs."""
    if master_df is None:
        master_df = load_scrip_master()

    if smart_api is None:
        smart_api = login_smart_api()

    sheets_service = _get_sheets_service()
    spreadsheet_id = _spreadsheet_id()

    ensure_tabs_exist(
        sheets_service,
        spreadsheet_id,
    )

    synced_df = read_and_sync_watchlist(
        WATCHLIST_FILE,
        master_df,
    )

    quotes_map = fetch_quotes_in_batches(
        smart_api,
        synced_df,
    )

    fetched_at = datetime.now(IST).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    live_rows, history_rows = build_snapshot_rows(
        synced_df,
        quotes_map,
        fetched_at,
    )

    sync_live_watchlist_tab(
        sheets_service,
        spreadsheet_id,
        live_rows,
    )

    flush_history_tab(
        sheets_service,
        spreadsheet_id,
        history_rows,
    )

    print(
        f"Snapshot [{fetched_at} IST]: synced {len(live_rows)} watchlist row(s) "
        f"to {LIVE_TAB_NAME}; appended {len(history_rows)} valid history row(s)."
    )


def _manage_mode(
    args,
    master_df: pd.DataFrame,
) -> None:
    smart_api = None

    if (
        args.manage in ("search", "add", "remove")
        and _angel_credentials_available()
    ):
        try:
            smart_api = login_smart_api()
        except Exception as exc:
            print(
                "WARNING: SmartAPI login unavailable; "
                f"using local Scrip Master search only: {exc}"
            )

    changed = _manage_watchlist(
        args,
        master_df,
        smart_api,
    )

    if changed and not args.no_sheet_sync:
        print(
            "\nWatchlist CSV updated. Refreshing Google Sheets now..."
        )

        _run_single_snapshot(
            master_df,
            smart_api,
        )

    elif changed:
        print(
            "CSV updated. Google Sheets refresh was skipped "
            "(--no-sheet-sync)."
        )


def _run_polling_loop(
    args,
    master_df: pd.DataFrame,
    smart_api: SmartConnect,
) -> None:
    now_ist = datetime.now(IST)

    if not args.force and not is_market_open(now_ist):
        print(
            f"Outside market hours ({now_ist.strftime('%Y-%m-%d %H:%M:%S %Z')}). "
            "Skipping run. Pass --force to override."
        )
        return

    sheets_service = _get_sheets_service()
    spreadsheet_id = _spreadsheet_id()

    ensure_tabs_exist(
        sheets_service,
        spreadsheet_id,
    )

    history_buffer: list[list[Any]] = []
    loop_start = time.monotonic()
    next_tick_deadline = loop_start
    tick = 0

    try:
        while not _STOP_REQUESTED:
            tick += 1
            tick_now_ist = datetime.now(IST)

            if not args.force and not is_market_open(tick_now_ist):
                print(
                    "Market window ended. Stopping polling loop."
                )
                break

            if (
                not args.once
                and (time.monotonic() - loop_start) >= MAX_RUNTIME_SECONDS
            ):
                print(
                    f"Reached max loop window ({MAX_RUNTIME_SECONDS}s). "
                    "Stopping cleanly before next cron cycle."
                )
                break

            synced_df = read_and_sync_watchlist(
                WATCHLIST_FILE,
                master_df,
            )

            quotes_map = fetch_quotes_in_batches(
                smart_api,
                synced_df,
            )

            fetched_at = tick_now_ist.strftime(
                "%Y-%m-%d %H:%M:%S"
            )

            live_rows, ok_rows = build_snapshot_rows(
                synced_df,
                quotes_map,
                fetched_at,
            )

            # Live_Watchlist is updated on every polling tick.
            sync_live_watchlist_tab(
                sheets_service,
                spreadsheet_id,
                live_rows,
            )

            history_buffer.extend(ok_rows)

            # Price_History flush frequency is configurable.
            if (
                args.once
                or tick % HISTORY_FLUSH_EVERY_N_TICKS == 0
            ):
                flush_history_tab(
                    sheets_service,
                    spreadsheet_id,
                    history_buffer,
                )

            print(
                f"Tick #{tick} [{fetched_at} IST]: synced {len(live_rows)} "
                f"watchlist row(s) to {LIVE_TAB_NAME}."
            )

            if args.once:
                break

            next_tick_deadline += POLL_INTERVAL_SECONDS
            now_mono = time.monotonic()

            if now_mono > next_tick_deadline:
                missed_slots = (
                    int(
                        (now_mono - next_tick_deadline)
                        // POLL_INTERVAL_SECONDS
                    )
                    + 1
                )

                next_tick_deadline += (
                    missed_slots * POLL_INTERVAL_SECONDS
                )

            while (
                not _STOP_REQUESTED
                and time.monotonic() < next_tick_deadline
            ):
                time.sleep(
                    min(
                        0.25,
                        next_tick_deadline - time.monotonic(),
                    )
                )

    finally:
        if history_buffer:
            try:
                flush_history_tab(
                    sheets_service,
                    spreadsheet_id,
                    history_buffer,
                )
            except Exception as flush_err:
                print(
                    f"Final Price_History flush failed: {flush_err}"
                )


def main() -> int:
    args = parse_args()

    try:
        master_df = load_scrip_master(
            force_refresh=args.refresh_master
        )

        if args.manage:
            _manage_mode(
                args,
                master_df,
            )
            return 0

        smart_api = login_smart_api()

        _run_polling_loop(
            args,
            master_df,
            smart_api,
        )

        return 0

    except Exception as exc:
        print(
            f"ERROR: {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
