import json
import os
import subprocess
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

import tracker
import universe
from market_tracker.market_context import (
    MarketContext,
    MarketContextProvider,
    build_news_links,
    compute_index_trend_from_closes,
    describe_earnings_proximity,
    format_market_environment_markdown,
    resolve_sector_etf,
)
from market_tracker.paper_trading import (
    append_exit_warning_to_report,
    compute_paper_trading_stats,
    evaluate_exit_warning,
    exit_warning_history_key,
    generate_paper_trading_summary_markdown,
    load_paper_trades,
    record_paper_trade,
    save_paper_trades,
    update_paper_trades,
)
from tracker import (
    EVENING_DIGEST_HISTORY_KEY,
    LOCAL_TZ,
    BuyEvaluation,
    StockMetrics,
    _extract_series_from_download,
    build_metrics_from_cache_and_price,
    build_report_filename,
    build_report_url,
    can_send_buy_alert_today,
    can_send_evening_digest_today,
    compute_ev_to_gross_profit,
    compute_roic_pct,
    evaluate_buy_opportunity,
    fetch_universe_metrics,
    fetch_watchlist_metrics,
    filter_watchlist,
    format_evening_message,
    format_morning_message,
    generate_buy_report_markdown,
    get_active_watchlist,
    get_stock_session_info,
    get_us_session_info,
    is_cache_entry_fresh,
    is_evening_digest_window,
    load_alert_history,
    load_fundamentals_cache,
    parse_universe_arg,
    publish_reports_to_git,
    record_buy_alert_sent,
    record_evening_digest_sent,
    run_automatic_bot,
    save_alert_history,
    save_fundamentals_cache,
    send_ntfy_message,
    stock_to_metrics,
)


class TestRoicAndEvGp(unittest.TestCase):
    def test_compute_roic_pct_standard_formula(self):
        # EBIT=200, tax=0.25 -> NOPAT=150; IC=600+400-200=800 -> ROIC=18.75 %
        self.assertEqual(compute_roic_pct(200.0, 0.25, 600.0, 400.0, 200.0), 18.75)

    def test_compute_roic_pct_clamps_tax_and_handles_edge_cases(self):
        # Veroaste rajataan [0.0, 0.50]
        self.assertEqual(compute_roic_pct(100.0, -0.2, 500.0, 0.0, 0.0), 20.0)
        self.assertEqual(compute_roic_pct(100.0, 0.8, 500.0, 0.0, 0.0), 10.0)
        # Negatiivinen tai nolla sijoitettu pääoma -> None
        self.assertIsNone(compute_roic_pct(100.0, 0.2, 100.0, 50.0, 200.0))
        self.assertIsNone(compute_roic_pct(100.0, 0.2, 100.0, 0.0, 100.0))
        # Puuttuva rivi -> None
        self.assertIsNone(compute_roic_pct(None, 0.2, 500.0, 100.0, 50.0))
        self.assertIsNone(compute_roic_pct(100.0, None, 500.0, 100.0, 50.0))

    def test_compute_ev_to_gross_profit_standard_and_edge_cases(self):
        # EV = 1000 + 300 - 100 = 1200; GP = 200 -> 6.0x
        self.assertEqual(compute_ev_to_gross_profit(1000.0, 300.0, 100.0, 200.0), 6.0)
        # Virheelliset / puuttuvat arvot -> None
        self.assertIsNone(compute_ev_to_gross_profit(1000.0, 100.0, 50.0, 0.0))
        self.assertIsNone(compute_ev_to_gross_profit(1000.0, 100.0, 50.0, -10.0))
        self.assertIsNone(compute_ev_to_gross_profit(0.0, 100.0, 50.0, 200.0))
        self.assertIsNone(compute_ev_to_gross_profit(100.0, 0.0, 500.0, 200.0))
        self.assertIsNone(compute_ev_to_gross_profit(1000.0, None, 50.0, 200.0))

    def test_fetch_stock_data_computes_roic_and_ev_gp_same_currency(self):
        fake_ticker = MagicMock()
        fake_ticker.info = {
            "symbol": "TEST",
            "shortName": "Test Corp",
            "currency": "USD",
            "financialCurrency": "USD",
            "marketState": "REGULAR",
            "currentPrice": 100.0,
            "regularMarketPreviousClose": 98.0,
            "marketCap": 1000.0,
            "totalDebt": 300.0,
            "totalCash": 100.0,
            "ebitda": 200.0,
            "grossProfits": 200.0,
            "freeCashflow": 120.0,
            "returnOnEquity": 0.20,
            "forwardPE": 12.0,
            "fiftyTwoWeekHigh": 120.0,
            "twoHundredDayAverage": 95.0,
        }
        fake_ticker.income_stmt = pd.DataFrame(
            {"2025-12-31": [200.0, 40.0, 200.0]},
            index=["EBIT", "Tax Provision", "Pretax Income"],
        )
        fake_ticker.balance_sheet = pd.DataFrame(
            {"2025-12-31": [600.0, 300.0, 100.0]},
            index=[
                "Stockholders Equity",
                "Total Debt",
                "Cash Cash Equivalents And Short Term Investments",
            ],
        )
        with patch("yfinance.Ticker", return_value=fake_ticker):
            data = tracker.fetch_stock_data("TEST")

        # NOPAT = 200 * (1 - 40/200) = 160; IC = 600 + 300 - 100 = 800 -> ROIC = 20.0 %
        self.assertEqual(data["roic_pct"], 20.0)
        # EV/GP = (1000 + 300 - 100) / 200 = 6.0x
        self.assertEqual(data["ev_to_gross_profit"], 6.0)

    def test_fetch_stock_data_skips_ev_gp_when_currencies_mismatch(self):
        fake_ticker = MagicMock()
        fake_ticker.info = {
            "symbol": "ADR",
            "shortName": "ADR Corp",
            "currency": "USD",
            "financialCurrency": "TWD",
            "marketState": "REGULAR",
            "currentPrice": 200.0,
            "regularMarketPreviousClose": 198.0,
            "marketCap": 1_000_000.0,
            "totalDebt": 300_000.0,
            "totalCash": 100_000.0,
            "grossProfits": 200_000.0,
        }
        fake_ticker.income_stmt = pd.DataFrame(
            {"2025-12-31": [500.0, 0.20]},
            index=["EBIT", "Tax Rate For Calcs"],
        )
        fake_ticker.balance_sheet = pd.DataFrame(
            {"2025-12-31": [1_800.0, 300.0, 100.0]},
            index=[
                "Stockholders Equity",
                "Total Debt",
                "Cash Cash Equivalents And Short Term Investments",
            ],
        )
        with patch("yfinance.Ticker", return_value=fake_ticker):
            data = tracker.fetch_stock_data("ADR")

        # ROIC lasketaan raportointivaluutassa (valuutta supistuu pois), EV/GP ohitetaan
        self.assertEqual(data["roic_pct"], 20.0)
        self.assertIsNone(data["ev_to_gross_profit"])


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
            roic_pct=25.0,
            ev_to_gross_profit=6.5,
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
        # Hist. P/E puuttuu (12 p) -> saatavilla 88 %, pisteet (6+12+18+15+13+9+9)/88 = 82/88 = 93
        m = StockMetrics(
            ticker="MSFT",
            name="Microsoft",
            price=458.57,
            change_pct=0.5,
            pe_current=23.9,
            pe_forward=18.9,
            pe_hist_avg=None,
            roe_pct=34.2,
            roic_pct=28.0,
            ev_to_gross_profit=7.5,
            net_debt_to_ebitda=0.34,
            fcf_positive=True,
            pct_below_52w_high=-18.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 88.0)
        self.assertEqual(ev.score, 93)
        self.assertEqual(ev.signal, "OSTA")
        self.assertIn("Hist. P/E", ev.missing_fields)

    def test_roic_takes_precedence_and_roe_acts_as_fallback(self):
        # Vahva ROIC voittaa heikon ROE:n
        m_roic = StockMetrics(
            ticker="ROIC",
            name="ROIC Oyj",
            price=50.0,
            change_pct=0.0,
            pe_forward=11.0,
            ev_to_gross_profit=6.0,
            roic_pct=20.0,
            roe_pct=5.0,
            fcf_positive=True,
            net_debt_to_ebitda=0.5,
            above_sma200=True,
            pct_below_52w_high=-12.0,
        )
        ev_roic = evaluate_buy_opportunity(m_roic)
        self.assertEqual(ev_roic.red_flags, [])
        self.assertEqual(ev_roic.score, 100)
        self.assertEqual(ev_roic.signal, "OSTA")

        # Puuttuva ROIC käyttää ROE-fallbackia
        m_fallback = StockMetrics(
            ticker="ROE",
            name="Fallback Oyj",
            price=50.0,
            change_pct=0.0,
            pe_forward=11.0,
            ev_to_gross_profit=6.0,
            roic_pct=None,
            roe_pct=22.0,
            fcf_positive=True,
            net_debt_to_ebitda=0.5,
            above_sma200=True,
            pct_below_52w_high=-12.0,
        )
        ev_fb = evaluate_buy_opportunity(m_fallback)
        self.assertEqual(ev_fb.data_coverage_pct, 88.0)
        self.assertEqual(ev_fb.score, 100)
        self.assertEqual(ev_fb.signal, "OSTA")
        self.assertTrue(any("ROE" in r and "fallback" in r for r in ev_fb.reasons))

    def test_high_ev_gp_adds_red_flag_and_blocks_buy(self):
        m = StockMetrics(
            ticker="EXP",
            name="Expensive Oyj",
            price=100.0,
            change_pct=0.0,
            pe_current=12.0,
            pe_forward=12.0,
            pe_hist_avg=16.0,
            ev_to_gross_profit=22.0,
            roic_pct=25.0,
            fcf_positive=True,
            net_debt_to_ebitda=0.5,
            above_sma200=True,
            pct_below_52w_high=-12.0,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertTrue(any("EV/GP" in rf for rf in ev.red_flags))
        self.assertNotEqual(ev.signal, "OSTA")

    def test_exact_75_percent_coverage_allows_buy(self):
        # Puuttuu pe_forward (12 p) + net_debt_to_ebitda (13 p) = 25 p -> kattavuus 75.0 %
        m = StockMetrics(
            ticker="COV75",
            name="Coverage 75 Oyj",
            price=50.0,
            change_pct=0.0,
            pe_current=10.0,
            pe_forward=None,
            pe_hist_avg=14.0,
            ev_to_gross_profit=5.0,
            roic_pct=20.0,
            net_debt_to_ebitda=None,
            fcf_positive=True,
            pct_below_52w_high=-15.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 75.0)
        self.assertEqual(ev.score, 100)
        self.assertEqual(ev.signal, "OSTA")

    def test_low_coverage_blocks_buy_even_at_100_relative_score(self):
        # Pankkiosake ilman Hist. P/E (12), EV/GP (12), Velka/EBITDA (13) ja FCF (15) -> kattavuus 48.0 % < 75 %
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
        self.assertEqual(ev.data_coverage_pct, 48.0)
        self.assertEqual(ev.score, 100)
        self.assertEqual(ev.signal, "ODOTA")

    def test_red_flag_blocks_buy_even_with_high_score(self):
        # Alle SMA200 (red flag) ja 52v huippu puuttuu -> 82/91 = 90, mutta punainen lippu estää OSTA-signaalin
        m = StockMetrics(
            ticker="RED90",
            name="Below SMA Oyj",
            price=90.0,
            change_pct=-1.0,
            pe_current=12.0,
            pe_forward=12.0,
            pe_hist_avg=16.0,
            ev_to_gross_profit=6.0,
            roic_pct=25.0,
            net_debt_to_ebitda=0.5,
            fcf_positive=True,
            pct_below_52w_high=None,
            above_sma200=False,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.data_coverage_pct, 91.0)
        self.assertEqual(ev.score, 90)
        self.assertIn("Alle SMA200", ev.red_flags)
        self.assertNotEqual(ev.signal, "OSTA")

    def test_red_flag_with_score_over_90_blocks_buy(self):
        # Syvä lasku -46 % antaa punaisen lipun; muut täydet -> 91/100, kattavuus 100 % -> silti ODOTA
        m = StockMetrics(
            ticker="DEEP91",
            name="Deep Pullback Oyj",
            price=54.0,
            change_pct=-2.0,
            pe_current=10.0,
            pe_forward=9.0,
            pe_hist_avg=15.0,
            ev_to_gross_profit=6.0,
            roic_pct=22.0,
            net_debt_to_ebitda=0.2,
            fcf_positive=True,
            pct_below_52w_high=-46.0,
            above_sma200=True,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.score, 91)
        self.assertEqual(ev.data_coverage_pct, 100.0)
        self.assertEqual(len(ev.red_flags), 1)
        self.assertEqual(ev.signal, "ODOTA")

    def test_all_none_handles_zero_division_safely(self):
        m = StockMetrics(ticker="EMPTY", name="Empty", price=0.0, change_pct=0.0)
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.score, 0)
        self.assertEqual(ev.data_coverage_pct, 0.0)
        self.assertEqual(ev.signal, "VÄHENNÄ")
        self.assertEqual(ev.missing_fields, ["Tuleva P/E", "Hist. P/E", "EV/GP"])

        m_missing_return = StockMetrics(
            ticker="NORET",
            name="No Return Oyj",
            price=10.0,
            change_pct=0.0,
            pe_current=10.0,
            pe_forward=10.0,
            pe_hist_avg=15.0,
            ev_to_gross_profit=6.0,
        )
        self.assertIn("ROIC/ROE", evaluate_buy_opportunity(m_missing_return).missing_fields)

    def test_severe_debt_and_multiple_red_flags_trigger_sell(self):
        m = StockMetrics(
            ticker="DEBT",
            name="Velka Oyj",
            price=10.0,
            change_pct=-3.5,
            pe_current=40.0,
            pe_forward=35.0,
            pe_hist_avg=20.0,
            ev_to_gross_profit=25.0,
            roic_pct=2.0,
            net_debt_to_ebitda=5.0,
            fcf_positive=False,
            pct_below_52w_high=-60.0,
            above_sma200=False,
        )
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.signal, "MYY")
        self.assertEqual(ev.score, 0)


