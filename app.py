
import os
import time
import sqlite3
import threading
from datetime import datetime, timezone

import requests
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# ============================================================
# PAGE CONFIG
# ============================================================

st.set_page_config(
    page_title="Solana Paper Trading Bot",
    page_icon="🪙",
    layout="centered"
)

DB_PATH = os.environ.get("BOT_DB_PATH", "paper_bot.sqlite3")
DEX = "https://api.dexscreener.com"

# ============================================================
# DEFAULT SETTINGS
# ============================================================

DEFAULTS = {
    "starting_balance": 1000.0,
    "trade_size": 50.0,
    "max_positions": 2,

    "take_profit": 20.0,
    "stop_loss": 10.0,
    "daily_loss_limit": 30.0,

    "min_liquidity": 20000.0,
    "min_volume": 3000.0,
    "min_buys": 5,
    "min_buy_ratio": 50.0,
    "min_price_change": 0.0,
    "max_price_change": 100.0,
    "max_token_age": 24.0,

    "scan_interval": 30,
    "slippage": 1.0,
    "fee": 0.1,

    "new_launches": True,
    "trending_tokens": True,
}

# ============================================================
# DATABASE
# ============================================================

def db():
    conn = sqlite3.connect(
        DB_PATH,
        timeout=15,
        check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY CHECK(id=1),
                cash REAL NOT NULL,
                realized_today REAL NOT NULL,
                day TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                address TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                entry REAL NOT NULL,
                quantity REAL NOT NULL,
                cost REAL NOT NULL,
                strategy TEXT NOT NULL,
                opened_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                action TEXT NOT NULL,
                symbol TEXT NOT NULL,
                address TEXT NOT NULL,
                price REAL NOT NULL,
                pnl REAL NOT NULL,
                reason TEXT NOT NULL
            )
        """)

        row = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        today = datetime.now(timezone.utc).date().isoformat()

        if row is None:
            con.execute("""
                INSERT INTO account
                (id,cash,realized_today,day)
                VALUES(1,?,?,?)
            """, (DEFAULTS["starting_balance"], 0.0, today))

        elif row["day"] != today:
            con.execute("""
                UPDATE account
                SET realized_today=0, day=?
                WHERE id=1
            """, (today,))


init_db()

# ============================================================
# API
# ============================================================

def api_get(path):
    response = requests.get(
        DEX + path,
        timeout=15,
        headers={"User-Agent": "SolanaPaperBot/1.0"}
    )
    response.raise_for_status()
    return response.json()


def discover(settings):
    candidates = {}

    endpoints = []

    if settings["new_launches"]:
        endpoints.append(
            ("/token-profiles/latest/v1", "new launch")
        )

    if settings["trending_tokens"]:
        endpoints.append(
            ("/token-boosts/top/v1", "trending")
        )

    for path, strategy in endpoints:
        try:
            data = api_get(path)

            if isinstance(data, list):
                for item in data:
                    if (
                        item.get("chainId") == "solana"
                        and item.get("tokenAddress")
                    ):
                        candidates.setdefault(
                            item["tokenAddress"],
                            strategy
                        )

        except requests.RequestException:
            continue

    return candidates


def fetch_pairs(addresses):
    pairs = []

    for i in range(0, len(addresses), 30):
        batch = addresses[i:i + 30]

        try:
            data = api_get(
                "/tokens/v1/solana/" + ",".join(batch)
            )

            if isinstance(data, list):
                pairs.extend(data)

        except requests.RequestException:
            continue

    best = {}

    for pair in pairs:
        address = (
            pair.get("baseToken") or {}
        ).get("address")

        if not address:
            continue

        try:
            liquidity = float(
                (pair.get("liquidity") or {}).get("usd") or 0
            )
        except (TypeError, ValueError):
            liquidity = 0

        if (
            address not in best
            or liquidity > best[address][0]
        ):
            best[address] = (liquidity, pair)

    return {
        address: pair
        for address, (_, pair) in best.items()
    }


def metrics(pair):
    price = float(pair.get("priceUsd") or 0)

    liquidity = float(
        (pair.get("liquidity") or {}).get("usd") or 0
    )

    volume = float(
        (pair.get("volume") or {}).get("m5") or 0
    )

    change = float(
        (pair.get("priceChange") or {}).get("m5") or 0
    )

    tx = (pair.get("txns") or {}).get("m5") or {}

    buys = int(tx.get("buys") or 0)
    sells = int(tx.get("sells") or 0)

    total = buys + sells

    buy_ratio = (
        buys / total * 100
        if total > 0 else 0
    )

    created = pair.get("pairCreatedAt")
    age = None

    if created:
        age = max(
            0,
            (time.time() - float(created) / 1000) / 3600
        )

    return {
        "price": price,
        "liquidity": liquidity,
        "volume": volume,
        "change": change,
        "buys": buys,
        "sells": sells,
        "buy_ratio": buy_ratio,
        "age": age
    }


# ============================================================
# FILTERS
# ============================================================

def check_filters(pair, strategy, settings):
    try:
        data = metrics(pair)
    except (ValueError, TypeError, AttributeError):
        return False, ["Could not read market data"]

    reasons = []

    if data["price"] <= 0:
        reasons.append("Invalid price")

    if data["liquidity"] < settings["min_liquidity"]:
        reasons.append(
            f"Liquidity below ${settings['min_liquidity']:,.0f}"
        )

    if data["volume"] < settings["min_volume"]:
        reasons.append(
            f"5m volume below ${settings['min_volume']:,.0f}"
        )

    if data["buys"] < settings["min_buys"]:
        reasons.append(
            f"5m buys below {settings['min_buys']}"
        )

    if data["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append(
            f"Buy ratio below {settings['min_buy_ratio']:.1f}%"
        )

    if data["change"] < settings["min_price_change"]:
        reasons.append(
            f"Price change below {settings['min_price_change']:.1f}%"
        )

    if data["change"] > settings["max_price_change"]:
        reasons.append(
            f"Price change above {settings['max_price_change']:.1f}%"
        )

    if strategy == "new launch":
        if data["age"] is None:
            reasons.append("Token age unavailable")
        elif data["age"] > settings["max_token_age"]:
            reasons.append(
                f"Token older than {settings['max_token_age']:.1f} hours"
            )

    return len(reasons) == 0, reasons


# ============================================================
# ACCOUNT HELPERS
# ============================================================

def get_account():
    with db() as con:
        return con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()


def get_positions():
    with db() as con:
        return con.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()


def get_trades():
    with db() as con:
        return con.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT 100"
        ).fetchall()


def reset_daily_if_needed(con):
    today = datetime.now(timezone.utc).date().isoformat()

    row = con.execute(
        "SELECT day FROM account WHERE id=1"
    ).fetchone()

    if row["day"] != today:
        con.execute("""
            UPDATE account
            SET realized_today=0, day=?
            WHERE id=1
        """, (today,))


# ============================================================
# PAPER BUY / SELL
# ============================================================

def paper_buy(address, pair, strategy, settings):
    symbol = (
        pair.get("baseToken") or {}
    ).get("symbol") or "UNKNOWN"

    price = float(pair.get("priceUsd") or 0)

    if price <= 0:
        return False

    with db() as con:
        reset_daily_if_needed(con)

        account = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        count = con.execute(
            "SELECT COUNT(*) AS n FROM positions"
        ).fetchone()["n"]

        exists = con.execute(
            "SELECT 1 FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        amount = settings["trade_size"]

        if (
            exists
            or count >= settings["max_positions"]
            or account["cash"] < amount
        ):
            return False

        fill = price * (
            1 + settings["slippage"] / 100
        )

        fee = amount * (
            settings["fee"] / 100
        )

        quantity = (amount - fee) / fill

        con.execute(
            "UPDATE account SET cash=cash-? WHERE id=1",
            (amount,)
        )

        con.execute("""
            INSERT INTO positions(
                address,symbol,entry,quantity,cost,strategy,opened_at
            )
            VALUES(?,?,?,?,?,?,?)
        """, (
            address,
            symbol,
            fill,
            quantity,
            amount,
            strategy,
            datetime.now(timezone.utc).isoformat()
        ))

        con.execute("""
            INSERT INTO trades(
                time,action,symbol,address,price,pnl,reason
            )
            VALUES(?,?,?,?,?,?,?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            "BUY",
            symbol,
            address,
            fill,
            0,
            "Paper entry: " + strategy
        ))

    return True


