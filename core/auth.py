"""统一小米账号认证

全进程唯一入口：所有模块共用同一个 MiAccount / MiNAService 实例，
token 持久化在单一文件，从根本上避免多服务互相踢下线。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
from urllib import parse

import aiohttp
from miservice import MiAccount, MiIOService, MiNAService

from .config import Config
from .const import APP_UA

log = logging.getLogger("mibox")

# 重新登录冷却时间（秒）。登录失败后不立即重试，避免刷新 token 造成风暴。
RELOGIN_COOLDOWN = 300

# 接口返回 401 后自愈的冷却窗口（秒）。几台音箱可能在同一轮轮询里同时拿到
# 401，冷却保证只有一个协程真去换 serviceToken，其余直接用新凭据重试。
AUTH_ERROR_COOLDOWN = 30


def parse_cookie_string(cookie_str: str) -> dict:
    """从 cookie 串中提取 userId / passToken"""
    result = {}
    for item in cookie_str.split(";"):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in ("userId", "passToken", "serviceToken", "deviceId"):
                result[k] = v
    return result


def _cookie_device_id(uid: str) -> str:
    """cookie 路线下用的 deviceId：同账号固定，换设备不会改变登录态"""
    return hashlib.md5(f"mibox_{uid}".encode()).hexdigest()[:16].upper()


async def exchange_micoapi_token(
    session: aiohttp.ClientSession, uid: str, ptk: str, device_id: str = ""
) -> dict | None:
    """用 userId + passToken 换一份新的 micoapi 凭据

    只依赖 passToken（长期有效，来自扫码），所以凭据过期后能自行恢复，
    不需要重新扫码或重启。成功返回可直接写进 .mi.token 的 token dict。
    """
    dev_id = device_id or _cookie_device_id(uid)
    headers = {"User-Agent": APP_UA}
    cookies = {
        "sdkVersion": "3.9",
        "deviceId": dev_id,
        "userId": str(uid),
        "passToken": str(ptk),
    }
    url = "https://account.xiaomi.com/pass/serviceLogin?sid=micoapi&_json=true"
    try:
        async with session.get(url, cookies=cookies, headers=headers) as r:
            text = (await r.read()).decode("utf-8", errors="ignore")
        if text.startswith("&&&START&&&"):
            text = text[11:]
        resp = json.loads(text)

        if resp.get("code") != 0:
            log.error(f"passToken 换取 serviceToken 失败: {resp.get('description')}")
            return None

        location, nonce, ssecurity = resp["location"], resp["nonce"], resp["ssecurity"]
        client_sign = base64.b64encode(
            hashlib.sha1(f"nonce={nonce}&{ssecurity}".encode()).digest()
        ).decode()
        async with session.get(
            location + "&clientSign=" + parse.quote(client_sign)
        ) as r2:
            st = r2.cookies.get("serviceToken")
            if not st:
                log.error("鉴权响应中未找到 serviceToken")
                return None

        return {
            "userId": str(uid),
            "passToken": str(ptk),
            "deviceId": dev_id,
            "ssecurity": ssecurity,
            "serviceToken": st.value,
            "micoapi": (ssecurity, st.value),
        }
    except Exception as e:
        log.error(f"换取 serviceToken 异常: {e}")
        return None


class CookieMiAccount(MiAccount):
    """只认 cookie（userId + passToken）的 MiAccount

    miservice 的 MiAccount 只会用账号密码重登：请求 401 时它把 token 置空
    再调 login()，走到 serviceLoginAuth2 用 **空账号密码** 登录 → 必然失败
    → 顺手执行 save_token()（不带参数）把 .mi.token **删掉**。本项目走 cookie
    路线，username/password 本来就是空的，于是这条"自动重登"永远失败，还把
    本地凭据毁了：进程内 token 没了 → 只能重启容器重新换取。

    重写 login() 后，miservice 内建的 401 自动重登就真正生效了：它仍然能拿
    passToken 换回一份新 serviceToken，且永远不会删掉凭据文件。
    """

    def __init__(self, session, uid: str, ptk: str, token_store: str | None = None,
                 device_id: str = ""):
        # 父类构造会把 token_store 里的缓存读进 self.token，保留这个行为
        super().__init__(session, "", "", token_store=token_store)
        self._uid = str(uid)
        self._ptk = str(ptk)
        self._dev_id = device_id or _cookie_device_id(self._uid)
        self._relogin_lock = asyncio.Lock()

    async def login(self, sid: str = "micoapi") -> bool:
        """miservice 约定的重登入口（sidx固定为 micoapi）"""
        async with self._relogin_lock:
            token = await exchange_micoapi_token(
                self.session, self._uid, self._ptk, self._dev_id
            )
            if not token:
                return False
            self.token = token
            if self.token_store:
                self.token_store.save_token(token)
            log.info("已用 passToken 重新换取 serviceToken")
            return True


class AuthManager:
    """管理小米账号认证与设备服务"""

    def __init__(self, config: Config):
        self.config = config
        self.session: aiohttp.ClientSession | None = None
        self.account: MiAccount | None = None
        self.mina: MiNAService | None = None
        self.miio: MiIOService | None = None
        self._logged_in = False
        self._lock = asyncio.Lock()
        self._last_relogin = 0.0
        self._last_heal = 0.0        # 上次因 401 自愈刷新的时间
        self._last_heal_ok = False   # 上次自愈是否成功
        self._device_id = hashlib.md5(b"mibox").hexdigest()[:16].upper()

    # ---------------- 登录 ----------------
    async def login(self, force: bool = False) -> bool:
        """登录小米账号。返回是否成功。

        force=False 时受冷却时间保护，失败不会立刻重试。
        """
        async with self._lock:
            if self._logged_in and not force:
                return True
            if not force and time.time() - self._last_relogin < RELOGIN_COOLDOWN:
                return self._logged_in
            return await self._do_login()

    async def _do_login(self, skip_cache: bool = False) -> bool:
        """真正走一次登录流程（调用方需已持有 _lock）"""
        os.makedirs(self.config.conf_path, exist_ok=True)
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
            )

        token_store = self.config.token_file

        if self.config.cookie:
            ok = await self._login_by_cookie(token_store, skip_cache)
        elif self.config.account and self.config.password:
            ok = await self._login_by_password(token_store)
        else:
            # cookie/账号密码都缺失：尝试用本地缓存 token 恢复，
            # 避免一次误保存清空 cookie 后必须重新扫码
            ok = await self._login_by_cached_token(token_store)
            if not ok:
                log.warning("未配置小米账号/密码/cookie，且无有效缓存 token")

        self.mina = MiNAService(self.account) if self.account else None
        self.miio = MiIOService(self.account) if self.account else None
        self._logged_in = ok
        if not ok:
            self._last_relogin = time.time()
        return ok

    async def on_auth_error(self) -> bool:
        """接口返回 401 时调用：换一份新凭据，让调用方能用新 token 重试一次

        重启容器之所以"能修好"这个问题，并不是重启本身有用，而是重启会重新
        换取一份 serviceToken。这里把同一件事做在进程内，就不用重启了。

        冷却窗口内不重复换 token（多台音箱同轮 401 只刷一次），此时直接返回
        上次的结果：上次换成功了就让调用方重试，上次就失败了则不白白多打一次
        接口。频繁换 token 有把会话踢下线的风险，所以宁可少刷。
        """
        async with self._lock:
            now = time.time()
            if now - self._last_heal < AUTH_ERROR_COOLDOWN:
                log.debug("凭据刷新仍在冷却窗口内，跳过")
                return self._last_heal_ok

            self._last_heal = now
            log.warning("小米接口返回 401，凭据已失效，正在用 passToken 重新换取")
            ok = await self._do_login(skip_cache=True)
            self._last_heal_ok = ok
            if ok:
                log.info("凭据已刷新，后续请求将使用新的 serviceToken")
            else:
                log.error("凭据刷新失败，请检查 cookie（userId/passToken）是否有效")
            return ok

    async def _login_by_cookie(self, token_store: str, skip_cache: bool = False) -> bool:
        """用 userId + passToken 换取 serviceToken（无需账号密码）

        skip_cache=True 用于 401 自愈：不吃本地缓存，直接换一份新的。
        """
        data = parse_cookie_string(self.config.cookie)
        uid, ptk = data.get("userId"), data.get("passToken")
        if not (uid and ptk):
            log.error("cookie 中缺少 userId 或 passToken")
            return False

        dev_id = _cookie_device_id(uid)
        self._device_id = dev_id
        # 必须用 CookieMiAccount：miservice 内部遇到 401 会调 login() 自动重登，
        # 只有这个实现能靠 passToken 真正换回新凭据（见类注释）
        self.account = CookieMiAccount(
            self.session, uid, ptk, token_store=token_store, device_id=dev_id
        )
        self.account.now_ua = APP_UA

        cached = self.account.token_store.load_token() if self.account.token_store else None
        if (not skip_cache and cached
                and str(cached.get("userId")) == str(uid)
                and cached.get("passToken") == ptk and "micoapi" in cached):
            self.account.token = cached
            log.info("复用本地缓存的 micoapi serviceToken")
            return True

        token = await exchange_micoapi_token(self.session, uid, ptk, dev_id)
        if not token:
            return False
        self.account.token = token
        if self.account.token_store:
            self.account.token_store.save_token(token)
        log.info("cookie 登录成功")
        return True

    async def _login_by_password(self, token_store: str) -> bool:
        self.account = MiAccount(
            self.session,
            self.config.account,
            self.config.password,
            token_store=token_store,
        )
        self.account.now_ua = APP_UA
        try:
            await self.account.login("micoapi")
            log.info("小米账号登录成功")
            return True
        except Exception as e:
            msg = str(e)
            code = self._extract_code(msg)
            if code in ("87001",) or "captcha" in msg.lower():
                log.error("登录需要验证码，建议改用 cookie 方式登录")
            elif code == "70016":
                log.error("登录验证失败：密码错误、二次验证或需人机验证，建议改用 cookie 登录")
            else:
                log.error(f"登录失败: {e}")
            return False

    async def _login_by_cached_token(self, token_store: str) -> bool:
        """直接复用本地缓存的登录态（.mi.token 里的 micoapi serviceToken）

        缓存里同时有 userId 与 passToken 时，顺手把它当成 cookie 用起来：
        这样 miservice 内部的 401 自动重登也能靠 passToken 换回新凭据，
        不会把一份过期凭据一路用到重启。
        """
        try:
            account = MiAccount(self.session, "", "", token_store=token_store)
            cached = account.token_store.load_token() if account.token_store else None
            if not (cached and cached.get("passToken") and "micoapi" in cached):
                return False

            uid = str(cached.get("userId") or "")
            if uid:
                account = CookieMiAccount(
                    self.session, uid, str(cached["passToken"]),
                    token_store=token_store,
                    device_id=str(cached.get("deviceId") or ""),
                )
                account.token = cached
            else:
                account.token = cached
            account.now_ua = APP_UA

            mina = MiNAService(account)
            await mina.device_list()   # 轻量验证缓存凭据是否仍有效
            self.account = account
            self.mina = mina
            log.info("已用本地缓存 token 恢复登录")
            return True
        except Exception as e:
            log.warning(f"本地缓存 token 无效或已过期: {e}")
            return False

    @staticmethod
    def _extract_code(msg: str) -> str:
        m = re.search(r"\b(\d{4,6})\b", msg)
        return m.group(1) if m else ""

    async def ensure_login(self) -> bool:
        if self._logged_in and self.mina is not None:
            return True
        return await self.login()

    def is_logged_in(self) -> bool:
        return self._logged_in and self.mina is not None

    def get_mina(self) -> MiNAService | None:
        return self.mina

    # ---------------- 设备 ----------------
    async def device_list(self) -> list[dict]:
        """获取账号下设备列表，失败时按冷却策略重试一次"""
        await self.ensure_login()
        if not self.mina:
            return []
        try:
            if self.account:
                self.account.now_ua = APP_UA
            devices = await self.mina.device_list()
            return devices or []
        except Exception as e:
            log.warning(f"获取设备列表失败: {e}")
            # 失败后的重登必须走冷却：此前用 force=True 绕过冷却，会与前端
            # 轮询形成"失败→强刷→登录态抖动→再拉取"的循环，还可能因频繁
            # 刷新 serviceToken 把其他会话（或自己）踢下线
            self._logged_in = False
            if not await self.login():
                return []
            try:
                return await self.mina.device_list() or []
            except Exception as e2:
                log.error(f"重新登录后仍失败: {e2}")
                return []

    async def update_speakers_info(self):
        """把云端设备信息回填到每台 Speaker（device_id / hardware / name）"""
        devices = await self.device_list()
        did_list = self.config.get_did_list()
        for dev in devices:
            miot_did = dev.get("miotDID", "")
            if miot_did not in did_list:
                continue
            sp = self.config.get_speaker(miot_did)
            sp.device_id = dev.get("deviceID", "")
            sp.hardware = dev.get("hardware", "")
            if not sp.name:
                sp.name = dev.get("name", "")
            sp.ensure_udn()
            log.info(f"设备就绪: {sp.name} (hardware={sp.hardware}, device_id={sp.device_id})")

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None
        self.account = None
        self.mina = None
        self.miio = None
        self._logged_in = False
