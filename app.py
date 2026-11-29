
import os
import time
import sqlite3
import threading
from datetime import datetime, timezone

import requests
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# ---------------- Configuration ----------------
STARTING_BALANCE = 1000.0
TRADE_SIZE = 50.0
MAX_POSITIONS = 2
TAKE_PROFIT = 0.20
STOP_LOSS = 0.10
MAX_DAILY_LOSS = 30.0
SLIPPAGE = 0.01
ESTIMATED_FEE = 0.001
SCAN_INTERVAL = 30
MIN_LIQUIDITY_USD = 20_000
MIN_VOLUME_5M_USD = 3_000
MAX_NEW_TOKEN_AGE_HOURS = 24
DB_PATH = os.environ.get("BOT_DB_PATH", "paper_bot.sqlite3")
DEX = "https://api.dexscreener.com"

# Paper trading only. No wallet or real transactions.


def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS account (
            id INTEGER PRIMARY KEY CHECK(id=1),
            cash REAL NOT NULL,
            realized_today REAL NOT NULL,
            day TEXT NOT NULL
        )""")

        con.execute("""CREATE TABLE IF NOT EXISTS positions (
            address TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            entry REAL NOT NULL,
            quantity REAL NOT NULL,
            cost REAL NOT NULL,
            strategy TEXT NOT NULL,
            opened_at TEXT NOT NULL
        )""")

        con.execute("""CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT NOT NULL,
            action TEXT NOT NULL,
            symbol TEXT NOT NULL,
            address TEXT NOT NULL,
            price REAL NOT NULL,
            pnl REAL NOT NULL,
            reason TEXT NOT NULL
        )""")

        row = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        today = datetime.now(timezone.utc).date().isoformat()

        if row is None:
            con.execute(
                "INSERT INTO account(id,cash,realized_today,day) VALUES(1,?,?,?)",
                (STARTING_BALANCE, 0.0, today)
            )
        elif row["day"] != today:
            con.execute(
                "UPDATE account SET realized_today=0, day=? WHERE id=1",
                (today,)
            )


def api_get(path):
    r = requests.get(
        DEX + path,
        timeout=15,
        headers={"User-Agent": "SolanaPaperBot/1.0"}
    )
    r.raise_for_status()
    return r.json()


def discover():
    candidates = {}

    for path, strategy in [
        ("/token-profiles/latest/v1", "new launch"),
        ("/token-boosts/top/v1", "trending"),
    ]:
        try:
            data = api_get(path)

            if isinstance(data, list):
                for item in data:
                    if (
                        item.get("chainId") == "solana"
                        and item.get("tokenAddress")
                    ):
                        addr = item["tokenAddress"]
                        candidates.setdefault(addr, strategy)

        except requests.RequestException:
            pass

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
        addr = (pair.get("baseToken") or {}).get("address")

        if not addr:
            continue

        try:
            liq = float(
                (pair.get("liquidity") or {}).get("usd") or 0
            )
        except (TypeError, ValueError):
            liq = 0

        if addr not in best or liq > best[addr][0]:
            best[addr] = (liq, pair)

    return {a: p for a, (_, p) in best.items()}


def metrics(pair):
    price = float(pair.get("priceUsd") or 0)
    liq = float((pair.get("liquidity") or {}).get("usd") or 0)
    vol5 = float((pair.get("volume") or {}).get("m5") or 0)
    change5 = float((pair.get("priceChange") or {}).get("m5") or 0)

    tx = (pair.get("txns") or {}).get("m5") or {}

    buys = int(tx.get("buys") or 0)
    sells = int(tx.get("sells") or 0)

    created = pair.get("pairCreatedAt")
    age_h = None

    if created:
        age_h = max(
            0,
            (time.time() - float(created) / 1000) / 3600
        )

    return price, liq, vol5, change5, buys, sells, age_h


def qualifies(pair, strategy):
    try:
        price, liq, vol5, change5, buys, sells, age_h = metrics(pair)

        if (
            price <= 0
            or liq < MIN_LIQUIDITY_USD
            or vol5 < MIN_VOLUME_5M_USD
        ):
            return False

        if buys < 5 or buys <= sells or change5 <= 0:
            return False

        if strategy == "new launch" and (
            age_h is None or age_h > MAX_NEW_TOKEN_AGE_HOURS
        ):
            return False

        return True

    except (TypeError, ValueError, AttributeError):
        return False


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


def get_trades(limit=100):
    with db() as con:
        return con.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()


def reset_daily_if_needed(con):
    today = datetime.now(timezone.utc).date().isoformat()

    row = con.execute(
        "SELECT day FROM account WHERE id=1"
    ).fetchone()

    if row["day"] != today:
        con.execute(
            "UPDATE account SET realized_today=0, day=? WHERE id=1",
            (today,)
        )


def paper_buy(address, pair, strategy):
    symbol = (pair.get("baseToken") or {}).get("symbol") or "UNKNOWN"
    price = float(pair.get("priceUsd") or 0)

    if price <= 0:
        return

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

        if (
            exists
            or count >= MAX_POSITIONS
            or account["cash"] < TRADE_SIZE
        ):
            return

        fill = price * (1 + SLIPPAGE)
        fee = TRADE_SIZE * ESTIMATED_FEE
        qty = (TRADE_SIZE - fee) / fill

        con.execute(
            "UPDATE account SET cash=cash-? WHERE id=1",
            (TRADE_SIZE,)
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
            qty,
            TRADE_SIZE,
            strategy,
            datetime.now(timezone.utc).isoformat()
        ))

        con.execute("""
            INSERT INTO trades(time,action,symbol,address,price,pnl,reason)
            VALUES(?,?,?,?,?,?,?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            "BUY",
            symbol,
            address,
            fill,
            0.0,
            f"paper entry: {strategy}"
        ))


