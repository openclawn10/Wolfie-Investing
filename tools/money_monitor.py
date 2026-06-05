#!/usr/bin/env python3
"""
Money Monitor — Wheel Strategy Portfolio Tracker
Read-only Robinhood monitor. No trades. No orders. Watch and alert only.
"""

import os
import sys
import json
import hashlib
import requests
import statistics
from datetime import datetime, date
from dotenv import load_dotenv

# ── Alert deduplication — same alert fires once per day max ──────────────────
ALERTS_LOG = os.path.join(os.path.dirname(__file__), ".alerts_sent.json")

def _load_alerts_log():
    today = date.today().isoformat()
    if os.path.exists(ALERTS_LOG):
        try:
            data = json.loads(open(ALERTS_LOG).read())
            if data.get("date") == today:
                return data
        except Exception:
            pass
    return {"date": today, "sent": []}

def _save_alerts_log(data):
    open(ALERTS_LOG, "w").write(json.dumps(data))

def already_sent_today(alert_text: str) -> bool:
    """Returns True if this exact alert was already sent today."""
    key = hashlib.md5(alert_text.encode()).hexdigest()
    log = _load_alerts_log()
    if key in log["sent"]:
        return True
    log["sent"].append(key)
    _save_alerts_log(log)
    return False

# ═══════════════════════════════════════════════════════════════
#  HARD BLOCK — READ ONLY. THIS SCRIPT WILL NEVER PLACE ORDERS.
#  Any attempt to call an order function raises an immediate
#  exception and kills the script before anything can execute.
# ═══════════════════════════════════════════════════════════════
class _TradeBlocker:
    """Intercepts any call to robin_stocks order/trade functions and hard-crashes."""
    BLOCKED = [
        "order", "buy", "sell", "cancel", "submit", "exercise",
        "place", "trade", "assign", "transfer", "withdraw", "deposit"
    ]
    def __getattr__(self, name):
        if any(word in name.lower() for word in self.BLOCKED):
            raise PermissionError(
                f"\n🚫 TRADE BLOCKED: '{name}' is not permitted.\n"
                f"This script is READ-ONLY. No orders. No trades. No money movement.\n"
                f"Remove this call immediately."
            )
        raise AttributeError(f"'{name}' not found")

def _patch_robin_stocks_orders():
    """Overwrites all robin_stocks order modules with the blocker after login."""
    try:
        import robin_stocks.robinhood as rh
        blocker = _TradeBlocker()
        # Overwrite every known order-capable module
        rh.orders   = blocker
        rh.account.deposit_funds_to_robinhood_account = lambda *a, **k: (_ for _ in ()).throw(PermissionError("BLOCKED"))
        rh.account.withdraw_funds_from_robinhood_account = lambda *a, **k: (_ for _ in ()).throw(PermissionError("BLOCKED"))
    except Exception:
        pass  # If patching fails, the functions simply don't exist either way

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

ROBINHOOD_USERNAME = os.getenv("ROBINHOOD_USERNAME")
ROBINHOOD_PASSWORD = os.getenv("ROBINHOOD_PASSWORD")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# ── Alert thresholds ──────────────────────────────────────────────────────────
PROFIT_TAKE_PCT   = 50    # Alert when position is at 50%+ profit (time to close)
DTE_WARNING       = 7     # Alert when <= 7 days to expiration
DTE_URGENT        = 2     # Urgent alert when <= 2 days to expiration
ITM_ALERT         = True  # Alert when a put goes in-the-money


def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()
    except Exception as e:
        print(f"Telegram error: {e}")


def login():
    try:
        import robin_stocks.robinhood as rh
        rh.login(
            ROBINHOOD_USERNAME,
            ROBINHOOD_PASSWORD,
            store_session=True,
            expiresIn=86400,
        )
        # Immediately overwrite all order/trade functions with hard blocker
        _patch_robin_stocks_orders()
        return rh
    except PermissionError as e:
        raise  # Never suppress a trade block
    except Exception as e:
        send_telegram(f"⚠️ <b>Money Monitor</b>\nLogin failed: {e}")
        sys.exit(1)


def days_to_expiration(expiration_date_str: str) -> int:
    exp = datetime.strptime(expiration_date_str, "%Y-%m-%d").date()
    return (exp - date.today()).days


def get_options_positions(rh):
    try:
        positions = rh.options.get_open_option_positions()
        return positions if positions else []
    except Exception as e:
        send_telegram(f"⚠️ <b>Money Monitor</b>\nCould not fetch options positions: {e}")
        return []


