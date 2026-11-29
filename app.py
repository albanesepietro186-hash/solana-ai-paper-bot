
import streamlit as st
import requests
import sqlite3
import threading
import time
import pandas as pd
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager

# ============================================================
# CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Solana Paper Trading Bot",
    page_icon="🪙",
    layout="wide"
)

DB_FILE = "/tmp/solana_paper_bot.db"

DEFAULT_SETTINGS = {
    "starting_balance": 1000.0,
    "trade_amount": 50.0,
    "max_positions": 2,
    "take_profit": 20.0,
    "stop_loss": 10.0,
    "daily_loss_limit": 30.0,
    "cooldown_hours": 24,
    "min_liquidity": 20000.0,
    "min_volume": 3000.0,
    "min_transactions": 5,
    "min_buy_ratio": 50.0,
    "min_score": 50,
    "max_price_change": 15.0,
    "min_price_change": -10.0,
    "scan_interval": 30,
    "fee_percent": 0.1,
    "slippage_percent": 1.0,
}

DEX_HEADERS = {
    "User-Agent": "Mozilla/5.0"
}

# ============================================================
# DATABASE
# ============================================================

@contextmanager
def db_connection():
    conn = sqlite3.connect(
        DB_FILE,
        timeout=30,
        check_same_thread=False
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_missing_columns(conn, table, columns):
    existing = {
        row["name"]
        for row in conn.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }

    for column, definition in columns.items():
        if column not in existing:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
            )


