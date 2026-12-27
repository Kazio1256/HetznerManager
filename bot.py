#!/usr/bin/env python3
"""Private Telegram Hetzner manager. One config file, no database or history."""
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
import time

from extras import ExtraMenus, traffic_block
from hetzner import APIError, Hetzner, Manager, SwapError, http_json, ipv4, ipv4_id, location, unassigned

BOT_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]{20,100}")
CLOUD_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,200}")
PAGE_SIZE = 8
CONFIG = Path("/etc/hetzner-manager/config.json")
STATUS = {"running": "🟢 روشن", "off": "🔴 خاموش",
          "starting": "🟡 در حال روشن شدن", "stopping": "🟡 در حال خاموش شدن"}


def save_config(path, config):
    """Atomic replacement, private mode even while writing."""
    path = Path(path)
    fd, temp = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump(config, file, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def load_config(path):
    path = Path(path)
    if path.stat().st_mode & 0o077:
        raise APIError("فایل تنظیمات باید مجوز 600 داشته باشد.")
    config = json.loads(path.read_text(encoding="utf-8"))
    if not BOT_TOKEN.fullmatch(config.get("telegram_token", "")):
        raise APIError("توکن ربات در فایل تنظیمات نامعتبر است.")
    if not isinstance(config.get("owner_id"), int) or config["owner_id"] <= 0:
        raise APIError("آیدی عددی مدیر نامعتبر است.")
    token = config.get("hetzner_token", "")
    if token and not CLOUD_TOKEN.fullmatch(token):
        raise APIError("توکن هتزنر نامعتبر است.")
    return config


class Telegram:
    def __init__(self, token):
        self.token = token

    def request(self, method, data=None, timeout=25):
        result = http_json(
            "https://api.telegram.org/bot" + self.token + "/" + method,
            "POST", data or {}, timeout=timeout,
        )
        if not result.get("ok"):
            raise APIError("درخواست تلگرام ناموفق بود.")
        return result["result"]

    def send(self, chat, text, rows=None):
        data = {"chat_id": chat, "text": text}
        if rows:
            data["reply_markup"] = {"inline_keyboard": rows}
        return self.request("sendMessage", data)

    def ack(self, callback, text=None):
        data = {"callback_query_id": callback}
        if text:
            data["text"] = text
        try:
            self.request("answerCallbackQuery", data)
        except APIError:
            pass

    def delete_message(self, chat, mid):
        try:
            self.request("deleteMessage", {"chat_id": chat, "message_id": mid})
            return True
        except APIError:
            return False

    def updates(self, offset):
        data = {"timeout": 20, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            data["offset"] = offset
        return self.request("getUpdates", data, timeout=32)


class Bot(ExtraMenus):
    def __init__(self, config, path, telegram=None, cloud_factory=Hetzner):
        self.config = config
        self.path = Path(path)
        self.owner = config["owner_id"]
        self.tg = telegram or Telegram(config["telegram_token"])
        self.cloud_factory = cloud_factory
        self.buttons = {}  # In-memory only; invalid after restart or token change.
        self.await_token = False
        self.text_handler = None
        self.stop = False

    def cloud(self):
        token = self.config.get("hetzner_token")
        if not token:
            raise APIError("ابتدا API هتزنر را در تنظیمات ثبت کنید.")
        return self.cloud_factory(token)

    def button(self, label, fn, *args, once=False):
        now = time.monotonic()
        # Keep current menus useful, but bound memory and expire old confirmations.
        self.buttons = {k: v for k, v in self.buttons.items() if v[0] > now}
        if len(self.buttons) >= 3000:
            self.buttons.pop(next(iter(self.buttons)))
        key = secrets.token_urlsafe(12)
        self.buttons[key] = (now + (600 if once else 86400), fn, args, once)
        return {"text": label, "callback_data": key}

    def send(self, text, rows=None):
        self.tg.send(self.owner, text, rows)

    def progress(self, text):
        # A transient Telegram failure must not stop an IP operation.
        try:
            self.send(text)
        except APIError:
            pass

    def clear_confirmations(self):
        self.buttons = {k: v for k, v in self.buttons.items() if not v[3]}

    def main(self):
        self.clear_confirmations()
        self.await_token = False
        self.text_handler = None
        self.send(
            "🖥 HETZNER MANAGER\n\n"
            + ("🟢 API هتزنر تنظیم شده است." if self.config.get("hetzner_token")
               else "⚙️ ابتدا API هتزنر را از تنظیمات وارد کنید."),
            [[self.button("🖥 مدیریت سرورها", self.servers, 0)],
             [self.button("🆕 ساخت سرور جدید", self.create_menu, 0)],
             [self.button("🌐 IPهای بلااستفاده", self.unused, 0)],
             [self.button("📊 مصرف ترافیک سرورها", self.traffic, 0)],
             [self.button("💶 هزینه ماهانه", self.costs, 0)],
             [self.button("⚙️ تنظیمات", self.settings)]],
        )

    def settings(self):
        self.await_token = False
        self.send(
            "⚙️ تنظیمات\n\n" + (
                "🟢 توکن هتزنر ثبت شده است." if self.config.get("hetzner_token")
                else "🔴 هنوز توکنی ثبت نشده است."
            ) + "\nتوکن فقط در فایل تنظیمات خصوصی سرور نگهداری می‌شود.",
            [[self.button("🔑 ثبت یا تغییر API هتزنر", self.ask_token)],
             [self.button("🔙 منوی اصلی", self.main)]],
        )

    def ask_token(self):
        self.await_token = True
        self.send(
            "🔑 توکن API پروژه Hetzner Cloud را با دسترسی Read & Write در همین چت خصوصی ارسال کنید.\n"
            "ربات تلاش می‌کند پیام حاوی توکن را پس از دریافت حذف کند. "
            "چت با ربات رمزنگاری سرتاسری ندارد.\n\nبرای لغو /cancel را بزنید.",
            [[self.button("❌ لغو", self.settings)]],
        )

    def receive_token(self, message):
        self.await_token = False
        token = (message.get("text") or "").strip()
        erased = self.tg.delete_message(self.owner, message["message_id"])
        if not erased:
            self.send("⚠️ پیام توکن خودکار حذف نشد؛ آن را دستی از چت پاک کنید.")
        if not CLOUD_TOKEN.fullmatch(token):
            self.send("❌ قالب توکن نامعتبر است؛ دوباره از تنظیمات اقدام کنید.")
            self.settings()
            return
        try:
            cloud = self.cloud_factory(token)
            # Read-only validation does not create resources or test write access.
            cloud.request("/servers?per_page=1")
            new_config = dict(self.config, hetzner_token=token)
            save_config(self.path, new_config)
        except (APIError, OSError):
            self.send("❌ اعتبارسنجی یا ذخیره توکن ناموفق بود؛ تنظیمات قبلی تغییر نکرد.")
            self.settings()
            return
        self.config = new_config
        self.buttons.clear()
        self.send("✅ توکن ثبت شد. دسترسی خواندن تأیید شد؛ برای عملیات سرور، توکن باید Read & Write باشد.")
        self.main()

    def pages(self, items, page, render, nav, end):
        page = max(0, min(page, max(0, (len(items) - 1) // PAGE_SIZE)))
        rows = [[render(item)] for item in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
        moves = []
        if page:
            moves.append(self.button("⬅️ قبلی", nav, page - 1))
        if (page + 1) * PAGE_SIZE < len(items):
            moves.append(self.button("بعدی ➡️", nav, page + 1))
        if moves:
            rows.append(moves)
        rows.extend(end)
        return rows

    def servers(self, page=0):
        items = sorted(self.cloud().servers(), key=lambda s: s.get("name", "").lower())
        rows = self.pages(
            items, page,
            lambda s: self.button(
                f"{'🟢' if s['status']=='running' else '🔴' if s['status']=='off' else '🟡'} {s['name']}",
                self.server_menu, s["id"]
            ),
            self.servers,
            [[self.button("🔄 بروزرسانی", self.servers, page)],
             [self.button("🔙 منوی اصلی", self.main)]],
        )
        self.send(f"🖥 سرورهای پروژه ({len(items)})\nسرور موردنظر را انتخاب کنید.", rows)

    def server_menu(self, sid):
        s = self.cloud().server(sid)
        state = s["status"]
        rows = []
        if state in ("running", "off"):
            if ipv4_id(s) is not None:
                rows.append([self.button("🔄 تعویض خودکار IPv4", self.confirm_swap, sid, None)])
            rows.append([self.button("↩️ اتصال / بازگردانی IP آزاد", self.eligible, sid, 0)])
            if state == "running":
                rows.append([self.button("🔴 خاموش کردن", self.confirm_power, sid, "shutdown"),
                             self.button("🔁 ری‌استارت", self.confirm_power, sid, "reboot")])
            else:
                rows.append([self.button("🟢 روشن کردن", self.confirm_power, sid, "poweron")])
        if state in ("running", "off"):
            rows.extend([[self.button("💿 Rebuild", self.rebuild_images, sid, 0),
                          self.button("📸 Snapshot", self.confirm_snapshot, sid)],
                         [self.button("🔑 Reset Password", self.confirm_reset_password, sid),
                          self.button("⬆️ Resize", self.resize_types, sid, 0)],
                         [self.button("🗑 حذف سرور", self.confirm_delete_server, sid)]])
        rows.extend([[self.button("🔄 بروزرسانی وضعیت", self.server_menu, sid)],
                     [self.button("🔙 لیست سرورها", self.servers, 0)]])
        self.send(
            f"🖥 {s['name']}\n━━━━━━━━━━━━━━\n"
            f"وضعیت: {STATUS.get(state, '🟡 ' + state)}\n"
            f"لوکیشن: {location(s) or 'نامشخص'}\n"
            f"پلن: {(s.get('server_type') or {}).get('name', 'نامشخص')}\n"
            f"IPv4: {ipv4(s).get('ip') or 'ندارد'}\n"
            f"شناسه سرور: {sid}\n━━━━━━━━━━━━━━\n"
            f"ترافیک دوره جاری هتزنر\n{traffic_block(s)}", rows,
        )

    def confirm_power(self, sid, mode):
        s = self.cloud().server(sid)
        labels = {"shutdown": "خاموش کردن ایمن", "poweron": "روشن کردن", "reboot": "ری‌استارت"}
        self.send(
            f"⚠️ {labels[mode]} سرور {s['name']}؟",
            [[self.button("✅ تأیید", self.do_power, sid, mode, once=True)],
             [self.button("❌ لغو", self.server_menu, sid)]],
        )

    def do_power(self, sid, mode):
        c = self.cloud()
        self.progress("⏳ در حال اجرای فرمان…")
        {"shutdown": c.shutdown, "poweron": c.poweron, "reboot": c.reboot}[mode](sid)
        self.send("✅ فرمان هتزنر انجام شد.")
        self.server_menu(sid)

    def eligible(self, sid, page):
        c = self.cloud()
        s = c.server(sid)
        loc = location(s)
        items = sorted(
            [x for x in c.ips() if x.get("type") == "ipv4" and unassigned(x)
             and loc and location(x) == loc], key=lambda x: x.get("ip", ""),
        )
        rows = self.pages(items, page,
                           lambda x: self.button(x["ip"], self.confirm_swap, sid, x["id"]),
                           lambda p: self.eligible(sid, p),
                           [[self.button("🔙 مدیریت سرور", self.server_menu, sid)]])
        self.send(f"🌐 IPهای آزاد در لوکیشن {loc or 'نامشخص'} ({len(items)})\n"
                  "برای اتصال یا بازگردانی IP قدیمی، آن را انتخاب کنید.", rows)

    def confirm_swap(self, sid, tid, expected_old=None, check_old=False):
        c = self.cloud()
        s = c.server(sid)
        oid = ipv4_id(s)
        if check_old and oid != expected_old:
            raise APIError("IP سرور تغییر کرده است؛ از منوی سرور دوباره اقدام کنید.")
        if tid is None:
            description = "یک IPv4 جدید (با هزینه هتزنر) در همان لوکیشن ایجاد می‌شود."
        else:
            ip = c.ip(tid)
            Manager.validate_target(ip, location(s))
            description = f"IP آزاد {ip['ip']} جایگزین IP فعلی می‌شود."
        self.send(
            f"⚠️ تغییر IPv4 سرور {s['name']}\n"
            f"IP فعلی: {ipv4(s).get('ip') or 'ندارد'}\n\n"
            f"{description}\nسرور موقتاً خاموش و دوباره روشن می‌شود.\n"
            "IP قبلی حذف نخواهد شد. آیا مطمئن هستید؟",
            [[self.button("✅ تأیید تغییر IP", self.do_swap, sid, oid, tid, once=True)],
             [self.button("❌ لغو", self.server_menu, sid)]],
        )

    def do_swap(self, sid, old_id, tid):
        c = self.cloud()
        try:
            s, old, target = Manager(c).change(sid, old_id, tid, self.progress)
        except SwapError as exc:
            text = f"⚠️ عملیات کامل نشد.\n{exc}\n\n{exc.recovery}"
            if exc.old:
                text += "\nIP قبلی: " + exc.old["ip"]
            if exc.target:
                text += "\nIP انتخابی: " + exc.target["ip"]
            elif exc.name:
                text += "\nنام درخواست IP جدید: " + exc.name + "\nلیست IPهای آزاد هتزنر را بررسی کنید."
            self.send(text, [[self.button("🖥 بررسی سرور", self.server_menu, sid)],
                             [self.button("🌐 IPهای بلااستفاده", self.unused, 0)]])
            return
        rows = []
        if old:
            rows += [[self.button("🗑 حذف دستی IP قبلی", self.confirm_delete, old["id"], old["ip"])],
                     [self.button("↩️ بازگردانی IP قبلی", self.confirm_swap, sid, old["id"], target["id"], True)]]
        rows.append([self.button("🔙 مدیریت سرور", self.server_menu, sid)])
        self.send(
            "✅ تغییر IPv4 انجام شد\n━━━━━━━━━━━━━━\n"
            f"🖥 سرور: {s['name']}\n🟢 وضعیت هتزنر: روشن\n"
            f"IP قبلی: {old['ip'] if old else 'نداشت'}\n"
            f"IP جدید: {target['ip']}\n━━━━━━━━━━━━━━\n"
            "IP قبلی (در صورت وجود) محفوظ است و هزینه دارد تا دستی حذف شود.\n"
            "روشن بودن سرور، سلامت تونل یا دسترسی از ایران را تضمین نمی‌کند.",
            rows,
        )

    def unused(self, page=0):
        items = sorted(
            [x for x in self.cloud().ips() if x.get("type") == "ipv4" and unassigned(x)],
            key=lambda x: x.get("ip", ""),
        )
        rows = self.pages(items, page,
                           lambda x: self.button(f"{x['ip']} | {location(x) or '?'}",
                                                 self.ip_menu, x["id"]),
                           self.unused,
                           [[self.button("🔄 بروزرسانی", self.unused, page)],
                            [self.button("🔙 منوی اصلی", self.main)]])
        self.send(f"🌐 IPv4های بلااستفاده ({len(items)})\n"
                  "این IPها به سرور متصل نیستند و ممکن است هزینه داشته باشند.", rows)

    def ip_menu(self, iid):
        ip = self.cloud().ip(iid)
        rows = []
        if (unassigned(ip) and ip.get("type") == "ipv4"
                and not (ip.get("protection") or {}).get("delete")):
            rows.append([self.button("🗑 حذف دستی IP", self.confirm_delete, iid, ip["ip"])])
        rows.append([self.button("🔙 IPهای بلااستفاده", self.unused, 0)])
        self.send(f"🌐 {ip['ip']}\nنام: {ip.get('name', '—')}\n"
                  f"لوکیشن: {location(ip) or 'نامشخص'}\n"
                  f"وضعیت: {'آزاد' if unassigned(ip) else 'متصل یا نامشخص'}", rows)

    def confirm_delete(self, iid, address):
        ip = self.cloud().ip(iid)
        if ip.get("ip") != address or ip.get("type") != "ipv4" or not unassigned(ip):
            raise APIError("IP دیگر آزاد نیست یا مشخصات آن تغییر کرده است.")
        if (ip.get("protection") or {}).get("delete"):
            raise APIError("حذف این IP در هتزنر محافظت شده است.")
        self.send(
            f"⚠️ حذف دائمی IPv4\n{address}\n\nبعد از حذف، بازیابی این آدرس تضمین‌شده نیست.\n"
            "آیا برای حذف مطمئن هستید؟",
            [[self.button("🗑 بله، برای همیشه حذف شود", self.do_delete, iid, address, once=True)],
             [self.button("❌ لغو", self.unused, 0)]],
        )

    def do_delete(self, iid, address):
        # The only deletion path; always invoked via a one-time confirmation.
        self.cloud().delete_unused(iid, address)
        self.send(f"✅ IP {address} حذف شد.",
                  [[self.button("🌐 IPهای بلااستفاده", self.unused, 0)],
                   [self.button("🔙 منوی اصلی", self.main)]])

    def authorized(self, sender, chat):
        return sender.get("id") == self.owner and chat.get("id") == self.owner and chat.get("type") == "private"

    def handle(self, update):
        cb = update.get("callback_query")
        if cb:
            chat = (cb.get("message") or {}).get("chat") or {}
            if not self.authorized(cb.get("from") or {}, chat):
                self.tg.ack(cb["id"], "دسترسی ندارید.")
                return
            key = cb.get("data") or ""
            entry = self.buttons.get(key)
            if not entry or entry[0] <= time.monotonic():
                self.tg.ack(cb["id"], "این دکمه منقضی شده. /start را بزنید.")
                return
            _, fn, args, once = entry
            self.clear_confirmations()
            self.tg.ack(cb["id"])
            self.await_token = False
            self.text_handler = None
            fn(*args)
            return
        msg = update.get("message") or {}
        if not self.authorized(msg.get("from") or {}, msg.get("chat") or {}):
            return
        text = (msg.get("text") or "").strip()
        if text and text.split(maxsplit=1)[0].split("@")[0] in ("/start", "/menu", "/cancel"):
            self.main()
        elif self.await_token and text:
            self.receive_token(msg)
        elif self.text_handler and text:
            fn, args = self.text_handler
            self.text_handler = None
            fn(text, *args)
        elif text:
            self.main()

    def run(self):
        offset = None
        while not self.stop:
            try:
                updates = self.tg.updates(offset)
                for update in updates:
                    if self.stop:
                        break
                    offset = update["update_id"] + 1
                    try:
                        self.handle(update)
                    except APIError as exc:
                        self.progress("⚠️ " + str(exc) + "\nبرای بازگشت /start را بزنید.")
                    except Exception:
                        self.progress("⚠️ خطای غیرمنتظره؛ وضعیت سرور را بررسی کنید و /start را بزنید.")
            except APIError:
                # Avoid logging request URLs or tokens.
                print("Telegram polling unavailable; retrying.", flush=True)
                time.sleep(5)


def setup(path):
    if path.exists():
        print("Existing config kept.")
        return
    token = getpass.getpass("Telegram bot token: ").strip()
    if not BOT_TOKEN.fullmatch(token):
        raise APIError("Invalid Telegram bot token format.")
    try:
        owner = int(input("Telegram numeric admin ID: ").strip())
    except ValueError:
        raise APIError("Invalid numeric admin ID.") from None
    if owner <= 0:
        raise APIError("Invalid numeric admin ID.")
    tg = Telegram(token)
    tg.request("getMe")
    if tg.request("getWebhookInfo").get("url"):
        raise APIError("This bot already has a webhook. Use a fresh BotFather bot.")
    save_config(path, {"telegram_token": token, "owner_id": owner, "hetzner_token": ""})
    print("Private configuration created. Set Hetzner API from Telegram > Settings.")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--setup":
        setup(CONFIG)
        return
    # Lock the directory itself; no lock file or database required.
    fd = os.open(CONFIG.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = load_config(CONFIG)
        bot = Bot(config, CONFIG)
        if bot.tg.request("getWebhookInfo").get("url"):
            raise APIError("Existing Telegram webhook; use a dedicated bot.")
        def stop(*_):
            bot.stop = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        bot.run()
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (APIError, OSError, ValueError):
        print("Startup/setup failed. Check private configuration, credentials and connectivity.", file=sys.stderr)
        sys.exit(1)
