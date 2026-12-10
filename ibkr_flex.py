"""IBKR Flex Web Service integration: end-of-day holdings reconciliation.

Pulls real open positions from Interactive Brokers via a pre-configured Flex
Query and reconciles them against the bot's holdings table, so /add entries
never drift from what's actually in the account. The Flex Web Service is
read-only reporting — it has no order/trading capability at all, even if the
token leaked.

Requires IBKR_FLEX_TOKEN and IBKR_FLEX_QUERY_ID (see config.py for setup
steps); the feature is silently disabled if either is unset.

IBKR only refreshes Flex "Activity" data once daily, at their own EOD
close-of-business processing — running this more than once a day just
re-reads the same snapshot, which is harmless (not wasted beyond one extra
API call), not something to design around.
"""
import asyncio
import time
import logging
from datetime import datetime
import pytz
import xml.etree.ElementTree as ET
import requests
from config import IBKR_FLEX_TOKEN, IBKR_FLEX_QUERY_ID, HOME_CURRENCY, TIMEZONE
from portfolio_db import (
    get_all_holdings, add_holding, update_holding, remove_holding, get_setting, set_setting,
    save_income_events,
)
from portfolio import calculate_portfolio_metrics, format_shares, fmt_money
from fetcher import fetch_fx_rate
from telegram_handler import send_telegram_message

logger = logging.getLogger(__name__)

SEND_REQUEST_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/SendRequest"
GET_STATEMENT_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement"

GET_STATEMENT_RETRIES = 5
GET_STATEMENT_RETRY_DELAY_SECONDS = 5

SUPPORTED_CURRENCIES = ("USD", "SGD")  # everything else, the bot can't price

# Flag if the bot's own live price and IBKR's own mark price disagree by more
# than this — both should be close (bot's is live, IBKR's is EOD), so a
# bigger gap usually means a feed issue rather than normal bid/ask noise.
PRICE_DISCREPANCY_THRESHOLD_PCT = 2.0

LAST_RECONCILED_SETTING_KEY = "ibkr_last_reconciled_at"


def is_configured():
    return bool(IBKR_FLEX_TOKEN and IBKR_FLEX_QUERY_ID)


def _request_statement():
    """Kick off Flex report generation. Returns (reference_code, error) —
    reference_code is None on failure, with `error` describing why (surfaced
    all the way up to the Telegram summary, so a bad token/query ID is
    diagnosable without digging through server logs)."""
    try:
        response = requests.get(
            SEND_REQUEST_URL,
            params={"t": IBKR_FLEX_TOKEN, "q": IBKR_FLEX_QUERY_ID, "v": "3"},
            timeout=15,
        )
        response.raise_for_status()
        root = ET.fromstring(response.text)
        status = root.findtext("Status")
        if status != "Success":
            error_msg = root.findtext("ErrorMessage") or "unknown error"
            error_code = root.findtext("ErrorCode")
            full_error = f"{error_msg} (code {error_code})" if error_code else error_msg
            logger.error(f"❌ IBKR Flex SendRequest failed: {full_error}")
            return None, full_error
        return root.findtext("ReferenceCode"), None
    except Exception as e:
        logger.error(f"❌ IBKR Flex SendRequest error: {e}")
        return None, str(e)


def _fetch_statement(reference_code):
    """Poll for the generated report — IBKR generates it asynchronously,
    typically within seconds but occasionally longer. Returns (xml_text,
    error) — xml_text is None if it never became ready, with `error`
    describing the last issue seen."""
    last_error = None
    for attempt in range(GET_STATEMENT_RETRIES):
        try:
            response = requests.get(
                GET_STATEMENT_URL,
                params={"q": reference_code, "t": IBKR_FLEX_TOKEN, "v": "3"},
                timeout=15,
            )
            response.raise_for_status()
            text = response.text
            # A not-ready-yet or error response is the short
            # <FlexStatementResponse> wrapper; the real report is
            # <FlexQueryResponse> — cheap to tell apart by root tag alone.
            root = ET.fromstring(text)
            if root.tag == "FlexQueryResponse":
                return text, None
            last_error = root.findtext("ErrorMessage") or "not ready"
            logger.info(f"ℹ️ IBKR Flex statement not ready yet ({last_error}), retrying...")
        except Exception as e:
            last_error = str(e)
            logger.warning(f"⚠️ IBKR Flex GetStatement attempt {attempt + 1} failed: {e}")
        if attempt < GET_STATEMENT_RETRIES - 1:
            time.sleep(GET_STATEMENT_RETRY_DELAY_SECONDS)
    logger.error(f"❌ IBKR Flex statement never became ready: {last_error}")
    return None, last_error


