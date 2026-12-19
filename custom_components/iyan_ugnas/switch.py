"""iYan-UGNas 开关实体。

相对原版的改动：
1. 改成 CoordinatorEntity：状态从 coordinator.data["switch"] 取，
   外部（NAS 网页/其它客户端）改动能在下一轮慢刷新后同步过来，不再只认本地操作；
2. 去掉每个实体自己的 token 缓存，统一向 coordinator 取 api_token；
3. 去掉永远不会执行的 async_update（should_poll=False 时它不会被调用，
   而它里面的 async_request_refresh 一旦被启用就是"每个开关触发一次全量轮询"）；
4. 操作带超时、失败回滚乐观状态、异常转成 HomeAssistantError（UI 能正常报错）；
5. async_timeout → asyncio.timeout。
"""
import asyncio
import json
import logging
from typing import Any, Dict, Optional

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, UpdateFailed

from .const import (
    COORDINATOR,
    CONF_HOST,
    CONF_PORT,
    DOMAIN,
    SWITCH_TYPES,
)

_LOGGER = logging.getLogger(__name__)

# 开关类控制请求的超时（秒）
CONTROL_TIMEOUT = 20


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities) -> None:
    """Add Switch entities from a config_entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id][COORDINATOR]
    host = config_entry.data[CONF_HOST]
    port = config_entry.data[CONF_PORT]

    if not SWITCH_TYPES:
        return

    _LOGGER.debug("setup switchs")
    async_add_entities(
        [UGREENSwitch(hass, kind, coordinator, host, port) for kind in SWITCH_TYPES],
        False,
    )


class UGREENSwitch(CoordinatorEntity, SwitchEntity):
    """iYan-UGNas 开关。"""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, kind: str, coordinator, host: str, port: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.kind = kind
        cfg = SWITCH_TYPES[kind]

        self._name = cfg["name"]
        self._turn_on_url = cfg["turn_on_url"]
        self._turn_off_url = cfg["turn_off_url"]
        self._hass = hass
        # 复用 coordinator 的 fetcher，避免每个实体各建一个 HTTP 会话
        self._fetcher = coordinator._fetcher  # pylint: disable=protected-access
        self._base_url = f"{host}:{port}"
        # 本地乐观状态：操作刚发出、还没等到下一轮真实状态时用它显示
        self._pending: Optional[bool] = None

        self._attr_icon = cfg["icon"]
        self._attr_device_class = "switch"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.host + "_" + cfg["device_Id"])},
            name=coordinator.data.get("device_name"),
            manufacturer="UGREEN",
            model=coordinator.data.get("model"),
            sw_version=coordinator.data.get("firmware_ver"),
        )

        self._header = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/95.0.4638.40 Safari/537.36",
        }

    @property
    def name(self) -> str:
        """Return the name."""
        return self._name

    @property
    def unique_id(self) -> str:
        """保持与旧版一致的 unique_id，避免实体重建。"""
        return f"{DOMAIN}_switch_{self.coordinator.host}_{self._name}"

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    # ------------------------------
    # 状态
    # ------------------------------
    def _remote_is_on(self) -> Optional[bool]:
        """从协调器数据里取设备侧真实状态。"""
        for item in self.coordinator.data.get("switch") or []:
            if isinstance(item, dict) and item.get("name") == self._name:
                return item.get("onoff") == "on"
        return None

    @property
    def is_on(self) -> bool:
        """Check if switch is on."""
        if self._pending is not None:
            return self._pending
        return bool(self._remote_is_on())

    def _handle_coordinator_update(self) -> None:
        """拿到新的轮询数据后清掉乐观状态，以设备侧为准。"""
        self._pending = None
        super()._handle_coordinator_update()

    def _store_optimistic(self, is_on: bool) -> None:
        """把刚操作的结果写进协调器缓存，下一轮慢刷新再用真实值校正。"""
        data = self.coordinator.data
        if not isinstance(data, dict):
            return
        items = data.setdefault("switch", [])
        for item in items:
            if isinstance(item, dict) and item.get("name") == self._name:
                item["onoff"] = "on" if is_on else "off"
                return
        items.append({"name": self._name, "onoff": "on" if is_on else "off"})

    # ------------------------------
    # 操作
    # ------------------------------
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn switch on."""
        await self._set_state(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn switch off."""
        await self._set_state(False)

    async def _set_state(self, turn_on: bool) -> None:
        if turn_on == self.is_on:
            return

        self._pending = turn_on
        self.async_write_ha_state()
        raw_url = self._turn_on_url if turn_on else self._turn_off_url

        try:
            await self._call(raw_url)
        except Exception:
            # 失败回滚，UI 立刻恢复成设备侧状态
            self._pending = None
            self.async_write_ha_state()
            raise

        self._pending = None
        self._store_optimistic(turn_on)
        self.async_write_ha_state()
        _LOGGER.info("操作 iyan nas 开关: %s -> %s", self._name, "on" if turn_on else "off")

    async def _call(self, raw_url: str) -> None:
        """执行一次控制请求。raw_url 形如 /path?x=1|{"json":1}。"""
        try:
            token = await self.coordinator.async_get_token()
        except UpdateFailed as err:
            raise HomeAssistantError(f"{self._name}: 获取 api_token 失败：{err}") from err

        url_part, _, body_part = raw_url.partition("|")
        method, payload = "get", None
        if body_part:
            method = "post"
            payload = json.loads(body_part)
        url = f"{self._base_url}{url_part.replace('{api_token}', token)}"

        _LOGGER.debug("开关请求 %s: %s %s", self._name, method.upper(), url)
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                result = await self._hass.async_add_executor_job(
                    self._fetcher._sync_request,  # pylint: disable=protected-access
                    method,
                    url,
                    self._header,
                    None,
                    payload,
                )
        except TimeoutError as err:
            raise HomeAssistantError(f"{self._name}: 请求超时（>{CONTROL_TIMEOUT}s）") from err
        except UpdateFailed as err:
            raise HomeAssistantError(f"{self._name}: 请求失败：{err}") from err

        if isinstance(result, dict):
            code = result.get("code")
            if code not in (None, 200):
                raise HomeAssistantError(f"{self._name}: 设备返回 {code} {result.get('msg') or ''}".strip())
        _LOGGER.debug("开关响应 %s: %s", self._name, result)