def init_db():
    with db_connection() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY,
                cash REAL DEFAULT 1000
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_meta (
                id INTEGER PRIMARY KEY,
                starting_balance REAL DEFAULT 1000
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                token_address TEXT PRIMARY KEY,
                symbol TEXT,
                name TEXT,
                entry_price REAL,
                amount_usd REAL,
                token_amount REAL,
                opened_at TEXT,
                peak_price REAL,
                score INTEGER,
                liquidity REAL,
                volume REAL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                side TEXT,
                token_address TEXT,
                symbol TEXT,
                price REAL,
                amount_usd REAL,
                pnl REAL,
                reason TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cooldowns (
                token_address TEXT PRIMARY KEY,
                last_trade TEXT
            )
        """)

        add_missing_columns(conn, "account", {
            "cash": "REAL DEFAULT 1000"
        })

        add_missing_columns(conn, "account_meta", {
            "starting_balance": "REAL DEFAULT 1000"
        })

        add_missing_columns(conn, "positions", {
            "token_address": "TEXT",
            "symbol": "TEXT",
            "name": "TEXT",
            "entry_price": "REAL DEFAULT 0",
            "amount_usd": "REAL DEFAULT 0",
            "token_amount": "REAL DEFAULT 0",
            "opened_at": "TEXT",
            "peak_price": "REAL DEFAULT 0",
            "score": "INTEGER DEFAULT 0",
            "liquidity": "REAL DEFAULT 0",
            "volume": "REAL DEFAULT 0"
        })

        add_missing_columns(conn, "trades", {
            "timestamp": "TEXT",
            "side": "TEXT",
            "token_address": "TEXT",
            "symbol": "TEXT",
            "price": "REAL DEFAULT 0",
            "amount_usd": "REAL DEFAULT 0",
            "pnl": "REAL DEFAULT 0",
            "reason": "TEXT"
        })

        add_missing_columns(conn, "cooldowns", {
            "token_address": "TEXT",
            "last_trade": "TEXT"
        })

        account = conn.execute(
            "SELECT * FROM account WHERE id = 1"
        ).fetchone()

        if account is None:
            conn.execute(
                "INSERT INTO account (id, cash) VALUES (1, ?)",
                (DEFAULT_SETTINGS["starting_balance"],)
            )

        meta = conn.execute(
            "SELECT * FROM account_meta WHERE id = 1"
        ).fetchone()

        if meta is None:
            conn.execute(
                "INSERT INTO account_meta (id, starting_balance) VALUES (1, ?)",
                (DEFAULT_SETTINGS["starting_balance"],)
            )


init_db()

# ============================================================
# GENERAL HELPERS
# ============================================================

def now_utc():
    return datetime.now(timezone.utc)


def now_string():
    return now_utc().isoformat()


def safe_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (ValueError, TypeError):
        return default


def get_cash():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT cash FROM account WHERE id = 1"
        ).fetchone()

        return safe_float(row["cash"]) if row else 0.0


def get_starting_balance():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT starting_balance FROM account_meta WHERE id = 1"
        ).fetchone()

        return safe_float(row["starting_balance"]) if row else 1000.0


def get_positions():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()

        return [dict(row) for row in rows]


def get_trades(limit=200):
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()

        return [dict(row) for row in rows]


def get_daily_realized_pnl():
    today = now_utc().date().isoformat()

    with db_connection() as conn:
        rows = conn.execute("""
            SELECT pnl
            FROM trades
            WHERE side = 'SELL'
              AND timestamp LIKE ?
        """, (today + "%",)).fetchall()

    return sum(safe_float(row["pnl"]) for row in rows)


def get_cooldown_time(address):
    with db_connection() as conn:
        row = conn.execute(
            "SELECT last_trade FROM cooldowns WHERE token_address = ?",
            (address,)
        ).fetchone()

    if not row or not row["last_trade"]:
        return None

    try:
        return datetime.fromisoformat(row["last_trade"])
    except Exception:
        return None


def is_in_cooldown(address, hours):
    last_trade = get_cooldown_time(address)

    if last_trade is None:
        return False

    if last_trade.tzinfo is None:
        last_trade = last_trade.replace(tzinfo=timezone.utc)

    return now_utc() - last_trade < timedelta(hours=hours)


# ============================================================
# DEXSCREENER DATA
# ============================================================

def fetch_json(url):
    try:
        response = requests.get(
            url,
            headers=DEX_HEADERS,
            timeout=10
        )

        if response.status_code != 200:
            return None

        return response.json()

    except Exception:
        return None


def discover_tokens():
    addresses = set()

    endpoints = [
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1",
    ]

    for endpoint in endpoints:
        data = fetch_json(endpoint)

        if not isinstance(data, list):
            continue

        for item in data:
            if not isinstance(item, dict):
                continue

            if item.get("chainId") != "solana":
                continue

            address = item.get("tokenAddress")

            if address:
                addresses.add(address)

    return list(addresses)[:60]


def get_token_pair(address):
    data = fetch_json(
        f"https://api.dexscreener.com/token-pairs/v1/solana/{address}"
    )

    if not isinstance(data, list) or not data:
        return None

    valid_pairs = []

    for pair in data:
        if not isinstance(pair, dict):
            continue

        if pair.get("chainId") != "solana":
            continue

        liquidity = safe_float(
            (pair.get("liquidity") or {}).get("usd")
        )

        valid_pairs.append((liquidity, pair))

    if not valid_pairs:
        return None

    valid_pairs.sort(
        key=lambda item: item[0],
        reverse=True
    )

    return valid_pairs[0][1]


def parse_token(address, pair):
    if not pair:
        return None

    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}

    base_address = base.get("address", "")

    if base_address.lower() == address.lower():
        token = base
    else:
        token = quote

    txns = pair.get("txns") or {}
    m5 = txns.get("m5") or {}

    buys = safe_float(m5.get("buys"))
    sells = safe_float(m5.get("sells"))
    transactions = buys + sells

    volume = pair.get("volume") or {}
    liquidity = pair.get("liquidity") or {}
    price_change = pair.get("priceChange") or {}

    price = safe_float(pair.get("priceUsd"))

    if price <= 0:
        return None

    buy_ratio = (
        (buys / transactions) * 100
        if transactions > 0
        else 0
    )

    return {
        "address": address,
        "symbol": token.get("symbol") or "UNKNOWN",
        "name": token.get("name") or "Unknown",
        "price": price,
        "liquidity": safe_float(liquidity.get("usd")),
        "volume": safe_float(volume.get("m5")),
        "buys": int(buys),
        "sells": int(sells),
        "transactions": int(transactions),
        "buy_ratio": buy_ratio,
        "price_change": safe_float(price_change.get("m5")),
        "pair_url": pair.get("url", ""),
    }


# ============================================================
# TOKEN SCORING
# ============================================================

def score_token(token):
    score = 0

    liquidity = token["liquidity"]
    volume = token["volume"]
    transactions = token["transactions"]
    buy_ratio = token["buy_ratio"]
    price_change = token["price_change"]

    # Liquidity: up to 30 points
    score += min(30, (liquidity / 100000) * 30)

    # 5-minute volume: up to 25 points
    score += min(25, (volume / 25000) * 25)

    # Transactions: up to 20 points
    score += min(20, (transactions / 50) * 20)

    # Buy ratio: up to 15 points
    score += min(15, (buy_ratio / 70) * 15)

    # Price movement: up to 10 points
    if price_change >= 0:
        score += min(10, price_change)

    return max(0, min(100, int(round(score))))


def rejection_reasons(token, score, settings):
    reasons = []

    if token["liquidity"] < settings["min_liquidity"]:
        reasons.append(
            f"Liquidity ${token['liquidity']:,.0f} below "
            f"${settings['min_liquidity']:,.0f}"
        )

    if token["volume"] < settings["min_volume"]:
        reasons.append(
            f"5m volume ${token['volume']:,.0f} below "
            f"${settings['min_volume']:,.0f}"
        )

    if token["transactions"] < settings["min_transactions"]:
        reasons.append(
            f"Transactions {token['transactions']} below "
            f"{settings['min_transactions']}"
        )

    if token["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append(
            f"Buy ratio {token['buy_ratio']:.1f}% below "
            f"{settings['min_buy_ratio']:.1f}%"
        )

    if token["price_change"] > settings["max_price_change"]:
        reasons.append(
            f"5m price increase {token['price_change']:.1f}% too high"
        )

    if token["price_change"] < settings["min_price_change"]:
        reasons.append(
            f"5m price decrease {token['price_change']:.1f}% too low"
        )

    # This is a REAL purchase filter.
    if score < settings["min_score"]:
        reasons.append(
            f"Display Score {score}/100 is below "
            f"the minimum {settings['min_score']}/100"
        )

    return reasons


# ============================================================
# PAPER TRADING
# ============================================================

def paper_buy(token, settings):
    address = token["address"]

    if is_in_cooldown(address, settings["cooldown_hours"]):
        return False, "Token is in cooldown"

    positions = get_positions()

    if any(p["token_address"] == address for p in positions):
        return False, "Already holding this token"

    if len(positions) >= settings["max_positions"]:
        return False, "Maximum open positions reached"

    cash = get_cash()
    amount = settings["trade_amount"]

    if cash < amount:
        return False, "Not enough virtual cash"

    fee = settings["fee_percent"] / 100
    slippage = settings["slippage_percent"] / 100

    effective_entry = token["price"] * (1 + slippage + fee)

    if effective_entry <= 0:
        return False, "Invalid entry price"

    token_amount = amount / effective_entry

    with db_connection() as conn:
        current_cash = conn.execute(
            "SELECT cash FROM account WHERE id = 1"
        ).fetchone()

        current_cash = safe_float(
            current_cash["cash"] if current_cash else 0
        )

        if current_cash < amount:
            return False, "Not enough virtual cash"

        conn.execute(
            "UPDATE account SET cash = cash - ? WHERE id = 1",
            (amount,)
        )

        conn.execute("""
            INSERT INTO positions (
                token_address,
                symbol,
                name,
                entry_price,
                amount_usd,
                token_amount,
                opened_at,
                peak_price,
                score,
                liquidity,
                volume
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            address,
            token["symbol"],
            token["name"],
            effective_entry,
            amount,
            token_amount,
            now_string(),
            token["price"],
            token["score"],
            token["liquidity"],
            token["volume"]
        ))

        conn.execute("""
            INSERT INTO trades (
                timestamp,
                side,
                token_address,
                symbol,
                price,
                amount_usd,
                pnl,
                reason
            )
            VALUES (?, 'BUY', ?, ?, ?, ?, 0, ?)
        """, (
            now_string(),
            address,
            token["symbol"],
            effective_entry,
            amount,
            "Paper buy"
        ))

    return True, "Paper buy successful"


