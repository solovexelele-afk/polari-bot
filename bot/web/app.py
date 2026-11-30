"""Сайт POLARI: главная и магазин ролей.

Работает в том же aiohttp-сервере, что и health-check бота. Вход — через Discord OAuth2.
Покупка не списывает деньги на сайте: она создаёт заказ и приватный тикет в Discord,
где сотрудник согласует и подтверждает оплату (как в магазине бота).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode, urlparse

import aiohttp
import jinja2
from aiohttp import web
from markupsafe import Markup, escape

from bot.data.content import CURRENCY, SHOP_BY_ID, SHOP_ITEMS
from bot.utils.helpers import parse_color
from config import settings

if TYPE_CHECKING:
    from bot.core import PolariBot

log = logging.getLogger("polari.web")
WEB_DIR = Path(__file__).resolve().parent
BANNERS = settings.banner_path.parent
SESSION_COOKIE = "polari_session"
SESSION_TTL = 14 * 86400
DISCORD_API = "https://discord.com/api/v10"
CDN = "https://cdn.discordapp.com/"


def nl2br(text: str) -> Markup:
    return Markup("<br>".join(escape(line) for line in str(text).split("\n")))


class Site:
    def __init__(self, bot: "PolariBot"):
        self.bot = bot
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "")
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "")
        self.site_url = (os.getenv("SITE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://localhost:8080").rstrip("/")
        secret = os.getenv("SESSION_SECRET")
        if not secret:
            log.warning("SESSION_SECRET не задан — входы на сайт будут сбрасываться при перезапуске.")
        self.secret = (secret or secrets.token_hex(32)).encode()
        self.invite = os.getenv("DISCORD_INVITE", "")
        self.env = jinja2.Environment(loader=jinja2.FileSystemLoader(WEB_DIR / "templates"),
                                      autoescape=jinja2.select_autoescape(["html"]))
        self.env.filters["nl2br"] = nl2br
        self.env.filters["date"] = lambda iso: (iso or "")[:16].replace("T", " ")
        # Discord CDN в РФ заблокирован — аватарки отдаём через наш сервер
        self.env.filters["av"] = lambda url: f"/img?u={quote(url, safe='')}" if url and url.startswith(CDN) else url
        self._img_cache: dict[str, tuple[bytes, str]] = {}

    # ------------------------------------------------------------------ сессии (подписанная cookie)
    def _sign(self, payload: bytes) -> str:
        return hmac.new(self.secret, payload, hashlib.sha256).hexdigest()

    def read_session(self, request: web.Request) -> dict:
        raw = request.cookies.get(SESSION_COOKIE)
        if not raw or "." not in raw:
            return {}
        data, sig = raw.rsplit(".", 1)
        try:
            payload = base64.urlsafe_b64decode(data.encode())
        except ValueError:
            return {}
        if not hmac.compare_digest(self._sign(payload), sig):
            return {}
        session = json.loads(payload)
        return session if session.get("exp", 0) > time.time() else {}

    def write_session(self, response: web.StreamResponse, session: dict) -> None:
        session["exp"] = int(time.time()) + SESSION_TTL
        payload = json.dumps(session, separators=(",", ":")).encode()
        value = base64.urlsafe_b64encode(payload).decode() + "." + self._sign(payload)
        response.set_cookie(SESSION_COOKIE, value, max_age=SESSION_TTL, httponly=True, samesite="Lax",
                            secure=self.site_url.startswith("https"))

    # ------------------------------------------------------------------ данные Discord
    @property
    def guild(self):
        if settings.guild_id:
            return self.bot.get_guild(settings.guild_id)
        return self.bot.guilds[0] if self.bot.guilds else None

    async def viewer(self, request: web.Request) -> dict | None:
        session = self.read_session(request)
        user = session.get("user")
        if not user:
            return None
        guild = self.guild
        member = guild.get_member(int(user["id"])) if guild else None
        user["member"] = member is not None
        user["staff"] = bool(member) and await self.bot.registry.can(member, "admin")
        user["csrf"] = session.get("csrf", "")
        return user

    async def render(self, request: web.Request, template: str, status: int = 200, **ctx) -> web.Response:
        guild = self.guild
        ctx.setdefault("user", await self.viewer(request))
        ctx.update(guild_name=guild.name if guild else "POLARI", members=guild.member_count if guild else 0,
                   in_voice=sum(len(c.members) for c in guild.voice_channels) if guild else 0,
                   invite=self.invite, path=request.path, currency=CURRENCY,
                   bot_ready=self.bot.is_ready())
        html = self.env.get_template(template).render(**ctx)
        return web.Response(text=html, content_type="text/html", status=status)

    async def message(self, request: web.Request, title: str, text: str, *,
                      status: int = 200, link: str | None = None, link_text: str = "Вернуться") -> web.Response:
        return await self.render(request, "message.html", status=status, title=title, text=text,
                                 link=link, link_text=link_text)

    async def require(self, request: web.Request, *, member: bool = True, staff: bool = False) -> dict:
        user = await self.viewer(request)
        if not user:
            back = request.path if request.method == "GET" else \
                (urlparse(request.headers.get("Referer", "")).path or "/")
            raise web.HTTPFound(f"/login?next={quote(back)}")
        if member and not user["member"]:
            raise web.HTTPForbidden(text="Сначала вступите на Discord-сервер POLARI.")
        if staff and not user["staff"]:
            raise web.HTTPForbidden(text="Доступно только администрации.")
        return user

    async def check_csrf(self, request: web.Request, user: dict) -> dict:
        form = await request.post()
        if not user.get("csrf") or not hmac.compare_digest(str(form.get("csrf", "")), user["csrf"]):
            raise web.HTTPForbidden(text="Сессия устарела, обновите страницу.")
        return dict(form)

    async def login(self, request: web.Request) -> web.Response:
        if not self.client_id and self.bot.user:
            self.client_id = str(self.bot.user.id)  # у бот-приложения ID клиента совпадает с ID бота
        if not (self.client_id and self.client_secret):
            return await self.message(request, "Вход пока недоступен",
                                      "Администратор ещё не настроил вход через Discord на сайте.")
        state = secrets.token_urlsafe(16)
        nxt = request.query.get("next", "/")
        params = {"client_id": self.client_id, "response_type": "code", "scope": "identify", "prompt": "none",
                  "redirect_uri": f"{self.site_url}/auth/callback", "state": state}
        response = web.HTTPFound("https://discord.com/oauth2/authorize?" + urlencode(params))
        session = self.read_session(request)
        session.update(state=state, next=nxt if nxt.startswith("/") else "/")
        self.write_session(response, session)
        return response

    async def callback(self, request: web.Request) -> web.Response:
        session = self.read_session(request)
        if not request.query.get("code") or request.query.get("state") != session.get("state"):
            return await self.message(request, "Вход не выполнен", "Ссылка входа устарела. Попробуйте ещё раз.",
                                      link="/login", link_text="Войти снова")
        data = {"client_id": self.client_id, "client_secret": self.client_secret, "grant_type": "authorization_code",
                "code": request.query["code"], "redirect_uri": f"{self.site_url}/auth/callback"}
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{DISCORD_API}/oauth2/token", data=data) as resp:
                token = await resp.json()
            if "access_token" not in token:
                log.warning("OAuth: обмен кода не удался: %s", token.get("error"))
                return await self.message(request, "Вход не выполнен", "Discord не подтвердил вход. Попробуйте ещё раз.",
                                          link="/login", link_text="Войти снова")
            async with http.get(f"{DISCORD_API}/users/@me",
                                headers={"Authorization": f"Bearer {token['access_token']}"}) as resp:
                me = await resp.json()
        avatar = (f"https://cdn.discordapp.com/avatars/{me['id']}/{me['avatar']}.png?size=128" if me.get("avatar")
                  else "https://cdn.discordapp.com/embed/avatars/0.png")
        response = web.HTTPFound(session.get("next", "/"))
        self.write_session(response, {"user": {"id": me["id"], "name": me.get("global_name") or me["username"],
                                               "avatar": avatar}, "csrf": secrets.token_urlsafe(24)})
        return response

    async def logout(self, request: web.Request) -> web.Response:
        response = web.HTTPFound("/")
        response.del_cookie(SESSION_COOKIE)
        return response

    # ------------------------------------------------------------------ POLARI
    async def index(self, request: web.Request) -> web.Response:
        return await self.render(request, "polari/index.html", items=SHOP_ITEMS[:3])

    async def shop(self, request: web.Request) -> web.Response:
        return await self.render(request, "polari/shop.html", items=SHOP_ITEMS)

    async def buy(self, request: web.Request) -> web.Response:
        user = await self.require(request)
        form = await self.check_csrf(request, user)
        item = SHOP_BY_ID.get(str(form.get("item_id", "")))
        if not item:
            return await self.message(request, "Товар не найден", "Обновите страницу магазина.",
                                      status=404)
        custom_name = custom_color = extra = None
        if item.custom:
            custom_name = str(form.get("custom_name", "")).strip()[:32]
            color = parse_color(str(form.get("custom_color", "")))
            if not custom_name or "@" in custom_name or color is None:
                return await self.message(request, "Проверьте данные", "Укажите название роли и цвет в формате #RRGGBB.", link=request.headers.get("Referer"))
            custom_color = f"{color:06X}"
        guild = self.guild
        member = guild.get_member(int(user["id"])) if guild else None
        shop = self.bot.get_cog("ShopCog")
        if not member or not shop:
            return await self.message(request, "Магазин недоступен", "Бот сейчас перезапускается, попробуйте позже.", status=503)
        from bot.cogs.shop import OrderError
        try:
            order_id, channel = await shop.place_order(member, item, custom_name, custom_color, extra, source="site")
        except OrderError as exc:
            return await self.message(request, "Заказ не создан", str(exc))
        return await self.render(request, "order.html", order_id=order_id, item=item,
                                 ticket_url=channel.jump_url)

    async def image_proxy(self, request: web.Request) -> web.Response:
        """Отдаёт аватарки Discord с нашего домена: у пользователей из РФ cdn.discordapp.com недоступен."""
        url = request.query.get("u", "")
        if not url.startswith(CDN) or ".." in url:
            raise web.HTTPNotFound()
        cached = self._img_cache.get(url)
        if cached is None:
            async with aiohttp.ClientSession() as http:
                async with http.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status != 200:
                        raise web.HTTPNotFound()
                    cached = (await resp.read(), resp.content_type or "image/png")
            if len(self._img_cache) > 300:
                self._img_cache.pop(next(iter(self._img_cache)))
            self._img_cache[url] = cached
        return web.Response(body=cached[0], content_type=cached[1], headers={"Cache-Control": "public, max-age=86400"})

    # ------------------------------------------------------------------ ошибки
    @web.middleware
    async def errors(self, request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException as exc:
            if exc.status not in (403, 404):
                raise  # редиректы и прочее — как есть
            title = "Доступ запрещён" if exc.status == 403 else "Страница не найдена"
            text = exc.text if exc.text and not exc.text[:3].isdigit() else \
                "Такой страницы нет — возможно, она была удалена."
            return await self.message(request, title, text, status=exc.status, link="/")
        except Exception:
            log.exception("Ошибка страницы %s", request.path)
            return await self.message(request, "Что-то пошло не так", "Ошибка записана в журнал, мы разберёмся.",
                                      status=500)

    def routes(self, app: web.Application) -> None:
        app.middlewares.append(self.errors)
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/shop", self.shop)
        r.add_post("/shop/buy", self.buy)
        r.add_get("/login", self.login)
        r.add_get("/auth/callback", self.callback)
        r.add_get("/logout", self.logout)
        r.add_get("/img", self.image_proxy)
        r.add_static("/static", WEB_DIR / "static")
        r.add_static("/banners", BANNERS)
