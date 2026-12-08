"""Foydalanuvchi ma'lumotlari ombori (v8).

Asosiy ma'lumot xotirada (tez), yozuvlar esa fonda Upstash Redis (REST) bazasiga ketadi.
UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN berilmasa — faqat xotira (v7 kabi).
Baza ishlamay qolsa ham bot to'xtamaydi: xato logga yoziladi, xotira bilan davom etadi.
Buyruqlar soni kam bo'lishi uchun: foydalanuvchi har jarayon umri uchun 1 marta yuklanadi,
'faollik' kuniga 1 marta yoziladi.
"""
import asyncio
import collections
import datetime
import logging
import os
import time

log = logging.getLogger("store")
DAY = 86400


def _today():
    return datetime.date.today().isoformat()


def _pairs(flat):
    """HGETALL natijasi: ['k','v','k','v'] yoki dict -> dict."""
    if not flat:
        return {}
    if isinstance(flat, dict):
        return dict(flat)
    return dict(zip(flat[::2], flat[1::2]))


class Upstash:
    """Upstash Redis REST: har bir buyruq — JSON massiv, ko'p buyruq — /pipeline."""

    def __init__(self, url, token):
        self.url, self.token, self._c = url.rstrip("/"), token, None

    @classmethod
    def from_env(cls):
        url, token = os.getenv("UPSTASH_REDIS_REST_URL"), os.getenv("UPSTASH_REDIS_REST_TOKEN")
        return cls(url, token) if url and token else None

    async def pipe(self, cmds):
        import httpx

        if self._c is None:
            self._c = httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bearer {self.token}"})
        r = await self._c.post(self.url + "/pipeline", json=[[str(a) for a in c] for c in cmds])
        r.raise_for_status()
        return [x.get("result") for x in r.json()]


