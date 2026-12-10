from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from apscheduler.triggers.cron import CronTrigger
import asyncio
import pytz
import difflib
from fetcher import validate_symbol, get_price, get_currency_for_symbol, fetch_extended_hours, get_prices_bulk
from portfolio_db import (
    add_holding, remove_holding, update_holding,
    get_all_holdings, get_holding, clear_all_holdings,
    get_setting, set_setting,
    create_alert, get_active_alerts, deactivate_alert, find_active_alert, update_alert_threshold,
    add_to_watchlist, remove_from_watchlist, get_watchlist, is_watched,
    set_watchlist_support, get_watchlist_entry,
)
from portfolio import (
    calculate_portfolio_metrics, get_period_performance, get_currency_breakdown,
    fmt_money, format_shares, format_holdings_table, get_income_since, format_income_line,
)
from support import (
    compute_resistance_levels,
    resolve_support_levels, resolve_support_levels_bulk,
    format_support_table,
    near_support_flags, format_near_support_line,
)
from earnings import fetch_earnings, fetch_earnings_bulk, earnings_flags, format_earnings_line, UPCOMING_WINDOW_DAYS
from ibkr_flex import run_reconciliation, is_configured as ibkr_configured, get_last_reconciled_at
from ai_brief import generate_market_brief, is_configured as ai_brief_configured, key_preview as ai_brief_key_preview
from telegram_handler import send_daily_report, chunk_message
import benchmark
from config import TELEGRAM_USER_ID, TIMEZONE, DAILY_REPORT_TIME, MARKETS, IBKR_RECONCILE_CATCHUP_TIME, WEEKLY_DIGEST_TIME, daily_report_day_of_week
from datetime import datetime
import logging

logger = logging.getLogger(__name__)

# Single source of truth for the bot's command list + short descriptions.
# Used both to register Telegram's native "/" autocomplete menu (main.py
# calls bot.set_my_commands() with this at startup — it filters live as you
# type, e.g. "/recon" already suggests "/reconcile" with no custom logic
# needed) and to power the "did you mean...?" suggestion in cmd_unknown
# below. Keep in sync with main.py's CommandHandler registrations.
BOT_COMMANDS = [
    ("start", "Start the bot"),
    ("help", "Show all commands"),
    ("add", "Add or merge a holding"),
    ("remove", "Delete a holding"),
    ("update", "Overwrite a holding"),
    ("clear", "Delete all holdings"),
    ("list", "View current portfolio"),
    ("portfolio", "View current portfolio (alias for /list)"),
    ("sync", "Manually trigger the daily report"),
    ("price", "Quick price lookup for any symbol"),
    ("week", "Portfolio value change, last 7 days"),
    ("month", "Portfolio value change, last 30 days"),
    ("export", "Backup holdings as pasteable /add commands"),
    ("settings", "View all current settings"),
    ("schedule", "View notification and reconciliation schedule"),
    ("privacy", "Toggle masking of dollar amounts"),
    ("reportstyle", "Toggle full vs compact daily report"),
    ("settime", "Change the daily report time"),
    ("alert", "Set a price threshold alert"),
    ("alerts", "List active alerts"),
    ("unalert", "Cancel an alert"),
    ("alertsupport", "Alert when price nears support"),
    ("support", "Support & resistance levels for one stock"),
    ("watch", "Track a stock's support levels (auto or your own ST/MT)"),
    ("unwatch", "Stop tracking a watchlist stock"),
    ("watchlist", "Watched stocks' support levels at a glance"),
    ("earnings", "Earnings dates and last result"),
    ("reconcile", "Manually sync holdings from IBKR"),
    ("brief", "AI market brief: overnight/company news"),
]


def _suggest_command(attempted, known_commands=None):
    """Closest registered command name to an unrecognized one the user
    typed (e.g. 'recon' -> 'reconcile'), or None if nothing is close enough
    to be a confident suggestion."""
    known_commands = known_commands if known_commands is not None else [name for name, _ in BOT_COMMANDS]
    matches = difflib.get_close_matches(attempted, known_commands, n=1, cutoff=0.4)
    return matches[0] if matches else None

# Inline Yes/Cancel keyboard for destructive-action confirmations. Using
# callback buttons (rather than a text "reply YES" ConversationHandler) means
# an unrelated command typed mid-confirmation is never swallowed, and two
# pending confirmations can't cross-fire.
_CONFIRM_KEYBOARD = InlineKeyboardMarkup([[
    InlineKeyboardButton("✅ Confirm", callback_data="confirm"),
    InlineKeyboardButton("❌ Cancel", callback_data="cancel"),
]])

async def check_user(update: Update) -> bool:
    """Verify message is from authorized user."""
    if update.effective_user.id != TELEGRAM_USER_ID:
        await update.message.reply_text("❌ Unauthorized")
        return False
    return True

async def _delete_quietly(msg):
    """Delete a transient 'working…' status message once its task is done, so
    the chat is left with just the result. No-op if it's already gone."""
    if not msg:
        return
    try:
        await msg.delete()
    except Exception:
        pass  # already deleted, too old, or races with the user — never surface this

async def _reply_chunked(update, text, parse_mode=None):
    """Send `text` as one or more replies, respecting Telegram's ~4096-char
    message limit — a large enough portfolio/watchlist/earnings sweep would
    otherwise build a single message Telegram rejects outright, silently
    dropping the whole reply."""
    for chunk in chunk_message(text):
        await update.message.reply_text(chunk, parse_mode=parse_mode)

# ==================== COMMAND HANDLERS ====================

def _parse_add_args(line: str):
    """Parse one /add line into (symbol, shares, avg_cost), tolerating a leading /add token.
    Shares is a float, not an int — fractional share counts are real (DRIP,
    fractional-share brokers, and IBKR reconciliation can hand back one),
    and a plain whole number like "50" parses to 50.0 just fine."""
    parts = line.split()
    if parts and parts[0].lower().lstrip("/") == "add":
        parts = parts[1:]
    if len(parts) != 3:
        return None
    symbol = parts[0].upper()
    shares = float(parts[1])
    avg_cost = float(parts[2])
    return symbol, shares, avg_cost

