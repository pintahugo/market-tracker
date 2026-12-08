import unittest
from datetime import datetime
from unittest.mock import patch

import tracker
from tracker import (
    BuyEvaluation,
    StockMetrics,
    evaluate_buy_opportunity,
    format_evening_message,
    format_morning_message,
    stock_to_metrics,
)


class TestEvaluateBuyOpportunity(unittest.TestCase):
    def test_all_metrics_strong_gives_buy_and_100_coverage(self):
        m = StockMetrics(
            ticker="TEST",
            name="Test Oyj",
            price=100.0,
            change_pct=1.2,
            pe_current=12.0,
            pe_forward=10.5,
            pe_hist_avg=16.0,
            roe_pct=22.0,
            net_debt_to_ebitda=0.8,
            fcf_positive=True,
            pct_below_52w_high=-15.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertIsInstance(ev, BuyEvaluation)
        self.assertEqual(ev.signal, "OSTA")
        self.assertEqual(ev.score, 100)
        self.assertEqual(ev.data_coverage_pct, 100.0)
        self.assertEqual(ev.red_flags, [])
        self.assertEqual(ev.missing_fields, [])

    def test_missing_metric_uses_relative_scoring_without_penalizing_good_stock(self):
        # puuttuva pe_hist_avg (15 p) -> saatavilla 85 %, pistemäärä 78/85 = 92
        m = StockMetrics(
            ticker="MSFT",
            name="Microsoft",
            price=458.57,
            change_pct=0.5,
            pe_current=23.9,
            pe_forward=18.9,
            pe_hist_avg=None,
            roe_pct=34.2,
            net_debt_to_ebitda=0.34,
            fcf_positive=True,
            pct_below_52w_high=-18.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 85.0)
        self.assertEqual(ev.score, 92)
        self.assertEqual(ev.signal, "OSTA")
        self.assertIn("Hist. P/E-vertailu", ev.missing_fields)

    def test_exact_75_percent_coverage_allows_buy(self):
        # Puuttuu pe_forward (15 p) + 52v huippu (10 p) = 25 p -> kattavuus 75.0 %
        m = StockMetrics(
            ticker="COV75",
            name="Coverage 75 Oyj",
            price=50.0,
            change_pct=0.0,
            pe_current=10.0,
            pe_forward=None,
            pe_hist_avg=14.0,
            roe_pct=20.0,
            net_debt_to_ebitda=1.0,
            fcf_positive=True,
            pct_below_52w_high=None,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 75.0)
        self.assertEqual(ev.score, 100)
        self.assertEqual(ev.signal, "OSTA")

    def test_low_coverage_blocks_buy_even_at_100_relative_score(self):
        # Pankkiosake ilman EBITDA:a, FCF:ää ja hist. P/E:tä -> kattavuus 53.0 % < 75 %
        m = StockMetrics(
            ticker="NDA-FI.HE",
            name="Nordea",
            price=16.2,
            change_pct=0.4,
            pe_current=11.9,
            pe_forward=10.4,
            pe_hist_avg=None,
            roe_pct=19.0,
            net_debt_to_ebitda=None,
            fcf_positive=None,
            pct_below_52w_high=-10.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 53.0)
        self.assertEqual(ev.score, 100)
        self.assertEqual(ev.signal, "ODOTA")

    def test_red_flag_blocks_buy_even_with_high_score(self):
        # Punainen lippu (Alle SMA200) ja 52v huippu puuttuu -> pistemäärä 80/90 = 89, eikä OSTA
        m = StockMetrics(
            ticker="RED89",
            name="Below SMA Oyj",
            price=90.0,
            change_pct=-1.0,
            pe_current=12.0,
            pe_forward=12.0,
            pe_hist_avg=16.0,
            roe_pct=25.0,
            net_debt_to_ebitda=0.5,
            fcf_positive=True,
            pct_below_52w_high=None,
            above_sma200=False,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 90.0)
        self.assertEqual(ev.score, 89)
        self.assertIn("Alle SMA200", ev.red_flags)
        self.assertNotEqual(ev.signal, "OSTA")

    def test_red_flag_with_score_over_90_blocks_buy(self):
        # Syvä lasku -46 % antaa punaisen lipun; muut täydet -> 90/100, kattavuus 100 % -> silti ODOTA
        m = StockMetrics(
            ticker="DEEP90",
            name="Deep Pullback Oyj",
            price=54.0,
            change_pct=-2.0,
            pe_current=10.0,
            pe_forward=9.0,
            pe_hist_avg=15.0,
            roe_pct=22.0,
            net_debt_to_ebitda=0.2,
            fcf_positive=True,
            pct_below_52w_high=-46.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.score, 90)
        self.assertEqual(ev.data_coverage_pct, 100.0)
        self.assertEqual(len(ev.red_flags), 1)
        self.assertEqual(ev.signal, "ODOTA")

    def test_all_none_handles_zero_division_safely(self):
        m = StockMetrics(ticker="EMPTY", name="Empty", price=0.0, change_pct=0.0)
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.score, 0)
        self.assertEqual(ev.data_coverage_pct, 0.0)
        self.assertEqual(ev.signal, "VÄHENNÄ")

    def test_severe_debt_and_multiple_red_flags_trigger_sell(self):
        m = StockMetrics(
            ticker="DEBT",
            name="Velka Oyj",
            price=10.0,
            change_pct=-3.5,
            pe_current=40.0,
            pe_forward=35.0,
            pe_hist_avg=20.0,
            roe_pct=4.0,
            net_debt_to_ebitda=5.0,
            fcf_positive=False,
            pct_below_52w_high=-60.0,
            above_sma200=False,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.signal, "MYY")
        self.assertEqual(ev.score, 0)


