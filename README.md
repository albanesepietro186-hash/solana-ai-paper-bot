
# Solana Paper-Trading Bot

A mobile-friendly Solana token scanner and paper-trading dashboard.

## Features

- Automatic token discovery using DexScreener public data
- Simulated buying and selling
- 24-hour post-sale cooldown by default
- Liquidity and volume filters
- Transaction activity and buying-pressure filters
- Take-profit and stop-loss controls
- Daily loss protection
- Open positions and trade history
- Mobile-friendly Streamlit dashboard

## Installation

Install dependencies:

```bash
pip install -r requirements.txt
```

Run the app:

```bash
streamlit run app.py
```

## Deployment

Deploy through Streamlit Community Cloud.

Main file:

```text
app.py
```

## Safety

This project is paper-trading only.

It does not connect to a wallet, handle private keys, sign transactions, or execute live swaps.

The strategy uses market-data heuristics, not ChatGPT AI.

Market data and simulated execution may be inaccurate. Hosting restarts may stop the bot and may result in loss of SQLite data.
