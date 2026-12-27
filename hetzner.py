"""Small Hetzner Cloud client and conservative IPv4 replacement workflow."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class APIError(Exception):
    """Sanitized service error; never contains a credential or request URL."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def http_json(url, method="GET", body=None, headers=None, timeout=20):
    headers = dict(headers or {})
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode("utf-8"),
        headers=headers, method=method,
    )
    try:
        with OPENER.open(req, timeout=timeout) as response:
            data = response.read()
            return json.loads(data) if data else {}
    except urllib.error.HTTPError as exc:
        # Only expose an HTTP status and a tightly validated service error code.
        code = ""
        try:
            candidate = json.loads(exc.read()).get("error", {}).get("code", "")
            if isinstance(candidate, str) and re.fullmatch(r"[a-z_]{1,60}", candidate):
                code = f" ({candidate})"
        except Exception:
            pass
        raise APIError(f"HTTP {exc.code}{code}") from None
    except (OSError, ValueError):
        raise APIError("خطای ارتباط یا پاسخ نامعتبر API؛ وضعیت واقعی را بررسی کنید.") from None


def location(resource):
    loc = resource.get("location") or (resource.get("datacenter") or {}).get("location")
    if isinstance(loc, dict):
        return loc.get("name")
    return loc if isinstance(loc, str) else None


def ipv4(server):
    return (server.get("public_net") or {}).get("ipv4") or {}


def ipv4_id(server):
    return ipv4(server).get("id")


def unassigned(ip):
    # Fail closed if the API omitted the assignment field.
    return "assignee_id" in ip and ip["assignee_id"] is None


