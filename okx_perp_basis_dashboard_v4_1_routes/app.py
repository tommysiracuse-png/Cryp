#!/usr/bin/env python3
"""
Multi-Venue Perp vs Index/Oracle Basis Dashboard

Run:
    python app.py
Then open:
    http://127.0.0.1:8765

This is an informational market-data dashboard. It does not place trades and does not
need API keys. It uses public REST endpoints only for venue market data. It includes
CEX perps plus DEX perp venues where public perp price/reference/funding data exists.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

APP_VERSION = "4.1.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_CACHE_TTL_SECONDS = 8
DEFAULT_REQUEST_TIMEOUT_SECONDS = 12
OKX_BASE_URL = os.environ.get("OKX_BASE_URL", "https://www.okx.com").rstrip("/")
HYPERLIQUID_BASE_URL = os.environ.get("HYPERLIQUID_BASE_URL", "https://api.hyperliquid.xyz").rstrip("/")
BYBIT_BASE_URL = os.environ.get("BYBIT_BASE_URL", "https://api.bybit.com").rstrip("/")
BINANCE_USDM_BASE_URL = os.environ.get("BINANCE_USDM_BASE_URL", "https://fapi.binance.com").rstrip("/")
BITGET_BASE_URL = os.environ.get("BITGET_BASE_URL", "https://api.bitget.com").rstrip("/")
GATE_BASE_URL = os.environ.get("GATE_BASE_URL", "https://api.gateio.ws/api/v4").rstrip("/")
KUCOIN_FUTURES_BASE_URL = os.environ.get("KUCOIN_FUTURES_BASE_URL", "https://api-futures.kucoin.com").rstrip("/")
DYDX_INDEXER_BASE_URL = os.environ.get("DYDX_INDEXER_BASE_URL", "https://indexer.dydx.trade").rstrip("/")
APEX_OMNI_BASE_URL = os.environ.get("APEX_OMNI_BASE_URL", "https://omni.apex.exchange").rstrip("/")
MAX_DYDX_ORDERBOOKS = int(os.environ.get("MAX_DYDX_ORDERBOOKS", "90"))
MAX_APEX_SYMBOLS = int(os.environ.get("MAX_APEX_SYMBOLS", "120"))

SUPPORTED_QUOTES = ("USDT", "USDC", "USD", "BTC")
SUPPORTED_VENUES = (
    "ALL",
    "OKX",
    "HYPERLIQUID",
    "PHANTOM",
    "METAMASK",
    "BYBIT",
    "BINANCE_USDM",
    "BITGET",
    "GATE",
    "KUCOIN",
    "DYDX",
    "APEX",
)
# Default/all view uses primary data venues only. Phantom and MetaMask are wallet-route
# aliases for Hyperliquid market data, so they are visible options but not selected by
# default to avoid triplicating identical Hyperliquid markets.
DEFAULT_SELECTED_VENUES = (
    "OKX",
    "HYPERLIQUID",
    "BYBIT",
    "BINANCE_USDM",
    "BITGET",
    "GATE",
    "KUCOIN",
    "DYDX",
    "APEX",
)


class MarketDataError(RuntimeError):
    pass


class OKXAPIError(MarketDataError):
    pass


class HyperliquidAPIError(MarketDataError):
    pass


class BybitAPIError(MarketDataError):
    pass


class BinanceAPIError(MarketDataError):
    pass


class BitgetAPIError(MarketDataError):
    pass


class GateAPIError(MarketDataError):
    pass


class KuCoinAPIError(MarketDataError):
    pass


class DydxAPIError(MarketDataError):
    pass


class ApexAPIError(MarketDataError):
    pass


@dataclass
class CacheEntry:
    expires_at: float
    value: Any


class TTLCache:
    """Tiny thread-safe TTL cache for public API responses."""

    def __init__(self, ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._data: Dict[str, CacheEntry] = {}

    def get_or_set(self, key: str, loader) -> Any:
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry and entry.expires_at > now:
                return entry.value

        value = loader()
        with self._lock:
            self._data[key] = CacheEntry(expires_at=now + self.ttl_seconds, value=value)
        return value

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


CACHE = TTLCache(ttl_seconds=int(os.environ.get("CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS)))


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now_dt().strftime("%Y-%m-%d %H:%M:%S UTC")


def ms_to_utc(ms: Any) -> Optional[str]:
    try:
        if ms in (None, ""):
            return None
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return None


def ms_until(ms: Any) -> Optional[float]:
    try:
        if ms in (None, ""):
            return None
        return (int(ms) / 1000) - time.time()
    except Exception:
        return None


def epoch_to_utc(value: Any) -> Optional[str]:
    """Convert either epoch seconds or epoch milliseconds to a UTC display string."""
    try:
        if value in (None, ""):
            return None
        ts = float(value)
        if ts > 10_000_000_000:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return None


def epoch_until(value: Any) -> Optional[float]:
    """Return seconds until an epoch seconds-or-ms timestamp."""
    try:
        if value in (None, ""):
            return None
        ts = float(value)
        if ts > 10_000_000_000:
            ts = ts / 1000.0
        return ts - time.time()
    except Exception:
        return None


def parse_exchange_time_to_utc(value: Any) -> Optional[str]:
    """Best-effort conversion for exchange times: epoch ms/sec, ISO strings, or HH:MM:SS UTC."""
    try:
        if value in (None, ""):
            return None
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return epoch_to_utc(value)
        text = str(value).strip()
        # ISO string, including a trailing Z.
        if "T" in text or "-" in text:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        # Time-only strings such as ApeX's "10:00:00" are interpreted as the next UTC occurrence.
        parts = text.split(":")
        if len(parts) >= 2:
            h = int(parts[0])
            m = int(parts[1])
            sec = int(parts[2]) if len(parts) >= 3 else 0
            now = utc_now_dt()
            dt = now.replace(hour=h, minute=m, second=sec, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return None
    return None


def parse_exchange_time_until(value: Any) -> Optional[float]:
    try:
        if value in (None, ""):
            return None
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return epoch_until(value)
        text = str(value).strip()
        if "T" in text or "-" in text:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).timestamp() - time.time()
        parts = text.split(":")
        if len(parts) >= 2:
            h = int(parts[0])
            m = int(parts[1])
            sec = int(parts[2]) if len(parts) >= 3 else 0
            now = utc_now_dt()
            dt = now.replace(hour=h, minute=m, second=sec, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt.timestamp() - time.time()
    except Exception:
        return None
    return None


def interval_label_from_ms(ms: Any) -> str:
    x = safe_float(ms)
    if x is None or x <= 0:
        return ""
    hours = x / 1000.0 / 3600.0
    if abs(hours - round(hours)) < 1e-9:
        return f"{int(round(hours))}h"
    return f"{hours:.2f}h"


def interval_label_from_seconds(seconds: Any) -> str:
    x = safe_float(seconds)
    if x is None or x <= 0:
        return ""
    hours = x / 3600.0
    if abs(hours - round(hours)) < 1e-9:
        return f"{int(round(hours))}h"
    return f"{hours:.2f}h"


def next_hour_ms() -> int:
    """Hyperliquid funding settles hourly; use the next UTC hour as the display time."""
    now = utc_now_dt()
    nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return int(nxt.timestamp() * 1000)


def seconds_to_human(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    sign = "" if seconds >= 0 else "-"
    seconds = abs(seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    if hours:
        return f"{sign}{hours}h {minutes}m"
    return f"{sign}{minutes}m"


def safe_float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        x = float(value)
        if math.isnan(x) or math.isinf(x):
            return None
        return x
    except Exception:
        return None


def signed_bps(rate: Optional[float]) -> Optional[float]:
    return rate * 10_000.0 if rate is not None else None


def format_url(base_url: str, path: str, params: Optional[Mapping[str, str]] = None) -> str:
    query = urllib.parse.urlencode(params or {})
    return f"{base_url}{path}" + (f"?{query}" if query else "")


def fetch_json_get(base_url: str, path: str, params: Optional[Mapping[str, str]], user_agent: str) -> Dict[str, Any]:
    url = format_url(base_url, path, params)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise MarketDataError(f"HTTP {exc.code} for {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise MarketDataError(f"Network error calling {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise MarketDataError(f"Timeout calling {url}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        preview = raw[:200].decode("utf-8", errors="replace")
        raise MarketDataError(f"Non-JSON response for {url}: {preview}") from exc
    return payload


def fetch_json_post(base_url: str, path: str, payload: Mapping[str, Any], user_agent: str) -> Any:
    url = f"{base_url}{path}"
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise MarketDataError(f"HTTP {exc.code} for {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise MarketDataError(f"Network error calling {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise MarketDataError(f"Timeout calling {url}") from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        preview = raw[:200].decode("utf-8", errors="replace")
        raise MarketDataError(f"Non-JSON response for {url}: {preview}") from exc



def data_as_list(data: Any) -> List[Dict[str, Any]]:
    """Normalize exchange response data into a list of dict rows."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        # Some APIs return a dict for one symbol even when the endpoint name says "all".
        return [data]
    return []


def first_float(*values: Any) -> Optional[float]:
    for value in values:
        x = safe_float(value)
        if x is not None:
            return x
    return None


