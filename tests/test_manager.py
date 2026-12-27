import copy
import json
from pathlib import Path
import tempfile
import unittest

from bot import Bot, load_config
from hetzner import APIError, Hetzner, Manager, SwapError, ipv4_id


def resource(i, address, assigned=None, loc="fsn1"):
    return {"id": i, "ip": address, "name": f"ip-{i}", "type": "ipv4",
            "location": {"name": loc}, "assignee_id": assigned,
            "assignee_type": "server" if assigned else "unassigned",
            "protection": {"delete": False}}


class FakeCloud(Hetzner):
    def __init__(self):
        self.items = {10: resource(10, "192.0.2.10", 1),
                      20: resource(20, "192.0.2.20")}
        self.s = {"id": 1, "name": "eco", "status": "running", "location": {"name": "fsn1"},
                  "public_net": {"ipv4": {"id": 10, "ip": "192.0.2.10"},
                                 "ipv6": {"id": 99, "ip": "2001:db8::/64"}}}
        self.calls = []
        self.failure = None

    def request(self, path, method="GET", body=None):
        self.calls.append((method, path, body))
        if path.startswith("/servers?"):
            return {"servers": [self.server(1)]}
        if method == "DELETE":
            i = int(path.rsplit("/", 1)[1])
            del self.items[i]
            return {}
        raise AssertionError(f"Unexpected request {method} {path}")

    def servers(self):
        return [self.server(1)]

    def ips(self):
        return copy.deepcopy(list(self.items.values()))

    def server(self, sid):
        if sid != 1:
            raise APIError("Invalid server.")
        return copy.deepcopy(self.s)

    def ip(self, iid):
        if iid not in self.items:
            raise APIError("HTTP 404")
        return copy.deepcopy(self.items[iid])

    def create_ipv4(self, loc, name):
        self.calls.append(("create", loc, name))
        if self.failure == "create":
            raise APIError("quota")
        self.items[30] = resource(30, "192.0.2.30", loc=loc)
        return self.ip(30)

    def shutdown(self, sid):
        self.calls.append(("shutdown", sid))
        if self.failure == "shutdown":
            raise APIError("shutdown timeout")
        self.s["status"] = "off"

    def poweron(self, sid):
        self.calls.append(("poweron", sid))
        if self.failure == "poweron":
            raise APIError("poweron failed")
        self.s["status"] = "running"

    def reboot(self, sid):
        self.calls.append(("reboot", sid))

    def unassign(self, iid):
        self.calls.append(("unassign", iid))
        assert self.s["status"] == "off"
        self.items[iid]["assignee_id"] = None
        self.items[iid]["assignee_type"] = "unassigned"
        self.s["public_net"]["ipv4"] = None

    def assign(self, iid, sid):
        self.calls.append(("assign", iid, sid))
        assert self.s["status"] == "off"
        assert ipv4_id(self.s) is None
        if self.failure == "assign" and iid == 30:
            raise APIError("assign failed")
        self.items[iid]["assignee_id"] = sid
        self.items[iid]["assignee_type"] = "server"
        self.s["public_net"]["ipv4"] = {"id": iid, "ip": self.items[iid]["ip"]}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.c = FakeCloud()
        self.m = Manager(self.c)

    def no_deletion(self):
        self.assertFalse(any(call[0] == "DELETE" for call in self.c.calls))
        self.assertIn(10, self.c.items)

    def test_change_ip_correct_order_and_keep_old_ipv6(self):
        s, old, target = self.m.change(1, 10)
        self.assertEqual((old["id"], target["id"]), (10, 30))
        self.assertEqual(ipv4_id(s), 30)
        self.assertEqual(s["status"], "running")
        self.assertEqual(s["public_net"]["ipv6"]["id"], 99)
        self.assertIsNone(self.c.items[10]["assignee_id"])
        self.assertEqual([x[0] for x in self.c.calls], ["create", "shutdown", "unassign", "assign", "poweron"])
        self.no_deletion()

    def test_manual_rollback_keeps_both_ips(self):
        self.m.change(1, 10)
        self.m.change(1, 30, 10)
        self.assertEqual(ipv4_id(self.c.s), 10)
        self.assertIsNone(self.c.items[30]["assignee_id"])
        self.assertEqual(self.c.s["status"], "running")
        self.no_deletion()

    def test_create_failure_no_downtime(self):
        self.c.failure = "create"
        with self.assertRaises(SwapError):
            self.m.change(1, 10)
        self.assertEqual(self.c.s["status"], "running")
        self.assertEqual(ipv4_id(self.c.s), 10)
        self.assertEqual([x[0] for x in self.c.calls], ["create"])
        self.no_deletion()

    def test_shutdown_failure_never_unassigns(self):
        self.c.failure = "shutdown"
        with self.assertRaises(SwapError):
            self.m.change(1, 10)
        self.assertEqual(ipv4_id(self.c.s), 10)
        self.assertIn(30, self.c.items)
        self.no_deletion()

    def test_assign_failure_restores_old_and_power(self):
        self.c.failure = "assign"
        with self.assertRaises(SwapError):
            self.m.change(1, 10)
        self.assertEqual(ipv4_id(self.c.s), 10)
        self.assertEqual(self.c.s["status"], "running")
        self.assertIsNone(self.c.items[30]["assignee_id"])
        self.no_deletion()

    def test_poweron_failure_leaves_new_attached_for_manual_review(self):
        self.c.failure = "poweron"
        with self.assertRaises(SwapError):
            self.m.change(1, 10)
        self.assertEqual(ipv4_id(self.c.s), 30)
        self.assertEqual(self.c.s["status"], "off")
        self.no_deletion()

    def test_stale_confirmation_does_not_create_ip(self):
        with self.assertRaises(APIError):
            self.m.change(1, 1000)
        self.assertEqual(self.c.calls, [])

    def test_target_wrong_location_rejected_before_shutdown(self):
        self.c.items[20]["location"] = {"name": "hel1"}
        with self.assertRaises(APIError):
            self.m.change(1, 10, 20)
        self.assertEqual(self.c.calls, [])

    def test_assigned_target_rejected(self):
        self.c.items[20]["assignee_id"] = 2
        with self.assertRaises(APIError):
            self.m.change(1, 10, 20)
        self.assertEqual(self.c.calls, [])

    def test_attach_free_ip_after_interrupted_operation(self):
        self.c.s["status"] = "off"
        self.c.unassign(10)
        s, old, target = self.m.change(1, None, 10)
        self.assertIsNone(old)
        self.assertEqual(target["id"], 10)
        self.assertEqual(s["status"], "running")

    def test_off_server_starts_after_successful_change(self):
        self.c.s["status"] = "off"
        s, _, _ = self.m.change(1, 10)
        self.assertEqual(s["status"], "running")

    def test_delete_unused_only(self):
        with self.assertRaises(APIError):
            self.c.delete_unused(10, "192.0.2.10")
        self.c.delete_unused(20, "192.0.2.20")
        self.assertIn(10, self.c.items)
        self.assertNotIn(20, self.c.items)

    def test_protected_ip_cannot_be_deleted(self):
        self.c.items[20]["protection"]["delete"] = True
        with self.assertRaises(APIError):
            self.c.delete_unused(20, "192.0.2.20")
        self.assertIn(20, self.c.items)

    def test_deletion_requires_same_address(self):
        with self.assertRaises(APIError):
            self.c.delete_unused(20, "192.0.2.10")
        self.assertIn(20, self.c.items)

    def test_deletion_fails_closed_if_assignee_missing(self):
        del self.c.items[20]["assignee_id"]
        with self.assertRaises(APIError):
            self.c.delete_unused(20, "192.0.2.20")