class Hetzner:
    def __init__(self, token, sleep=time.sleep, clock=time.monotonic):
        self.token = token
        self.sleep = sleep
        self.clock = clock

    def request(self, path, method="GET", body=None):
        return http_json(
            "https://api.hetzner.cloud/v1" + path, method, body,
            {"Authorization": "Bearer " + self.token},
        )

    def list(self, path, key, **params):
        rows = []
        page = 1
        while page:
            query = urllib.parse.urlencode(dict(params, page=page, per_page=50))
            result = self.request(path + "?" + query)
            rows.extend(result[key])
            nxt = (result.get("meta", {}).get("pagination") or {}).get("next_page")
            if nxt is not None and (not isinstance(nxt, int) or nxt <= page):
                raise APIError("صفحه‌بندی نامعتبر API")
            page = nxt
        return rows

    def servers(self):
        return self.list("/servers", "servers")

    def ips(self):
        return self.list("/primary_ips", "primary_ips")

    def server(self, sid):
        return self.request(f"/servers/{int(sid)}")["server"]

    def ip(self, iid):
        return self.request(f"/primary_ips/{int(iid)}")["primary_ip"]

    def wait_action(self, action, timeout=120):
        if not action:
            return
        deadline = self.clock() + timeout
        while True:
            status = action.get("status")
            if status == "success":
                return
            if status == "error":
                code = (action.get("error") or {}).get("code", "action_error")
                if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,60}", code):
                    code = "action_error"
                raise APIError("عملیات هتزنر ناموفق: " + code)
            if status != "running" or not action.get("id"):
                raise APIError("وضعیت عملیات هتزنر نامشخص است.")
            if self.clock() >= deadline:
                raise APIError("زمان انتظار عملیات هتزنر به پایان رسید.")
            self.sleep(2)
            action = self.request(f"/actions/{int(action['id'])}")["action"]

    def action(self, resource, rid, command, body=None):
        response = self.request(f"/{resource}/{int(rid)}/actions/{command}", "POST", body or {})
        if not response.get("action"):
            raise APIError("شناسه عملیات از هتزنر دریافت نشد.")
        self.wait_action(response["action"])

    def wait_status(self, sid, expected, timeout=90):
        deadline = self.clock() + timeout
        while True:
            server = self.server(sid)
            if server["status"] == expected:
                return server
            if self.clock() >= deadline:
                raise APIError(f"سرور در زمان مقرر به وضعیت {expected} نرسید.")
            self.sleep(2)

    def shutdown(self, sid):
        state = self.server(sid)["status"]
        if state == "off":
            return
        if state != "running":
            raise APIError("سرور در وضعیت مناسب خاموش کردن نیست.")
        self.action("servers", sid, "shutdown")
        self.wait_status(sid, "off")

    def poweron(self, sid):
        state = self.server(sid)["status"]
        if state == "running":
            return
        if state != "off":
            raise APIError("سرور در وضعیت مناسب روشن کردن نیست.")
        self.action("servers", sid, "poweron")
        self.wait_status(sid, "running")

    def reboot(self, sid):
        if self.server(sid)["status"] != "running":
            raise APIError("فقط سرور روشن قابل ری‌استارت است.")
        self.action("servers", sid, "reboot")
        self.wait_status(sid, "running")

    def create_ipv4(self, loc, name):
        response = self.request("/primary_ips", "POST", {
            "name": name, "type": "ipv4", "location": loc, "auto_delete": False,
        })
        result = response["primary_ip"]
        self.wait_action(response.get("action"))
        return self.ip(result["id"])

    def assign(self, iid, sid):
        self.action("primary_ips", iid, "assign", {
            "assignee_id": int(sid), "assignee_type": "server",
        })

    def unassign(self, iid):
        self.action("primary_ips", iid, "unassign")

    def locations(self):
        return self.list("/locations", "locations")

    def server_types(self):
        return self.list("/server_types", "server_types")

    def server_type(self, tid):
        return self.request(f"/server_types/{int(tid)}")["server_type"]

    def images(self):
        return [i for kind in ("system", "snapshot")
                for i in self.list("/images", "images", type=kind, status="available")]

    def image(self, iid):
        return self.request(f"/images/{int(iid)}")["image"]

    def ssh_keys(self):
        return self.list("/ssh_keys", "ssh_keys")

    def pricing(self):
        return self.request("/pricing")["pricing"]

    def require_action(self, result, timeout=600):
        action = result.get("action")
        if not action:
            raise APIError("شناسه عملیات از هتزنر دریافت نشد؛ وضعیت را بررسی کنید.")
        self.wait_action(action, timeout=timeout)

    def create_server(self, name, loc, tid, iid, kid=None):
        body = {"name": name, "location": loc, "server_type": int(tid),
                "image": int(iid), "start_after_create": True,
                "public_net": {"enable_ipv4": True, "enable_ipv6": True}}
        if kid is not None:
            body["ssh_keys"] = [int(kid)]
        return self.request("/servers", "POST", body)

    def finish_creation(self, result):
        self.require_action(result, timeout=600)
        for action in result.get("next_actions") or []:
            self.wait_action(action, timeout=600)
        self.wait_status(result["server"]["id"], "running", timeout=120)

    def rebuild(self, sid, iid):
        return self.request(f"/servers/{int(sid)}/actions/rebuild", "POST", {"image": int(iid)})

    def snapshot(self, sid, description):
        return self.request(f"/servers/{int(sid)}/actions/create_image", "POST",
                            {"type": "snapshot", "description": description})

    def reset_password(self, sid):
        return self.request(f"/servers/{int(sid)}/actions/reset_password", "POST", {})

    def resize(self, sid, tid, upgrade_disk):
        if self.server(sid)["status"] != "off":
            raise APIError("تغییر پلن نیازمند خاموش بودن سرور است.")
        result = self.request(f"/servers/{int(sid)}/actions/change_type", "POST",
                              {"server_type": int(tid), "upgrade_disk": bool(upgrade_disk)})
        self.require_action(result, timeout=600)

    @staticmethod
    def server_primary_ids(s):
        ids = []
        net = s.get("public_net")
        if not isinstance(net, dict) or any(k not in net for k in ("ipv4", "ipv6")):
            raise APIError("اطلاعات شبکه عمومی ناقص است؛ عملیات متوقف شد.")
        for kind in ("ipv4", "ipv6"):
            value = net.get(kind)
            if value:
                if not value.get("id"):
                    raise APIError("شناسه IP متصل نامشخص است؛ عملیات متوقف شد.")
                ids.append(value["id"])
        return tuple(ids)

    def preserve_primary_ips(self, server):
        ids = self.server_primary_ids(server)
        sid = server["id"]
        for iid in ids:
            ip = self.ip(iid)
            if ip.get("assignee_id") != sid or ip.get("assignee_type") != "server":
                raise APIError("وضعیت اتصال IP تغییر کرده است.")
            if ip.get("auto_delete") is not False:
                self.request(f"/primary_ips/{int(iid)}", "PUT", {"auto_delete": False})
            check = self.ip(iid)
            if check.get("auto_delete") is not False or check.get("assignee_id") != sid:
                raise APIError("حفظ IP هنگام حذف سرور تأیید نشد.")
        return ids

    def delete_server_keep_ips(self, sid, name, expected_ips):
        server = self.server(sid)
        if (server.get("protection") or {}).get("delete"):
            raise APIError("محافظت حذف سرور فعال است.")
        if server["name"] != name or self.server_primary_ids(server) != expected_ips:
            raise APIError("مشخصات سرور یا IPها تغییر کرده است.")
        for iid in expected_ips:
            if (self.ip(iid).get("protection") or {}).get("delete"):
                raise APIError("محافظت حذف IP فعال است؛ حذف سرور انجام نشد.")
        self.preserve_primary_ips(server)
        # Re-read just before DELETE; never turn off delete protection or delete an IP.
        fresh = self.server(sid)
        if (fresh["name"] != name or self.server_primary_ids(fresh) != expected_ips
                or (fresh.get("protection") or {}).get("delete")):
            raise APIError("مشخصات سرور تغییر کرده است؛ حذف انجام نشد.")
        for iid in expected_ips:
            ip = self.ip(iid)
            if ip.get("auto_delete") is not False or ip.get("assignee_id") != sid:
                raise APIError("حفظ IP تأیید نشد؛ حذف سرور متوقف شد.")
            if (ip.get("protection") or {}).get("delete"):
                raise APIError("محافظت حذف IP فعال است؛ حذف سرور انجام نشد.")
        result = self.request(f"/servers/{int(sid)}", "DELETE")
        self.require_action(result, timeout=600)
        for iid in expected_ips:
            ip = self.ip(iid)
            if not unassigned(ip):
                raise APIError("سرور حذف شد ولی آزاد بودن IP تأیید نشد؛ IPها را بررسی کنید.")

    def delete_unused(self, iid, expected_ip):
        ip = self.ip(iid)
        if ip.get("ip") != expected_ip or ip.get("type") != "ipv4":
            raise APIError("مشخصات IP تغییر کرده؛ دوباره انتخاب کنید.")
        if not unassigned(ip):
            raise APIError("حذف ممنوع: IP به یک منبع متصل است.")
        if (ip.get("protection") or {}).get("delete"):
            raise APIError("حذف این IP در هتزنر محافظت شده است.")
        self.request(f"/primary_ips/{int(iid)}", "DELETE")