def paper_sell(position, market_price, settings, reason):
    address = position["token_address"]

    if market_price <= 0:
        return False

    slippage = settings["slippage_percent"] / 100
    fee = settings["fee_percent"] / 100

    effective_exit = market_price * (1 - slippage)
    gross_proceeds = position["token_amount"] * effective_exit
    proceeds = gross_proceeds * (1 - fee)

    cost = safe_float(position["amount_usd"])
    pnl = proceeds - cost

    with db_connection() as conn:
        conn.execute(
            "UPDATE account SET cash = cash + ? WHERE id = 1",
            (proceeds,)
        )

        conn.execute(
            "DELETE FROM positions WHERE token_address = ?",
            (address,)
        )

        conn.execute("""
            INSERT INTO trades (
                timestamp,
                side,
                token_address,
                symbol,
                price,
                amount_usd,
                pnl,
                reason
            )
            VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?)
        """, (
            now_string(),
            address,
            position.get("symbol", "UNKNOWN"),
            effective_exit,
            proceeds,
            pnl,
            reason
        ))

        conn.execute("""
            INSERT INTO cooldowns (token_address, last_trade)
            VALUES (?, ?)
            ON CONFLICT(token_address)
            DO UPDATE SET last_trade = excluded.last_trade
        """, (
            address,
            now_string()
        ))

    return True