class TestWatchlistAndSessions(unittest.TestCase):
    def test_filter_watchlist_keeps_intel_and_normalizes(self):
        result = filter_watchlist([" nvda ", "intc", "INTC", "", "neste.he"])
        self.assertEqual(result, ["NVDA", "INTC", "INTC", "NESTE.HE"])

    def test_get_active_watchlist_includes_intel_and_deduplicates(self):
        wl = get_active_watchlist()
        syms = [s["symbol"] for s in wl]
        self.assertIn("INTC", syms)
        self.assertIn("MSFT", syms)
        self.assertIn("NESTE.HE", syms)
        self.assertEqual(len(syms), len(set(syms)))

    def test_us_session_overnight_4am_finnish_time_allows_alerts_with_thin_liquidity(self):
        # Tiistai 04:00 EET (talviaika UTC+2) = Maanantai 21:00 ET (yökauppa)
        dt_fi = datetime(2026, 12, 8, 4, 0, tzinfo=LOCAL_TZ)
        label, is_open, thin = get_us_session_info(dt_fi.astimezone(ZoneInfo("UTC")))
        self.assertIn("Yökauppa", label)
        self.assertTrue(is_open)
        self.assertTrue(thin)

    def test_us_session_main_session_and_maintenance_and_weekend(self):
        # 20:00 EET = 13:00 ET (pääsessio)
        main_fi = datetime(2026, 12, 8, 20, 0, tzinfo=LOCAL_TZ)
        label, is_open, thin = get_us_session_info(main_fi)
        self.assertIn("Pääsessio", label)
        self.assertTrue(is_open)
        self.assertFalse(thin)

        # 03:30 EET = 20:30 ET (huoltotauko)
        maint_fi = datetime(2026, 12, 8, 3, 30, tzinfo=LOCAL_TZ)
        label_m, open_m, thin_m = get_us_session_info(maint_fi)
        self.assertIn("Huoltotauko", label_m)
        self.assertFalse(open_m)
        self.assertTrue(thin_m)

        # Lauantai
        sat_fi = datetime(2026, 12, 5, 14, 0, tzinfo=LOCAL_TZ)
        label_w, open_w, _ = get_us_session_info(sat_fi)
        self.assertIn("Viikonloppu", label_w)
        self.assertFalse(open_w)

    def test_is_evening_digest_window(self):
        self.assertTrue(is_evening_digest_window(datetime(2026, 12, 8, 20, 0, tzinfo=LOCAL_TZ)))
        self.assertTrue(is_evening_digest_window(datetime(2026, 12, 8, 20, 15, tzinfo=LOCAL_TZ)))
        self.assertTrue(is_evening_digest_window(datetime(2026, 12, 8, 20, 45, tzinfo=LOCAL_TZ)))
        self.assertTrue(is_evening_digest_window(datetime(2026, 12, 8, 20, 59, tzinfo=LOCAL_TZ)))
        self.assertFalse(is_evening_digest_window(datetime(2026, 12, 8, 19, 59, tzinfo=LOCAL_TZ)))
        self.assertFalse(is_evening_digest_window(datetime(2026, 12, 8, 21, 0, tzinfo=LOCAL_TZ)))

        # Kesäaika (EEST = UTC+3) klo 20:45 Suomen aikaa
        self.assertTrue(is_evening_digest_window(datetime(2026, 7, 8, 17, 45, tzinfo=ZoneInfo("UTC"))))


class TestAlertHistoryAndBot(unittest.TestCase):
    def _strong_stock(self, ticker: str, name: str = "Strong Oyj") -> StockMetrics:
        return StockMetrics(
            ticker=ticker,
            name=name,
            price=100.0,
            change_pct=1.5,
            pe_current=11.0,
            pe_forward=12.0,
            pe_hist_avg=16.0,
            roe_pct=25.0,
            roic_pct=25.0,
            ev_to_gross_profit=6.0,
            net_debt_to_ebitda=0.4,
            fcf_positive=True,
            pct_below_52w_high=-15.0,
            above_sma200=True,
        )

    def test_history_persistence_and_same_day_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            day1 = datetime(2026, 12, 8, 4, 0, tzinfo=LOCAL_TZ)
            day2 = datetime(2026, 12, 9, 4, 0, tzinfo=LOCAL_TZ)

            history = load_alert_history(hist_path)
            self.assertEqual(history, {})
            self.assertTrue(can_send_buy_alert_today("MSFT", 95, history, day1))

            record_buy_alert_sent("MSFT", 95, history, day1)
            save_alert_history(history, hist_path)

            reloaded = load_alert_history(hist_path)
            self.assertFalse(can_send_buy_alert_today("msft", 98, reloaded, day1))
            self.assertTrue(can_send_buy_alert_today("MSFT", 95, reloaded, day2))

            # Iltakatsauksen deduplikointi
            self.assertTrue(can_send_evening_digest_today(reloaded, day1))
            record_evening_digest_sent(reloaded, day1)
            save_alert_history(reloaded, hist_path)
            reloaded2 = load_alert_history(hist_path)
            self.assertFalse(can_send_evening_digest_today(reloaded2, datetime(2026, 12, 8, 20, 45, tzinfo=LOCAL_TZ)))
            self.assertTrue(can_send_evening_digest_today(reloaded2, datetime(2026, 12, 9, 20, 0, tzinfo=LOCAL_TZ)))

    def test_load_corrupt_history_returns_empty_dict(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "broken.json"
            hist_path.write_text("{broken json", encoding="utf-8")
            self.assertEqual(load_alert_history(hist_path), {})

    def test_send_ntfy_message_encodes_finnish_title_and_utf8_body(self):
        mock_resp = MagicMock()
        with patch.object(tracker.requests, "post", return_value=mock_resp) as mock_post:
            send_ntfy_message(
                topic_url="https://ntfy.sh/test-topic",
                title="OSTOHÄLYTYS: MSFT (92/100)",
                body="Sisältö äö",
                priority="urgent",
                tags=["rotating_light"],
                token="secret-tok",
            )
            mock_post.assert_called_once()
            mock_resp.raise_for_status.assert_called_once()
            kwargs = mock_post.call_args.kwargs
            self.assertEqual(kwargs["data"], "Sisältö äö".encode("utf-8"))
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-tok")
            self.assertEqual(kwargs["headers"]["Tags"], "rotating_light")
            decoded_parts = decode_header(kwargs["headers"]["Title"])
            decoded_title = "".join(
                part.decode(enc or "ascii") if isinstance(part, bytes) else part
                for part, enc in decoded_parts
            )
            self.assertEqual(decoded_title, "OSTOHÄLYTYS: MSFT (92/100)")

    def test_run_automatic_bot_4am_alert_dedup_and_includes_intel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            stocks = [
                self._strong_stock("INTC", "Intel"),
                self._strong_stock("MSFT", "Microsoft"),
            ]
            four_am = datetime(2026, 12, 8, 4, 0, tzinfo=LOCAL_TZ)

            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=stocks,
                    now_local=four_am,
                    history_path=hist_path,
                )
                self.assertEqual(mock_send.call_count, 2)
                titles = [c.kwargs["title"] for c in mock_send.call_args_list]
                self.assertTrue(any("INTC" in t for t in titles))
                self.assertTrue(any("MSFT" in t for t in titles))
                first_body = mock_send.call_args_list[0].kwargs["body"]
                self.assertIn("ohut likviditeetti", first_body.lower())
                self.assertIn("data 100 %", first_body)

                # Toinen ajo samana päivänä ei saa lähettää samoja hälytyksiä uudelleen
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=stocks,
                    now_local=datetime(2026, 12, 8, 12, 0, tzinfo=LOCAL_TZ),
                    history_path=hist_path,
                )
                self.assertEqual(mock_send.call_count, 2)

            saved = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertIn("MSFT", saved)
            self.assertIn("INTC", saved)

    def test_run_automatic_bot_2045_delayed_digest_and_same_day_dedup_and_force_bypass(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            watch_stock = StockMetrics(
                ticker="NVDA",
                name="NVIDIA",
                price=130.0,
                change_pct=-2.5,
                pe_forward=18.0,
                roe_pct=40.0,
                fcf_positive=True,
                above_sma200=False,
            )
            delayed_2045 = datetime(2026, 12, 8, 20, 45, tzinfo=LOCAL_TZ)
            later_2055 = datetime(2026, 12, 8, 20, 55, tzinfo=LOCAL_TZ)

            with patch.object(tracker, "send_ntfy_message") as mock_send:
                # 1) Viivästynyt ajo klo 20:45 lähettää iltakatsauksen ja tallentaa historian
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[watch_stock],
                    now_local=delayed_2045,
                    history_path=hist_path,
                )
                self.assertEqual(mock_send.call_count, 1)
                kwargs = mock_send.call_args.kwargs
                self.assertEqual(kwargs["title"], "Iltapörssikatsaus (20:00)")
                self.assertIn("NVDA:", kwargs["body"])
                self.assertIn("Pääsessio", kwargs["body"])

                # 2) Uusi ajo klo 20:55 samana päivänä estyy deduplikoinnilla
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[watch_stock],
                    now_local=later_2055,
                    history_path=hist_path,
                )
                self.assertEqual(mock_send.call_count, 1)

                # 3) force_evening_digest=True ohittaa saman päivän eston
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[watch_stock],
                    force_evening_digest=True,
                    now_local=later_2055,
                    history_path=hist_path,
                )
                self.assertEqual(mock_send.call_count, 2)

            saved = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertIn(EVENING_DIGEST_HISTORY_KEY, saved)
            self.assertEqual(saved[EVENING_DIGEST_HISTORY_KEY]["date"], "2026-12-08")

    def test_run_automatic_bot_skips_buy_alerts_in_maintenance_window(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            maint_time = datetime(2026, 12, 8, 3, 30, tzinfo=LOCAL_TZ)  # 20:30 ET

            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[self._strong_stock("MSFT", "Microsoft")],
                    now_local=maint_time,
                    history_path=hist_path,
                )
                mock_send.assert_not_called()

    def test_fetch_watchlist_metrics_skips_none_price_and_creates_metrics(self):
        def fake_fetch(sym):
            if sym == "BROKEN":
                return {"symbol": sym, "name": sym, "price": None, "change_pct": None}
            return {
                "symbol": sym,
                "name": "Test Corp",
                "price": 120.5,
                "change_pct": 1.8,
                "trailing_pe": 15.0,
                "forward_pe": 13.0,
                "roe_pct": 22.0,
                "roic_pct": 19.5,
                "ev_to_gross_profit": 7.2,
                "net_debt_to_ebitda": 0.5,
                "fcf_positive": True,
                "pct_below_52w_high": -12.0,
                "above_sma200": True,
            }

        wl = [
            {"symbol": "BROKEN", "name": "Broken", "exchange": "NASDAQ"},
            {"symbol": "MSFT", "name": "Microsoft", "exchange": "NASDAQ"},
        ]
        with patch.object(tracker, "fetch_stock_data", side_effect=fake_fetch):
            metrics = fetch_watchlist_metrics(watchlist=wl, extra_tickers=["intc"])
        self.assertEqual([m.ticker for m in metrics], ["MSFT", "INTC"])
        self.assertEqual(metrics[0].roic_pct, 19.5)
        self.assertEqual(metrics[0].ev_to_gross_profit, 7.2)
        self.assertEqual(metrics[1].price, 120.5)
        self.assertTrue(metrics[1].fcf_positive)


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
            "roic_pct": 18.0,
            "ev_to_gross_profit": 3.7,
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
            score=93,
            data_coverage_pct=88.0,
            reasons=["Kohtuullinen tuleva P/E 18.9", "Vahva ROIC 28.0 %"],
            red_flags=[],
            missing_fields=["Hist. P/E"],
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
        self.assertIn("data 88%", body)
        self.assertIn("✨ Uudet mahdollisuudet:", body)
        self.assertIn("Microsoft: 458.57 $ (+0.8%) [🟢 OSTA 93/100, data 88%]", body)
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
            "roic_pct": 70.0,
            "ev_to_gross_profit": 12.4,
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
        # Pisteet = (12 + 6 + 18 + 15 + 13) / 88 = 64/88 = 73
        self.assertIn("NVIDIA: 130.87 $ (-3.1%) — 🟡 ODOTA (73/100, data 88%)", body)
        self.assertIn("🗞️ Päivän uutispoiminnot:", body)
        self.assertIn("AI demand remains strong", body)

    def test_send_morning_notification_invokes_send_ntfy_message(self):
        item = {"symbol": "TEST", "name": "Test", "currency": "EUR", "price": 10.0, "change_pct": 0.5}
        static = {"symbol": "TEST", "name": "Test"}
        with patch.object(tracker, "screen_opportunities", return_value=[]), patch.object(
            tracker, "send_ntfy_message"
        ) as mock_send:
            tracker.send_morning_notification([(item, static)], topic="test-topic")
            mock_send.assert_called_once()
            kwargs = mock_send.call_args.kwargs
            self.assertEqual(kwargs["topic_url"], "https://ntfy.sh/test-topic")
            self.assertIn("data 0%", kwargs["body"])