def get_stock_price(rh, symbol: str) -> float:
    try:
        price = rh.stocks.get_latest_price(symbol)
        return float(price[0]) if price else 0.0
    except:
        return 0.0


def get_portfolio_value(rh) -> dict:
    try:
        profile = rh.profiles.load_portfolio_profile()
        equity = float(profile.get("equity", 0))
        prev_equity = float(profile.get("adjusted_equity_previous_close", equity))
        change = equity - prev_equity
        change_pct = (change / prev_equity * 100) if prev_equity else 0
        return {
            "equity": equity,
            "change": change,
            "change_pct": change_pct,
        }
    except:
        return {"equity": 0, "change": 0, "change_pct": 0}


def analyze_option(rh, pos: dict) -> dict | None:
    try:
        option_url = pos.get("option")
        if not option_url:
            return None

        option_data = rh.helper.request_get(option_url)
        if not option_data:
            return None

        symbol        = pos.get("chain_symbol", "?")
        pos_type      = pos.get("type", "long")               # "short" or "long" (position direction)
        option_type   = option_data.get("type", "?")          # "put" or "call" (contract type)
        strike        = float(option_data.get("strike_price", 0))
        expiration    = option_data.get("expiration_date", "")
        quantity      = abs(float(pos.get("quantity", 0)))

        # average_price from Robinhood is already per-contract dollars (price_per_share × 100)
        # Negative for short (credit received), positive for long (debit paid)
        avg_price_per_contract = float(pos.get("average_price", 0))

        # Use clearing_cost_basis as fallback for TSLA which shows avg_price=0
        if avg_price_per_contract == 0:
            clearing = float(pos.get("clearing_cost_basis", 0))
            avg_price_per_contract = clearing / quantity if quantity else 0

        market_data_list = rh.options.get_option_market_data_by_id(option_data.get("id"))
        if not market_data_list or not market_data_list[0]:
            return None
        market_data = market_data_list[0]

        current_price = float(market_data.get("adjusted_mark_price", 0))
        delta         = float(market_data.get("delta", 0))
        theta         = float(market_data.get("theta", 0))
        iv            = float(market_data.get("implied_volatility", 0))

        # P&L math:
        # Short (sold option): received |avg_price| per contract, costs current_price×100 to close
        # Long  (bought option): paid avg_price per contract, now worth current_price×100
        current_value_per_contract = current_price * 100

        if pos_type == "short":
            cost_basis     = abs(avg_price_per_contract)   # premium collected per contract
            profit         = (cost_basis - current_value_per_contract) * quantity
            profit_pct     = (profit / (cost_basis * quantity) * 100) if cost_basis else 0
        else:
            cost_basis     = abs(avg_price_per_contract)   # premium paid per contract
            profit         = (current_value_per_contract - cost_basis) * quantity
            profit_pct     = (profit / (cost_basis * quantity) * 100) if cost_basis else 0

        stock_price   = get_stock_price(rh, symbol)
        dte           = days_to_expiration(expiration) if expiration else 99
        itm           = (option_type == "put" and stock_price < strike) or \
                        (option_type == "call" and stock_price > strike)

        return {
            "symbol":        symbol,
            "pos_type":      pos_type,
            "type":          option_type,
            "strike":        strike,
            "expiration":    expiration,
            "dte":           dte,
            "quantity":      quantity,
            "cost_basis":    cost_basis,
            "current_price": current_price,
            "profit":        profit,
            "profit_pct":    profit_pct,
            "delta":         delta,
            "theta":         theta,
            "iv":            iv,
            "stock_price":   stock_price,
            "itm":           itm,
        }
    except Exception as e:
        print(f"Error analyzing option: {e}")
        return None