def get_position_market_value(position, market_price, settings):
    if market_price <= 0:
        return 0.0

    exit_price = market_price * (
        1 - settings["slippage_percent"] / 100
    )

    exit_price *= (
        1 - settings["fee_percent"] / 100
    )

    return position["token_amount"] * exit_price


def update_positions(settings):
    positions = get_positions()
    updates = []

    for position in positions:
        address = position["token_address"]

        pair = get_token_pair(address)

        if not pair:
            updates.append({
                "symbol": position.get("symbol", "UNKNOWN"),
                "status": "Price unavailable"
            })
            continue

        token = parse_token(address, pair)

        if not token:
            continue

        entry = safe_float(position["entry_price"])
        market_price = token["price"]

        if entry <= 0:
            continue

        change = ((market_price / entry) - 1) * 100

        value = get_position_market_value(
            position,
            market_price,
            settings
        )

        pnl = value - position["amount_usd"]

        if market_price > safe_float(position.get("peak_price")):
            with db_connection() as conn:
                conn.execute("""
                    UPDATE positions
                    SET peak_price = ?
                    WHERE token_address = ?
                """, (market_price, address))

        if change >= settings["take_profit"]:
            paper_sell(
                position,
                market_price,
                settings,
                "Take profit"
            )

            updates.append({
                "symbol": position["symbol"],
                "status": f"Sold at take profit (+{change:.2f}%)"
            })

        elif change <= -settings["stop_loss"]:
            paper_sell(
                position,
                market_price,
                settings,
                "Stop loss"
            )

            updates.append({
                "symbol": position["symbol"],
                "status": f"Sold at stop loss ({change:.2f}%)"
            })

        else:
            updates.append({
                "symbol": position["symbol"],
                "status": f"Open | P/L ${pnl:+.2f}"
            })

    return updates


def daily_loss_hit(settings):
    daily_pnl = get_daily_realized_pnl()

    return daily_pnl <= -abs(settings["daily_loss_limit"])


# ============================================================
# PROFIT AND LOSS
# ============================================================

def calculate_metrics(settings):
    cash = get_cash()
    positions = get_positions()
    trades = get_trades(10000)

    unrealized = 0.0
    position_values = []

    for position in positions:
        pair = get_token_pair(position["token_address"])

        if not pair:
            continue

        token = parse_token(position["token_address"], pair)

        if not token:
            continue

        value = get_position_market_value(
            position,
            token["price"],
            settings
        )

        pnl = value - position["amount_usd"]
        unrealized += pnl

        position_values.append({
            "token_address": position["token_address"],
            "symbol": position.get("symbol", "UNKNOWN"),
            "price": token["price"],
            "value": value,
            "pnl": pnl,
            "change": (
                (token["price"] / position["entry_price"]) - 1
            ) * 100 if position["entry_price"] else 0
        })

    realized = sum(
        safe_float(t.get("pnl"))
        for t in trades
        if t.get("side") == "SELL"
    )

    starting_balance = get_starting_balance()
    equity = cash + sum(
        item["value"] for item in position_values
    )

    total_pnl = equity - starting_balance

    return {
        "cash": cash,
        "realized": realized,
        "unrealized": unrealized,
        "total_pnl": total_pnl,
        "equity": equity,
        "starting_balance": starting_balance,
        "positions": position_values,
        "open_count": len(positions),
    }