def _parse_positions(xml_text):
    """Extract stock positions from a Flex OpenPositions report. Returns a
    list of {"symbol", "shares", "avg_cost", "currency", "mark_price",
    "unrealized_pnl"}, skipping non-stock rows, rows missing fields we need,
    and currencies the bot can't price. mark_price/unrealized_pnl are None
    unless the Flex Query includes those optional columns (Mark Price,
    Unrealized P&L) — the reconciliation still works without them, just
    without the bot-vs-IBKR pricing cross-check.
    Returns None if the XML can't be parsed at all."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.error(f"❌ IBKR Flex report XML parse error: {e}")
        return None

    positions = []
    for el in root.iter("OpenPosition"):
        if el.get("assetCategory") != "STK":
            continue

        symbol = el.get("symbol")
        currency = el.get("currency")
        position = el.get("position")
        cost_price = el.get("costBasisPrice") or el.get("avgCost") or el.get("averageCost")
        if not symbol or not currency or position is None or cost_price is None:
            logger.warning(f"⚠️ Skipping IBKR position with missing fields: {symbol!r}")
            continue

        if currency not in SUPPORTED_CURRENCIES:
            logger.warning(f"⚠️ Skipping IBKR position {symbol} — unsupported currency {currency}")
            continue

        try:
            # Kept as a float, not truncated to int — IBKR reports fractional
            # share counts for DRIP/fractional-share positions, and int()
            # truncation would silently understate value/gain and re-flag a
            # spurious "updated" diff on every subsequent reconciliation.
            shares = float(position)
            avg_cost = float(cost_price)
        except ValueError:
            continue
        if shares <= 0:
            continue  # closed position — the diff in reconcile_holdings() handles this as a removal

        # SGX tickers use the bot's yfinance-style ".SI" suffix; IBKR's own
        # symbol for the same instrument doesn't include it.
        if currency == "SGD" and not symbol.upper().endswith(".SI"):
            symbol = f"{symbol.upper()}.SI"

        mark_price = el.get("markPrice")
        unrealized_pnl = el.get("fifoPnlUnrealized")
        try:
            mark_price = float(mark_price) if mark_price not in (None, "") else None
        except ValueError:
            mark_price = None
        try:
            unrealized_pnl = float(unrealized_pnl) if unrealized_pnl not in (None, "") else None
        except ValueError:
            unrealized_pnl = None

        positions.append({
            "symbol": symbol.upper(),
            "shares": shares,
            "avg_cost": round(avg_cost, 4),
            "currency": currency,
            "mark_price": mark_price,
            "unrealized_pnl": unrealized_pnl,
        })
    return positions


DIVIDEND_TYPES = {"Dividends": "dividend", "Payment In Lieu Of Dividends": "dividend", "Withholding Tax": "tax"}
INCOME_KIND_LABELS = {"realized": "realized", "dividend": "dividend", "tax": "withholding tax"}


def _flex_date(value):
    """'20260925', '20260925;160000', or '2026-09-25 ...' -> '2026-09-25' (None if unparseable)."""
    digits = "".join(ch for ch in (value or "")[:10] if ch.isdigit())
    if len(digits) < 8:
        return None
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"


def _flex_symbol(symbol, currency):
    symbol = (symbol or "").upper()
    if currency == "SGD" and symbol and not symbol.endswith(".SI"):
        return f"{symbol}.SI"
    return symbol


def _parse_income(xml_text):
    """Realized P&L (from Trades) and dividends/withholding tax (from Cash
    Transactions), if the Flex Query includes those sections. Returns a list
    of {"id", "date", "symbol", "kind", "amount", "currency"}; [] if the
    sections are absent. Only per-execution/per-detail rows are used —
    summary rows would double count — and rows without an IBKR ID are
    skipped, since the ID is what makes re-reading a report idempotent."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    events = []
    for el in root.iter("Trade"):
        if el.get("assetCategory") != "STK" or el.get("levelOfDetail", "EXECUTION") != "EXECUTION":
            continue
        txn_id = el.get("transactionID") or el.get("tradeID")
        pnl, date = el.get("fifoPnlRealized"), _flex_date(el.get("tradeDate") or el.get("dateTime"))
        try:
            amount = float(pnl) if pnl not in (None, "") else 0.0
        except ValueError:
            continue
        currency = el.get("currency")
        if not txn_id or not date or abs(amount) < 0.005 or currency not in SUPPORTED_CURRENCIES:
            continue  # opening trades carry no realized P&L
        events.append({"id": f"trade:{txn_id}", "date": date, "symbol": _flex_symbol(el.get("symbol"), currency),
                       "kind": "realized", "amount": amount, "currency": currency})

    for el in root.iter("CashTransaction"):
        kind = DIVIDEND_TYPES.get(el.get("type"))
        if not kind or el.get("levelOfDetail", "DETAIL") != "DETAIL":
            continue
        # Withholding on credit interest has no symbol; only dividend tax
        # belongs in "dividends (net)".
        if kind == "tax" and (not el.get("symbol") or "CREDIT INT" in (el.get("description") or "").upper()):
            continue
        currency = el.get("currency")
        if currency not in SUPPORTED_CURRENCIES:
            continue
        txn_id = el.get("transactionID")
        date = _flex_date(el.get("dateTime") or el.get("settleDate") or el.get("reportDate"))
        try:
            amount = float(el.get("amount"))
        except (TypeError, ValueError):
            continue
        if not txn_id or not date:
            logger.warning(f"⚠️ Skipping IBKR cash transaction without ID/date: {el.get('symbol')!r}")
            continue
        events.append({"id": f"cash:{txn_id}", "date": date, "symbol": _flex_symbol(el.get("symbol"), currency),
                       "kind": kind, "amount": amount, "currency": currency})
    return events