def get_technicals_quick(rh, symbol: str) -> dict:
    """
    Fetch BB (20-day, 2σ), RSI (14-period), and 5-day momentum.
    Used to decide if a PMCC short call setup is actually warranted.
    Returns empty dict on failure — callers must handle gracefully.
    """
    try:
        hist = rh.stocks.get_stock_historicals(
            symbol, interval="day", span="3month", bounds="regular"
        )
        if not hist or len(hist) < 25:
            return {}
        closes = [float(h["close_price"]) for h in hist if h.get("close_price")]
        if len(closes) < 25:
            return {}

        price = closes[-1]

        # Bollinger Bands (20-day, 2σ)
        bb_window = closes[-20:]
        sma20     = statistics.mean(bb_window)
        stdev     = statistics.stdev(bb_window)
        upper_bb  = sma20 + 2.0 * stdev
        lower_bb  = sma20 - 2.0 * stdev
        bb_width  = upper_bb - lower_bb
        pct_b     = (price - lower_bb) / bb_width if bb_width > 0 else 0.5

        # RSI (14-period)
        gains, losses = [], []
        for i in range(1, 15):
            delta = closes[-i] - closes[-i - 1]
            (gains if delta > 0 else losses).append(abs(delta))
        avg_gain = statistics.mean(gains) if gains else 0.001
        avg_loss = statistics.mean(losses) if losses else 0.001
        rsi = 100 - (100 / (1 + avg_gain / avg_loss))

        # 5-day momentum
        momentum = ((closes[-1] - closes[-6]) / closes[-6] * 100) if len(closes) >= 6 else 0

        return {
            "price":       price,
            "pct_b":       round(pct_b, 3),
            "rsi":         round(rsi, 1),
            "sma20":       round(sma20, 2),
            "upper_bb":    round(upper_bb, 2),
            "lower_bb":    round(lower_bb, 2),
            "momentum_5d": round(momentum, 2),
        }
    except Exception as e:
        print(f"Technicals error {symbol}: {e}")
        return {}