# ============================================================
# SCANNER
# ============================================================

def scan_once(settings):
    result = {
        "timestamp": now_string(),
        "found": 0,
        "passed": 0,
        "bought": 0,
        "rejected": 0,
        "rows": [],
        "buys": [],
        "position_updates": [],
        "errors": []
    }

    try:
        result["position_updates"] = update_positions(settings)

        addresses = discover_tokens()
        result["found"] = len(addresses)

        if not addresses:
            result["errors"].append(
                "No Solana token addresses were returned by DexScreener."
            )
            return result

        loss_limit_reached = daily_loss_hit(settings)

        for address in addresses:
            try:
                pair = get_token_pair(address)

                if not pair:
                    continue

                token = parse_token(address, pair)

                if not token:
                    continue

                score = score_token(token)
                token["score"] = score

                reasons = rejection_reasons(
                    token,
                    score,
                    settings
                )

                if loss_limit_reached:
                    reasons.append("Daily loss limit reached")

                if is_in_cooldown(
                    address,
                    settings["cooldown_hours"]
                ):
                    reasons.append("Token is in cooldown")

                if any(
                    p["token_address"] == address
                    for p in get_positions()
                ):
                    reasons.append("Already holding token")

                if not reasons:
                    result["passed"] += 1

                    success, message = paper_buy(
                        token,
                        settings
                    )

                    if success:
                        result["bought"] += 1
                        result["buys"].append(
                            f"{token['symbol']}: {message}"
                        )
                    else:
                        reasons.append(message)

                if reasons:
                    result["rejected"] += 1

                result["rows"].append({
                    "Symbol": token["symbol"],
                    "Price": token["price"],
                    "Liquidity": token["liquidity"],
                    "5m Volume": token["volume"],
                    "Transactions": token["transactions"],
                    "Buy Ratio": round(token["buy_ratio"], 1),
                    "5m Change %": round(token["price_change"], 2),
                    "Display Score": score,
                    "Status": (
                        "BOUGHT"
                        if not reasons and result["bought"] > 0
                        else "REJECTED" if reasons else "PASSED"
                    ),
                    "Reason": " | ".join(reasons) if reasons else "Passed filters",
                    "Address": address
                })

            except Exception as error:
                result["errors"].append(
                    f"{address[:8]}: {str(error)[:150]}"
                )

        result["rows"].sort(
            key=lambda row: row.get("Display Score", 0),
            reverse=True
        )

    except Exception as error:
        result["errors"].append(str(error))

    return result


# ============================================================
# BOT CONTROLLER
# ============================================================

class BotController:

    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self.heartbeat = None
        self.last_scan = None
        self.last_result = {}
        self.settings = DEFAULT_SETTINGS.copy()
        self.status = "Stopped"

    def set_settings(self, settings):
        with self.lock:
            self.settings = settings.copy()

    def get_settings(self):
        with self.lock:
            return self.settings.copy()

    def snapshot(self):
        with self.lock:
            result = self.last_result or {}

            # Normalize older scanner results to avoid KeyErrors.
            if not isinstance(result, dict):
                result = {}

            normalized = {
                "timestamp": result.get("timestamp"),
                "found": result.get("found", 0),
                "passed": result.get("passed", 0),
                "bought": result.get("bought", 0),
                "rejected": result.get("rejected", 0),
                "rows": result.get("rows") or [],
                "buys": result.get("buys") or [],
                "position_updates": result.get("position_updates") or [],
                "errors": result.get("errors") or []
            }

            return {
                "running": self.running,
                "heartbeat": self.heartbeat,
                "last_scan": self.last_scan,
                "last_result": normalized,
                "status": self.status,
                "thread_alive": (
                    self.thread.is_alive()
                    if self.thread else False
                )
            }

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                self.running = True
                self.status = "Running"
                return

            self.stop_event.clear()
            self.running = True
            self.status = "Starting"

            self.thread = threading.Thread(
                target=self._run,
                daemon=True
            )

            self.thread.start()

    def stop(self):
        self.stop_event.set()

        with self.lock:
            self.running = False
            self.status = "Stopping"

    def scan_now(self):
        settings = self.get_settings()
        result = scan_once(settings)

        with self.lock:
            self.last_result = result
            self.last_scan = now_string()
            self.heartbeat = now_string()

        return result

    def _run(self):
        with self.lock:
            self.status = "Running"

        while not self.stop_event.is_set():
            settings = self.get_settings()

            try:
                result = scan_once(settings)

                with self.lock:
                    self.last_result = result
                    self.last_scan = now_string()
                    self.heartbeat = now_string()
                    self.status = "Running"

            except Exception as error:
                with self.lock:
                    self.status = f"Error: {str(error)[:150]}"
                    self.heartbeat = now_string()

            interval = max(
                10,
                int(settings.get("scan_interval", 30))
            )

            self.stop_event.wait(interval)

        with self.lock:
            self.running = False
            self.status = "Stopped"