def fetch_flex_statement():
    """End-to-end Flex fetch: request -> poll -> parse. Returns (statement,
    error) — statement is {"positions": [...], "income": [...]}, or None if the
    fetch failed at any stage, with `error` describing why."""
    reference_code, error = _request_statement()
    if not reference_code:
        return None, error
    xml_text, error = _fetch_statement(reference_code)
    if not xml_text:
        return None, error
    positions = _parse_positions(xml_text)
    if positions is None:
        return None, "malformed XML in Flex report"
    return {"positions": positions, "income": _parse_income(xml_text)}, None


def _compare_pricing(ibkr_positions):
    """Compare the bot's own live-priced unrealized gain against IBKR's own
    mark price and unrealized P&L for the same positions — a sanity check on
    the bot's live pricing feed (Finnhub/yfinance) using the broker's own
    numbers as ground truth. Both totals are converted to HOME_CURRENCY so
    mixed USD/SGD positions sum correctly.

    Only meaningful if the Flex Query includes the optional Mark Price /
    Unrealized P&L columns — returns None otherwise (nothing to compare).

    Returns:
    {
        "bot_total_gain": float, "ibkr_total_gain": float,  # HOME_CURRENCY, summed over compared symbols only
        "mismatches": [{"symbol", "bot_price", "ibkr_price", "diff_pct"}, ...],
    }
    """
    comparable = [p for p in ibkr_positions if p.get("mark_price") is not None]
    if not comparable:
        return None

    metrics = calculate_portfolio_metrics(save_snapshot=False)
    bot_by_symbol = {h["symbol"]: h for h in metrics["holdings"]}

    bot_total_gain = 0.0
    ibkr_total_gain = 0.0
    mismatches = []

    for p in comparable:
        bot_holding = bot_by_symbol.get(p["symbol"])
        if not bot_holding:
            continue  # bot couldn't price it this run — nothing to compare

        fx_rate = fetch_fx_rate(p["currency"], HOME_CURRENCY) or 1.0
        bot_total_gain += bot_holding["unrealized_gain"] * fx_rate
        if p.get("unrealized_pnl") is not None:
            ibkr_total_gain += p["unrealized_pnl"] * fx_rate

        bot_price = bot_holding["current_price"]
        ibkr_price = p["mark_price"]
        if ibkr_price:
            diff_pct = abs(bot_price - ibkr_price) / ibkr_price * 100
            if diff_pct > PRICE_DISCREPANCY_THRESHOLD_PCT:
                mismatches.append({
                    "symbol": p["symbol"],
                    "bot_price": bot_price,
                    "ibkr_price": ibkr_price,
                    "diff_pct": round(diff_pct, 1),
                })

    return {
        "bot_total_gain": round(bot_total_gain, 2),
        "ibkr_total_gain": round(ibkr_total_gain, 2),
        "mismatches": mismatches,
    }


