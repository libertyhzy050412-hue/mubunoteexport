"""V2 核心共享工具、常量和错误类型。

本模块不包含 Playwright 页面操作，也不创建本地文件。
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit


INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MULTISPACE = re.compile(r"[ \t]+")
BLOCKED_MARKERS = (
    "验证码",
    "人机验证",
    "安全验证",
    "captcha",
    "访问受限",
    "操作频繁",
    "请求过于频繁",
    "登录限制",
    "异常访问",
    "请完成验证",
)
BLOCKED_UI_SELECTORS = (
    'iframe[src*="captcha" i]',
    'iframe[src*="verify" i]',
    '[id*="captcha" i]',
    '[class*="captcha" i]',
    '[data-testid*="captcha" i]',
    '[id*="challenge" i]',
    '[class*="challenge" i]',
    '[data-testid*="challenge" i]',
    '[class*="security-check" i]',
    '[data-testid*="security-check" i]',
)
NAV_NAMES = {
    "我的文档",
    "最近编辑",
    "星标",
    "回收站",
    "模板",
    "设置",
    "帮助",
    "登录",
    "登录/注册",
    "新建",
    "新建文档",
    "新建文件夹",
}
RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
MAX_FOLDER_DEPTH = 64


class MubuExporterError(Exception):
    """可预期的页面读取或导出错误。"""


class LoginRequiredError(MubuExporterError):
    pass


class PageBlockedError(MubuExporterError):
    pass


class NoteExtractionError(MubuExporterError):
    pass


class ListContainerNotFoundError(MubuExporterError):
    pass


class NavigationStateUnchangedError(MubuExporterError):
    pass


class EntryNotFoundError(MubuExporterError):
    pass


class ManifestValidationError(MubuExporterError):
    pass


class StopRequested(MubuExporterError):
    pass


def clean_visible_text(value: str) -> str:
    """清理 DOM 可见文本，不改变主要文字内容。"""

    value = unescape(value or "")
    value = value.replace("\u00a0", " ").replace("\u200b", "")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [MULTISPACE.sub(" ", line).strip() for line in value.split("\n")]
    return "\n".join(line for line in lines if line)


def safe_component(value: str, default: str = "未命名") -> str:
    """生成 Windows 可用的文件名或目录名。"""

    value = clean_visible_text(value).replace("\n", " ").strip()
    value = INVALID_FILENAME_CHARS.sub("_", value)
    value = value.rstrip(" .")
    if not value or value in {".", ".."}:
        value = default
    if value.upper().split(".", 1)[0] in RESERVED_WINDOWS_NAMES:
        value = f"_{value}"
    return value[:180].rstrip(" .") or default


def safe_source_url(url: str) -> str:
    """仅保留来源链接的页面部分，避免把查询参数带入 Markdown。"""

    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        return url


def route_path(url: str) -> str:
    """返回 URL 路径，不暴露查询参数或片段。"""

    try:
        return urlsplit(url).path.rstrip("/").casefold() or "/"
    except ValueError:
        return ""


def is_app_route(url: str) -> bool:
    path = route_path(url)
    return path == "/app" or path.startswith("/app/")


def is_document_route(url: str) -> bool:
    path = route_path(url)
    return (
        path == "/doc"
        or path.startswith("/doc/")
        or path == "/document"
        or path.startswith("/document/")
    )


def yaml_quote(value: str) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def is_blocked_text(text: str) -> bool:
    lowered = text.casefold()
    return any(marker.casefold() in lowered for marker in BLOCKED_MARKERS)


def normalize_level(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(parsed, 0)


def same_origin_url(current_url: str, href: str) -> Optional[str]:
    """仅接受当前幕布页面同源的普通链接。"""

    if not href or href.strip().lower().startswith(("javascript:", "mailto:", "data:")):
        return None
    try:
        absolute = urljoin(current_url, href.strip())
        current = urlsplit(current_url)
        target = urlsplit(absolute)
        if target.scheme not in {"http", "https"}:
            return None
        if target.netloc != current.netloc:
            return None
        # locator 只保留可见页面路径，避免把查询参数中的凭证类信息写入
        # Manifest、日志或后续导出来源链接。
        return urlunsplit((target.scheme, target.netloc, target.path, "", ""))
    except ValueError:
        return None


__all__ = [
    "BLOCKED_MARKERS",
    "BLOCKED_UI_SELECTORS",
    "EntryNotFoundError",
    "INVALID_FILENAME_CHARS",
    "ListContainerNotFoundError",
    "MAX_FOLDER_DEPTH",
    "ManifestValidationError",
    "MubuExporterError",
    "MULTISPACE",
    "NAV_NAMES",
    "NoteExtractionError",
    "PageBlockedError",
    "RESERVED_WINDOWS_NAMES",
    "StopRequested",
    "clean_visible_text",
    "is_app_route",
    "is_blocked_text",
    "is_document_route",
    "normalize_level",
    "route_path",
    "safe_component",
    "safe_source_url",
    "same_origin_url",
    "yaml_quote",
]
