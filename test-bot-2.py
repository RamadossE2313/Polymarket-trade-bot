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
# CENTRAL BOT SETTINGS CONFIGURATION
# ==================================================
BOT_SETTINGS = {
    "HOST": "https://clob.polymarket.com",
    "CHAIN_ID": 137,
    "TARGET_WALLET": "0xfe787d2da716d60e8acff57fb87eb13cd4d10319",
    "POLL_INTERVAL": 5,
    "MIN_PRICE": 0.05,
    "MAX_PRICE": 0.95,
    
    # RISK CONTROLS
    "MAX_MARKET_EXPOSURE": 50.0,       # Overall global wallet risk cap across everything
    "MAX_OPEN_POSITIONS": 10,          # Absolute limit of concurrent active markets
    "PER_MARKET_ALLOCATION_CAP": 5.0,  # Max copy size allowed per prediction market/conditionId
    
    # STORAGE
    "MARKET_EXPOSURE_FILE": "market_exposure.json"
}


# ==================================================
# CONFIGURATION LOADER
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
# CRYPTO CLIENT FACTORY
# ==================================================
def create_client(private_key, funder):
    temp_client = ClobClient(
        BOT_SETTINGS["HOST"],
        chain_id=BOT_SETTINGS["CHAIN_ID"],
        key=private_key,
    )
    api_creds = temp_client.create_or_derive_api_key()
    print("Authenticated successfully")

    return ClobClient(
        BOT_SETTINGS["HOST"],
        chain_id=BOT_SETTINGS["CHAIN_ID"],
        key=private_key,
        creds=api_creds,
        signature_type=1,
        funder=funder,
    )


