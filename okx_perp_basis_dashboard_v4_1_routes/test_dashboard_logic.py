import unittest

import app


class DashboardLogicTest(unittest.TestCase):
    def test_parse_swap_inst_id(self):
        self.assertEqual(app.parse_swap_inst_id("BTC-USDT-SWAP"), ("BTC", "USDT", "BTC-USDT"))
        self.assertEqual(app.parse_swap_inst_id("ETH-USD-SWAP"), ("ETH", "USD", "ETH-USD"))

    def test_okx_combine_rows_and_sorting(self):
        tickers = [
            {
                "instId": "BTC-USDT-SWAP",
                "last": "100400",
                "bidPx": "100390",
                "askPx": "100410",
                "volCcy24h": "1234",
                "vol24h": "100",
                "ts": "1700000000000",
            },
            {
                "instId": "ETH-USDT-SWAP",
                "last": "1990",
                "bidPx": "1989",
                "askPx": "1991",
                "volCcy24h": "4321",
                "vol24h": "200",
                "ts": "1700000000000",
            },
        ]
        indexes = {
            "BTC-USDT": {"instId": "BTC-USDT", "idxPx": "100000", "ts": "1700000000000"},
            "ETH-USDT": {"instId": "ETH-USDT", "idxPx": "2000", "ts": "1700000000000"},
        }
        instruments = {
            "BTC-USDT-SWAP": {"state": "live"},
            "ETH-USDT-SWAP": {"state": "live"},
        }
        funding = {
            "BTC-USDT-SWAP": {"fundingRate": "0.0001", "nextFundingTime": "1700003600000"},
            "ETH-USDT-SWAP": {"fundingRate": "-0.0002", "nextFundingTime": "1700003600000"},
        }
        rows, skipped = app.combine_rows(tickers, indexes, instruments, funding, quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        # ETH is -50 bps; BTC is +40 bps, so ETH ranks first by abs spread.
        self.assertEqual(rows[0]["inst_id"], "ETH-USDT-SWAP")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertAlmostEqual(rows[1]["spread_bps"], 40.0)
        self.assertEqual(rows[1]["alignment"], "rich + longs pay")
        self.assertEqual(skipped["no_index"], 0)

    def test_hyperliquid_combine_rows_and_sorting(self):
        payload = [
            {
                "universe": [
                    {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
                    {"name": "ETH", "szDecimals": 4, "maxLeverage": 50},
                    {"name": "OLD", "isDelisted": True},
                ]
            },
            [
                {
                    "midPx": "100300",
                    "markPx": "100310",
                    "oraclePx": "100000",
                    "funding": "0.0001",
                    "impactPxs": ["100280", "100320"],
                    "dayNtlVlm": "1000000",
                    "openInterest": "50",
                },
                {
                    "midPx": "1988",
                    "markPx": "1987",
                    "oraclePx": "2000",
                    "funding": "-0.0002",
                    "impactPxs": ["1987", "1989"],
                    "dayNtlVlm": "500000",
                    "openInterest": "1000",
                },
                {
                    "midPx": "1",
                    "oraclePx": "1",
                    "funding": "0",
                },
            ],
        ]
        rows, skipped = app.combine_hyperliquid_rows(payload, quote_filter="ALL", only_live=True)
        self.assertEqual(len(rows), 2)
        # ETH is -60 bps; BTC is +30 bps, so ETH ranks first by abs spread.
        self.assertEqual(rows[0]["inst_id"], "ETH-USD-PERP")
        self.assertAlmostEqual(rows[0]["spread_bps"], -60.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(rows[1]["venue_id"], "HYPERLIQUID")
        self.assertEqual(skipped["not_live"], 1)


    def test_common_reference_fields_are_separate_from_native_reference(self):
        rows = [
            {
                "venue_id": "OKX",
                "venue": "OKX",
                "inst_id": "BTC-USDT-SWAP",
                "base": "BTC",
                "quote": "USDT",
                "index_id": "BTC-USDT",
                "index_kind": "OKX index",
                "index_price": 100000.0,
                "perp_last": 100400.0,
                "spread_bps": 40.0,
                "abs_spread_bps": 40.0,
            },
            {
                "venue_id": "HYPERLIQUID",
                "venue": "Hyperliquid",
                "inst_id": "BTC-USD-PERP",
                "base": "BTC",
                "quote": "USDC",
                "index_id": "BTC-ORACLE",
                "index_kind": "Hyperliquid oracle",
                "index_price": 100200.0,
                "perp_last": 100300.0,
                "spread_bps": 9.980039920159681,
                "abs_spread_bps": 9.980039920159681,
            },
        ]
        app.add_common_reference_fields(rows)
        # Native fields are preserved; common reference is a separate median.
        self.assertEqual(rows[0]["native_index_id"], "BTC-USDT")
        self.assertEqual(rows[1]["native_index_id"], "BTC-ORACLE")
        self.assertEqual(rows[0]["common_ref_status"], "cross-venue")
        self.assertAlmostEqual(rows[0]["common_index_price"], 100100.0)
        self.assertAlmostEqual(rows[0]["common_spread_bps"], (100400.0 / 100100.0 - 1.0) * 10000.0)


    def test_bybit_combine_rows(self):
        tickers = [
            {"symbol": "BTCUSDT", "lastPrice": "100200", "indexPrice": "100000", "bid1Price": "100190", "ask1Price": "100210", "fundingRate": "0.0001", "nextFundingTime": "1700003600000", "volume24h": "10", "turnover24h": "1000000", "openInterest": "100"},
            {"symbol": "ETHUSDT", "lastPrice": "1990", "indexPrice": "2000", "bid1Price": "1989", "ask1Price": "1991", "fundingRate": "-0.0002", "nextFundingTime": "1700003600000", "volume24h": "20"},
        ]
        instruments = {
            "BTCUSDT": {"symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "contractType": "LinearPerpetual", "status": "Trading"},
            "ETHUSDT": {"symbol": "ETHUSDT", "baseCoin": "ETH", "quoteCoin": "USDT", "contractType": "LinearPerpetual", "status": "Trading"},
        }
        rows, skipped = app.combine_bybit_rows(tickers, instruments, quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETHUSDT")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(skipped["bad_price"], 0)

    def test_binance_combine_rows(self):
        premium = [
            {"symbol": "BTCUSDT", "markPrice": "100210", "indexPrice": "100000", "lastFundingRate": "0.0001", "nextFundingTime": "1700003600000", "time": "1700000000000"},
            {"symbol": "ETHUSDT", "markPrice": "1995", "indexPrice": "2000", "lastFundingRate": "-0.0001", "nextFundingTime": "1700003600000", "time": "1700000000000"},
        ]
        exchange_info = {"symbols": [
            {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
            {"symbol": "ETHUSDT", "baseAsset": "ETH", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
        ]}
        book = {"BTCUSDT": {"bidPrice": "100190", "askPrice": "100210"}, "ETHUSDT": {"bidPrice": "1989", "askPrice": "1991"}}
        t24 = {"BTCUSDT": {"lastPrice": "100200", "volume": "10", "quoteVolume": "1000000"}, "ETHUSDT": {"lastPrice": "1990", "volume": "20"}}
        rows, skipped = app.combine_binance_rows(premium, exchange_info, book, t24, quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETHUSDT")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[1]["venue_id"], "BINANCE_USDM")
        self.assertEqual(skipped["no_instrument"], 0)

    def test_bitget_combine_rows(self):
        tickers = [
            {"symbol": "BTCUSDT", "lastPr": "100300", "bidPr": "100290", "askPr": "100310", "indexPrice": "100000", "fundingRate": "0.0001", "baseVolume": "10", "ts": "1700000000000"},
            {"symbol": "ETHUSDT", "lastPr": "1988", "bidPr": "1987", "askPr": "1989", "indexPrice": "2000", "fundingRate": "-0.0002", "baseVolume": "20", "ts": "1700000000000"},
        ]
        contracts = {"BTCUSDT": {"baseCoin": "BTC", "quoteCoin": "USDT", "symbolStatus": "normal"}, "ETHUSDT": {"baseCoin": "ETH", "quoteCoin": "USDT", "symbolStatus": "normal"}}
        funding = {"BTCUSDT": {"fundingRate": "0.0001", "nextUpdate": "1700003600000", "fundingRateInterval": "8"}, "ETHUSDT": {"fundingRate": "-0.0002", "nextUpdate": "1700003600000", "fundingRateInterval": "8"}}
        rows, skipped = app.combine_bitget_rows(tickers, contracts, funding, "USDT-FUTURES", quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETHUSDT")
        self.assertAlmostEqual(rows[0]["spread_bps"], -60.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(skipped["delivery"], 0)

    def test_gate_combine_rows(self):
        tickers = [
            {"contract": "BTC_USDT", "last": "100400", "highest_bid": "100390", "lowest_ask": "100410", "index_price": "100000", "funding_rate": "0.0001", "volume_24h": "10"},
            {"contract": "ETH_USDT", "last": "1990", "highest_bid": "1989", "lowest_ask": "1991", "index_price": "2000", "funding_rate": "-0.0002", "volume_24h": "20"},
        ]
        contracts = {"BTC_USDT": {"name": "BTC_USDT", "in_delisting": False, "funding_next_apply": "1700003600", "funding_interval": "28800"}, "ETH_USDT": {"name": "ETH_USDT", "in_delisting": False, "funding_next_apply": "1700003600", "funding_interval": "28800"}}
        rows, skipped = app.combine_gate_rows(tickers, contracts, quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETH_USDT")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[1]["venue_id"], "GATE")
        self.assertEqual(skipped["bad_symbol"], 0)

    def test_kucoin_combine_rows(self):
        contracts = [
            {"symbol": "XBTUSDTM", "displayBaseCurrency": "BTC", "quoteCurrency": "USDT", "status": "Open", "expireDate": None, "lastTradePrice": "100200", "indexPrice": "100000", "fundingFeeRate": "0.0001", "nextFundingRateDateTime": "1700003600000", "volumeOf24h": "10"},
            {"symbol": "ETHUSDTM", "displayBaseCurrency": "ETH", "quoteCurrency": "USDT", "status": "Open", "expireDate": None, "lastTradePrice": "1990", "indexPrice": "2000", "fundingFeeRate": "-0.0002", "nextFundingRateDateTime": "1700003600000", "volumeOf24h": "20"},
        ]
        rows, skipped = app.combine_kucoin_rows(contracts, quote_filter="USDT")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETHUSDTM")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(skipped["delivery"], 0)


    def test_parse_selected_venues_multi_checkbox_params(self):
        self.assertEqual(
            app.parse_selected_venues({"venues": "HYPERLIQUID,DYDX,APEX"}),
            ("HYPERLIQUID", "DYDX", "APEX"),
        )
        self.assertEqual(app.parse_selected_venues({"venues": "NONE"}), tuple())
        self.assertIn("OKX", app.parse_selected_venues({"venues": "ALL"}))

    def test_dydx_combine_rows_with_mocked_orderbooks(self):
        markets = [
            {
                "ticker": "BTC-USD",
                "status": "ACTIVE",
                "oraclePrice": "100000",
                "nextFundingRate": "0.0001",
                "nextFundingAt": "2099-01-01T01:00:00Z",
                "volume24H": "1000000",
                "openInterest": "100",
                "initialMarginFraction": "0.02",
            },
            {
                "ticker": "ETH-USD",
                "status": "ACTIVE",
                "oraclePrice": "2000",
                "nextFundingRate": "-0.0002",
                "nextFundingAt": "2099-01-01T01:00:00Z",
                "volume24H": "800000",
                "openInterest": "200",
            },
        ]
        original = app.get_dydx_orderbook
        try:
            def fake_orderbook(ticker):
                if ticker == "BTC-USD":
                    return {"bids": [{"price": "100390", "size": "1"}], "asks": [{"price": "100410", "size": "1"}]}
                if ticker == "ETH-USD":
                    return {"bids": [{"price": "1989", "size": "1"}], "asks": [{"price": "1991", "size": "1"}]}
                raise AssertionError(ticker)
            app.get_dydx_orderbook = fake_orderbook
            rows, skipped = app.combine_dydx_rows(markets, quote_filter="USD")
        finally:
            app.get_dydx_orderbook = original
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETH-USD")
        self.assertEqual(rows[0]["venue_id"], "DYDX")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(rows[1]["alignment"], "rich + longs pay")
        self.assertEqual(skipped["orderbook_error"], 0)

    def test_apex_combine_rows_with_mocked_tickers(self):
        contracts = [
            {"crossSymbolName": "BTCUSDT", "symbol": "BTC-USDT", "settleAssetId": "USDT", "enableTrade": True, "enableDisplay": True},
            {"crossSymbolName": "ETHUSDT", "symbol": "ETH-USDT", "settleAssetId": "USDT", "enableTrade": True, "enableDisplay": True},
        ]
        orig_ticker = app.get_apex_ticker
        orig_depth = app.get_apex_depth
        try:
            def fake_ticker(symbol):
                if symbol == "BTCUSDT":
                    return {"lastPrice": "100400", "indexPrice": "100000", "predictedFundingRate": "0.0001", "nextFundingTime": "2099-01-01T01:00:00Z", "volume24h": "10", "turnover24h": "1000000"}
                if symbol == "ETHUSDT":
                    return {"lastPrice": "1990", "indexPrice": "2000", "predictedFundingRate": "-0.0002", "nextFundingTime": "2099-01-01T01:00:00Z", "volume24h": "20", "turnover24h": "800000"}
                raise AssertionError(symbol)
            def fake_depth(symbol):
                if symbol == "BTCUSDT":
                    return {"bids": [{"price": "100390"}], "asks": [{"price": "100410"}]}
                if symbol == "ETHUSDT":
                    return {"bids": [{"price": "1989"}], "asks": [{"price": "1991"}]}
                raise AssertionError(symbol)
            app.get_apex_ticker = fake_ticker
            app.get_apex_depth = fake_depth
            rows, skipped = app.combine_apex_rows(contracts, quote_filter="USDT")
        finally:
            app.get_apex_ticker = orig_ticker
            app.get_apex_depth = orig_depth
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inst_id"], "ETH-USDT")
        self.assertEqual(rows[0]["venue_id"], "APEX")
        self.assertAlmostEqual(rows[0]["spread_bps"], -50.0)
        self.assertEqual(rows[0]["alignment"], "cheap + shorts pay")
        self.assertEqual(rows[1]["alignment"], "rich + longs pay")
        self.assertEqual(skipped["ticker_error"], 0)


if __name__ == "__main__":
    unittest.main()
