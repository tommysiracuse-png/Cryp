# Multi-Venue Perp vs Index / Oracle Basis Dashboard v4.1

A small local dashboard that compares perpetual contract prices against each venue's own index/oracle/reference price and ranks instruments by absolute spread. The trade-critical fields are kept near the left side of the table: native spread, funding bps, alignment, signal read, funding payer, time left, and next funding.

It uses public market-data endpoints only. No API key is required. It does **not** place trades.

## Venues included

This version includes the existing centralized venues plus DEX perp venues and wallet-route options:

1. OKX
2. Hyperliquid direct
3. Phantom / Hyperliquid route
4. MetaMask / Hyperliquid route
5. dYdX
6. ApeX Pro
7. Bybit
8. Binance USDⓈ-M Futures
9. Bitget Futures
10. Gate Futures
11. KuCoin Futures

### About OKX DEX

OKX DEX is shown in the venue picker as disabled because it is a multi-chain spot-swap/liquidity aggregator, not a perp venue with the three fields this scanner needs:

```text
perp price
index/oracle/reference price
funding rate
```

So it is documented in the UI, but it is not used for live perp-basis rows.

### About Phantom and MetaMask

Phantom Perps and MetaMask Perps are included as selectable **wallet-route views**. They use the same underlying Hyperliquid perp market data, oracle, and funding fields as the direct Hyperliquid rows. They are visible because they are useful routes, but they are not independent index sources.

To avoid triplicating Hyperliquid markets by default, Phantom and MetaMask route checkboxes start unchecked. Select them when you specifically want to view those routes. If you select Hyperliquid direct, Phantom, and MetaMask at the same time, you will see duplicate underlying markets clearly labeled by route.

## Venue selector

The dashboard now uses a checkbox dropdown instead of a single venue selector.

You can choose any combination of venues, or use the quick buttons:

```text
All primary
All incl. routes
DEX primary
Wallet routes
None
```

`All primary` selects the true data venues without duplicating Hyperliquid via wallet routes.

`DEX primary` selects:

```text
Hyperliquid direct
dYdX
ApeX Pro
```

`Wallet routes` selects:

```text
Phantom / Hyperliquid route
MetaMask / Hyperliquid route
```

## What the spread means

For every row, the primary spread is venue-native:

```text
native_spread_bps = (perp_price / native_reference_price - 1) * 10,000
```

Positive means the perp is rich versus that venue's reference. Negative means the perp is cheap versus that venue's reference.

The dashboard ranks by **native abs spread bps**.

## Reference sources by venue

| Venue | Perp price source | Native reference source | Funding source |
|---|---|---|---|
| OKX | `last` from OKX swap tickers | OKX `idxPx` from index tickers | OKX public funding-rate endpoint |
| Hyperliquid direct | Hyperliquid `midPx`, fallback `markPx` | Hyperliquid `oraclePx` | Hyperliquid `funding` |
| Phantom / Hyperliquid route | Same Hyperliquid `midPx`, fallback `markPx` | Same Hyperliquid `oraclePx` | Same Hyperliquid `funding` |
| MetaMask / Hyperliquid route | Same Hyperliquid `midPx`, fallback `markPx` | Same Hyperliquid `oraclePx` | Same Hyperliquid `funding` |
| dYdX | orderbook bid/ask mid | dYdX `oraclePrice` | dYdX `nextFundingRate` |
| ApeX Pro | `lastPrice`, fallback bid/ask mid or `markPrice` | ApeX `indexPrice` | ApeX `predictedFundingRate`, fallback `fundingRate` |
| Bybit | `lastPrice`, fallback bid/ask mid or `markPrice` | Bybit `indexPrice` | Bybit `fundingRate`, `nextFundingTime` |
| Binance USDⓈ-M | 24h ticker `lastPrice`, fallback bid/ask mid or `markPrice` | Binance `indexPrice` from premiumIndex | Binance `lastFundingRate`, `nextFundingTime` |
| Bitget Futures | `lastPr`, fallback bid/ask mid or `markPrice` | Bitget `indexPrice` | Bitget current funding endpoint, fallback ticker `fundingRate` |
| Gate Futures | `last`, fallback bid/ask mid or `mark_price` | Gate `index_price` | Gate `funding_rate`, next time from contract metadata when available |
| KuCoin Futures | `lastTradePrice`, fallback `markPrice` | KuCoin `indexPrice` | KuCoin `fundingFeeRate`, `nextFundingRateDateTime` |

## Native reference vs common reference

The edge should be read from the native reference first:

```text
OKX native spread = OKX perp vs OKX index
Hyperliquid native spread = Hyperliquid perp vs Hyperliquid oraclePx
Phantom route native spread = same Hyperliquid perp vs same Hyperliquid oraclePx
MetaMask route native spread = same Hyperliquid perp vs same Hyperliquid oraclePx
dYdX native spread = dYdX orderbook mid vs dYdX oraclePrice
ApeX native spread = ApeX perp price vs ApeX indexPrice
Bybit native spread = Bybit perp vs Bybit indexPrice
Binance native spread = Binance perp vs Binance indexPrice
Bitget native spread = Bitget perp vs Bitget indexPrice
Gate native spread = Gate perp vs Gate index_price
KuCoin native spread = KuCoin perp vs KuCoin indexPrice
```

