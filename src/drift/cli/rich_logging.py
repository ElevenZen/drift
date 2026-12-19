"""Unpadded Rich logging handler that delegates line wrapping to the terminal.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Standard ``rich.logging.RichHandler`` delegates formatting to
``rich._log_render.LogRender``, which wraps each log entry in a
``Table.grid(expand=True)`` and pads every line with trailing spaces up to
Rich's estimated ``console.width``. When Rich's Unicode cell-width table
disagrees with the terminal emulator (common with VS16/wide emojis such as
``⚙️``, ``⚠️``, ``🛡️``, ``🪝``, ``✨`` or CJK glyphs), those trailing spaces
spill onto phantom blank lines and pollute copy-pasted logs.

Pipeline Architecture:
    UnpaddedRichHandler(rich_tracebacks=True, markup=False, show_path=False)
      default console: Console(stderr=True, soft_wrap=True)
      -> inherited RichHandler.emit formats message and optional Traceback
      -> UnpaddedRichHandler.render(record=..., traceback=..., message_renderable=...)
           1. _render_time_part(...)        [optional timestamp + omit_repeated_times]
           2. inherited level styling       [color-coded 8-char padded level]
           3. _build_path_part(...)         [optional [path:lineno] header token with OSC-8 link]
           4. _assemble_log_renderable(...) [flat Text or Group with zero right-edge padding]
           5. Group(log_renderable, traceback) when exc_info is present
      -> Console.print prints with soft_wrap=True so the terminal wraps natively

Layers (bottom-up):
    1. Pure Text helpers: _render_time_token, _format_time_part,
       _build_path_part, _trim_trailing_whitespace, _assemble_text_message,
       _assemble_log_renderable.
    2. Handler class: UnpaddedRichHandler(RichHandler) with _render_time_part
       and render.
"""

from datetime import datetime
import logging
import os
from typing import Any, Callable, List, Optional, Tuple, Union

from rich.console import Console, ConsoleRenderable, Group
from rich.highlighter import Highlighter
from rich.logging import RichHandler
from rich.text import Text
from rich.traceback import Traceback

from ..utils.func_utils import branch, choose, when_none, when_not_none

TimeFormatCallable = Callable[[datetime], Text]


def _render_time_token(
    log_time: datetime,
    time_format: Union[str, TimeFormatCallable],
) -> Text:
    """Formats ``log_time`` via either a strftime format string or callable."""
    if callable(time_format):
        return time_format(log_time).copy()
    return Text(log_time.strftime(time_format))


def _format_time_part(
    log_time: datetime,
    time_format: Union[str, TimeFormatCallable],
    last_time_plain: Optional[str],
    omit_repeated_times: bool,
) -> Tuple[Text, str]:
    """Builds the timestamp token (or blank alignment spaces when repeated)."""
    raw_time = _render_time_token(log_time, time_format)
    plain = raw_time.plain
    if omit_repeated_times and plain == last_time_plain:
        return Text(" " * len(plain)), plain
    raw_time.stylize_before("log.time")
    return raw_time, plain


def _build_path_part(
    record: logging.LogRecord,
    enable_link_path: bool,
) -> Optional[Text]:
    """Builds optional ``[filename:lineno]`` metadata styled with ``log.path``.

    Returns ``None`` when ``record.pathname`` has no basename. When
    ``enable_link_path`` is True, attaches OSC-8 file hyperlinks to the filename
    (``file://<pathname>``) and, if ``record.lineno`` is non-zero, to the line
    number (``file://<pathname>#<lineno>``).
    """
    filename = os.path.basename(record.pathname)
    if not filename:
        return None

    def _link(anchor: str = "") -> str:
        return choose(enable_link_path, f"link file://{record.pathname}{anchor}", "")

    body: Tuple[Union[str, Tuple[str, str]], ...] = branch(
        bool(record.lineno),
        lambda: (
            (filename, _link()),
            ":",
            (str(record.lineno), _link(f"#{record.lineno}")),
        ),
        lambda: ((filename, _link()),),
    )
    path_text = Text.assemble("[", *body, "]")
    path_text.stylize_before("log.path")
    return path_text


def _trim_trailing_whitespace(text: Text) -> Text:
    """Returns a copy of ``text`` with trailing whitespace stripped."""
    trimmed = text.copy()
    trimmed.rstrip()
    return trimmed


def _assemble_text_message(
    header: Text,
    message_text: Text,
) -> Text:
    """Joins ``header`` and highlighted ``message_text`` without right-edge padding.

    Render rules (after applying ``"log.message"`` underneath any highlighter
    spans on a copy of ``message_text``):
        - Empty ``header`` (no time, level, or path): emit ``styled_msg``
          verbatim.
        - Empty ``styled_msg`` or ``styled_msg`` starting with ``\\n`` / ``\\r\\n``:
          strip trailing alignment spaces from ``header`` (e.g., ``"INFO    "``
          -> ``"INFO"``) and omit the separator space so line 1 never ends with
          trailing whitespace.
        - Standard non-empty first line: join ``header + " " + styled_msg`` so
          single-line messages align after the 8-char level column while
          multi-line continuations remain flush-left.
    """
    styled_msg = message_text.copy()
    styled_msg.stylize_before("log.message")
    return branch(
        not header.plain,
        lambda: styled_msg,
        not styled_msg.plain or styled_msg.plain.startswith(("\n", "\r\n")),
        lambda: Text.assemble(_trim_trailing_whitespace(header), styled_msg),
        lambda: Text.assemble(header, " ", styled_msg),
    )