def paper_sell(address, market_price, reason, settings):
    with db() as con:
        reset_daily_if_needed(con)

        pos = con.execute(
            "SELECT * FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if not pos:
            return

        fill = market_price * (
            1 - settings["slippage"] / 100
        )

        gross = pos["quantity"] * fill

        fee = gross * (
            settings["fee"] / 100
        )

        proceeds = gross - fee
        pnl = proceeds - pos["cost"]

        con.execute("""
            UPDATE account
            SET cash=cash+?,
                realized_today=realized_today+?
            WHERE id=1
        """, (proceeds, pnl))

        con.execute(
            "DELETE FROM positions WHERE address=?",
            (address,)
        )

        con.execute("""
            INSERT INTO trades(
                time,action,symbol,address,price,pnl,reason
            )
            VALUES(?,?,?,?,?,?,?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            "SELL",
            pos["symbol"],
            address,
            fill,
            pnl,
            reason
        ))


# ============================================================
# BOT WORKER
# ============================================================

class BotWorker:

    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.last_message = "Ready"
        self.last_scan = None
        self.last_rows = []

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return

            self.stop_event.clear()
            self.status = "Running"

            self.thread = threading.Thread(
                target=self.run,
                daemon=True
            )

            self.thread.start()

    def stop(self):
        self.stop_event.set()

        with self.lock:
            self.status = "Stopping"

    def run(self):
        while not self.stop_event.is_set():
            settings = st.session_state.get(
                "bot_settings",
                DEFAULTS.copy()
            )

            try:
                candidates = discover(settings)

                positions = get_positions()

                addresses = list(candidates.keys())[:60]

                addresses += [
                    p["address"]
                    for p in positions
                    if p["address"] not in addresses
                ]

                pair_map = fetch_pairs(addresses)

                # Update existing positions first.
                for position in get_positions():
                    pair = pair_map.get(position["address"])

                    if not pair:
                        continue

                    price = float(pair.get("priceUsd") or 0)

                    if price <= 0:
                        continue

                    change = (
                        price / position["entry"] - 1
                    ) * 100

                    if change >= settings["take_profit"]:
                        paper_sell(
                            position["address"],
                            price,
                            "Take profit",
                            settings
                        )

                    elif change <= -settings["stop_loss"]:
                        paper_sell(
                            position["address"],
                            price,
                            "Stop loss",
                            settings
                        )

                account = get_account()

                rows = []
                bought = 0

                if account["realized_today"] > -settings["daily_loss_limit"]:
                    open_addresses = {
                        p["address"] for p in get_positions()
                    }

                    for address, strategy in candidates.items():
                        if self.stop_event.is_set():
                            break

                        pair = pair_map.get(address)

                        if not pair:
                            continue

                        passed, reasons = check_filters(
                            pair,
                            strategy,
                            settings
                        )

                        data = metrics(pair)

                        status = "REJECTED"

                        if address in open_addresses:
                            reasons.append("Already holding")
                        elif passed:
                            success = paper_buy(
                                address,
                                pair,
                                strategy,
                                settings
                            )

                            if success:
                                bought += 1
                                open_addresses.add(address)
                                status = "BOUGHT"
                            else:
                                reasons.append(
                                    "Could not open position"
                                )

                        rows.append({
                            "Token": (
                                pair.get("baseToken") or {}
                            ).get("symbol", "UNKNOWN"),
                            "Liquidity": data["liquidity"],
                            "5m Volume": data["volume"],
                            "5m Buys": data["buys"],
                            "Buy Ratio": round(data["buy_ratio"], 1),
                            "Price Change": round(data["change"], 2),
                            "Status": status,
                            "Reason": " | ".join(reasons)
                        })

                else:
                    rows.append({
                        "Token": "DAILY LOSS LIMIT",
                        "Status": "PAUSED",
                        "Reason": "Daily loss limit reached"
                    })

                with self.lock:
                    self.last_rows = rows
                    self.last_scan = datetime.now(timezone.utc).isoformat()
                    self.last_message = (
                        f"Found {len(candidates)} tokens | "
                        f"{len(pair_map)} markets retrieved | "
                        f"{bought} paper buys"
                    )

            except Exception as error:
                with self.lock:
                    self.last_message = (
                        f"Scanner error: {type(error).__name__}: {error}"
                    )

            interval = max(
                10,
                int(settings["scan_interval"])
            )

            for _ in range(interval * 2):
                if self.stop_event.wait(0.5):
                    break

        with self.lock:
            self.status = "Stopped"


@st.cache_resource
def worker_singleton():
    return BotWorker()


worker = worker_singleton()

# ============================================================
# SETTINGS PANEL
# ============================================================

if "bot_settings" not in st.session_state:
    st.session_state.bot_settings = DEFAULTS.copy()

settings = st.session_state.bot_settings.copy()

st.title("🪙 Solana Memecoin Paper Bot")

st.warning(
    "PAPER MODE ONLY. This bot does not connect a wallet "
    "or make real blockchain transactions."
)

with st.sidebar:
    st.title("⚙️ Bot Settings")

    with st.form("settings_form"):

        st.subheader("Trading")

        settings["starting_balance"] = st.number_input(
            "Starting balance ($)",
            min_value=100.0,
            max_value=100000.0,
            value=float(settings["starting_balance"])
        )

        settings["trade_size"] = st.number_input(
            "Trade size ($)",
            min_value=5.0,
            max_value=10000.0,
            value=float(settings["trade_size"])
        )

        settings["max_positions"] = st.number_input(
            "Maximum open positions",
            min_value=1,
            max_value=20,
            value=int(settings["max_positions"])
        )

        st.subheader("Profit / Loss")

        settings["take_profit"] = st.number_input(
            "Take profit (%)",
            min_value=1.0,
            max_value=500.0,
            value=float(settings["take_profit"])
        )

        settings["stop_loss"] = st.number_input(
            "Stop loss (%)",
            min_value=1.0,
            max_value=90.0,
            value=float(settings["stop_loss"])
        )

        settings["daily_loss_limit"] = st.number_input(
            "Daily loss limit ($)",
            min_value=1.0,
            max_value=10000.0,
            value=float(settings["daily_loss_limit"])
        )

        st.subheader("Token Filters")

        settings["min_liquidity"] = st.number_input(
            "Minimum liquidity ($)",
            min_value=0.0,
            max_value=100000000.0,
            value=float(settings["min_liquidity"])
        )

        settings["min_volume"] = st.number_input(
            "Minimum 5-minute volume ($)",
            min_value=0.0,
            max_value=100000000.0,
            value=float(settings["min_volume"])
        )

        settings["min_buys"] = st.number_input(
            "Minimum 5-minute buys",
            min_value=0,
            max_value=10000,
            value=int(settings["min_buys"])
        )

        settings["min_buy_ratio"] = st.slider(
            "Minimum buy ratio (%)",
            min_value=0.0,
            max_value=100.0,
            value=float(settings["min_buy_ratio"])
        )

        settings["min_price_change"] = st.number_input(
            "Minimum 5-minute price change (%)",
            min_value=-100.0,
            max_value=1000.0,
            value=float(settings["min_price_change"])
        )

        settings["max_price_change"] = st.number_input(
            "Maximum 5-minute price change (%)",
            min_value=-100.0,
            max_value=1000.0,
            value=float(settings["max_price_change"])
        )

        settings["max_token_age"] = st.number_input(
            "Maximum new-token age (hours)",
            min_value=0.0,
            max_value=720.0,
            value=float(settings["max_token_age"])
        )

        st.subheader("Scanner")

        settings["new_launches"] = st.checkbox(
            "Scan new launches",
            value=bool(settings["new_launches"])
        )

        settings["trending_tokens"] = st.checkbox(
            "Scan trending tokens",
            value=bool(settings["trending_tokens"])
        )

        settings["scan_interval"] = st.number_input(
            "Scan interval (seconds)",
            min_value=10,
            max_value=600,
            value=int(settings["scan_interval"])
        )

        st.subheader("Simulated Costs")

        settings["slippage"] = st.number_input(
            "Slippage (%)",
            min_value=0.0,
            max_value=20.0,
            value=float(settings["slippage"])
        )

        settings["fee"] = st.number_input(
            "Fee (%)",
            min_value=0.0,
            max_value=10.0,
            value=float(settings["fee"])
        )

        apply = st.form_submit_button(
            "SAVE ALL SETTINGS",
            use_container_width=True
        )

    if apply:
        st.session_state.bot_settings = settings.copy()
        st.success("Settings saved and applied.")

    if st.button(
        "RESTORE DEFAULT SETTINGS",
        use_container_width=True
    ):
        st.session_state.bot_settings = DEFAULTS.copy()
        st.rerun()


# ============================================================
# DASHBOARD
# ============================================================

settings = st.session_state.bot_settings.copy()

col1, col2 = st.columns(2)

with col1:
    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True
    ):
        worker.start()

with col2:
    if st.button(
        "■ STOP BOT",
        use_container_width=True
    ):
        worker.stop()

if worker.status == "Running":
    st.success("🟢 BOT RUNNING")
else:
    st.error("🔴 BOT STOPPED")

st.write(worker.last_message)

if worker.last_scan:
    st.caption("Last scan: " + worker.last_scan)

st_autorefresh(
    interval=3000,
    key="refresh"
)

# ============================================================
# PORTFOLIO
# ============================================================

account = get_account()
positions = get_positions()

addresses = [p["address"] for p in positions]

pair_map = (
    fetch_pairs(addresses)
    if addresses else {}
)

equity = account["cash"]
unrealized = 0.0
position_rows = []

for position in positions:
    pair = pair_map.get(position["address"])

    try:
        price = (
            float(pair.get("priceUsd"))
            if pair else position["entry"]
        )
    except (ValueError, TypeError, AttributeError):
        price = position["entry"]

    value = position["quantity"] * price
    pnl = value - position["cost"]

    equity += value
    unrealized += pnl

    position_rows.append({
        "Token": position["symbol"],
        "Entry": position["entry"],
        "Current Price": price,
        "Invested": position["cost"],
        "Value": value,
        "P/L": pnl,
        "Strategy": position["strategy"]
    })

realized = sum(
    trade["pnl"]
    for trade in get_trades()
    if trade["action"] == "SELL"
)

m1, m2 = st.columns(2)

m1.metric("Virtual Cash", f"${account['cash']:,.2f}")
m2.metric("Estimated Equity", f"${equity:,.2f}")

m3, m4 = st.columns(2)

m3.metric("Realized P/L (recent history)", f"${realized:+,.2f}")
m4.metric("Unrealized P/L", f"${unrealized:+,.2f}")

st.subheader("Open Positions")

if position_rows:
    st.dataframe(
        position_rows,
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No open positions.")

# ============================================================
# SCANNER RESULTS
# ============================================================

st.subheader("Scanner Results")

with worker.lock:
    scanner_rows = list(worker.last_rows)

if scanner_rows:
    st.dataframe(
        scanner_rows,
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("Run the bot to see scanner results.")

# ============================================================
# TRADE HISTORY
# ============================================================

st.subheader("Trade History")

trades = get_trades()

if trades:
    st.dataframe(
        [{
            "Time": t["time"][:19].replace("T", " "),
            "Action": t["action"],
            "Token": t["symbol"],
            "Price": t["price"],
            "P/L": t["pnl"],
            "Reason": t["reason"]
        } for t in trades],
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No trades yet.")

st.caption(
    "All trading is simulated. DexScreener data may be delayed or incomplete. "
    "Simulated fills and P/L do not guarantee real-world results."
)