def _apply_add(symbol, shares, avg_cost):
    """Add or merge one holding. Returns a one-line result string."""
    if shares <= 0:
        return f"❌ {symbol}: shares must be > 0"
    if avg_cost <= 0:
        return f"❌ {symbol}: cost must be > 0"
    if not validate_symbol(symbol):
        return f"❌ {symbol}: invalid ticker"

    currency = get_currency_for_symbol(symbol)
    existing = get_holding(symbol)
    if existing:
        new_shares = existing["shares"] + shares
        new_avg_cost = (
            (existing["shares"] * existing["avg_cost"]) + (shares * avg_cost)
        ) / new_shares
        if update_holding(symbol, new_shares, round(new_avg_cost, 4)):
            return f"✅ {symbol}: merged → {format_shares(new_shares)} shares @ {fmt_money(new_avg_cost, currency)}"
        return f"❌ {symbol}: error merging"

    if add_holding(symbol, shares, avg_cost, currency=currency):
        return f"✅ {symbol}: added {format_shares(shares)} shares @ {fmt_money(avg_cost, currency)}"
    return f"❌ {symbol}: error adding"

async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handle /add SYMBOL SHARES AVG_COST (merges into an existing position with a
    weighted-average cost). Also accepts multiple lines pasted in one message
    (e.g. from /export) and processes each as its own add/merge.
    """
    if not await check_user(update):
        return

    lines = [ln.strip() for ln in update.message.text.split("\n") if ln.strip()]

    # Single line: keep the original detailed usage message on a bad format
    if len(lines) == 1:
        try:
            parsed = _parse_add_args(lines[0])
        except ValueError:
            await update.message.reply_text("❌ Shares and cost must be numbers")
            return
        if not parsed:
            await update.message.reply_text(
                "❌ Invalid format\n\n"
                "Usage: /add SYMBOL SHARES AVG_COST\n"
                "Example: /add ECHO 50 12.50"
            )
            return
        symbol, shares, avg_cost = parsed
        status = await update.message.reply_text(f"🔍 Validating {symbol}...")
        try:
            result = await asyncio.to_thread(_apply_add, symbol, shares, avg_cost)
            await update.message.reply_text(result)
        except Exception as e:
            logger.error(f"Error in /add: {e}")
            await update.message.reply_text(f"❌ Error: {e}")
        finally:
            await _delete_quietly(status)
        return

    # Multiple lines: bulk add/merge, one result per line
    status = await update.message.reply_text(f"🔄 Processing {len(lines)} holdings...")
    results = []
    for line in lines:
        try:
            parsed = _parse_add_args(line)
            if not parsed:
                results.append(f"❌ Invalid line: {line}")
                continue
            symbol, shares, avg_cost = parsed
            results.append(await asyncio.to_thread(_apply_add, symbol, shares, avg_cost))
        except ValueError:
            results.append(f"❌ Invalid line (shares/cost must be numbers): {line}")
        except Exception as e:
            logger.error(f"Error in bulk /add line '{line}': {e}")
            results.append(f"❌ Error on line: {line}")

    await update.message.reply_text("\n".join(results))
    await _delete_quietly(status)

async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /remove SYMBOL (asks for confirmation before deleting)"""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /remove SYMBOL\n"
            "Example: /remove ECHO"
        )
        return

    symbol = parts[1].upper()
    if not get_holding(symbol):
        await update.message.reply_text(f"❌ {symbol} not found in portfolio")
        return

    context.user_data["pending_action"] = ("remove", symbol)
    await update.message.reply_text(
        f"⚠️ Remove *{symbol}* from your portfolio?",
        parse_mode="Markdown",
        reply_markup=_CONFIRM_KEYBOARD,
    )

