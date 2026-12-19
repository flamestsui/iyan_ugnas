## 绿联NAS(DX4600)

[![Lastest Release](https://img.shields.io/github/release/flamestsui/iyan_ugnas.svg?style=flat)](https://github.com/flamestsui/iyan_ugnas/releases)[![GitHub All Releases](https://img.shields.io/github/downloads/flamestsui/iyan_ugnas/total)](https://github.com/flamestsui/iyan_ugnas/releases)


本应用通过插件接入到HomeAssistant里面。

## 主要功能

- [x] 接入所有硬盘
- [x] 接入所有存储空间
- [x] 设置使用情况
- [ ] 升级

## 说明
v1.0.4 build 20261219
本次更新是**轮询负载与超时治理**：每轮请求 15 → 9，轮询不再重试，按变化频率分层刷新，并补齐初始化失败、卸载、会话过期三条路径上的资源释放。
### 主要变更

- **请求去重（`data_fetcher.py`）**：同一轮内相同 `(path, params)` 只发一次——5 个共享开关复用 `/v1/user/getOfflineName`，指示灯/通电自动开机复用 `/setting/v1/sys/info`；并发用 inflight 任务合并，开关 URL 改为 `(path, params)` 归一化，修掉 token 中 `==` 未编码导致缓存键不一致、系统信息重复请求的问题。
- **超时与重试分层**：轮询用 `Retry(total=0)`，不再刷 `Retry(total=0)` 警告、超时也不翻倍；按钮/开关/固件信息单独用带 1 次重试的会话。单次超时 6s → 10s（实测 `harddisk_temp` 单请求约 4s，是此前超时告警的来源），并发上限 3。
- **分层刷新**：30s 一轮取 4 个轻量接口，60s 一轮取 9 个（加磁盘/存储/硬盘温度/开关）；未刷新的轮次沿用快照，实体不会闪空；首轮全量，首轮失败直接重试而不是静默少建实体。
- **默认轮询间隔 10s → 30s**：仅在配置项未设置 options 时生效，每小时请求数约 5400 → 540。
- **资源释放（`__init__.py`）**：首次刷新失败先 `async_shutdown()` + 关闭连接池再抛 `ConfigEntryNotReady`；卸载时平台未全卸完则保留协调器；轮询/控制两条 Session 统一在卸载时关闭。
- **会话过期**：`code 8013` 抛 `TokenExpiredError`，协调器清 token、重登后重试一次；各处 token 统一向 `coordinator.async_get_token()` 取。
- **开关实体（`switch.py`）**：改 `CoordinatorEntity`，状态取自 `coordinator.data["switch"]`，NAS 侧改动可同步回 HA；操作乐观更新、失败回滚并抛 `HomeAssistantError`（超时 20s）；删除不会执行的 `async_update`。
- **顺带修复**：`sensor.py` 缺键日志 ERROR → DEBUG（无对应槽位/存储属正常）；`nvme1` 前缀恒为空串改为 `nvme1_/nvme2_`；磁盘 `type=0` 误取 "SSD"、`diskplace` 重复写入、非 JSON 响应中断整轮均已修；删除死代码，`async_timeout` → `asyncio.timeout`。

v1.0.3 build 20261218
本次更新是**资源释放专项修复**：任何路径下都关闭 HTTP 响应，会话数由 9 收敛到 1，卸载后不再残留轮询。
### 主要变更

- **响应必关闭**：`_sync_request` 改 `try/finally`，成功、4xx/5xx、解码失败、超时都会 `response.close()`；补上 `put` 支持供按钮复用。
- **会话收敛 9 → 1**：删除从未使用、且每次调用都新建独立会话的 `async_create_clientsession()`；`switch.py`/`button.py`/`update.py` 改为复用 `coordinator._fetcher`。
- **卸载真正释放**：改用 `async_unload_platforms()`，新增 `coordinator.async_shutdown()` 与 `_fetcher.async_close()`，停掉定时器并关闭连接池。
- **超时对齐**：新增 `REQUEST_TIMEOUT = 6` / `ASYNC_FETCH_TIMEOUT = 15`；重试由 `total=3` 降为 `total=1`（最坏 12.5s，落在异步超时内）；原先不设 timeout 的 `requests` 调用全部改走 `_sync_request`；整轮外层超时 10s → 45s。
- **顺带修复**：token 为 `None` 时 `"api_token = " + api_token` 抛 TypeError 改为占位符；token 为空或 `10001` 时明确 `UpdateFailed`；401 改为抛 `UpdateFailed`，不再让 `coordinator.data` 变成 None；删除 `_check_status` 不可达的 `return`。

v1.0.2 build 20231010
确认了ROM升级

v1.0.1 build 20231001
新增了switch

v1.0.0 build 20230929
暂无，后续升级再写。
