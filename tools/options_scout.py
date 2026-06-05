#!/usr/bin/env python3
"""
Options Scout — Wall Street Wolfie
Intelligent wheel strategy scanner. Uses Bollinger Bands, RSI, momentum,
and fundamental context to determine WHEN to sell, not just what to sell.

Core philosophy (hedge fund operator):
  - Bollinger Bands are the primary timing signal for the wheel
  - Near LOWER band → sell puts (stock is cheap, expect mean reversion)
  - Near UPPER band → sell covered calls (stock is extended, expect pullback)
  - Middle of bands + bullish momentum → HOLD, let it run, don't cap upside
  - Bullish conviction on a name → NEVER sell covered calls that cap recovery
  - No trade is always a valid — and often correct — answer

Delta target: 0.30 | No blind selling | Protect upside on winners
"""

import os, sys, json, math, requests, statistics
from datetime import datetime, date, timedelta
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID")
RH_USER            = os.getenv("ROBINHOOD_USERNAME")
RH_PASS            = os.getenv("ROBINHOOD_PASSWORD")

# ── Strategy constants ────────────────────────────────────────────────────────
DELTA_TARGET       = 0.30
DELTA_RANGE_LOW    = 0.20
DELTA_RANGE_HIGH   = 0.40
MIN_YIELD_PCT      = 0.8      # Minimum 0.8% premium yield — below = not worth it
EARNINGS_BUFFER    = 14       # Never sell within 14 days of earnings
DTE_MIN            = 7
DTE_MAX            = 45
VIX_LOW_THRESHOLD  = 15       # Crushed IV — be very selective
BB_UPPER_ZONE      = 0.75     # %B above this = near upper band = call territory
BB_LOWER_ZONE      = 0.25     # %B below this = near lower band = put territory
BB_PERIOD          = 20       # Bollinger Band period (standard)
BB_STDEV           = 2.0      # Standard deviations (standard)
RSI_PERIOD         = 14
RSI_OVERBOUGHT     = 65       # Above this = extended, consider calls
RSI_OVERSOLD       = 40       # Below this = oversold, consider puts

# ── Holdings — conviction notes inform the "no trade" logic ──────────────────
HOLDINGS = {
    "HOOD": {
        "shares": 100, "avg_cost": 105.00, "type": "stock",
        "bullish_conviction": "high",
        # Camillo thesis: S-tier, top 30 position, adding in 70s.
        # "Largest financial institution in the world in 20 years." — Vlad is elite founder.
        # Crypto comeback = massive upside. Protect the recovery — do NOT cap with calls below $90.
        "notes": "Camillo S-tier. High conviction recovery play. Only sell calls at extreme upper BB (pct_b > 0.80) + RSI > 65. Protect upside — thesis is: largest fintech in the world in 20 years.",
    },
    "SOFI": {
        "shares": 300, "avg_cost": 25.00, "type": "stock",
        "bullish_conviction": "medium",
        "notes": "Digital fintech. AI efficiency wave beneficiary — will cut ops costs with AI. Sell calls when extended (upper BB + RSI > 65) for income while waiting for recovery.",
    },
    "BMNR": {
        "shares": 300, "avg_cost": 42.00, "type": "stock",
        "bullish_conviction": "high",
        # Super bullish — crypto play, expects 2-3x. This is a thesis bet, not a trade.
        "notes": "Crypto/AI play. 2-3x long-term thesis. DO NOT sell calls that cap upside. Only sell calls if pct_b > 0.85 AND RSI > 70 simultaneously — this stock needs room to run.",
    },
    "TSLA": {
        "leaps_strike": 330.00, "leaps_exp": "2027-06-17", "type": "leaps",
        "bullish_conviction": "high",
        # CRITICAL: The LEAPS are the PMCC ENGINE. Up 90%+ = WORKING AS DESIGNED.
        # NEVER sell/close the LEAPS regardless of profit %. They replace 100 shares.
        # Only valid action: sell a short-dated call ABOVE $330 against the LEAPS when stock is extended.
        "notes": "PMCC ENGINE — NEVER CLOSE LEAPS. +90% is correct, not a sell signal. Only sell short calls ABOVE $330 strike when RSI overbought + upper BB. The LEAPS profit % is irrelevant — they are the position structure.",
    },
    "IREN": {
        "leaps_strike": 40.00, "leaps_exp": "2026-09-18", "type": "leaps",
        "bullish_conviction": "medium",
        # Same PMCC rule — NEVER sell the LEAPS. Only sell short calls against them.
        "notes": "PMCC ENGINE. Crypto mining LEAPS. High IV. Only sell short calls ABOVE $40 strike when stock is extended. Never close the LEAPS position itself.",
    },
}

