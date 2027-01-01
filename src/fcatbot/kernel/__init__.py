"""Fcatbot 内核: 平台无关的核心抽象。

模块:
- ``ids``          统一标识（插件 ID / 权限节点 / 账号键）
- ``hooks``        同步 / 异步单入口分发
- ``events``       事件基类族 / EventBus / EventChannel
- ``plugins``      FcatbotPlugin 基类（统一生命周期 + 作用域 + 装配）
- ``manager``      PluginManager（发现 / 依赖 / 启停 / 重载 / 配置）
- ``loader``       三模式插件加载器（包 / 单文件 / ZIP）
- ``decorators``   ``@on_event``
- ``commands``     CommandRegistry / CommandSpec / CommandContext
- ``router``       命令系统唯一入口
- ``args``         命令参数解析
- ``permissions``  PermissionService 协议与实现（AllowAll / Null / LuckPerms）
- ``services``     ServiceRegistry（跨插件服务）
- ``identity``     跨平台统一身份
- ``userdata``     挂在 uid 上的用户数据
- ``stone``        PluginConfig / PluginData（配置与运行时数据）
- ``entities``     Bot / Contact 等实体抽象

依赖规则: 内核不依赖 adapter / frontend；跨层共享的抽象在这里定义。
"""