class Store:
    def __init__(self, backend=None, prefix=None):
        self.db = backend
        self.p = prefix if prefix is not None else os.getenv("STORE_PREFIX", "clooer:")
        self.users, self.profiles = {}, {}
        self.used_cache = {}          # (uid, kind, sana) -> son
        self.optout, self.blocked, self.loaded, self.vip = set(), set(), set(), set()
        self.made, self.rates = collections.Counter(), collections.Counter()
        self.started = datetime.datetime.now()
        self._tasks = set()
        self.fresh, self.ref_by = set(), {}          # yangi kirganlar; taklif qilgan odam
        self._contest, self._contest_ts, self._top = None, 0, (0, [])

    # ---------- fon yozuvi ----------
    def _bg(self, *cmds):
        if not self.db or not cmds:
            return
        t = asyncio.get_running_loop().create_task(self._run(list(cmds)))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _run(self, cmds):
        try:
            await self.db.pipe(cmds)
        except Exception as e:  # baza ishlamasa ham bot davom etadi
            log.warning("Baza yozuvi xatosi: %s", e)

    def k(self, *parts):
        return self.p + ":".join(str(x) for x in parts)

    # ---------- foydalanuvchi ----------
    async def seen(self, u):
        uid, today = u.id, _today()
        rec = self.users.setdefault(uid, {})
        rec["name"] = getattr(u, "full_name", "") or rec.get("name", "")
        rec["username"] = getattr(u, "username", None) or rec.get("username", "")
        rec["last"] = datetime.datetime.now()
        if uid not in self.loaded:
            self.loaded.add(uid)
            if self.db:
                try:
                    res = await self.db.pipe([
                        ("HGETALL", self.k("profile", uid)),
                        ("GET", self.k("use", "doc", uid, today)),
                        ("GET", self.k("use", "chat", uid, today)),
                        ("SISMEMBER", self.k("optout"), uid),
                        ("SISMEMBER", self.k("vip"), uid),
                        ("SISMEMBER", self.k("users"), uid),
                        ("GET", self.k("ref", "by", uid)),
                    ])
                    if res[0]:
                        self.profiles[uid] = _pairs(res[0])
                    self.used_cache[(uid, "doc", today)] = int(res[1] or 0)
                    self.used_cache[(uid, "chat", today)] = int(res[2] or 0)
                    if res[3]:
                        self.optout.add(uid)
                    if res[4]:
                        self.vip.add(uid)
                    if not res[5]:
                        self.fresh.add(uid)       # bazada yo'q edi: haqiqiy yangi foydalanuvchi
                    if res[6]:
                        self.ref_by[uid] = int(res[6])
                except Exception as e:
                    log.warning("Foydalanuvchini yuklab bo‘lmadi: %s", e)
        if rec.get("day") != today:
            rec["day"] = today
            self._bg(("SADD", self.k("users"), uid),
                     ("HSET", self.k("user", uid), "name", rec["name"], "username", rec["username"] or "",
                      "last", datetime.datetime.now().isoformat(timespec="seconds")),
                     ("SADD", self.k("active", today), uid),
                     ("EXPIRE", self.k("active", today), 3 * DAY))

    # ---------- kunlik limit ----------
    def used(self, uid, kind):
        return self.used_cache.get((uid, kind, _today()), 0)

    def add_used(self, uid, kind):
        key = (uid, kind, _today())
        self.used_cache[key] = self.used_cache.get(key, 0) + 1
        redis_key = self.k("use", kind, uid, key[2])
        self._bg(("INCR", redis_key), ("EXPIRE", redis_key, 2 * DAY))

    # ---------- profil ----------
    def profile(self, uid):
        return dict(self.profiles.get(uid, {}))

    def set_profile(self, uid, **kw):
        if not kw:
            return
        self.profiles.setdefault(uid, {}).update(kw)
        flat = [x for kv in kw.items() for x in kv]
        self._bg(("HSET", self.k("profile", uid), *flat), ("SADD", self.k("profiled"), uid))

    def clear_profile(self, uid):
        self.profiles.pop(uid, None)
        self._bg(("DEL", self.k("profile", uid)), ("SREM", self.k("profiled"), uid))

    def save_from_form(self, uid, keys, data):
        """Formadagi javoblarni profilga saqlaydi. O'zgargan kalitlar ro'yxatini qaytaradi."""
        prof = self.profiles.get(uid, {})
        new = {}
        for key in keys:
            v = (data.get(key) or "").strip()
            if v and v not in ("-", "—") and prof.get(key) != v:
                new[key] = v
        self.set_profile(uid, **new)
        return list(new)

    # ---------- limitsiz (VIP) foydalanuvchilar ----------
    @staticmethod
    def env_vip():
        return {int(x) for x in os.getenv("VIP_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()}

    def is_vip(self, uid):
        return uid in self.vip or uid in self.env_vip()

    def set_vip(self, uid, flag):
        (self.vip.add if flag else self.vip.discard)(uid)
        self._bg(("SADD" if flag else "SREM", self.k("vip"), uid))

    async def vip_list(self):
        ids = set(self.vip) | self.env_vip()
        if self.db:
            try:
                (res,) = await self.db.pipe([("SMEMBERS", self.k("vip"))])
                ids |= {int(x) for x in (res or [])}
            except Exception as e:
                log.warning("VIP ro‘yxatini olib bo‘lmadi: %s", e)
        return sorted(ids)

    # ---------- e'lonlar ----------
    def is_optout(self, uid):
        return uid in self.optout

    def set_optout(self, uid, flag):
        (self.optout.add if flag else self.optout.discard)(uid)
        self._bg(("SADD" if flag else "SREM", self.k("optout"), uid))

    def mark_blocked(self, uid):
        self.blocked.add(uid)
        self._bg(("SADD", self.k("blocked"), uid))

    async def broadcast_ids(self):
        """E'lon yuboriladigan foydalanuvchilar: hamma - bloklaganlar - voz kechganlar."""
        if self.db:
            try:
                users, blocked, opt = await self.db.pipe([
                    ("SMEMBERS", self.k("users")), ("SMEMBERS", self.k("blocked")), ("SMEMBERS", self.k("optout"))])
                ids = {int(x) for x in (users or [])}
                return sorted(ids - {int(x) for x in (blocked or [])} - {int(x) for x in (opt or [])}
                              - self.blocked - self.optout)
            except Exception as e:
                log.warning("Ro‘yxatni olib bo‘lmadi: %s", e)
        return sorted(set(self.users) - self.blocked - self.optout)

    # ---------- konkurs / referal ----------
    async def contest(self, force=False):
        if not self.db:
            return None
        now = time.time()
        if not force and now - self._contest_ts < 60:
            return self._contest
        try:
            (flat,) = await self.db.pipe([("HGETALL", self.k("contest"))])
            h = _pairs(flat)
            self._contest = ({"id": h["id"], "start": int(h["start"]), "end": int(h["end"]),
                              "prize": h.get("prize", "")} if h.get("id") else None)
            self._contest_ts = now
        except Exception as e:
            log.warning("Konkursni o‘qib bo‘lmadi: %s", e)
        return self._contest

    @staticmethod
    def contest_active(c):
        return bool(c) and c["start"] <= time.time() <= c["end"]

    async def start_contest(self, days, prize):
        now = int(time.time())
        c = {"id": str(now), "start": now, "end": now + int(days * DAY), "prize": prize}
        await self.db.pipe([("DEL", self.k("contest")),
                            ("HSET", self.k("contest"), "id", c["id"], "start", c["start"], "end", c["end"],
                             "prize", prize)])
        self._contest, self._contest_ts, self._top = c, time.time(), (0, [])
        return c

    async def stop_contest(self):
        c = await self.contest(True)
        if c:
            c["end"] = int(time.time())
            await self.db.pipe([("HSET", self.k("contest"), "end", c["end"])])
        return c

    async def ref_bind(self, uid, inviter):
        """Yangi foydalanuvchini taklif qilgan odamga bog'laydi (faqat birinchi marta, o'zini emas)."""
        if not self.db or uid not in self.fresh or inviter == uid:
            return False
        try:
            (exists,) = await self.db.pipe([("SISMEMBER", self.k("users"), inviter)])
            if not exists:
                return False
            (ok,) = await self.db.pipe([("SET", self.k("ref", "by", uid), inviter, "NX")])
        except Exception as e:
            log.warning("Taklifni bog‘lab bo‘lmadi: %s", e)
            return False
        if ok is None:
            return False
        self.ref_by[uid] = inviter
        return True

    async def ref_credit(self, uid):
        """Taklif qilingan odam 1 ta hujjat tayyorlaganda: taklif qilganga 1 ball. (inviter, jami) yoki None."""
        inv = self.ref_by.get(uid)
        if not inv or not self.db:
            return None
        c = await self.contest()
        if not self.contest_active(c):
            return None
        try:
            ok, banned = await self.db.pipe([("SET", self.k("ref", "ok", c["id"], uid), 1, "NX"),
                                             ("SISMEMBER", self.k("banned"), inv)])
            if ok is None or banned:
                return None
            _, _, score = await self.db.pipe([("SADD", self.k("ref", "kids", c["id"], inv), uid),
                                              ("ZINCRBY", self.k("lb", c["id"]), 1, inv),
                                              ("ZSCORE", self.k("lb", c["id"]), inv)])
            self._top = (0, [])
            return inv, int(float(score))
        except Exception as e:
            log.warning("Ball berib bo‘lmadi: %s", e)
            return None

    async def ref_me(self, uid):
        c = await self.contest()
        if not c:
            return 0, None
        sc, rk = await self.db.pipe([("ZSCORE", self.k("lb", c["id"]), uid), ("ZREVRANK", self.k("lb", c["id"]), uid)])
        return (int(float(sc)) if sc is not None else 0), (int(rk) + 1 if rk is not None else None)

    async def top(self, n=10, cache=True):
        """[(uid, ball, ism, username)] — eng ko'p taklif qilganlar."""
        c = await self.contest()
        if not c:
            return []
        if cache and n <= 10 and time.time() - self._top[0] < 60 and self._top[1]:
            return self._top[1][:n]
        (flat,) = await self.db.pipe([("ZREVRANGE", self.k("lb", c["id"]), 0, n - 1, "WITHSCORES")])
        pairs = [(int(flat[i]), int(float(flat[i + 1]))) for i in range(0, len(flat or []), 2)]
        names = await self.db.pipe([("HMGET", self.k("user", u), "name", "username") for u, _ in pairs]) if pairs else []
        out = [(u, sc, (nm or [None, None])[0] or "", (nm or [None, None])[1] or "") for (u, sc), nm in zip(pairs, names)]
        if n <= 10:
            self._top = (time.time(), out)
        return out

    async def ref_kids(self, inviter):
        c = await self.contest()
        if not c:
            return []
        (ids,) = await self.db.pipe([("SMEMBERS", self.k("ref", "kids", c["id"], inviter))])
        return sorted(int(x) for x in (ids or []))

    async def ref_ban(self, uid):
        c = await self.contest()
        cmds = [("SADD", self.k("banned"), uid)]
        if c:
            cmds.append(("ZREM", self.k("lb", c["id"]), uid))
        await self.db.pipe(cmds)
        self._top = (0, [])

    # ---------- statistika ----------
    def count(self, form):
        self.made[form] += 1
        self._bg(("HINCRBY", self.k("stats", "made"), form, 1))

    def rate(self, form, up):
        v = "up" if up else "down"
        self.rates[(form, v)] += 1
        self._bg(("HINCRBY", self.k("stats", "rate"), f"{form}:{v}", 1))

    async def stats_text(self):
        today = _today()
        made, rates = self.made, self.rates
        users, active, profiled, blocked, opt = (len(self.users), sum(
            1 for r in self.users.values() if r["last"].date() == datetime.date.today()),
            len(self.profiles), len(self.blocked), len(self.optout))
        where = "xotira (baza ulanmagan)"
        if self.db:
            try:
                r = await self.db.pipe([
                    ("SCARD", self.k("users")), ("SCARD", self.k("active", today)), ("SCARD", self.k("profiled")),
                    ("HGETALL", self.k("stats", "made")), ("HGETALL", self.k("stats", "rate")),
                    ("SCARD", self.k("blocked")), ("SCARD", self.k("optout"))])
                users, active, profiled, blocked, opt = (int(r[0] or 0), int(r[1] or 0), int(r[2] or 0),
                                                         int(r[5] or 0), int(r[6] or 0))
                made = collections.Counter({k: int(v) for k, v in _pairs(r[3]).items()})
                rates = collections.Counter()
                for k, v in _pairs(r[4]).items():
                    f, _, d = k.rpartition(":")
                    rates[(f, d)] = int(v)
                where = "Upstash Redis ✅"
            except Exception as e:
                log.warning("Statistika bazadan olinmadi: %s", e)
                where = "xotira (baza xatosi ⚠️)"
        lines = [f"📊 Statistika | Saqlash: {where}",
                 f"👥 Foydalanuvchilar: {users} (bugun faol: {active})",
                 f"👤 Profil saqlaganlar: {profiled}",
                 f"📢 E’lonni bloklagan/voz kechgan: {blocked}/{opt}"]
        if made:
            lines.append("📄 Tayyorlangan: " + ", ".join(f"{k} {v}" for k, v in made.most_common()))
        forms = sorted({f for f, _ in rates})
        if forms:
            lines.append("⭐ Baholar: " + ", ".join(
                f"{f} 👍{rates[(f, 'up')]}/👎{rates[(f, 'down')]}" for f in forms))
        return "\n".join(lines)


store = Store(Upstash.from_env())