class TestStockToMetrics(unittest.TestCase):
    def test_handles_missing_price_and_change(self):
        m = stock_to_metrics({"symbol": "MISSING", "price": None, "change_pct": None})
        self.assertEqual(m.price, 0.0)
        self.assertEqual(m.change_pct, 0.0)
        self.assertIsNone(m.above_sma200)
        self.assertIsNone(m.roic_pct)
        self.assertIsNone(m.ev_to_gross_profit)

    def test_resolve_live_price_uses_extended_hours_when_pre_or_post(self):
        pre_info = {
            "marketState": "PRE",
            "currentPrice": 100.0,
            "regularMarketPreviousClose": 98.0,
            "preMarketPrice": 105.0,
            "preMarketChangePercent": 5.0,
        }
        price, ref, chg, chg_pct = tracker._resolve_live_price_and_change(pre_info, None)
        self.assertEqual(price, 105.0)
        self.assertEqual(ref, 100.0)
        self.assertAlmostEqual(chg, 5.0)
        self.assertAlmostEqual(chg_pct, 5.0)

        post_info = {
            "marketState": "POST",
            "currentPrice": 200.0,
            "regularMarketPreviousClose": 195.0,
            "postMarketPrice": 190.0,
        }
        price_p, ref_p, chg_p, chg_pct_p = tracker._resolve_live_price_and_change(post_info, None)
        self.assertEqual(price_p, 190.0)
        self.assertEqual(ref_p, 200.0)
        self.assertAlmostEqual(chg_p, -10.0)
        self.assertAlmostEqual(chg_pct_p, -5.0)

        reg_info = {
            "marketState": "REGULAR",
            "currentPrice": 50.0,
            "regularMarketPreviousClose": 40.0,
            "preMarketPrice": 999.0,
        }
        price_r, ref_r, chg_r, chg_pct_r = tracker._resolve_live_price_and_change(reg_info, None)
        self.assertEqual(price_r, 50.0)
        self.assertEqual(ref_r, 40.0)
        self.assertAlmostEqual(chg_r, 10.0)
        self.assertAlmostEqual(chg_pct_r, 25.0)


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
            "roic_pct": None,
            "ev_to_gross_profit": None,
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
            "roic_pct": 26.0,
            "ev_to_gross_profit": 7.5,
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
            self.assertIn("93/100", content)
            self.assertIn("88%", content)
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
                    "ev_to_gross_profit": 6.0,
                    "roic_pct": 25.0,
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
                    "ev_to_gross_profit": 6.0,
                    "roic_pct": 25.0,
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
        self.assertEqual(hits[0][2].data_coverage_pct, 88.0)


class TestUniverse(unittest.TestCase):
    def test_index_counts_and_key_tickers(self):
        self.assertEqual(len(universe.OMXH25_STOCKS), 25)
        self.assertGreaterEqual(len(universe.NASDAQ100_STOCKS), 100)
        self.assertGreaterEqual(len(universe.SP500_STOCKS), 500)
        self.assertGreaterEqual(len(universe.NIKKEI225_STOCKS), 200)
        self.assertGreaterEqual(len(universe.HSI_STOCKS), 75)
        self.assertGreaterEqual(len(universe.TW50_STOCKS), 45)
        self.assertGreaterEqual(len(universe.KOSPI_STOCKS), 30)
        self.assertGreaterEqual(len(universe.STI_STOCKS), 25)

        omxh_syms = {s for s, _ in universe.OMXH25_STOCKS}
        self.assertIn("LUMO.HE", omxh_syms)
        self.assertNotIn("KOJAMO.HE", omxh_syms)
        self.assertIn("NESTE.HE", omxh_syms)

        idx_stocks = universe.get_index_stocks()
        idx_syms = [s["symbol"] for s in idx_stocks]
        self.assertGreaterEqual(len(idx_syms), 900)
        self.assertEqual(len(idx_syms), len(set(idx_syms)))
        for expected in ("INTC", "BRK-B", "NESTE.HE", "7203.T", "0700.HK", "2330.TW", "005930.KS", "D05.SI"):
            self.assertIn(expected, idx_syms)

    def test_normalize_yahoo_symbol(self):
        self.assertEqual(universe.normalize_yahoo_symbol("brk.b"), "BRK-B")
        self.assertEqual(universe.normalize_yahoo_symbol("BF.B"), "BF-B")
        self.assertEqual(universe.normalize_yahoo_symbol("neste.he"), "NESTE.HE")
        self.assertEqual(universe.normalize_yahoo_symbol("nda.fi", suffix=".HE"), "NDA-FI.HE")
        self.assertEqual(universe.normalize_yahoo_symbol("7203.t"), "7203.T")
        self.assertEqual(universe.normalize_yahoo_symbol("0700.hk"), "0700.HK")
        self.assertEqual(universe.normalize_yahoo_symbol("005930.ks"), "005930.KS")
        self.assertEqual(universe.normalize_yahoo_symbol("2330.tw"), "2330.TW")
        self.assertEqual(universe.normalize_yahoo_symbol("d05.si"), "D05.SI")
        self.assertEqual(universe.normalize_yahoo_symbol("   "), "")

    def test_get_full_universe_prioritizes_defaults_and_deduplicates(self):
        defaults = [{"symbol": "NESTE.HE", "name": "Oma Neste", "exchange": "Helsinki"}]
        extras = [{"symbol": "TSM", "name": "TSMC", "exchange": "NYSE"}]
        full = universe.get_full_universe(defaults, extras)
        syms = [s["symbol"] for s in full]
        self.assertEqual(syms[0], "NESTE.HE")
        self.assertEqual(full[0]["name"], "Oma Neste")
        self.assertEqual(syms[1], "TSM")
        self.assertEqual(len(syms), len(set(syms)))
        self.assertGreaterEqual(len(syms), 900)


