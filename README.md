## 绿联NAS(DX4600)

[![Lastest Release](https://img.shields.io/github/release/flamestsui/iyan_ugnas.svg?style=flat)](https://github.com/flamestsui/iyan_ugnas/releases)[![GitHub All Releases](https://img.shields.io/github/downloads/flamestsui/iyan_ugnas/total)](https://github.com/flamestsui/iyan_ugnas/releases)


本应用通过插件接入到HomeAssistant里面。

## 主要功能

- [x] 接入所有硬盘
- [x] 接入所有存储空间
- [x] 设置使用情况
- [ ] 升级

## 说明
v1.0.3 build 20261218
本次更新是**资源释放专项修复**。此前每次轮询结束后，HTTP 连接并没有被可靠归还，配置项重载（改更新间隔、重启、重新加载集成）还会不断叠加新的连接会话；在设备不响应时，请求线程还会被永久占住。本次统一收口到单个 HTTP 会话，并保证任何路径都关闭连接。
### 主要变更

**1. 响应对象必关闭（`data_fetcher.py`）**

- `_sync_request` 改为 `try/finally`，无论成功、HTTP 4xx/5xx、解码失败还是超时，都会调用 `response.close()`，连接归还连接池，不再出现 socket 随失败次数累积。
- 顺手修掉原 `except requests.exceptions.Timeout` 分支引用未定义变量 `timeout_seconds` 的隐患（改为使用模块常量）。
- 新增 `put` 方法支持，供按钮实体复用。

**2. 会话数量收敛：9 → 1**

- 删除 `DataFetcher.__init__` 中创建却从未使用的 `async_create_clientsession()`（该函数每次调用都会新建一个独立 aiohttp 会话，不是共享会话）。原实现每次 setup 会产生 1（coordinator）+ 7（switch）+ 1（update）= 9 个闲置 aiohttp 会话，且永不关闭。
- `switch.py`、`button.py`、`update.py` 不再各自 `DataFetcher(hass, ...)`，改为复用 `coordinator._fetcher`。
- 删除未使用属性 `_datatracker`、`_datarefreshtimes`。

**3. 卸载时真正释放（`__init__.py`）**

- `async_unload_entry` 改用 `hass.config_entries.async_unload_platforms()`。
- 新增 `await coordinator.async_shutdown()`，取消已排定的刷新定时器，避免卸载/重载后仍在后台轮询 NAS。
- 新增 `await coordinator._fetcher.async_close()`（新方法），关闭 `requests.Session` 连接池，释放 socket 与文件描述符。

**4. 请求超时重新对齐**

- 新增常量 `REQUEST_TIMEOUT = 6`（单次请求）与 `ASYNC_FETCH_TIMEOUT = 15`（含重试的异步等待上限）。
- 重试策略由 `Retry(total=3, backoff_factor=1)` 调整为 `Retry(total=1, backoff_factor=0.5)`，最坏耗时约 12.5s，稳定落在 15s 异步超时之内，不会再出现“协程已超时、线程仍在跑”的情况。
- `switch.py`、`button.py`、`update.py` 中原本**完全不设 timeout** 的 `requests.get/post/put`（一旦设备不响应会永久阻塞 HA executor 线程）全部改为走 `_sync_request`，统一带超时、统一复用会话、统一关闭响应。
- 整轮轮询的外层超时由固定 10s 调整为 `ASYNC_FETCH_TIMEOUT * 3`（45s），与三个请求阶段的最坏耗时匹配。

**5. 顺带修复的缺陷**

- `__init__.py`：`_LOGGER.debug("api_token = " + api_token)` 在 token 为 `None` 时会抛 `TypeError`，改为格式化占位符。
- `__init__.py`：token 为空或为 `10001`（账号密码被拒）时明确抛 `UpdateFailed`，不再带着无效 token 继续请求。
- `__init__.py`：轮询返回 401 时原实现 `return` 会让 `coordinator.data` 变为 `None`，导致实体取值报错；改为抛 `UpdateFailed`，保留上一轮数据。
- `switch.py`：删除 `_check_status` 结尾不可达的 `return`。

v1.0.2 build 20231010
确认了ROM升级

v1.0.1 build 20231001
新增了switch

v1.0.0 build 20230929
暂无，后续升级再写。
