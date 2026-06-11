import json
import os
import time
import requests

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

MAX_MARKET_EXPOSURE = 20.0

PROCESSED_FILE = "processed_trades.json"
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

def load_processed_hashes():

    if not os.path.exists(PROCESSED_FILE):
        return set()

    try:
        with open(PROCESSED_FILE, "r") as f:
            return set(json.load(f))
    except:
        return set()


def save_processed_hashes(hashes):

    with open(PROCESSED_FILE, "w") as f:
        json.dump(list(hashes), f)


def load_market_exposure():

    if not os.path.exists(MARKET_EXPOSURE_FILE):
        return {}

    try:
        with open(MARKET_EXPOSURE_FILE, "r") as f:
            return json.load(f)
    except:
        return {}


def save_market_exposure(exposure):

    with open(MARKET_EXPOSURE_FILE, "w") as f:
        json.dump(exposure, f, indent=2)


# ==================================================
# POSITION SIZING
# ==================================================

def get_copy_size(target_usdc_size):

    if target_usdc_size < 100:
        return 0

    if target_usdc_size < 1000:
        return 2

    if target_usdc_size < 5000:
        return 5

    if target_usdc_size < 10000:
        return 10

    return 20


# ==================================================
# POLYMARKET ACTIVITY
# ==================================================

def fetch_wallet_activity():

    url = "https://data-api.polymarket.com/activity"

    params = {
        "user": TARGET_WALLET,
        "limit": 50,
        "offset": 0,
        "sortBy": "TIMESTAMP",
        "sortDirection": "DESC",
    }

    response = requests.get(
        url,
        params=params,
        timeout=15,
    )

    response.raise_for_status()

    data = response.json()

    if isinstance(data, list):
        return data

    return []


# ==================================================
# COPY TRADE
# ==================================================

def copy_trade(client, event, market_exposure):

    try:

        if event.get("type") != "TRADE":
            return

        if event.get("side") != "BUY":
            return

        token_id = event["asset"]

        original_price = float(event["price"])

        market_id = event["conditionId"]

        target_usdc_size = float(
            event.get("usdcSize", 0)
        )

        copy_amount = get_copy_size(
            target_usdc_size
        )

        if copy_amount == 0:
            print(
                f"Skipped. Target position ${target_usdc_size:.2f} below threshold."
            )
            return

        current_exposure = market_exposure.get(
            market_id,
            0
        )

        remaining_capacity = (
            MAX_MARKET_EXPOSURE - current_exposure
        )

        if remaining_capacity <= 0:
            print(
                f"Skipped. Market exposure cap reached (${MAX_MARKET_EXPOSURE})."
            )
            return

        copy_amount = min(
            copy_amount,
            remaining_capacity
        )

        if original_price < MIN_PRICE:
            print(
                f"Skipped. Price too low ({original_price})"
            )
            return

        if original_price > MAX_PRICE:
            print(
                f"Skipped. Price too high ({original_price})"
            )
            return

        copy_price = min(
            round(original_price + 0.02, 4),
            0.99
        )

        print()
        print("================================================")
        print("COPY TRADE DETECTED")
        print("================================================")
        print("Market         :", event.get("title"))
        print("Outcome        :", event.get("outcome"))
        print("Token          :", token_id)
        print("Target Size    :", target_usdc_size)
        print("Original Price :", original_price)
        print("Buy Amount     :", copy_amount)
        print("Exposure       :", current_exposure)
        print("Remaining Cap  :", remaining_capacity)
        print("================================================")

        order = client.create_market_order(
            order_args=MarketOrderArgs(
                token_id=token_id,
                side=BUY,
                amount=copy_amount,
                price=copy_price,
            ),
            options=PartialCreateOrderOptions(
                tick_size="0.01",
                neg_risk=False,
            ),
        )

        result = client.post_order(
            order,
            OrderType.FOK,
        )

        print("ORDER SUCCESS")
        print(result)

        market_exposure[market_id] = (
            current_exposure + copy_amount
        )

        save_market_exposure(
            market_exposure
        )

        print(
            f"Updated market exposure: ${market_exposure[market_id]}"
        )

    except Exception as ex:

        print()
        print("COPY TRADE FAILED")
        print(ex)


# ==================================================
# MAIN LOOP
# ==================================================

def run():

    private_key, funder = load_config()

    client = create_client(
        private_key,
        funder,
    )

    processed_hashes = load_processed_hashes()
    market_exposure = load_market_exposure()

    print()
    print("====================================")
    print("POLYMARKET COPY BOT STARTED")
    print("====================================")
    print("Tracking:", TARGET_WALLET)
    print("Max Market Exposure:", MAX_MARKET_EXPOSURE)
    print()

    while True:

        try:

            events = fetch_wallet_activity()

            events.reverse()

            for event in events:

                tx_hash = event.get(
                    "transactionHash"
                )

                if not tx_hash:
                    continue

                if tx_hash in processed_hashes:
                    continue

                processed_hashes.add(
                    tx_hash
                )

                save_processed_hashes(
                    processed_hashes
                )

                copy_trade(
                    client,
                    event,
                    market_exposure,
                )

        except Exception as ex:

            print()
            print("MONITOR ERROR")
            print(ex)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run()