class TestFundamentalsCacheAndBulkScan(unittest.TestCase):
    def test_cache_persistence_corrupt_and_freshness(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "fundamentals_cache.json"
            self.assertEqual(load_fundamentals_cache(cache_path), {})

            now_utc = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
            fresh_entry = {"updated_at": (now_utc - timedelta(hours=2)).isoformat(), "ttl_hours": 24.0}
            expired_entry = {"updated_at": (now_utc - timedelta(hours=25)).isoformat(), "ttl_hours": 24.0}
            self.assertTrue(is_cache_entry_fresh(fresh_entry, now_utc))
            self.assertFalse(is_cache_entry_fresh(expired_entry, now_utc))
            self.assertFalse(is_cache_entry_fresh({"updated_at": "invalid"}, now_utc))
            self.assertFalse(is_cache_entry_fresh(None, now_utc))

            save_fundamentals_cache({"MSFT": fresh_entry}, cache_path)
            self.assertEqual(load_fundamentals_cache(cache_path)["MSFT"]["ttl_hours"], 24.0)

            cache_path.write_text("{corrupt", encoding="utf-8")
            self.assertEqual(load_fundamentals_cache(cache_path), {})

    def test_build_metrics_recalculates_live_ratios_and_guards_currency(self):
        stock = {"symbol": "TEST", "name": "Test Corp", "exchange": "NASDAQ"}
        price_info = {"price": 90.0, "change_pct": -2.5}
        fund_same = {
            "currency": "USD",
            "financial_currency": "USD",
            "fifty_two_high": 100.0,
            "sma200": 80.0,
            "trailing_eps": 6.0,
            "forward_eps": 7.5,
            "shares_outstanding": 10.0,
            "total_debt": 200.0,
            "total_cash": 100.0,
            "gross_profit": 200.0,
            "roic_pct": 22.0,
            "roe_pct": 25.0,
            "net_debt_to_ebitda": 0.5,
            "fcf_positive": True,
        }
        m = build_metrics_from_cache_and_price(stock, price_info, fund_same)
        self.assertIsNotNone(m)
        self.assertEqual(m.pct_below_52w_high, -10.0)
        self.assertTrue(m.above_sma200)
        self.assertEqual(m.pe_current, 15.0)
        self.assertEqual(m.pe_forward, 12.0)
        # live_mcap = 90 * 10 = 900; EV = 900 + 200 - 100 = 1000; EV/GP = 1000 / 200 = 5.0
        self.assertEqual(m.ev_to_gross_profit, 5.0)

        fund_mismatch = dict(fund_same, financial_currency="TWD", ev_to_gross_profit=9.9)
        m_adr = build_metrics_from_cache_and_price(stock, price_info, fund_mismatch)
        self.assertIsNone(m_adr.ev_to_gross_profit)
        self.assertEqual(m_adr.roic_pct, 22.0)

    def test_fetch_universe_metrics_respects_max_refresh_and_priority(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "fundamentals_cache.json"
            wl = [
                {"symbol": "AAA", "name": "AAA", "exchange": "NASDAQ"},
                {"symbol": "BBB", "name": "BBB", "exchange": "NASDAQ"},
                {"symbol": "PRIO", "name": "PRIO", "exchange": "NASDAQ"},
            ]
            fake_prices = {
                "AAA": {"price": 10.0, "change_pct": 1.0},
                "BBB": {"price": 20.0, "change_pct": -1.0},
                "PRIO": {"price": 30.0, "change_pct": 0.5},
            }
            refreshed_calls = []

            def fake_snapshot(sym, fetch_statements=True, is_priority=False):
                refreshed_calls.append((sym, is_priority))
                return {
                    "name": sym,
                    "currency": "USD",
                    "financial_currency": "USD",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "ttl_hours": 24.0,
                    "roic_pct": 20.0,
                }

            with patch.object(tracker, "fetch_bulk_prices", return_value=fake_prices), patch.object(
                tracker, "_extract_fundamental_snapshot", side_effect=fake_snapshot
            ):
                metrics = fetch_universe_metrics(
                    watchlist=wl,
                    cache_path=cache_path,
                    max_refresh=2,
                    priority_symbols={"PRIO"},
                    max_workers=1,
                )

            self.assertEqual(len(metrics), 3)
            self.assertEqual(len(refreshed_calls), 2)
            self.assertEqual(refreshed_calls[0], ("PRIO", True))
            self.assertEqual(refreshed_calls[1], ("AAA", False))
            saved = load_fundamentals_cache(cache_path)
            self.assertIn("PRIO", saved)
            self.assertIn("AAA", saved)
            self.assertNotIn("BBB", saved)

    def test_extract_series_from_download_multiindex_and_single_level(self):
        idx = pd.date_range("2026-12-15", periods=2, freq="D")
        single_df = pd.DataFrame({"Close": [10.0, 11.0]}, index=idx)
        s_single = _extract_series_from_download(single_df, "MSFT", "Close")
        self.assertEqual(list(s_single), [10.0, 11.0])

        cols = pd.MultiIndex.from_product([["MSFT", "AAPL"], ["Close"]])
        multi_df = pd.DataFrame([[100.0, 200.0], [101.0, 202.0]], index=idx, columns=cols)
        s_multi = _extract_series_from_download(multi_df, "AAPL", "Close")
        self.assertEqual(list(s_multi), [200.0, 202.0])
        self.assertIsNone(_extract_series_from_download(multi_df, "UNKNOWN", "Close"))

    def test_parse_universe_arg(self):
        self.assertEqual(parse_universe_arg("all"), (True, tracker.DEFAULT_INDICES))
        self.assertEqual(parse_universe_arg("default"), (False, ()))
        self.assertEqual(parse_universe_arg("omxh25, nasdaq100"), (True, ("omxh25", "nasdaq100")))
        self.assertEqual(parse_universe_arg("asia"), (True, universe.ASIA_INDICES))
        self.assertEqual(
            parse_universe_arg("omxh25,asia,nikkei225"),
            (True, ("omxh25",) + universe.ASIA_INDICES),
        )
        self.assertEqual(parse_universe_arg("invalid"), (False, ()))

    def test_get_stock_session_info_asian_markets(self):
        # Tiistai 03:30 EET (UTC 01:30) = US 20:30 ET (huoltotauko), Tokio 10:30 JST, Soul 10:30 KST,
        # Hongkong 09:30 HKT, Taipei 09:30 TST, Singapore 09:30 SGT
        dt_asia_open = datetime(2026, 12, 8, 3, 30, tzinfo=LOCAL_TZ)
        for sym, expected_label in (
            ("7203.T", "Tokio pääsessio"),
            ("005930.KS", "Soul pääsessio"),
            ("0700.HK", "Hongkong pääsessio"),
            ("2330.TW", "Taipei pääsessio"),
            ("D05.SI", "Singapore pääsessio"),
        ):
            lbl, is_open, thin = get_stock_session_info(sym, dt_asia_open)
            self.assertIn(expected_label, lbl)
            self.assertTrue(is_open)
            self.assertFalse(thin)

        # US-osake samaan aikaan huoltotauolla
        us_lbl, us_open, _ = get_stock_session_info("MSFT", dt_asia_open)
        self.assertIn("Huoltotauko", us_lbl)
        self.assertFalse(us_open)

        # Maanantai 02:30 EET (UTC 00:30) = Sunnuntai 19:30 ET, mutta Maanantai 09:30 JST (Tokio auki!)
        dt_mon_tokyo = datetime(2026, 12, 7, 2, 30, tzinfo=LOCAL_TZ)
        lbl_t, open_t, thin_t = get_stock_session_info("7203.T", dt_mon_tokyo)
        self.assertIn("Tokio pääsessio", lbl_t)
        self.assertTrue(open_t)
        self.assertFalse(thin_t)

        # Tiistai 19:00 EET = Aasia kiinni
        dt_asia_closed = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
        for sym in ("7203.T", "005930.KS", "0700.HK", "2330.TW", "D05.SI"):
            _, is_open, _ = get_stock_session_info(sym, dt_asia_closed)
            self.assertFalse(is_open)

        # Lauantai = Aasia viikonloppu
        dt_sat = datetime(2026, 12, 5, 6, 0, tzinfo=LOCAL_TZ)
        lbl_sat, open_sat, _ = get_stock_session_info("7203.T", dt_sat)
        self.assertIn("viikonloppu", lbl_sat)
        self.assertFalse(open_sat)

    def test_run_automatic_bot_fires_asian_stock_during_us_maintenance(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            toyota = StockMetrics(
                ticker="7203.T",
                name="Toyota",
                price=2800.0,
                change_pct=1.2,
                pe_current=9.0,
                pe_forward=10.0,
                pe_hist_avg=13.0,
                roic_pct=22.0,
                ev_to_gross_profit=5.0,
                net_debt_to_ebitda=0.5,
                fcf_positive=True,
                pct_below_52w_high=-12.0,
                above_sma200=True,
            )
            msft = StockMetrics(
                ticker="MSFT",
                name="Microsoft",
                price=450.0,
                change_pct=0.5,
                pe_current=11.0,
                pe_forward=12.0,
                pe_hist_avg=16.0,
                roic_pct=25.0,
                ev_to_gross_profit=6.0,
                net_debt_to_ebitda=0.4,
                fcf_positive=True,
                pct_below_52w_high=-15.0,
                above_sma200=True,
            )
            # 03:30 EET = US huoltotauko, Tokio auki
            dt_maint = datetime(2026, 12, 8, 3, 30, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[toyota, msft],
                    now_local=dt_maint,
                    history_path=hist_path,
                )
                mock_send.assert_called_once()
                kwargs = mock_send.call_args.kwargs
                self.assertIn("7203.T", kwargs["title"])
                self.assertIn("Tokio pääsessio", kwargs["body"])
                self.assertNotIn("Ohut likviditeetti", kwargs["body"])

            # 19:00 EET = Tokio kiinni -> ei hälytystä 7203.T:lle
            hist_path2 = Path(tmpdir) / "alert_history2.json"
            dt_evening = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[toyota],
                    now_local=dt_evening,
                    history_path=hist_path2,
                )
                mock_send.assert_not_called()

    def test_fetch_bulk_prices_extended_only_fetches_us_symbols(self):
        idx = pd.date_range("2026-12-15", periods=2, freq="D")
        cols = pd.MultiIndex.from_product([["MSFT", "7203.T", "0700.HK"], ["Close"]])
        daily_df = pd.DataFrame(
            [[400.0, 2700.0, 500.0], [404.0, 2754.0, 510.0]], index=idx, columns=cols
        )
        ext_df = pd.DataFrame({"Close": [408.0, 410.0]}, index=idx)

        calls = []

        def fake_download(symbols, **kwargs):
            calls.append((list(symbols), kwargs.get("prepost", False)))
            return ext_df if kwargs.get("prepost") else daily_df

        with patch("yfinance.download", side_effect=fake_download):
            prices = tracker.fetch_bulk_prices(
                ["MSFT", "7203.T", "0700.HK"],
                include_extended=True,
                chunk_size=50,
                sleep_seconds=0.0,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], (["MSFT", "7203.T", "0700.HK"], False))
        self.assertEqual(calls[1], (["MSFT"], True))
        self.assertEqual(prices["MSFT"]["price"], 410.0)
        self.assertEqual(prices["7203.T"]["price"], 2754.0)
        self.assertEqual(prices["0700.HK"]["price"], 510.0)

        # Pelkät ei-US-osakkeet -> prepost=True-kutsua ei tehdä lainkaan
        calls.clear()
        with patch("yfinance.download", side_effect=fake_download):
            tracker.fetch_bulk_prices(["7203.T", "0700.HK"], include_extended=True, sleep_seconds=0.0)
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0][1])