# ============================================================
# STREAMLIT SESSION STATE
# ============================================================

if "bot_controller" not in st.session_state:
    st.session_state.bot_controller = BotController()

bot = st.session_state.bot_controller

if "settings" not in st.session_state:
    st.session_state.settings = DEFAULT_SETTINGS.copy()

bot.set_settings(st.session_state.settings)


# ============================================================
# SIDEBAR SETTINGS
# ============================================================

st.sidebar.title("⚙️ Bot Settings")

with st.sidebar.form("settings_form"):

    st.subheader("Paper Trading")

    starting_balance = st.number_input(
        "Starting balance ($)",
        min_value=100.0,
        max_value=100000.0,
        value=float(st.session_state.settings["starting_balance"]),
        step=100.0
    )

    trade_amount = st.number_input(
        "Trade amount ($)",
        min_value=5.0,
        max_value=10000.0,
        value=float(st.session_state.settings["trade_amount"]),
        step=5.0
    )

    max_positions = st.number_input(
        "Maximum open positions",
        min_value=1,
        max_value=20,
        value=int(st.session_state.settings["max_positions"])
    )

    st.subheader("Exit Rules")

    take_profit = st.number_input(
        "Take profit (%)",
        min_value=1.0,
        max_value=500.0,
        value=float(st.session_state.settings["take_profit"])
    )

    stop_loss = st.number_input(
        "Stop loss (%)",
        min_value=1.0,
        max_value=90.0,
        value=float(st.session_state.settings["stop_loss"])
    )

    daily_loss_limit = st.number_input(
        "Daily loss limit ($)",
        min_value=1.0,
        max_value=10000.0,
        value=float(st.session_state.settings["daily_loss_limit"])
    )

    cooldown_hours = st.number_input(
        "Token cooldown (hours)",
        min_value=0,
        max_value=168,
        value=int(st.session_state.settings["cooldown_hours"])
    )

    st.subheader("Token Filters")

    min_liquidity = st.number_input(
        "Minimum liquidity ($)",
        min_value=0.0,
        value=float(st.session_state.settings["min_liquidity"]),
        step=1000.0
    )

    min_volume = st.number_input(
        "Minimum 5m volume ($)",
        min_value=0.0,
        value=float(st.session_state.settings["min_volume"]),
        step=500.0
    )

    min_transactions = st.number_input(
        "Minimum 5m transactions",
        min_value=0,
        value=int(st.session_state.settings["min_transactions"])
    )

    min_buy_ratio = st.slider(
        "Minimum buy ratio (%)",
        min_value=0.0,
        max_value=100.0,
        value=float(st.session_state.settings["min_buy_ratio"])
    )

    min_score = st.slider(
        "Minimum Display Score",
        min_value=0,
        max_value=100,
        value=int(st.session_state.settings["min_score"])
    )

    max_price_change = st.number_input(
        "Maximum 5m price increase (%)",
        min_value=0.0,
        max_value=500.0,
        value=float(st.session_state.settings["max_price_change"])
    )

    min_price_change = st.number_input(
        "Minimum 5m price change (%)",
        min_value=-100.0,
        max_value=0.0,
        value=float(st.session_state.settings["min_price_change"])
    )

    st.subheader("Execution Simulation")

    scan_interval = st.number_input(
        "Scan interval (seconds)",
        min_value=10,
        max_value=600,
        value=int(st.session_state.settings["scan_interval"])
    )

    fee_percent = st.number_input(
        "Simulated fee (%)",
        min_value=0.0,
        max_value=10.0,
        value=float(st.session_state.settings["fee_percent"]),
        step=0.1
    )

    slippage_percent = st.number_input(
        "Simulated slippage (%)",
        min_value=0.0,
        max_value=20.0,
        value=float(st.session_state.settings["slippage_percent"]),
        step=0.1
    )

    apply_settings = st.form_submit_button(
        "Apply Settings",
        use_container_width=True
    )