def mid_price(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return None
    return (bid + ask) / 2.0


def split_symbol_by_quote(symbol: str, quotes: Iterable[str] = SUPPORTED_QUOTES) -> Tuple[str, str]:
    """Best-effort split for compact symbols like BTCUSDT or ETHUSDC."""
    upper = (symbol or "").upper()
    for q in sorted(quotes, key=len, reverse=True):
        if upper.endswith(q):
            return upper[:-len(q)], q
    return upper, ""


def standard_row(
    *,
    venue: str,
    venue_id: str,
    market_kind: str,
    inst_id: str,
    base: str,
    quote: str,
    index_id: str,
    index_kind: str,
    perp_price: float,
    perp_price_source: str,
    index_price: float,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    book_spread_label: str = "bid/ask",
    vol_base_24h: Optional[float] = None,
    vol_usd_24h: Optional[float] = None,
    vol_contracts_24h: Optional[float] = None,
    open_interest: Optional[float] = None,
    ticker_time_utc: Optional[str] = None,
    index_time_utc: Optional[str] = None,
    funding_rate: Optional[float] = None,
    settled_funding_rate: Optional[float] = None,
    funding_time_utc: Optional[str] = None,
    next_funding_time_utc: Optional[str] = None,
    time_to_funding: Optional[str] = None,
    funding_interval: str = "",
    state: str = "unknown",
    ct_type: str = "perp",
    ct_val: str = "",
    ct_val_ccy: str = "",
    min_sz: str = "",
    tick_sz: str = "",
    max_leverage: Any = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    spread = (perp_price / index_price - 1.0) * 10_000.0
    row = {
        "venue": venue,
        "venue_id": venue_id,
        "market_kind": market_kind,
        "inst_id": inst_id,
        "base": base,
        "quote": quote,
        "index_id": index_id,
        "index_kind": index_kind,
        "perp_last": perp_price,
        "perp_price_source": perp_price_source,
        "index_price": index_price,
        "spread_bps": spread,
        "abs_spread_bps": abs(spread),
        "basis_label": basis_label(spread),
        "bid": bid,
        "ask": ask,
        "book_spread_bps": book_spread_bps(bid, ask),
        "book_spread_label": book_spread_label,
        "vol_base_24h": vol_base_24h,
        "vol_usd_24h": vol_usd_24h,
        "vol_contracts_24h": vol_contracts_24h,
        "open_interest": open_interest,
        "ticker_time_utc": ticker_time_utc,
        "index_time_utc": index_time_utc,
        "funding_rate_bps": signed_bps(funding_rate),
        "settled_funding_bps": signed_bps(settled_funding_rate),
        "funding_payer": funding_payer_label(funding_rate),
        "funding_time_utc": funding_time_utc,
        "next_funding_time_utc": next_funding_time_utc,
        "time_to_funding": time_to_funding,
        "funding_interval": funding_interval,
        "alignment": alignment_label(spread, signed_bps(funding_rate)),
        "state": state,
        "ct_type": ct_type,
        "ct_val": ct_val,
        "ct_val_ccy": ct_val_ccy,
        "min_sz": min_sz,
        "tick_sz": tick_sz,
        "max_leverage": max_leverage or "",
    }
    if extra:
        row.update(extra)
    return row


# -----------------------------
# OKX public data
# -----------------------------


def fetch_okx(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            OKX_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise OKXAPIError(str(exc)) from exc

    if payload.get("code") != "0":
        url = format_url(OKX_BASE_URL, path, params)
        raise OKXAPIError(f"OKX API error for {url}: code={payload.get('code')} msg={payload.get('msg')}")
    return payload


def cached_fetch_okx(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"okx:{key}", lambda: fetch_okx(path, params))


def get_swap_tickers() -> List[Dict[str, Any]]:
    payload = cached_fetch_okx("market:tickers:SWAP", "/api/v5/market/tickers", {"instType": "SWAP"})
    return list(payload.get("data") or [])


def get_swap_instruments() -> List[Dict[str, Any]]:
    payload = cached_fetch_okx("public:instruments:SWAP", "/api/v5/public/instruments", {"instType": "SWAP"})
    return list(payload.get("data") or [])


def get_index_tickers_for_quote(quote: str) -> List[Dict[str, Any]]:
    payload = cached_fetch_okx(
        f"market:index-tickers:{quote}",
        "/api/v5/market/index-tickers",
        {"quoteCcy": quote},
    )
    return list(payload.get("data") or [])


def get_index_tickers(quotes: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    indexes: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    for quote in quotes:
        try:
            for row in get_index_tickers_for_quote(quote):
                inst_id = row.get("instId")
                if inst_id:
                    indexes[inst_id] = row
        except Exception as exc:
            errors.append(f"{quote}: {exc}")
    if not indexes and errors:
        raise OKXAPIError("Could not fetch OKX index tickers: " + "; ".join(errors))
    return indexes


def get_funding_rates_any() -> Dict[str, Dict[str, Any]]:
    """Fetch OKX funding rates for swaps. If OKX changes ANY behavior, return empty map."""
    try:
        payload = cached_fetch_okx("public:funding-rate:ANY", "/api/v5/public/funding-rate", {"instId": "ANY"})
    except Exception:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in payload.get("data") or []:
        inst_id = row.get("instId")
        if inst_id:
            out[inst_id] = row
    return out


def parse_swap_inst_id(inst_id: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (base, quote, index_inst_id) for e.g. BTC-USDT-SWAP -> BTC, USDT, BTC-USDT."""
    if not inst_id.endswith("-SWAP"):
        return None, None, None
    parts = inst_id.split("-")
    if len(parts) < 3:
        return None, None, None
    quote = parts[-2]
    base = "-".join(parts[:-2])
    index_id = "-".join(parts[:-1])
    return base, quote, index_id


# -----------------------------
# Hyperliquid DEX perp public data
# -----------------------------


def fetch_hyperliquid_info(request_body: Mapping[str, Any]) -> Any:
    try:
        return fetch_json_post(
            HYPERLIQUID_BASE_URL,
            "/info",
            request_body,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise HyperliquidAPIError(str(exc)) from exc


def get_hyperliquid_meta_and_asset_ctxs() -> Any:
    # First/default Hyperliquid perp dex.
    return CACHE.get_or_set(
        "hyperliquid:metaAndAssetCtxs",
        lambda: fetch_hyperliquid_info({"type": "metaAndAssetCtxs"}),
    )


def split_hyperliquid_meta_and_ctxs(payload: Any) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Return (meta, asset_contexts) from Hyperliquid metaAndAssetCtxs response."""
    if not isinstance(payload, list) or len(payload) < 2:
        raise HyperliquidAPIError("Unexpected Hyperliquid metaAndAssetCtxs response shape")
    meta = payload[0]
    ctxs = payload[1]
    if not isinstance(meta, dict) or not isinstance(ctxs, list):
        raise HyperliquidAPIError("Unexpected Hyperliquid metaAndAssetCtxs response data types")
    return meta, [x if isinstance(x, dict) else {} for x in ctxs]


# -----------------------------
# Row math shared by venues
# -----------------------------


def funding_payer_label(funding_rate: Optional[float]) -> str:
    if funding_rate is None:
        return "unknown"
    if funding_rate > 0:
        return "longs pay shorts"
    if funding_rate < 0:
        return "shorts pay longs"
    return "flat"


def basis_label(spread_bps: Optional[float]) -> str:
    if spread_bps is None:
        return "unknown"
    if spread_bps > 0:
        return "perp rich"
    if spread_bps < 0:
        return "perp cheap"
    return "flat"


def alignment_label(spread_bps: Optional[float], funding_bps: Optional[float]) -> str:
    if spread_bps is None or funding_bps is None:
        return "basis only"
    if spread_bps > 0 and funding_bps > 0:
        return "rich + longs pay"
    if spread_bps < 0 and funding_bps < 0:
        return "cheap + shorts pay"
    if abs(spread_bps) < 0.01 and abs(funding_bps) < 0.01:
        return "flat"
    return "mixed"


def signal_action_label(spread_bps: Optional[float], funding_bps: Optional[float]) -> str:
    """Plain-English directional read for the visible signal column.

    This is a scanner hint, not a trading instruction. It combines the native
    perp-vs-reference spread with the funding sign.
    """
    if spread_bps is None:
        return "No basis signal"
    if funding_bps is None:
        if spread_bps > 0:
            return "Basis: short rich perp"
        if spread_bps < 0:
            return "Basis: long cheap perp"
        return "No clear trade"
    if abs(spread_bps) < 0.01 and abs(funding_bps) < 0.01:
        return "No clear trade"
    if spread_bps > 0 and funding_bps > 0:
        return "Short perp / long spot"
    if spread_bps < 0 and funding_bps < 0:
        return "Long perp / short spot"
    if spread_bps > 0 and funding_bps < 0:
        return "Basis short; funding drag"
    if spread_bps < 0 and funding_bps > 0:
        return "Basis long; funding drag"
    if spread_bps > 0:
        return "Basis: short rich perp"
    if spread_bps < 0:
        return "Basis: long cheap perp"
    return "No clear trade"


def book_spread_bps(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return None
    low = min(bid, ask)
    high = max(bid, ask)
    mid = (low + high) / 2.0
    if mid <= 0:
        return None
    return (high - low) / mid * 10_000.0


def row_passes_search(search_lc: str, *values: Any) -> bool:
    if not search_lc:
        return True
    return any(search_lc in str(v or "").lower() for v in values)


def combine_rows(
    tickers: List[Dict[str, Any]],
    indexes: Mapping[str, Dict[str, Any]],
    instruments: Mapping[str, Dict[str, Any]],
    funding: Mapping[str, Dict[str, Any]],
    quote_filter: str = "USDT",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Combine OKX swap ticker rows with OKX index and funding rows."""
    skipped = {
        "bad_inst_id": 0,
        "quote_filter": 0,
        "no_index": 0,
        "bad_price": 0,
        "not_live": 0,
        "abs_filter": 0,
        "volume_filter": 0,
        "search_filter": 0,
    }
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    for ticker in tickers:
        inst_id = ticker.get("instId", "")
        base, quote, index_id = parse_swap_inst_id(inst_id)
        if not base or not quote or not index_id:
            skipped["bad_inst_id"] += 1
            continue

        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue

        instrument = instruments.get(inst_id, {})
        state = instrument.get("state") or ""
        if only_live and state and state != "live":
            skipped["not_live"] += 1
            continue

        if not row_passes_search(search_lc, inst_id, base, quote, "OKX"):
            skipped["search_filter"] += 1
            continue

        idx = indexes.get(index_id)
        if not idx:
            skipped["no_index"] += 1
            continue

        perp_last = safe_float(ticker.get("last"))
        idx_price = safe_float(idx.get("idxPx"))
        if perp_last is None or idx_price is None or idx_price <= 0:
            skipped["bad_price"] += 1
            continue

        spread = (perp_last / idx_price - 1.0) * 10_000.0
        abs_spread = abs(spread)
        if abs_spread < min_abs_bps:
            skipped["abs_filter"] += 1
            continue

        vol_base = safe_float(ticker.get("volCcy24h"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue

        bid = safe_float(ticker.get("bidPx"))
        ask = safe_float(ticker.get("askPx"))
        funding_row = funding.get(inst_id, {})
        funding_rate = safe_float(funding_row.get("fundingRate"))
        funding_rate_bps = signed_bps(funding_rate)
        next_funding_ms = funding_row.get("nextFundingTime") or funding_row.get("fundingTime")
        seconds_to_funding = ms_until(next_funding_ms)
        settled = safe_float(funding_row.get("settFundingRate"))

        row = {
            "venue": "OKX",
            "venue_id": "OKX",
            "market_kind": "okx_swap",
            "inst_id": inst_id,
            "base": base,
            "quote": quote,
            "index_id": index_id,
            "index_kind": "OKX index",
            "perp_last": perp_last,
            "perp_price_source": "last",
            "index_price": idx_price,
            "spread_bps": spread,
            "abs_spread_bps": abs_spread,
            "basis_label": basis_label(spread),
            "bid": bid,
            "ask": ask,
            "book_spread_bps": book_spread_bps(bid, ask),
            "book_spread_label": "bid/ask",
            "vol_base_24h": vol_base,
            "vol_usd_24h": None,
            "vol_contracts_24h": safe_float(ticker.get("vol24h")),
            "open_interest": None,
            "ticker_time_utc": ms_to_utc(ticker.get("ts")),
            "index_time_utc": ms_to_utc(idx.get("ts")),
            "funding_rate_bps": funding_rate_bps,
            "settled_funding_bps": signed_bps(settled),
            "funding_payer": funding_payer_label(funding_rate),
            "funding_time_utc": ms_to_utc(funding_row.get("fundingTime")),
            "next_funding_time_utc": ms_to_utc(next_funding_ms),
            "time_to_funding": seconds_to_human(seconds_to_funding),
            "funding_interval": "OKX contract interval",
            "alignment": alignment_label(spread, funding_rate_bps),
            "state": state or "unknown",
            "ct_type": instrument.get("ctType") or "",
            "ct_val": instrument.get("ctVal") or "",
            "ct_val_ccy": instrument.get("ctValCcy") or "",
            "min_sz": instrument.get("minSz") or "",
            "tick_sz": instrument.get("tickSz") or "",
            "max_leverage": "",
        }
        rows.append(row)

    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def combine_hyperliquid_rows(
    meta_and_ctxs_payload: Any,
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Build Hyperliquid perp rows using mid/mark price vs oracle price."""
    skipped = {
        "bad_payload": 0,
        "quote_filter": 0,
        "bad_price": 0,
        "not_live": 0,
        "abs_filter": 0,
        "volume_filter": 0,
        "search_filter": 0,
        "missing_context": 0,
    }
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    try:
        meta, ctxs = split_hyperliquid_meta_and_ctxs(meta_and_ctxs_payload)
    except Exception:
        skipped["bad_payload"] += 1
        raise

    universe = meta.get("universe") or []
    if not isinstance(universe, list):
        raise HyperliquidAPIError("Unexpected Hyperliquid universe shape")

    next_ms = next_hour_ms()

    for i, asset in enumerate(universe):
        if not isinstance(asset, dict):
            continue
        coin = asset.get("name")
        if not coin:
            continue

        # Hyperliquid perps are USD/USDC-margined. For filtering, allow either USD or USDC.
        quote = "USDC"
        if quote_filter not in ("ALL", "USDC", "USD"):
            skipped["quote_filter"] += 1
            continue

        state = "delisted" if asset.get("isDelisted") else "live"
        if only_live and state != "live":
            skipped["not_live"] += 1
            continue

        inst_id = f"{coin}-USD-PERP"
        index_id = f"{coin}-ORACLE"
        if not row_passes_search(search_lc, inst_id, coin, quote, "PHANTOM", "HYPERLIQUID"):
            skipped["search_filter"] += 1
            continue

        if i >= len(ctxs):
            skipped["missing_context"] += 1
            continue
        ctx = ctxs[i]

        mid_px = safe_float(ctx.get("midPx"))
        mark_px = safe_float(ctx.get("markPx"))
        oracle_px = safe_float(ctx.get("oraclePx"))
        perp_px = mid_px if mid_px is not None else mark_px
        price_source = "midPx" if mid_px is not None else "markPx"
        if perp_px is None or oracle_px is None or oracle_px <= 0:
            skipped["bad_price"] += 1
            continue

        spread = (perp_px / oracle_px - 1.0) * 10_000.0
        abs_spread = abs(spread)
        if abs_spread < min_abs_bps:
            skipped["abs_filter"] += 1
            continue

        day_ntl_vlm = safe_float(ctx.get("dayNtlVlm"))
        vol_base = safe_float(ctx.get("dayBaseVlm"))
        if vol_base is None and day_ntl_vlm is not None and oracle_px > 0:
            vol_base = day_ntl_vlm / oracle_px
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue

        impact = ctx.get("impactPxs")
        impact_bid = None
        impact_ask = None
        if isinstance(impact, list) and len(impact) >= 2:
            a = safe_float(impact[0])
            b = safe_float(impact[1])
            if a is not None and b is not None:
                impact_bid = min(a, b)
                impact_ask = max(a, b)

        funding_rate = safe_float(ctx.get("funding"))
        funding_rate_bps = signed_bps(funding_rate)
        premium = safe_float(ctx.get("premium"))

        row = {
            "venue": "Hyperliquid",
            "venue_id": "HYPERLIQUID",
            "market_kind": "hyperliquid_perp",
            "inst_id": inst_id,
            "base": coin,
            "quote": quote,
            "index_id": index_id,
            "index_kind": "Hyperliquid oracle",
            "perp_last": perp_px,
            "perp_price_source": price_source,
            "index_price": oracle_px,
            "spread_bps": spread,
            "abs_spread_bps": abs_spread,
            "basis_label": basis_label(spread),
            "bid": impact_bid,
            "ask": impact_ask,
            "book_spread_bps": book_spread_bps(impact_bid, impact_ask),
            "book_spread_label": "impact",
            "vol_base_24h": vol_base,
            "vol_usd_24h": day_ntl_vlm,
            "vol_contracts_24h": None,
            "open_interest": safe_float(ctx.get("openInterest")),
            "ticker_time_utc": utc_now_iso(),
            "index_time_utc": utc_now_iso(),
            "funding_rate_bps": funding_rate_bps,
            "settled_funding_bps": None,
            "funding_payer": funding_payer_label(funding_rate),
            "funding_time_utc": None,
            "next_funding_time_utc": ms_to_utc(next_ms),
            "time_to_funding": seconds_to_human(ms_until(next_ms)),
            "funding_interval": "hourly",
            "alignment": alignment_label(spread, funding_rate_bps),
            "state": state,
            "ct_type": "perp",
            "ct_val": "",
            "ct_val_ccy": "USDC",
            "min_sz": "",
            "tick_sz": "",
            "max_leverage": asset.get("maxLeverage") or "",
            "premium_bps": signed_bps(premium),
        }
        rows.append(row)

    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def clone_hyperliquid_rows_for_route(
    rows: List[Dict[str, Any]],
    venue_id: str,
    venue_name: str,
    route_name: str,
) -> List[Dict[str, Any]]:
    """Clone Hyperliquid market-data rows for wallet routes such as Phantom/MetaMask.

    Phantom and MetaMask do not provide independent perp/index/funding feeds for this
    scanner; they route to Hyperliquid. These clones keep the underlying reference
    source tagged as Hyperliquid so common-reference medians are not overweighted.
    """
    cloned: List[Dict[str, Any]] = []
    for row in rows:
        r = dict(row)
        r["venue"] = venue_name
        r["venue_id"] = venue_id
        r["route"] = route_name
        r["underlying_data_source"] = "Hyperliquid"
        r["reference_venue_id"] = "HYPERLIQUID"
        r["market_kind"] = "hyperliquid_perp_wallet_route"
        r["index_kind"] = "Hyperliquid oracle via wallet route"
        r["perp_price_source"] = f"Hyperliquid {row.get('perp_price_source') or 'price'}"
        cloned.append(r)
    return cloned


# -----------------------------
# Bybit, Binance, Bitget, Gate, KuCoin public data
# -----------------------------


def fetch_bybit(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            BYBIT_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise BybitAPIError(str(exc)) from exc
    if payload.get("retCode") != 0:
        raise BybitAPIError(f"Bybit API error for {path}: retCode={payload.get('retCode')} msg={payload.get('retMsg')}")
    return payload


def cached_fetch_bybit(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"bybit:{key}", lambda: fetch_bybit(path, params))


def get_bybit_linear_tickers() -> List[Dict[str, Any]]:
    payload = cached_fetch_bybit("market:tickers:linear", "/v5/market/tickers", {"category": "linear"})
    return data_as_list((payload.get("result") or {}).get("list"))


def get_bybit_linear_instruments() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    cursor = ""
    for page in range(10):
        params = {"category": "linear", "limit": "1000"}
        if cursor:
            params["cursor"] = cursor
        payload = cached_fetch_bybit(f"market:instruments:linear:{cursor or 'first'}", "/v5/market/instruments-info", params)
        result = payload.get("result") or {}
        rows.extend(data_as_list(result.get("list")))
        next_cursor = result.get("nextPageCursor") or ""
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return rows


def combine_bybit_rows(
    tickers: List[Dict[str, Any]],
    instruments: Mapping[str, Dict[str, Any]],
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {"quote_filter": 0, "not_perp": 0, "not_live": 0, "bad_price": 0, "abs_filter": 0, "volume_filter": 0, "search_filter": 0}
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    for ticker in tickers:
        symbol = ticker.get("symbol") or ""
        inst = instruments.get(symbol, {})
        contract_type = inst.get("contractType") or ""
        if contract_type and contract_type != "LinearPerpetual":
            skipped["not_perp"] += 1
            continue
        state = inst.get("status") or "Trading"
        if only_live and state and state != "Trading":
            skipped["not_live"] += 1
            continue
        base = inst.get("baseCoin") or split_symbol_by_quote(symbol)[0]
        quote = inst.get("quoteCoin") or split_symbol_by_quote(symbol)[1]
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        if not row_passes_search(search_lc, symbol, base, quote, "BYBIT"):
            skipped["search_filter"] += 1
            continue

        bid = safe_float(ticker.get("bid1Price"))
        ask = safe_float(ticker.get("ask1Price"))
        perp_px = first_float(ticker.get("lastPrice"), mid_price(bid, ask), ticker.get("markPrice"))
        source = "lastPrice" if safe_float(ticker.get("lastPrice")) is not None else ("bid/ask mid" if mid_price(bid, ask) is not None else "markPrice")
        index_px = safe_float(ticker.get("indexPrice"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = safe_float(ticker.get("volume24h"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        funding_rate = safe_float(ticker.get("fundingRate"))
        next_funding = ticker.get("nextFundingTime")
        interval = ticker.get("fundingIntervalHour")
        funding_interval = f"{interval}h" if interval not in (None, "") else ""
        row = standard_row(
            venue="Bybit",
            venue_id="BYBIT",
            market_kind="bybit_linear_perp",
            inst_id=symbol,
            base=base,
            quote=quote,
            index_id=f"{base}-{quote}-BYBIT-INDEX",
            index_kind="Bybit index",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base,
            vol_usd_24h=safe_float(ticker.get("turnover24h")),
            open_interest=safe_float(ticker.get("openInterest")),
            ticker_time_utc=utc_now_iso(),
            index_time_utc=utc_now_iso(),
            funding_rate=funding_rate,
            next_funding_time_utc=ms_to_utc(next_funding),
            time_to_funding=seconds_to_human(ms_until(next_funding)),
            funding_interval=funding_interval,
            state=state,
            ct_type=contract_type or "LinearPerpetual",
            ct_val=inst.get("contractSize") or "",
            ct_val_ccy=quote,
            min_sz=((inst.get("lotSizeFilter") or {}).get("minOrderQty") if isinstance(inst.get("lotSizeFilter"), dict) else "") or "",
            tick_sz=((inst.get("priceFilter") or {}).get("tickSize") if isinstance(inst.get("priceFilter"), dict) else "") or "",
            max_leverage=((inst.get("leverageFilter") or {}).get("maxLeverage") if isinstance(inst.get("leverageFilter"), dict) else "") or "",
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def fetch_binance_usdm(path: str, params: Optional[Mapping[str, str]] = None) -> Any:
    try:
        return fetch_json_get(
            BINANCE_USDM_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise BinanceAPIError(str(exc)) from exc


def cached_fetch_binance_usdm(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Any:
    return CACHE.get_or_set(f"binance_usdm:{key}", lambda: fetch_binance_usdm(path, params))


def get_binance_premium_index() -> List[Dict[str, Any]]:
    return data_as_list(cached_fetch_binance_usdm("premiumIndex", "/fapi/v1/premiumIndex", None))


def get_binance_exchange_info() -> Dict[str, Any]:
    payload = cached_fetch_binance_usdm("exchangeInfo", "/fapi/v1/exchangeInfo", None)
    if not isinstance(payload, dict):
        raise BinanceAPIError("Unexpected Binance exchangeInfo response shape")
    return payload


def get_binance_book_tickers() -> Dict[str, Dict[str, Any]]:
    rows = data_as_list(cached_fetch_binance_usdm("bookTicker", "/fapi/v1/ticker/bookTicker", None))
    return {r.get("symbol"): r for r in rows if r.get("symbol")}


def get_binance_24hr_tickers() -> Dict[str, Dict[str, Any]]:
    rows = data_as_list(cached_fetch_binance_usdm("24hr", "/fapi/v1/ticker/24hr", None))
    return {r.get("symbol"): r for r in rows if r.get("symbol")}


def combine_binance_rows(
    premium_rows: List[Dict[str, Any]],
    exchange_info: Mapping[str, Any],
    book_tickers: Mapping[str, Dict[str, Any]],
    tickers_24h: Mapping[str, Dict[str, Any]],
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {"quote_filter": 0, "not_perp": 0, "not_live": 0, "bad_price": 0, "abs_filter": 0, "volume_filter": 0, "search_filter": 0, "no_instrument": 0}
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()
    inst_map = {r.get("symbol"): r for r in data_as_list(exchange_info.get("symbols")) if r.get("symbol")}

    for prem in premium_rows:
        symbol = prem.get("symbol") or ""
        inst = inst_map.get(symbol)
        if not inst:
            skipped["no_instrument"] += 1
            continue
        if inst.get("contractType") != "PERPETUAL":
            skipped["not_perp"] += 1
            continue
        state = inst.get("status") or "unknown"
        if only_live and state != "TRADING":
            skipped["not_live"] += 1
            continue
        base = inst.get("baseAsset") or split_symbol_by_quote(symbol)[0]
        quote = inst.get("quoteAsset") or split_symbol_by_quote(symbol)[1]
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        if not row_passes_search(search_lc, symbol, base, quote, "BINANCE"):
            skipped["search_filter"] += 1
            continue

        book = book_tickers.get(symbol, {})
        t24 = tickers_24h.get(symbol, {})
        bid = safe_float(book.get("bidPrice"))
        ask = safe_float(book.get("askPrice"))
        mid = mid_price(bid, ask)
        perp_px = first_float(t24.get("lastPrice"), mid, prem.get("markPrice"))
        source = "lastPrice" if safe_float(t24.get("lastPrice")) is not None else ("bid/ask mid" if mid is not None else "markPrice")
        index_px = safe_float(prem.get("indexPrice"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = safe_float(t24.get("volume"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        row = standard_row(
            venue="Binance USDⓈ-M",
            venue_id="BINANCE_USDM",
            market_kind="binance_usdm_perp",
            inst_id=symbol,
            base=base,
            quote=quote,
            index_id=f"{base}-{quote}-BINANCE-INDEX",
            index_kind="Binance USDⓈ-M indexPrice",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base,
            vol_usd_24h=safe_float(t24.get("quoteVolume")),
            vol_contracts_24h=safe_float(t24.get("count")),
            ticker_time_utc=ms_to_utc(prem.get("time")),
            index_time_utc=ms_to_utc(prem.get("time")),
            funding_rate=safe_float(prem.get("lastFundingRate")),
            next_funding_time_utc=ms_to_utc(prem.get("nextFundingTime")),
            time_to_funding=seconds_to_human(ms_until(prem.get("nextFundingTime"))),
            funding_interval="see nextFundingTime",
            state=state,
            ct_type=inst.get("contractType") or "PERPETUAL",
            ct_val=inst.get("contractSize") or "",
            ct_val_ccy=quote,
            tick_sz=next((f.get("tickSize") for f in inst.get("filters", []) if isinstance(f, dict) and f.get("filterType") == "PRICE_FILTER"), ""),
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def fetch_bitget(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            BITGET_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise BitgetAPIError(str(exc)) from exc
    if payload.get("code") != "00000":
        raise BitgetAPIError(f"Bitget API error for {path}: code={payload.get('code')} msg={payload.get('msg')}")
    return payload


def cached_fetch_bitget(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"bitget:{key}", lambda: fetch_bitget(path, params))


BITGET_PRODUCT_TYPES = ("USDT-FUTURES", "USDC-FUTURES")


def get_bitget_tickers(product_type: str) -> List[Dict[str, Any]]:
    payload = cached_fetch_bitget(f"tickers:{product_type}", "/api/v2/mix/market/tickers", {"productType": product_type})
    return data_as_list(payload.get("data"))


def get_bitget_contracts(product_type: str) -> List[Dict[str, Any]]:
    payload = cached_fetch_bitget(f"contracts:{product_type}", "/api/v2/mix/market/contracts", {"productType": product_type})
    return data_as_list(payload.get("data"))


def get_bitget_funding(product_type: str) -> Dict[str, Dict[str, Any]]:
    try:
        payload = cached_fetch_bitget(f"current-fund-rate:{product_type}", "/api/v2/mix/market/current-fund-rate", {"productType": product_type})
        return {r.get("symbol"): r for r in data_as_list(payload.get("data")) if r.get("symbol")}
    except Exception:
        return {}


def combine_bitget_rows(
    tickers: List[Dict[str, Any]],
    contracts: Mapping[str, Dict[str, Any]],
    funding: Mapping[str, Dict[str, Any]],
    product_type: str,
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {"quote_filter": 0, "delivery": 0, "not_live": 0, "bad_price": 0, "abs_filter": 0, "volume_filter": 0, "search_filter": 0}
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    for ticker in tickers:
        symbol = ticker.get("symbol") or ""
        contract = contracts.get(symbol, {})
        if ticker.get("deliveryTime") not in (None, "", "0"):
            skipped["delivery"] += 1
            continue
        base = contract.get("baseCoin") or split_symbol_by_quote(symbol)[0]
        quote = contract.get("quoteCoin") or ("USDC" if product_type.upper().startswith("USDC") else "USDT")
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        state = contract.get("symbolStatus") or ticker.get("deliveryStatus") or "normal"
        if only_live and str(state).lower() not in ("normal", "trading", "live", "online", "delivery_normal", "listed"):
            skipped["not_live"] += 1
            continue
        if not row_passes_search(search_lc, symbol, base, quote, "BITGET"):
            skipped["search_filter"] += 1
            continue
        bid = safe_float(ticker.get("bidPr"))
        ask = safe_float(ticker.get("askPr"))
        perp_px = first_float(ticker.get("lastPr"), mid_price(bid, ask), ticker.get("markPrice"))
        source = "lastPr" if safe_float(ticker.get("lastPr")) is not None else ("bid/ask mid" if mid_price(bid, ask) is not None else "markPrice")
        index_px = safe_float(ticker.get("indexPrice"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = safe_float(ticker.get("baseVolume"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        frow = funding.get(symbol, {})
        funding_rate = first_float(frow.get("fundingRate"), ticker.get("fundingRate"))
        next_funding = frow.get("nextUpdate")
        interval = frow.get("fundingRateInterval")
        funding_interval = f"{interval}h" if interval not in (None, "") else ""
        row = standard_row(
            venue="Bitget Futures",
            venue_id="BITGET",
            market_kind="bitget_mix_perp",
            inst_id=symbol,
            base=base,
            quote=quote,
            index_id=f"{base}-{quote}-BITGET-INDEX",
            index_kind="Bitget indexPrice",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base,
            vol_usd_24h=first_float(ticker.get("usdtVolume"), ticker.get("quoteVolume")),
            open_interest=safe_float(ticker.get("holdingAmount")),
            ticker_time_utc=ms_to_utc(ticker.get("ts")),
            index_time_utc=ms_to_utc(ticker.get("ts")),
            funding_rate=funding_rate,
            next_funding_time_utc=ms_to_utc(next_funding),
            time_to_funding=seconds_to_human(ms_until(next_funding)),
            funding_interval=funding_interval,
            state=state,
            ct_type=product_type,
            ct_val=contract.get("sizeMultiplier") or "",
            ct_val_ccy=quote,
            min_sz=contract.get("minTradeNum") or "",
            tick_sz=contract.get("pricePlace") or contract.get("priceEndStep") or "",
            max_leverage=contract.get("maxLever") or "",
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def fetch_gate(path: str, params: Optional[Mapping[str, str]] = None) -> Any:
    try:
        return fetch_json_get(
            GATE_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise GateAPIError(str(exc)) from exc


def cached_fetch_gate(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Any:
    return CACHE.get_or_set(f"gate:{key}", lambda: fetch_gate(path, params))


def get_gate_tickers(settle: str = "usdt") -> List[Dict[str, Any]]:
    return data_as_list(cached_fetch_gate(f"futures:{settle}:tickers", f"/futures/{settle}/tickers", None))


def get_gate_contracts(settle: str = "usdt") -> List[Dict[str, Any]]:
    return data_as_list(cached_fetch_gate(f"futures:{settle}:contracts", f"/futures/{settle}/contracts", None))


def combine_gate_rows(
    tickers: List[Dict[str, Any]],
    contracts: Mapping[str, Dict[str, Any]],
    settle: str = "usdt",
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {"quote_filter": 0, "not_live": 0, "bad_symbol": 0, "bad_price": 0, "abs_filter": 0, "volume_filter": 0, "search_filter": 0}
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    for ticker in tickers:
        contract_name = ticker.get("contract") or ticker.get("name") or ""
        if "_" not in contract_name:
            skipped["bad_symbol"] += 1
            continue
        base, quote = contract_name.split("_", 1)
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        contract = contracts.get(contract_name, {})
        if only_live and bool(contract.get("in_delisting")):
            skipped["not_live"] += 1
            continue
        state = "delisting" if contract.get("in_delisting") else "live"
        if not row_passes_search(search_lc, contract_name, base, quote, "GATE"):
            skipped["search_filter"] += 1
            continue
        bid = first_float(ticker.get("highest_bid"), ticker.get("bid1_price"), ticker.get("bid"))
        ask = first_float(ticker.get("lowest_ask"), ticker.get("ask1_price"), ticker.get("ask"))
        perp_px = first_float(ticker.get("last"), mid_price(bid, ask), ticker.get("mark_price"), contract.get("mark_price"), contract.get("last_price"))
        source = "last" if safe_float(ticker.get("last")) is not None else ("bid/ask mid" if mid_price(bid, ask) is not None else "mark_price")
        index_px = first_float(ticker.get("index_price"), contract.get("index_price"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = first_float(ticker.get("volume_24h_base"), ticker.get("volume_24h"), ticker.get("volume"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        next_funding = contract.get("funding_next_apply") or ticker.get("funding_next_apply")
        funding_interval = interval_label_from_seconds(contract.get("funding_interval")) or ""
        row = standard_row(
            venue="Gate Futures",
            venue_id="GATE",
            market_kind="gate_usdt_perp",
            inst_id=contract_name,
            base=base,
            quote=quote,
            index_id=f"{base}-{quote}-GATE-INDEX",
            index_kind="Gate index_price",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base,
            vol_usd_24h=first_float(ticker.get("volume_24h_usd"), ticker.get("volume_24h_quote")),
            open_interest=first_float(ticker.get("total_size"), contract.get("total_size")),
            ticker_time_utc=utc_now_iso(),
            index_time_utc=utc_now_iso(),
            funding_rate=first_float(ticker.get("funding_rate"), contract.get("funding_rate")),
            next_funding_time_utc=epoch_to_utc(next_funding),
            time_to_funding=seconds_to_human(epoch_until(next_funding)),
            funding_interval=funding_interval,
            state=state,
            ct_type="perp",
            ct_val=contract.get("quanto_multiplier") or contract.get("multiplier") or "",
            ct_val_ccy=quote,
            min_sz=contract.get("order_size_min") or "",
            tick_sz=contract.get("order_price_round") or "",
            max_leverage=contract.get("leverage_max") or "",
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def fetch_kucoin_futures(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            KUCOIN_FUTURES_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise KuCoinAPIError(str(exc)) from exc
    if payload.get("code") != "200000":
        raise KuCoinAPIError(f"KuCoin API error for {path}: code={payload.get('code')} msg={payload.get('msg')}")
    return payload


def cached_fetch_kucoin_futures(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"kucoin:{key}", lambda: fetch_kucoin_futures(path, params))


def get_kucoin_active_contracts() -> List[Dict[str, Any]]:
    payload = cached_fetch_kucoin_futures("contracts:active", "/api/v1/contracts/active", None)
    return data_as_list(payload.get("data"))


def combine_kucoin_rows(
    contracts: List[Dict[str, Any]],
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {"quote_filter": 0, "delivery": 0, "not_live": 0, "bad_price": 0, "abs_filter": 0, "volume_filter": 0, "search_filter": 0}
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()

    for contract in contracts:
        symbol = contract.get("symbol") or ""
        if contract.get("expireDate") not in (None, "", 0):
            skipped["delivery"] += 1
            continue
        state = contract.get("status") or "unknown"
        if only_live and state not in ("Open", "open", "Trading", "trading"):
            skipped["not_live"] += 1
            continue
        base = contract.get("displayBaseCurrency") or contract.get("baseCurrency") or ""
        quote = contract.get("quoteCurrency") or contract.get("settleCurrency") or ""
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        if not row_passes_search(search_lc, symbol, base, quote, "KUCOIN"):
            skipped["search_filter"] += 1
            continue
        perp_px = first_float(contract.get("lastTradePrice"), contract.get("markPrice"))
        source = "lastTradePrice" if safe_float(contract.get("lastTradePrice")) is not None else "markPrice"
        index_px = safe_float(contract.get("indexPrice"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = safe_float(contract.get("volumeOf24h"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        next_funding = contract.get("nextFundingRateDateTime")
        row = standard_row(
            venue="KuCoin Futures",
            venue_id="KUCOIN",
            market_kind="kucoin_futures_perp",
            inst_id=symbol,
            base=base,
            quote=quote,
            index_id=contract.get("indexSymbol") or f"{base}-{quote}-KUCOIN-INDEX",
            index_kind="KuCoin indexPrice",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            vol_base_24h=vol_base,
            vol_usd_24h=safe_float(contract.get("turnoverOf24h")),
            open_interest=safe_float(contract.get("openInterest")),
            ticker_time_utc=utc_now_iso(),
            index_time_utc=utc_now_iso(),
            funding_rate=first_float(contract.get("fundingFeeRate"), contract.get("predictedFundingFeeRate")),
            next_funding_time_utc=ms_to_utc(next_funding),
            time_to_funding=seconds_to_human(ms_until(next_funding)),
            funding_interval=interval_label_from_ms(contract.get("currentFundingRateGranularity") or contract.get("fundingRateGranularity")),
            state=state,
            ct_type=contract.get("type") or "perp",
            ct_val=contract.get("multiplier") or "",
            ct_val_ccy=quote,
            min_sz=contract.get("lotSize") or "",
            tick_sz=contract.get("tickSize") or "",
            max_leverage=contract.get("maxLeverage") or "",
            extra={"source_exchanges": ";".join(contract.get("sourceExchanges") or []) if isinstance(contract.get("sourceExchanges"), list) else ""},
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


# -----------------------------
# DEX perp venues: dYdX and ApeX Pro public data
# -----------------------------


def fetch_dydx_indexer(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            DYDX_INDEXER_BASE_URL,
            path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise DydxAPIError(str(exc)) from exc
    if not isinstance(payload, dict):
        raise DydxAPIError(f"Unexpected dYdX response shape for {path}")
    return payload


def cached_fetch_dydx(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"dydx:{key}", lambda: fetch_dydx_indexer(path, params))


def get_dydx_perpetual_markets() -> List[Dict[str, Any]]:
    payload = cached_fetch_dydx("perpetualMarkets", "/v4/perpetualMarkets", None)
    markets = payload.get("markets") or payload.get("perpetualMarkets") or payload.get("data") or payload
    rows: List[Dict[str, Any]] = []
    if isinstance(markets, dict):
        for ticker, row in markets.items():
            if isinstance(row, dict):
                out = dict(row)
                out.setdefault("ticker", ticker)
                rows.append(out)
    elif isinstance(markets, list):
        rows = [x for x in markets if isinstance(x, dict)]
    return rows


def get_dydx_orderbook(ticker: str) -> Dict[str, Any]:
    encoded = urllib.parse.quote(ticker, safe="")
    return cached_fetch_dydx(f"orderbook:{ticker}", f"/v4/orderbooks/perpetualMarket/{encoded}", None)


def best_bid_ask_from_orderbook(orderbook: Mapping[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    bids = orderbook.get("bids") or orderbook.get("b") or []
    asks = orderbook.get("asks") or orderbook.get("a") or []

    def row_price(row: Any) -> Optional[float]:
        if isinstance(row, dict):
            return first_float(row.get("price"), row.get("p"))
        if isinstance(row, (list, tuple)) and row:
            return safe_float(row[0])
        return None

    bid_prices = [p for p in (row_price(r) for r in bids) if p is not None and p > 0]
    ask_prices = [p for p in (row_price(r) for r in asks) if p is not None and p > 0]
    bid = max(bid_prices) if bid_prices else None
    ask = min(ask_prices) if ask_prices else None
    return bid, ask


def split_dash_symbol(symbol: str) -> Tuple[str, str]:
    parts = (symbol or "").upper().split("-")
    if len(parts) >= 2:
        return "-".join(parts[:-1]), parts[-1]
    return split_symbol_by_quote(symbol)


def combine_dydx_rows(
    markets: List[Dict[str, Any]],
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {
        "quote_filter": 0,
        "not_live": 0,
        "bad_symbol": 0,
        "bad_price": 0,
        "abs_filter": 0,
        "volume_filter": 0,
        "search_filter": 0,
        "orderbook_error": 0,
        "orderbook_cap": 0,
    }
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()
    orderbooks_used = 0

    # Pre-filter before making per-market orderbook calls.
    candidates: List[Dict[str, Any]] = []
    for market in markets:
        ticker = market.get("ticker") or market.get("market") or market.get("id") or ""
        if not ticker or "-" not in ticker:
            skipped["bad_symbol"] += 1
            continue
        base, quote = split_dash_symbol(ticker)
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        state = str(market.get("status") or market.get("marketStatus") or "ACTIVE").upper()
        if only_live and state not in ("ACTIVE", "ONLINE", "OPEN", "TRADING"):
            skipped["not_live"] += 1
            continue
        if not row_passes_search(search_lc, ticker, base, quote, "DYDX", "Dydx", "dYdX"):
            skipped["search_filter"] += 1
            continue
        oracle_px = first_float(market.get("oraclePrice"), market.get("indexPrice"))
        if oracle_px is None or oracle_px <= 0:
            skipped["bad_price"] += 1
            continue
        volume24 = first_float(market.get("volume24H"), market.get("volume24h"), market.get("usdVolume24H"))
        vol_base_est = volume24 / oracle_px if volume24 is not None and oracle_px > 0 else None
        if min_base_volume_24h > 0 and (vol_base_est is None or vol_base_est < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        candidates.append(market)

    for market in candidates:
        if orderbooks_used >= MAX_DYDX_ORDERBOOKS:
            skipped["orderbook_cap"] += 1
            continue
        ticker = market.get("ticker") or market.get("market") or market.get("id") or ""
        base, quote = split_dash_symbol(ticker)
        oracle_px = first_float(market.get("oraclePrice"), market.get("indexPrice"))
        try:
            orderbook = get_dydx_orderbook(ticker)
            orderbooks_used += 1
            bid, ask = best_bid_ask_from_orderbook(orderbook)
        except Exception:
            skipped["orderbook_error"] += 1
            continue
        perp_px = mid_price(bid, ask)
        if perp_px is None or oracle_px is None or oracle_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / oracle_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        next_funding = market.get("nextFundingAt") or market.get("nextFundingTime")
        funding_rate = first_float(market.get("nextFundingRate"), market.get("fundingRate"))
        volume24 = first_float(market.get("volume24H"), market.get("volume24h"), market.get("usdVolume24H"))
        vol_base_est = volume24 / oracle_px if volume24 is not None and oracle_px > 0 else None
        imf = safe_float(market.get("initialMarginFraction"))
        max_lev = (1.0 / imf) if imf and imf > 0 else ""
        row = standard_row(
            venue="dYdX",
            venue_id="DYDX",
            market_kind="dydx_v4_perp",
            inst_id=ticker,
            base=base,
            quote=quote,
            index_id=f"{ticker}-DYDX-ORACLE",
            index_kind="dYdX oraclePrice",
            perp_price=perp_px,
            perp_price_source="orderbook mid",
            index_price=oracle_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base_est,
            vol_usd_24h=volume24,
            open_interest=safe_float(market.get("openInterest")),
            ticker_time_utc=utc_now_iso(),
            index_time_utc=utc_now_iso(),
            funding_rate=funding_rate,
            next_funding_time_utc=parse_exchange_time_to_utc(next_funding),
            time_to_funding=seconds_to_human(parse_exchange_time_until(next_funding)),
            funding_interval="hourly",
            state=str(market.get("status") or market.get("marketStatus") or "ACTIVE"),
            ct_type="PERPETUAL",
            ct_val="",
            ct_val_ccy="USDC",
            min_sz=market.get("stepSize") or market.get("minOrderSize") or "",
            tick_sz=market.get("tickSize") or "",
            max_leverage=max_lev,
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def fetch_apex(path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        payload = fetch_json_get(
            APEX_OMNI_BASE_URL,
            f"/api{path}" if not path.startswith("/api/") else path,
            params,
            user_agent=f"multi-perp-index-dashboard/{APP_VERSION}",
        )
    except MarketDataError as exc:
        raise ApexAPIError(str(exc)) from exc
    if not isinstance(payload, dict):
        raise ApexAPIError(f"Unexpected ApeX response shape for {path}")
    code = payload.get("code") or payload.get("retCode")
    if code not in (None, 0, "0", "00000"):
        raise ApexAPIError(f"ApeX API error for {path}: code={code} msg={payload.get('msg') or payload.get('message')}")
    return payload


def cached_fetch_apex(key: str, path: str, params: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return CACHE.get_or_set(f"apex:{key}", lambda: fetch_apex(path, params))


def get_apex_config() -> Dict[str, Any]:
    payload = cached_fetch_apex("symbols", "/v3/symbols", None)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        raise ApexAPIError("Unexpected ApeX symbols/config response shape")
    return data


def get_apex_perpetual_contracts() -> List[Dict[str, Any]]:
    cfg = get_apex_config()
    contract_cfg = cfg.get("contractConfig") or {}
    rows: List[Dict[str, Any]] = []
    for key in ("perpetualContract",):
        vals = contract_cfg.get(key) or []
        if isinstance(vals, list):
            rows.extend([x for x in vals if isinstance(x, dict)])
    return rows


def get_apex_ticker(symbol: str) -> Dict[str, Any]:
    payload = cached_fetch_apex(f"ticker:{symbol}", "/v3/ticker", {"symbol": symbol})
    data = payload.get("data")
    if isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and (row.get("symbol") == symbol or not row.get("symbol")):
                return row
        return data[0] if data and isinstance(data[0], dict) else {}
    if isinstance(data, dict):
        return data
    return {}


def get_apex_depth(symbol: str) -> Dict[str, Any]:
    payload = cached_fetch_apex(f"depth:{symbol}", "/v3/depth", {"symbol": symbol, "limit": "1"})
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def split_apex_symbol(contract: Mapping[str, Any]) -> Tuple[str, str, str, str]:
    compact = str(contract.get("crossSymbolName") or contract.get("symbolDisplayName") or "").upper().replace("-", "")
    symbol = str(contract.get("symbol") or "").upper()
    quote = str(contract.get("settleAssetId") or "").upper()
    if symbol and "-" in symbol:
        base, q2 = split_dash_symbol(symbol)
        quote = quote or q2
    elif compact:
        base, q2 = split_symbol_by_quote(compact, quotes=("USDT", "USDC", "USD"))
        quote = quote or q2
        symbol = f"{base}-{quote}" if base and quote else compact
    else:
        base, quote = "", quote
    return base, quote, symbol, compact


def combine_apex_rows(
    contracts: List[Dict[str, Any]],
    quote_filter: str = "ALL",
    only_live: bool = True,
    min_abs_bps: float = 0.0,
    min_base_volume_24h: float = 0.0,
    search: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    skipped = {
        "quote_filter": 0,
        "not_live": 0,
        "bad_symbol": 0,
        "bad_price": 0,
        "abs_filter": 0,
        "volume_filter": 0,
        "search_filter": 0,
        "ticker_error": 0,
        "symbol_cap": 0,
    }
    rows: List[Dict[str, Any]] = []
    search_lc = search.strip().lower()
    symbols_used = 0

    candidates: List[Tuple[Dict[str, Any], str, str, str, str]] = []
    for contract in contracts:
        base, quote, symbol, compact = split_apex_symbol(contract)
        query_symbol = compact or symbol.replace("-", "")
        if not base or not quote or not query_symbol:
            skipped["bad_symbol"] += 1
            continue
        if quote_filter != "ALL" and quote != quote_filter:
            skipped["quote_filter"] += 1
            continue
        state_live = bool(contract.get("enableTrade", True)) and bool(contract.get("enableDisplay", True))
        if only_live and not state_live:
            skipped["not_live"] += 1
            continue
        if not row_passes_search(search_lc, symbol, query_symbol, base, quote, "APEX", "ApeX"):
            skipped["search_filter"] += 1
            continue
        candidates.append((contract, base, quote, symbol, query_symbol))

    for contract, base, quote, symbol, query_symbol in candidates:
        if symbols_used >= MAX_APEX_SYMBOLS:
            skipped["symbol_cap"] += 1
            continue
        try:
            ticker = get_apex_ticker(query_symbol)
            depth = {}
            try:
                depth = get_apex_depth(query_symbol)
            except Exception:
                depth = {}
            symbols_used += 1
        except Exception:
            skipped["ticker_error"] += 1
            continue
        bid, ask = best_bid_ask_from_orderbook(depth)
        perp_px = first_float(ticker.get("lastPrice"), mid_price(bid, ask), ticker.get("markPrice"))
        source = "lastPrice" if safe_float(ticker.get("lastPrice")) is not None else ("bid/ask mid" if mid_price(bid, ask) is not None else "markPrice")
        index_px = first_float(ticker.get("indexPrice"), ticker.get("oraclePrice"))
        if perp_px is None or index_px is None or index_px <= 0:
            skipped["bad_price"] += 1
            continue
        spread = (perp_px / index_px - 1.0) * 10_000.0
        if abs(spread) < min_abs_bps:
            skipped["abs_filter"] += 1
            continue
        vol_base = safe_float(ticker.get("volume24h"))
        if min_base_volume_24h > 0 and (vol_base is None or vol_base < min_base_volume_24h):
            skipped["volume_filter"] += 1
            continue
        next_funding = ticker.get("nextFundingTime")
        funding_rate = first_float(ticker.get("predictedFundingRate"), ticker.get("fundingRate"))
        row = standard_row(
            venue="ApeX Pro",
            venue_id="APEX",
            market_kind="apex_omni_perp",
            inst_id=symbol or query_symbol,
            base=base,
            quote=quote,
            index_id=f"{symbol or query_symbol}-APEX-INDEX",
            index_kind="ApeX indexPrice",
            perp_price=perp_px,
            perp_price_source=source,
            index_price=index_px,
            bid=bid,
            ask=ask,
            vol_base_24h=vol_base,
            vol_usd_24h=safe_float(ticker.get("turnover24h")),
            vol_contracts_24h=safe_float(ticker.get("tradeCount")),
            open_interest=safe_float(ticker.get("openInterest")),
            ticker_time_utc=utc_now_iso(),
            index_time_utc=utc_now_iso(),
            funding_rate=funding_rate,
            next_funding_time_utc=parse_exchange_time_to_utc(next_funding),
            time_to_funding=seconds_to_human(parse_exchange_time_until(next_funding)),
            funding_interval="hourly",
            state="live" if bool(contract.get("enableTrade", True)) else "disabled",
            ct_type="PERPETUAL",
            ct_val="",
            ct_val_ccy=quote,
            min_sz=contract.get("minOrderSize") or "",
            tick_sz=contract.get("tickSize") or "",
            max_leverage=contract.get("displayMaxLeverage") or "",
        )
        rows.append(row)
    rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    return rows, skipped


def median(values: List[float]) -> Optional[float]:
    clean = sorted(v for v in values if v is not None and v > 0)
    if not clean:
        return None
    n = len(clean)
    mid = n // 2
    if n % 2:
        return clean[mid]
    return (clean[mid - 1] + clean[mid]) / 2.0


def add_common_reference_fields(rows: List[Dict[str, Any]]) -> None:
    """
    Add a separate cross-venue/common reference column without replacing the native
    venue reference. The native reference remains the primary trading/funding
    reference because each venue uses its own index/oracle mechanics.

    Common reference logic is intentionally conservative and transparent:
      - only USD-like quotes are included (USD, USDT, USDC), without FX adjustment;
      - the reference is the median of loaded native references for the same base;
      - if only one venue/source is loaded, common reference is marked single-source.
    """
    usd_like = {"USD", "USDT", "USDC"}
    refs_by_base: Dict[str, List[Tuple[str, str, str, float]]] = {}

    for row in rows:
        base = str(row.get("base") or "").upper()
        quote = str(row.get("quote") or "").upper()
        px = safe_float(row.get("index_price"))
        if not base or quote not in usd_like or px is None or px <= 0:
            continue
        # Deduplicate by underlying reference venue + reference id so wallet routes
        # like Phantom/MetaMask cannot overweight the same Hyperliquid oracle.
        ref_venue_id = row.get("reference_venue_id") or row.get("venue_id") or ""
        key = (ref_venue_id, row.get("index_id") or "")
        bucket = refs_by_base.setdefault(base, [])
        if not any((v, rid) == key for v, rid, _kind, _px in bucket):
            bucket.append((key[0], key[1], row.get("index_kind") or "", px))

    for row in rows:
        row["native_index_id"] = row.get("index_id")
        row["native_index_kind"] = row.get("index_kind")
        row["native_index_price"] = row.get("index_price")
        row["native_spread_bps"] = row.get("spread_bps")
        row["native_abs_spread_bps"] = row.get("abs_spread_bps")
        # Keep signal-critical fields populated even if a venue adapter only
        # supplied the raw spread/funding numbers.
        spread_for_signal = safe_float(row.get("spread_bps"))
        funding_for_signal = safe_float(row.get("funding_rate_bps"))
        row["funding_payer"] = row.get("funding_payer") or funding_payer_label(None if funding_for_signal is None else funding_for_signal / 10_000.0)
        row["alignment"] = row.get("alignment") or alignment_label(spread_for_signal, funding_for_signal)
        row["signal_action"] = row.get("signal_action") or signal_action_label(spread_for_signal, funding_for_signal)

        base = str(row.get("base") or "").upper()
        quote = str(row.get("quote") or "").upper()
        perp_px = safe_float(row.get("perp_last"))
        refs = refs_by_base.get(base, []) if quote in usd_like else []
        common_px = median([px for _venue_id, _ref_id, _kind, px in refs]) if refs else None
        if common_px is not None and perp_px is not None and common_px > 0:
            common_spread = (perp_px / common_px - 1.0) * 10_000.0
            sources = "; ".join(f"{venue_id}:{ref_id}" for venue_id, ref_id, _kind, _px in refs)
            unique_venues = sorted({venue_id for venue_id, _ref_id, _kind, _px in refs if venue_id})
            row["common_index_id"] = f"{base}-USD-FAMILY-MEDIAN"
            row["common_index_kind"] = "median of loaded native references"
            row["common_index_price"] = common_px
            row["common_spread_bps"] = common_spread
            row["common_abs_spread_bps"] = abs(common_spread)
            row["common_ref_sources"] = sources
            row["common_ref_source_count"] = len(refs)
            row["common_ref_status"] = "cross-venue" if len(unique_venues) >= 2 else "single-source"
        else:
            row["common_index_id"] = ""
            row["common_index_kind"] = "not available"
            row["common_index_price"] = None
            row["common_spread_bps"] = None
            row["common_abs_spread_bps"] = None
            row["common_ref_sources"] = ""
            row["common_ref_source_count"] = 0
            row["common_ref_status"] = "not available"



def normalize_venue(value: str) -> str:
    v = (value or "ALL").strip().upper().replace("-", "_").replace("/", "_").replace(" ", "_")
    aliases = {
        "PHANTOM_HYPERLIQUID": "PHANTOM",
        "PHANTOM_HL": "PHANTOM",
        "PHANTOM_WALLET": "PHANTOM",
        "MM": "METAMASK",
        "META_MASK": "METAMASK",
        "METAMASK_PERPS": "METAMASK",
        "METAMASK_HYPERLIQUID": "METAMASK",
        "HL": "HYPERLIQUID",
        "BINANCE": "BINANCE_USDM",
        "BINANCE_FUTURES": "BINANCE_USDM",
        "BINANCE_USD_M": "BINANCE_USDM",
        "BINANCE_USDⓈ_M": "BINANCE_USDM",
        "KUCOIN_FUTURES": "KUCOIN",
        "GATE_FUTURES": "GATE",
        "BITGET_FUTURES": "BITGET",
        "BYBIT_LINEAR": "BYBIT",
        "DYDX_V4": "DYDX",
        "D_Y_D_X": "DYDX",
        "APEX_PRO": "APEX",
        "APEX_OMNI": "APEX",
    }
    v = aliases.get(v, v)
    if v not in SUPPORTED_VENUES:
        return "ALL"
    return v


def parse_selected_venues(params: Mapping[str, str]) -> Tuple[str, ...]:
    raw_multi = params.get("venues", "")
    raw_single = params.get("venue", "")
    raw = raw_multi if raw_multi else raw_single
    if not raw or raw.upper() == "ALL":
        return DEFAULT_SELECTED_VENUES
    if raw.upper() in ("NONE", "OFF"):
        return tuple()
    selected: List[str] = []
    for part in raw.split(","):
        v = normalize_venue(part)
        if v == "ALL":
            return DEFAULT_SELECTED_VENUES
        if v not in selected:
            selected.append(v)
    return tuple(selected or DEFAULT_SELECTED_VENUES)


def selected(venues: Iterable[str], venue_id: str) -> bool:
    return venue_id in set(venues)


def merge_skipped(a: Dict[str, int], b: Dict[str, int]) -> Dict[str, int]:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0) + int(v or 0)
    return out


def build_dashboard_data(params: Mapping[str, str]) -> Dict[str, Any]:
    quote = params.get("quote", "ALL").upper()
    if quote not in SUPPORTED_QUOTES and quote != "ALL":
        quote = "ALL"

    venues = parse_selected_venues(params)
    only_live = params.get("only_live", "1") not in ("0", "false", "False", "no")
    min_abs_bps = safe_float(params.get("min_abs_bps")) or 0.0
    min_base_volume_24h = safe_float(params.get("min_base_volume_24h")) or 0.0
    search = params.get("search", "").strip()
    limit_raw = params.get("limit", "100")
    try:
        limit = int(limit_raw)
        if limit < 1:
            limit = 100
    except Exception:
        limit = 100
    if limit > 3000:
        limit = 3000

    fetch_started = time.time()
    all_rows: List[Dict[str, Any]] = []
    source_errors: List[str] = []
    source_stats: Dict[str, Any] = {}

    if selected(venues, "OKX"):
        try:
            quotes_to_fetch = SUPPORTED_QUOTES if quote == "ALL" else (quote,)
            tickers = get_swap_tickers()
            instruments_map = {row.get("instId"): row for row in get_swap_instruments() if row.get("instId")}
            indexes = get_index_tickers(quotes_to_fetch)
            funding = get_funding_rates_any()
            okx_rows, skipped = combine_rows(
                tickers=tickers,
                indexes=indexes,
                instruments=instruments_map,
                funding=funding,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(okx_rows)
            source_stats["OKX"] = {
                "rows": len(okx_rows),
                "raw_swap_tickers": len(tickers),
                "index_tickers_loaded": len(indexes),
                "funding_rows_loaded": len(funding),
                "skipped": skipped,
            }
        except Exception as exc:
            source_errors.append(f"OKX: {exc}")
            source_stats["OKX"] = {"rows": 0, "error": str(exc)}

    hl_route_ids = [v for v in ("HYPERLIQUID", "PHANTOM", "METAMASK") if selected(venues, v)]
    if hl_route_ids:
        try:
            payload = get_hyperliquid_meta_and_asset_ctxs()
            base_hl_rows, skipped = combine_hyperliquid_rows(
                payload,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            meta, ctxs = split_hyperliquid_meta_and_ctxs(payload)

            route_defs = {
                "HYPERLIQUID": ("Hyperliquid", "Direct Hyperliquid"),
                "PHANTOM": ("Phantom / Hyperliquid", "Phantom wallet route"),
                "METAMASK": ("MetaMask / Hyperliquid", "MetaMask wallet route"),
            }
            for route_id in hl_route_ids:
                venue_name, route_name = route_defs[route_id]
                if route_id == "HYPERLIQUID":
                    rows = []
                    for row in base_hl_rows:
                        r = dict(row)
                        r["route"] = route_name
                        r["underlying_data_source"] = "Hyperliquid"
                        r["reference_venue_id"] = "HYPERLIQUID"
                        rows.append(r)
                else:
                    rows = clone_hyperliquid_rows_for_route(base_hl_rows, route_id, venue_name, route_name)
                all_rows.extend(rows)
                source_stats[route_id] = {
                    "rows": len(rows),
                    "underlying_data_source": "Hyperliquid",
                    "universe": len(meta.get("universe") or []),
                    "asset_contexts": len(ctxs),
                    "funding_rows_loaded": sum(1 for r in rows if r.get("funding_rate_bps") is not None),
                    "skipped": skipped,
                }
        except Exception as exc:
            msg = str(exc)
            source_errors.append(f"Hyperliquid routes: {msg}")
            for route_id in hl_route_ids:
                source_stats[route_id] = {"rows": 0, "underlying_data_source": "Hyperliquid", "error": msg}

    if selected(venues, "BYBIT"):
        try:
            tickers = get_bybit_linear_tickers()
            instruments = {row.get("symbol"): row for row in get_bybit_linear_instruments() if row.get("symbol")}
            rows, skipped = combine_bybit_rows(
                tickers,
                instruments,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["BYBIT"] = {"rows": len(rows), "raw_tickers": len(tickers), "instruments_loaded": len(instruments), "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"Bybit: {exc}")
            source_stats["BYBIT"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "BINANCE_USDM"):
        try:
            premium = get_binance_premium_index()
            exchange_info = get_binance_exchange_info()
            book = get_binance_book_tickers()
            t24 = get_binance_24hr_tickers()
            rows, skipped = combine_binance_rows(
                premium,
                exchange_info,
                book,
                t24,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["BINANCE_USDM"] = {"rows": len(rows), "premium_rows": len(premium), "book_rows": len(book), "ticker_24h_rows": len(t24), "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"Binance USDⓈ-M: {exc}")
            source_stats["BINANCE_USDM"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "BITGET"):
        try:
            product_types = [pt for pt in BITGET_PRODUCT_TYPES if quote == "ALL" or (quote == "USDT" and pt == "USDT-FUTURES") or (quote == "USDC" and pt == "USDC-FUTURES")]
            all_bitget_rows: List[Dict[str, Any]] = []
            skipped_total: Dict[str, int] = {}
            raw_tickers = 0
            raw_contracts = 0
            raw_funding = 0
            for product_type in product_types:
                tickers = get_bitget_tickers(product_type)
                contracts_list = get_bitget_contracts(product_type)
                contracts = {row.get("symbol"): row for row in contracts_list if row.get("symbol")}
                funding = get_bitget_funding(product_type)
                rows, skipped = combine_bitget_rows(
                    tickers,
                    contracts,
                    funding,
                    product_type,
                    quote_filter=quote,
                    only_live=only_live,
                    min_abs_bps=min_abs_bps,
                    min_base_volume_24h=min_base_volume_24h,
                    search=search,
                )
                all_bitget_rows.extend(rows)
                skipped_total = merge_skipped(skipped_total, skipped)
                raw_tickers += len(tickers)
                raw_contracts += len(contracts)
                raw_funding += len(funding)
            all_rows.extend(all_bitget_rows)
            source_stats["BITGET"] = {"rows": len(all_bitget_rows), "raw_tickers": raw_tickers, "contracts_loaded": raw_contracts, "funding_rows_loaded": raw_funding, "skipped": skipped_total}
        except Exception as exc:
            source_errors.append(f"Bitget: {exc}")
            source_stats["BITGET"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "GATE"):
        try:
            # USDT-settled Gate perps are the cleanest USD-like add for this scanner.
            tickers = get_gate_tickers("usdt")
            contracts = {row.get("name") or row.get("contract"): row for row in get_gate_contracts("usdt") if row.get("name") or row.get("contract")}
            rows, skipped = combine_gate_rows(
                tickers,
                contracts,
                settle="usdt",
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["GATE"] = {"rows": len(rows), "raw_tickers": len(tickers), "contracts_loaded": len(contracts), "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"Gate Futures: {exc}")
            source_stats["GATE"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "KUCOIN"):
        try:
            contracts = get_kucoin_active_contracts()
            rows, skipped = combine_kucoin_rows(
                contracts,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["KUCOIN"] = {"rows": len(rows), "contracts_loaded": len(contracts), "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"KuCoin Futures: {exc}")
            source_stats["KUCOIN"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "DYDX"):
        try:
            markets = get_dydx_perpetual_markets()
            rows, skipped = combine_dydx_rows(
                markets,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["DYDX"] = {"rows": len(rows), "markets_loaded": len(markets), "max_orderbooks": MAX_DYDX_ORDERBOOKS, "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"dYdX: {exc}")
            source_stats["DYDX"] = {"rows": 0, "error": str(exc)}

    if selected(venues, "APEX"):
        try:
            contracts = get_apex_perpetual_contracts()
            rows, skipped = combine_apex_rows(
                contracts,
                quote_filter=quote,
                only_live=only_live,
                min_abs_bps=min_abs_bps,
                min_base_volume_24h=min_base_volume_24h,
                search=search,
            )
            all_rows.extend(rows)
            source_stats["APEX"] = {"rows": len(rows), "contracts_loaded": len(contracts), "max_symbols": MAX_APEX_SYMBOLS, "skipped": skipped}
        except Exception as exc:
            source_errors.append(f"ApeX Pro: {exc}")
            source_stats["APEX"] = {"rows": 0, "error": str(exc)}

    # OKX DEX is deliberately not fetched here. Its public DEX API is a multi-chain spot-swap
    # aggregator, not a perp venue exposing perp price + index/oracle + funding.

    add_common_reference_fields(all_rows)

    # Primary ranking remains venue-native abs spread. Common reference columns are
    # shown for sanity-checking, but they are not used as the default execution edge.
    all_rows.sort(key=lambda r: r["abs_spread_bps"], reverse=True)
    rows_before_limit = len(all_rows)
    rows = all_rows[:limit]
    max_abs = rows[0]["abs_spread_bps"] if rows else None

    venue_counts: Dict[str, int] = {}
    funding_rows_loaded = 0
    for row in all_rows:
        venue_counts[row["venue_id"]] = venue_counts.get(row["venue_id"], 0) + 1
        if row.get("funding_rate_bps") is not None:
            funding_rows_loaded += 1

    return {
        "ok": True,
        "app_version": APP_VERSION,
        "base_urls": {
            "OKX": OKX_BASE_URL,
            "HYPERLIQUID": HYPERLIQUID_BASE_URL,
            "PHANTOM": HYPERLIQUID_BASE_URL,
            "METAMASK": HYPERLIQUID_BASE_URL,
            "BYBIT": BYBIT_BASE_URL,
            "BINANCE_USDM": BINANCE_USDM_BASE_URL,
            "BITGET": BITGET_BASE_URL,
            "GATE": GATE_BASE_URL,
            "KUCOIN": KUCOIN_FUTURES_BASE_URL,
            "DYDX": DYDX_INDEXER_BASE_URL,
            "APEX": APEX_OMNI_BASE_URL,
        },
        "okx_base_url": OKX_BASE_URL,
        "hyperliquid_base_url": HYPERLIQUID_BASE_URL,
        "updated_at_utc": utc_now_iso(),
        "fetch_ms": round((time.time() - fetch_started) * 1000, 1),
        "params": {
            "venues": list(venues),
            "quote": quote,
            "only_live": only_live,
            "min_abs_bps": min_abs_bps,
            "min_base_volume_24h": min_base_volume_24h,
            "search": search,
            "limit": limit,
        },
        "stats": {
            "rows_returned": len(rows),
            "rows_before_limit": rows_before_limit,
            "venue_counts": venue_counts,
            "venue_count_loaded": len([k for k, v in venue_counts.items() if v > 0]),
            "funding_rows_loaded": funding_rows_loaded,
            "max_abs_spread_bps": max_abs,
            "source_stats": source_stats,
            "source_errors": source_errors,
        },
        "rows": rows,
    }


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Perp vs Index / Oracle Basis Dashboard</title>
  <style>
    :root {
      --bg: #0d1117;
      --panel: #151b23;
      --panel2: #111820;
      --text: #e6edf3;
      --muted: #8b949e;
      --line: #30363d;
      --pos: #3fb950;
      --neg: #f85149;
      --warn: #d29922;
      --accent: #58a6ff;
      --flat: #c9d1d9;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header {
      padding: 18px 22px 12px 22px;
      border-bottom: 1px solid var(--line);
      background: linear-gradient(180deg, #161b22, #0d1117);
      position: sticky;
      top: 0;
      z-index: 10;
    }
    h1 {
      font-size: 20px;
      margin: 0 0 6px 0;
      font-weight: 700;
    }
    .subtitle {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.35;
    }
    .controls {
      display: grid;
      grid-template-columns: repeat(8, minmax(115px, 1fr));
      gap: 10px;
      padding: 14px 22px;
      border-bottom: 1px solid var(--line);
      background: var(--panel);
    }
    label {
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 5px;
    }
    input, select, button {
      width: 100%;
      background: #0d1117;
      border: 1px solid var(--line);
      border-radius: 8px;
      color: var(--text);
      padding: 9px 10px;
      font-size: 14px;
      outline: none;
    }
    input:focus, select:focus { border-color: var(--accent); }
    button {
      cursor: pointer;
      font-weight: 650;
      background: #1f6feb;
      border-color: #388bfd;
    }
    button.secondary {
      background: #21262d;
      border-color: var(--line);
    }
    button:hover { filter: brightness(1.08); }
    .wide-control { grid-column: span 2; }
    .venue-picker { position: relative; width: 100%; }
    .venue-picker summary {
      list-style: none;
      cursor: pointer;
      background: #0d1117;
      border: 1px solid var(--line);
      border-radius: 8px;
      color: var(--text);
      padding: 9px 10px;
      font-size: 14px;
      min-height: 39px;
    }
    .venue-picker summary::-webkit-details-marker { display: none; }
    .venue-list {
      position: absolute;
      top: 44px;
      left: 0;
      min-width: 280px;
      z-index: 30;
      background: #0d1117;
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 10px;
      box-shadow: 0 12px 30px rgba(0,0,0,.35);
    }
    .checkrow {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 0;
      padding: 6px 4px;
      color: var(--text);
      font-size: 13px;
    }
    .checkrow input { width: auto; padding: 0; }
    .checkrow.disabled { color: var(--muted); opacity: .7; }
    .venue-buttons { display: flex; gap: 8px; margin-top: 8px; }
    .venue-buttons button { padding: 6px 8px; font-size: 12px; }
    .stats {
      display: grid;
      grid-template-columns: repeat(6, minmax(130px, 1fr));
      gap: 10px;
      padding: 14px 22px;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 12px;
    }
    .card .k { color: var(--muted); font-size: 12px; margin-bottom: 5px; }
    .card .v { font-size: 18px; font-weight: 750; }
    .statusbar {
      padding: 0 22px 12px 22px;
      color: var(--muted);
      font-size: 13px;
      min-height: 20px;
    }
    .table-wrap {
      margin: 0 22px 22px 22px;
      border: 1px solid var(--line);
      border-radius: 12px;
      overflow: auto;
      background: var(--panel2);
      max-height: calc(100vh - 312px);
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      min-width: 2350px;
    }
    th, td {
      text-align: right;
      padding: 9px 10px;
      border-bottom: 1px solid var(--line);
      white-space: nowrap;
    }
    th {
      position: sticky;
      top: 0;
      background: #161b22;
      color: var(--muted);
      z-index: 3;
      font-size: 12px;
      cursor: help;
    }
    th:first-child, td:first-child,
    th:nth-child(2), td:nth-child(2),
    th:nth-child(3), td:nth-child(3),
    th:nth-child(4), td:nth-child(4) { text-align: left; }
    tbody tr:hover { background: #182230; }
    .pos { color: var(--pos); font-weight: 750; }
    .neg { color: var(--neg); font-weight: 750; }
    .flat { color: var(--flat); }
    .muted { color: var(--muted); }
    .pill {
      display: inline-block;
      padding: 3px 7px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: #0d1117;
      font-size: 12px;
    }
    .pill.good { color: var(--pos); border-color: rgba(63,185,80,.5); }
    .pill.cheap { color: var(--neg); border-color: rgba(248,81,73,.5); }
    .pill.mixed { color: var(--warn); border-color: rgba(210,153,34,.5); }
    .pill.venue { color: var(--accent); border-color: rgba(88,166,255,.45); }
    .error {
      margin: 0 22px 14px 22px;
      padding: 12px;
      border: 1px solid rgba(248,81,73,.5);
      border-radius: 10px;
      background: rgba(248,81,73,.08);
      color: #ffb4ae;
      display: none;
    }
    .warnbox {
      margin: 0 22px 14px 22px;
      padding: 12px;
      border: 1px solid rgba(210,153,34,.45);
      border-radius: 10px;
      background: rgba(210,153,34,.08);
      color: #f0d18b;
      display: none;
      font-size: 13px;
    }
    .small { font-size: 12px; }
    @media (max-width: 1100px) {
      .controls { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
      .stats { grid-template-columns: repeat(2, minmax(140px, 1fr)); }
      .table-wrap { max-height: none; }
    }
  </style>
</head>
<body>
  <header>
    <h1>Perp vs Index / Oracle Basis Dashboard</h1>
    <div class="subtitle">
      Native spread bps = <b>(perp price / venue reference price - 1) × 10,000</b>. Each venue uses its own exchange-published index/oracle/reference price. The combined ranking is by <b>native</b> abs spread; common-reference columns are a separate cross-venue sanity check, not a settlement index.
    </div>
  </header>

  <section class="controls">
    <div class="wide-control">
      <label>Venues</label>
      <details id="venuePicker" class="venue-picker">
        <summary id="venueSummary">All selected</summary>
        <div class="venue-list">
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="OKX" checked> OKX</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="HYPERLIQUID" checked> Hyperliquid direct</label>
          <label class="checkrow" title="Phantom Perps route; same underlying Hyperliquid market data/index/funding."><input type="checkbox" class="venueCheck" value="PHANTOM"> Phantom / Hyperliquid route</label>
          <label class="checkrow" title="MetaMask Perps route; same underlying Hyperliquid market data/index/funding."><input type="checkbox" class="venueCheck" value="METAMASK"> MetaMask / Hyperliquid route</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="DYDX" checked> dYdX</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="APEX" checked> ApeX Pro</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="BYBIT" checked> Bybit</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="BINANCE_USDM" checked> Binance USDⓈ-M</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="BITGET" checked> Bitget Futures</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="GATE" checked> Gate Futures</label>
          <label class="checkrow"><input type="checkbox" class="venueCheck" value="KUCOIN" checked> KuCoin Futures</label>
          <label class="checkrow disabled" title="OKX DEX is a multi-chain spot-swap aggregator; it does not expose a perp price/index/funding feed for this scanner."><input type="checkbox" disabled> OKX DEX — spot swaps only</label>
          <div class="venue-buttons">
            <button id="allVenues" type="button" class="secondary">All primary</button>
            <button id="allRoutesVenues" type="button" class="secondary">All incl. routes</button>
            <button id="dexVenues" type="button" class="secondary">DEX primary</button>
            <button id="walletRoutesVenues" type="button" class="secondary">Wallet routes</button>
            <button id="noneVenues" type="button" class="secondary">None</button>
          </div>
        </div>
      </details>
    </div>
    <div>
      <label for="quote">Quote</label>
      <select id="quote">
        <option value="ALL" selected>ALL</option>
        <option value="USDT">USDT</option>
        <option value="USDC">USDC</option>
        <option value="USD">USD</option>
        <option value="BTC">BTC</option>
      </select>
    </div>
    <div>
      <label for="limit">Rows</label>
      <select id="limit">
        <option>25</option>
        <option>50</option>
        <option selected>100</option>
        <option>200</option>
        <option>500</option>
        <option>1000</option>
      </select>
    </div>
    <div>
      <label for="minAbs">Min abs spread bps</label>
      <input id="minAbs" type="number" step="0.1" min="0" value="0" />
    </div>
    <div>
      <label for="minVol">Min 24h base volume</label>
      <input id="minVol" type="number" step="1" min="0" value="0" />
    </div>
    <div>
      <label for="search">Search</label>
      <input id="search" type="text" placeholder="BTC, ETH, SOL..." />
    </div>
    <div>
      <label for="refreshSecs">Auto-refresh</label>
      <select id="refreshSecs">
        <option value="0">Off</option>
        <option value="5">5 sec</option>
        <option value="15" selected>15 sec</option>
        <option value="30">30 sec</option>
        <option value="60">60 sec</option>
      </select>
    </div>
    <div>
      <label>&nbsp;</label>
      <button id="refreshBtn">Refresh</button>
    </div>
    <div>
      <label>&nbsp;</label>
      <button id="csvBtn" class="secondary">Download CSV</button>
    </div>
  </section>

  <section class="stats">
    <div class="card"><div class="k">Rows shown</div><div id="rowsShown" class="v">—</div></div>
    <div class="card"><div class="k">Rows before limit</div><div id="rowsBefore" class="v">—</div></div>
    <div class="card"><div class="k">Max abs spread</div><div id="maxAbs" class="v">—</div></div>
    <div class="card"><div class="k">Venues loaded</div><div id="venuesLoaded" class="v">—</div></div>
    <div class="card"><div class="k">Funding rows</div><div id="fundingRows" class="v">—</div></div>
    <div class="card"><div class="k">Updated</div><div id="updated" class="v small">—</div></div>
  </section>

  <div id="status" class="statusbar">Loading…</div>
  <div class="warnbox" style="display:block">Reference note: each venue uses a different native benchmark: OKX index, Hyperliquid oraclePx, dYdX oraclePrice, ApeX indexPrice, Bybit indexPrice, Binance indexPrice, Bitget indexPrice, Gate index_price, or KuCoin indexPrice. Phantom and MetaMask are selectable wallet-route views of the same Hyperliquid perp markets, not separate index feeds. OKX DEX is shown as disabled because it is a multi-chain spot-swap aggregator, not a perp price/index/funding source. Native spread is the primary signal; common ref is only a median sanity check.</div>
  <div id="warn" class="warnbox"></div>
  <div id="error" class="error"></div>

  <main class="table-wrap">
    <table>
      <thead>
        <tr>
          <th title="Ranked by absolute perp-vs-index/oracle spread descending">#</th>
          <th title="Market-data source">Venue</th>
          <th title="Perpetual instrument from each venue's public futures/perp market data.">Perp</th>
          <th title="(perp price / native venue reference price - 1) × 10,000. Positive = perp rich; negative = perp cheap.">Native spread bps</th>
          <th title="Funding rate in bps. Positive = longs pay shorts. Negative = shorts pay longs.">Funding bps</th>
          <th title="Plain sign read from basis and funding; not a trading recommendation">Alignment</th>
          <th title="Human-readable directional read. This is a scanner hint, not an order instruction.">Signal read</th>
          <th title="Who pays funding if the funding rate is positive or negative">Funding payer</th>
          <th title="Human-readable time to next funding">Time left</th>
          <th title="Next funding time. OKX comes from OKX. Hyperliquid funding is hourly, so this uses the next UTC hour.">Next funding</th>
          <th title="Bid/ask spread or Hyperliquid impact spread in bps">B/A or impact bps</th>
          <th title="Absolute native spread bps; this is the default ranking column">Native abs bps</th>
          <th title="Perp price used for spread. Most CEX rows use last price when available; Hyperliquid uses midPx when available.">Perp px</th>
          <th title="Native venue reference price">Native ref px</th>
          <th title="Native venue reference used for the primary spread calculation">Native ref</th>
          <th title="Where the displayed perp price came from">Px src</th>
          <th title="Best bid where available. Hyperliquid rows show lower impact price when available.">Bid / impact</th>
          <th title="Best ask where available. Hyperliquid rows show upper impact price when available.">Ask / impact</th>
          <th title="Median of loaded USD/USDT/USDC native references for the same coin, when available">Common ref px</th>
          <th title="(perp price / common reference price - 1) × 10,000. Research comparison only, not the venue settlement index.">Common spread bps</th>
          <th title="Whether common reference uses multiple venues or only one source">Common status</th>
          <th title="24h base volume. For Hyperliquid this is from dayBaseVlm or estimated from notional/oracle when needed.">24h base vol</th>
          <th title="24h notional volume, where available">24h notional</th>
          <th title="Open interest, where available">Open interest</th>
          <th title="Instrument state">State</th>
          <th title="Market-data timestamp or local fetch time">Data time</th>
        </tr>
      </thead>
      <tbody id="tbody">
        <tr><td colspan="26" class="muted">Loading…</td></tr>
      </tbody>
    </table>
  </main>

<script>
let latestRows = [];
let timer = null;

const $ = (id) => document.getElementById(id);

function fmtNum(x, maxDigits = 8) {
  if (x === null || x === undefined || Number.isNaN(Number(x))) return "—";
  const n = Number(x);
  if (Math.abs(n) >= 1000000) return n.toLocaleString(undefined, {maximumFractionDigits: 0});
  if (Math.abs(n) >= 1000) return n.toLocaleString(undefined, {maximumFractionDigits: 2});
  if (Math.abs(n) >= 1) return n.toLocaleString(undefined, {maximumFractionDigits: 6});
  return n.toLocaleString(undefined, {maximumFractionDigits: maxDigits});
}

function fmtBps(x) {
  if (x === null || x === undefined || Number.isNaN(Number(x))) return "—";
  const n = Number(x);
  const sign = n > 0 ? "+" : "";
  return sign + n.toFixed(2);
}

function classForSigned(x) {
  if (x === null || x === undefined || Number.isNaN(Number(x))) return "flat";
  const n = Number(x);
  if (n > 0) return "pos";
  if (n < 0) return "neg";
  return "flat";
}

function alignmentClass(label) {
  if (!label) return "";
  if (label.includes("rich + longs") || label.includes("cheap + shorts")) return "good";
  if (label.includes("mixed")) return "mixed";
  if (label.includes("cheap")) return "cheap";
  return "";
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
}

function renderRows(rows) {
  const body = $("tbody");
  latestRows = rows || [];
  if (!latestRows.length) {
    body.innerHTML = '<tr><td colspan="26" class="muted">No rows matched the current filters.</td></tr>';
    return;
  }
  body.innerHTML = latestRows.map((r, i) => {
    const spreadClass = classForSigned(r.spread_bps);
    const fundingClass = classForSigned(r.funding_rate_bps);
    const align = escapeHtml(r.alignment || "—");
    const alignCls = alignmentClass(r.alignment);
    return `<tr>
      <td>${i + 1}</td>
      <td><span class="pill venue">${escapeHtml(r.venue)}</span></td>
      <td><b>${escapeHtml(r.inst_id)}</b><div class="muted small">${escapeHtml(r.base)}/${escapeHtml(r.quote)}</div></td>
      <td class="${spreadClass}">${fmtBps(r.spread_bps)}</td>
      <td class="${fundingClass}">${fmtBps(r.funding_rate_bps)}<div class="muted small">${escapeHtml(r.funding_interval || "")}</div></td>
      <td><span class="pill ${alignCls}">${align}</span></td>
      <td>${escapeHtml(r.signal_action || "—")}</td>
      <td>${escapeHtml(r.funding_payer)}</td>
      <td>${escapeHtml(r.time_to_funding || "—")}</td>
      <td>${escapeHtml(r.next_funding_time_utc || "—")}</td>
      <td>${fmtBps(r.book_spread_bps)}<div class="muted small">${escapeHtml(r.book_spread_label || "")}</div></td>
      <td>${fmtBps(r.abs_spread_bps)}</td>
      <td>${fmtNum(r.perp_last)}</td>
      <td>${fmtNum(r.index_price)}</td>
      <td>${escapeHtml(r.index_id)}<div class="muted small">${escapeHtml(r.index_kind || "")}</div></td>
      <td>${escapeHtml(r.perp_price_source || "—")}</td>
      <td>${fmtNum(r.bid)}</td>
      <td>${fmtNum(r.ask)}</td>
      <td>${fmtNum(r.common_index_price)}<div class="muted small">${escapeHtml(r.common_ref_sources || "")}</div></td>
      <td class="${classForSigned(r.common_spread_bps)}">${fmtBps(r.common_spread_bps)}</td>
      <td>${escapeHtml(r.common_ref_status || "—")}</td>
      <td>${fmtNum(r.vol_base_24h, 4)}</td>
      <td>${fmtNum(r.vol_usd_24h, 2)}</td>
      <td>${fmtNum(r.open_interest, 4)}</td>
      <td>${escapeHtml(r.state || "—")}</td>
      <td>${escapeHtml(r.ticker_time_utc || "—")}</td>
    </tr>`;
  }).join("");
}

function renderStats(data) {
  const stats = data.stats || {};
  const counts = stats.venue_counts || {};
  $("rowsShown").textContent = stats.rows_returned ?? "—";
  $("rowsBefore").textContent = stats.rows_before_limit ?? "—";
  $("maxAbs").textContent = fmtBps(stats.max_abs_spread_bps);
  $("venuesLoaded").textContent = stats.venue_count_loaded ?? Object.keys(counts).length;
  $("fundingRows").textContent = stats.funding_rows_loaded ?? "—";
  $("updated").textContent = data.updated_at_utc || "—";

  const countText = Object.entries(counts).map(([k, v]) => `${k}:${v}`).join(" · ") || "no rows";
  $("status").textContent = `Fetch: ${data.fetch_ms} ms. Counts: ${countText}.`;

  const warn = $("warn");
  const errors = stats.source_errors || [];
  if (errors.length) {
    warn.textContent = "Partial data warning: " + errors.join(" | ");
    warn.style.display = "block";
  } else {
    warn.style.display = "none";
  }
}

function selectedVenues() {
  return Array.from(document.querySelectorAll(".venueCheck"))
    .filter(cb => cb.checked)
    .map(cb => cb.value);
}

function updateVenueSummary() {
  const selected = selectedVenues();
  const total = document.querySelectorAll(".venueCheck").length;
  if (!selected.length) $("venueSummary").textContent = "No venues selected";
  else if (selected.length === total) $("venueSummary").textContent = "All venues selected";
  else $("venueSummary").textContent = `${selected.length} venues: ${selected.join(", ")}`;
}

function setVenueGroup(group) {
  const primary = new Set(["OKX", "HYPERLIQUID", "DYDX", "APEX", "BYBIT", "BINANCE_USDM", "BITGET", "GATE", "KUCOIN"]);
  const dex = new Set(["HYPERLIQUID", "DYDX", "APEX"]);
  const walletRoutes = new Set(["PHANTOM", "METAMASK"]);
  document.querySelectorAll(".venueCheck").forEach(cb => {
    if (group === "all") cb.checked = primary.has(cb.value);
    else if (group === "allRoutes") cb.checked = true;
    else if (group === "none") cb.checked = false;
    else if (group === "dex") cb.checked = dex.has(cb.value);
    else if (group === "walletRoutes") cb.checked = walletRoutes.has(cb.value);
  });
  updateVenueSummary();
  loadData();
}

function currentParams() {
  const venues = selectedVenues();
  return new URLSearchParams({
    venues: venues.length ? venues.join(",") : "NONE",
    quote: $("quote").value,
    limit: $("limit").value,
    min_abs_bps: $("minAbs").value || "0",
    min_base_volume_24h: $("minVol").value || "0",
    search: $("search").value || "",
    only_live: "1"
  });
}

async function loadData() {
  const error = $("error");
  error.style.display = "none";
  $("status").textContent = "Refreshing…";
  try {
    const response = await fetch(`/api/data?${currentParams().toString()}`, {cache: "no-store"});
    const data = await response.json();
    if (!response.ok || !data.ok) throw new Error(data.error || `HTTP ${response.status}`);
    renderStats(data);
    renderRows(data.rows);
  } catch (err) {
    error.textContent = String(err.message || err);
    error.style.display = "block";
    $("status").textContent = "Refresh failed. Check the error above and your terminal logs.";
  }
}

function scheduleRefresh() {
  if (timer) window.clearInterval(timer);
  const secs = Number($("refreshSecs").value || 0);
  if (secs > 0) timer = window.setInterval(loadData, secs * 1000);
}

function rowsToCsv(rows) {
  const fields = [
    "venue", "venue_id", "route", "underlying_data_source", "reference_venue_id", "inst_id", "base", "quote", "index_id", "index_kind", "perp_last", "perp_price_source", "index_price",
    "spread_bps", "abs_spread_bps", "common_index_id", "common_index_kind", "common_index_price", "common_spread_bps", "common_abs_spread_bps", "common_ref_status", "common_ref_sources",
    "bid", "ask", "book_spread_bps", "book_spread_label", "funding_rate_bps",
    "funding_payer", "next_funding_time_utc", "time_to_funding", "funding_interval", "alignment", "signal_action", "vol_base_24h", "vol_usd_24h",
    "open_interest", "state", "ticker_time_utc", "index_time_utc"
  ];
  const escape = (v) => {
    const s = String(v ?? "");
    return /[",\n]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
  };
  return [fields.join(",")].concat(rows.map(r => fields.map(f => escape(r[f])).join(","))).join("\n");
}

function downloadCsv() {
  const csv = rowsToCsv(latestRows);
  const blob = new Blob([csv], {type: "text/csv;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `perp_index_basis_${new Date().toISOString().replaceAll(':','-')}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

["quote", "limit", "minAbs", "minVol", "search"].forEach(id => {
  $(id).addEventListener("change", loadData);
});
document.querySelectorAll(".venueCheck").forEach(cb => {
  cb.addEventListener("change", () => { updateVenueSummary(); loadData(); });
});
$("allVenues").addEventListener("click", () => setVenueGroup("all"));
$("allRoutesVenues").addEventListener("click", () => setVenueGroup("allRoutes"));
$("dexVenues").addEventListener("click", () => setVenueGroup("dex"));
$("walletRoutesVenues").addEventListener("click", () => setVenueGroup("walletRoutes"));
$("noneVenues").addEventListener("click", () => setVenueGroup("none"));
$("search").addEventListener("keyup", (e) => { if (e.key === "Enter") loadData(); });
$("refreshSecs").addEventListener("change", scheduleRefresh);
$("refreshBtn").addEventListener("click", loadData);
$("csvBtn").addEventListener("click", downloadCsv);

updateVenueSummary();
scheduleRefresh();
loadData();
</script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = f"PerpIndexDashboard/{APP_VERSION}"

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _send_bytes(self, body: bytes, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: Mapping[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(body, status=status, content_type="application/json; charset=utf-8")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))

        if path in ("/", "/index.html"):
            self._send_bytes(HTML.encode("utf-8"), content_type="text/html; charset=utf-8")
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "base_urls": {
                        "OKX": OKX_BASE_URL,
                        "HYPERLIQUID": HYPERLIQUID_BASE_URL,
                        "PHANTOM": HYPERLIQUID_BASE_URL,
                        "METAMASK": HYPERLIQUID_BASE_URL,
                        "BYBIT": BYBIT_BASE_URL,
                        "BINANCE_USDM": BINANCE_USDM_BASE_URL,
                        "BITGET": BITGET_BASE_URL,
                        "GATE": GATE_BASE_URL,
                        "KUCOIN": KUCOIN_FUTURES_BASE_URL,
                        "DYDX": DYDX_INDEXER_BASE_URL,
                        "APEX": APEX_OMNI_BASE_URL,
                    },
                    "time_utc": utc_now_iso(),
                }
            )
            return

        if path == "/api/clear-cache":
            CACHE.clear()
            self._send_json({"ok": True, "message": "cache cleared", "time_utc": utc_now_iso()})
            return

        if path == "/api/data":
            try:
                data = build_dashboard_data(query)
                self._send_json(data)
            except Exception as exc:
                traceback.print_exc()
                self._send_json(
                    {
                        "ok": False,
                        "error": str(exc),
                        "type": exc.__class__.__name__,
                        "time_utc": utc_now_iso(),
                    },
                    status=HTTPStatus.BAD_GATEWAY,
                )
            return

        self._send_json({"ok": False, "error": "not found"}, status=HTTPStatus.NOT_FOUND)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local multi-venue perp-vs-index/oracle basis dashboard")
    parser.add_argument("--host", default=os.environ.get("HOST", DEFAULT_HOST), help="Host to bind, default 127.0.0.1")
    parser.add_argument("--port", default=int(os.environ.get("PORT", DEFAULT_PORT)), type=int, help="Port to bind, default 8765")
    parser.add_argument("--cache-ttl", default=CACHE.ttl_seconds, type=int, help="Public response cache TTL in seconds")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    CACHE.ttl_seconds = max(1, int(args.cache_ttl))
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"Perp vs Index / Oracle Basis Dashboard v{APP_VERSION}")
    print(f"Serving on {url}")
    print(f"OKX base URL: {OKX_BASE_URL}")
    print(f"Hyperliquid base URL: {HYPERLIQUID_BASE_URL}")
    print("Phantom and MetaMask route rows use the same Hyperliquid public market-data URL.")
    print(f"Bybit base URL: {BYBIT_BASE_URL}")
    print(f"Binance USDⓈ-M base URL: {BINANCE_USDM_BASE_URL}")
    print(f"Bitget base URL: {BITGET_BASE_URL}")
    print(f"Gate base URL: {GATE_BASE_URL}")
    print(f"KuCoin Futures base URL: {KUCOIN_FUTURES_BASE_URL}")
    print(f"dYdX Indexer base URL: {DYDX_INDEXER_BASE_URL}")
    print(f"ApeX Omni base URL: {APEX_OMNI_BASE_URL}")
    print(f"MAX_DYDX_ORDERBOOKS: {MAX_DYDX_ORDERBOOKS}")
    print(f"MAX_APEX_SYMBOLS: {MAX_APEX_SYMBOLS}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
