"""iYan-UGNas 数据抓取层。

相对原版的改动：
1. 每轮内按 URL 去重：15 个请求降到 9 个唯一请求
   （5 个 show_url 相同的 /v1/user/getOfflineName、2 个 /setting/v1/sys/info 只发一次）；
2. 并发上限 FETCH_CONCURRENCY，不再 7 路同时打 NAS；
3. 轮询请求关闭 urllib3 重试（超时不再翻倍、不再刷 Retry(total=0) 警告），
   控制类请求（按钮/开关）仍保留 1 次重试；
4. 慢变化数据（磁盘/存储列表、硬盘温度与读写速度、开关状态）按周期刷新，
   未刷新的轮次沿用上一轮快照，实体不会变成空值；
5. async_timeout → asyncio.timeout；
6. 单轮中个别接口失败不再让整轮失败（沿用上一轮数据），全部失败才抛 UpdateFailed；
7. 业务码 8013（会话过期）抛 TokenExpiredError，由 coordinator 清 token 重登后重试一次。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import (
    LOGIN_URL,
    SYS_INFO,
    CPU_INFO,
    DISK_INFO,
    STORAGES_INFO,
    STATUS_INFO,
    STATUS_HARDDISK_INFO,
    STATUS_HARDDISK_TEMP_INFO,
    STATUS_NETWORK_INFO,
    SWITCH_TYPES,
)

_LOGGER = logging.getLogger(__name__)

# 单次 HTTP 请求超时（秒）。实测 harddisk_temp 单请求就要 4s，6s 太紧，放到 10s
REQUEST_TIMEOUT = 10

# 单个请求（含等信号量）的异步等待上限。轮询请求不做 urllib3 重试，
# 所以这里 ≈ REQUEST_TIMEOUT + 线程调度余量
ASYNC_FETCH_TIMEOUT = 15

# 同时进行的 HTTP 请求上限。NAS 的 web 服务对 1s 级接口几乎没有并发收益，
# 排队反而更稳，也能避免 7 路并发把读超时推到 6s 边界
FETCH_CONCURRENCY = 3

# 慢变化数据的刷新周期（单位：轮询次数）。默认 30s/轮 × 2 = 60s
# 覆盖：磁盘列表、存储列表、开关状态
SLOW_REFRESH_CYCLES = 2

# 硬盘温度/读写速度的刷新周期（默认 30s/轮 × 2 = 60s）。
# 单请求 4s，且频繁读 SMART 会让 HDD 难以休眠，不宜每轮都取
HARDDISK_REFRESH_CYCLES = 2

# 业务码：会话/api_token 过期
CODE_SESSION_EXPIRED = 8013


class TokenExpiredError(Exception):
    """api_token 失效，需要重新登录。"""


class DataFetcher:
    """Fetch iYan-UGNas device data with robust error handling and async support."""

    def __init__(self, hass: HomeAssistant, host: str, port: str, username: str, passwd: str) -> None:
        self._hass = hass
        self._host = host
        self._port = port
        self._username = username
        self._passwd = passwd
        self._data: Dict[str, Any] = {}
        # 上一轮完整快照：慢变化数据在未刷新的轮次里从这里继承
        self._last_data: Dict[str, Any] = {}
        self._cycle = 0

        # 统一请求头
        self._headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/95.0.4638.40 Safari/537.36",
        }

        # 两条会话都由组件生命周期持有，卸载时 async_close() 一并释放：
        # - 轮询会话不做重试：超时不翻倍，也不会刷 urllib3 的 Retry 警告；
        # - 控制会话（按钮/开关/固件信息）保留 1 次重试，扛瞬时抖动。
        self._poll_session = self._make_session(Retry(total=0))
        self._control_session = self._make_session(
            Retry(total=1, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
        )

    @staticmethod
    def _make_session(retry: Retry) -> requests.Session:
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    async def async_close(self) -> None:
        """关闭底层连接池，释放 socket / 文件描述符等资源。"""
        for name in ("_poll_session", "_control_session"):
            session = getattr(self, name, None)
            if session is None:
                continue
            await self._hass.async_add_executor_job(session.close)
            setattr(self, name, None)
        _LOGGER.debug("HTTP sessions closed for %s", self._host)

    @staticmethod
    def is_json(json_str: str) -> bool:
        """Check if a string is valid JSON."""
        try:
            json.loads(json_str)
            return True
        except ValueError:
            return False

    def _build_url(self, path: str, params: Optional[Dict[str, str]] = None) -> str:
        """Build a valid URL with proper path joining and parameter encoding."""
        # 清理host中的协议前缀（如http://、https://）
        cleaned_host = self._host.strip()
        for proto in ["http://", "https://"]:
            if cleaned_host.startswith(proto):
                cleaned_host = cleaned_host[len(proto):]

        # 构建基础URL（确保不重复添加协议）
        base_url = f"http://{cleaned_host}:{self._port}"  # 若设备支持HTTPS，可改为https
        full_path = urljoin(base_url, path)

        if params:
            full_path += "?" + urlencode(params)

        _LOGGER.debug("Built URL: %s", full_path)
        return full_path

    @staticmethod
    def _cache_key(path: str, params: Optional[Dict[str, str]] = None) -> str:
        """同一轮内的去重键：路径 + 排序后的参数。"""
        if not params:
            return path
        return f"{path}?{urlencode(sorted(params.items()))}"

    def _sync_request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        verify_ssl: bool = False,  # 允许配置SSL验证（默认保持原有行为）
        retry: bool = True,  # False = 用不重试的轮询会话
    ) -> Any:
        """Unified synchronous request handler with error handling."""
        session = self._control_session if retry else self._poll_session
        if session is None:
            raise UpdateFailed("HTTP session 已关闭（集成正在卸载）")

        response: Optional[requests.Response] = None
        try:
            # 设置超时（避免请求无限挂起、线程被永久占用）
            kwargs = {
                "headers": headers or self._headers,
                "timeout": REQUEST_TIMEOUT,
                "verify": verify_ssl,
            }

            method = method.lower()
            if method == "get":
                response = session.get(url, **kwargs)
            elif method == "post":
                if json_body:
                    kwargs["json"] = json_body
                else:
                    kwargs["data"] = data
                response = session.post(url, **kwargs)
            elif method == "put":
                if json_body:
                    kwargs["json"] = json_body
                else:
                    kwargs["data"] = data
                response = session.put(url, **kwargs)
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            response.raise_for_status()  # 触发4xx/5xx状态码异常
            content = response.content.decode("utf-8")

            if self.is_json(content):
                return json.loads(content)
            return content

        except requests.exceptions.HTTPError as e:
            _LOGGER.error("HTTP error %s for URL: %s", e.response.status_code if e.response is not None else "?", url)
            raise UpdateFailed(f"HTTP error: {str(e)}") from e
        except requests.exceptions.Timeout:
            _LOGGER.warning("Request timed out for URL: %s", url)
            raise UpdateFailed(f"Request timed out after {REQUEST_TIMEOUT}s")
        except Exception as e:
            _LOGGER.warning("Request failed for URL %s: %s", url, str(e))
            raise UpdateFailed(f"Request failed: {str(e)}") from e
        finally:
            # 成功或异常都关闭响应：连接正常回池，异常时也不会留下半读的连接
            if response is not None:
                response.close()

    async def _async_fetch(
        self,
        path: str,
        params: Optional[Dict[str, str]] = None,
        method: str = "get",
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        process_func: Optional[Callable[[Any], None]] = None,
    ) -> Any:
        """Async wrapper for sync requests with timeout and result processing."""
        url = self._build_url(path, params)

        try:
            async with asyncio.timeout(ASYNC_FETCH_TIMEOUT):
                # 同步请求放入线程池执行（不重试）
                response_data = await self._hass.async_add_executor_job(
                    self._sync_request,
                    method,
                    url,
                    headers,
                    data,
                    json_body,
                    False,
                    False,
                )

            # 执行数据处理函数（如解析并更新_data）
            if process_func:
                process_func(response_data)
            return response_data

        except TimeoutError as e:
            # 注意：丢弃的是异步等待，线程会在 REQUEST_TIMEOUT 内自行结束
            raise UpdateFailed(f"{url} 超时（>{ASYNC_FETCH_TIMEOUT}s）") from e
        except UpdateFailed as e:
            raise UpdateFailed(f"Failed to fetch {url}: {e}") from e
        except Exception as e:
            raise UpdateFailed(f"Failed to fetch {url}: {e}") from e

    async def _login_offlineLogin(self) -> str:
        """Login and return API token."""
        login_params = {
            "platform": 0,
            "offline_username": self._username,
            "offline_password": self._passwd,
        }
        response_data = await self._async_fetch(
            path=LOGIN_URL,
            method="post",
            headers={"Content-Type": "application/json;charset=UTF-8"},
            json_body=login_params,
        )

        if not isinstance(response_data, dict) or response_data.get("code") != 200:
            raise UpdateFailed("Login failed: Invalid credentials or response")

        api_token = (response_data.get("data") or {}).get("api_token", "")
        if not api_token:
            raise UpdateFailed("Login failed: No API token received")
        return api_token

    # ------------------------------
    # 数据处理函数（分离请求与处理逻辑）
    # ------------------------------
    @staticmethod
    def _pick(table: list, index: Any, default: str = "") -> str:
        """枚举值安全取值：设备返回意料外的编码时不要炸掉整轮轮询。"""
        try:
            return table[int(index)]
        except (IndexError, ValueError, TypeError):
            return default

    def _process_sys_info(self, response_data: Dict[str, Any]) -> None:
        """Process system info response into _data."""
        data = response_data.get("data", {})
        self._data.update({
            "auto_time": data.get("auto_time"),
            "auto_timezone": data.get("auto_timezone"),
            "boot_time": str(data.get("boot_time", "")),
            "build_date": data.get("build_date"),
            "build_utc": data.get("build_utc"),
            "cpu": data.get("cpu"),
            "device_id": data.get("device_id"),
            "device_name": data.get("device_name"),
            "firmware_ver": data.get("firmware_ver"),
            "language": data.get("language"),
            "mac1": data.get("mac"),
            "mac2": data.get("mac2"),
            "memory": data.get("memory"),
            "model": data.get("model"),
            "nas_server_ver": data.get("nas_server_ver"),
            "nas_server_ver_no": data.get("nas_server_ver_no"),
            "sn": data.get("sn"),
            "time": data.get("time"),
            "timezone": data.get("timezone"),
            "wifi_mac": data.get("wifi_mac"),
            "fan_mode": str(data.get("fan_mode", "")),
            "indicator_light": "on" if data.get("indicator_light") == 1 else "off",
            "power_on_automatically": str(data.get("power_on_automatically", "")),
            "webui_ver": str(data.get("webui_ver", "")),
            "weblauncher_ver": data.get("weblauncher_ver"),
            "bios_ver": str(data.get("bios_ver", "")),
            "querytime": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        })

    def _process_cpu_info(self, response_data: Dict[str, Any]) -> None:
        """Process CPU info response into _data."""
        cpu_data = response_data.get("data", {}).get("cpu", {})
        self._data.update({
            "cpu_used": str(cpu_data.get("cpu_used", "")),
            "querytime": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        })

    def _process_disks_info(self, response_data: Dict[str, Any]) -> None:
        """Process disks info response into _data."""
        disks = response_data.get("data", {}).get("disks", [])
        hard_disk_type = ["", "", "", "HDD", "", "外置硬盘", "", "", "SSD"]
        hard_disk_smart_status = ["不支持", "良好", "警告", "危险", "未检测"]
        hard_disk_status = [
            "正常", "未初始化", "已经初始化,正在同步",
            "该磁盘正在重建，正在从主盘上获取数据", "该磁盘正在格式化或者切换工作模式",
            "正在检测磁盘状态", "外置磁盘/usb设备正在进行弹出操作",
            "外置磁盘/usb设备弹出操作失败", "作为缓存使用",
        ]

        for idx, disk in enumerate(disks, 1):
            disk_key = f"disk{idx}_"
            size = disk.get("size", 0)
            converted_size = self.convert_size(size)

            # 原实现是 hard_disk_type[type - 1]，type=0 时会取到末尾元素（SSD），
            # 这里改成 type 从 1 起才查表，异常编码一律返回空字符串
            disk_type = disk.get("type", 0)
            type_text = self._pick(hard_disk_type, disk_type - 1) if isinstance(disk_type, int) and disk_type >= 1 else ""

            self._data.update({
                f"{disk_key}ihmStatus": disk.get("ihmStatus"),
                f"{disk_key}interface": disk.get("interface"),
                f"{disk_key}model": disk.get("model"),
                f"{disk_key}serial": disk.get("serial"),
                f"{disk_key}status": self._pick(hard_disk_status, disk.get("status", 0)),
                f"{disk_key}temp": disk.get("temp"),
                f"{disk_key}time": disk.get("time"),
                f"{disk_key}type": type_text,
                f"{disk_key}size": converted_size[0],
                f"{disk_key}size_attrs": {"unit_of_measurement": converted_size[1]},
                f"{disk_key}stpower": "运行" if disk.get("st_power") == 0 else "休眠",
                f"{disk_key}smartStatus": self._pick(hard_disk_smart_status, disk.get("smartStatus", 0)),
            })

        self._data["querytime"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _process_storages_info(self, response_data: Dict[str, Any]) -> None:
        """Process storages info response into _data."""
        storages = response_data.get("data", {}).get("storages", [])
        hard_disk_type = ["", "", "", "", "HDD", "", "外置硬盘", "", "", "SSD"]

        for idx, storage in enumerate(storages, 1):
            storage_key = f"storage{idx}_"

            if "label" in storage:
                self._data[f"{storage_key}label"] = storage["label"]
            if "host" in storage:
                self._data[f"{storage_key}host"] = storage["host"]
            if "mode" in storage:
                self._data[f"{storage_key}mode"] = storage["mode"]
            if "name" in storage:
                self._data[f"{storage_key}name"] = storage["name"]

            # 处理存储大小
            if "size" in storage:
                size = self.convert_size(storage["size"])
                self._data[f"{storage_key}size"] = size[0]
                self._data[f"{storage_key}size_attrs"] = {"unit_of_measurement": size[1]}

            # 处理已使用空间
            if "used" in storage:
                used = self.convert_size(storage["used"])
                self._data[f"{storage_key}used"] = used[0]
                self._data[f"{storage_key}used_attrs"] = {"unit_of_measurement": used[1]}

                # 额外计算GB/TB（优化精度）
                used_bytes = storage["used"]
                self._data[f"{storage_key}used_gb"] = round(used_bytes / (1024 ** 3), 2)
                self._data[f"{storage_key}used_gb_attrs"] = {"unit_of_measurement": "GB"}
                self._data[f"{storage_key}used_tb"] = round(used_bytes / (1024 ** 4), 2)
                self._data[f"{storage_key}used_tb_attrs"] = {"unit_of_measurement": "TB"}

            if "type" in storage:
                self._data[f"{storage_key}type"] = self._pick(hard_disk_type, storage["type"])
            if "status" in storage:
                self._data[f"{storage_key}status"] = storage["status"]
            if "lifetime" in storage:
                self._data[f"{storage_key}lifetime"] = storage["lifetime"]

        self._data["querytime"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _process_status_info(self, response_data: Dict[str, Any]) -> None:
        """Process status info response into _data."""
        data = response_data.get("data", {})
        cpu_data = data.get("cpu", {})
        memory_data = data.get("memory", {})
        fan_data = data.get("fan", {})
        swap_data = data.get("swap", {})

        # CPU温度
        self._data["cpu_temp"] = cpu_data.get("cpu_temp")

        # 内存信息
        self._data["memory_used"] = memory_data.get("mem_used")

        # 内存大小转换（复用逻辑）
        def convert_memory(key: str) -> Tuple[str, Dict[str, str]]:
            value = memory_data.get(key, 0)
            converted = self.convert_size(value)
            return converted[0], {"unit_of_measurement": converted[1]}

        self._data["memory_used_size"], self._data["memory_used_size_attrs"] = convert_memory("mem_used_size")
        self._data["memory_total"], self._data["memory_total_attrs"] = convert_memory("mem_total")
        self._data["memory_size"] = memory_data.get("mem_size")

        # 风扇信息
        self._data["fan_speed"] = fan_data.get("fan_speed")
        self._data["cpu_fan_speed"] = fan_data.get("cpu_fan_speed")
        self._data["board_fan_speed"] = fan_data.get("board_fan_speed")

        # 交换分区信息
        self._data["swap_total"] = swap_data.get("swap_total")
        self._data["swap_used"] = swap_data.get("swap_used")

        self._data["querytime"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _process_harddisk_info(self, temp_data: Dict[str, Any], speed_data: Dict[str, Any]) -> None:
        """Process harddisk temperature and speed info into _data."""
        # 处理硬盘温度和基本信息
        harddisks = temp_data.get("data", {}).get("harddisk", [])
        for idx, disk in enumerate(harddisks, 1):
            disk_key = f"disk{idx}_"
            self._data.update({
                f"{disk_key}interface": disk.get("interface"),
                f"{disk_key}disktemp": disk.get("disk_temp"),
            })
            # 槽位号统一由读写速度接口给出（保留原语义：第N槽位）
            place = disk.get("disk_place")
            if place not in (None, ""):
                self._data[f"{disk_key}diskplace"] = place

        # 处理硬盘读写速度
        harddisks_speed = speed_data.get("data", {}).get("harddisk", [])
        for idx, disk in enumerate(harddisks_speed, 1):
            disk_key = f"disk{idx}_"
            read_speed = self.convert_speed(disk.get("read_speed", 0))
            write_speed = self.convert_speed(disk.get("write_speed", 0))
            self._data.update({
                f"{disk_key}readspeed": read_speed[0],
                f"{disk_key}readspeed_attrs": {"unit_of_measurement": read_speed[1]},
                f"{disk_key}writespeed": write_speed[0],
                f"{disk_key}writespeed_attrs": {"unit_of_measurement": write_speed[1]},
                f"{disk_key}checkstatus": disk.get("check_status"),
            })
            place = disk.get("disk_place")
            if place not in (None, ""):
                self._data[f"{disk_key}diskplace"] = f"第{place}槽位"

        # 处理SSD信息（若存在）
        # 原实现用 checkvalue(self._data, "nvme1") 反查键前缀，但 _data 的值里永远没有
        # "nvme1"，于是前缀恒为 ""，写出的键是 _readspeed / 2_readspeed 这类无人消费的键。
        # 这里直接改成 nvme1_ / nvme2_ ...，如果要兼容旧键请保留原写法。
        ssds_temp = temp_data.get("data", {}).get("ssd", [])
        ssds_speed = speed_data.get("data", {}).get("ssd", [])
        if ssds_temp and ssds_speed:
            for idx, (ssd_temp, ssd_speed) in enumerate(zip(ssds_temp, ssds_speed), 1):
                ssd_key = f"nvme{idx}_"
                read_speed = self.convert_speed(ssd_speed.get("read_speed", 0))
                write_speed = self.convert_speed(ssd_speed.get("write_speed", 0))
                self._data.update({
                    f"{ssd_key}interface": ssd_temp.get("interface"),
                    f"{ssd_key}disktemp": ssd_temp.get("disk_temp"),
                    f"{ssd_key}readspeed": read_speed[0],
                    f"{ssd_key}readspeed_attrs": {"unit_of_measurement": read_speed[1]},
                    f"{ssd_key}writespeed": write_speed[0],
                    f"{ssd_key}writespeed_attrs": {"unit_of_measurement": write_speed[1]},
                    f"{ssd_key}checkstatus": ssd_speed.get("check_status"),
                })
                place = ssd_speed.get("disk_place")
                self._data[f"{ssd_key}diskplace"] = f"第{place}槽位" if place not in (None, "") else ""

        self._data["querytime"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _process_network_info(self, response_data: Dict[str, Any]) -> None:
        """Process network info response into _data."""
        network_data = response_data.get("data", {}).get("network", {})
        upload_speed = self.convert_speed(network_data.get("upload_speed", 0))
        download_speed = self.convert_speed(network_data.get("download_speed", 0))

        self._data.update({
            "upload_speed": upload_speed[0],
            "upload_speed_attrs": {"unit_of_measurement": upload_speed[1]},
            "download_speed": download_speed[0],
            "download_speed_attrs": {"unit_of_measurement": download_speed[1]},
            "querytime": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        })

    async def _get_harddisk_info(self, token: str, fetch_cached: Callable[..., Any]) -> None:
        """Fetch and process harddisk info (temp + speed)."""
        # 并行获取温度和速度数据（走同一轮的请求缓存）
        temp_data, speed_data = await asyncio.gather(
            fetch_cached(STATUS_HARDDISK_TEMP_INFO, {"api_token": token}),
            fetch_cached(STATUS_HARDDISK_INFO, {"api_token": token}),
        )
        self._process_harddisk_info(temp_data, speed_data)

    async def _get_ugreen_switch(
        self, token: str, switch: Dict[str, Any], fetch_cached: Callable[..., Any]
    ) -> Optional[Dict[str, str]]:
        """Fetch one switch status and return {"name", "onoff"} (None = 本次取不到)。"""
        # 拆成 (path, params) 再走 fetch_cached，这样它能和 SYS_INFO 等其它请求
        # 共用同一个缓存键；直接拼整条 URL 会因为 token 里的 "==" 未编码而键不一致
        path, _, query = switch["show_url"].partition("?")
        params = dict(parse_qsl(query.replace("{api_token}", token), keep_blank_values=True))
        # 用于去重比对的 token 参数必须和 SYS_INFO 一致（未编码原值）
        if "api_token" in params:
            params["api_token"] = token
        response_data = await fetch_cached(path, params or None)

        if not isinstance(response_data, dict):
            _LOGGER.warning("Switch %s: 返回不是 JSON（%s）", switch["name"], type(response_data).__name__)
            return None

        code = response_data.get("code")
        if code == CODE_SESSION_EXPIRED:
            raise TokenExpiredError(f"Switch {switch['name']}: {response_data.get('msg')}")

        try:
            value: Any = response_data
            for part in switch["show_body"].split("."):
                value = value[part]
        except (KeyError, IndexError, TypeError) as err:
            _LOGGER.warning("Switch %s 状态解析失败: %s", switch["name"], err)
            return None

        is_on = str(value) == str(switch["turn_on_body"])
        return {"name": switch["name"], "onoff": "on" if is_on else "off"}

    # ------------------------------
    # 公共工具方法
    # ------------------------------
    @staticmethod
    def seconds_to_dhms(seconds: int) -> str:
        """Convert seconds to days/hours/minutes/seconds string."""
        days = seconds // (3600 * 24)
        hours = (seconds // 3600) % 24
        minutes = (seconds // 60) % 60
        seconds = seconds % 60

        if days > 0:
            return f"{days}天{hours}小时{minutes}分钟"
        if hours > 0:
            return f"{hours}小时{minutes}分钟"
        if minutes > 0:
            return f"{minutes}分钟{seconds}秒"
        return f"{seconds}秒"

    @staticmethod
    def convert_size(size_bytes: Any) -> Tuple[str, str]:
        """Convert bytes to human-readable size."""
        try:
            size = int(size_bytes)
        except (TypeError, ValueError):
            return "0.00", "B"

        units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
        index = 0
        while size >= 1024 and index < len(units) - 1:
            size /= 1024
            index += 1
        return f"{size:.2f}", units[index]

    @staticmethod
    def convert_speed(speed: Any) -> Tuple[str, str]:
        """Convert bytes/second to human-readable speed."""
        try:
            speed_val = float(speed)
        except (TypeError, ValueError):
            return "0.00", "B/s"

        units = ["B/s", "KB/s", "MB/s", "GB/s", "TB/s", "PB/s"]
        index = 0
        while speed_val >= 1024 and index < len(units) - 1:
            speed_val /= 1024
            index += 1
        return f"{speed_val:.2f}", units[index]

    # ------------------------------
    # 主数据获取入口
    # ------------------------------
    def _due(self, every: int) -> bool:
        """本轮是否需要刷新某组慢数据。

        get_data() 里 _cycle 是先自增再判断，第一轮的值是 1，
        所以第 1 轮必须无条件刷新：否则 sensor 平台首轮拿不到 disk*/storage* 键，
        会把相关实体全部跳过（并刷一屏"Const文件错误"）。
        """
        return self._cycle <= 1 or self._cycle % every == 0

    async def get_data(self, token: str) -> Dict[str, Any]:
        """Fetch all device data and return merged result."""
        self._cycle += 1

        # 以上一轮快照为基底：慢变化数据在未刷新的轮次里保持原值，实体不会闪成空
        self._data = dict(self._last_data)
        prev_switch = self._data.get("switch")
        if isinstance(prev_switch, list):
            self._data["switch"] = list(prev_switch)

        cache: Dict[str, Any] = {}
        inflight: Dict[str, "asyncio.Future[Any]"] = {}
        sem = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def _fetch(path: str, params: Optional[Dict[str, str]]) -> Any:
            async with sem:
                return await self._async_fetch(path, params=params)

        async def fetch_cached(
            path: str,
            params: Optional[Dict[str, str]] = None,
            process_func: Optional[Callable[[Any], None]] = None,
        ) -> Any:
            """同一轮内相同 (path, params) 只发一次；并发受 FETCH_CONCURRENCY 限制。

            注意：并发协程会在缓存写入前同时查空，所以这里用 inflight 表把同键请求
            合并到同一个 task，否则 gather 里的重复 URL 会各发一次。
            """
            key = self._cache_key(path, params)
            if key not in cache:
                task = inflight.get(key)
                if task is None:
                    task = asyncio.ensure_future(_fetch(path, params))
                    inflight[key] = task
                try:
                    cache[key] = await asyncio.shield(task)
                finally:
                    if task.done():
                        inflight.pop(key, None)
            if process_func is not None:
                process_func(cache[key])
            return cache[key]

        params = {"api_token": token}

        # 必取：都是 20~100ms 的轻量接口
        await fetch_cached(SYS_INFO, params, self._process_sys_info)

        tasks = [
            fetch_cached(CPU_INFO, params, self._process_cpu_info),
            fetch_cached(STATUS_INFO, params, self._process_status_info),
            fetch_cached(STATUS_NETWORK_INFO, params, self._process_network_info),
        ]
        if self._due(SLOW_REFRESH_CYCLES):
            tasks += [
                fetch_cached(DISK_INFO, params, self._process_disks_info),
                fetch_cached(STORAGES_INFO, params, self._process_storages_info),
            ]
        if self._due(HARDDISK_REFRESH_CYCLES):
            tasks.append(self._get_harddisk_info(token, fetch_cached))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # token 失效要让上层重登，不能被"沿用旧值"吞掉
        for item in results:
            if isinstance(item, TokenExpiredError):
                raise item

        errors = [item for item in results if isinstance(item, Exception)]
        if len(errors) == len(results):
            raise UpdateFailed(f"本轮所有请求均失败：{errors[0]}")
        if errors and self._cycle == 1:
            # 首轮必须是完整数据：sensor 平台按 coordinator.data 里有哪些键决定建哪些实体，
            # 首轮缺键会让实体被永久跳过（直到下一次 reload），所以首轮有失败就直接重试
            raise UpdateFailed(f"首次轮询有 {len(errors)}/{len(results)} 个请求失败：{errors[0]}")
        if errors:
            _LOGGER.warning(
                "本轮有 %d/%d 个请求失败，相关实体沿用上一轮数据：%s",
                len(errors),
                len(results),
                "; ".join(str(e) for e in errors[:3]),
            )

        # 开关状态（5 个 samba/afp/webdav/ftp 共用同一个 getOfflineName，只发 1 次）
        if self._due(SLOW_REFRESH_CYCLES):
            switch_results = await asyncio.gather(
                *[
                    self._get_ugreen_switch(token, switch, fetch_cached)
                    for switch in SWITCH_TYPES.values()
                ],
                return_exceptions=True,
            )
            for item in switch_results:
                if isinstance(item, TokenExpiredError):
                    raise item

            parsed = [item for item in switch_results if isinstance(item, dict)]
            if parsed:
                self._data["switch"] = parsed
            else:
                _LOGGER.warning("本轮开关状态全部获取失败，沿用上一轮数据")

        self._last_data = self._data
        _LOGGER.debug("Fetched all data: %s", self._data)
        return self._data
