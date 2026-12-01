from datetime import datetime

from fcatbot.utils.color import Color


class LogFormats:
    """日志格式系统 - 按风格分类，每种风格支持 message / notice / request / meta_event。

    所有格式化方法均为单行输出。时间戳由 ts 参数控制（默认关闭），
    因为上层 logger（如 logging）通常已自带时间戳。

    调用方式:
        LogFormats.Modern.message(..., ts=True)
        LogFormats.Simple.notice(...)
        LogFormats.Professional.meta_event(..., ts=True)
    """

    @staticmethod
    def _ts(fmt="%H:%M:%S"):
        return datetime.now().strftime(fmt)

    # ==================== 现代风格 ====================
    class Modern:
        """现代风格 - 简洁美观，使用 • 和 ▸ 作为视觉锚点。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            if group_id:
                return (
                    f"{t}{Color.Green}{group_name or f'G{group_id}'}{Color.Reset} "
                    f"{Color.Gray}• {Color.Yellow}{nick} "
                    f"{Color.Gray}({uid}){Color.Cyan} ▸ {Color.Reset}{msg}"
                )
            return (
                f"{t}{Color.Yellow}{nick} "
                f"{Color.Gray}({uid}){Color.Magenta} ▸ {Color.Reset}{msg}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=False,
        ):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            loc = (
                f"{Color.Green}{group_name or f'G{group_id}'}{Color.Reset} "
                f"{Color.Gray}• {Color.Yellow}{notice_type} "
                f"{Color.Gray}({user_id or '-'}){Color.Reset}"
                if group_id
                else f"{Color.Yellow}{notice_type}{Color.Gray} ({user_id or '-'}){Color.Reset}"
            )
            detail_str = f"{Color.Gray} ▸ {Color.Reset}{detail}" if detail else ""
            return f"{t}{Color.Blue}[NOTICE]{Color.Reset} {loc}{detail_str}"

        @staticmethod
        def request(request_type, user_id, comment="", ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            detail = f"{Color.Gray} ▸ {Color.Reset}{comment}" if comment else ""
            return (
                f"{t}{Color.Magenta}[REQUEST]{Color.Reset} "
                f"{Color.Yellow}{request_type}{Color.Gray} ({user_id}){Color.Reset}"
                f"{detail}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            prefix = f"Bot.{self_id} " if self_id else ""
            detail_str = (
                f"{Color.Gray} ▸ {Color.Reset}{prefix}{detail}"
                if (detail or self_id)
                else ""
            )
            return (
                f"{t}{Color.Gray}[META]{Color.Reset} "
                f"{Color.Yellow}{sub_type}{Color.Reset}{detail_str}"
            )

    # ==================== 极简风格 ====================
    class Simple:
        """极简风格 - 最高效，最少字符。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            if group_id:
                return (
                    f"{t}{Color.Green}{group_name or f'G{group_id}'}{Color.Reset} | "
                    f"{Color.Yellow}{nick}{Color.Gray}({uid}){Color.Reset}: {msg}"
                )
            return (
                f"{t}{Color.Magenta}PM{Color.Reset} | "
                f"{Color.Yellow}{nick}{Color.Gray}({uid}){Color.Reset}: {msg}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=False,
        ):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            src = group_name or (f"G{group_id}" if group_id else "-")
            return (
                f"{t}{Color.Blue}[N]{Color.Reset} {Color.Yellow}{notice_type}{Color.Reset} | "
                f"{Color.Green}{src}{Color.Reset} | "
                f"{Color.Gray}{user_id or '-'}{Color.Reset} | {detail}"
            )

        @staticmethod
        def request(request_type, user_id, comment="", ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            return (
                f"{t}{Color.Magenta}[R]{Color.Reset} {Color.Yellow}{request_type}{Color.Reset} | "
                f"{Color.Gray}{user_id}{Color.Reset} | {comment}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            sid = f"Bot.{self_id} " if self_id else ""
            return (
                f"{t}{Color.Gray}[M]{Color.Reset} {Color.Yellow}{sub_type}{Color.Reset} | "
                f"{sid}{detail}"
            )

    # ==================== 专业风格 ====================
    class Professional:
        """专业风格 - 固定宽度对齐，适合监控。ts=True 时带时间戳。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=True):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            if group_id:
                return (
                    f"{t}{Color.Green}[MSG]{Color.Reset} "
                    f"{Color.White}{group_name or f'G{group_id}':<15} "
                    f"{Color.Yellow}{nick:<10} "
                    f"{Color.Gray}({uid}){Color.Reset} : {msg}"
                )
            return (
                f"{t}{Color.Magenta}[PVT]{Color.Reset} "
                f"{Color.Yellow}{nick:<10} {Color.Gray}({uid}){Color.Reset} : {msg}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=True,
        ):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            src = group_name or (f"G{group_id}" if group_id else "Private")
            return (
                f"{t}{Color.Blue}[NTC]{Color.Reset} "
                f"{Color.Yellow}{notice_type:<12} {Color.White}{src:<15} "
                f"{Color.Gray}({user_id or '-':>10}){Color.Reset} : {detail}"
            )

        @staticmethod
        def request(request_type, user_id, comment="", ts=True):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            return (
                f"{t}{Color.Magenta}[REQ]{Color.Reset} "
                f"{Color.Yellow}{request_type:<10} "
                f"{Color.Gray}({user_id:>10}){Color.Reset} : {comment}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=True):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            sid = f"Bot.{self_id} " if self_id else ""
            return (
                f"{t}{Color.Gray}[MET]{Color.Reset} "
                f"{Color.Yellow}{sub_type:<12}{Color.Reset} : {sid}{detail}"
            )

    # ==================== 调试风格 ====================
    class Debug:
        """调试风格 - 字段完整，ts=True 时带毫秒时间戳。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=True):
            t = (
                f"{Color.Gray}{LogFormats._ts('%H:%M:%S.%f')[:-3]}{Color.Reset} | "
                if ts
                else ""
            )
            if group_id:
                return (
                    f"{t}{Color.Blue}Type:Group{Color.Reset} | "
                    f"{Color.Green}Name:{group_name}{Color.Reset} | "
                    f"{Color.Yellow}User:{nick}{Color.Reset} | "
                    f"{Color.Cyan}UID:{uid}{Color.Reset} | "
                    f"{Color.White}Msg:{msg}{Color.Reset}"
                )
            return (
                f"{t}{Color.Magenta}Type:Private{Color.Reset} | "
                f"{Color.Yellow}User:{nick}{Color.Reset} | "
                f"{Color.Cyan}UID:{uid}{Color.Reset} | "
                f"{Color.Green}Msg:{msg}{Color.Reset}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=True,
        ):
            t = (
                f"{Color.Gray}{LogFormats._ts('%H:%M:%S.%f')[:-3]}{Color.Reset} | "
                if ts
                else ""
            )
            return (
                f"{t}{Color.Blue}Type:Notice{Color.Reset} | "
                f"{Color.Yellow}SubType:{notice_type}{Color.Reset} | "
                f"{Color.Cyan}User:{user_id or '-'}{Color.Reset} | "
                f"{Color.Green}Group:{group_id or '-'}{Color.Reset} | "
                f"{Color.White}Data:{detail}{Color.Reset}"
            )

        @staticmethod
        def request(request_type, user_id, comment="", ts=True):
            t = (
                f"{Color.Gray}{LogFormats._ts('%H:%M:%S.%f')[:-3]}{Color.Reset} | "
                if ts
                else ""
            )
            return (
                f"{t}{Color.Magenta}Type:Request{Color.Reset} | "
                f"{Color.Yellow}SubType:{request_type}{Color.Reset} | "
                f"{Color.Cyan}User:{user_id}{Color.Reset} | "
                f"{Color.White}Comment:{comment}{Color.Reset}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=True):
            t = (
                f"{Color.Gray}{LogFormats._ts('%H:%M:%S.%f')[:-3]}{Color.Reset} | "
                if ts
                else ""
            )
            sid = f"SelfID:{self_id} " if self_id else ""
            return (
                f"{t}{Color.Gray}Type:Meta{Color.Reset} | "
                f"{Color.Yellow}SubType:{sub_type}{Color.Reset} | "
                f"{sid}{Color.White}Data:{detail}{Color.Reset}"
            )

    # ==================== 紧凑风格（替代 Protocol） ====================
    class Compact:
        """紧凑风格 - 键值对单行，信息密度高。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            if group_id:
                return (
                    f"{t}{Color.Gray}[MSG]{Color.Reset} "
                    f"{Color.Blue}G={group_name or group_id}{Color.Reset} "
                    f"{Color.Yellow}F={nick}{Color.Reset} "
                    f"{Color.Cyan}U={uid}{Color.Reset} "
                    f"{Color.White}L={len(str(msg))}{Color.Reset} "
                    f"{Color.Magenta}D={msg}{Color.Reset}"
                )
            return (
                f"{t}{Color.Gray}[MSG]{Color.Reset} "
                f"{Color.Magenta}P=1{Color.Reset} "
                f"{Color.Yellow}F={nick}{Color.Reset} "
                f"{Color.Cyan}U={uid}{Color.Reset} "
                f"{Color.White}L={len(str(msg))}{Color.Reset} "
                f"{Color.Magenta}D={msg}{Color.Reset}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=False,
        ):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            return (
                f"{t}{Color.Gray}[NTC]{Color.Reset} "
                f"{Color.Blue}T={notice_type}{Color.Reset} "
                f"{Color.Yellow}U={user_id or '-'}{Color.Reset} "
                f"{Color.Green}G={group_name or group_id or '-'}{Color.Reset} "
                f"{Color.White}D={detail}{Color.Reset}"
            )

        @staticmethod
        def request(request_type, user_id, comment="", ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            return (
                f"{t}{Color.Gray}[REQ]{Color.Reset} "
                f"{Color.Blue}T={request_type}{Color.Reset} "
                f"{Color.Yellow}U={user_id}{Color.Reset} "
                f"{Color.White}C={comment}{Color.Reset}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            sid = f"S={self_id} " if self_id else ""
            return (
                f"{t}{Color.Gray}[MET]{Color.Reset} "
                f"{Color.Blue}T={sub_type}{Color.Reset} "
                f"{sid}{Color.White}D={detail}{Color.Reset}"
            )

    # ==================== 标签风格 ====================
    class Tag:
        """标签风格 - 方括号类型标识，清晰明确。"""

        @staticmethod
        def message(group_id, nick, uid, msg, group_name=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            if group_id:
                return (
                    f"{t}{Color.Gray}[{Color.Green}GROUP{Color.Gray}] "
                    f"{Color.Blue}{group_name or f'G{group_id}'}{Color.Gray}: "
                    f"{Color.Yellow}{nick}{Color.Gray}[{uid}]{Color.Reset} » {msg}"
                )
            return (
                f"{t}{Color.Gray}[{Color.Magenta}PRIVATE{Color.Gray}] "
                f"{Color.Yellow}{nick}{Color.Gray}[{uid}]{Color.Reset} » {msg}"
            )

        @staticmethod
        def notice(
            notice_type,
            user_id=None,
            group_id=None,
            group_name=None,
            detail="",
            ts=False,
        ):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            src = group_name or (f"G{group_id}" if group_id else "PRIVATE")
            return (
                f"{t}{Color.Gray}[{Color.Blue}NOTICE{Color.Gray}] "
                f"{Color.Yellow}{notice_type}{Color.Gray}: "
                f"{Color.Green}{src}{Color.Gray}[{user_id or '-'}]{Color.Reset} » {detail}"
            )

        @staticmethod
        def request(request_type, user_id, comment="", ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            return (
                f"{t}{Color.Gray}[{Color.Magenta}REQUEST{Color.Gray}] "
                f"{Color.Yellow}{request_type}{Color.Gray}: "
                f"{Color.Gray}[{user_id}]{Color.Reset} » {comment}"
            )

        @staticmethod
        def meta_event(sub_type, detail="", self_id=None, ts=False):
            t = f"{Color.Gray}{LogFormats._ts()}{Color.Reset} " if ts else ""
            sid = f"[{self_id}] " if self_id else ""
            return (
                f"{t}{Color.Gray}[{Color.Gray}META{Color.Gray}] "
                f"{Color.Yellow}{sub_type}{Color.Gray}: "
                f"{sid}{Color.Reset}» {detail}"
            )


# ================ 预览函数 ================
def preview_all_styles():
    """预览所有保留风格"""
    print(f"{Color.White}{Color.Bold}=== 日志风格预览 ==={Color.Reset}\n")

    # 用 dict 明确每个事件的参数，避免位置展开与 ts 冲突
    cases = [
        (
            "message",
            dict(
                group_id=123456,
                nick="User123",
                uid=10001,
                msg="这是一个测试消息",
                group_name="测试群组",
            ),
        ),
        (
            "notice",
            dict(
                notice_type="group_upload",
                user_id=10001,
                group_id=123456,
                group_name="测试群组",
                detail="file=xxx.zip",
            ),
        ),
        (
            "request",
            dict(request_type="friend", user_id=20002, comment="你好，请求加好友"),
        ),
        (
            "meta_event",
            dict(
                sub_type="lifecycle", detail="Bot.123456789 上线", self_id="123456789"
            ),
        ),
    ]

    styles = [
        ("Modern", "现代风格"),
        ("Simple", "极简风格"),
        ("Professional", "专业风格"),
        ("Debug", "调试风格"),
        ("Compact", "紧凑风格"),
        ("Tag", "标签风格"),
    ]

    for style_name, style_desc in styles:
        print(f"{Color.Cyan}{style_desc} ({style_name}):{Color.Reset}")
        Style = getattr(LogFormats, style_name)

        for label, kwargs in cases:
            fn = getattr(Style, label)
            print(f"  {Color.Gray}{label}:{Color.Reset}")
            print(f"    {fn(**kwargs, ts=False)}")
            print(f"    {fn(**kwargs, ts=True)}")

        print()


if __name__ == "__main__":
    preview_all_styles()