if apply_settings:
    st.session_state.settings = {
        "starting_balance": starting_balance,
        "trade_amount": trade_amount,
        "max_positions": max_positions,
        "take_profit": take_profit,
        "stop_loss": stop_loss,
        "daily_loss_limit": daily_loss_limit,
        "cooldown_hours": cooldown_hours,
        "min_liquidity": min_liquidity,
        "min_volume": min_volume,
        "min_transactions": min_transactions,
        "min_buy_ratio": min_buy_ratio,
        "min_score": min_score,
        "max_price_change": max_price_change,
        "min_price_change": min_price_change,
        "scan_interval": scan_interval,
        "fee_percent": fee_percent,
        "slippage_percent": slippage_percent
    }

    bot.set_settings(st.session_state.settings)
    st.sidebar.success("Settings applied")


# ============================================================
# MAIN DASHBOARD
# ============================================================

st.title("🪙 Solana Memecoin Paper Trading Bot")

st.caption(
    "Simulation only. No real SOL, wallet connections, or blockchain transactions."
)

snapshot = bot.snapshot()

# Status display
status_col1, status_col2, status_col3 = st.columns(3)

with status_col1:
    if snapshot["running"] and snapshot["thread_alive"]:
        st.success("🟢 BOT RUNNING")
    elif snapshot["running"]:
        st.warning("🟡 STARTING / CHECKING")
    else:
        st.error("🔴 BOT STOPPED")

with status_col2:
    st.metric(
        "Last Scan",
        snapshot["last_scan"][:19].replace("T", " ")
        if snapshot["last_scan"] else "Never"
    )

with status_col3:
    st.metric(
        "Bot Status",
        snapshot["status"]
    )

# RUN / STOP / SCAN controls
control1, control2, control3 = st.columns(3)

with control1:
    if st.button(
        "▶️ RUN BOT",
        use_container_width=True,
        type="primary"
    ):
        bot.set_settings(st.session_state.settings)
        bot.start()
        st.rerun()

with control2:
    if st.button(
        "⏹ STOP BOT",
        use_container_width=True
    ):
        bot.stop()
        st.rerun()

with control3:
    if st.button(
        "🔍 SCAN NOW",
        use_container_width=True
    ):
        bot.set_settings(st.session_state.settings)

        with st.spinner("Scanning tokens..."):
            bot.scan_now()

        st.rerun()

st.divider()

# ============================================================
# P/L DASHBOARD
# ============================================================

st.subheader("💰 Portfolio Performance")

metrics = calculate_metrics(st.session_state.settings)

m1, m2, m3, m4 = st.columns(4)

m1.metric(
    "Virtual Cash",
    f"${metrics['cash']:,.2f}"
)

m2.metric(
    "Estimated Equity",
    f"${metrics['equity']:,.2f}",
    f"{metrics['total_pnl']:+,.2f}"
)

m3.metric(
    "Realized P/L",
    f"${metrics['realized']:+,.2f}"
)

m4.metric(
    "Unrealized P/L",
    f"${metrics['unrealized']:+,.2f}"
)

st.caption(
    f"Starting balance: ${metrics['starting_balance']:,.2f} | "
    f"Open positions: {metrics['open_count']}"
)

daily_pnl = get_daily_realized_pnl()

if daily_pnl <= -abs(st.session_state.settings["daily_loss_limit"]):
    st.error(
        "Daily loss limit reached. The bot will not open new positions."
    )
else:
    st.info(
        f"Today's realized P/L: ${daily_pnl:+,.2f} | "
        f"Daily loss limit: "
        f"${st.session_state.settings['daily_loss_limit']:,.2f}"
    )

st.divider()

# ============================================================
# SCANNER RESULTS
# ============================================================

st.subheader("🔎 Scanner Results")

last_result = snapshot.get("last_result") or {}

# Safe compatibility with old scanner results.
rows = (
    last_result.get("rows")
    or last_result.get("rejections")
    or []
)