# ==================================================
# STATE MANAGEMENT ENGINE
# ==================================================
def load_market_exposure():
    filename = BOT_SETTINGS["MARKET_EXPOSURE_FILE"]
    if not os.path.exists(filename):
        return {}
    try:
        with open(filename, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_market_exposure(exposure):
    filename = BOT_SETTINGS["MARKET_EXPOSURE_FILE"]
    with open(filename, "w") as f:
        json.dump(exposure, f, indent=2)


# ==================================================
# ORDER SIZING RULESET
# ==================================================
def get_copy_size(target_usdc_size):
    if target_usdc_size >= 1000:
        return 2.0
    return 0.0


# ==================================================
# DATA EXCHANGE ENDPOINT POLL
# ==================================================
def fetch_wallet_activity():
    url = "https://data-api.polymarket.com/activity"
    params = {
        "user": BOT_SETTINGS["TARGET_WALLET"],
        "limit": 20,
        "offset": 0,
        "sortBy": "TIMESTAMP",
        "sortDirection": "DESC",
    }
    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            return data
    except Exception as e:
        print(f"Error fetching activity: {e}")
        
    return []


# ==================================================
# COPY ENGINE WITH MULTI-LAYER RISK CHECKERS
# ==================================================
def copy_trade(client, event, market_exposure):
    try:
        if event.get("type") != "TRADE" or event.get("side") != "BUY":
            return False

        token_id = event.get("asset")
        market_id = event.get("conditionId")
        market_title = event.get("title", "Unknown Market")

        if not token_id or not market_id:
            return False

        original_price = float(event.get("price", 0))
        target_usdc_size = float(event.get("usdcSize", 0))

        copy_amount = get_copy_size(target_usdc_size)
        if copy_amount <= 0:
            print(f"Skipped. Target position ${target_usdc_size:.2f} below execution threshold.")
            return True

        if original_price < BOT_SETTINGS["MIN_PRICE"] or original_price > BOT_SETTINGS["MAX_PRICE"]:
            print(f"Skipped. Price too volatile ({original_price})")
            return True

        # --- DYNAMIC GLOBAL STATE CALCULATIONS ---
        total_portfolio_exposure = 0.0
        unique_open_markets = 0

        for m_id, data in market_exposure.items():
            # Safety check: handle old legacy primitive tracking values gracefully
            if isinstance(data, dict):
                exposure = float(data.get("current_exposure", 0.0))
            else:
                exposure = float(data)
                
            if exposure > 0:
                total_portfolio_exposure += exposure
                unique_open_markets += 1

        # Fetch tracking parameters safely for this specific incoming event market
        this_market_data = market_exposure.get(market_id, {"title": market_title, "current_exposure": 0.0})
        
        # Explicit type guard configuration fix: checks for legacy scalar records
        if not isinstance(this_market_data, dict):
            this_market_data = {"title": market_title, "current_exposure": float(this_market_data)}
            
        this_market_exposure = float(this_market_data.get("current_exposure", 0.0))

        # -------------------------------------------------------------
        # LAYER 1: CONCURRENCY MAXIMUM RULE (e.g., MAX 10 OPEN MARKETS)
        # -------------------------------------------------------------
        if this_market_exposure == 0.0 and unique_open_markets >= BOT_SETTINGS["MAX_OPEN_POSITIONS"]:
            print(f"Skipped. Maximum active concurrent markets reached ({BOT_SETTINGS['MAX_OPEN_POSITIONS']}).")
            return True

        # -------------------------------------------------------------
        # LAYER 2: SYSTEM PORTFOLIO EXPOSURE CAPACITY CEILING (e.g., MAX $50)
        # -------------------------------------------------------------
        global_remaining_capacity = BOT_SETTINGS["MAX_MARKET_EXPOSURE"] - total_portfolio_exposure
        if global_remaining_capacity <= 0:
            print(f"Skipped. Master global portfolio exposure ceiling hit (${BOT_SETTINGS['MAX_MARKET_EXPOSURE']}).")
            return True

        # -------------------------------------------------------------
        # LAYER 3: PER-MARKET RISK ALLOCATION CAP (e.g., MAX $5 PER MARKET)
        # -------------------------------------------------------------
        market_remaining_capacity = BOT_SETTINGS["PER_MARKET_ALLOCATION_CAP"] - this_market_exposure
        if market_remaining_capacity <= 0:
            print(f"Skipped. Individual market limit reached (${BOT_SETTINGS['PER_MARKET_ALLOCATION_CAP']}) for: {market_title}")
            return True

        # Calculate tightest allowed bounds configuration rule
        allowed_size = min(copy_amount, market_remaining_capacity, global_remaining_capacity)

        if allowed_size <= 0:
            print("Skipped. Capital allocation boundary restriction prevented order placement.")
            return True

        copy_price = min(round(original_price + 0.02, 4), 0.99)

        print()
        print("================================================")
        print("EXECUTING COPY TRADE")
        print("================================================")
        print("Market                 :", market_title)
        print("Condition ID           :", market_id)
        print("Outcome                :", event.get("outcome"))
        print("Target Wallet Size     :", target_usdc_size)
        print("Proposed Buy Amount    :", copy_amount)
        print("Final Risk-Adjusted Buy:", allowed_size)
        print(f"Global Portfolio Space : ${total_portfolio_exposure:.2f} / ${BOT_SETTINGS['MAX_MARKET_EXPOSURE']:.2f}")
        print(f"Active Markets Open    : {unique_open_markets} / {BOT_SETTINGS['MAX_OPEN_POSITIONS']}")
        print(f"Current Market Space   : ${this_market_exposure:.2f} / ${BOT_SETTINGS['PER_MARKET_ALLOCATION_CAP']:.2f}")
        print("================================================")

        # LIVE SUBMISSION ENGINE
        # order = client.create_market_order(
        #     order_args=MarketOrderArgs(
        #         token_id=token_id,
        #         side=BUY,
        #         amount=allowed_size,
        #         price=copy_price,
        #     ),
        #     options=PartialCreateOrderOptions(tick_size="0.01", neg_risk=False),
        # )

        # result = client.post_order(order, OrderType.FOK)
        # print("ORDER SUCCESS:", result)

        # WRITE BACK DOCK FILE TO JSON
        market_exposure[market_id] = {
            "title": market_title,
            "current_exposure": this_market_exposure + allowed_size
        }
        save_market_exposure(market_exposure)
        return True

    except Exception as ex:
        print(f"\nCOPY TRADE FAILED: {ex}")
        return False


# ==================================================
# MAIN RETRIEVAL SCHEDULER ENGINE
# ==================================================
def run():
    private_key, funder = load_config()
    client = create_client(private_key, funder)
    market_exposure = load_market_exposure()

    bot_startup_time = time.time()

    print()
    print("====================================")
    print("POLYMARKET RISK-MANAGED COPY BOT STARTED")
    print("====================================")
    print("Tracking Target Wallet :", BOT_SETTINGS["TARGET_WALLET"])
    print("Max Total Exposure Cap :", f"${BOT_SETTINGS['MAX_MARKET_EXPOSURE']}")
    print("Max Open Markets Limit :", BOT_SETTINGS["MAX_OPEN_POSITIONS"])
    print("Per-Market Cap Limit   :", f"${BOT_SETTINGS['PER_MARKET_ALLOCATION_CAP']}")
    print("====================================\n")

    session_processed_hashes = set()

    while True:
        try:
            events = fetch_wallet_activity()
            events.reverse()

            for event in events:
                tx_hash = event.get("transactionHash")
                event_timestamp = event.get("timestamp")

                if not tx_hash or not event_timestamp:
                    continue

                try:
                    event_timestamp = float(event_timestamp)
                except ValueError:
                    continue

                # Timestamp baseline loop verification
                if event_timestamp <= bot_startup_time:
                    continue

                if tx_hash in session_processed_hashes:
                    continue

                readable_bot_time = datetime.datetime.fromtimestamp(bot_startup_time).strftime('%Y-%m-%d %H:%M:%S')
                readable_event_time = datetime.datetime.fromtimestamp(event_timestamp).strftime('%Y-%m-%d %H:%M:%S')

                print(f"\n[Incoming Event Detected]")
                print(f"-> Session Started At : {readable_bot_time}")
                print(f"-> Trade Timestamp    : {readable_event_time}")
                print(f"-> Tx Hash            : {tx_hash}")

                copy_trade(client, event, market_exposure)
                session_processed_hashes.add(tx_hash)

        except Exception as ex:
            print(f"\nMONITOR RUN ERROR: {ex}")

        time.sleep(BOT_SETTINGS["POLL_INTERVAL"])


if __name__ == "__main__":
    run()