class TestBuyReports(unittest.TestCase):
    def _kalmar_like(self) -> StockMetrics:
        return StockMetrics(
            ticker="KALMAR.HE",
            name="Kalmar Oyj B",
            price=40.5,
            change_pct=1.4,
            pe_current=13.7,
            pe_forward=7.2,
            pe_hist_avg=None,
            roe_pct=23.5,
            roic_pct=24.1,
            ev_to_gross_profit=4.9,
            net_debt_to_ebitda=-0.13,
            fcf_positive=True,
            pct_below_52w_high=-20.8,
            above_sma200=True,
            currency="EUR",
            market_cap=2.6e9,
            target_price=46.0,
            recommendation="hold",
            dividend_yield=3.09,
            sector="Financial Services",
            fifty_two_high=51.15,
            fifty_two_low=33.82,
            sma200=39.83,
        )

    def test_generate_buy_report_markdown_contains_all_required_sections_and_dynamic_risks(self):
        m = self._kalmar_like()
        ev = evaluate_buy_opportunity(m)
        self.assertEqual(ev.signal, "OSTA")
        self.assertGreaterEqual(ev.score, 90)

        dt = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
        md = generate_buy_report_markdown(
            m,
            ev,
            session_label="Pääsessio (09:30–16:00 ET)",
            thin_liquidity=True,
            now_local=dt,
        )

        self.assertIn("# 🟢 Ostoraportti: Kalmar Oyj B (KALMAR.HE)", md)
        self.assertIn(f"**{ev.score}/100**", md)
        self.assertIn("**88%**", md)
        self.assertIn("ROIC (pääoman tuotto)", md)
        self.assertIn("24.1 %", md)
        self.assertIn("EV/GP", md)
        self.assertIn("4.9x", md)
        self.assertIn("7.2", md)
        self.assertIn("-0.13x", md)
        self.assertIn("Positiivinen", md)
        self.assertIn("Yli SMA200 (39.83)", md)
        self.assertIn("Hist. P/E", md)
        # Dynaamisesti tuotetut riskit
        self.assertIn("Ohut likviditeetti", md)
        self.assertIn("syklinen tulospiikki", md)
        self.assertIn("arvoansa (value trap)", md)
        self.assertIn("Rahoitus-/vakuutusalan tase", md)
        # Toimintamalli jatkoon
        self.assertIn("## Toimintamalli jatkoon", md)
        self.assertIn("1. **Tarkista uutiset", md)
        self.assertIn("5. **Seuraa sijoitusteesiä:**", md)

    def test_build_report_filename_and_url(self):
        dt = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
        fname = build_report_filename(" kalmar.he ", now_local=dt)
        self.assertEqual(fname, "2026-12-08-KALMAR.HE.md")
        self.assertEqual(
            build_report_url(fname),
            "https://github.com/pintahugo/market-tracker/blob/main/reports/2026-12-08-KALMAR.HE.md",
        )
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "acme/bot", "GITHUB_REF_NAME": "prod"}):
            self.assertEqual(
                build_report_url(fname),
                "https://github.com/acme/bot/blob/prod/reports/2026-12-08-KALMAR.HE.md",
            )

    def test_send_ntfy_message_sets_click_header(self):
        mock_resp = MagicMock()
        url = "https://github.com/pintahugo/market-tracker/blob/main/reports/2026-12-08-KALMAR.HE.md"
        with patch.object(tracker.requests, "post", return_value=mock_resp) as mock_post:
            send_ntfy_message(
                topic_url="https://ntfy.sh/test-topic",
                title="OSTOHÄLYTYS: KALMAR.HE (100/100)",
                body="Test",
                click_url=url,
            )
            self.assertEqual(mock_post.call_args.kwargs["headers"]["Click"], url)

            send_ntfy_message(
                topic_url="https://ntfy.sh/test-topic",
                title="Testi",
                body="Ilman linkkiä",
            )
            self.assertNotIn("Click", mock_post.call_args.kwargs["headers"])

    def test_run_automatic_bot_writes_publishes_before_sending_and_attaches_click_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            reports_dir = Path(tmpdir) / "reports"
            stock = self._kalmar_like()
            dt = datetime(2026, 12, 8, 14, 0, tzinfo=LOCAL_TZ)
            call_order = []

            def fake_publish(paths):
                call_order.append(("publish", [p.name for p in paths]))
                return True

            def fake_send(**kwargs):
                call_order.append(("send", kwargs))

            with patch.object(tracker, "send_ntfy_message", side_effect=fake_send):
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[stock],
                    now_local=dt,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=fake_publish,
                )

            expected_name = "2026-12-08-KALMAR.HE.md"
            expected_url = f"https://github.com/pintahugo/market-tracker/blob/main/reports/{expected_name}"
            self.assertTrue((reports_dir / expected_name).exists())
            self.assertEqual([c[0] for c in call_order], ["publish", "send"])
            self.assertEqual(call_order[0][1], [expected_name])
            sent_kwargs = call_order[1][1]
            self.assertEqual(sent_kwargs["click_url"], expected_url)
            self.assertTrue(sent_kwargs["body"].endswith(expected_url))

            saved = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["KALMAR.HE"]["report_url"], expected_url)

    def test_run_automatic_bot_omits_click_url_when_publish_fails(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            reports_dir = Path(tmpdir) / "reports"
            stock = self._kalmar_like()
            dt = datetime(2026, 12, 8, 14, 0, tzinfo=LOCAL_TZ)

            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[stock],
                    now_local=dt,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: False,
                )

            mock_send.assert_called_once()
            kwargs = mock_send.call_args.kwargs
            self.assertIsNone(kwargs["click_url"])
            self.assertIn("Paikallinen raportti: reports/2026-12-08-KALMAR.HE.md", kwargs["body"])
            self.assertNotIn("https://github.com/", kwargs["body"])

    def test_publish_reports_to_git_commits_and_pushes_to_temp_bare_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            bare = base / "remote.git"
            work = base / "work"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-B", "main"], cwd=str(work), check=True, capture_output=True)
            (work / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "add", "README.md"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(work), check=True, capture_output=True)

            report_file = work / "reports" / "2026-12-08-KALMAR.HE.md"
            report_file.parent.mkdir(parents=True, exist_ok=True)
            report_file.write_text("# Ostoraportti\n", encoding="utf-8")
            # Lisätään myös epäolennaista muutosta, jonka EI saa päätyä committiin
            (work / "README.md").write_text("dirty\n", encoding="utf-8")

            ok = publish_reports_to_git([report_file], repo_root=work, remote="origin", branch="main")
            self.assertTrue(ok)

            # Varmista että remote main sai vain raporttitiedoston
            files_in_head = subprocess.run(
                ["git", "show", "--name-only", "--pretty=", "HEAD"],
                cwd=str(bare),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip().splitlines()
            self.assertEqual(files_in_head, ["reports/2026-12-08-KALMAR.HE.md"])

            # Idempotentti toinen ajo ei tee uutta committia
            count_before = subprocess.run(
                ["git", "rev-list", "--count", "HEAD"],
                cwd=str(bare),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertTrue(publish_reports_to_git([report_file], repo_root=work, remote="origin", branch="main"))
            count_after = subprocess.run(
                ["git", "rev-list", "--count", "HEAD"],
                cwd=str(bare),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(count_before, count_after)


class TestMarketContextAndChecklist(unittest.TestCase):
    def test_resolve_sector_etf_maps_semis_to_soxx_and_all_sectors(self):
        self.assertEqual(resolve_sector_etf("NVDA", "Technology", "Semiconductors"), ("SOXX", "Puolijohteet (SOXX)"))
        self.assertEqual(resolve_sector_etf("2330.TW", "Technology"), ("SOXX", "Puolijohteet (SOXX)"))
        self.assertEqual(resolve_sector_etf("ACME", "Technology", "Semiconductor Equipment"), ("SOXX", "Puolijohteet (SOXX)"))

        expected_map = {
            "Technology": "XLK",
            "Healthcare": "XLV",
            "Financial Services": "XLF",
            "Consumer Cyclical": "XLY",
            "Industrials": "XLI",
            "Energy": "XLE",
            "Communication Services": "XLC",
            "Consumer Defensive": "XLP",
            "Utilities": "XLU",
            "Real Estate": "XLRE",
        }
        for sector, etf in expected_map.items():
            sym, lbl = resolve_sector_etf("TEST", sector)
            self.assertEqual(sym, etf)
            self.assertIn(etf, lbl)

        self.assertEqual(resolve_sector_etf("MYST", "Unknown Sector"), (None, "ei saatavilla"))

    def test_compute_index_trend_and_missing_data_renders_ei_saatavilla(self):
        closes = [100.0 + i * 0.5 for i in range(210)]
        trend = compute_index_trend_from_closes("SPY", closes)
        self.assertIsNotNone(trend.price)
        self.assertTrue(trend.above_sma50)
        self.assertTrue(trend.above_sma200)
        self.assertGreater(trend.return_1m_pct, 0.0)

        short_trend = compute_index_trend_from_closes("QQQ", [100.0, 102.0])
        self.assertIsNone(short_trend.sma50)
        self.assertIsNone(short_trend.sma200)
        self.assertIsNone(short_trend.return_1m_pct)

        md_none = "\n".join(format_market_environment_markdown(None))
        self.assertIn("## Markkinaympäristö", md_none)
        self.assertIn("ei saatavilla", md_none)

        ctx_partial = MarketContext(
            spy=trend,
            qqq=None,
            vix=None,
            sector_etf_symbol="XLK",
            sector_etf_label="Teknologia (XLK)",
            sector_etf=short_trend,
        )
        md_partial = "\n".join(format_market_environment_markdown(ctx_partial))
        self.assertIn("yli SMA50", md_partial)
        self.assertIn("Nasdaq 100 (QQQ) | ei saatavilla", md_partial)
        self.assertIn("VIX (volatiliteetti) | ei saatavilla", md_partial)
        self.assertIn("1 kk: ei saatavilla", md_partial)

    def test_market_context_provider_handles_download_errors_gracefully(self):
        def broken_dl(symbol, period):
            raise RuntimeError("network down")

        provider = MarketContextProvider(downloader=broken_dl)
        ctx = provider.get_context_for_stock("MSFT", sector="Technology")
        self.assertIsNone(ctx.spy)
        self.assertIsNone(ctx.qqq)
        self.assertIsNone(ctx.vix)
        self.assertIsNone(ctx.sector_etf)
        self.assertIsNone(provider.get_spy_price())

    def test_describe_earnings_proximity_within_5_days_and_beyond_and_missing(self):
        today = date(2026, 12, 19)
        soon, txt_soon = describe_earnings_proximity("2026-12-22", today)
        self.assertTrue(soon)
        self.assertIn("KYLLÄ", txt_soon)
        self.assertIn("3 pv päästä", txt_soon)

        later, txt_later = describe_earnings_proximity("2027-01-20", today)
        self.assertFalse(later)
        self.assertIn("20.01.2027", txt_later)

        miss, txt_miss = describe_earnings_proximity(None, today)
        self.assertIsNone(miss)
        self.assertIn("ei saatavilla", txt_miss)

    def test_buy_report_includes_market_environment_news_links_and_3_point_checklist(self):
        m = StockMetrics(
            ticker="NVDA",
            name="NVIDIA Corporation",
            price=135.0,
            change_pct=1.2,
            pe_current=18.0,
            pe_forward=13.0,
            pe_hist_avg=24.0,
            roic_pct=35.0,
            ev_to_gross_profit=6.5,
            net_debt_to_ebitda=-0.2,
            fcf_positive=True,
            pct_below_52w_high=-14.0,
            above_sma200=True,
            currency="USD",
            sector="Technology",
            industry="Semiconductors",
            next_earnings_date="2026-12-21",
        )
        ev = evaluate_buy_opportunity(m)
        spy = compute_index_trend_from_closes("SPY", [500.0 + i * 0.4 for i in range(210)])
        soxx = compute_index_trend_from_closes("SOXX", [200.0 + i * 0.3 for i in range(210)])
        ctx = MarketContext(
            spy=spy,
            qqq=None,
            vix=17.4,
            sector_etf_symbol="SOXX",
            sector_etf_label="Puolijohteet (SOXX)",
            sector_etf=soxx,
        )
        dt = datetime(2026, 12, 19, 13, 0, tzinfo=LOCAL_TZ)
        md = tracker.generate_buy_report_markdown(
            m,
            ev,
            session_label="Pääsessio",
            thin_liquidity=False,
            now_local=dt,
            market_context=ctx,
        )
        self.assertIn("## Markkinaympäristö", md)
        self.assertLess(md.index("## Markkinaympäristö"), md.index("## Yhteenveto"))
        self.assertIn("Puolijohteet (SOXX)", md)
        self.assertIn("17.4", md)
        self.assertIn("normaali", md)
        self.assertIn("Nasdaq 100 (QQQ) | ei saatavilla", md)

        y_url, g_url = build_news_links("NVDA", "NVIDIA Corporation")
        self.assertIn(y_url, md)
        self.assertIn(g_url, md)
        self.assertIn("Miksi kurssi on nykyisellä tasolla?", md)
        self.assertIn("Onko tulosjulkistus seuraavan 5 päivän sisällä?", md)
        self.assertIn("KYLLÄ", md)
        self.assertIn("vientirajoitukset, hallinto, oikeusjutut, johdon vaihdokset", md)


class TestPaperTradingAndExitWarnings(unittest.TestCase):
    def _strong_stock(self, ticker: str = "MSFT", price: float = 100.0) -> StockMetrics:
        return StockMetrics(
            ticker=ticker,
            name="Strong Corp",
            price=price,
            change_pct=1.0,
            pe_current=11.0,
            pe_forward=12.0,
            pe_hist_avg=16.0,
            roe_pct=25.0,
            roic_pct=25.0,
            ev_to_gross_profit=6.0,
            net_debt_to_ebitda=0.4,
            fcf_positive=True,
            pct_below_52w_high=-15.0,
            above_sma200=True,
            currency="USD",
            sector="Technology",
        )

    def test_record_and_update_paper_trades_returns_alpha_and_7_30_90d_milestones(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p_path = Path(tmpdir) / "data" / "paper_trades.json"
            store = load_paper_trades(p_path)
            day0 = datetime(2026, 9, 1, 18, 0, tzinfo=LOCAL_TZ)

            trade, created = record_paper_trade(
                store,
                ticker="MSFT",
                name="Microsoft",
                score=95,
                entry_price=100.0,
                spy_entry_price=500.0,
                report_filename="2026-09-01-MSFT.md",
                currency="USD",
                now_local=day0,
            )
            self.assertTrue(created)
            self.assertEqual(trade["status"], "active")
            # Duplikaatti samana päivänä ei lisäänny
            _, created_dup = record_paper_trade(
                store, "MSFT", "Microsoft", 96, 101.0, 501.0, now_local=day0
            )
            self.assertFalse(created_dup)
            self.assertEqual(len(store["trades"]), 1)

            # Lisätään päättynyt historiallinen kauppa
            closed_trade, _ = record_paper_trade(
                store, "AAPL", "Apple", 92, 200.0, 500.0, report_filename="2026-09-01-AAPL.md", now_local=day0
            )
            closed_trade["status"] = "closed"

            # 7 pv päivitys
            day7 = datetime(2026, 9, 8, 20, 0, tzinfo=LOCAL_TZ)
            updated = update_paper_trades(store, {"MSFT": 105.0, "AAPL": 190.0}, spy_price=510.0, now_local=day7)
            self.assertEqual(updated, 2)
            self.assertEqual(trade["return_pct"], 5.0)
            self.assertEqual(trade["spy_return_pct"], 2.0)
            self.assertEqual(trade["alpha_pct"], 3.0)
            self.assertEqual(trade["milestones"]["7d"]["return_pct"], 5.0)
            self.assertIsNone(trade["milestones"]["30d"])
            # Myös päättynyt kauppa päivittyy
            self.assertEqual(closed_trade["return_pct"], -5.0)

            # 30 pv päivitys (7d säilyy muuttumattomana)
            day30 = datetime(2026, 10, 2, 20, 0, tzinfo=LOCAL_TZ)
            update_paper_trades(store, {"MSFT": 112.0, "AAPL": 210.0}, spy_price=520.0, now_local=day30)
            self.assertEqual(trade["milestones"]["7d"]["return_pct"], 5.0)
            self.assertEqual(trade["milestones"]["30d"]["return_pct"], 12.0)
            self.assertEqual(trade["milestones"]["30d"]["alpha_pct"], 8.0)

            # 90 pv päivitys
            day90 = datetime(2026, 12, 1, 20, 0, tzinfo=LOCAL_TZ)
            update_paper_trades(store, {"MSFT": 120.0, "AAPL": 220.0}, spy_price=525.0, now_local=day90)
            self.assertEqual(trade["milestones"]["90d"]["return_pct"], 20.0)
            self.assertEqual(trade["milestones"]["90d"]["alpha_pct"], 15.0)

            save_paper_trades(store, p_path)
            reloaded = load_paper_trades(p_path)
            stats = compute_paper_trading_stats(reloaded["trades"])
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["active_count"], 1)
            self.assertEqual(stats["closed_count"], 1)
            self.assertEqual(stats["hit_rate_pct"], 100.0)
            self.assertEqual(stats["avg_return_pct"], 15.0)

            summary = generate_paper_trading_summary_markdown(reloaded, now_local=day90)
            self.assertIn("# 📈 Paper Trading -seuranta", summary)
            self.assertIn("Osumaprosentti", summary)
            self.assertIn("100.0 %", summary)
            self.assertIn("[MSFT](./2026-09-01-MSFT.md)", summary)
            self.assertIn("[AAPL](./2026-09-01-AAPL.md)", summary)

    def test_evaluate_exit_warning_triggers_on_score_below_65_red_flag_and_15pct_drop(self):
        active_trade = {"ticker": "TEST", "status": "active", "entry_price": 100.0}
        closed_trade = {"ticker": "TEST", "status": "closed", "entry_price": 100.0}

        # Terve aktiivinen osake -> ei varoitusta
        healthy = self._strong_stock("TEST", price=95.0)
        self.assertEqual(evaluate_exit_warning(active_trade, healthy, evaluate_buy_opportunity(healthy)), [])

        # Pisteet < 65 + vakavat punaiset liput + lasku >= 15 %
        bad = StockMetrics(
            ticker="TEST",
            name="Bad Corp",
            price=82.0,
            change_pct=-5.0,
            pe_current=30.0,
            pe_forward=28.0,
            pe_hist_avg=18.0,
            roic_pct=5.0,
            ev_to_gross_profit=22.0,
            net_debt_to_ebitda=4.2,
            fcf_positive=False,
            pct_below_52w_high=-50.0,
            above_sma200=False,
        )
        ev_bad = evaluate_buy_opportunity(bad)
        reasons = evaluate_exit_warning(active_trade, bad, ev_bad)
        self.assertTrue(any("alle 65/100" in r for r in reasons))
        self.assertTrue(any("Negatiivinen vapaa kassavirta" in r for r in reasons))
        self.assertTrue(any("Korkea velkaantuneisuus" in r for r in reasons))
        self.assertTrue(any("alle SMA200" in r for r in reasons))
        self.assertTrue(any("-18.0 %" in r for r in reasons))

        # Closed-kauppa ei koskaan laukaise varoitusta
        self.assertEqual(evaluate_exit_warning(closed_trade, bad, ev_bad), [])

    def test_run_automatic_bot_records_paper_trade_and_updates_on_evening_digest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            hist_path = base / "alert_history.json"
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"
            published_batches = []

            def fake_publish(paths):
                published_batches.append([p.name for p in paths])
                return True

            strong = self._strong_stock("MSFT", price=100.0)
            ctx_spy = compute_index_trend_from_closes("SPY", [500.0 + i * 0.1 for i in range(210)])
            fake_ctx = MarketContext(
                spy=ctx_spy,
                qqq=None,
                vix=16.0,
                sector_etf_symbol="XLK",
                sector_etf_label="Teknologia (XLK)",
                sector_etf=None,
            )

            day1_buy = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[strong],
                    now_local=day1_buy,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=fake_publish,
                    paper_trades_path=paper_path,
                    market_context_fn=lambda m: fake_ctx,
                    spy_price_fn=lambda: ctx_spy.price,
                )
                self.assertEqual(mock_send.call_count, 1)

            self.assertTrue(paper_path.exists())
            self.assertTrue((reports_dir / "paper-trading.md").exists())
            self.assertIn("paper_trades.json", published_batches[0])
            self.assertIn("paper-trading.md", published_batches[0])

            # 8 pv myöhemmin iltakatsaus päivittää hinnan, SPY-ylituoton ja 7d välietapin
            day8_evening = datetime(2026, 12, 16, 20, 10, tzinfo=LOCAL_TZ)
            later_stock = self._strong_stock("MSFT", price=110.0)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[later_stock],
                    now_local=day8_evening,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=fake_publish,
                    paper_trades_path=paper_path,
                    spy_price_fn=lambda: round(ctx_spy.price * 1.02, 2),
                )
                self.assertEqual(mock_send.call_count, 2)
                titles = [c.kwargs["title"] for c in mock_send.call_args_list]
                self.assertIn("OSTOHÄLYTYS: MSFT (100/100)", titles)
                digest_call = next(
                    c for c in mock_send.call_args_list if c.kwargs["title"] == "Iltapörssikatsaus (20:00)"
                )
                self.assertIn("paper-trading.md", digest_call.kwargs["click_url"])

            store = load_paper_trades(paper_path)
            t = store["trades"][0]
            self.assertEqual(t["return_pct"], 10.0)
            self.assertIsNotNone(t["milestones"]["7d"])

    def test_run_automatic_bot_exit_warning_dedup_and_report_update(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            hist_path = base / "alert_history.json"
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"

            # Alusta aktiivinen paper-kauppa ja raporttitiedosto
            reports_dir.mkdir(parents=True, exist_ok=True)
            report_file = reports_dir / "2026-12-01-MSFT.md"
            report_file.write_text("# 🟢 Ostoraportti: Microsoft (MSFT)\n", encoding="utf-8")
            store = load_paper_trades(paper_path)
            record_paper_trade(
                store,
                ticker="MSFT",
                name="Microsoft",
                score=95,
                entry_price=100.0,
                spy_entry_price=500.0,
                report_filename="2026-12-01-MSFT.md",
                currency="USD",
                now_local=datetime(2026, 12, 1, 18, 0, tzinfo=LOCAL_TZ),
            )
            save_paper_trades(store, paper_path)

            falling = StockMetrics(
                ticker="MSFT",
                name="Microsoft",
                price=80.0,
                change_pct=-4.0,
                pe_current=28.0,
                pe_forward=25.0,
                pe_hist_avg=18.0,
                roic_pct=8.0,
                ev_to_gross_profit=21.0,
                net_debt_to_ebitda=3.8,
                fcf_positive=False,
                pct_below_52w_high=-48.0,
                above_sma200=False,
                currency="USD",
            )
            day1 = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)
            day2 = datetime(2026, 12, 9, 19, 0, tzinfo=LOCAL_TZ)

            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[falling],
                    now_local=day1,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                )
                self.assertEqual(mock_send.call_count, 1)
                kw = mock_send.call_args.kwargs
                self.assertEqual(kw["title"], "VAROITUS / LUOPUMISTARKISTUS: MSFT")
                self.assertIn("2026-12-01-MSFT.md", kw["click_url"])
                self.assertIn("-20.0 %", kw["body"])
                self.assertIn("Negatiivinen vapaa kassavirta", kw["body"])

                # Raporttisivu päivittyi
                updated_md = report_file.read_text(encoding="utf-8")
                self.assertIn("## ⚠️ Varoitus / Luopumistarkistus", updated_md)
                self.assertIn("Negatiivinen vapaa kassavirta", updated_md)

                # Deduplikointiavain tallentui
                hist = load_alert_history(hist_path)
                self.assertIn(exit_warning_history_key("MSFT"), hist)

                # Toinen ajo samana päivänä -> ei uutta varoitusta
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[falling],
                    now_local=datetime(2026, 12, 8, 19, 30, tzinfo=LOCAL_TZ),
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                )
                self.assertEqual(mock_send.call_count, 1)

                # Seuraavana päivänä uusi varoitus sallitaan
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[falling],
                    now_local=day2,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                )
                self.assertEqual(mock_send.call_count, 2)

    def test_all_automatic_ntfy_messages_stay_within_4_lines(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            hist_path = base / "alert_history.json"
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"

            # Alustetaan aktiivinen heikentynyt paper-kauppa (useita exit-syitä samaan aikaan)
            store = load_paper_trades(paper_path)
            record_paper_trade(
                store,
                ticker="DROP",
                name="Drop Corp",
                score=94,
                entry_price=100.0,
                spy_entry_price=500.0,
                report_filename="2026-12-01-DROP.md",
                currency="USD",
                now_local=datetime(2026, 12, 1, 18, 0, tzinfo=LOCAL_TZ),
            )
            save_paper_trades(store, paper_path)

            buy_stock = StockMetrics(
                ticker="BUY90",
                name="Buy Corp",
                price=100.0,
                change_pct=1.0,
                pe_current=11.0,
                pe_forward=12.0,
                pe_hist_avg=None,  # puuttuva kenttä ei saa lisätä ylimääräistä riviä ntfy-viestiin
                roic_pct=25.0,
                ev_to_gross_profit=6.0,
                net_debt_to_ebitda=0.4,
                fcf_positive=True,
                pct_below_52w_high=-15.0,
                above_sma200=True,
                currency="USD",
            )
            drop_stock = StockMetrics(
                ticker="DROP",
                name="Drop Corp",
                price=75.0,
                change_pct=-5.0,
                pe_current=30.0,
                pe_forward=28.0,
                pe_hist_avg=18.0,
                roic_pct=4.0,
                ev_to_gross_profit=22.0,
                net_debt_to_ebitda=4.5,
                fcf_positive=False,
                pct_below_52w_high=-50.0,
                above_sma200=False,
                currency="USD",
            )
            extra_stocks = [
                StockMetrics(ticker=f"EXT{i}", name=f"Extra {i}", price=50.0 + i, change_pct=0.5, pe_forward=18.0, roe_pct=15.0, fcf_positive=True)
                for i in range(4)
            ]

            # 04:00 EET (ohut likviditeetti) -> 90+ ostohälytys + exit-varoitus + pakotettu iltakatsaus
            dt_4am = datetime(2026, 12, 8, 4, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[buy_stock, drop_stock] + extra_stocks,
                    force_evening_digest=True,
                    now_local=dt_4am,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                )

            self.assertEqual(mock_send.call_count, 3)
            for call in mock_send.call_args_list:
                body = call.kwargs["body"]
                lines = body.splitlines()
                self.assertLessEqual(len(lines), 4, f"Too many lines in {call.kwargs['title']}:\n{body}")
                self.assertTrue(call.kwargs["click_url"].startswith("https://github.com/"))
                for forbidden in ("## Markkinaympäristö", "tarkistuslista", "Google News", "Osumaprosentti", "Puuttuu:"):
                    self.assertNotIn(forbidden, body)


class TestNordnetAndAlertQuality(unittest.TestCase):
    def _strong_nordnet(
        self,
        ticker: str,
        price: float = 100.0,
        pe_forward: float = 12.0,
        roic_pct: float = 25.0,
        recommendation: str = "buy",
    ) -> StockMetrics:
        return StockMetrics(
            ticker=ticker,
            name=f"{ticker} Corp",
            price=price,
            change_pct=0.8,
            pe_current=11.0,
            pe_forward=pe_forward,
            pe_hist_avg=16.0,
            roe_pct=25.0,
            roic_pct=roic_pct,
            ev_to_gross_profit=6.0,
            net_debt_to_ebitda=0.4,
            fcf_positive=True,
            pct_below_52w_high=-15.0,
            above_sma200=True,
            sma200=90.0,
            currency="EUR" if ticker.endswith(".HE") else "USD",
            recommendation=recommendation,
        )

    def test_is_nordnet_tradable_and_canonical_company_key(self):
        for ok in ("MSFT", "BRK-B", "TSM", "ASML", "PDD", "KCR.HE", "TELIA.ST", "NOVO-B.CO", "EQNR.OL", "SAP.DE", "BP.L", "MC.PA", "SHOP.TO"):
            self.assertTrue(universe.is_nordnet_tradable(ok), f"Expected tradable: {ok}")
        for blocked in ("7269.T", "0291.HK", "005930.KS", "2330.TW", "D05.SI", "600519.SS", "RELIANCE.NS", "BHP.AX", ""):
            self.assertFalse(universe.is_nordnet_tradable(blocked), f"Expected blocked: {blocked}")

        self.assertEqual(universe.canonical_company_key("FOX"), universe.canonical_company_key("FOXA"))
        self.assertEqual(universe.canonical_company_key("GOOG"), universe.canonical_company_key("GOOGL"))
        self.assertEqual(universe.canonical_company_key("NWS"), universe.canonical_company_key("NWSA"))
        self.assertEqual(tracker.parse_universe_arg("nordnet"), (True, universe.NORDNET_INDICES))

    def test_format_dividend_does_not_inflate_small_percent(self):
        self.assertEqual(tracker.format_dividend(0.07), "0.07 %")
        self.assertEqual(tracker.format_dividend(0.10), "0.10 %")
        self.assertEqual(tracker.format_dividend(3.09), "3.09 %")
        self.assertEqual(tracker.format_dividend(0.0), "0.00 %")
        self.assertEqual(tracker.format_dividend(None), "N/A")

    def test_european_sessions_holidays_and_nordnet_us_hours(self):
        # Helsinki auki arkipäivänä 12:00 EET, kiinni yöllä 01:04 EET
        lbl, is_open, thin = get_stock_session_info("KCR.HE", datetime(2026, 12, 8, 12, 0, tzinfo=LOCAL_TZ))
        self.assertIn("Helsinki pääsessio", lbl)
        self.assertTrue(is_open)
        self.assertFalse(thin)

        lbl_n, open_n, _ = get_stock_session_info("KCR.HE", datetime(2026, 12, 8, 1, 4, tzinfo=LOCAL_TZ))
        self.assertIn("kiinni", lbl_n)
        self.assertFalse(open_n)

        # Joulupäivä & uudenvuodenpäivä kiinni
        for dt in (
            datetime(2026, 12, 25, 12, 0, tzinfo=LOCAL_TZ),
            datetime(2027, 1, 1, 12, 0, tzinfo=LOCAL_TZ),
        ):
            lbl_h, open_h, _ = get_stock_session_info("KCR.HE", dt)
            self.assertIn("pyhäpäivä", lbl_h)
            self.assertFalse(open_h)

        # Tukholma auki 11:00 EET (= 10:00 CET)
        lbl_st, open_st, _ = get_stock_session_info("TELIA.ST", datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL_TZ))
        self.assertIn("Tukholma pääsessio", lbl_st)
        self.assertTrue(open_st)

        # Nordnet USA: pre-market (12:00 EET = 05:00 ET) ja pääsessio (18:00 EET = 11:00 ET) OK;
        # after-hours (01:00 EET), yökauppa (04:00 EET) ja pyhäpäivät kiinni
        lbl_pre, open_pre, thin_pre = get_stock_session_info(
            "MSFT", datetime(2026, 12, 8, 12, 0, tzinfo=LOCAL_TZ), nordnet_hours_only=True
        )
        self.assertIn("pre-market", lbl_pre)
        self.assertTrue(open_pre)
        self.assertTrue(thin_pre)

        lbl_reg, open_reg, thin_reg = get_stock_session_info(
            "MSFT", datetime(2026, 12, 8, 18, 0, tzinfo=LOCAL_TZ), nordnet_hours_only=True
        )
        self.assertIn("USA pääsessio", lbl_reg)
        self.assertTrue(open_reg)
        self.assertFalse(thin_reg)

        for closed_dt in (
            datetime(2026, 12, 8, 1, 0, tzinfo=LOCAL_TZ),   # after-hours
            datetime(2026, 12, 8, 4, 0, tzinfo=LOCAL_TZ),   # overnight
            datetime(2026, 12, 25, 18, 0, tzinfo=LOCAL_TZ), # Christmas
            datetime(2027, 1, 1, 18, 0, tzinfo=LOCAL_TZ),   # New Year's Day
        ):
            _, op, _ = get_stock_session_info("MSFT", closed_dt, nordnet_hours_only=True)
            self.assertFalse(op, f"Expected closed at {closed_dt}")

    def test_nordnet_only_blocks_asia_and_enforces_cooldown_daily_cap_and_ranking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            hist_path = base / "alert_history.json"
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"

            stocks = [
                self._strong_nordnet("7269.T", roic_pct=40.0, recommendation="strong_buy"),
                self._strong_nordnet("0291.HK", roic_pct=40.0, recommendation="strong_buy"),
                self._strong_nordnet("086280.KS", roic_pct=40.0, recommendation="strong_buy"),
                self._strong_nordnet("BADSELL", roic_pct=40.0, recommendation="sell"),
                self._strong_nordnet("HOLDLOW", roic_pct=18.0, recommendation="hold"),
                self._strong_nordnet("FOX", roic_pct=22.0, recommendation="strong_buy"),
                self._strong_nordnet("FOXA", roic_pct=21.0, recommendation="strong_buy"),
                self._strong_nordnet("BEST1", roic_pct=38.0, recommendation="strong_buy"),
                self._strong_nordnet("BEST2", roic_pct=30.0, recommendation="buy"),
            ]
            # 18:00 EET = USA pääsessio
            day1 = datetime(2026, 12, 8, 18, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=stocks,
                    now_local=day1,
                    history_path=hist_path,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    buy_cooldown_days=30,
                    max_daily_buy_alerts=3,
                    skip_sell_consensus=True,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 3)
                titles = [c.kwargs["title"] for c in mock_send.call_args_list]
                self.assertIn("OSTOHÄLYTYS: BEST1 (100/100)", titles)
                self.assertIn("OSTOHÄLYTYS: FOX (100/100)", titles)
                self.assertIn("OSTOHÄLYTYS: BEST2 (100/100)", titles)
                for bad_sym in ("7269.T", "0291.HK", "086280.KS", "BADSELL", "FOXA"):
                    self.assertFalse(any(bad_sym in t for t in titles), f"Should not alert {bad_sym}")

            # 10 pv myöhemmin TYHJÄLLÄ alert_history.jsonilla (actions/cache miss):
            # BEST1, FOX/FOXA, BEST2 pysyvät cooldownissa data/paper_trades.jsonin ansiosta -> HOLDLOW pääsee läpi!
            wiped_hist = base / "wiped_history.json"
            day10 = datetime(2026, 12, 18, 18, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=stocks,
                    now_local=day10,
                    history_path=wiped_hist,
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    buy_cooldown_days=30,
                    max_daily_buy_alerts=3,
                    skip_sell_consensus=True,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 1)
                self.assertIn("HOLDLOW", mock_send.call_args.kwargs["title"])

            # 31 pv myöhemmin cooldown umpeutuu -> BEST1/FOX/BEST2 voivat taas hälyttää
            day31 = datetime(2027, 1, 8, 18, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=stocks,
                    now_local=day31,
                    history_path=base / "wiped_history2.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    buy_cooldown_days=30,
                    max_daily_buy_alerts=3,
                    skip_sell_consensus=True,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 3)

    def test_exit_warning_dedup_by_ticker_reason_cooldown_and_sma200_buffer(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"
            store = load_paper_trades(paper_path)
            # Kaksi duplikaatti-paperikauppaa samalle tickerille
            record_paper_trade(
                store, "MU", "Micron", 90, 100.0, 500.0,
                report_filename="2026-12-01-MU.md", now_local=datetime(2026, 12, 1, 18, 0, tzinfo=LOCAL_TZ),
            )
            record_paper_trade(
                store, "MU", "Micron", 90, 100.0, 500.0,
                report_filename="2026-12-02-MU.md", now_local=datetime(2026, 12, 2, 18, 0, tzinfo=LOCAL_TZ),
            )
            # Aasialainen rivi, jonka EI saa hälyttää nordnet_only=True -tilassa
            record_paper_trade(
                store, "7269.T", "Suzuki", 100, 2200.0, 500.0,
                report_filename="2026-12-02-7269.T.md", now_local=datetime(2026, 12, 2, 18, 0, tzinfo=LOCAL_TZ),
            )
            save_paper_trades(store, paper_path)

            # 1) Pieni 1 % dippi alle SMA200 -> EI varoitusta
            tiny_dip = StockMetrics(
                ticker="MU", name="Micron", price=99.0, change_pct=-1.0,
                pe_forward=10.0, ev_to_gross_profit=5.0, roic_pct=25.0,
                net_debt_to_ebitda=0.1, fcf_positive=True, pct_below_52w_high=-15.0,
                above_sma200=False, sma200=100.0, currency="USD",
            )
            day_open = datetime(2026, 12, 8, 18, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[tiny_dip],
                    now_local=day_open,
                    history_path=base / "h1.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    exit_warning_cooldown_days=7,
                    nordnet_hours_only=True,
                )
                mock_send.assert_not_called()

            # 2) Selvä >= 5 % murto alle SMA200 -> VAIN 1 varoitus (ei kahta duplikaattikaupasta)
            clear_break = StockMetrics(
                ticker="MU", name="Micron", price=94.0, change_pct=-4.0,
                pe_forward=10.0, ev_to_gross_profit=5.0, roic_pct=25.0,
                net_debt_to_ebitda=0.1, fcf_positive=True, pct_below_52w_high=-20.0,
                above_sma200=False, sma200=100.0, currency="USD",
            )
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[clear_break],
                    now_local=day_open,
                    history_path=base / "h2.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    exit_warning_cooldown_days=7,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 1)
                self.assertEqual(mock_send.call_args.kwargs["title"], "VAROITUS / LUOPUMISTARKISTUS: MU")

            # 3) Seuraavana päivänä TYHJÄLLÄ historylla, SAMA syy -> estyy 7 pv cooldownilla
            day_next = datetime(2026, 12, 9, 18, 0, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[clear_break],
                    now_local=day_next,
                    history_path=base / "h3_wiped.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    exit_warning_cooldown_days=7,
                    nordnet_hours_only=True,
                )
                mock_send.assert_not_called()

            # 4) Uusi vakava syy (negatiivinen FCF) -> lähtee heti cooldownista huolimatta!
            new_reason = StockMetrics(
                ticker="MU", name="Micron", price=93.0, change_pct=-2.0,
                pe_forward=10.0, ev_to_gross_profit=5.0, roic_pct=25.0,
                net_debt_to_ebitda=0.1, fcf_positive=False, pct_below_52w_high=-21.0,
                above_sma200=False, sma200=100.0, currency="USD",
            )
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[new_reason],
                    now_local=day_next,
                    history_path=base / "h4_wiped.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    exit_warning_cooldown_days=7,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 1)
                self.assertIn("Negatiivinen vapaa kassavirta", mock_send.call_args.kwargs["body"])

    def test_sticky_evening_digest_fires_after_2000_and_persists_in_paper_trades(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            reports_dir = base / "reports"
            paper_path = base / "data" / "paper_trades.json"
            store = load_paper_trades(paper_path)
            record_paper_trade(
                store, "MSFT", "Microsoft", 95, 400.0, 500.0,
                report_filename="2026-12-01-MSFT.md", now_local=datetime(2026, 12, 1, 18, 0, tzinfo=LOCAL_TZ),
            )
            save_paper_trades(store, paper_path)

            msft = StockMetrics(ticker="MSFT", name="Microsoft", price=420.0, change_pct=1.0, pe_forward=25.0, roe_pct=30.0)
            # Arkipäivä klo 22:30 EET (2.5 h GitHub Actions cron-viive) -> lähettää silti iltakatsauksen & päivittää 7d!
            late_run = datetime(2026, 12, 9, 22, 30, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[msft],
                    now_local=late_run,
                    history_path=base / "h1.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    spy_price_fn=lambda: 510.0,
                    nordnet_only=True,
                    use_sticky_evening_digest=True,
                    nordnet_hours_only=True,
                )
                self.assertEqual(mock_send.call_count, 1)
                self.assertEqual(mock_send.call_args.kwargs["title"], "Iltapörssikatsaus (20:00)")

            saved = load_paper_trades(paper_path)
            self.assertEqual(saved["last_evening_digest_date"], "2026-12-09")
            self.assertEqual(saved["trades"][0]["return_pct"], 5.0)
            self.assertEqual(saved["trades"][0]["spy_return_pct"], 2.0)
            self.assertEqual(saved["trades"][0]["alpha_pct"], 3.0)
            self.assertIsNotNone(saved["trades"][0]["milestones"]["7d"])

            # Toinen ajo klo 23:15 TYHJÄLLÄ alert_history.jsonilla -> EI tuplakatsausta!
            later_run = datetime(2026, 12, 9, 23, 15, tzinfo=LOCAL_TZ)
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[msft],
                    now_local=later_run,
                    history_path=base / "h2_wiped.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    paper_trades_path=paper_path,
                    nordnet_only=True,
                    use_sticky_evening_digest=True,
                    nordnet_hours_only=True,
                )
                mock_send.assert_not_called()

    def test_run_automatic_bot_confirm_stock_fn_gates_and_confirms(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "alert_history.json"
            strong = StockMetrics(
                ticker="CONF",
                name="Confirm Oyj",
                price=100.0,
                change_pct=1.0,
                pe_current=11.0,
                pe_forward=12.0,
                pe_hist_avg=16.0,
                roic_pct=25.0,
                ev_to_gross_profit=6.0,
                net_debt_to_ebitda=0.4,
                fcf_positive=True,
                pct_below_52w_high=-15.0,
                above_sma200=True,
            )
            downgraded = StockMetrics(
                ticker="CONF",
                name="Confirm Oyj",
                price=100.0,
                change_pct=-5.0,
                pe_current=11.0,
                pe_forward=12.0,
                pe_hist_avg=16.0,
                roic_pct=25.0,
                ev_to_gross_profit=6.0,
                net_debt_to_ebitda=0.4,
                fcf_positive=True,
                pct_below_52w_high=-15.0,
                above_sma200=False,  # punainen lippu
            )
            main_time = datetime(2026, 12, 8, 19, 0, tzinfo=LOCAL_TZ)

            # 1) Live-vahvistus pudottaa signaalin -> hälytys estetään
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[strong],
                    now_local=main_time,
                    history_path=hist_path,
                    confirm_stock_fn=lambda sym: downgraded,
                )
                mock_send.assert_not_called()

            # 2) Live-vahvistus vahvistaa OSTA -> hälytys lähtee vahvistetulla hinnalla
            confirmed = StockMetrics(
                ticker="CONF",
                name="Confirm Oyj",
                price=98.5,
                change_pct=0.5,
                pe_current=11.0,
                pe_forward=12.0,
                pe_hist_avg=16.0,
                roic_pct=25.0,
                ev_to_gross_profit=6.0,
                net_debt_to_ebitda=0.4,
                fcf_positive=True,
                pct_below_52w_high=-15.0,
                above_sma200=True,
            )
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[strong],
                    now_local=main_time,
                    history_path=hist_path,
                    confirm_stock_fn=lambda sym: confirmed,
                )
                mock_send.assert_called_once()
                self.assertIn("98.50", mock_send.call_args.kwargs["body"])