class TestNtfyMessages(unittest.TestCase):
    def test_morning_message_contains_coverage_and_no_duplicates(self):
        owned_item = {
            "symbol": "NESTE.HE",
            "name": "Neste Oyj",
            "currency": "EUR",
            "price": 24.14,
            "change_pct": 1.25,
            "trailing_pe": 7.7,
            "forward_pe": 8.2,
            "pe_hist_avg": None,
            "roe_pct": 29.3,
            "net_debt_to_ebitda": 0.7,
            "fcf_positive": True,
            "pct_below_52w_high": -32.8,
            "above_sma200": False,
        }
        owned_static = {"symbol": "NESTE.HE", "name": "Neste Oyj", "exchange": "Helsinki"}

        opp_item = {
            "symbol": "MSFT",
            "name": "Microsoft",
            "currency": "USD",
            "price": 458.57,
            "change_pct": 0.8,
        }
        opp_static = {"symbol": "MSFT", "name": "Microsoft", "exchange": "NASDAQ"}
        opp_ev = BuyEvaluation(
            signal="OSTA",
            score=92,
            data_coverage_pct=85.0,
            reasons=["Kohtuullinen tuleva P/E 18.9", "Vahva ROE 34.2 %"],
            red_flags=[],
            missing_fields=["Hist. P/E-vertailu"],
        )

        fixed_tue = datetime(2026, 12, 8, 8, 55)
        title, body = format_morning_message(
            [(owned_item, owned_static)],
            opportunities=[(opp_item, opp_static, opp_ev)],
            now=fixed_tue,
        )

        self.assertEqual(title, "📊 Osakeaamu: Tiistai")
        self.assertIn("💼 Omat osakkeet:", body)
        self.assertIn("Neste: 24.14 € (+1.2%)", body)
        self.assertIn("data 85%", body)
        self.assertIn("✨ Uudet mahdollisuudet:", body)
        self.assertIn("Microsoft: 458.57 $ (+0.8%) [🟢 OSTA 92/100, data 85%]", body)
        self.assertEqual(body.count("Neste"), 1)

    def test_evening_message_includes_coverage_and_news(self):
        owned_item = {
            "symbol": "NVDA",
            "name": "NVIDIA Corporation",
            "currency": "USD",
            "price": 130.87,
            "change_pct": -3.1,
            "trailing_pe": 14.1,
            "forward_pe": 7.9,
            "pe_hist_avg": None,
            "roe_pct": 117.4,
            "net_debt_to_ebitda": -0.2,
            "fcf_positive": True,
            "pct_below_52w_high": -46.2,
            "above_sma200": False,
        }
        owned_static = {"symbol": "NVDA", "name": "NVIDIA Corporation", "exchange": "NASDAQ"}
        fixed_tue = datetime(2026, 12, 8, 17, 35)

        title, body = format_evening_message(
            [(owned_item, owned_static)],
            opportunities=[],
            news_fetcher=lambda sym, max_items=1: ["AI demand remains strong"],
            now=fixed_tue,
        )
        self.assertEqual(title, "📊 Osakeilta: Tiistai")
        self.assertIn("NVIDIA: 130.87 $ (-3.1%) — 🟡 ODOTA (76/100, data 85%)", body)
        self.assertIn("🗞️ Päivän uutispoiminnot:", body)
        self.assertIn("AI demand remains strong", body)

    def test_send_morning_notification_invokes_send_ntfy(self):
        item = {"symbol": "TEST", "name": "Test", "currency": "EUR", "price": 10.0, "change_pct": 0.5}
        static = {"symbol": "TEST", "name": "Test"}
        with patch.object(tracker, "screen_opportunities", return_value=[]), patch.object(
            tracker, "_send_ntfy"
        ) as mock_send:
            tracker.send_morning_notification([(item, static)], topic="test-topic")
            mock_send.assert_called_once()
            kwargs = mock_send.call_args.kwargs
            self.assertEqual(kwargs["topic"], "test-topic")
            self.assertIn("data 0%", kwargs["body"])


