"""Additional cloud controls; no persistent state or storage."""
from decimal import Decimal, InvalidOperation
import re
from datetime import datetime, timezone

from hetzner import APIError, Hetzner, location, ipv4, unassigned

NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def amount(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def price_for(prices, loc):
    for p in prices or []:
        if p.get("location") == loc:
            return amount((p.get("price_monthly") or {}).get("gross"))
    return None


def money(n, currency):
    return "نامشخص" if n is None else f"{n:.2f} {currency}"


def create_quote(t, p, loc):
    return (p["currency"], price_for(t.get("prices"), loc),
            next((price_for(x.get("prices"), loc) for x in p.get("primary_ips", [])
                  if x.get("type") == "ipv4"), None),
            next((price_for(x.get("prices"), loc) for x in p.get("primary_ips", [])
                  if x.get("type") == "ipv6"), None))


def by_id(items, rid):
    for item in items:
        if item.get("id") == rid:
            return item
    raise APIError("گزینه دیگر در API هتزنر موجود نیست؛ دوباره انتخاب کنید.")


def available_type(t, loc):
    locations = t.get("locations")
    if locations is not None:
        for entry in locations:
            if not isinstance(entry, dict):
                continue
            if (entry.get("name") or entry.get("location")) == loc:
                if entry.get("available") is False:
                    return False
                dep = entry.get("deprecation") or {}
                cutoff = dep.get("unavailable_after")
                if cutoff:
                    try:
                        when = datetime.fromisoformat(cutoff.replace("Z", "+00:00"))
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        if when <= datetime.now(timezone.utc):
                            return False
                    except (ValueError, TypeError):
                        return False
                return True
        return False
    # Older response shape: pricing indicates supported location, not availability.
    return price_for(t.get("prices"), loc) is not None and not t.get("deprecated")


def compatible_image(i, arch, disk=None):
    if i.get("type") not in ("system", "snapshot") or i.get("status") != "available":
        return False
    if not arch or i.get("architecture") != arch:
        return False
    if i.get("deprecated") or i.get("deleted"):
        return False
    size = i.get("disk_size")
    return disk is None or size is None or size <= disk


def compatible_resize(t, old, loc):
    return (t.get("id") != old.get("id")
            and t.get("architecture") == old.get("architecture")
            and available_type(t, loc)
            and all(isinstance(t.get(k), (int, float)) and isinstance(old.get(k), (int, float))
                    and t[k] >= old[k] for k in ("cores", "memory", "disk")))


def image_label(i):
    return ("📸 " if i.get("type") == "snapshot" else "🐧 ") + str(i.get("description") or i.get("name") or i["id"])[:90]


def plan_label(t, loc, currency):
    return f"{t['name']} | {t.get('cores','?')} CPU / {t.get('memory','?')} GB | {money(price_for(t.get('prices'), loc), currency)}"


TB_BYTES = 10 ** 12


def traffic_bytes(server, key):
    """Hetzner reports period counters in bytes; null is not zero."""
    value = server.get(key)
    return value if type(value) is int and value >= 0 else None


def tb(value):
    """Decimal TB, as used for Hetzner traffic quotas."""
    if value is None:
        return "نامشخص"
    n = Decimal(value) / TB_BYTES
    if 0 < n < Decimal("0.001"):
        return "کمتر از 0.001"
    return f"{n:.3f}".rstrip("0").rstrip(".")


def traffic_block(server, compact=False):
    used = traffic_bytes(server, "outgoing_traffic")
    quota = traffic_bytes(server, "included_traffic")
    incoming = traffic_bytes(server, "ingoing_traffic")
    used_text = tb(used)
    quota_text = tb(quota)
    lines = [f"📊 ترافیک خروجی: {used_text} / {quota_text} TB"]
    if used is not None and quota is not None:
        if quota > 0:
            percent = Decimal(used) * 100 / quota
            filled = min(10, used * 10 // quota)
            percent_text = "کمتر از 0.1" if 0 < percent < Decimal("0.1") else f"{percent:.1f}".rstrip("0").rstrip(".")
            lines.append("█" * filled + "░" * (10 - filled) + f"  {percent_text}%")
        else:
            lines.append("سهمیه رایگان گزارش‌شده: صفر؛ درصد قابل محاسبه نیست.")
        if used > quota:
            lines.append(f"⚠️ مصرف مازاد: {tb(used - quota)} TB")
            lines.append("باقی‌مانده: 0 TB")
        else:
            lines.append(f"باقی‌مانده: {tb(quota - used)} TB")
    else:
        lines.append("درصد و باقی‌مانده: نامشخص")
    if not compact:
        lines.append(f"ترافیک ورودی: {tb(incoming)} TB")
    return "\n".join(lines)


def primary_ids(s):
    return Hetzner.server_primary_ids(s)

def monthly_costs(c):
    p = c.pricing()
    currency = p["currency"]
    stypes = {t["id"]: t for t in p.get("server_types", [])}
    iptypes = {t["type"]: t for t in p.get("primary_ips", [])}
    groups = {"servers": [], "ips": []}
    for s in c.servers():
        t = s.get("server_type") or {}
        rates = stypes.get(t.get("id"), t).get("prices")
        groups["servers"].append((s["name"], price_for(rates, location(s))))
    for ip in c.ips():
        rates = iptypes.get(ip.get("type"), {}).get("prices")
        state = "آزاد" if unassigned(ip) else "متصل/نامشخص"
        groups["ips"].append((ip["ip"] + " • " + state, price_for(rates, location(ip))))
    return currency, groups


class ExtraMenus:
    """Mixin for the existing bot, using its one-time confirmation mechanism."""

    def create_menu(self, page=0):
        c = self.cloud()
        items = sorted(c.locations(), key=lambda l: l["name"])
        rows = self.pages(items, page,
            lambda l: self.button(f"{l['name']} | {l.get('city','')}", self.create_types, l["name"], 0),
            self.create_menu, [[self.button("🔙 منوی اصلی", self.main)]])
        self.send("🆕 ساخت سرور جدید\n۱. لوکیشن را انتخاب کنید.", rows)

    def create_types(self, loc, page):
        c = self.cloud()
        currency = c.pricing()["currency"]
        items = sorted([t for t in c.server_types() if available_type(t, loc)],
                       key=lambda t: (price_for(t.get("prices"), loc) is None,
                                      price_for(t.get("prices"), loc) or Decimal(0), t["name"]))
        self.send(f"📦 پلن‌های {loc} • {len(items)} مورد\n۲. پلن را انتخاب کنید. قیمت ماهانه با مالیات؛ جدا از IP.",
            self.pages(items, page,
                lambda t: self.button(plan_label(t, loc, currency), self.create_images, loc, t["id"], 0),
                lambda p: self.create_types(loc, p),
                [[self.button("🔙 لوکیشن‌ها", self.create_menu, 0)]]))

    def create_images(self, loc, tid, page):
        c = self.cloud()
        t = c.server_type(tid)
        if not available_type(t, loc):
            raise APIError("پلن در این لوکیشن در دسترس نیست.")
        items = [i for i in c.images() if compatible_image(i, t.get("architecture"), t.get("disk"))]
        items.sort(key=lambda i: (i["type"] != "system", image_label(i)))
        self.send("💿 ۳. سیستم‌عامل یا Snapshot را انتخاب کنید.",
            self.pages(items, page,
                lambda i: self.button(image_label(i), self.create_ssh, loc, tid, i["id"], 0),
                lambda p: self.create_images(loc, tid, p),
                [[self.button("🔙 انتخاب پلن", self.create_types, loc, 0)]]))

    def create_ssh(self, loc, tid, iid, page):
        keys = self.cloud().ssh_keys()
        self.send("🔑 ۴. یکی از کلیدهای SSH ذخیره‌شده در هتزنر را انتخاب کنید یا با رمز Root ادامه دهید.\n"
                  "رمز تولیدشده توسط هتزنر در چت خصوصی ارسال می‌شود؛ چت ربات رمزنگاری سرتاسری ندارد.",
            self.pages(keys, page,
                lambda k: self.button(k["name"], self.create_name, loc, tid, iid, k["id"]),
                lambda p: self.create_ssh(loc, tid, iid, p),
                [[self.button("🔐 بدون کلید SSH / رمز Root", self.create_name, loc, tid, iid, None)],
                 [self.button("🔙 انتخاب سیستم‌عامل", self.create_images, loc, tid, 0)]]))

    def create_name(self, loc, tid, iid, kid):
        self.text_handler = (self.receive_server_name, (loc, tid, iid, kid))
        self.send("✏️ ۵. نام سرور را ارسال کنید (حروف انگلیسی، عدد، خط تیره؛ ۱ تا ۶۳ کاراکتر).\n"
                  "مثال: eco-2",
                  [[self.button("❌ لغو", self.main)]])

    def receive_server_name(self, name, loc, tid, iid, kid):
        if not NAME.fullmatch(name):
            self.send("❌ نام نامعتبر است؛ دوباره نام سرور را وارد کنید.", [[self.button("❌ لغو", self.main)]])
            self.text_handler = (self.receive_server_name, (loc, tid, iid, kid))
            return
        c = self.cloud()
        if any(s["name"].lower() == name.lower() for s in c.servers()):
            self.send("❌ این نام در پروژه وجود دارد؛ نام دیگری وارد کنید.")
            self.text_handler = (self.receive_server_name, (loc, tid, iid, kid))
            return
        t, i, p = self.create_validate(c, loc, tid, iid, kid)
        quote = create_quote(t, p, loc)
        curr, server_price, ip_price, v6_price = quote
        total = None if any(x is None for x in (server_price, ip_price, v6_price)) else server_price + ip_price + v6_price
        self.send(f"🆕 تأیید ساخت سرور\nنام: {name}\nلوکیشن: {loc}\n"
                  f"پلن: {t['name']} • {t['cores']} CPU • {t['memory']} GB RAM • {t['disk']} GB دیسک\n"
                  f"سیستم‌عامل: {image_label(i)}\n"
                  f"SSH: {'کلید انتخابی' if kid is not None else 'رمز Root در تلگرام'}\n"
                  f"IPv4 و IPv6 فعال\nهزینه ماهانه سرور: {money(server_price,curr)}\n"
                  f"IPv4: {money(ip_price,curr)} | IPv6: {money(v6_price,curr)}\n"
                  f"جمع تقریبی ماه کامل: {money(total,curr)}\n"
                  "با تأیید، سرور پولی ساخته می‌شود.",
                  [[self.button("✅ ساخت سرور", self.do_create, name, loc, tid, iid, kid, quote, once=True)],
                   [self.button("❌ انصراف", self.main)]])

    @staticmethod
    def create_validate(c, loc, tid, iid, kid):
        t = c.server_type(tid)
        i = c.image(iid)
        if not available_type(t, loc) or not compatible_image(i, t.get("architecture"), t.get("disk")):
            raise APIError("پلن یا سیستم‌عامل دیگر سازگار یا در دسترس نیست.")
        if kid is not None:
            by_id(c.ssh_keys(), kid)
        return t, i, c.pricing()

    def password_notice(self, name, password):
        if password:
            try:
                self.send(f"🔑 رمز Root سرور {name}\n\n{password}\n\n"
                          "رمز را در جای امن نگه دارید، بعد پیام را دستی حذف کنید. رمز در ربات ذخیره نمی‌شود.")
            except APIError:
                self.progress("⚠️ ارسال رمز Root ناموفق بود. از گزینه Reset Password استفاده کنید.")

    def do_create(self, name, loc, tid, iid, kid, quote):
        c = self.cloud()
        if not NAME.fullmatch(name) or any(s["name"].lower() == name.lower() for s in c.servers()):
            raise APIError("نام سرور نامعتبر یا تکراری است.")
        t, _, p = self.create_validate(c, loc, tid, iid, kid)
        if create_quote(t, p, loc) != quote:
            self.send("⚠️ قیمت تغییر کرده است؛ مبلغ جدید را دوباره تأیید کنید.")
            self.receive_server_name(name, loc, tid, iid, kid)
            return
        self.progress("⏳ در حال ساخت سرور؛ درخواست صرفاً یک بار ارسال می‌شود…")
        result = c.create_server(name, loc, tid, iid, kid)
        sid = result["server"]["id"]
        self.password_notice(name, result.get("root_password"))
        c.finish_creation(result)
        server = c.server(sid)
        note = ""
        try:
            c.preserve_primary_ips(server)
        except APIError:
            note = "\n⚠️ تنظیم حفظ IP هنگام حذف سرور تأیید نشد؛ وضعیت IPها را بررسی کنید."
        self.send(f"✅ سرور {name} ساخته شد.{note}\nIPv4: {ipv4(server).get('ip') or 'ندارد'}",
                  [[self.button("🖥 مدیریت سرور", self.server_menu, sid)],
                   [self.button("🔙 لیست سرورها", self.servers, 0)]])

    def rebuild_images(self, sid, page):
        c = self.cloud()
        s = c.server(sid)
        if (s.get("protection") or {}).get("rebuild"):
            raise APIError("محافظت Rebuild در هتزنر فعال است.")
        t = s.get("server_type") or {}
        items = [i for i in c.images() if compatible_image(i, t.get("architecture"), t.get("disk"))]
        items.sort(key=lambda i: (i["type"] != "system", image_label(i)))
        self.send(f"💿 Rebuild سرور {s['name']}\nسیستم‌عامل یا Snapshot را انتخاب کنید.",
                  self.pages(items, page, lambda i: self.button(image_label(i), self.confirm_rebuild, sid, i["id"]),
                      lambda p: self.rebuild_images(sid, p),
                      [[self.button("🔙 مدیریت سرور", self.server_menu, sid)]]))

    def confirm_rebuild(self, sid, iid):
        c = self.cloud()
        s = c.server(sid)
        t = s.get("server_type") or {}
        i = c.image(iid)
        if not compatible_image(i, t.get("architecture"), t.get("disk")) or (s.get("protection") or {}).get("rebuild"):
            raise APIError("Rebuild با این تصویر مجاز نیست.")
        self.send(f"⚠️ نصب مجدد سرور {s['name']}\nIPv4: {ipv4(s).get('ip') or 'ندارد'}\n"
                  f"تصویر: {image_label(i)}\n\nتمام داده‌های دیسک اصلی پاک یا با تصویر انتخابی جایگزین می‌شوند. "
                  "IP متصل حفظ می‌شود. در صورت تولید رمز Root جدید، در همین چت ارسال می‌شود.\n"
                  "آیا مطمئن هستید؟",
                  [[self.button("✅ تأیید و اجرا", self.do_rebuild, sid, iid, s["name"], once=True)],
                   [self.button("❌ انصراف", self.server_menu, sid)]])

    def do_rebuild(self, sid, iid, expected_name):
        c = self.cloud()
        s = c.server(sid)
        t = s.get("server_type") or {}
        if s["name"] != expected_name or (s.get("protection") or {}).get("rebuild") or not compatible_image(
                c.image(iid), t.get("architecture"), t.get("disk")):
            raise APIError("مشخصات سرور یا تصویر تغییر کرده است.")
        self.progress("⏳ در حال Rebuild؛ داده‌های دیسک اصلی جایگزین می‌شوند…")
        result = c.rebuild(sid, iid)
        self.password_notice(s["name"], result.get("root_password"))
        c.require_action(result, timeout=600)
        self.send("✅ Rebuild در API هتزنر کامل شد؛ وضعیت و ورود به سیستم را بررسی کنید.",
                  [[self.button("🖥 مدیریت سرور", self.server_menu, sid)]])

    def confirm_snapshot(self, sid):
        c = self.cloud()
        s = c.server(sid)
        p = c.pricing()
        rate = amount((p.get("image", {}).get("price_per_gb_month") or {}).get("gross"))
        self.send(f"📸 ساخت Snapshot از {s['name']}\nهزینه هر GB در ماه: {money(rate,p['currency'])}\n"
                  "برای سازگاری داده‌ها، اگر سرور روشن باشد، ایمن خاموش می‌شود؛ پس از تکمیل Snapshot دوباره روشن خواهد شد. "
                  "حجم نهایی و هزینه با اندازه Snapshot مشخص می‌شود. Volumeهای جداگانه شامل Snapshot نیستند.",
                  [[self.button("✅ ساخت Snapshot", self.do_snapshot, sid, s["name"], once=True)],
                   [self.button("❌ انصراف", self.server_menu, sid)]])

    def do_snapshot(self, sid, expected_name):
        c = self.cloud()
        s = c.server(sid)
        if s["name"] != expected_name or s["status"] not in ("running", "off"):
            raise APIError("وضعیت سرور تغییر کرده است.")
        was_on = s["status"] == "running"
        self.progress("⏳ ساخت Snapshot؛ سرور در صورت نیاز خاموش می‌شود…")
        if was_on:
            c.shutdown(sid)
        try:
            result = c.snapshot(sid, "Snapshot " + s["name"] + " " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
            c.require_action(result, timeout=900)
            if was_on:
                c.poweron(sid)
        except APIError as exc:
            self.send(f"⚠️ وضعیت Snapshot یا روشن شدن قطعی نیست: {exc}\n"
                      "ممکن است سرور خاموش مانده باشد. وضعیت را بررسی کنید؛ درخواست را کورکورانه تکرار نکنید.",
                      [[self.button("🖥 بررسی سرور", self.server_menu, sid)]])
            return
        img = c.image(result["image"]["id"])
        self.send(f"✅ Snapshot ساخته شد.\nشناسه: {img['id']}\nحجم: {img.get('image_size') or 'نامشخص'} GB",
                  [[self.button("🖥 مدیریت سرور", self.server_menu, sid)]])

    def confirm_reset_password(self, sid):
        s = self.cloud().server(sid)
        self.send(f"⚠️ بازنشانی رمز Root سرور {s['name']}؟\nرمز جدید در چت خصوصی ربات نمایش داده خواهد شد. "
                  "SSH Key را حذف نمی‌کنیم؛ امکان ورود با رمز به تنظیمات سیستم‌عامل وابسته است.",
                  [[self.button("✅ تأیید", self.do_reset_password, sid, s["name"], once=True)],
                   [self.button("❌ انصراف", self.server_menu, sid)]])

    def do_reset_password(self, sid, expected_name):
        c = self.cloud()
        s = c.server(sid)
        if s["name"] != expected_name:
            raise APIError("نام سرور تغییر کرده است.")
        result = c.reset_password(sid)
        self.password_notice(s["name"], result.get("root_password"))
        if result.get("action"):
            c.require_action(result, timeout=120)
        if not result.get("root_password"):
            raise APIError("هتزنر رمزی برنگرداند؛ وضعیت را در پنل بررسی کنید.")
        self.send("✅ درخواست بازنشانی رمز اجرا شد.",
                  [[self.button("🖥 مدیریت سرور", self.server_menu, sid)]])

    def resize_types(self, sid, page):
        c = self.cloud()
        s = c.server(sid)
        old = s.get("server_type") or {}
        loc = location(s)
        currency = c.pricing()["currency"]
        choices = [t for t in c.server_types() if compatible_resize(t, old, loc)]
        choices.sort(key=lambda t: (price_for(t.get("prices"), loc) is None,
                                    price_for(t.get("prices"), loc) or Decimal(0), t["name"]))
        self.send(f"⬆️ ارتقای {s['name']} • پلن فعلی {old.get('name','?')}\n"
                  "فقط پلن‌های سازگار با معماری و حداقل منابع فعلی نمایش داده می‌شوند.",
                  self.pages(choices, page,
                    lambda t: self.button(plan_label(t, loc, currency), self.resize_disk, sid, t["id"]),
                    lambda p: self.resize_types(sid, p),
                    [[self.button("🔙 مدیریت سرور", self.server_menu, sid)]]))

    def resize_disk(self, sid, tid):
        c = self.cloud()
        s = c.server(sid)
        t = c.server_type(tid)
        old = s.get("server_type") or {}
        if not compatible_resize(t, old, location(s)):
            raise APIError("این پلن سازگار نیست.")
        rows = [[self.button("فقط CPU/RAM • دیسک ثابت", self.confirm_resize, sid, tid, False)]]
        if t["disk"] > old["disk"]:
            rows.append([self.button("CPU/RAM + افزایش دیسک", self.confirm_resize, sid, tid, True)])
        rows.append([self.button("🔙 پلن‌ها", self.resize_types, sid, 0)])
        self.send(f"📦 {old['name']} → {t['name']}\nافزایش دیسک برگشت‌پذیر نیست؛ "
                  "اگر نیاز ندارید، دیسک را ثابت نگه دارید.", rows)

    def confirm_resize(self, sid, tid, disk):
        c = self.cloud()
        s = c.server(sid)
        old = s.get("server_type") or {}
        t = c.server_type(tid)
        loc = location(s)
        if not compatible_resize(t, old, loc):
            raise APIError("پلن ناسازگار است.")
        p = c.pricing()
        self.send(f"⚠️ تغییر پلن {s['name']}\n{old['name']} → {t['name']}\n"
                  f"CPU: {t['cores']} • RAM: {t['memory']} GB\n"
                  f"دیسک: {'افزایش دائم به ' + str(t['disk']) + ' GB' if disk else 'بدون تغییر'}\n"
                  f"قیمت ماهانه پلن جدید: {money(price_for(t.get('prices'),loc),p['currency'])}\n"
                  "سرور در صورت روشن بودن موقتاً ایمن خاموش و پس از موفقیت دوباره روشن می‌شود.",
                  [[self.button("✅ تأیید ارتقا", self.do_resize, sid, tid, disk, old["id"], s["name"], once=True)],
                   [self.button("❌ انصراف", self.server_menu, sid)]])

    def do_resize(self, sid, tid, disk, oid, name):
        c = self.cloud()
        s = c.server(sid)
        old = s.get("server_type") or {}
        t = c.server_type(tid)
        if s["name"] != name or old.get("id") != oid or not compatible_resize(t, old, location(s)):
            raise APIError("پلن یا سرور تغییر کرده است.")
        if s["status"] not in ("running", "off"):
            raise APIError("سرور در وضعیت مناسب نیست.")
        was_on = s["status"] == "running"
        self.progress("⏳ در حال تغییر پلن…")
        if was_on:
            c.shutdown(sid)
        try:
            c.resize(sid, tid, disk)
            if (c.server(sid).get("server_type") or {}).get("id") != tid:
                raise APIError("پلن جدید تأیید نشد.")
            if was_on:
                c.poweron(sid)
        except APIError as exc:
            self.send(f"⚠️ وضعیت Resize یا روشن شدن قطعی نیست: {exc}\n"
                      "ممکن است سرور خاموش مانده باشد. ابتدا وضعیت را بررسی کنید.",
                      [[self.button("🖥 بررسی سرور", self.server_menu, sid)]])
            return
        self.send("✅ پلن سرور تغییر کرد.", [[self.button("🖥 مدیریت سرور", self.server_menu, sid)]])

    def confirm_delete_server(self, sid):
        c = self.cloud()
        s = c.server(sid)
        if (s.get("protection") or {}).get("delete"):
            raise APIError("محافظت حذف سرور در هتزنر فعال است.")
        ips = primary_ids(s)
        self.send(f"⚠️ حذف دائمی سرور {s['name']}\nIPv4: {ipv4(s).get('ip') or 'ندارد'}\n\n"
                  "تمام داده‌های دیسک اصلی و Backupهای وابسته از بین می‌روند. Snapshot مستقل حفظ می‌شود. "
                  "Primary IPهای متصل حفظ می‌شوند و تا حذف دستی ممکن است هزینه داشته باشند.\n"
                  "آیا مطمئن هستید؟",
                  [[self.button("🗑 تأیید حذف سرور", self.do_delete_server, sid, s["name"], ips, once=True)],
                   [self.button("❌ انصراف", self.server_menu, sid)]])

    def do_delete_server(self, sid, name, expected_ips):
        c = self.cloud()
        s = c.server(sid)
        if s["name"] != name or primary_ids(s) != expected_ips:
            raise APIError("نام یا IPهای سرور تغییر کرده است؛ دوباره تأیید کنید.")
        self.progress("⏳ ابتدا از حفظ IPها اطمینان حاصل می‌شود…")
        c.delete_server_keep_ips(sid, name, expected_ips)
        self.send(f"✅ سرور {name} حذف شد. Primary IPها حذف نشده‌اند.",
                  [[self.button("🌐 IPهای بلااستفاده", self.unused, 0)],
                   [self.button("🔙 منوی اصلی", self.main)]])

    def traffic(self, page=0):
        items = sorted(self.cloud().servers(), key=lambda s: s.get("name", "").lower())
        page = max(0, min(page, max(0, (len(items) - 1) // 8)))
        selected = items[page * 8:(page + 1) * 8]
        details = "\n\n".join(
            f"🖥 {server['name']}\n{traffic_block(server, compact=True)}"
            for server in selected
        ) or "سروری در این پروژه وجود ندارد."
        rows = self.pages(items, page,
            lambda s: self.button("🖥 " + s["name"], self.server_menu, s["id"]),
            self.traffic,
            [[self.button("🔄 بروزرسانی ترافیک", self.traffic, page)],
             [self.button("🔙 منوی اصلی", self.main)]])
        self.send(f"📊 مصرف ترافیک سرورها ({len(items)})\n"
                  f"دوره جاری هتزنر • صفحه {page + 1} از {max(1, (len(items) + 7) // 8)}\n"
                  "مبنای سهمیه، ترافیک خروجی گزارش‌شده توسط هتزنر است.\n"
                  "━━━━━━━━━━━━━━\n" + details, rows)

    def costs(self, page=0):
        currency, groups = monthly_costs(self.cloud())
        s_prices = groups["servers"]
        i_prices = groups["ips"]
        values = [value for _, value in s_prices + i_prices]
        subtotal = sum((x for x in values if x is not None), Decimal(0))
        missing = sum(x is None for x in values)
        items = [("🖥 " + name, v) for name, v in s_prices] + [("🌐 " + name, v) for name, v in i_prices]
        page = max(0, min(page, max(0, (len(items)-1)//8)))
        detail = "\n".join(f"{name}: {money(value,currency)}" for name,value in items[page*8:(page+1)*8])
        moves = []
        if page:
            moves.append(self.button("⬅️ قبلی", self.costs, page-1))
        if (page+1)*8 < len(items):
            moves.append(self.button("بعدی ➡️", self.costs, page+1))
        rows = ([moves] if moves else []) + [[self.button("🔄 بروزرسانی", self.costs, page)],
                                            [self.button("🔙 منوی اصلی", self.main)]]
        self.send(f"💶 برآورد هزینه یک ماه کامل\n{len(s_prices)} سرور • {len(i_prices)} Primary IP\n"
                  f"جمع {'اقلام دارای قیمت' if missing else 'ماهانه'}: {money(subtotal,currency)}\n"
                  + (f"⚠️ {missing} مورد قیمت نامشخص دارد.\n" if missing else "")
                  + "\n" + detail + "\n\nقیمت ناخالص API؛ فاکتور واقعی نیست. "
                  "Snapshot، Backup، Volume، Floating IP، ترافیک اضافه و سایر هزینه‌ها محاسبه نشده‌اند. "
                  "خاموش بودن سرور به معنی توقف هزینه نیست.", rows)
