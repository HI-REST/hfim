# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An arrow-key picker for the terminal, with the standard library only.

Up and Down move the highlighted line, Enter selects it, Esc or Ctrl-C
cancels. The key decoding (`keys`), the movement (`step`) and the drawing
(`render`, `frame`) are pure functions, so tests feed them bytes; `choose`
is the part that puts the terminal in cbreak mode and reads it. Linux and
macOS (termios). Callers check `interactive()` first and never prompt when
it is False.
"""

from __future__ import annotations

import os
import select
import shutil
import sys
from typing import IO, List, Mapping, Optional, Sequence, Tuple

UP, DOWN, ENTER, CANCEL = "up", "down", "enter", "cancel"

ESC = 0x1B
REVERSE, RESET = "\x1b[7m", "\x1b[0m"
HIDE_CURSOR, SHOW_CURSOR = "\x1b[?25l", "\x1b[?25h"


def interactive(stdin: IO = None, stdout: IO = None,
                env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether a person is at a terminal that can draw the picker: stdin and
    stdout both a TTY, and TERM set and not `dumb`."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    env = os.environ if env is None else env
    try:
        ttys = stdin.isatty() and stdout.isatty()
    except (AttributeError, ValueError):
        return False
    term = (env.get("TERM") or "").strip().lower()
    return bool(ttys) and term not in ("", "dumb")


def keys(data: bytes) -> List[str]:
    """The keys in a chunk the terminal sent: UP, DOWN, ENTER or CANCEL,
    in order. Anything else (letters, digits, other escape sequences) is
    dropped. A lone Esc is CANCEL; Esc [ A and Esc O A (the two forms
    terminals send for the arrows) are UP, the B forms DOWN."""
    out: List[str] = []
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == ESC:
            if i + 1 < n and data[i + 1] in (ord("["), ord("O")):
                j = i + 2
                while j < n and not 0x40 <= data[j] <= 0x7E:   # CSI parameters
                    j += 1
                if j < n:
                    final = chr(data[j])
                    if final == "A":
                        out.append(UP)
                    elif final == "B":
                        out.append(DOWN)
                i = j + 1
                continue
            out.append(CANCEL)
        elif b in (0x0D, 0x0A):                 # Enter: CR in cbreak mode, LF from a pipe
            out.append(ENTER)
        elif b in (0x03, 0x04):                 # Ctrl-C, Ctrl-D
            out.append(CANCEL)
        elif b in (0x10, ord("k")):             # Ctrl-P, k
            out.append(UP)
        elif b in (0x0E, ord("j")):             # Ctrl-N, j
            out.append(DOWN)
        i += 1
    return out


def step(index: int, count: int, key: str) -> int:
    """The highlighted line after an UP or DOWN, wrapping at either end."""
    if count <= 0:
        return 0
    if key == UP:
        return (index - 1) % count
    if key == DOWN:
        return (index + 1) % count
    return index


def _fit(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(width - 3, 0)] + "..."


def render(title: str, items: Sequence[Tuple[str, str]], index: int,
           width: int = 80, color: bool = True) -> List[str]:
    """The picker's lines: the title, then one line per item, name and
    description, the highlighted one marked `>` (and in reverse video with
    `color`). Each line fits in `width - 1` columns, so none wraps and a
    redraw moves up exactly len(lines)."""
    usable = max(width - 1, 10)
    name_width = max((len(n) for n, _ in items), default=0)
    lines = [_fit(title, usable)]
    for i, (name, text) in enumerate(items):
        mark = ">" if i == index else " "
        line = _fit(f"{mark} {name:<{name_width}}  {text}".rstrip(), usable)
        if i == index and color:
            line = f"{REVERSE}{line}{RESET}"
        lines.append(line)
    return lines


def frame(lines: Sequence[str], drawn: int) -> str:
    """What to write to replace the `drawn` lines last written with `lines`:
    up to the first of them, clear to the end of the screen, the new lines."""
    back = f"\x1b[{drawn}A\r\x1b[J" if drawn else ""
    return back + "".join(f"{line}\n" for line in lines)


def choose(title: str, items: Sequence[Tuple[str, str]], stdin: IO = None,
           stdout: IO = None, index: int = 0, label: str = "") -> Optional[int]:
    """Let the person pick one of `items` ((name, description) pairs) on the
    terminal; the index picked, or None when they cancel. The list is
    replaced by one line naming the choice (`label: name`)."""
    import termios

    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    fd = stdin.fileno()
    saved = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    # cbreak without echo and without signals: Ctrl-C arrives as a byte, so
    # the terminal is restored before anything else happens.
    mode[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
    mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
    width = shutil.get_terminal_size((80, 24)).columns
    drawn = 0
    result: Optional[int] = None
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
        stdout.write(HIDE_CURSOR)
        lines = render(title, items, index, width)
        stdout.write(frame(lines, drawn))
        stdout.flush()
        drawn = len(lines)
        while True:
            data = os.read(fd, 64)
            if not data:
                break
            # An arrow is three bytes that may come in two reads; a lone
            # Esc is Esc only if nothing follows it straight away.
            while data.endswith(b"\x1b") or data.endswith(b"\x1b[") or data.endswith(b"\x1bO"):
                ready, _, _ = select.select([fd], [], [], 0.05)
                if not ready:
                    break
                data += os.read(fd, 64)
            done = False
            for key in keys(data):
                if key == ENTER:
                    result, done = index, True
                    break
                if key == CANCEL:
                    done = True
                    break
                index = step(index, len(items), key)
            if done:
                break
            lines = render(title, items, index, width)
            stdout.write(frame(lines, drawn))
            stdout.flush()
            drawn = len(lines)
    finally:
        name = items[result][0] if result is not None else ""
        chosen = [_fit(f"{label}: {name}" if label else name, width - 1)] if name else []
        stdout.write(frame(chosen, drawn) + SHOW_CURSOR)
        stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return result


def ask(prompt: str, default: str, stdin: IO = None, stdout: IO = None) -> Optional[str]:
    """`prompt [default]: ` on the terminal; the answer, the default for an
    empty one, or None when the person cancels (Ctrl-C, Ctrl-D)."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stdout.write(f"{prompt} [{default}]: ")
    stdout.flush()
    try:
        line = stdin.readline()
    except KeyboardInterrupt:
        stdout.write("\n")
        return None
    if not line:                       # Ctrl-D
        stdout.write("\n")
        return None
    return line.strip() or default