def reconcile_holdings():
    """Fetch real IBKR positions and reconcile the bot's holdings table to
    match: add anything missing, update anything with different shares/cost,
    remove anything no longer held.

    Refuses to apply if IBKR's report parses to zero stock positions while
    the bot currently holds something — that pattern is far more likely a
    fetch/parse failure than a real full liquidation, and auto-applying it
    would silently wipe the whole portfolio.

    Returns:
    {
        "status": "ok" | "skipped_empty" | "fetch_failed" | "not_configured",
        "added": [{"symbol", "shares", "avg_cost", "currency"}, ...],
        "updated": [{"symbol", "from": {...}, "to": {...}}, ...],
        "removed": [{"symbol", "shares", "avg_cost", "currency"}, ...],
        "error": str | None,  # only meaningful when status == "fetch_failed"
        "pricing": dict | None,  # see _compare_pricing(); only meaningful when status == "ok"
        "income": [...],  # income events newly recorded this run (see _parse_income)
    }

    Income events are recorded even when holdings are left untouched
    (skipped_empty) — they're independent of the positions diff, and
    storing them is idempotent.
    """
    if not is_configured():
        return {"status": "not_configured", "added": [], "updated": [], "removed": [], "pricing": None, "income": []}

    statement, error = fetch_flex_statement()
    if statement is None:
        return {"status": "fetch_failed", "added": [], "updated": [], "removed": [], "error": error,
                "pricing": None, "income": []}
    ibkr_positions = statement["positions"]
    new_income = save_income_events(statement["income"]) if statement["income"] else []

    current = {h["symbol"]: h for h in get_all_holdings()}
    ibkr_by_symbol = {p["symbol"]: p for p in ibkr_positions}

    if not ibkr_by_symbol and current:
        logger.warning(
            "⚠️ IBKR Flex report parsed to zero stock positions while the bot "
            f"holds {len(current)} — treating as a likely fetch/parse issue, "
            "not touching holdings."
        )
        return {"status": "skipped_empty", "added": [], "updated": [], "removed": [], "pricing": None,
                "income": new_income}

    added, updated, removed = [], [], []

    for symbol, pos in ibkr_by_symbol.items():
        existing = current.get(symbol)
        if existing is None:
            if add_holding(symbol, pos["shares"], pos["avg_cost"], currency=pos["currency"]):
                added.append(pos)
        # Tolerance-based, not exact equality, on both fields — shares are
        # now a float (see above), so an exact != would flap on harmless
        # float storage/round-trip noise the same way avg_cost already
        # guards against.
        elif (
            abs(existing["shares"] - pos["shares"]) > 0.0001
            or abs(existing["avg_cost"] - pos["avg_cost"]) > 0.0001
        ):
            if update_holding(symbol, pos["shares"], pos["avg_cost"]):
                updated.append({"symbol": symbol, "from": existing, "to": pos})

    for symbol, existing in current.items():
        if symbol not in ibkr_by_symbol:
            if remove_holding(symbol):
                removed.append(existing)

    pricing = _compare_pricing(ibkr_positions)

    return {"status": "ok", "added": added, "updated": updated, "removed": removed, "pricing": pricing,
            "income": new_income}


