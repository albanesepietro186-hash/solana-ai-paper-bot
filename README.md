# Solana AI Paper-Trading Bot (starter)

A mobile-friendly Streamlit dashboard that simulates a Solana token strategy using public DexScreener market data.

## Safety and scope

- **Paper trading only.**
- No wallet connection, private keys, transaction signing, or live swaps.
- No real money is used.
- This version uses transparent heuristic scoring, **not ChatGPT or another AI model**.
- DexScreener discovery endpoints are not a complete Pump.fun launch feed.
- Market data can be delayed, incomplete, manipulated, or unavailable.
- Simulated fills, fees, and slippage are approximations and do not predict real execution.

## Files

- `app.py` — dashboard, scanner, paper positions, and simulated trade history.
- `requirements.txt` — Python dependencies.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

## Deploy

1. Create a **private** GitHub repository.
2. Upload `app.py`, `requirements.txt`, and `README.md` to the repository root.
3. Sign in to Streamlit Community Cloud at https://share.streamlit.io/.
4. Create an app, select your repository and branch, and set the main file to `app.py`.
5. Deploy, then open the provided URL in Safari on your iPhone.
6. In Safari, use Share → Add to Home Screen if you want an app-like shortcut.

## Important hosting limitations

The worker runs inside the Streamlit app process. A host sleep, restart, redeploy, or process shutdown stops the bot. The SQLite database may be ephemeral on hosted environments, so trade history and balances may not survive a restart. This is a starter/testing setup, not reliable unattended infrastructure.

## Strategy defaults

- Virtual starting balance: $1,000
- Simulated trade size: $50
- Maximum open positions: 2
- Take profit: +20%
- Stop loss: -10%
- Daily realized-loss limit: $30
- Scan interval: about 30 seconds
- Estimated cost assumptions: 0.1% fee and 1% slippage per side

These are example paper-testing parameters, not investment recommendations.
