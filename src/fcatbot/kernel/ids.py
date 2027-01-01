"""统一标识：插件 ID、权限节点、账号键。

框架里所有"名字"都收敛到这里定义的三种标识，别处不再各自拼字符串：

===========  ================================  ===========================
标识          形式                              示例
===========  ================================  ===========================
插件 ID       ``[A-Za-z][A-Za-z0-9_-]{0,63}``  ``echo`` / ``NapcatAdapter``
权限节点      ``<插件 ID>:<点分路径>``          ``echo:use`` / ``core:command.help``
账号键        ``<platform>:<account_id>``       ``napcat:12345``
===========  ================================  ===========================

约定
----
- **插件 ID 是唯一主键**：目录名、配置文件名、数据目录、用户数据命名空间、
  事件 ``source``、服务提供者、权限命名空间全部直接使用它——不再做
  ``safe_name`` 之类的二次改写。ID 在发现阶段校验，不合法直接报加载错误。
- **框架自身是保留插件** :data:`CORE`（``core``）：内置命令的 ``plugin`` 字段、
  框架级服务（``user.identity`` / ``user.data``）的提供者都是它。
- **权限节点只有一个分隔符** ``:``：冒号前是命名空间（插件 ID），冒号后是
  点分路径。与 LuckPerms 官方 ``mod:perm`` 约定一致，命令自动派生的节点
  （``echo:command.echo``）与插件手写的短节点（``self.has_permission(u, "use")``
  → ``echo:use``）落在同一命名空间下。
- **账号键**是 ``(platform, account_id)`` 的规范字符串形式，仅用于索引与展示；
  用户的真正主键是统一身份模块里的 uid（见 :mod:`fcatbot.kernel.identity`）。
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "CORE",
    "PLUGIN_ID_PATTERN",
    "InvalidPluginId",
    "account_key",
    "parse_account_key",
    "parse_permission_node",
    "permission_node",
    "validate_plugin_id",
]


#: 框架自身的保留插件 ID。
CORE: Final[str] = "core"

#: 插件 ID 的合法形式：字母开头，其余为字母 / 数字 / 下划线 / 连字符，最长 64。
PLUGIN_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


class InvalidPluginId(ValueError):
    """插件 ID 不符合 :data:`PLUGIN_ID_PATTERN`。"""

    def __init__(self, name: object) -> None:
        self.name = name
        super().__init__(
            f"非法的插件 ID {name!r}：必须以字母开头，只含字母 / 数字 / 下划线 / "
            f"连字符，最长 64 个字符"
        )


def validate_plugin_id(name: str) -> str:
    """校验并原样返回插件 ID；不合法抛 :class:`InvalidPluginId`。

    Raises:
        InvalidPluginId: 形式不合法，或与保留 ID 冲突。
    """
    if not isinstance(name, str) or not PLUGIN_ID_PATTERN.match(name):
        raise InvalidPluginId(name)
    return name


def permission_node(namespace: str, path: str) -> str:
    """拼出权限节点 ``<namespace>:<path>``。

    ``path`` 已含命名空间（含 ``:``）时原样返回，方便插件写全限定节点。

    >>> permission_node("echo", "use")
    'echo:use'
    >>> permission_node("echo", "other:admin")
    'other:admin'
    """
    if not path:
        raise ValueError("权限节点路径不能为空")
    if ":" in path:
        return path
    return f"{namespace}:{path}"


def parse_permission_node(node: str) -> tuple[str, str]:
    """把权限节点拆成 ``(命名空间, 路径)``；没有命名空间时命名空间为空串。"""
    namespace, sep, path = node.partition(":")
    if not sep:
        return "", node
    return namespace, path


def account_key(platform: str, account_id: object) -> str:
    """``(platform, account_id)`` → ``"platform:id"``。"""
    return f"{platform}:{account_id}"


def parse_account_key(key: str) -> tuple[str, str]:
    """``"platform:id"`` → ``(platform, account_id)``；没有冒号时平台为空串。"""
    platform, sep, account_id = key.partition(":")
    if not sep:
        return "", key
    return platform, account_id
