"""The iYan_UGNas integration."""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any, Dict

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.core_config import Config
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_HOST,
    CONF_PASSMD5,
    CONF_PORT,
    CONF_UPDATE_INTERVAL,
    CONF_USERNAME,
    COORDINATOR,
    DOMAIN,
    UNDO_UPDATE_LISTENER,
)
from .data_fetcher import ASYNC_FETCH_TIMEOUT, DataFetcher, TokenExpiredError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.UPDATE,
]

# 默认轮询间隔（秒）。原来是 10s，对这台 NAS 偏激进（每轮含一个 4s 的硬盘温度请求）
DEFAULT_UPDATE_INTERVAL = 30

# token 有效期（秒）：设备侧会话按 2 小时算
TOKEN_TTL = 60 * 60 * 2

# 整轮轮询的兜底超时（秒）
TOTAL_POLL_TIMEOUT = ASYNC_FETCH_TIMEOUT * 2


async def async_setup(hass: HomeAssistant, config: Config) -> bool:
    """Set up configured iYan-UGNas."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up iYan-UGNas from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    host = entry.data[CONF_HOST]
    username = entry.data[CONF_USERNAME]
    passmd5 = entry.data[CONF_PASSMD5]
    port = entry.data[CONF_PORT]

    update_interval_seconds = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
    coordinator = UGREENDataUpdateCoordinator(hass, host, port, username, passmd5, update_interval_seconds)

    # 首次刷新失败时必须自己清理：否则 Session/连接池会随重试不断堆积
    try:
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            raise ConfigEntryNotReady(f"首次刷新 {host} 失败")
    except ConfigEntryNotReady:
        await coordinator.async_cleanup()
        raise
    except Exception as err:
        await coordinator.async_cleanup()
        raise ConfigEntryNotReady(f"连接 {host} 失败: {err}") from err

    undo_listener = entry.add_update_listener(update_listener)
    hass.data[DOMAIN][entry.entry_id] = {
        COORDINATOR: coordinator,
        UNDO_UPDATE_LISTENER: undo_listener,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        # 平台没卸干净就保留协调器，避免实体还在跑而连接池已经关闭
        _LOGGER.warning("有平台卸载失败，保留 %s 的轮询", entry.entry_id)
        return False

    data = hass.data[DOMAIN].pop(entry.entry_id, None)
    if data is None:
        return True

    # 先摘掉 options 更新监听，避免卸载过程中又触发 reload
    unlisten = data.get(UNDO_UPDATE_LISTENER)
    if unlisten is not None:
        unlisten()

    coordinator = data.get(COORDINATOR)
    if coordinator is not None:
        await coordinator.async_cleanup()
    return True


async def update_listener(hass: HomeAssistant, entry: ConfigEntry):
    """Update listener."""
    await hass.config_entries.async_reload(entry.entry_id)


class UGREENDataUpdateCoordinator(DataUpdateCoordinator[Dict[str, Any]]):
    """Class to manage fetching iYan-UGNas data."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: str,
        username: str,
        passwdmd5: str,
        update_interval_seconds: int,
    ) -> None:
        """Initialize."""
        self._token = ""
        self._token_expire_time = 0.0
        self._port = port
        self.host = host
        self._fetcher = DataFetcher(hass, host, port, username, passwdmd5)

        update_interval = datetime.timedelta(seconds=update_interval_seconds)
        _LOGGER.debug("%s Data will be update every %s", host, update_interval)
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=update_interval)

    async def async_get_token(self, force_refresh: bool = False) -> str:
        """取 api_token（协调器统一持有，实体/按钮都从这里取）。"""
        if not force_refresh and self._token and time.time() < self._token_expire_time:
            return self._token

        token = await self._fetcher._login_offlineLogin()  # pylint: disable=protected-access
        self._token = token
        self._token_expire_time = time.time() + TOKEN_TTL
        return token

    async def async_cleanup(self) -> None:
        """停止轮询并释放 HTTP 连接池。"""
        await self.async_shutdown()
        await self._fetcher.async_close()

    async def _async_update_data(self) -> Dict[str, Any]:
        """Update data via DataFetcher."""
        try:
            return await self._fetch_once()
        except TokenExpiredError:
            # 会话过期：清 token、重新登录，再试一次
            _LOGGER.info("api_token 已过期，重新登录后重试一次")
            self._token = ""
            self._token_expire_time = 0.0
            return await self._fetch_once()

    async def _fetch_once(self) -> Dict[str, Any]:
        token = await self.async_get_token()
        try:
            async with asyncio.timeout(TOTAL_POLL_TIMEOUT):
                return await self._fetcher.get_data(token)
        except TimeoutError as err:
            raise UpdateFailed(f"整轮轮询超过 {TOTAL_POLL_TIMEOUT}s") from err
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(err) from err