async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /update SYMBOL SHARES AVG_COST (asks for confirmation before overwriting)"""
    if not await check_user(update):
        return

    try:
        parts = update.message.text.split()
        if len(parts) != 4:
            await update.message.reply_text(
                "❌ Invalid format\n\n"
                "Usage: /update SYMBOL SHARES AVG_COST\n"
                "Example: /update ECHO 60 13.00"
            )
            return

        symbol = parts[1].upper()
        shares = float(parts[2])
        avg_cost = float(parts[3])

        if shares <= 0:
            await update.message.reply_text("❌ Shares must be > 0")
            return
        if avg_cost <= 0:
            await update.message.reply_text("❌ Cost must be > 0")
            return

        existing = get_holding(symbol)
        if not existing:
            await update.message.reply_text(f"❌ {symbol} not found in portfolio")
            return

        currency = existing.get("currency") or "USD"
        context.user_data["pending_action"] = ("update", symbol, shares, avg_cost)
        await update.message.reply_text(
            f"⚠️ Overwrite *{symbol}*?\n"
            f"  {format_shares(existing['shares'])} @ {fmt_money(existing['avg_cost'], currency)} → "
            f"{format_shares(shares)} @ {fmt_money(avg_cost, currency)}",
            parse_mode="Markdown",
            reply_markup=_CONFIRM_KEYBOARD,
        )

    except ValueError:
        await update.message.reply_text("❌ Shares and cost must be numbers")
    except Exception as e:
        logger.error(f"Error in /update: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /list and /portfolio"""
    if not await check_user(update):
        return

    try:
        holdings = get_all_holdings()

        if not holdings:
            await update.message.reply_text("📭 Portfolio is empty")
            return

        privacy = get_setting("privacy_mode", "0") == "1"

        # Calculate metrics (read-only check — don't overwrite today's official snapshot)
        metrics = await asyncio.to_thread(calculate_portfolio_metrics, save_snapshot=False)

        if not metrics["holdings"]:
            await update.message.reply_text("⚠️ Could not fetch prices for any holdings right now. Try again shortly.")
            return

        # Format message
        msg = "📊 *Current Portfolio*\n\n"
        msg += f"```\n{format_holdings_table(metrics['holdings'], privacy)}\n```\n\n"

        if metrics["failed_symbols"]:
            msg += f"⚠️ Price unavailable: {', '.join(metrics['failed_symbols'])}\n\n"

        if metrics["fx_warnings"]:
            warned = ", ".join(metrics["fx_warnings"])
            msg += f"⚠️ No live FX rate for {warned} — assumed 1:1, total may be off\n\n"

        home_currency = metrics["home_currency"]
        emoji = "🟢" if metrics["daily_change_%"] >= 0 else "🔴"
        msg += (
            f"*Portfolio Total ({home_currency})*\n"
            f"Value: {fmt_money(metrics['total_value'], home_currency, privacy)}\n"
            f"Cost Basis: {fmt_money(metrics['total_cost_basis'], home_currency, privacy)}\n"
            f"Gain: {fmt_money(metrics['unrealized_gain'], home_currency, privacy, show_sign=True)} ({metrics['unrealized_gain_pct']:+.2f}%)\n"
            f"Today: {emoji} {fmt_money(metrics['daily_change_$'], home_currency, privacy, show_sign=True)} ({metrics['daily_change_%']:+.2f}%)"
        )

        breakdown = get_currency_breakdown(metrics)
        if len(breakdown) > 1:
            mix = " / ".join(f"{ccy} {pct:.0f}%" for ccy, pct in sorted(breakdown.items(), key=lambda x: -x[1]))
            msg += f"\nCurrency Mix: {mix}"

        year_start = datetime.now(pytz.timezone(TIMEZONE)).strftime("%Y-01-01")
        income_line = format_income_line(await asyncio.to_thread(get_income_since, year_start), "YTD", privacy)
        if income_line:
            msg += f"\n{income_line}"

        for currency, rate in metrics["fx_rates"].items():
            msg += f"\nFX: 1 {currency} = {fmt_money(rate, home_currency, decimals=4)}"

        await _reply_chunked(update, msg, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"Error in /list: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /clear (with confirmation)"""
    if not await check_user(update):
        return

    context.user_data["pending_action"] = ("clear",)
    await update.message.reply_text(
        "⚠️ This will delete *ALL* holdings!",
        parse_mode="Markdown",
        reply_markup=_CONFIRM_KEYBOARD,
    )

async def on_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle the inline Confirm/Cancel button for /remove, /update, /clear."""
    query = update.callback_query
    if query.from_user.id != TELEGRAM_USER_ID:
        await query.answer("❌ Unauthorized", show_alert=True)
        return

    await query.answer()
    pending = context.user_data.pop("pending_action", None)

    # "cancel" tapped, or the prompt expired (e.g. bot restarted — user_data is in-memory)
    if query.data == "cancel" or not pending:
        await query.edit_message_text("❌ Cancelled")
        return

    action = pending[0]
    try:
        if action == "remove":
            symbol = pending[1]
            ok = remove_holding(symbol)
            await query.edit_message_text(f"✅ Removed {symbol}" if ok else f"❌ {symbol} not found in portfolio")
        elif action == "clear":
            clear_all_holdings()
            await query.edit_message_text("✅ Portfolio cleared")
        elif action == "update":
            _, symbol, shares, avg_cost = pending
            ok = update_holding(symbol, shares, avg_cost)
            await query.edit_message_text(
                f"✅ Updated {symbol}: {format_shares(shares)} @ {avg_cost}" if ok else f"❌ Error updating {symbol}"
            )
    except Exception as e:
        logger.error(f"Error in confirmation ({action}): {e}")
        await query.edit_message_text(f"❌ Error: {e}")

async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /sync (manually trigger daily report). The 'generating' status is a
    throwaway spinner — deleted once the report lands — and there's no 'sent'
    confirmation, so the chat is left with just the report itself."""
    if not await check_user(update):
        return

    status = await update.message.reply_text("🔄 Generating daily report...")
    try:
        await send_daily_report(context)
    except Exception as e:
        logger.error(f"Error in /sync: {e}")
        await update.message.reply_text(f"❌ Error: {e}")
    finally:
        await _delete_quietly(status)

async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /price SYMBOL — quick lookup without adding to the portfolio.
    For US tickers, also shows pre/post-market price when the market is
    currently in one of those sessions (SGX has no extended-hours trading)."""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /price SYMBOL\n"
            "Example: /price AAPL"
        )
        return

    symbol = parts[1].upper()
    price_data = await asyncio.to_thread(get_price, symbol)
    if not price_data or not price_data["price"]:
        await update.message.reply_text(f"❌ Could not fetch price for {symbol}")
        return

    currency = get_currency_for_symbol(symbol)
    change_pct = price_data["change_pct"] or 0
    change = price_data["change"] or 0
    emoji = "🟢" if change_pct >= 0 else "🔴"

    price_line = f"Price: {fmt_money(price_data['price'], currency)}"
    extended = await asyncio.to_thread(fetch_extended_hours, symbol)
    if extended:
        label = "Pre-mkt" if extended["market_state"] == "PRE" else "Post-mkt"
        ext_pct = extended["change_pct"]
        ext_pct_str = f" ({ext_pct:+.2f}%)" if ext_pct is not None else ""
        price_line += f" → {label} {fmt_money(extended['price'], currency)}{ext_pct_str}"

    await update.message.reply_text(
        f"*{symbol}*\n"
        f"{price_line}\n"
        f"Change: {emoji} {change_pct:+.2f}% ({fmt_money(change, currency, show_sign=True)})",
        parse_mode="Markdown"
    )

async def _cmd_period_performance(update: Update, days: int, label: str):
    perf = await asyncio.to_thread(get_period_performance, days)
    if not perf:
        await update.message.reply_text(
            f"📭 Not enough history yet for a {label} comparison — check back after a few more daily reports."
        )
        return

    privacy = get_setting("privacy_mode", "0") == "1"
    currency = perf["currency"]
    emoji = "🟢" if perf["change_pct"] >= 0 else "🔴"
    msg = (
        f"*{label.capitalize()} Performance ({currency})*\n\n"
        f"Since {perf['start_date']}: {fmt_money(perf['start_value'], currency, privacy)}\n"
        f"Now: {fmt_money(perf['current_value'], currency, privacy)}\n"
        f"Change: {emoji} {fmt_money(perf['change'], currency, privacy, show_sign=True)} ({perf['change_pct']:+.2f}%)"
    )
    benchmark_line = benchmark.comparison_line(
        perf["change_pct"], await asyncio.to_thread(benchmark.change_pct_since, perf["start_date"])
    )
    if benchmark_line:
        msg += "\n" + benchmark_line
    # Deposits/withdrawals since the start date are already backed out of
    # Change above — surface the amount so it's clear why Change doesn't
    # match a naive (now - start) if you added/removed holdings meanwhile.
    if abs(perf["net_contribution"]) > 0.005:
        msg += f"\n_Excludes {fmt_money(perf['net_contribution'], currency, privacy, show_sign=True)} added/removed since then_"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /week — portfolio value change over the trailing 7 days"""
    if not await check_user(update):
        return
    await _cmd_period_performance(update, 7, "week")

async def cmd_month(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /month — portfolio value change over the trailing 30 days"""
    if not await check_user(update):
        return
    await _cmd_period_performance(update, 30, "month")

async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /export — dump holdings as /add commands you can paste back in to restore them"""
    if not await check_user(update):
        return

    holdings = get_all_holdings()
    if not holdings:
        await update.message.reply_text("📭 Portfolio is empty")
        return

    lines = [f"/add {h['symbol']} {format_shares(h['shares'])} {h['avg_cost']}" for h in holdings]

    await update.message.reply_text(
        "📤 Backup below. Copy the next message and paste it back in any time "
        "(even all at once) to restore these holdings."
    )
    # Sent with no formatting so a straight copy-paste back in works unmodified
    await update.message.reply_text("\n".join(lines))

async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /settings — combined view of everything configurable via /privacy, /reportstyle, /settime"""
    if not await check_user(update):
        return

    privacy = get_setting("privacy_mode", "0") == "1"
    report_style = get_setting("report_style", "full")

    if ai_brief_configured():
        ai_status = f"configured ({ai_brief_key_preview()})"
    else:
        ai_status = "not set"

    msg = (
        "⚙️ *Current Settings*\n\n"
        f"Privacy mode: {'ON' if privacy else 'OFF'} (/privacy)\n"
        f"Report style: {report_style} (/reportstyle)\n"
        "Daily report: see /schedule for time & days (/settime to change)\n"
        f"IBKR reconciliation: {'configured' if ibkr_configured() else 'not set'}\n"
        f"AI brief (ANTHROPIC_API_KEY): {ai_status}\n\n"
        "ℹ️ *Notes*\n"
        "• 'Today' change is each stock's own-currency move — it excludes FX "
        "shifts. Use /week or /month for FX-inclusive tracking.\n"
        "• Cost basis is marked to today's FX rate, so it can drift overnight "
        "from currency moves alone (this cancels out in Gain)."
    )
    await update.message.reply_text(msg, parse_mode="Markdown")

def _to_sgt(market_tz_name, hour, minute):
    """Convert a market-local HH:MM to today's equivalent SGT time (DST-correct)."""
    market_now = datetime.now(pytz.timezone(market_tz_name))
    dt = market_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return dt.astimezone(pytz.timezone(TIMEZONE)).strftime("%H:%M")

async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /schedule — show all time-based notification times (daily report + market open/close)"""
    if not await check_user(update):
        return

    report_time = get_setting("daily_report_time", DAILY_REPORT_TIME)
    report_days = daily_report_day_of_week(report_time).replace("-", "–").title()
    held_currencies = {(h.get("currency") or "USD") for h in get_all_holdings()}

    lines = [
        "📅 *Notification Schedule*", "",
        f"Daily report: {report_time} {TIMEZONE} ({report_days})",
        f"Weekly digest: Sat {WEEKLY_DIGEST_TIME} {TIMEZONE}", "",
    ]

    for market in MARKETS.values():
        tz = market["timezone"]
        oh, om = market["open"]
        ch, cm = market["close"]
        held = "" if market["currency"] in held_currencies else " — none held, muted"
        lines.append(f"*{market['label']}*{held}")
        if tz == TIMEZONE:
            lines.append(f"  Open {oh:02d}:{om:02d} · Close {ch:02d}:{cm:02d} SGT")
        else:
            lines.append(f"  Open {oh:02d}:{om:02d} → {_to_sgt(tz, oh, om)} SGT")
            lines.append(f"  Close {ch:02d}:{cm:02d} → {_to_sgt(tz, ch, cm)} SGT")
        lines.append("")

    if ibkr_configured():
        lines.append("*IBKR Reconciliation*")
        for market in MARKETS.values():
            ch, cm = market["close"]
            offset_total = (ch * 60 + cm + 10) % (24 * 60)
            oh, om = divmod(offset_total, 60)
            tz = market["timezone"]
            when = f"{oh:02d}:{om:02d} SGT" if tz == TIMEZONE else f"{_to_sgt(tz, oh, om)} SGT"
            lines.append(f"  ~{when} (10 min after {market['label']} close)")
        lines.append(
            f"  {IBKR_RECONCILE_CATCHUP_TIME} SGT (catch-up — IBKR's own EOD data "
            "often isn't ready right after close)"
        )
        last_synced = get_last_reconciled_at()
        lines.append(f"  Last synced: {last_synced if last_synced else 'never yet'}")
        lines.append("")

    lines.append("_Market pings & reconciliation: Mon-Fri. US jobs skip NYSE holidays and follow half-day early closes (1pm ET). Daily report days shown above. Market pings fire only for markets you hold._")
    lines.append("_(Price alerts are checked every 15 min while their market is open — see /alerts.)_")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def cmd_privacy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /privacy, /privacy on, /privacy off"""
    if not await check_user(update):
        return

    parts = update.message.text.split()

    if len(parts) == 1:
        current = get_setting("privacy_mode", "0") == "1"
        await update.message.reply_text(
            f"🔒 Privacy mode is currently {'ON' if current else 'OFF'}\n\n"
            f"Use /privacy on or /privacy off to change it."
        )
        return

    arg = parts[1].lower()
    if arg not in ("on", "off"):
        await update.message.reply_text("❌ Usage: /privacy on|off")
        return

    set_setting("privacy_mode", "1" if arg == "on" else "0")
    await update.message.reply_text(f"✅ Privacy mode {'enabled' if arg == 'on' else 'disabled'}")

async def cmd_reportstyle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /reportstyle, /reportstyle compact, /reportstyle full"""
    if not await check_user(update):
        return

    parts = update.message.text.split()

    if len(parts) == 1:
        current = get_setting("report_style", "full")
        await update.message.reply_text(
            f"📄 Report style is currently *{current}*\n\n"
            f"/reportstyle full — summary + full holdings table\n"
            f"/reportstyle compact — summary only, no per-holding table",
            parse_mode="Markdown"
        )
        return

    arg = parts[1].lower()
    if arg not in ("compact", "full"):
        await update.message.reply_text("❌ Usage: /reportstyle compact|full")
        return

    set_setting("report_style", arg)
    await update.message.reply_text(f"✅ Report style set to {arg}")

async def cmd_settime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /settime HH:MM — change the daily report time (24h, Asia/Singapore), effective immediately"""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2 or ":" not in parts[1]:
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /settime HH:MM (24-hour, Asia/Singapore)\n"
            "Example: /settime 21:00"
        )
        return

    try:
        hour_str, minute_str = parts[1].split(":")
        hour, minute = int(hour_str), int(minute_str)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Invalid time — use HH:MM in 24-hour format, e.g. 21:00")
        return

    time_str = f"{hour:02d}:{minute:02d}"
    set_setting("daily_report_time", time_str)

    scheduler = context.application.bot_data.get("scheduler")
    if scheduler:
        scheduler.reschedule_job(
            "daily_report",
            trigger=CronTrigger(hour=hour, minute=minute, day_of_week=daily_report_day_of_week(time_str), timezone=pytz.timezone(TIMEZONE)),
        )
        await update.message.reply_text(f"✅ Daily report time set to {time_str} {TIMEZONE} — effective immediately")
    else:
        await update.message.reply_text(f"✅ Daily report time saved as {time_str} {TIMEZONE} — takes effect after next restart")

def _set_price_alert(symbol, direction, threshold):
    """Create the alert, or edit the existing active one for the same
    symbol+direction in place (no duplicate). Returns the reply text."""
    currency = get_currency_for_symbol(symbol)
    existing = find_active_alert(symbol, direction)
    if existing:
        if update_alert_threshold(existing["id"], threshold):
            return (
                f"✅ Alert #{existing['id']} updated: {symbol} {direction} "
                f"{fmt_money(threshold, currency)} (was {fmt_money(existing['threshold'], currency)})"
            )
        return "❌ Error updating alert"
    alert_id = create_alert(symbol, direction, threshold)
    if alert_id:
        return f"✅ Alert #{alert_id} set: {symbol} {direction} {fmt_money(threshold, currency)}"
    return "❌ Error creating alert"

async def _alert_suggestions(update, symbol):
    status = await update.message.reply_text(f"🔄 Finding alert levels for {symbol}...")
    try:
        msg, keyboard = await _levels_reply(symbol)
        if keyboard:
            msg += "\n\nTap a level to set an alert, or use /alert SYMBOL above|below PRICE."
        await update.message.reply_text(msg, parse_mode=_levels_parse_mode(msg), reply_markup=keyboard)
    except Exception as e:
        logger.error(f"Error in /alert {symbol} suggestions: {e}")
        await update.message.reply_text(f"❌ Couldn't compute alert levels for {symbol}: {e}")
    finally:
        await _delete_quietly(status)

async def cmd_alert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /alert SYMBOL above|below THRESHOLD, or /alert SYMBOL alone to
    get one-tap suggestions at its support/resistance levels."""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) == 2:
        await _alert_suggestions(update, parts[1].upper())
        return

    try:
        if len(parts) != 4 or parts[2].lower() not in ("above", "below"):
            await update.message.reply_text(
                "❌ Invalid format\n\n"
                "Usage: /alert SYMBOL above|below THRESHOLD\n"
                "Example: /alert AAPL above 200\n\n"
                "Or /alert AAPL for suggested levels"
            )
            return

        symbol = parts[1].upper()
        direction = parts[2].lower()
        threshold = float(parts[3])

        if not await asyncio.to_thread(validate_symbol, symbol):
            await update.message.reply_text(f"❌ Invalid ticker: {symbol}")
            return

        await update.message.reply_text(_set_price_alert(symbol, direction, threshold))

    except ValueError:
        await update.message.reply_text("❌ Threshold must be a number")
    except Exception as e:
        logger.error(f"Error in /alert: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def cmd_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /alerts — list active alerts with current price and distance to trigger"""
    if not await check_user(update):
        return

    alerts = get_active_alerts()
    if not alerts:
        await update.message.reply_text("📭 No active alerts")
        return

    msg = "🔔 *Active Alerts*\n\n"
    for a in alerts:
        currency = get_currency_for_symbol(a["symbol"])

        if a["direction"] == "near_support":
            line = f"#{a['id']}: {a['symbol']} near support (within {a['threshold']:.1f}%)"
            # Resolve the same way alerts._check_support_alert() actually
            # evaluates the trigger — a live price, and a manual ST/MT
            # override (set via /watch SYMBOL ST MT) if this symbol has one —
            # rather than the auto-computed level off yesterday's close,
            # which can disagree with what will actually fire.
            price_data = await asyncio.to_thread(get_price, a["symbol"])
            current_price = price_data["price"] if price_data and price_data.get("price") else None
            entry = get_watchlist_entry(a["symbol"])
            manual_st = entry.get("manual_st_support") if entry else None
            manual_mt = entry.get("manual_mt_support") if entry else None
            data = await asyncio.to_thread(resolve_support_levels, a["symbol"], current_price, manual_st, manual_mt)
            if data:
                dists = [sl["distance_pct"] for sl in (data["short_term"], data["mid_term"]) if sl]
                if dists:
                    line += f" — currently {min(dists):.1f}% away"
        else:
            line = f"#{a['id']}: {a['symbol']} {a['direction']} {fmt_money(a['threshold'], currency)}"
            price_data = await asyncio.to_thread(get_price, a["symbol"])
            if price_data and price_data["price"]:
                price = price_data["price"]
                gap_pct = abs(price - a["threshold"]) / price * 100 if price else 0
                line += f" — currently {fmt_money(price, currency)}, {gap_pct:.1f}% away"

        msg += line + "\n"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def cmd_unalert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /unalert ID — cancel an active alert"""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text("❌ Usage: /unalert ID\nSee active alert IDs with /alerts")
        return

    try:
        alert_id = int(parts[1])
    except ValueError:
        await update.message.reply_text("❌ ID must be a number")
        return

    if deactivate_alert(alert_id):
        await update.message.reply_text(f"✅ Cancelled alert #{alert_id}")
    else:
        await update.message.reply_text(f"❌ Alert #{alert_id} not found or already inactive")

async def cmd_alertsupport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /alertsupport SYMBOL [PCT] — notify when price comes within PCT%
    of a short- or mid-term support level (default 5%)"""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) not in (2, 3):
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /alertsupport SYMBOL [PCT]\n"
            "Example: /alertsupport AAPL 5  (default 5%)"
        )
        return

    try:
        symbol = parts[1].upper()
        pct = float(parts[2]) if len(parts) == 3 else 5.0
        if pct <= 0:
            await update.message.reply_text("❌ Percent must be > 0")
            return

        if not await asyncio.to_thread(validate_symbol, symbol):
            await update.message.reply_text(f"❌ Invalid ticker: {symbol}")
            return

        # If an active support alert already exists for this symbol, edit its
        # percent in place instead of creating a duplicate
        existing = find_active_alert(symbol, "near_support")
        if existing:
            if update_alert_threshold(existing["id"], pct):
                await update.message.reply_text(
                    f"✅ Alert #{existing['id']} updated: {symbol} within {pct:.1f}% of support "
                    f"(was {existing['threshold']:.1f}%)"
                )
            else:
                await update.message.reply_text("❌ Error updating alert")
            return

        alert_id = create_alert(symbol, "near_support", pct)
        if alert_id:
            await update.message.reply_text(f"✅ Alert #{alert_id} set: {symbol} within {pct:.1f}% of support")
        else:
            await update.message.reply_text("❌ Error creating alert")

    except ValueError:
        await update.message.reply_text("❌ Percent must be a number")
    except Exception as e:
        logger.error(f"Error in /alertsupport: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

def _support_rows(watchlist_rows):
    """Resolve support levels for many watchlist entries concurrently and
    shape them into rows ready for support.format_support_table(). Fetches a
    live quote first (concurrently) so PRICE/%CHG reflect today rather than
    yesterday's close, and ST/MT are resolved against that same live price;
    falls back to the history-derived price if the quote fetch fails. A
    symbol with no data at all still gets a row (current_price=None),
    rendered as a friendly 'n/a' row rather than dropped from the table.

    watchlist_rows: list of dicts as returned by get_watchlist() — a row's
    own manual_st_support/manual_mt_support (set via /watch SYMBOL ST MT)
    wins over the auto-computed level for that horizon."""
    symbols = [w["symbol"] for w in watchlist_rows]
    quotes = get_prices_bulk(symbols)
    price_by_symbol = {s: (q["price"] if q and q.get("price") else None) for s, q in quotes.items()}
    change_by_symbol = {s: (q["change_pct"] if q and q.get("change_pct") is not None else None) for s, q in quotes.items()}

    results = resolve_support_levels_bulk(
        (w["symbol"], price_by_symbol.get(w["symbol"]), w.get("manual_st_support"), w.get("manual_mt_support"))
        for w in watchlist_rows
    )
    rows = []
    for w in watchlist_rows:
        s = w["symbol"]
        data = results.get(s)
        current_price = price_by_symbol.get(s)
        if current_price is None and data:
            current_price = data["current_price"]  # history-derived fallback (yesterday's close)
        rows.append({
            "symbol": s,
            "currency": get_currency_for_symbol(s),
            "current_price": current_price,
            "daily_change_%": change_by_symbol.get(s),
            "short_term": data["short_term"] if data else None,
            "mid_term": data["mid_term"] if data else None,
        })
    return rows

async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /watch SYMBOL [ST MT] — track a stock's support levels, without
    holding it. With no numbers, ST/MT are auto-computed from swing points
    and moving averages and keep recalculating as price history moves. Give
    ST and MT prices to pin them to your own numbers instead — re-running
    /watch on an already-watched symbol updates its manual levels, and
    /watch SYMBOL auto clears them back to auto-compute."""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) not in (2, 3, 4):
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /watch SYMBOL [ST MT]\n"
            "Example: /watch AAPL — auto-computed support levels\n"
            "Example: /watch AAPL 182 168 — pin ST/MT to your own prices\n"
            "Example: /watch AAPL auto — clear manual levels, back to auto-compute"
        )
        return

    symbol = parts[1].upper()

    manual_st = manual_mt = None
    clearing = False
    if len(parts) == 3:
        if parts[2].lower() != "auto":
            await update.message.reply_text(
                "❌ Give both ST and MT together, e.g. /watch AAPL 182 168\n"
                "(or /watch AAPL auto to clear manual levels)"
            )
            return
        clearing = True
    elif len(parts) == 4:
        try:
            manual_st = float(parts[2])
            manual_mt = float(parts[3])
        except ValueError:
            await update.message.reply_text("❌ ST and MT must be numbers")
            return
        if manual_st <= 0 or manual_mt <= 0:
            await update.message.reply_text("❌ ST and MT must be positive")
            return

    status = await update.message.reply_text(f"🔍 Validating {symbol}...")
    if not await asyncio.to_thread(validate_symbol, symbol):
        await update.message.reply_text(f"❌ Invalid ticker: {symbol}")
        await _delete_quietly(status)
        return

    already_watched = is_watched(symbol)
    add_to_watchlist(symbol)  # no-op if already there

    if clearing:
        set_watchlist_support(symbol, None, None)
        await update.message.reply_text(f"👁️ {symbol} — back to auto-computed support levels")
    elif manual_st is not None:
        set_watchlist_support(symbol, manual_st, manual_mt)
        currency = get_currency_for_symbol(symbol)
        await update.message.reply_text(
            f"👁️ {symbol} — support levels set: "
            f"ST {fmt_money(manual_st, currency)}, MT {fmt_money(manual_mt, currency)}"
        )
    elif already_watched:
        await update.message.reply_text(f"ℹ️ {symbol} is already on your watchlist")
    else:
        await update.message.reply_text(f"👁️ Added {symbol} to your watchlist")
    await _delete_quietly(status)

async def cmd_unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /unwatch SYMBOL — stop tracking a watchlist stock"""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text("❌ Usage: /unwatch SYMBOL\nSee your watchlist with /watchlist")
        return

    symbol = parts[1].upper()
    if remove_from_watchlist(symbol):
        await update.message.reply_text(f"✅ Removed {symbol} from your watchlist")
    else:
        await update.message.reply_text(f"❌ {symbol} is not on your watchlist")

async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /watchlist — list watched stocks with their support levels"""
    if not await check_user(update):
        return

    watched = get_watchlist()
    if not watched:
        await update.message.reply_text(
            "📭 Watchlist is empty. Use /watch SYMBOL to track a stock's support levels "
            "(or /watch SYMBOL ST MT to pin your own)."
        )
        return

    status = await update.message.reply_text("🔄 Computing support levels...")
    rows = await asyncio.to_thread(_support_rows, watched)
    msg = (
        "👁️ *Watchlist — Support Levels*\n"
        f"```\n{format_support_table(rows, fmt_money)}\n```\n"
        "_ST=short-term · MT=mid-term support (below price)_"
    )
    flag_line = format_near_support_line(near_support_flags(rows))
    if flag_line:
        msg += "\n" + flag_line
    await _reply_chunked(update, msg, parse_mode="Markdown")
    await _delete_quietly(status)

def alert_suggestion_keyboard(symbol, support_data, resistance_data):
    """One-tap alert buttons at the computed levels: below each support, above
    short-term resistance. Callback data is self-contained (no server-side
    state), so the buttons keep working after a restart."""
    currency = get_currency_for_symbol(symbol)
    options = []
    for label, data, key, direction in (
        ("ST support", support_data, "short_term", "below"),
        ("MT support", support_data, "mid_term", "below"),
        ("ST resistance", resistance_data, "short_term", "above"),
    ):
        level = (data or {}).get(key)
        if level and level["level"] > 0:
            # 2dp for normal prices; 4 significant digits below $1 so a
            # sub-cent level doesn't round to a 0.0 threshold.
            sub_dollar = level["level"] < 1
            price = float(f"{level['level']:.4g}") if sub_dollar else round(level["level"], 2)
            options.append(InlineKeyboardButton(
                f"🔔 {direction.capitalize()} {fmt_money(price, currency, decimals=4 if sub_dollar else 2)} ({label})",
                callback_data=f"alert:{symbol}:{direction}:{price}",
            ))
    if not options:
        return None
    return InlineKeyboardMarkup([[button] for button in options])

def _levels_parse_mode(msg):
    """_levels_reply's error text is plain (it echoes user input); the levels message is Markdown."""
    return None if msg.startswith("❌") else "Markdown"

async def _levels_reply(symbol):
    """(message, keyboard) with support & resistance for `symbol`, or
    (error message, None) if neither can be computed."""
    currency = get_currency_for_symbol(symbol)
    price_data = await asyncio.to_thread(get_price, symbol)
    current_price = price_data["price"] if price_data and price_data.get("price") else None
    entry = get_watchlist_entry(symbol)
    manual_st = entry.get("manual_st_support") if entry else None
    manual_mt = entry.get("manual_mt_support") if entry else None
    support_data = await asyncio.to_thread(resolve_support_levels, symbol, current_price, manual_st, manual_mt)
    # Resistance has no manual-override path — it's never been settable via
    # /watch the way support is.
    resistance_data = await asyncio.to_thread(compute_resistance_levels, symbol, current_price)
    if not support_data and not resistance_data:
        return f"❌ Couldn't compute support/resistance for {symbol} — not enough price history or invalid ticker.", None

    display_price = (support_data or resistance_data)["current_price"]

    def support_leg(sl):
        if not sl:
            return "n/a (price near its own low)"
        return f"{fmt_money(sl['level'], currency)} (-{sl['distance_pct']:.1f}%) — {sl['basis']}"

    def resistance_leg(sl):
        if not sl:
            return "n/a (price near its own high)"
        return f"{fmt_money(sl['level'], currency)} (+{sl['distance_pct']:.1f}%) — {sl['basis']}"

    msg = f"📉📈 *{symbol} — Support & Resistance*\n\nPrice: {fmt_money(display_price, currency)}\n\n"
    if support_data:
        msg += (
            "*Support*\n"
            f"Short-term: {support_leg(support_data['short_term'])}\n"
            f"Mid-term: {support_leg(support_data['mid_term'])}\n\n"
        )
    if resistance_data:
        msg += (
            "*Resistance*\n"
            f"Short-term: {resistance_leg(resistance_data['short_term'])}\n"
            f"Mid-term: {resistance_leg(resistance_data['mid_term'])}\n\n"
        )
    msg += "_(%) = distance from today's price to that level._"
    return msg, alert_suggestion_keyboard(symbol, support_data, resistance_data)

async def cmd_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /support SYMBOL — support and resistance levels for one stock
    (works for any ticker, not just watchlist ones), with one-tap alert
    buttons. For all your watchlist stocks at once, see /watchlist instead."""
    if not await check_user(update):
        return

    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /support SYMBOL\n"
            "Example: /support AAPL\n\n"
            "For all your watchlist stocks at once, use /watchlist"
        )
        return

    symbol = parts[1].upper()
    status = await update.message.reply_text(f"🔄 Computing support & resistance for {symbol}...")
    msg, keyboard = await _levels_reply(symbol)
    await update.message.reply_text(msg, parse_mode=_levels_parse_mode(msg), reply_markup=keyboard)
    await _delete_quietly(status)

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stateless inline buttons: `levels:SYMBOL` (from the daily report's
    Signals) and `alert:SYMBOL:above|below:PRICE` (alert suggestions)."""
    query = update.callback_query
    if query.from_user.id != TELEGRAM_USER_ID:
        await query.answer("❌ Unauthorized", show_alert=True)
        return
    await query.answer()
    # Reply to the chat directly: query.message can be an inaccessible stub
    # (e.g. the report was deleted), which has no reply_text.
    send = context.bot.send_message
    kind, _, rest = query.data.partition(":")
    try:
        if kind == "levels":
            msg, keyboard = await _levels_reply(rest)
            await send(chat_id=TELEGRAM_USER_ID, text=msg, parse_mode=_levels_parse_mode(msg), reply_markup=keyboard)
        elif kind == "alert":
            symbol, direction, threshold = rest.split(":")
            await send(chat_id=TELEGRAM_USER_ID, text=_set_price_alert(symbol, direction, float(threshold)))
    except Exception as e:
        logger.error(f"Error in button {query.data}: {e}")
        await send(chat_id=TELEGRAM_USER_ID, text=f"❌ Error: {e}")

async def cmd_earnings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /earnings [SYMBOL] — next earnings date + last reported result
    for one stock, or a sweep of holdings + watchlist showing only what's
    upcoming (next 2 weeks) or recently released (last few days)."""
    if not await check_user(update):
        return

    parts = update.message.text.split()

    # /earnings SYMBOL — detailed single-stock view
    if len(parts) == 2:
        symbol = parts[1].upper()
        status = await update.message.reply_text(f"🔄 Checking earnings for {symbol}...")
        currency = get_currency_for_symbol(symbol)
        data = await asyncio.to_thread(fetch_earnings, symbol)
        if not data or (not data["next"] and not data["last"]):
            await update.message.reply_text(f"❌ No earnings data found for {symbol}.")
            await _delete_quietly(status)
            return

        lines = [f"📅 *{symbol} — Earnings*", ""]

        nxt = data["next"]
        if nxt:
            timing = nxt["timing"] or "timing not yet confirmed"
            if nxt["days_until"] == 0:
                # Today's date, not yet confirmed as having happened — could
                # be an already-done BMO release or an AMC still hours away.
                lines.append(f"Next report: today ({timing})")
            else:
                when = nxt["date"].strftime("%a %d %b %Y")
                lines.append(f"Next report: {when} (in {nxt['days_until']} days, {timing})")
        else:
            lines.append("Next report: not scheduled yet")

        lst = data["last"]
        if lst and lst["eps_actual"] is None:
            # Date has passed but the data provider hasn't backfilled actual
            # figures yet — common right after close.
            lines.append(f"Last quarter: reported {lst['days_since']} days ago, results pending")
        elif lst:
            actual_str = fmt_money(lst["eps_actual"], currency)
            if lst["surprise_pct"] is not None and lst["eps_estimate"] is not None:
                est_str = fmt_money(lst["eps_estimate"], currency)
                lines.append(
                    f"Last quarter: EPS {actual_str} vs {est_str} est "
                    f"({lst['surprise_pct']:+.1f}%), reported {lst['days_since']} days ago"
                )
            else:
                lines.append(f"Last quarter: EPS {actual_str}, reported {lst['days_since']} days ago")
        else:
            lines.append("Last quarter: no reported data available")

        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        await _delete_quietly(status)
        return

    if len(parts) != 1:
        await update.message.reply_text(
            "❌ Invalid format\n\n"
            "Usage: /earnings [SYMBOL]\n"
            "Example: /earnings AAPL"
        )
        return

    # /earnings — sweep holdings + watchlist for anything upcoming/recent
    held = [h["symbol"] for h in get_all_holdings()]
    watched = [w["symbol"] for w in get_watchlist()]
    symbols = sorted(set(held) | set(watched))
    if not symbols:
        await update.message.reply_text(
            "📭 Nothing to check. Add holdings with /add or track stocks with /watch."
        )
        return

    status = await update.message.reply_text("🔄 Checking earnings calendar...")
    results = await asyncio.to_thread(fetch_earnings_bulk, symbols)
    upcoming, recent = earnings_flags(results)

    if not upcoming and not recent:
        await update.message.reply_text(
            "📭 Nothing upcoming or recently released for your holdings/watchlist."
        )
        await _delete_quietly(status)
        return

    lines = ["📅 *Earnings Watch — Holdings & Watchlist*", ""]
    if upcoming:
        lines.append(f"_Upcoming (next {UPCOMING_WINDOW_DAYS} days):_")
        for symbol, next_event in upcoming:
            currency = get_currency_for_symbol(symbol)
            lines.append(format_earnings_line(symbol, currency, fmt_money, next_event=next_event))
        lines.append("")
    if recent:
        lines.append("_Recently released:_")
        for symbol, last_event in recent:
            currency = get_currency_for_symbol(symbol)
            lines.append(format_earnings_line(symbol, currency, fmt_money, last_event=last_event))

    await _reply_chunked(update, "\n".join(lines), parse_mode="Markdown")
    await _delete_quietly(status)

async def cmd_reconcile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /reconcile — manually trigger the IBKR holdings reconciliation
    that otherwise runs automatically 10 min after each market close."""
    if not await check_user(update):
        return

    if not ibkr_configured():
        await update.message.reply_text(
            "❌ IBKR reconciliation isn't configured — set IBKR_FLEX_TOKEN and "
            "IBKR_FLEX_QUERY_ID to enable it."
        )
        return

    status = await update.message.reply_text("🔄 Fetching IBKR Flex report...")
    try:
        await run_reconciliation(notify_if_unchanged=True)
    except Exception as e:
        logger.error(f"Error in /reconcile: {e}")
        await update.message.reply_text(f"❌ Error: {e}")
    finally:
        await _delete_quietly(status)

async def cmd_brief(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /brief — on-demand AI market brief (same content as the AI
    Market Brief section of the daily report), for checking mid-day without
    waiting for the scheduled report."""
    if not await check_user(update):
        return

    if not ai_brief_configured():
        await update.message.reply_text(
            "❌ AI brief isn't configured — set ANTHROPIC_API_KEY to enable it."
        )
        return

    metrics = await asyncio.to_thread(calculate_portfolio_metrics, save_snapshot=False)
    watched = [w["symbol"] for w in get_watchlist()]
    if not metrics["holdings"] and not watched:
        await update.message.reply_text("📭 Nothing to brief — add holdings or watch a stock first.")
        return

    status = await update.message.reply_text("🔄 Researching market news (this can take a minute)...")
    brief = await asyncio.to_thread(generate_market_brief, metrics["holdings"], watched)
    if not brief:
        await update.message.reply_text("❌ Couldn't generate a brief right now — try again shortly.")
        await _delete_quietly(status)
        return

    await _reply_chunked(update, f"🌐 *AI Market Brief*\n\n{brief}", parse_mode="Markdown")
    await _delete_quietly(status)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help"""
    if not await check_user(update):
        return

    help_text = """
*📊 Stock Portfolio Bot Commands*

*— Portfolio —*
/add SYMBOL SHARES AVG_COST — add, or merge into an existing holding
  e.g. /add ECHO 50 12.50 (SG stocks: /add D05.SI 100 30.00)
/update SYMBOL SHARES AVG_COST — overwrite a holding (asks to confirm)
/remove SYMBOL — delete a holding (asks to confirm)
/clear — delete everything (asks to confirm)
/list or /portfolio — current holdings with P&L
/export — backup as pasteable /add commands

*— Performance —*
/sync — manually trigger the daily report
/week / /month — value change over the trailing 7/30 days
(you'll also get a ping at each market's open/close — US and/or SG,
whichever you actually hold)

*— Support & Resistance —*
/support SYMBOL — short & mid-term support and resistance for one stock
  (any ticker)
/watch SYMBOL — track a stock's support levels without holding it
/unwatch SYMBOL — stop tracking a watchlist stock
/watchlist — all your watched stocks' support levels at a glance

*— Earnings —*
/earnings [SYMBOL] — next earnings date + last result for one stock
  (no symbol = holdings + watchlist, upcoming 14 days or reported last 3 days)

*— IBKR Reconciliation —*
/reconcile — manually sync holdings from IBKR (normally runs automatically
  ~10 min after each market close; requires IBKR_FLEX_TOKEN + QUERY_ID)

*— AI Market Brief —*
/brief — on-demand overnight & company news for holdings/watchlist, via
  Claude + web search (requires ANTHROPIC_API_KEY)

*— Alerts —*
/alert SYMBOL above|below THRESHOLD — notify me when a price crosses a level
  (re-running this on the same symbol+direction edits the threshold in place)
/alert SYMBOL — suggested alert levels at support/resistance (tap to set)
/alertsupport SYMBOL [PCT] — notify when price comes within PCT% of support
  (default 5%; re-running on the same symbol edits the percent in place)
/alerts — list active alerts
/unalert ID — cancel an alert

*— Settings —*
/settings — see all current settings at a glance
/schedule — when the daily report & market pings fire
/privacy [on|off] — mask $ amounts (percentages still shown)
/reportstyle [full|compact] — full holdings table, or summary only
/settime HH:MM — change daily report time (24h, Asia/Singapore)

/help — show this message
"""
    await update.message.reply_text(help_text, parse_mode="Markdown")

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start"""
    if not await check_user(update):
        return

    msg = "👋 Stock portfolio bot ready!\n\nType /help for commands"
    await update.message.reply_text(msg)

async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Fallback for any /command that doesn't match a registered handler.
    Must be registered last (see main.py) so real commands take priority.
    Telegram's own autocomplete (registered via BOT_COMMANDS in main.py)
    catches most typos before send; this is the safety net for whatever
    gets sent anyway — e.g. an old /command from before a rename, or one
    sent without waiting for the autocomplete popup."""
    if not await check_user(update):
        return

    attempted = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    suggestion = _suggest_command(attempted)
    if suggestion:
        await update.message.reply_text(f"❓ I don't know /{attempted} — did you mean /{suggestion}?")
    else:
        await update.message.reply_text(
            "❓ Sorry, I don't know that command. Use /help to see what I can do."
        )