found = last_result.get("found", 0)
passed = last_result.get("passed", 0)
bought = last_result.get("bought", 0)
rejected = last_result.get("rejected", 0)

s1, s2, s3, s4 = st.columns(4)

s1.metric("Tokens Found", found)
s2.metric("Passed Filters", passed)
s3.metric("Paper Buys", bought)
s4.metric("Rejected", rejected)

if rows:
    df = pd.DataFrame(rows)

    if "Display Score" in df.columns:
        df = df.sort_values(
            "Display Score",
            ascending=False
        )

    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True
    )
else:
    st.info(
        "No scanner results yet. Press RUN BOT or SCAN NOW."
    )

# ============================================================
# BOT ACTIVITY
# ============================================================

st.subheader("📋 Recent Bot Activity")

buys = last_result.get("buys") or []
updates = last_result.get("position_updates") or []
errors = last_result.get("errors") or []

if buys:
    st.markdown("**Paper buys**")

    for item in buys:
        st.success(str(item))

if updates:
    st.markdown("**Position updates**")

    for item in updates:
        if isinstance(item, dict):
            st.write(
                f"**{item.get('symbol', 'Token')}** — "
                f"{item.get('status', 'Updated')}"
            )
        else:
            st.write(str(item))

if errors:
    st.markdown("**Scanner messages**")

    for error in errors[:10]:
        st.warning(str(error))

# ============================================================
# OPEN POSITIONS
# ============================================================

st.divider()
st.subheader("📈 Open Positions")

positions = get_positions()
position_values = metrics["positions"]

if positions:
    value_lookup = {
        item["token_address"]: item
        for item in position_values
    }

    position_rows = []

    for position in positions:
        market = value_lookup.get(
            position["token_address"],
            {}
        )

        position_rows.append({
            "Symbol": position.get("symbol", "UNKNOWN"),
            "Entry Price": safe_float(position.get("entry_price")),
            "Current Price": market.get("price", 0),
            "Invested": safe_float(position.get("amount_usd")),
            "Estimated Value": market.get("value", 0),
            "P/L ($)": market.get("pnl", 0),
            "Change (%)": market.get("change", 0),
            "Display Score": position.get("score", 0),
            "Opened": position.get("opened_at", "")
        })

    positions_df = pd.DataFrame(position_rows)

    st.dataframe(
        positions_df,
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No open paper positions.")

# ============================================================
# TRADE HISTORY
# ============================================================

st.divider()
st.subheader("📚 Trade History")

trades = get_trades(200)

if trades:
    trade_rows = []

    for trade in trades:
        trade_rows.append({
            "Time": trade.get("timestamp", ""),
            "Side": trade.get("side") or "UNKNOWN",
            "Symbol": trade.get("symbol") or "UNKNOWN",
            "Price": safe_float(trade.get("price")),
            "Amount ($)": safe_float(trade.get("amount_usd")),
            "P/L ($)": safe_float(trade.get("pnl")),
            "Reason": trade.get("reason") or ""
        })

    st.dataframe(
        pd.DataFrame(trade_rows),
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No trades have been recorded yet.")

# ============================================================
# RESET PAPER ACCOUNT
# ============================================================

st.divider()

with st.expander("⚠️ Reset Paper Trading Account"):
    st.warning(
        "This permanently clears the paper positions, trade history, "
        "and cooldowns in this database."
    )

    confirm_reset = st.checkbox(
        "I understand that this will erase my paper trading data."
    )

    if st.button(
        "RESET PAPER ACCOUNT",
        disabled=not confirm_reset
    ):
        with db_connection() as conn:
            conn.execute("DELETE FROM positions")
            conn.execute("DELETE FROM trades")
            conn.execute("DELETE FROM cooldowns")

            conn.execute(
                "UPDATE account SET cash = ? WHERE id = 1",
                (st.session_state.settings["starting_balance"],)
            )

            conn.execute(
                "UPDATE account_meta SET starting_balance = ? WHERE id = 1",
                (st.session_state.settings["starting_balance"],)
            )

        st.success("Paper account reset.")
        st.rerun()

# ============================================================
# AUTO REFRESH
# ============================================================

if snapshot["running"]:
    st.caption(
        "Dashboard refreshes automatically while the bot is running."
    )

    time.sleep(3)
    st.rerun()
