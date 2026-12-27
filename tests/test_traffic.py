import copy
from pathlib import Path
import tempfile
import unittest

from bot import Bot
from extras import traffic_block, traffic_bytes, tb
from test_manager import FakeCloud, FakeTelegram

TB = 10 ** 12

def server(outgoing=10*TB, included=20*TB, incoming=7*TB):
    return {"outgoing_traffic": outgoing, "included_traffic": included, "ingoing_traffic": incoming}


class TrafficFormatting(unittest.TestCase):
    def test_normal_traffic_uses_outgoing_only(self):
        message = traffic_block(server())
        self.assertIn("10 / 20 TB", message)
        self.assertIn("█████░░░░░  50%", message)
        self.assertIn("باقی‌مانده: 10 TB", message)
        self.assertIn("ترافیک ورودی: 7 TB", message)

    def test_over_quota_displays_excess_and_full_bar(self):
        message = traffic_block(server(25*TB))
        self.assertIn("25 / 20 TB", message)
        self.assertIn("██████████  125%", message)
        self.assertIn("مصرف مازاد: 5 TB", message)
        self.assertIn("باقی‌مانده: 0 TB", message)

    def test_zero_traffic_is_not_unknown(self):
        message = traffic_block(server(0))
        self.assertIn("0 / 20 TB", message)
        self.assertIn("░░░░░░░░░░  0%", message)
        self.assertIn("باقی‌مانده: 20 TB", message)

    def test_null_traffic_is_not_zero(self):
        message = traffic_block(server(None))
        self.assertIn("نامشخص / 20 TB", message)
        self.assertIn("درصد و باقی‌مانده: نامشخص", message)
        self.assertNotIn("باقی‌مانده: 20 TB", message)

    def test_missing_quota(self):
        message = traffic_block({"outgoing_traffic": TB})
        self.assertIn("1 / نامشخص TB", message)
        self.assertIn("درصد و باقی‌مانده: نامشخص", message)

    def test_zero_quota_has_no_division(self):
        message = traffic_block(server(TB, 0))
        self.assertIn("درصد قابل محاسبه نیست", message)
        self.assertIn("مصرف مازاد: 1 TB", message)

    def test_small_usage_is_not_rounded_to_zero(self):
        self.assertEqual(tb(1), "کمتر از 0.001")
        self.assertEqual(tb(10**9), "0.001")
        self.assertEqual(tb(0), "0")

    def test_bad_values_are_unknown(self):
        for value in (True, -1, "123", 1.5, None):
            self.assertIsNone(traffic_bytes({"t": value}, "t"))


class TrafficMenus(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.c = FakeCloud()
        self.c.s.update(server())
        self.tg = FakeTelegram()
        self.path = Path(temp.name) / "config.json"
        self.bot = Bot({"telegram_token": "123:" + "x"*30, "owner_id": 111,
                        "hetzner_token": "z"*64},
                       self.path, self.tg, lambda _: self.c)

    def click(self, label):
        rows = self.tg.messages[-1][2]
        button = next(b for row in rows for b in row if b["text"] == label)
        self.bot.handle({"callback_query": {"id": "test", "data": button["callback_data"],
                        "from": {"id": 111}, "message": {"chat": {"id": 111, "type": "private"}}}})

    def test_server_page_includes_live_traffic(self):
        self.bot.server_menu(1)
        self.assertIn("10 / 20 TB", self.tg.messages[-1][1])
        self.c.s["outgoing_traffic"] = 12 * TB
        self.click("🔄 بروزرسانی وضعیت")
        self.assertIn("12 / 20 TB", self.tg.messages[-1][1])

    def test_main_menu_list_and_refresh(self):
        self.bot.main()
        self.click("📊 مصرف ترافیک سرورها")
        self.assertIn("eco", self.tg.messages[-1][1])
        self.assertIn("10 / 20 TB", self.tg.messages[-1][1])
        self.c.s["outgoing_traffic"] = 13 * TB
        self.click("🔄 بروزرسانی ترافیک")
        self.assertIn("13 / 20 TB", self.tg.messages[-1][1])
        self.assertEqual(self.c.calls, [])
        self.assertFalse(self.path.exists())

    def test_pagination_all_servers(self):
        self.c.servers = lambda: [
            dict(copy.deepcopy(self.c.s), name=f"server-{i:02}", id=i)
            for i in range(10)
        ]
        self.bot.traffic()
        self.assertIn("صفحه 1 از 2", self.tg.messages[-1][1])
        self.assertIn("server-07", self.tg.messages[-1][1])
        self.assertNotIn("server-08", self.tg.messages[-1][1])
        self.click("بعدی ➡️")
        self.assertIn("صفحه 2 از 2", self.tg.messages[-1][1])
        self.assertIn("server-09", self.tg.messages[-1][1])


if __name__ == "__main__":
    unittest.main()