class TestTimelyBuySummaries(unittest.TestCase):
    def test_build_timely_buy_thesis_and_catalyst_line_with_news_and_growth(self):
        m = StockMetrics(
            ticker="PYPL",
            name="PayPal Holdings",
            price=55.0,
            change_pct=1.4,
            pe_current=10.5,
            pe_forward=9.4,
            ev_to_gross_profit=3.6,
            roic_pct=28.2,
            net_debt_to_ebitda=0.6,
            fcf_positive=True,
            pct_below_52w_high=-12.0,
            above_sma200=True,
            target_price=68.75,
            recommendation="buy",
            revenue_growth_pct=8.4,
            earnings_growth_pct=14.2,
            next_earnings_date="2027-01-15",
            currency="USD",
        )
        ev = evaluate_buy_opportunity(m)
        thesis = tracker.build_timely_buy_thesis(m, ev)
        self.assertIn("Fwd P/E 9.4", thesis)
        self.assertIn("EV/GP 3.6x", thesis)
        self.assertIn("ROIC 28 %", thesis)
        self.assertIn("LV +8 %", thesis)
        self.assertIn("Velka 0.6x", thesis)
        self.assertIn("OSTA (+25 %)", thesis)

        news = [{"title": "PayPal launches expanded checkout deal with major retailer", "url": "https://example.com/news", "published": "01.01.2027"}]
        cat = tracker.build_timely_catalyst_line(
            m, news, "USA pääsessio", True, now_local=datetime(2027, 1, 1, 18, 0, tzinfo=LOCAL_TZ)
        )
        self.assertIn("Uutinen (01.01.2027): PayPal launches expanded checkout", cat)
        self.assertIn("Tulos 15.01. (14 pv)", cat)
        self.assertIn("ohut likviditeetti", cat)

    def test_fetch_stock_news_items_handles_yfinance_v1_and_legacy_shapes(self):
        fake_ticker = MagicMock()
        fake_ticker.news = [
            {
                "content": {
                    "title": "V1 Headline",
                    "canonicalUrl": {"url": "https://finance.yahoo.com/v1"},
                    "pubDate": "2027-01-01T10:00:00Z",
                }
            },
            {
                "title": "Legacy Headline",
                "link": "https://finance.yahoo.com/legacy",
                "providerPublishTime": 1767225600,
            },
        ]
        with patch("yfinance.Ticker", return_value=fake_ticker):
            items = tracker.fetch_stock_news_items("PYPL", max_items=3)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "V1 Headline")
        self.assertEqual(items[0]["url"], "https://finance.yahoo.com/v1")
        self.assertEqual(items[0]["published"], "01.01.2027")
        self.assertEqual(items[1]["title"], "Legacy Headline")
        self.assertEqual(items[1]["url"], "https://finance.yahoo.com/legacy")

        mock_rss = MagicMock()
        mock_rss.status_code = 200
        mock_rss.text = (
            '<?xml version="1.0" encoding="UTF-8"?><rss><channel><item>'
            "<title>PayPal RSS Headline</title>"
            "<link>https://news.google.com/rss/1</link>"
            "<pubDate>Fri, 01 Jan 2027 08:00:00 GMT</pubDate>"
            "</item></channel></rss>"
        )
        with patch("yfinance.Ticker", side_effect=RuntimeError("boom")), patch.object(
            tracker.requests, "get", return_value=mock_rss
        ):
            rss_items = tracker.fetch_stock_news_items("PYPL", max_items=2)
        self.assertEqual(len(rss_items), 1)
        self.assertEqual(rss_items[0]["title"], "PayPal RSS Headline")
        self.assertEqual(rss_items[0]["url"], "https://news.google.com/rss/1")
        self.assertEqual(rss_items[0]["published"], "01.01.2027")

        with patch("yfinance.Ticker", side_effect=RuntimeError("boom")), patch.object(
            tracker.requests, "get", side_effect=RuntimeError("rss down")
        ):
            self.assertEqual(tracker.fetch_stock_news_items("PYPL"), [])

    def test_run_automatic_bot_4line_alert_contains_live_news_and_growth(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            reports_dir = base / "reports"
            stock = StockMetrics(
                ticker="PYPL",
                name="PayPal Holdings",
                price=55.0,
                change_pct=1.4,
                pe_current=10.5,
                pe_forward=9.4,
                ev_to_gross_profit=3.6,
                roic_pct=28.2,
                net_debt_to_ebitda=0.6,
                fcf_positive=True,
                pct_below_52w_high=-12.0,
                above_sma200=True,
                target_price=68.75,
                recommendation="buy",
                revenue_growth_pct=8.4,
                earnings_growth_pct=14.2,
                next_earnings_date="2027-01-15",
                currency="USD",
            )
            fake_news = [
                {"title": "PayPal raises full-year margin guidance", "url": "https://example.com/1", "published": "01.01.2027"}
            ]
            with patch.object(tracker, "send_ntfy_message") as mock_send:
                run_automatic_bot(
                    topic_url="https://ntfy.sh/test",
                    stocks=[stock],
                    now_local=datetime(2027, 1, 4, 18, 0, tzinfo=LOCAL_TZ),
                    history_path=base / "h.json",
                    reports_dir=reports_dir,
                    publish_reports_fn=lambda paths: True,
                    news_fetcher_fn=lambda sym, max_items=3: fake_news,
                    nordnet_only=True,
                    nordnet_hours_only=True,
                )
            self.assertEqual(mock_send.call_count, 1)
            body = mock_send.call_args.kwargs["body"]
            self.assertLessEqual(len(body.splitlines()), 4)
            self.assertIn("data 88 %", body)
            self.assertIn("Fwd P/E 9.4", body)
            self.assertIn("OSTA (+25 %)", body)
            self.assertIn("PayPal raises full-year margin guidance", body)

            report_md = (reports_dir / "2027-01-04-PYPL.md").read_text(encoding="utf-8")
            self.assertIn("## Ajankohtaiset uutiset ja kasvu", report_md)
            self.assertIn("**Liikevaihdon kasvu:** +8.4 %", report_md)
            self.assertIn("**Tuloskasvu:** +14.2 %", report_md)
            self.assertIn("[PayPal raises full-year margin guidance](https://example.com/1)", report_md)


if __name__ == "__main__":
    unittest.main()
