"""唯一一处脱敏实现：凭据、会话、私人路径与用户正文的统一剥离。

在这个模块出现之前，仓库里有三套各写各的脱敏：`media_source/yt_dlp_runner.py`
的正则表（只用在一条 `logger.warning` 上）、`whisper_transcribe/transcriber.py`
的 `_redact_command`（按「取值长得像不像 flag」判断），以及 `gui/` 侧压根没有。
于是同一类秘密在一个子系统里被挡住、在另一个子系统里原样落进日志文件。

这里提供两个正交的入口：

- `redact_text`：面向**自由文本**——上游响应体、子进程 stderr、异常消息。
  既做通用形态匹配（`_SECRET_PATTERNS`），也接受调用方已知的具体秘密值
  （`extra_secrets`）。后者是最强的一道：不依赖秘密长成什么样。
- `redact_command`：面向**命令行数组**——渲染出「形状」而不泄露取值。
  取值是否保留由 flag 白名单决定，**不再**由取值本身是否以 `-` 开头决定。

两个函数都是纯函数、无 Qt 依赖、无日志副作用，可以在任何层调用。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Iterable, Sequence

#: 通用替代文本。自由文本脱敏统一用这个串，便于测试断言「脱敏真的跑过」。
REDACTED = "[redacted]"

#: 命令行渲染用的替代文本。与 `REDACTED` 刻意不同：一个是「这里原本有个秘密」，
#: 另一个是「这个取值被整体换掉了」，日志里能一眼区分是哪条路径处理的。
REDACTED_VALUE = "<redacted>"

# The old cookie-file pattern started a greedy ``\S*`` at every character.
# On a long token with no cookie filename that repeatedly rescanned the suffix.
_COOKIE_TOKEN = re.compile(r"\S+")
_COOKIE_SEGMENT = re.compile(r"[\w.-]+")
_COOKIE_NAME = re.compile(r"cookies?", re.IGNORECASE)
_COOKIE_SUFFIX = re.compile(r"\.txt", re.IGNORECASE)


def _redact_cookie_token(match: re.Match[str]) -> str:
    r"""Match the original greedy cookie-file rule in linear time per token.

    ``[\w.-]*`` cannot cross a segment boundary. In each segment the first
    cookie marker makes every later .txt eligible; the last eligible suffix in
    the entire token is where the old greedy pattern would stop.
    """
    token = match.group()
    end = -1
    for segment in _COOKIE_SEGMENT.finditer(token):
        marker = _COOKIE_NAME.search(token, segment.start(), segment.end())
        if marker is None:
            continue
        for suffix in _COOKIE_SUFFIX.finditer(token, marker.end(), segment.end()):
            end = suffix.end()
    return "[redacted-cookie-file]" + token[end:] if end >= 0 else token


#: 任何可能携带会话、令牌、凭据或私人路径的形态。
#:
#: 顺序有意义：先处理带上下文的形态（`--cookies <path>`、`Cookie:`、
#: `key=value`），再处理裸值形态（`sk-...`），避免后者把前者的上下文吃掉。
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    # ``--cookies <path>`` / ``--cookies-from-browser``，以及任何 cookies*.txt 路径。
    (re.compile(r"(--cookies(?:-from-browser)?[= ])\S+", re.IGNORECASE), r"\1" + REDACTED),
    (_COOKIE_TOKEN, _redact_cookie_token),
    (re.compile(r"(Cookie:\s*)[^;\r\n]+", re.IGNORECASE), r"\1" + REDACTED),
    # ``Authorization: Bearer xxx`` 与任何裸 Bearer 令牌。
    (re.compile(r"(Bearer\s+)[^\s\"',;]+", re.IGNORECASE), r"\1" + REDACTED),
    # ``key=value`` / ``"key": "value"`` 形态的凭据字段。开引号并入 group 1，
    # 这样 JSON 里替换后仍是 ``"api_key": "[redacted]"`` 而不是错位的引号。
    (
        re.compile(
            r"((?:po_?token|visitor_?data|sessiondata|session_?token|"
            r"api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
            r"client[_-]?secret|secret[_-]?key|password|passwd)"
            r"\"?\s*[=:]\s*\"?)[^\"\s;,}\]]+",
            re.IGNORECASE,
        ),
        r"\1" + REDACTED,
    ),
    # Diagnostic text may print opaque token values without a recognized
    # provider-specific field name. Keep the key and redact only its value.
    (re.compile(r"(\btoken\s*[=:]\s*)[^\s;,}\]]+", re.IGNORECASE), r"\1" + REDACTED),
    # 任何 URL 里内嵌的凭据，例如代理 http://user:pass@host。
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://" + REDACTED + "@"),
    (
        re.compile(
            r"(--(?:proxy|username|password|video-password|ap-password|api-key)[= ])\S+",
            re.IGNORECASE,
        ),
        r"\1" + REDACTED,
    ),
    (re.compile(r"([?&](?:sig|signature|lsig|key|token)=)[^&\s]+", re.IGNORECASE), r"\1" + REDACTED),
    # whisper 的提示词 / 语法文件是用户内容，不是诊断信息。
    (re.compile(r"((?:prompt|grammar)\s*[=:])\s*[^\r\n]+", re.IGNORECASE), r"\1" + REDACTED),
    # OpenAI 风格的裸密钥。上面的形态都没盖住时（例如密钥单独出现在一句
    # 英文错误消息里）这是最后一道通用兜底。
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), REDACTED),
    # NVIDIA NIM API keys use the ``nvapi-`` prefix.  Keep this separate from
    # ``sk-`` so a bare key echoed by an upstream error body is still removed.
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]{8,}", re.IGNORECASE), REDACTED),
)


def redact_text(value: str, *, extra_secrets: Iterable[str | None] = ()) -> str:
    """把自由文本里的凭据、会话与用户正文换成占位符。

    `extra_secrets` 里的**具体取值**先被整体替换：调用方已经握着密钥或代理串时，
    不该再依赖正则猜它长什么样。短于 4 个字符的值被忽略——那种长度的「秘密」
    会把正常文本切得到处都是占位符，反而毁掉诊断价值。
    """
    if not value:
        return value if isinstance(value, str) else ""
    safe = value
    for secret in extra_secrets:
        if secret and len(str(secret).strip()) >= 4:
            safe = safe.replace(str(secret).strip(), REDACTED)
    for pattern, replacement in _SECRET_PATTERNS:
        safe = pattern.sub(replacement, safe)
    return safe


def redact_command(
    command: Sequence[str],
    *,
    safe_value_flags: Iterable[str] = (),
    value_flags: Iterable[str] = (),
    boolean_flags: Iterable[str] = (),
    placeholder: str = REDACTED_VALUE,
) -> str:
    """把命令行渲染成「保留形状、丢掉取值」的一行字符串。

    - 第 0 项只保留文件名：可执行文件的完整路径也是本机信息。
    - 位置参数（不以 `-` 开头且不是某个 flag 的取值）一律换成占位符：
      输入输出路径属于私人文件。
    - flag 的取值：在 `safe_value_flags` 里才原样保留，否则换成占位符。

    「这个 flag 后面跟不跟取值」不能靠取值本身判断——`--suppress-regex "-\\d+"`、
    以破折号开头的 `--prompt` 都会让「取值看起来像 flag」。因此调用方用
    `value_flags` 声明确定带取值的 flag、用 `boolean_flags` 声明确定不带取值的
    flag；两者都没声明的未知 flag（例如用户从 `--extra` 里塞进来的）才退回原来的
    启发式：下一项不以 `-` 开头就当取值吃掉并脱敏。
    """
    if not command:
        return ""
    safe = frozenset(safe_value_flags)
    valued = frozenset(value_flags) | safe
    booleans = frozenset(boolean_flags)

    rendered = [Path(str(command[0])).name]
    index = 1
    while index < len(command):
        token = str(command[index])
        if not token.startswith("-"):
            rendered.append(placeholder)
            index += 1
            continue
        flag, separator, inline_value = token.partition("=")
        if separator:
            # ``--prompt=-私人提示词`` 过去被整体当成一个 flag 原样渲染。
            rendered.append(f"{flag}={inline_value if flag in safe else placeholder}")
            index += 1
            continue
        rendered.append(token)
        has_next = index + 1 < len(command)
        takes_value = has_next and token not in booleans and (
            token in valued or not str(command[index + 1]).startswith("-")
        )
        if takes_value:
            value = str(command[index + 1])
            rendered.append(value if token in safe else placeholder)
            index += 2
            continue
        index += 1
    return " ".join(rendered)