def paper_sell(address, market_price, reason):
    with db() as con:
        reset_daily_if_needed(con)

        pos = con.execute(
            "SELECT * FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if not pos:
            return

        fill = market_price * (1 - SLIPPAGE)
        gross = pos["quantity"] * fill
        fee = gross * ESTIMATED_FEE
        proceeds = gross - fee
        pnl = proceeds - pos["cost"]

        con.execute(
            """UPDATE account
               SET cash=cash+?, realized_today=realized_today+?
               WHERE id=1""",
            (proceeds, pnl)
        )

        con.execute(
            "DELETE FROM positions WHERE address=?",
            (address,)
        )

        con.execute("""
            INSERT INTO trades(time,action,symbol,address,price,pnl,reason)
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


def portfolio(pair_map):
    account = get_account()
    positions = get_positions()

    equity = account["cash"]
    values = {}

    for p in positions:
        pair = pair_map.get(p["address"])

        try:
            px = float(pair.get("priceUsd")) if pair else p["entry"]
        except (TypeError, ValueError):
            px = p["entry"]

        mark = p["quantity"] * px
        equity += mark

        values[p["address"]] = (
            px,
            mark,
            mark - p["cost"]
        )

    return account, positions, equity, values


class BotWorker:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.last_message = "Ready"
        self.last_scan = None
        self.started_at = None

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return

            self.stop_event.clear()
            self.status = "Running"
            self.started_at = datetime.now(timezone.utc).isoformat()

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
            try:
                candidates = discover()
                positions = get_positions()

                addresses = list(candidates.keys())[:60]

                addresses += [
                    p["address"]
                    for p in positions
                    if p["address"] not in addresses
                ]

                pair_map = fetch_pairs(addresses)

                # Update positions and check take-profit / stop-loss.
                for p in get_positions():
                    pair = pair_map.get(p["address"])

                    if not pair:
                        continue

                    px = float(pair.get("priceUsd") or 0)

                    if px <= 0:
                        continue

                    ret = (px - p["entry"]) / p["entry"]

                    if ret >= TAKE_PROFIT:
                        paper_sell(
                            p["address"],
                            px,
                            "take profit"
                        )

                    elif ret <= -STOP_LOSS:
                        paper_sell(
                            p["address"],
                            px,
                            "stop loss"
                        )

                account = get_account()

                if account["realized_today"] > -MAX_DAILY_LOSS:
                    open_addresses = {
                        p["address"] for p in get_positions()
                    }

                    for address, strategy in candidates.items():
                        if self.stop_event.is_set():
                            break

                        pair = pair_map.get(address)

                        if (
                            pair
                            and address not in open_addresses
                            and qualifies(pair, strategy)
                        ):
                            paper_buy(address, pair, strategy)
                            open_addresses.add(address)

                with self.lock:
                    self.last_scan = datetime.now(timezone.utc).isoformat()
                    self.last_message = (
                        f"Scanned {len(candidates)} candidates; "
                        f"retrieved {len(pair_map)} token markets."
                    )

                # Sleep in short increments so STOP responds promptly.
                for _ in range(SCAN_INTERVAL * 2):
                    if self.stop_event.wait(0.5):
                        break

            except Exception as exc:
                with self.lock:
                    self.last_message = (
                        f"Scan error: {type(exc).__name__}: {exc}"
                    )

                self.stop_event.wait(10)

        with self.lock:
            self.status = "Stopped"
            self.last_message = (
                "Bot stopped. Paper positions are saved."
            )


@st.cache_resource
def worker_singleton():
    return BotWorker()


st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="🪙",
    layout="centered"
)

init_db()
worker = worker_singleton()

st.title("🪙 Solana Memecoin Bot")

st.caption(
    "On-demand paper trading • iPhone-friendly • No real transactions"
)

st.warning(
    "PAPER MODE ONLY — this app does not connect a wallet, "
    "sign transactions, or place real trades."
)

with st.sidebar:
    st.subheader("Strategy settings")
    st.write("New launches: **ON**")
    st.write("Trending tokens: **ON**")
    st.write(f"Trade size: **${TRADE_SIZE:.2f}**")
    st.write(f"Max open positions: **{MAX_POSITIONS}**")
    st.write(f"Take profit: **+{TAKE_PROFIT * 100:.0f}%**")
    st.write(f"Stop loss: **-{STOP_LOSS * 100:.0f}%**")
    st.write(
        f"Daily realized-loss pause: **${MAX_DAILY_LOSS:.2f}**"
    )
    st.write(f"Scan interval: **{SCAN_INTERVAL}s**")
    st.caption(
        "These are experimental example settings, "
        "not proven profitable parameters."
    )

c1, c2 = st.columns(2)

with c1:
    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True
    ):
        worker.start()

with c2:
    if st.button(
        "■ STOP",
        use_container_width=True
    ):
        worker.stop()

status = worker.status

st.markdown(
    f"**Status:** "
    f"{'🟢 Running' if status == 'Running' else '⚪ ' + status}"
)

st.caption(worker.last_message)

if worker.last_scan:
    st.caption(
        "Last scan: "
        + worker.last_scan.replace("T", " ").replace("+00:00", " UTC")
    )

st_autorefresh(
    interval=3000,
    key="dashboard_refresh"
)

# Refresh market marks for dashboard display, without making trades.
positions = get_positions()

display_addresses = [
    p["address"] for p in positions
]

display_pairs = (
    fetch_pairs(display_addresses)
    if display_addresses else {}
)

account, positions, equity, values = portfolio(display_pairs)

unrealized = sum(
    values.get(
        p["address"],
        (p["entry"], p["quantity"] * p["entry"], 0)
    )[2]
    for p in positions
)

m1, m2 = st.columns(2)

m1.metric("Virtual equity", f"${equity:,.2f}")
m2.metric("Available cash", f"${account['cash']:,.2f}")

m3, m4 = st.columns(2)

m3.metric("Open positions", str(len(positions)))
m4.metric("Unrealized P/L", f"${unrealized:,.2f}")

st.subheader("Open positions")

if positions:
    for p in positions:
        px, mark, pnl = values.get(
            p["address"],
            (p["entry"], p["cost"], 0)
        )

        with st.container(border=True):
            st.write(f"**{p['symbol']}** · {p['strategy']}")
            st.write(
                f"Entry ${p['entry']:.10g} · Mark ${px:.10g}"
            )
            st.write(
                f"Position value ${mark:.2f} · P/L ${pnl:+.2f}"
            )
            st.caption(p["address"])

else:
    st.info(
        "No open paper positions. Press RUN BOT to start scanning."
    )

st.subheader("Trade history")

trades = get_trades()

if trades:
    st.dataframe(
        [{
            "Time (UTC)": t["time"][:19].replace("T", " "),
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
    st.caption("Your simulated trades will appear here.")

st.caption(
    "Data source: DexScreener public market-data endpoints. "
    "Market data can be delayed, incomplete, manipulated, or unavailable. "
    "Simulated fills do not represent executable prices."
)
