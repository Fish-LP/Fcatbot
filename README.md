# Fcatbot

可插拔的 asyncio 应用框架 —— Python 3.13+

Fcatbot 是一个以插件为核心扩展单元的 **asyncio 应用框架**：事件总线、插件生命周期、命令系统、权限、服务注册与统一身份都在平台无关的内核里，具体平台（聊天协议、硬件、外部 API）全部由插件接入。它最初面向即时通讯场景，参考 [mirai](https://github.com/mamoe/mirai) 的三层架构与双轨事件模型，但内核不包含任何"机器人"概念。

---

## 特性

- **三层架构**：`kernel`（平台无关内核）/ `adapter`（连接件基座）/ `frontend`（控制台、WebUI）。依赖方向严格单向：`adapter → kernel`、`frontend → app 公开 API`。
- **两阶段事件管线**：连接件发布 `RawEvent`（原始帧）→ 适配器插件解析并发布强类型平台事件；业务插件订阅强类型事件或原始事件通道。
- **双轨事件订阅**：按事件类（`isinstance` 继承匹配）或事件名（`fnmatch` 通配，如 `raw.*`）订阅，共享优先级、`once`、`filter` 语义。
- **单 worker 串行事件总线**：优先级降序分发、`event.cancel()` 中断后续订阅者、队列背压、嵌套发布自动内联展开（避免死锁）。
- **统一生命周期**：插件只有 `on_load / on_enable / on_disable / on_unload / on_config_changed` 一套钩子，每个钩子写成 `def` 或 `async def` 都可以；后台任务、事件订阅与清理回调登记在插件作用域里，停用时自动清理。
- **统一标识**：插件 ID 同时是目录名、配置文件名、数据目录、权限命名空间与事件来源；权限节点只有一个形式 `<插件 ID>:<路径>`；用户的主键是跨平台的统一 uid，权限与用户数据都挂在 uid 上。
- **声明式插件体系**：`@on_event` 叠加式事件订阅、`@console_command` 命令声明、`provides` 服务导出、`depends_on` 依赖声明（拓扑排序、缺失 / 循环 / 失败传播都有明确语义）；三模式加载（包 / 单文件 / ZIP）。
- **命令系统**：命令树（子命令嵌套）、Tab 补全、来源感知（`CommandContext`）、权限节点自动派生；处理器同步或异步均可。
- **多后端权限**：`PermissionService` 协议；内置 `allow_all` / `null` / `luckperms`（基于 [luckperms-python](https://github.com/Fish-LP/LuckPerms-Python)）；附带与官方结构对齐的 `lp` 命令集。
- **连接件基座**：正向 WebSocket 客户端 / HTTP 回调服务器；自动重连、心跳、帧级旁路监听。
- **WebUI 管理界面**：插件启停、YAML 配置编辑（保存即热加载）、WebSocket 控制台、可选登录认证。
- **无头嵌入**：`await app.start()` / `await app.stop()` 是公开的启动 / 停止入口，测试与嵌入场景不需要控制台。

---

## 快速开始

### 安装

```bash
python -m venv .venv
# Windows
.venv\Scripts\Activate.ps1
# POSIX
source .venv/bin/activate

pip install -e ".[dev]"
```

### 启动

```bash
fcatbot                         # 等价于 python -m fcatbot.app run
fcatbot run -c config/app.yaml  # 指定配置文件
fcatbot run -d                  # 调试模式
```

除"到哪去找配置文件"以外，**全部运行参数均来自 `config/app.yaml`**：

- `webui`（`enabled` / `host` / `port` / `password` / `secret_key` / `session_ttl` / `cookie_secure`）
- `transport.connections[]`（多连接件实例，每项自带 `name` / `platform` / `mode` / `enabled`）
- `permissions`（`allow_all` / `null` / `luckperms`）
- `plugins.dirs` / `plugins.enabled` / `plugins.disabled`

> 首次启动时若 `config/app.yaml` 缺失，会按内置默认值自动生成一份（已存在则**绝不覆盖**）。
>
> WebUI 的 `password` 留空时，启动时会随机生成 12 位密码并在 WebUI 启动**之前**打印到本地控制台（不经 logging，避免被广播给 WebSocket 客户端）。

控制台输入 `help` 查看命令，`exit` / `quit` 退出。

---

## 目录结构

```
src/fcatbot/
├── __init__.py          # 公共 API（插件作者唯一入口）
├── app.py               # FcatbotApp 装配 + CLI
├── builtin.py           # 内置命令（help / plugins / reload / services / config / health）
├── lp_commands.py       # lp 权限管理命令集
├── adapter/
│   ├── transports.py    # Transport 协议 + 正向 WS / HTTP 连接件
│   └── spec.py          # TransportSpec（连接件实例描述）
├── kernel/
│   ├── ids.py           # 统一标识：插件 ID / 权限节点 / 账号键
│   ├── hooks.py         # 同步 / 异步单入口分发
│   ├── events.py        # Event 族 / EventBus / EventChannel
│   ├── plugins.py       # FcatbotPlugin：统一生命周期 + 作用域 + 装配
│   ├── manager.py       # PluginManager：发现 / 依赖 / 启停 / 重载 / 配置
│   ├── loader.py        # 三模式插件加载器
│   ├── decorators.py    # @on_event
│   ├── commands.py      # CommandRegistry / CommandSpec / CommandContext
│   ├── router.py        # CommandRouter（命令统一入口）
│   ├── args.py          # 命令参数解析流（CommandArgs）
│   ├── permissions.py   # PermissionService 协议与实现
│   ├── services.py      # ServiceRegistry（跨插件服务）
│   ├── identity.py      # 跨平台统一身份
│   ├── userdata.py      # 挂在 uid 上的用户数据
│   ├── stone.py         # PluginConfig / PluginData（声明式 + 持久化）
│   └── entities.py      # Bot / Contact 实体抽象
├── frontend/            # prompt_toolkit 控制台、Tab 补全、终端渲染
├── webui/               # aiohttp 管理界面
├── tools/               # 插件脚手架、APIClient 基座
└── utils/               # 日志、颜色、参数工具
```

> **导入路径约定**：框架代码只使用规范路径（`fcatbot.kernel.*` / `fcatbot.frontend.*` 等）；插件作者请统一使用公共 API `from fcatbot import ...`。

---

## 配置

`config/app.yaml` 关键字段：

```yaml
default_language: zh-CN

console:
  prefix: "/"
  allow_without_prefix: true

plugins:
  dirs: ["plugins"]
  # enabled / disabled 都不写 → 启用全部已发现的插件。
  # enabled: [echo, weather]   # 白名单（只启用列出的）
  # disabled: [noisy]          # 黑名单
  data_dir: "data"

permissions:
  backend: luckperms    # luckperms | allow_all | null
  data_dir: data/permissions
  default_group: default
  console_user: console

transport:
  connections:
    - name: napcat-main
      platform: napcat
      mode: forward_ws
      enabled: true
      forward_ws:
        url: "ws://127.0.0.1:3001"
        token: ""
        reconnect: true
        heartbeat: 30.0
    # - name: http-main
    #   platform: demo
    #   mode: http
    #   http: {host: 127.0.0.1, port: 8080, path: /}

webui:
  enabled: true
  host: 127.0.0.1
  port: 8765
  password: ""          # 留空 → 启动时随机生成并打印到本地控制台
  auth_enabled: true
  secret_key: ""
  session_ttl: 604800
  cookie_secure: false
```

**权限后端说明**：

- `allow_all`：开发模式，全部放行；**生产环境请勿使用**；
- `null`：全部拒绝；
- `luckperms`：接入 [luckperms-python](https://github.com/Fish-LP/LuckPerms-Python)，支持组继承、通配符、上下文、临时权限。首次启动可用 `lp root <用户ID>`（仅控制台）引导根管理员。

---

## 插件开发

### 脚手架

```bash
fcatbot new-plugin my_plugin                       # 包模式（plugins/my_plugin/）
fcatbot new-plugin my_plugin --mode single         # 单文件（plugins/my_plugin.py）
fcatbot new-plugin my_plugin --no-config           # 不生成配置文件
```

### 最小插件

```python
# plugins/my_plugin/__init__.py
from fcatbot import Event, FcatbotPlugin, console_command, on_event


class MyPlugin(FcatbotPlugin):
    name = "my_plugin"            # 插件 ID：目录名 / 配置文件 / 权限命名空间都用它
    version = "1.0.0"
    description = "我的插件"

    default_config = {"reply": "pong"}

    def on_enable(self) -> None:               # 同步钩子；写成 async def 也可以
        self.create_task(self._poll(), name="poll")

    async def on_disable(self) -> None:
        await self.publish("my_plugin.stopping")

    @on_event("demo.message")
    async def on_message(self, event: Event) -> None:
        if await self.has_permission_for(event, "use"):   # 检查 my_plugin:use
            await self.publish("my_plugin.reply", self.config["reply"])

    @console_command("ping", help="Ping")      # 权限节点自动派生 my_plugin:command.ping
    def cmd_ping(self, args: list[str]) -> str:
        return self.config["reply"]

    async def _poll(self) -> None:             # 随插件停用自动取消
        while True:
            await asyncio.sleep(60)
```

`config/plugins/my_plugin.yaml` 缺失时按 `default_config` 自动生成；`self.config` 在 `on_load` 之前就已可用（默认值与文件值已合并）。声明 `config_model = MyPydanticModel` 即可得到强类型配置，校验失败会以可读的逐字段错误阻止启用。

### 生命周期

```
on_load      配置已注入、provides 服务已注册；尚未订阅事件 / 注册命令
    │
[装配]       框架订阅 @on_event、注册 @console_command
    │
on_enable    事件与命令已生效 → 启动后台任务（self.create_task）
    │
│  …… 运行 ……
    │
on_disable   事件与命令仍生效 → 收敛状态、刷盘、通知下线
    │
[拆卸]       框架取消后台任务、退订事件、注销命令与服务、执行 push_cleanup 登记的清理
    │
on_unload    一切已拆卸 → 释放外部资源
```

- 每个钩子都可以是 `def` 或 `async def`，框架统一 `await` 分发（`fcatbot.kernel.hooks.invoke`）。
- 失败隔离：`on_load` 失败 → 不装配；`on_load` 之后的任一步失败 → 完整回滚并调用 `on_unload`；`on_disable` / `on_unload` 抛异常只记录日志，**拆卸照常完成**。
- `on_config_changed(old, new)`：运行期重新加载了本插件的配置（WebUI 保存或 `config reload`）。

### 作用域

| 资源 | 登记方式 | 停用时 |
|------|----------|--------|
| 后台任务 | `self.create_task(coro, name=...)` | 自动取消并等待 |
| 事件订阅 | `@on_event(...)` 或 `self.subscribe(spec, handler, ...)` | 自动退订 |
| 清理回调 | `self.push_cleanup(fn)`（同步或异步，后进先出） | 在 `on_disable` 之后、`on_unload` 之前执行 |

### 事件订阅：`@on_event` 可叠加

一个方法可叠加多个 `@on_event`，每个声明独立生效，各自可带 `priority` / `once` / `filter`：

```python
@on_event("demo.message.group")
@on_event("demo.message.private", priority=40, filter=lambda e: e.data.startswith("!"))
async def on_message(self, event: Event) -> None:
    ...
```

### 标识与权限

| 标识 | 形式 | 示例 |
|------|------|------|
| 插件 ID | `[A-Za-z][A-Za-z0-9_-]{0,63}`，同时是目录名 / 配置文件名 / 数据目录 / 权限命名空间 / 事件 `source` | `my_plugin` |
| 权限节点 | `<插件 ID>:<点分路径>`；短名自动补全 | `my_plugin:use`、`core:command.help` |
| 账号键 | `<platform>:<account_id>` | `napcat:12345` |
| 统一 uid | `U-<32 位十六进制>`，权限与用户数据的主键 | `U-2156dad3...` |

```python
await self.has_permission(subject, "use", context={"group_id": "1"})  # 原语
await self.has_permission_for(event, "use")                           # 从事件解析主体
uid = self.uid_of_event(event)                                       # 事件发送者的 uid
self.identity.ensure(platform, account_id)                           # 见到即建档
self.userdata.get(uid, "score")                                      # 本插件命名空间的数据
```

事件 → 主体的解析经过适配器注册的翻译器（服务名 `translator.<event.source>`，实现 `permission_subject` / `permission_context`），再把 `(platform, account_id)` 归到统一 uid。因此同一个人的多个平台账号在合并后共享权限与数据。

### 约定

| 主题 | 约定 |
|------|------|
| 导入 | 只用公共 API `from fcatbot import ...` |
| 配置 | `default_config` 声明默认值，`config_model` 声明强类型；文件 `config/plugins/<id>.yaml` |
| 数据 | 与配置分离：`self.ensure_data_dir()` → `data/plugins/<id>/` |
| 服务 | `provides = {"<id>.api": None}` 导出；`self.get_service("<id>.api")` 获取 |
| 依赖 | `depends_on = ["other_plugin"]`（列表或带版本约束的映射） |
| 框架注入 | `self.bus` / `self.services` / `self.commands` / `self.permissions` / `self.identity` / `self.config` / `self.app_config` / `self.data_dir` / `self.transports` / `self.debug` 在启用期间只读可用 |

---

## 内置命令

| 命令 | 说明 |
|------|------|
| `help [命令\|插件] [-p N]` | 命令列表 / 详情（分页、分组、宽度感知渲染） |
| `plugins [-a]` | 列出启用中的插件（`-a` 含全部已发现） |
| `scan` | 重新扫描插件目录（发现新插件，不启用） |
| `enable / disable <id>` | 运行时启用 / 停用插件 |
| `reload <id>\|all` | 热重载插件（停用 → 重新导入 → 启用） |
| `info <id>` | 查看插件详情 |
| `errors` | 列出加载 / 启用错误 |
| `services` | 列出已注册服务 |
| `config reload` | 重新读取 `app.yaml` 与所有插件的配置 |
| `status` | 框架总体状态 |
| `health` | 插件健康状态（`health()` 同步或异步均可） |
| `exit` / `quit` | 退出（控制台本地处理） |
| `lp ...` | 权限管理命令集（官方 LuckPerms 结构 + 扩展） |

**`lp` 常用命令**：

- 通用：`lp info` / `lp sync` / `lp check <用户|me> <节点> [key=value ...]` / `lp verbose [on|record|off|upload]` / `lp tree <用户|组> [depth]`
- 用户：`lp user <用户|me> info|permission|parent|meta|promote|demote|showtracks ...`
- 组：`lp group <组> info|permission|parent|meta|setweight|setdisplayname|showtracks|create ...`
- 轨道：`lp track <轨道> info|append|insert|remove|clear|create ...`
- 组 / 轨道管理：`lp creategroup|deletegroup|listgroups`、`lp createtrack|deletetrack|listtracks`
- 扩展：`lp root <用户ID>`（仅控制台）、`lp editor` + `lp applyedits <code>`（Web Editor）、`me` / `self`（聊天来源解析为执行者）

---

## 架构概览

### 分层与依赖

```
frontend  ─┐
           ├─→ app ─→ kernel
adapter   ─┘
```

- **`kernel`**：平台无关内核。事件总线、插件基类与管理器、命令系统、权限协议、服务注册、统一身份。不依赖 `adapter` / `frontend`。
- **`adapter`**：连接件基座。提供 `Transport` 协议与内置连接件（正向 WS / HTTP），向总线发布 `RawEvent`；协议解析、`Bot` / `Contact` 维护、平台事件发布由适配器插件实现。
- **`frontend`**：控制台、Tab 补全、WebUI、终端渲染。只使用 `app` 公开 API 与总线。

### 事件总线

- **双轨订阅**：`bus.subscribe(MessageEvent, handler)`（按类型继承匹配）或 `bus.subscribe("raw.*", handler)`（`fnmatch` 通配）。
- **单 worker 串行分发**：优先级降序（同优先级按注册顺序）；`event.cancel()` 中断后续订阅者；队列满时 `await put` 背压。
- **发布语义**：`await publish(event)` 等待分发完成并返回事件本身；`publish_nowait(event)` 仅入队；处理器内的嵌套发布自动内联展开。
- **`EventChannel`**：不可变、链式的订阅视图；`parent_scope(scope)` 绑定生命周期，作用域关闭时自动取消订阅。

### 无头嵌入

```python
from fcatbot.app import FcatbotApp

app = FcatbotApp(Path("config/app.yaml"), [Path("plugins")])
await app.start()                 # 总线 → 内置命令 → 发现并启用插件 → 连接件 → WebUI
...
await app.stop()                  # 逆序停止；幂等
```

`fcatbot` CLI 做的就是 `start()` + 控制台 + 等待停止信号 + `stop()`。

---

## 测试

```bash
python -m pytest tests -q
```

测试套件只依赖本仓库：不读取外部插件目录、不访问网络、不用固定 `sleep` 等待"大概好了"。`tests/conftest.py` 提供无头宿主（`Workspace`）、最小插件管理器与常用假插件源码。

---

## 许可

MIT

---

## 致谢

- [luckperms-python](https://github.com/Fish-LP/LuckPerms-Python) —— 权限存储与检查
- [aiohttp](https://github.com/aio-libs/aiohttp) —— 异步 HTTP / WebSocket
- [prompt_toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit) —— 交互式控制台
- [mirai](https://github.com/mamoe/mirai) —— 架构设计参考