class TestStockToMetrics(unittest.TestCase):
    def test_handles_missing_price_and_change(self):
        m = stock_to_metrics({"symbol": "MISSING", "price": None, "change_pct": None})
        self.assertEqual(m.price, 0.0)
        self.assertEqual(m.change_pct, 0.0)
        self.assertIsNone(m.above_sma200)


class TestViewsAndScreener(unittest.TestCase):
    def test_detail_view_handles_none_change_pct(self):
        sample = {
            "symbol": "TEST.HE",
            "name": "Test Oyj",
            "currency": "EUR",
            "price": None,
            "change": None,
            "change_pct": None,
            "trailing_pe": None,
            "forward_pe": None,
            "pe_hist_avg": None,
            "roe_pct": None,
            "net_debt_to_ebitda": None,
            "fcf_positive": None,
            "pct_below_52w_high": None,
            "above_sma200": None,
            "market_cap": None,
            "dividend_yield": None,
            "fifty_two_low": None,
            "fifty_two_high": None,
            "target_price": None,
            "recommendation": None,
        }
        with patch.object(tracker, "fetch_stock_data", return_value=sample):
            tracker.print_detail_view("TEST.HE")

    def test_export_markdown_report_writes_coverage_and_signal(self):
        import os
        import tempfile

        item = {
            "symbol": "MSFT",
            "name": "Microsoft",
            "currency": "USD",
            "price": 450.0,
            "change_pct": 1.0,
            "trailing_pe": 23.0,
            "forward_pe": 18.0,
            "pe_hist_avg": None,
            "roe_pct": 30.0,
            "net_debt_to_ebitda": 0.5,
            "fcf_positive": True,
            "pct_below_52w_high": -15.0,
            "above_sma200": True,
            "market_cap": 3e12,
            "dividend_yield": 0.008,
            "target_price": 500.0,
            "recommendation": "buy",
        }
        static = {"symbol": "MSFT", "name": "Microsoft", "exchange": "NASDAQ"}
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "report.md")
            tracker.export_markdown_report([(item, static)], filename=out_path)
            with open(out_path, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("92/100", content)
            self.assertIn("85%", content)
            self.assertIn("🟢 OSTA", content)

    def test_screen_opportunities_only_returns_buy_and_excludes_owned(self):
        def fake_fetch(sym):
            if sym == "OWNED":
                return {
                    "symbol": "OWNED",
                    "name": "Owned Buy",
                    "price": 100.0,
                    "change_pct": 1.0,
                    "forward_pe": 10.0,
                    "roe_pct": 25.0,
                    "net_debt_to_ebitda": 0.5,
                    "fcf_positive": True,
                    "pct_below_52w_high": -15.0,
                    "above_sma200": True,
                }
            if sym == "NEWBUY":
                return {
                    "symbol": "NEWBUY",
                    "name": "New Buy",
                    "price": 100.0,
                    "change_pct": 1.0,
                    "forward_pe": 10.0,
                    "roe_pct": 25.0,
                    "net_debt_to_ebitda": 0.5,
                    "fcf_positive": True,
                    "pct_below_52w_high": -15.0,
                    "above_sma200": True,
                }
            return {
                "symbol": "WAIT",
                "name": "Wait Stock",
                "price": 100.0,
                "change_pct": 0.0,
                "forward_pe": 25.0,
                "roe_pct": 10.0,
            }

        universe = [
            {"symbol": "OWNED", "name": "Owned Buy", "exchange": "NASDAQ"},
            {"symbol": "NEWBUY", "name": "New Buy", "exchange": "NASDAQ"},
            {"symbol": "WAIT", "name": "Wait Stock", "exchange": "NASDAQ"},
        ]
        with patch.object(tracker, "fetch_stock_data", side_effect=fake_fetch):
            hits = tracker.screen_opportunities(opportunity_stocks=universe, exclude_symbols={"OWNED"})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][1]["symbol"], "NEWBUY")
        self.assertEqual(hits[0][2].signal, "OSTA")
        self.assertEqual(hits[0][2].data_coverage_pct, 85.0)


if __name__ == "__main__":
    unittest.main()
