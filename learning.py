import json
import os
import time
import requests
from datetime import datetime, timezone
from dotenv import load_dotenv

from py_clob_client_v2 import (
    ClobClient,
    MarketOrderArgs,
    OrderType,
    PartialCreateOrderOptions,
)
from py_clob_client_v2.order_builder.constants import BUY

# ==================================================
# CONFIG
# ==================================================
HOST = "https://clob.polymarket.com"
CHAIN_ID = 137
TARGET_WALLET = "0xba389f76b0119aed07c53c9029852664bd97e406"
POLL_INTERVAL = 5

MIN_PRICE = 0.05
MAX_PRICE = 0.95
MAX_MARKET_EXPOSURE = 5

# We dropped processed_trades.json! We ONLY keep exposure tracking.
MARKET_EXPOSURE_FILE = "market_exposure.json"

# ==================================================
# CONFIG & CLIENT INITIALIZATION
# ==================================================
def load_config():
    load_dotenv()
    private_key = os.getenv("POLYMARKET_PRIVATE_KEY")
    funder = os.getenv("POLYMARKET_FUNDER")

    if not private_key or not funder:
        raise ValueError("POLYMARKET_PRIVATE_KEY or POLYMARKET_FUNDER missing")
    return private_key, funder

def create_client(private_key, funder):
    temp_client = ClobClient(HOST, chain_id=CHAIN_ID, key=private_key)
    api_creds = temp_client.create_or_derive_api_key()
    print("Authenticated successfully")
    return ClobClient(
        HOST, chain_id=CHAIN_ID, key=private_key, creds=api_creds, signature_type=1, funder=funder
    )

# ==================================================
# EXPOSURE STORAGE (Keep this so restarts don't over-allocate)
# ==================================================
def load_market_exposure():
    if not os.path.exists(MARKET_EXPOSURE_FILE):
        return {}
    try:
        with open(MARKET_EXPOSURE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def save_market_exposure(exposure):
    with open(MARKET_EXPOSURE_FILE, "w") as f:
        json.dump(exposure, f, indent=2)

# ==================================================
# API FETCHING
# ==================================================
def fetch_wallet_activity():
    url = "https://data-api.polymarket.com/activity"
    params = {
        "user": TARGET_WALLET,
        "limit": 20, # Reduced limit since we loop frequently and filter by time anyway
        "sortBy": "TIMESTAMP",
        "sortDirection": "DESC",
    }
    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"Error fetching activity: {e}")
        return []

# ==================================================
# COPY TRADE ENGINE
# ==================================================
def copy_trade(client, event, market_exposure):
    try:
        if event.get("type") != "TRADE" or event.get("side") != "BUY":
            return False

        token_id = event.get("asset")
        market_id = event.get("conditionId")
        if not token_id or not market_id:
            return False

        original_price = float(event.get("price", 0))
        target_usdc_size = float(event.get("usdcSize", 0))
        
        # Simple size example: Copying fixed $2 if target trade is substantial
        copy_amount = 2.0 if target_usdc_size >= 1000 else 0.0
        if copy_amount <= 0:
            return False

        current_exposure = market_exposure.get(market_id, 0)
        remaining_capacity = MAX_MARKET_EXPOSURE - current_exposure

        if remaining_capacity <= 0:
            print(f"Skipped. Exposure cap reached for market {market_id}.")
            return False

        copy_amount = min(copy_amount, remaining_capacity)

        if not (MIN_PRICE <= original_price <= MAX_PRICE):
            print(f"Skipped. Price {original_price} outside boundaries.")
            return False

        copy_price = min(round(original_price + 0.02, 4), 0.99)

        print(f"\n[EXECUTE] Copying trade for: {event.get('title', 'Unknown Market')}")
        
        order = client.create_market_order(
            order_args=MarketOrderArgs(
                token_id=token_id,
                side=BUY,
                amount=copy_amount,
                price=copy_price,
            ),
            options=PartialCreateOrderOptions(tick_size="0.01", neg_risk=False),
        )

        result = client.post_order(order, OrderType.FOK)
        print("ORDER SUCCESS:", result)

        # Update Exposure tracking
        market_exposure[market_id] = current_exposure + copy_amount
        save_market_exposure(market_exposure)
        return True

    except Exception as ex:
        print(f"COPY TRADE FAILED: {ex}")
        return False

# ==================================================
# EXECUTION
# ==================================================
def run():
    private_key, funder = load_config()
    client = create_client(private_key, funder)
    market_exposure = load_market_exposure()

    # Capture bot startup time in UTC
    bot_startup_time = datetime.now(timezone.utc)
    print(f"\nBot started at (UTC): {bot_startup_time}")
    print("Monitoring for NEW trades only. Historical trades will be strictly ignored.\n")

    while True:
        try:
            events = fetch_wallet_activity()
            
            # Polymarket returns DESC (newest first). 
            # Reverse it to process oldest-to-newest for chronologically sound execution.
            events.reverse()

            for event in events:
                event_time_str = event.get("timestamp")
                if not event_time_str:
                    continue

                # Parse the trade execution time
                try:
                    # Polymarket API usually returns format: "2026-06-11T01:00:00Z"
                    clean_time = event_time_str.replace("Z", "+00:00")
                    trade_time = datetime.fromisoformat(clean_time)
                except Exception:
                    # Fallback if raw epoch millisecond timestamp is supplied
                    trade_time = datetime.fromtimestamp(float(event_time_str) / 1000.0, tz=timezone.utc)

                # THE TIMESTAMP FILTER: Skip if trade happened before bot run
                if trade_time <= bot_startup_time:
                    continue

                # If it passed the timestamp filter, it's a completely live trade!
                copy_trade(client, event, market_exposure)

        except Exception as ex:
            print(f"Loop Error: {ex}")

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    run()