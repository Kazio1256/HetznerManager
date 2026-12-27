import copy
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from bot import Bot
from extras import available_type, compatible_image, compatible_resize, monthly_costs
from hetzner import APIError, Hetzner
from test_manager import FakeCloud, FakeTelegram, resource


def price(value, loc="fsn1"):
    return {"location": loc, "price_monthly": {"gross": str(value), "net": str(value)}}


def plan(i, name, cpu, memory, disk, cost, arch="x86", available=True):
    return {"id": i, "name": name, "cores": cpu, "memory": memory, "disk": disk,
            "architecture": arch, "locations": [{"name": "fsn1", "available": available}],
            "prices": [price(cost)]}


def image(i, kind="system", arch="x86"):
    return {"id": i, "name": "ubuntu", "description": "Ubuntu", "type": kind,
            "architecture": arch, "status": "available", "disk_size": 5}


class Cloud(FakeCloud):
    def __init__(self):
        super().__init__()
        self.types = [plan(1, "cx1", 2, 4, 40, "5.00"),
                      plan(2, "cx2", 4, 8, 80, "9.50"),
                      plan(3, "arm", 4, 8, 80, "6", "arm"),
                      plan(4, "unavailable", 4, 8, 80, "8", available=False)]
        self.s["server_type"] = copy.deepcopy(self.types[0])
        self.s["protection"] = {"delete": False, "rebuild": False}
        self.items[99] = resource(99, "2001:db8::/64", 1)
        self.items[99]["type"] = "ipv6"
        for ip in self.items.values():
            ip["auto_delete"] = True
        self.imgs = [image(301), image(302, "snapshot"), image(303, arch="arm")]
        self.second = None
        self.deleted_server = False
        self.fail_ip_preserve = False

    def request(self, path, method="GET", body=None):
        if method == "PUT" and path.startswith("/primary_ips/"):
            iid = int(path.rsplit("/", 1)[1])
            self.calls.append((method, path, body))
            if not self.fail_ip_preserve:
                self.items[iid]["auto_delete"] = body["auto_delete"]
            return {"primary_ip": self.ip(iid)}
        if method == "DELETE" and path == "/servers/1":
            self.calls.append((method, path, body))
            self.deleted_server = True
            for ip in list(self.items.values()):
                if ip.get("assignee_id") == 1:
                    if ip["auto_delete"]:
                        del self.items[ip["id"]]
                    else:
                        ip["assignee_id"] = None
                        ip["assignee_type"] = "unassigned"
            return {"action": {"id": 6, "status": "success"}}
        return super().request(path, method, body)

    def servers(self):
        return ([] if self.deleted_server else [self.server(1)]) + ([self.second] if self.second else [])

    def server(self, sid):
        if sid == 2 and self.second:
            return copy.deepcopy(self.second)
        return super().server(sid)

    def pricing(self):
        return {"currency": "EUR", "server_types": self.types,
                "primary_ips": [{"type": "ipv4", "prices": [price("0.50")]},
                                {"type": "ipv6", "prices": [price("0")]}],
                "image": {"price_per_gb_month": {"gross": "0.02"}}}

    def locations(self): return [{"id": 1, "name": "fsn1", "city": "Falkenstein"}]
    def server_types(self): return self.types
    def server_type(self, tid): return next(t for t in self.types if t["id"] == tid)
    def images(self): return self.imgs
    def image(self, iid): return next(i for i in self.imgs if i["id"] == iid)
    def ssh_keys(self): return [{"id": 5, "name": "my-key"}]
    def create_server(self, name, loc, tid, iid, kid=None):
        self.calls.append(("create_server", name, loc, tid, iid, kid))
        self.second = {"id": 2, "name": name, "status": "running", "location": {"name": loc},
                       "public_net": {"ipv4": {"id": 40, "ip": "192.0.2.40"}, "ipv6": None},
                       "server_type": self.server_type(tid)}
        self.items[40] = resource(40, "192.0.2.40", 2)
        self.items[40]["auto_delete"] = True
        return {"server": self.second, "root_password": None if kid else "TEST-PASSWORD",
                "action": {"id": 1, "status": "success"}}

    def finish_creation(self, result): pass
    def require_action(self, result, timeout=600):
        assert result["action"]["status"] == "success"
    def rebuild(self, sid, iid):
        self.calls.append(("rebuild", sid, iid))
        return {"action": {"id": 1, "status": "success"}, "root_password": "TEST-REBUILD"}
    def snapshot(self, sid, description):
        self.calls.append(("snapshot", sid))
        assert self.s["status"] == "off"
        self.imgs.append(dict(image(304, "snapshot"), image_size=3))
        return {"action": {"id": 1, "status": "success"}, "image": {"id": 304}}
    def reset_password(self, sid):
        self.calls.append(("reset_password", sid))
        return {"root_password": "TEST-RESET"}
    def resize(self, sid, tid, upgrade_disk):
        self.calls.append(("resize", sid, tid, upgrade_disk))
        assert self.s["status"] == "off"
        self.s["server_type"] = self.server_type(tid)


class ExtraTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.c = Cloud()
        self.tg = FakeTelegram()
        self.bot = Bot({"telegram_token": "123:" + "x"*30, "owner_id": 111,
                        "hetzner_token": "z"*64},
                       Path(temp.name)/"config.json", self.tg, lambda _: self.c)

    def click(self, row=0, col=0):
        k = self.tg.messages[-1][2][row][col]["callback_data"]
        self.bot.handle({"callback_query": {"id": "test", "data": k, "from": {"id": 111},
                         "message": {"chat": {"id": 111, "type": "private"}}}})
        return k

    def user_text(self, text):
        self.bot.handle({"message": {"message_id": 99, "text": text, "from": {"id": 111},
                         "chat": {"id": 111, "type": "private"}}})

    def test_create_complete_wizard_with_ssh_key(self):
        self.bot.create_menu()
        self.click()  # location
        self.click()  # cheapest available plan
        self.click()  # compatible image
        self.click()  # key
        self.user_text("eco-new")
        self.assertIsNone(self.c.second)
        self.click()  # confirm
        self.assertEqual(self.c.second["name"], "eco-new")
        self.assertFalse(self.c.items[40]["auto_delete"])
        self.assertIn(("create_server", "eco-new", "fsn1", 1, 301, 5), self.c.calls)
        self.assertFalse(any(call[0] == "DELETE" for call in self.c.calls))

    def test_invalid_name_reprompts_and_no_create(self):
        self.bot.create_name("fsn1", 1, 301, None)
        self.user_text("bad name!")
        self.assertIsNotNone(self.bot.text_handler)
        self.assertIsNone(self.c.second)
        self.user_text("eco")  # duplicate
        self.assertIsNotNone(self.bot.text_handler)
        self.assertIsNone(self.c.second)

    def test_create_requires_reconfirmation_when_quote_changes(self):
        self.bot.create_name("fsn1", 1, 301, None)
        self.user_text("eco-new")
        self.c.types[0]["prices"] = [price("8.00")]
        self.click()
        self.assertIsNone(self.c.second)
        self.click()
        self.assertIsNotNone(self.c.second)

    def test_create_cancel(self):
        self.bot.create_name("fsn1", 1, 301, None)
        self.user_text("eco-2")
        self.click(1)
        self.assertIsNone(self.c.second)

    def test_rebuild_confirmed_only(self):
        self.bot.confirm_rebuild(1, 301)
        self.assertNotIn(("rebuild", 1, 301), self.c.calls)
        self.click()
        self.assertIn(("rebuild", 1, 301), self.c.calls)
        self.assertTrue(any("TEST-REBUILD" in msg[1] for msg in self.tg.messages))
        self.assertIn(10, self.c.items)

    def test_rebuild_protected(self):
        self.c.s["protection"]["rebuild"] = True
        with self.assertRaises(APIError):
            self.bot.confirm_rebuild(1, 301)

    def test_snapshot_preserves_power_state(self):
        self.bot.confirm_snapshot(1)
        self.click()
        self.assertEqual(self.c.s["status"], "running")
        self.assertEqual([x[0] for x in self.c.calls], ["shutdown", "snapshot", "poweron"])

    def test_snapshot_of_off_server_stays_off(self):
        self.c.s["status"] = "off"
        self.bot.confirm_snapshot(1)
        self.click()
        self.assertEqual(self.c.s["status"], "off")
        self.assertEqual([x[0] for x in self.c.calls], ["snapshot"])

    def test_reset_password(self):
        self.bot.confirm_reset_password(1)
        self.click()
        self.assertIn(("reset_password", 1), self.c.calls)
        self.assertTrue(any("TEST-RESET" in msg[1] for msg in self.tg.messages))

    def test_resize_keep_disk_and_restore_power(self):
        self.bot.resize_types(1, 0)
        self.click()
        self.click()  # keep disk
        self.click()  # confirm
        self.assertEqual(self.c.s["server_type"]["id"], 2)
        self.assertEqual(self.c.s["status"], "running")
        self.assertIn(("resize", 1, 2, False), self.c.calls)

    def test_resize_disk_expansion_requires_confirmation(self):
        self.bot.resize_disk(1, 2)
        self.click(1)
        self.assertNotIn(("resize", 1, 2, True), self.c.calls)
        self.click()
        self.assertIn(("resize", 1, 2, True), self.c.calls)

    def test_delete_keeps_ipv4_and_ipv6(self):
        self.bot.confirm_delete_server(1)
        self.assertFalse(self.c.deleted_server)
        self.click()
        self.assertTrue(self.c.deleted_server)
        for iid in (10, 99):
            self.assertIn(iid, self.c.items)
            self.assertFalse(self.c.items[iid]["auto_delete"])
            self.assertIsNone(self.c.items[iid]["assignee_id"])
        self.assertEqual([x[1] for x in self.c.calls if x[0] == "DELETE"], ["/servers/1"])

    def test_delete_aborts_if_ip_preservation_unconfirmed(self):
        self.c.fail_ip_preserve = True
        self.bot.confirm_delete_server(1)
        with self.assertRaises(APIError):
            self.click()
        self.assertFalse(self.c.deleted_server)

    def test_delete_aborts_if_ip_changed_after_confirmation(self):
        self.bot.confirm_delete_server(1)
        self.c.s["public_net"]["ipv4"] = None
        with self.assertRaises(APIError):
            self.click()
        self.assertFalse(self.c.deleted_server)

    def test_deleted_protected_server(self):
        self.c.s["protection"]["delete"] = True
        with self.assertRaises(APIError):
            self.bot.confirm_delete_server(1)
        self.assertFalse(self.c.deleted_server)

    def test_cost_counts_unused_ips_and_no_double_count(self):
        currency, groups = monthly_costs(self.c)
        self.assertEqual(currency, "EUR")
        prices = [v for _, v in groups["servers"] + groups["ips"]]
        self.assertEqual(sum(prices), Decimal("6.00"))
        self.assertEqual(len(prices), 4)

    def test_cost_missing_price_is_not_zero(self):
        self.c.items[20]["location"] = {"name": "unknown"}
        _, groups = monthly_costs(self.c)
        self.assertIn(None, [v for _,v in groups["ips"]])

    def test_compatibility_filters(self):
        self.assertTrue(available_type(self.c.types[0], "fsn1"))
        self.assertFalse(available_type(self.c.types[3], "fsn1"))
        self.assertFalse(available_type(self.c.types[0], "hel1"))
        self.assertFalse(compatible_image(self.c.imgs[2], "x86"))
        self.assertTrue(compatible_image(self.c.imgs[1], "x86", 40))
        self.assertFalse(compatible_resize(self.c.types[2], self.c.types[0], "fsn1"))

    def test_delete_network_data_missing_aborts(self):
        del self.c.s["public_net"]["ipv6"]
        with self.assertRaises(APIError):
            self.bot.confirm_delete_server(1)
        self.assertFalse(self.c.deleted_server)


