"""E*TRADE EXTENDED / EXTO session map + overnight ETF allow-list."""
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import etrade_broker as etb  # noqa: E402


class TestResolveSession(unittest.TestCase):
    def test_regular_and_extended(self):
        self.assertEqual(etb.resolve_etrade_market_session("REGULAR")[0], "REGULAR")
        self.assertEqual(etb.resolve_etrade_market_session("EXTENDED")[0], "EXTENDED")

    def test_overnight_exto_for_etf(self):
        night = datetime(2026, 12, 18, 22, 0, 0)
        sess, why = etb.resolve_etrade_market_session("OVERNIGHT", now_et=night, ticker="SPY")
        self.assertEqual(sess, "EXTO")
        self.assertEqual(why, "")

    def test_overnight_blocks_non_etf(self):
        night = datetime(2026, 12, 18, 22, 0, 0)
        sess, why = etb.resolve_etrade_market_session("OVERNIGHT", now_et=night, ticker="NOK")
        self.assertEqual(sess, "")
        self.assertIn("overnight ETF", why)

    def test_overnight_premarket_is_extended(self):
        pre = datetime(2026, 12, 19, 5, 30, 0)
        sess, why = etb.resolve_etrade_market_session("OVERNIGHT", now_et=pre, ticker="NOK")
        self.assertEqual(sess, "EXTENDED")
        self.assertEqual(why, "")

    def test_weekend_blocked(self):
        sess, why = etb.resolve_etrade_market_session("WEEKEND")
        self.assertEqual(sess, "")
        self.assertIn("WEEKEND", why)


class TestPlaceUsesMarketSession(unittest.TestCase):
    def _adapter(self):
        et = etb.ETradeAdapter()
        et.is_connected = True
        et.environment = "sandbox"
        et.live_trading_enabled = True
        et.account_id_key = "acct"
        et.client = MagicMock()
        et.client.preview_equity_order.return_value = {"PreviewIds": {"previewId": 1}}
        et.client.place_equity_order.return_value = {"OrderIds": {"orderId": 99}}
        et.confirm_order = MagicMock(return_value=(True, "EXECUTED"))
        return et

    def test_adapter_supports_extended(self):
        self.assertTrue(etb.ETradeAdapter().supports_extended_hours)

    def test_extended_buy_sends_limit_extended(self):
        et = self._adapter()
        with patch.object(et, "get_live_price", return_value=40.0):
            status, spent, oid = et.place_buy_order(
                "SMCI", "stock", 40.0, 80.0, 0.0, True,
                market_hours="extended_hours",
                session_label="EXTENDED",
            )
        self.assertIn("Filled", status)
        preview_xml = et.client.preview_equity_order.call_args[0][1]
        self.assertIn("<marketSession>EXTENDED</marketSession>", preview_xml)
        self.assertIn("<priceType>LIMIT</priceType>", preview_xml)

    def test_overnight_spy_sends_exto(self):
        et = self._adapter()
        with patch.object(et, "_resolve_order_session", return_value=("EXTO", "")):
            with patch.object(et, "get_live_price", return_value=500.0):
                status, spent, oid = et.place_buy_order(
                    "SPY", "etf", 500.0, 500.0, 0.001, True,
                    market_hours="all_day_hours",
                    session_label="OVERNIGHT",
                )
        self.assertIn("Filled", status)
        preview_xml = et.client.preview_equity_order.call_args[0][1]
        self.assertIn("<marketSession>EXTO</marketSession>", preview_xml)
        self.assertIn("<priceType>LIMIT</priceType>", preview_xml)

    def test_overnight_stock_blocked_before_preview(self):
        et = self._adapter()
        night = datetime(2026, 12, 18, 22, 15, 0)
        with patch.object(
            et,
            "_resolve_order_session",
            side_effect=lambda label, use_ext, mh, ticker="": etb.resolve_etrade_market_session(
                label, now_et=night, ticker=ticker,
            ),
        ):
            status, spent, oid = et.place_buy_order(
                "NOK", "stock", 7.0, 21.0, 0.001, True,
                market_hours="all_day_hours",
                session_label="OVERNIGHT",
            )
        self.assertIn("overnight ETF", status)
        self.assertEqual(spent, 0.0)
        et.client.preview_equity_order.assert_not_called()


if __name__ == "__main__":
    unittest.main()