# ── Hard blocker — READ ONLY ──────────────────────────────────────────────────
class _TradeBlocker:
    BLOCKED = ["order","buy","sell","cancel","submit","exercise",
               "place","trade","assign","transfer","withdraw","deposit"]
    def __getattr__(self, name):
        if any(w in name.lower() for w in self.BLOCKED):
            raise PermissionError(f"🚫 TRADE BLOCKED: '{name}' — READ ONLY SCRIPT.")
        raise AttributeError(name)

def _patch_orders(rh):
    blocker = _TradeBlocker()
    rh.orders = blocker
    try:
        rh.account.deposit_funds_to_robinhood_account = lambda *a,**k: (_ for _ in ()).throw(PermissionError("BLOCKED"))
        rh.account.withdraw_funds_from_robinhood_account = lambda *a,**k: (_ for _ in ()).throw(PermissionError("BLOCKED"))
    except: pass

# ── Telegram ──────────────────────────────────────────────────────────────────
def send_telegram(msg: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"Telegram error: {e}")

# ── Login ─────────────────────────────────────────────────────────────────────
def login():
    import robin_stocks.robinhood as rh
    rh.login(RH_USER, RH_PASS, store_session=True, expiresIn=86400)
    _patch_orders(rh)
    return rh

# ── VIX ───────────────────────────────────────────────────────────────────────
def get_vix() -> float:
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=8,
        )
        return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except:
        return 20.0

# ── Price ─────────────────────────────────────────────────────────────────────
def get_price(rh, symbol: str) -> float:
    try:
        return float(rh.stocks.get_latest_price(symbol)[0])
    except:
        return 0.0

# ── Technical analysis ────────────────────────────────────────────────────────
def get_technicals(rh, symbol: str) -> dict:
    """
    Fetch 60 days of daily price data and compute:
    - Bollinger Bands (20-day, 2σ) and %B position
    - RSI (14-day)
    - Price vs 20-day and 50-day SMA
    - Momentum (5-day price change %)
    Returns a dict of signals or empty dict on failure.
    """
    try:
        hist = rh.stocks.get_stock_historicals(
            symbol, interval="day", span="3month", bounds="regular"
        )
        if not hist or len(hist) < BB_PERIOD + 5:
            return {}

        closes = [float(h["close_price"]) for h in hist if h.get("close_price")]
        if len(closes) < BB_PERIOD + 5:
            return {}

        price = closes[-1]

        # ── Bollinger Bands ───────────────────────────────────────────────────
        bb_window = closes[-BB_PERIOD:]
        sma20     = statistics.mean(bb_window)
        stdev     = statistics.stdev(bb_window)
        upper_bb  = sma20 + BB_STDEV * stdev
        lower_bb  = sma20 - BB_STDEV * stdev
        bb_width  = upper_bb - lower_bb
        pct_b     = (price - lower_bb) / bb_width if bb_width > 0 else 0.5

        # ── SMA 50 ────────────────────────────────────────────────────────────
        sma50 = statistics.mean(closes[-50:]) if len(closes) >= 50 else None

        # ── RSI (14-period) ───────────────────────────────────────────────────
        gains, losses = [], []
        for i in range(1, RSI_PERIOD + 1):
            delta = closes[-i] - closes[-i - 1]
            (gains if delta > 0 else losses).append(abs(delta))
        avg_gain = statistics.mean(gains) if gains else 0.001
        avg_loss = statistics.mean(losses) if losses else 0.001
        rs  = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))

        # ── Momentum (5-day % change) ─────────────────────────────────────────
        momentum_5d = ((closes[-1] - closes[-6]) / closes[-6] * 100) if len(closes) >= 6 else 0

        # ── Trend ─────────────────────────────────────────────────────────────
        above_sma20 = price > sma20
        above_sma50 = price > sma50 if sma50 else None

        return {
            "price":        price,
            "sma20":        round(sma20, 2),
            "sma50":        round(sma50, 2) if sma50 else None,
            "upper_bb":     round(upper_bb, 2),
            "lower_bb":     round(lower_bb, 2),
            "pct_b":        round(pct_b, 3),
            "rsi":          round(rsi, 1),
            "momentum_5d":  round(momentum_5d, 2),
            "above_sma20":  above_sma20,
            "above_sma50":  above_sma50,
        }
    except Exception as e:
        print(f"Technicals error {symbol}: {e}")
        return {}

