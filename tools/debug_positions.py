#!/usr/bin/env python3
"""Debug script — prints raw Robinhood field values so we can fix P&L math."""

import os, json
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

import robin_stocks.robinhood as rh

rh.login(
    os.getenv("ROBINHOOD_USERNAME"),
    os.getenv("ROBINHOOD_PASSWORD"),
    store_session=True,
    expiresIn=86400,
)

positions = rh.options.get_open_option_positions()
print(f"\nFound {len(positions)} open option positions\n")

for i, pos in enumerate(positions):
    symbol = pos.get("chain_symbol", "?")
    print(f"── Position {i+1}: {symbol} ──────────────────────────")

    # Raw position fields
    print("RAW POSITION FIELDS:")
    for k, v in pos.items():
        print(f"  {k}: {v}")

    # Fetch option details
    option_url = pos.get("option")
    if option_url:
        opt = rh.helper.request_get(option_url)
        print("\nOPTION DETAILS:")
        for k in ["type", "strike_price", "expiration_date", "id"]:
            print(f"  {k}: {opt.get(k)}")

        # Fetch market data
        market_data_list = rh.options.get_option_market_data_by_id(opt.get("id"))
        if market_data_list and market_data_list[0]:
            md = market_data_list[0]
            print("\nMARKET DATA:")
            for k in ["adjusted_mark_price", "mark_price", "last_trade_price",
                      "delta", "theta", "implied_volatility", "chance_of_profit_short"]:
                print(f"  {k}: {md.get(k)}")

    print()