class SwapError(APIError):
    def __init__(self, message, old, target, name, recovery):
        super().__init__(message)
        self.old = old
        self.target = target
        self.name = name
        self.recovery = recovery


class Manager:
    def __init__(self, cloud):
        self.cloud = cloud

    @staticmethod
    def validate_target(ip, loc):
        if not loc or ip.get("type") != "ipv4" or not unassigned(ip) or location(ip) != loc:
            raise APIError("IP انتخابی آزاد نیست، IPv4 نیست یا در لوکیشن سرور قرار ندارد.")

    def change(self, sid, expected_old, target_id=None, progress=lambda _: None):
        """Create/assign an IPv4. No automatic deletion, including on failure."""
        c = self.cloud
        server = c.server(sid)
        old_id = ipv4_id(server)
        if old_id != expected_old:
            raise APIError("IP سرور تغییر کرده است؛ دوباره از منوی سرور اقدام کنید.")
        loc = location(server)
        original_state = server["status"]
        if original_state not in ("running", "off") or not loc:
            raise APIError("وضعیت یا لوکیشن سرور برای تغییر IP مناسب نیست.")
        old = c.ip(old_id) if old_id is not None else None
        if old and (old.get("assignee_id") != sid or old.get("type") != "ipv4"
                    or old.get("assignee_type") != "server" or location(old) != loc):
            raise APIError("اطلاعات IP فعلی با سرور همخوانی ندارد.")
        if target_id is None and old is None:
            raise APIError("برای سرور بدون IPv4 ابتدا یک IP آزاد انتخاب کنید.")
        target = None
        name = None
        changed = False
        poweron_attempted = False
        try:
            if target_id is None:
                name = "hm-" + uuid.uuid4().hex[:16]
                progress("۱. در حال ساخت IPv4 جدید در " + loc)
                target = c.create_ipv4(loc, name)
            else:
                target = c.ip(target_id)
            self.validate_target(target, loc)
            tid = target["id"]
            # Recheck after IP creation, before disrupting the machine.
            if ipv4_id(c.server(sid)) != old_id:
                raise APIError("در این فاصله IP سرور تغییر کرده است.")
            progress("۲. خاموش کردن ایمن سرور…")
            changed = True
            c.shutdown(sid)
            current = c.server(sid)
            if current["status"] != "off" or ipv4_id(current) != old_id:
                raise APIError("وضعیت سرور یا IP فعلی تغییر کرده است.")
            self.validate_target(c.ip(tid), loc)
            if old:
                previous = c.ip(old_id)
                if previous.get("assignee_id") != sid or previous.get("assignee_type") != "server":
                    raise APIError("IP قبلی دیگر به سرور متصل نیست.")
                progress("۳. جدا کردن IP قبلی (بدون حذف)…")
                c.unassign(old_id)
                if not unassigned(c.ip(old_id)) or ipv4_id(c.server(sid)) is not None:
                    raise APIError("جدا شدن IP قبلی تأیید نشد.")
            if c.server(sid)["status"] != "off":
                raise APIError("سرور باید خاموش باقی بماند.")
            progress("۴. اتصال IPv4 انتخابی…")
            self.validate_target(c.ip(tid), loc)
            c.assign(tid, sid)
            if ipv4_id(c.server(sid)) != tid or c.ip(tid).get("assignee_id") != sid:
                raise APIError("اتصال IPv4 جدید تأیید نشد.")
            progress("۵. روشن کردن سرور…")
            poweron_attempted = True
            c.poweron(sid)
            result = c.server(sid)
            actual = c.ip(tid)
            if (result["status"] != "running" or ipv4_id(result) != tid
                    or actual.get("assignee_id") != sid):
                raise APIError("وضعیت نهایی سرور و IP تأیید نشد.")
            return result, old, actual
        except Exception as exc:
            message = str(exc) if isinstance(exc, APIError) else "پاسخ غیرمنتظره؛ وضعیت سرور را بررسی کنید."
            recovery = "IPها حذف نشده‌اند."
            if changed and not poweron_attempted:
                try:
                    recovery = self.recover(sid, old, target, original_state)
                except Exception:
                    recovery = "بازگشت خودکار تأیید نشد؛ وضعیت سرور را از منو بررسی کنید."
            elif poweron_attempted:
                recovery = "روشن شدن یا وضعیت نهایی قطعی نیست؛ هیچ IP حذف نشده است."
            raise SwapError(message, old, target, name, recovery) from None

    def recover(self, sid, old, target, original_state):
        """Best effort, only while the host is off and the observed IP is expected."""
        c = self.cloud
        s = c.server(sid)
        oid = old["id"] if old else None
        tid = target["id"] if target else None
        current = ipv4_id(s)
        if current == oid and s["status"] == "running":
            return "IP قبلی متصل است و سرور روشن است."
        if s["status"] != "off" or current not in (oid, tid, None):
            return "وضعیت مبهم است؛ بازگشت خودکار انجام نشد."
        if old and current != oid:
            self.validate_target(c.ip(oid), location(s))
        if current is not None and current != oid:
            attached = c.ip(current)
            if attached.get("assignee_id") != sid or attached.get("assignee_type") != "server":
                raise APIError("وضعیت IP مبهم است.")
            c.unassign(current)
        if old and ipv4_id(c.server(sid)) is None:
            self.validate_target(c.ip(oid), location(s))
            c.assign(oid, sid)
        if ipv4_id(c.server(sid)) != oid:
            raise APIError("بازگشت IP تأیید نشد.")
        if original_state == "running":
            c.poweron(sid)
        return "بازگشت به IP و وضعیت قبلی تأیید شد؛ هر دو IP محفوظ هستند."
