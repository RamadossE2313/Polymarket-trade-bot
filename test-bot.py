import json
import os
import time
import requests
from dotenv import load_dotenv
import datetime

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

# Wallet to copy
TARGET_WALLET = "0xfe787d2da716d60e8acff57fb87eb13cd4d10319"

# Polling interval (seconds)
POLL_INTERVAL = 5

# Only buy within this price range
MIN_PRICE = 0.05
MAX_PRICE = 0.95

# Maximum amount you want to invest per market
MAX_MARKET_EXPOSURE = 5

# Storage files (Dropped processed_trades.json, keeping only exposure)
MARKET_EXPOSURE_FILE = "market_exposure.json"


# ==================================================
# ENV
# ==================================================
def load_config():
    load_dotenv()

    private_key = os.getenv("POLYMARKET_PRIVATE_KEY")
    funder = os.getenv("POLYMARKET_FUNDER")

    if not private_key:
        raise Exception("POLYMARKET_PRIVATE_KEY missing")

    if not funder:
        raise Exception("POLYMARKET_FUNDER missing")

    return private_key, funder


# ==================================================
# CLIENT
# ==================================================
def create_client(private_key, funder):
    temp_client = ClobClient(
        HOST,
        chain_id=CHAIN_ID,
        key=private_key,
    )

    api_creds = temp_client.create_or_derive_api_key()
    print("Authenticated successfully")

    client = ClobClient(
        HOST,
        chain_id=CHAIN_ID,
        key=private_key,
        creds=api_creds,
        signature_type=1,
        funder=funder,
    )

    return client


# ==================================================
# STORAGE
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
# POSITION SIZING
# ==================================================
def get_copy_size(target_usdc_size):
    if target_usdc_size >= 1000:
        return 2.0
    return 0.0


# ==================================================
# POLYMARKET ACTIVITY
# ==================================================
def fetch_wallet_activity():
    url = "https://data-api.polymarket.com/activity"

    params = {
        "user": TARGET_WALLET,
        "limit": 20,
        "offset": 0,
        "sortBy": "TIMESTAMP",
        "sortDirection": "DESC",
    }

    try:
        response = requests.get(
            url,
            params=params,
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()

        if isinstance(data, list):
            return data
    except Exception as e:
        print(f"Error fetching activity: {e}")
        
    return []


# ==================================================
# COPY TRADE
# ==================================================
def copy_trade(client, event, market_exposure):
    try:
        # Only copy BUY trades
        if event.get("type") != "TRADE":
            return False

        if event.get("side") != "BUY":
            return False

        token_id = event.get("asset")
        market_id = event.get("conditionId")

        if not token_id or not market_id:
            return False

        original_price = float(event.get("price", 0))
        target_usdc_size = float(event.get("usdcSize", 0))

        copy_amount = get_copy_size(target_usdc_size)

        if copy_amount <= 0:
            print(f"Skipped. Target position ${target_usdc_size:.2f} below threshold.")
            return True

        current_exposure = market_exposure.get(market_id, 0)
        remaining_capacity = MAX_MARKET_EXPOSURE - current_exposure

        if remaining_capacity <= 0:
            print(f"Skipped. Market exposure cap reached (${MAX_MARKET_EXPOSURE}).")
            return True

        copy_amount = min(copy_amount, remaining_capacity)

        if original_price < MIN_PRICE or original_price > MAX_PRICE:
            print(f"Skipped. Price too volatile ({original_price})")
            return True

        # Small premium to increase fill probability
        copy_price = min(round(original_price + 0.02, 4), 0.99)

        print()
        print("================================================")
        print("COPY TRADE DETECTED")
        print("================================================")
        print("Market           :", event.get("title"))
        print("Outcome          :", event.get("outcome"))
        print("Token            :", token_id)
        print("Target Size      :", target_usdc_size)
        print("Original Price   :", original_price)
        print("Copy Price       :", copy_price)
        print("Buy Amount       :", copy_amount)
        print("Current Exposure :", current_exposure)
        print("Remaining Cap    :", remaining_capacity)
        print("================================================")

        # order = client.create_market_order(
        #     order_args=MarketOrderArgs(
        #         token_id=token_id,
        #         side=BUY,
        #         amount=copy_amount,
        #         price=copy_price,
        #     ),
        #     options=PartialCreateOrderOptions(
        #         tick_size="0.01",
        #         neg_risk=False,
        #     ),
        # )

        # result = client.post_order(
        #     order,
        #     OrderType.FOK,
        # )

        # print("ORDER SUCCESS")
        # print(result)

        # # Update exposure
        # market_exposure[market_id] = current_exposure + copy_amount
        # save_market_exposure(market_exposure)

        # print(f"Updated market exposure: ${market_exposure[market_id]}")
        return True

    except Exception as ex:
        print()
        print("COPY TRADE FAILED")
        print(ex)
        return False


# ==================================================
# MAIN LOOP
# ==================================================
def run():
    private_key, funder = load_config()

    client = create_client(
        private_key,
        funder,
    )

    market_exposure = load_market_exposure()

    # Capture the exact unix timestamp when the bot turns on
    bot_startup_time = time.time()

    print()
    print("====================================")
    print("POLYMARKET COPY BOT STARTED")
    print("====================================")
    print("Tracking Wallet     :", TARGET_WALLET)
    print("Poll Interval       :", POLL_INTERVAL, "seconds")
    print("Max Market Exposure :", MAX_MARKET_EXPOSURE)
    print(f"Bot Startup Epoch   : {bot_startup_time}")
    print("Monitoring live for NEW transactions only...\n")

    # In-memory tracking to handle potential overlapping API calls within the session
    session_processed_hashes = set()

    while True:
        try:
            events = fetch_wallet_activity()

            # Process oldest -> newest
            events.reverse()

            for event in events:
                tx_hash = event.get("transactionHash")
                event_timestamp = event.get("timestamp")

                # --- Human-Readable Time Formatting ---
                # Convert both Unix epoch times into readable datetime objects
                readable_bot_time = datetime.datetime.fromtimestamp(bot_startup_time).strftime('%Y-%m-%d %H:%M:%S')
                readable_event_time = datetime.datetime.fromtimestamp(event_timestamp).strftime('%Y-%m-%d %H:%M:%S')

                print(f"\n[Checking Trade]")
                print(f"-> Bot Started At : {readable_bot_time}")
                print(f"-> Trade Happened : {readable_event_time}")

                if not tx_hash or not event_timestamp:
                    continue

                try:
                    event_timestamp = float(event_timestamp)
                except ValueError:
                    continue

                # 1. PURE TIMESTAMP FILTER:
                # If the transaction's timestamp is older than or equal to our boot up time, skip it.
                if event_timestamp <= bot_startup_time:
                    continue

                # 2. SESSION FILTER:
                # Avoid copy-trading a live event multiple times across multiple polling loops
                if tx_hash in session_processed_hashes:
                    continue

                print()
                print("------------------------------------")
                print("NEW TRANSACTION DETECTED")
                print(tx_hash)
                print("------------------------------------")

                # Try to execute the copy order
                success = copy_trade(
                    client,
                    event,
                    market_exposure,
                )

                # Keep track of it in memory during this active session run
                session_processed_hashes.add(tx_hash)

        except Exception as ex:
            print()
            print("MONITOR ERROR")
            print(ex)

        time.sleep(POLL_INTERVAL)


# ==================================================
# ENTRY POINT
# ==================================================
if __name__ == "__main__":
    run()