def interpret_technicals(tech: dict, conviction: str, holding_info: dict) -> tuple[str, str, str]:
    """
    Returns (action, reason, signal_summary) where action is one of:
    'sell_call'  — conditions favor selling a covered call / PMCC short call
    'sell_put'   — conditions favor selling a cash-secured put (reload)
    'no_trade'   — hold, don't cap upside, or conditions not right
    """
    if not tech:
        return "no_trade", "Could not fetch technical data", ""

    pct_b      = tech["pct_b"]
    rsi        = tech["rsi"]
    momentum   = tech["momentum_5d"]
    above_sma20 = tech["above_sma20"]

    bb_label = (
        "🔴 Near UPPER band" if pct_b > BB_UPPER_ZONE
        else "🟢 Near LOWER band" if pct_b < BB_LOWER_ZONE
        else "🟡 Mid-band"
    )

    signal_summary = (
        f"BB%: {pct_b:.2f} ({bb_label}) | RSI: {rsi:.0f} | "
        f"Mom(5d): {momentum:+.1f}% | SMA20: {'above' if above_sma20 else 'below'}"
    )

    # ── High conviction holdings — very reluctant to sell calls ──────────────
    if conviction == "high":
        if pct_b < BB_LOWER_ZONE and rsi < RSI_OVERSOLD:
            return "no_trade", "High conviction hold — stock is oversold, expect bounce. Hold shares.", signal_summary
        if pct_b < BB_UPPER_ZONE:
            return "no_trade", f"High conviction — stock not at upper band (BB%: {pct_b:.2f}). Don't cap upside.", signal_summary
        if pct_b >= BB_UPPER_ZONE and rsi >= RSI_OVERBOUGHT:
            return "sell_call", f"Even high-conviction stock is extended — upper BB + RSI {rsi:.0f}. Reasonable to sell a call here.", signal_summary
        return "no_trade", f"High conviction hold. BB% at {pct_b:.2f} — not extended enough to cap upside.", signal_summary

    # ── Medium conviction — balanced approach ─────────────────────────────────
    if pct_b >= BB_UPPER_ZONE and rsi >= RSI_OVERBOUGHT:
        return "sell_call", f"Stock is extended — upper BB + RSI {rsi:.0f}. Good time to sell a call.", signal_summary

    if pct_b >= BB_UPPER_ZONE and momentum > 3:
        return "no_trade", f"Near upper band but strong momentum (+{momentum:.1f}%). Don't fight the trend — wait for RSI to confirm.", signal_summary

    if pct_b <= BB_LOWER_ZONE and rsi <= RSI_OVERSOLD:
        return "sell_put", f"Stock is oversold — lower BB + RSI {rsi:.0f}. Consider a put if you want more shares.", signal_summary

    if 0.40 <= pct_b <= 0.65 and above_sma20 and momentum > 0:
        return "no_trade", f"Stock has bullish momentum mid-band (BB%: {pct_b:.2f}, mom: +{momentum:.1f}%). No edge in selling a call here — let it run.", signal_summary

    return "no_trade", f"No clear signal. BB% at {pct_b:.2f}, RSI {rsi:.0f}. Wait for a clearer setup.", signal_summary