def _format_summary(result, quiet_if_unchanged=False):
    """Telegram-ready summary of a reconcile_holdings() result. Returns None
    when there's nothing worth sending: feature disabled, or — with
    quiet_if_unchanged (scheduled runs) — a successful sync where holdings
    already matched, nothing new was recorded, and prices agree with IBKR.
    Failures are always reported."""
    status = result["status"]
    if status == "not_configured":
        return None
    if status == "fetch_failed":
        detail = f"\nReason: {result['error']}" if result.get("error") else ""
        return (
            "⚠️ *IBKR Reconciliation*\n\n"
            "Couldn't fetch the Flex report — holdings unchanged. "
            "Will retry at the next scheduled sync."
            f"{detail}"
        )
    if status == "skipped_empty":
        return (
            "⚠️ *IBKR Reconciliation*\n\n"
            "IBKR returned zero stock positions while you currently hold some — "
            "this looks like a fetch/parse issue, not a real liquidation. "
            "Holdings left unchanged; please check manually."
        ) + _income_summary(result.get("income"))

    added, updated, removed = result["added"], result["updated"], result["removed"]
    pricing = result.get("pricing")
    unchanged = not added and not updated and not removed and not result.get("income")
    if quiet_if_unchanged and unchanged and not (pricing and pricing["mismatches"]):
        return None
    if not added and not updated and not removed:
        sync_summary = "✅ *IBKR Reconciliation*\n\nHoldings already match IBKR — no changes."
    else:
        lines = ["🔄 *IBKR Reconciliation*", ""]
        for p in added:
            lines.append(f"➕ Added {p['symbol']}: {format_shares(p['shares'])} @ {p['avg_cost']:.2f} {p['currency']}")
        for u in updated:
            frm, to = u["from"], u["to"]
            lines.append(
                f"✏️ Updated {u['symbol']}: {format_shares(frm['shares'])}→{format_shares(to['shares'])} shares, "
                f"avg cost {frm['avg_cost']:.2f}→{to['avg_cost']:.2f}"
            )
        for h in removed:
            lines.append(f"➖ Removed {h['symbol']} (no longer held)")
        sync_summary = "\n".join(lines)

    sync_summary += _income_summary(result.get("income"))

    if not pricing:
        return sync_summary

    pricing_lines = [
        f"📊 Unrealized gain — Bot: {pricing['bot_total_gain']:+.2f} {HOME_CURRENCY} · "
        f"IBKR: {pricing['ibkr_total_gain']:+.2f} {HOME_CURRENCY}",
    ]
    if pricing["mismatches"]:
        pricing_lines.append(f"⚠️ Pricing mismatch (>{PRICE_DISCREPANCY_THRESHOLD_PCT:.0f}%):")
        for m in pricing["mismatches"]:
            pricing_lines.append(
                f"  {m['symbol']}: bot {m['bot_price']:.2f} vs IBKR {m['ibkr_price']:.2f} (Δ{m['diff_pct']:.1f}%)"
            )

    return sync_summary + "\n\n" + "\n".join(pricing_lines)


MAX_INCOME_SUMMARY_LINES = 8


def _income_summary(events):
    """Lines for newly recorded realized P&L / dividends, or "" if none.
    Masked under privacy mode like any other dollar amount."""
    if not events:
        return ""
    privacy = get_setting("privacy_mode", "0") == "1"
    lines = ["", "", "💵 *Recorded*"]
    for e in events[:MAX_INCOME_SUMMARY_LINES]:
        lines.append(
            f"{e['symbol']} {INCOME_KIND_LABELS[e['kind']]} "
            f"{fmt_money(e['amount'], e['currency'], privacy, show_sign=True)} ({e['date']})"
        )
    if len(events) > MAX_INCOME_SUMMARY_LINES:
        lines.append(f"…and {len(events) - MAX_INCOME_SUMMARY_LINES} more")
    return "\n".join(lines)


def get_last_reconciled_at():
    """Human-readable timestamp of the last successful reconciliation (status
    == 'ok'), or None if it has never completed one."""
    return get_setting(LAST_RECONCILED_SETTING_KEY)


async def run_reconciliation(notify_if_unchanged=False):
    """Scheduled entry point: reconcile against IBKR and notify the outcome.
    Silent no-op if the feature isn't configured, and — unless
    notify_if_unchanged — when nothing changed. /reconcile passes True so a
    manual run always gets a reply."""
    try:
        result = await asyncio.to_thread(reconcile_holdings)
        if result["status"] == "ok":
            now = datetime.now(pytz.timezone(TIMEZONE)).strftime("%d %b %Y, %H:%M") + " SGT"
            set_setting(LAST_RECONCILED_SETTING_KEY, now)
        summary = _format_summary(result, quiet_if_unchanged=not notify_if_unchanged)
        if summary:
            await send_telegram_message(summary)
        logger.info(
            f"✅ IBKR reconciliation run: {result['status']} "
            f"(+{len(result['added'])} ~{len(result['updated'])} -{len(result['removed'])})"
        )
    except Exception as e:
        logger.error(f"❌ Error during IBKR reconciliation: {e}")
        await send_telegram_message(f"❌ Error during IBKR reconciliation: {e}")