class ProtocolTests(unittest.TestCase):
    def test_current_api_create_and_assign_payload(self):
        class Recording(Hetzner):
            def __init__(self):
                super().__init__("test")
                self.calls = []
            def request(self, path, method="GET", body=None):
                self.calls.append((path, method, body))
                if path == "/primary_ips":
                    return {"primary_ip": {"id": 20}}
                if path == "/primary_ips/20":
                    return {"primary_ip": resource(20, "192.0.2.20")}
                return {"action": {"id": 1, "status": "success"}}
        c = Recording()
        c.create_ipv4("fsn1", "hm-example")
        c.assign(20, 1)
        self.assertEqual(c.calls[0], ("/primary_ips", "POST", {
            "location": "fsn1", "type": "ipv4", "name": "hm-example", "auto_delete": False
        }))
        self.assertEqual(c.calls[-1], ("/primary_ips/20/actions/assign", "POST", {
            "assignee_id": 1, "assignee_type": "server"
        }))


class FakeTelegram:
    def __init__(self):
        self.messages = []
        self.deleted = []
        self.acks = []

    def send(self, chat, text, rows=None):
        self.messages.append((chat, text, rows or []))

    def ack(self, key, text=None):
        self.acks.append((key, text))

    def delete_message(self, chat, mid):
        self.deleted.append((chat, mid))
        return True


class BotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.json"
        self.config = {"telegram_token": "123:" + "x" * 30, "owner_id": 111,
                       "hetzner_token": "z" * 64}
        self.c = FakeCloud()
        self.tg = FakeTelegram()
        self.bot = Bot(self.config, self.path, self.tg, lambda _: self.c)

    def update(self, data, owner=111, chat_type="private"):
        return {"callback_query": {"id": "test", "data": data,
                "from": {"id": owner}, "message": {"chat": {"id": owner, "type": chat_type}}}}

    def first_button(self):
        return self.tg.messages[-1][2][0][0]["callback_data"]

    def test_token_setting_persists_only_config_with_private_permissions(self):
        self.bot.ask_token()
        token = "n" * 64
        self.bot.handle({"message": {"text": token, "message_id": 9,
                                    "from": {"id": 111}, "chat": {"id": 111, "type": "private"}}})
        self.assertEqual(load_config(self.path)["hetzner_token"], token)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])
        self.assertEqual(self.tg.deleted, [(111, 9)])
        self.assertNotIn(token, json.dumps(self.tg.messages))

    def test_unauthorized_callback_does_nothing(self):
        self.bot.confirm_delete(20, "192.0.2.20")
        key = self.first_button()
        self.bot.handle(self.update(key, 222))
        self.bot.handle(self.update(key, 111, "group"))
        self.assertIn(20, self.c.items)

    def test_delete_requires_confirmation_and_is_one_time(self):
        self.bot.ip_menu(20)
        self.bot.handle(self.update(self.first_button()))
        self.assertIn(20, self.c.items)
        key = self.first_button()
        self.bot.handle(self.update(key))
        self.bot.handle(self.update(key))
        self.assertNotIn(20, self.c.items)
        self.assertEqual(len([x for x in self.c.calls if x[0] == "DELETE"]), 1)

    def test_change_ip_only_after_confirmation(self):
        self.bot.confirm_swap(1, None)
        self.assertEqual(ipv4_id(self.c.s), 10)
        key = self.first_button()
        self.bot.handle(self.update(key))
        self.bot.handle(self.update(key))
        self.assertEqual(ipv4_id(self.c.s), 30)
        self.assertIn(10, self.c.items)

    def test_cancel_invalidates_confirmation(self):
        self.bot.confirm_delete(20, "192.0.2.20")
        key = self.first_button()
        cancel = self.tg.messages[-1][2][1][0]["callback_data"]
        self.bot.handle(self.update(cancel))
        self.bot.handle(self.update(key))
        self.assertIn(20, self.c.items)

    def test_old_buttons_invalid_after_restart(self):
        self.bot.confirm_delete(20, "192.0.2.20")
        key = self.first_button()
        new_bot = Bot(self.config, self.path, self.tg, lambda _: self.c)
        new_bot.handle(self.update(key))
        self.assertIn(20, self.c.items)

    def test_no_database_or_operation_storage(self):
        self.bot.confirm_swap(1, None)
        self.bot.handle(self.update(self.first_button()))
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_power_commands_from_menu(self):
        for command, expected in [("shutdown", "off"), ("poweron", "running"), ("reboot", "running")]:
            self.bot.confirm_power(1, command)
            self.bot.handle(self.update(self.first_button()))
            self.assertEqual(self.c.s["status"], expected)


if __name__ == "__main__":
    unittest.main()