Those are not the same benchmark. The dashboard also shows a separate **common ref** column:

```text
common_ref_px = median of loaded USD/USDT/USDC native references for the same base coin
```

The common reference is only a cross-venue sanity check. It is not an exchange settlement index and it is not what any venue necessarily uses for funding, mark price, liquidation, or contract mechanics.

If `Common status` is `cross-venue`, at least two venue/reference sources were loaded for that coin. If it says `single-source`, it is not a true cross-venue comparison.

## Signal columns

The key signal columns are intentionally near the left side of the table:

| Column | What it means |
|---|---|
| `Native spread bps` | Perp versus that venue's native index/oracle/reference. Positive = perp rich; negative = perp cheap. |
| `Funding bps` | Funding rate converted to bps. Positive = longs pay shorts; negative = shorts pay longs. |
| `Alignment` | Whether basis and funding point in the same direction. |
| `Signal read` | Plain-English scanner read such as `Short perp / long spot` or `Long perp / short spot`. |
| `Funding payer` | Who pays funding at the current/next funding rate. |
| `Time left` / `Next funding` | When the next funding event is expected, where the venue provides this. |
| `B/A or impact bps` | Rough executable friction check. |

## Alignment labels

The `Alignment` column combines native spread sign and funding sign:

| Alignment | Meaning | Natural relative-value direction |
|---|---|---|
| `rich + longs pay` | Perp above native reference and funding positive | Short perp / long spot or proxy |
| `cheap + shorts pay` | Perp below native reference and funding negative | Long perp / short spot or proxy |
| `mixed` | Basis and funding conflict | Usually lower priority / manual review |
| `basis only` | Spread exists but funding is missing | Watch/research only |
| `flat` | Spread and funding near zero | Usually ignore |

## Run it

### macOS / Linux

```bash
cd okx_perp_basis_dashboard_v4_1_routes
python3 app.py
```

### Windows PowerShell

```powershell
cd okx_perp_basis_dashboard_v4_1_routes
python app.py
```

Then open:

```text
http://127.0.0.1:8765
```

## Change the port

```bash
python3 app.py --port 9000
```

Then open:

```text
http://127.0.0.1:9000
```

## Environment overrides

The defaults are:

```text
OKX_BASE_URL=https://www.okx.com
HYPERLIQUID_BASE_URL=https://api.hyperliquid.xyz
DYDX_INDEXER_BASE_URL=https://indexer.dydx.trade
APEX_OMNI_BASE_URL=https://omni.apex.exchange
BYBIT_BASE_URL=https://api.bybit.com
BINANCE_USDM_BASE_URL=https://fapi.binance.com
BITGET_BASE_URL=https://api.bitget.com
GATE_BASE_URL=https://api.gateio.ws/api/v4
KUCOIN_FUTURES_BASE_URL=https://api-futures.kucoin.com
MAX_DYDX_ORDERBOOKS=90
MAX_APEX_SYMBOLS=120
```

You can override them if needed:

### macOS / Linux

```bash
MAX_DYDX_ORDERBOOKS=40 python3 app.py
```

### Windows PowerShell

```powershell
$env:MAX_DYDX_ORDERBOOKS="40"
python app.py
```

## Dashboard controls

- **Venues**: checkbox dropdown with OKX, Hyperliquid direct, Phantom route, MetaMask route, dYdX, ApeX Pro, Bybit, Binance USDⓈ-M, Bitget Futures, Gate Futures, and KuCoin Futures.
- **Quote**: ALL, USDT, USDC, USD, or BTC.
- **Rows**: max rows returned after ranking by native absolute spread.
- **Min abs spread bps**: hides small dislocations.
- **Min 24h base volume**: filters out low-volume perps.
- **Search**: filter by symbol, for example `BTC`, `ETH`, `SOL`.
- **Auto-refresh**: off, 5, 15, 30, or 60 seconds.
- **Download CSV**: exports the current table.

## Files

- `app.py` — the dashboard server and UI. Uses only Python standard library.
- `test_dashboard_logic.py` — unit tests for spread/ranking logic across included venues using mocked payloads.
- `requirements.txt` — empty on purpose; no third-party packages are needed.
- `run_dashboard.sh` — convenience launcher for macOS/Linux.
- `run_dashboard.bat` — convenience launcher for Windows.

## Notes before trading

This is an informational market-data dashboard. Before trading, independently verify live order book depth, fees, slippage, funding settlement timing, margin mode, contract size, and whether the spot or hedge leg is actually executable.

Public market data does not mean a product is available in your jurisdiction. Many offshore perpetual venues restrict U.S. users. Treat this as research unless you have a compliant execution route.