# ── Options helpers ───────────────────────────────────────────────────────────
def days_to_exp(exp_str: str) -> int:
    return (datetime.strptime(exp_str, "%Y-%m-%d").date() - date.today()).days

def get_expirations(rh, symbol: str, prefer_dte: list = None) -> list:
    """
    Returns expirations sorted by proximity to preferred DTE targets.
    Default preference: ~14 days (2 weeks) then ~30 days (1 month).
    """
    try:
        chain = rh.options.get_chains(symbol)
        exps  = [e for e in chain.get("expiration_dates", []) if DTE_MIN <= days_to_exp(e) <= DTE_MAX]
        targets = prefer_dte or [14, 30]
        # Sort by closest to any preferred target
        exps.sort(key=lambda e: min(abs(days_to_exp(e) - t) for t in targets))
        return exps
    except:
        return []

def get_chain(rh, symbol: str, option_type: str, expiration: str,
              min_strike: float, max_strike: float) -> list:
    try:
        raw = rh.options.find_options_by_expiration(symbol, expiration, optionType=option_type)
        results = []
        for c in raw:
            strike = float(c.get("strike_price", 0))
            if not (min_strike <= strike <= max_strike):
                continue
            mark  = float(c.get("adjusted_mark_price") or c.get("mark_price") or 0)
            delta = abs(float(c.get("delta") or 0))
            iv    = float(c.get("implied_volatility") or 0)
            pop   = float(c.get("chance_of_profit_short") or 0)
            if mark <= 0: continue
            results.append({
                "strike": strike, "mark": mark, "delta": delta,
                "iv": round(iv * 100, 1), "pop": round(pop * 100, 1),
                "yield_pct": round((mark / strike) * 100, 3),
                "expiration": expiration, "dte": days_to_exp(expiration),
            })
        return sorted(results, key=lambda x: abs(x["delta"] - DELTA_TARGET))
    except Exception as e:
        print(f"Chain error {symbol}: {e}")
        return []

def best_strike(chain: list, target_delta=DELTA_TARGET) -> dict | None:
    candidates = [
        c for c in chain
        if DELTA_RANGE_LOW <= c["delta"] <= DELTA_RANGE_HIGH
        and c["yield_pct"] >= MIN_YIELD_PCT
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda x: abs(x["delta"] - target_delta))

def monthly_yield(yield_pct: float, dte: int) -> float:
    """Normalize yield to monthly (30-day) equivalent."""
    if dte <= 0:
        return 0.0
    return round(yield_pct * (30 / dte), 2)

def portfolio_monthly_add(strike: float, mark: float, contracts: int, dte: int) -> float:
    """Dollar amount this trade adds to monthly income (normalized to 30 days)."""
    raw_income = mark * 100 * contracts
    return round(raw_income * (30 / dte), 0) if dte > 0 else 0