def _assemble_log_renderable(
    header: Text,
    message_renderable: ConsoleRenderable,
) -> ConsoleRenderable:
    """Assembles ``header`` and ``message_renderable`` into an unpadded renderable.

    Two dispatch paths:
        1. **Inline ``Text`` fast path** (standard ``RichHandler.render_message``
           output): delegates to ``_assemble_text_message`` to concatenate the
           header prefix (time, level, optional ``[path:lineno]``) and message
           into a single flat ``Text`` line with zero right-edge padding.
        2. **Non-``Text`` renderable fallback** (e.g., a Rich ``Panel``, ``Table``,
           or custom ``ConsoleRenderable``): cannot be joined inline with ``Text``,
           so trailing whitespace is trimmed from ``header``, empty slots are
           filtered out, and the remaining renderables are returned directly
           (when only one is present) or stacked vertically via ``Group(...)``.
    """
    if isinstance(message_renderable, Text):
        return _assemble_text_message(header, message_renderable)

    trimmed_header = _trim_trailing_whitespace(header)
    items: Tuple[ConsoleRenderable, ...] = tuple(
        filter(None, (trimmed_header, message_renderable))
    )
    return branch(
        not items,
        lambda: message_renderable,
        len(items) == 1,
        lambda: items[0],
        lambda: Group(*items),
    )


class UnpaddedRichHandler(RichHandler):
    """Rich logging handler emitting flat, unpadded log lines to stderr by default.

    Preserves Rich timestamp formatting, color-coded log levels, ``ReprHighlighter``,
    ``markup=False``, and ``rich_tracebacks=True`` while replacing ``LogRender``'s
    expanded ``Table.grid(expand=True)`` with flat ``rich.text.Text`` rendered on a
    ``Console(stderr=True, soft_wrap=True)`` so the terminal wraps lines natively
    with zero trailing space padding.
    """

    def __init__(
        self,
        level: Union[int, str] = logging.NOTSET,
        console: Optional[Console] = None,
        *,
        show_time: bool = True,
        omit_repeated_times: bool = True,
        show_level: bool = True,
        show_path: bool = False,
        enable_link_path: bool = True,
        highlighter: Optional[Highlighter] = None,
        markup: bool = False,
        rich_tracebacks: bool = True,
        log_time_format: Union[str, TimeFormatCallable] = "[%x %X]",
        keywords: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        resolved_console = when_none(
            console, lambda: Console(stderr=True, soft_wrap=True)
        )
        super().__init__(
            level=level,
            console=resolved_console,
            show_time=show_time,
            omit_repeated_times=omit_repeated_times,
            show_level=show_level,
            show_path=show_path,
            enable_link_path=enable_link_path,
            highlighter=highlighter,
            markup=markup,
            rich_tracebacks=rich_tracebacks,
            log_time_format=log_time_format,
            keywords=keywords,
            **kwargs,
        )
        self._show_time: bool = show_time
        self._omit_repeated_times: bool = omit_repeated_times
        self._show_level: bool = show_level
        self._show_path: bool = show_path
        self._time_format: Union[str, TimeFormatCallable] = log_time_format
        self._last_time_plain: Optional[str] = None

    def _render_time_part(self, record: logging.LogRecord) -> Text:
        """Formats the record timestamp and updates the repeated-time cache."""
        formatter_datefmt: Optional[str] = when_not_none(
            self.formatter, lambda fmt: fmt.datefmt or None
        )
        effective_time_format: Union[str, TimeFormatCallable] = when_none(
            formatter_datefmt, lambda: self._time_format
        )
        time_part, self._last_time_plain = _format_time_part(
            log_time=datetime.fromtimestamp(record.created),
            time_format=effective_time_format,
            last_time_plain=self._last_time_plain,
            omit_repeated_times=self._omit_repeated_times,
        )
        return time_part

    def render(
        self,
        *,
        record: logging.LogRecord,
        traceback: Optional[Traceback],
        message_renderable: ConsoleRenderable,
    ) -> ConsoleRenderable:
        """Renders a log record as flat unpadded Rich text (plus optional Traceback)."""
        time_part: Optional[Text] = branch(
            self._show_time,
            lambda: self._render_time_part(record),
            lambda: None,
        )
        level_part: Optional[Text] = branch(
            self._show_level,
            lambda: self.get_level_text(record),
            lambda: None,
        )
        path_part: Optional[Text] = branch(
            self._show_path,
            lambda: _build_path_part(record, self.enable_link_path),
            lambda: None,
        )
        prefix_parts: Tuple[Text, ...] = tuple(
            filter(None, (time_part, level_part, path_part))
        )
        header = Text(" ").join(prefix_parts)
        log_renderable = _assemble_log_renderable(header, message_renderable)
        if traceback is not None:
            return Group(log_renderable, traceback)
        return log_renderable