class Protocol(unittest.TestCase):
    def test_server_actions_exact_payload(self):
        class Recording(Hetzner):
            def __init__(self):
                super().__init__("test")
                self.calls = []
            def request(self, path, method="GET", body=None):
                self.calls.append((path, method, body))
                if path == "/servers/1":
                    return {"server": {"status": "off"}}
                return {"action": {"id": 2, "status": "success"}}
        c = Recording()
        c.create_server("new", "fsn1", 1, 301, 5)
        c.rebuild(1, 301)
        c.snapshot(1, "my-snapshot")
        c.reset_password(1)
        c.resize(1, 2, False)
        self.assertEqual(c.calls[0], ("/servers", "POST", {"name": "new", "location": "fsn1",
            "server_type": 1, "image": 301, "start_after_create": True,
            "public_net": {"enable_ipv4": True, "enable_ipv6": True}, "ssh_keys": [5]}))
        self.assertEqual(c.calls[1], ("/servers/1/actions/rebuild", "POST", {"image": 301}))
        self.assertEqual(c.calls[2], ("/servers/1/actions/create_image", "POST", {"type": "snapshot", "description": "my-snapshot"}))
        self.assertEqual(c.calls[3], ("/servers/1/actions/reset_password", "POST", {}))
        self.assertEqual(c.calls[-1], ("/servers/1/actions/change_type", "POST", {"server_type": 2, "upgrade_disk": False}))


if __name__ == "__main__":
    unittest.main()