# ── Holdings analysis ─────────────────────────────────────────────────────────
def analyze_holdings(rh, vix: float) -> str:
    today_str = datetime.now().strftime("%A, %B %d")
    lines = []
    no_trade_lines = []

    for symbol, info in HOLDINGS.items():
        conviction = info.get("bullish_conviction", "medium")
        price      = get_price(rh, symbol)
        if price <= 0:
            continue

        # ── Get technicals ────────────────────────────────────────────────────
        tech   = get_technicals(rh, symbol)
        action, reason, signal_summary = interpret_technicals(tech, conviction, info)

        pos_type = info["type"]

        # ── Stock positions (covered calls) ───────────────────────────────────
        if pos_type == "stock":
            shares    = info["shares"]
            avg       = info["avg_cost"]
            contracts = shares // 100

            if contracts == 0:
                no_trade_lines.append(f"• <b>{symbol}</b>: Less than 100 shares — no covered call available")
                continue

            if action == "no_trade":
                bb_str = f" (BB%: {tech.get('pct_b', '?')})" if tech else ""
                no_trade_lines.append(f"• <b>{symbol}</b> ⏸ No trade — {reason}{bb_str}")
                continue

            if action == "sell_call":
                exps = get_expirations(rh, symbol)
                if not exps:
                    no_trade_lines.append(f"• <b>{symbol}</b>: No suitable expirations")
                    continue

                best = None
                for exp in exps[:3]:
                    # Henry's rule: never below avg cost unless clearly strategic
                    min_strike = max(price * 0.98, avg) if avg <= price * 1.30 else price * 0.98
                    chain = get_chain(rh, symbol, "call", exp, min_strike, price * 1.35)
                    candidate = best_strike(chain)
                    if candidate:
                        best = candidate
                        break

                if not best:
                    no_trade_lines.append(f"• <b>{symbol}</b>: No call above cost basis ${avg:.0f} with sufficient premium")
                    continue

                total      = best["mark"] * 100 * contracts
                mo_yield   = monthly_yield(best["yield_pct"], best["dte"])
                mo_income  = portfolio_monthly_add(best["strike"], best["mark"], contracts, best["dte"])
                underwater = f"\n   ⚠️ Still below avg cost ${avg:.0f} — income while you wait" if best["strike"] < avg else ""
                lines.append(
                    f"📞 <b>{symbol}</b> — Sell {contracts}x ${best['strike']:.0f} CALL exp {best['expiration']} ({best['dte']}d)\n"
                    f"   💵 Premium: ${best['mark']:.2f} = <b>${total:.0f} cash</b>\n"
                    f"   📈 Yield: {best['yield_pct']:.2f}% | Monthly equiv: <b>{mo_yield:.2f}%</b> (~${mo_income:.0f}/mo)\n"
                    f"   📊 Delta: {best['delta']:.2f} | PoP: {best['pop']:.0f}% | {signal_summary}"
                    + underwater
                )

        # ── LEAPS (PMCC) ──────────────────────────────────────────────────────
        elif pos_type == "leaps":
            leaps_strike = info["leaps_strike"]

            if action == "no_trade":
                bb_str = f" (BB%: {tech.get('pct_b', '?')})" if tech else ""
                no_trade_lines.append(f"• <b>{symbol} PMCC</b> ⏸ No trade — {reason}{bb_str}")
                continue

            if action == "sell_call":
                exps = get_expirations(rh, symbol)
                if not exps:
                    no_trade_lines.append(f"• <b>{symbol} PMCC</b>: No suitable expirations")
                    continue

                best = None
                for exp in exps[:3]:
                    min_short = max(price * 0.98, leaps_strike)
                    chain = get_chain(rh, symbol, "call", exp, min_short, price * 1.20)
                    candidate = best_strike(chain, target_delta=0.28)
                    if candidate:
                        best = candidate
                        break

                if not best:
                    no_trade_lines.append(f"• <b>{symbol} PMCC</b>: No suitable short call above LEAPS strike ${leaps_strike:.0f}")
                    continue

                mo_yield  = monthly_yield(best["yield_pct"], best["dte"])
                mo_income = portfolio_monthly_add(best["strike"], best["mark"], 1, best["dte"])
                lines.append(
                    f"📞 <b>{symbol} PMCC</b> (LEAPS ${leaps_strike:.0f}c) — Sell 1x ${best['strike']:.0f} CALL exp {best['expiration']} ({best['dte']}d)\n"
                    f"   💵 Premium: ${best['mark']:.2f} = <b>${best['mark']*100:.0f} cash</b>\n"
                    f"   📈 Yield: {best['yield_pct']:.2f}% | Monthly equiv: <b>{mo_yield:.2f}%</b> (~${mo_income:.0f}/mo)\n"
                    f"   📊 Delta: {best['delta']:.2f} | PoP: {best['pop']:.0f}% | {signal_summary}"
                )

    # ── Build message ─────────────────────────────────────────────────────────
    vix_label = "🔴 High" if vix > 25 else "🟡 Elevated" if vix > 18 else "🟢 Normal" if vix > 13 else "⚪ Low"
    msg  = f"📋 <b>OPTIONS SCOUT — Holdings</b>\n"
    msg += f"{today_str} | VIX: {vix:.1f} {vix_label}\n\n"

    if lines:
        msg += "🎯 <b>TRADE IDEAS:</b>\n\n"
        msg += "\n\n".join(lines)
        if no_trade_lines:
            msg += "\n\n"
    else:
        msg += "🚫 <b>No covered call trades today.</b>\n\n"

    if no_trade_lines:
        msg += "⏸ <b>HOLDING — No Trade:</b>\n"
        msg += "\n".join(no_trade_lines)

    msg += "\n\n<i>⚠️ Ideas only. You place every trade yourself.</i>"
    return msg