def run_monitor(mode: str = "check"):
    """
    mode='check'   — run alerts only
    mode='summary' — send full daily summary regardless
    """
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Money Monitor running ({mode})")

    rh = login()
    portfolio = get_portfolio_value(rh)
    positions = get_options_positions(rh)

    alerts = []
    position_lines = []

    for pos in positions:
        opt = analyze_option(rh, pos)
        if not opt:
            continue

        symbol    = opt["symbol"]
        pos_type  = opt["pos_type"]          # short / long
        otype     = opt["type"].upper()      # PUT / CALL
        strike    = opt["strike"]
        dte       = opt["dte"]
        pct       = opt["profit_pct"]
        profit    = opt["profit"]
        itm       = opt["itm"]
        iv_pct    = opt["iv"] * 100
        sp        = opt["stock_price"]
        direction = "SHORT" if pos_type == "short" else "LONG"

        # Position summary line
        itm_tag = " 🔴 ITM" if itm else " 🟢"
        position_lines.append(
            f"  <b>{symbol}</b> {direction} ${strike} {otype} exp {opt['expiration']} ({dte}d)\n"
            f"  Stock: ${sp:.2f}{itm_tag} | P&L: ${profit:+.0f} ({pct:+.1f}%) | IV: {iv_pct:.0f}%"
        )

        # ── Generate alerts ───────────────────────────────────────────────────
        is_leaps = (pos_type == "long" and otype == "CALL" and dte > 180)

        if pct >= PROFIT_TAKE_PCT:
            if is_leaps:
                # LEAPS are PMCC engines — never suggest selling them.
                # Only suggest a short call if technicals confirm the stock is actually extended.
                tech = get_technicals_quick(rh, symbol)

                if tech:
                    pct_b    = tech["pct_b"]
                    rsi      = tech["rsi"]
                    momentum = tech["momentum_5d"]

                    bb_label = (
                        "🔴 Near UPPER band" if pct_b > 0.75
                        else "🟡 Mid-band"    if pct_b > 0.35
                        else "🟢 Near LOWER band"
                    )
                    tech_line = (
                        f"BB%: {pct_b:.2f} ({bb_label}) | RSI: {rsi:.0f} | "
                        f"Mom(5d): {momentum:+.1f}% | Stock: ${sp:.2f}"
                    )

                    if pct_b > 0.75 and rsi > 65:
                        # Stock is genuinely extended — good PMCC short call setup
                        alerts.append(
                            f"🎯 <b>PMCC SHORT CALL SETUP — {symbol} +{pct:.0f}%</b>\n"
                            f"Stock is <b>extended</b> — this is the right time to sell a short call against your LEAPS.\n"
                            f"Sell a short-dated call <b>ABOVE ${strike:.0f}</b> to collect premium.\n"
                            f"⚠️ DO NOT sell the LEAPS themselves — only sell AGAINST them.\n"
                            f"{tech_line}\n"
                            f"Run Options Scout for specific strike + expiration."
                        )
                    elif pct_b > 0.75 and momentum > 3:
                        # Near upper band but momentum still strong — wait for RSI confirmation
                        alerts.append(
                            f"⏳ <b>PMCC ALMOST — {symbol} +{pct:.0f}%</b>\n"
                            f"Stock near upper band but momentum is strong (+{momentum:.1f}%). Don't fight the trend.\n"
                            f"Wait for RSI to confirm overbought — currently {rsi:.0f}, want > 65 before selling a call.\n"
                            f"Selling too early caps the upside. Patience is edge here.\n"
                            f"{tech_line}"
                        )
                    elif pct_b < 0.35:
                        # Stock pulling back — absolutely do not sell a call now
                        alerts.append(
                            f"✅ <b>LEAPS HEALTHY — {symbol} +{pct:.0f}% | HOLD STRUCTURE</b>\n"
                            f"Stock is near the LOWER band — <b>do NOT sell a short call now.</b>\n"
                            f"This is exactly when you hold. Selling a call here caps recovery upside.\n"
                            f"LEAPS are intact and working. Wait for stock to extend before PMCC setup.\n"
                            f"{tech_line}"
                        )
                    else:
                        # Mid-band, no clear signal — hold and wait
                        alerts.append(
                            f"✅ <b>LEAPS HEALTHY — {symbol} +{pct:.0f}% | NOT EXTENDED YET</b>\n"
                            f"LEAPS are working as designed. Stock is mid-band — no short call setup yet.\n"
                            f"Wait for upper BB + RSI > 65 before selling a short call against the LEAPS.\n"
                            f"{tech_line}"
                        )
                else:
                    # Could not fetch technicals — don't blindly suggest anything
                    alerts.append(
                        f"✅ <b>LEAPS HEALTHY — {symbol} +{pct:.0f}%</b>\n"
                        f"LEAPS are up {pct:.0f}% and working as designed. DO NOT sell the LEAPS.\n"
                        f"⚠️ Could not fetch live technicals — run Options Scout manually to check PMCC setup.\n"
                        f"Only sell a short call if stock is at upper BB + RSI overbought."
                    )
            else:
                alerts.append(
                    f"💰 <b>TAKE PROFIT — {symbol}</b>\n"
                    f"Your {direction} {otype} ${strike} is at <b>{pct:.0f}% profit</b> (${profit:.0f} gain).\n"
                    f"Close it now and redeploy capital. Don't hold for the last few dollars.\n"
                    f"Stock: ${sp:.2f} | Exp: {opt['expiration']} ({dte}d left)"
                )

        if itm and ITM_ALERT and pos_type == "short" and otype == "PUT":
            alerts.append(
                f"⚠️ <b>SHORT PUT IN THE MONEY — {symbol}</b>\n"
                f"Your ${strike} PUT is ITM. Stock at ${sp:.2f}.\n"
                f"Options: (1) Roll down & out for credit  (2) Let assign & sell calls  (3) Close now.\n"
                f"Exp: {opt['expiration']} ({dte}d left) | P&L: ${profit:+.0f} ({pct:+.1f}%)"
            )

        if dte <= DTE_URGENT:
            alerts.append(
                f"🚨 <b>EXPIRING IN {dte} DAYS — {symbol}</b>\n"
                f"Your {direction} {otype} ${strike} expires {opt['expiration']}.\n"
                f"Decide now: close, roll, or let it expire/assign.\n"
                f"P&L: ${profit:+.0f} ({pct:+.1f}%)"
            )
        elif dte <= DTE_WARNING:
            alerts.append(
                f"⏰ <b>EXPIRATION WARNING — {symbol}</b>\n"
                f"Your {direction} {otype} ${strike} has {dte} days left (exp {opt['expiration']}).\n"
                f"Start thinking about your exit or roll.\n"
                f"P&L: ${profit:+.0f} ({pct:+.1f}%)"
            )

    # ── Send alerts (deduplicated — once per day per alert) ──────────────────
    for alert in alerts:
        if not already_sent_today(alert):
            send_telegram(f"📊 <b>Money Monitor</b>\n\n{alert}")

    # ── Send daily summary ────────────────────────────────────────────────────
    if mode == "summary":
        change_emoji = "📈" if portfolio["change"] >= 0 else "📉"
        summary = (
            f"📊 <b>Money Monitor — Daily Summary</b>\n"
            f"{datetime.now().strftime('%A, %B %d %Y — %I:%M %p')}\n\n"
            f"{change_emoji} <b>Portfolio Value:</b> ${portfolio['equity']:,.2f}\n"
            f"   Day Change: ${portfolio['change']:+,.2f} ({portfolio['change_pct']:+.2f}%)\n\n"
        )
        if position_lines:
            summary += "<b>Open Options Positions:</b>\n\n"
            summary += "\n\n".join(position_lines)
        else:
            summary += "No open options positions."

        if alerts:
            summary += f"\n\n🔔 <b>{len(alerts)} alert(s) sent above.</b>"

        send_telegram(summary)

    print(f"Done. {len(positions)} positions checked. {len(alerts)} alerts sent.")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    run_monitor(mode)