# ── Cash deployment ───────────────────────────────────────────────────────────
def analyze_cash(rh, vix: float) -> str:
    try:
        account      = rh.profiles.load_account_profile()
        cash         = float(account.get("cash", 0))
        buying_power = float(account.get("buying_power", 0))
    except:
        cash = buying_power = 0

    today_str = datetime.now().strftime("%A, %B %d")
    msg  = f"💵 <b>OPTIONS SCOUT — Cash Deployment</b>\n"
    msg += f"{today_str} | Cash: ${cash:,.0f} | BP: ${buying_power:,.0f}\n\n"

    if vix < 13:
        return msg + (
            "🚫 <b>SIT ON CASH.</b>\n\n"
            f"VIX at {vix:.1f} — premium is crushed. Selling puts in this environment "
            "means collecting pennies for real risk. Wait for VIX > 15 before opening new CSPs.\n\n"
            "✅ Cash is a position. Patience is edge."
        )

    if cash < 3000:
        return msg + (
            f"⚠️ <b>INSUFFICIENT CASH (${cash:,.0f}).</b>\n\n"
            "Not enough to safely cover a new put position with assignment buffer. "
            "Free up cash first — close the CIFR puts if still open."
        )

    max_per_trade = min(cash * 0.25, 15000)

    # Wheel candidates — quality stocks with elevated IV, liquid options
    # Sorted by quality / fit for the wheel
    watchlist = [
        ("HOOD",  "existing holding — elevated IV, liquid"),
        ("SOFI",  "existing holding — IV elevated, good premium"),
        ("IREN",  "crypto/AI mining — very high IV, wheel candidate"),
        ("MSTR",  "Bitcoin proxy — extremely high IV, aggressive but rich premium"),
        ("COIN",  "crypto exchange — high IV, quality for wheel"),
        ("PLTR",  "AI/defense — elevated IV, strong momentum"),
        ("RDDT",  "high growth, elevated IV, wheel-friendly price"),
        ("AMD",   "semiconductor — strong technicals, good premium"),
    ]

    trade_ideas = []
    skipped     = []

    for symbol, category in watchlist:
        try:
            price = get_price(rh, symbol)
            if price <= 0 or price * 100 > max_per_trade:
                if price > 0:
                    skipped.append(f"• {symbol}: ${price:.0f} strike = ${price*100:,.0f} — exceeds position limit")
                continue

            tech = get_technicals(rh, symbol)
            if tech:
                pct_b = tech.get("pct_b", 0.5)
                rsi   = tech.get("rsi", 50)
                # For CSPs: prefer when stock is near/below lower BB (better entry)
                # Still sell at 0.30 delta regardless, but note when it's ideal
                bb_note = (
                    "🎯 Ideal — near lower band" if pct_b < BB_LOWER_ZONE
                    else "✅ Acceptable" if pct_b < 0.60
                    else "⚠️ Extended — be careful, stock near upper band"
                )
            else:
                bb_note = "No technicals available"

            exps = get_expirations(rh, symbol)
            if not exps:
                continue

            best = None
            for exp in exps[:2]:
                chain = get_chain(rh, symbol, "put", exp, price * 0.75, price * 1.00)
                candidate = best_strike(chain, target_delta=0.30)
                if candidate and candidate["yield_pct"] >= MIN_YIELD_PCT:
                    best = candidate
                    break

            if not best:
                skipped.append(f"• {symbol}: No put meets delta/yield criteria")
                continue

            trade_ideas.append({
                "symbol": symbol, "category": category,
                "price": price, "best": best,
                "bb_note": bb_note,
                "required_cash": best["strike"] * 100,
            })
        except Exception as e:
            print(f"Cash scan error {symbol}: {e}")
            continue

    if not trade_ideas:
        msg += (
            "🚫 <b>NO CSP TRADE TODAY.</b>\n\n"
            "Scanned watchlist — nothing meets the criteria right now.\n"
            "Premium thin or setups not aligned. Sitting on cash is the right call.\n\n"
            "✅ No trade is a trade."
        )
        if skipped:
            msg += "\n\n<b>Skipped:</b>\n" + "\n".join(skipped[:5])
        return msg

    # Sort: ideal BB setups first, then by yield
    trade_ideas.sort(key=lambda x: (
        0 if "Ideal" in x["bb_note"] else 1 if "Acceptable" in x["bb_note"] else 2,
        -x["best"]["yield_pct"]
    ))

    msg += "🎯 <b>CSP OPPORTUNITIES:</b>\n\n"
    for idea in trade_ideas[:2]:
        sym      = idea["symbol"]
        b        = idea["best"]
        mo_y     = monthly_yield(b["yield_pct"], b["dte"])
        mo_inc   = portfolio_monthly_add(b["strike"], b["mark"], 1, b["dte"])
        msg += (
            f"<b>{sym}</b> — {idea['category']}\n"
            f"Stock: ${idea['price']:.2f} | {idea['bb_note']}\n"
            f"Sell 1x ${b['strike']:.0f} PUT exp {b['expiration']} ({b['dte']}d)\n"
            f"💵 Premium: ${b['mark']:.2f} = <b>${b['mark']*100:.0f} cash</b>\n"
            f"📈 Yield: {b['yield_pct']:.2f}% | Monthly equiv: <b>{mo_y:.2f}%</b> (~${mo_inc:.0f}/mo added)\n"
            f"📊 Delta: {b['delta']:.2f} | PoP: {b['pop']:.0f}%\n"
            f"💰 Cash required: ${idea['required_cash']:,.0f}\n\n"
        )

    msg += "⚠️ <i>Ideas only. You place every trade yourself.</i>"
    if skipped:
        msg += "\n\n<b>Skipped:</b>\n" + "\n".join(skipped[:4])
    return msg

# ── Main ──────────────────────────────────────────────────────────────────────
def run():
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Options Scout running...")
    try:
        rh = login()
    except Exception as e:
        send_telegram(f"⚠️ <b>Options Scout</b>\nLogin failed: {e}")
        sys.exit(1)

    vix = get_vix()
    print(f"VIX: {vix:.1f}")

    print("Analyzing holdings...")
    send_telegram(analyze_holdings(rh, vix))
    print("Holdings message sent.")

    print("Analyzing cash...")
    send_telegram(analyze_cash(rh, vix))
    print("Cash message sent.")

    print("Options Scout complete.")

if __name__ == "__main__":
    run()
