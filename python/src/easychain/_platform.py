"""What differs between Windows and Linux/macOS, kept in one place.

- **Event loop.** psycopg's async mode (Postgres runs, LangGraph's Postgres Save Points) can't
  use Windows' default Proactor event loop, so Easy Chain runs on a selector loop there.
- **Stop signals.** ``loop.add_signal_handler`` isn't available on Windows; plain signal
  handlers are used instead, and Ctrl+Break (``SIGBREAK``) also asks a worker to stop.
- **Console output.** Redirected output on Windows defaults to the ANSI code page, which can't
  print ✓ or ✗; the CLI writes UTF-8 instead.
- **Caches and npm.** Downloads Easy Chain can make again live in the system's cache folder,
  and npm is a batch file (``npm.cmd``) on Windows.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"


def new_event_loop() -> asyncio.AbstractEventLoop:
    """A new event loop that every part of Easy Chain can use on this system."""
    return asyncio.SelectorEventLoop() if IS_WINDOWS else asyncio.new_event_loop()


def run[T](main: Coroutine[Any, Any, T]) -> T:
    """``asyncio.run`` on the right kind of event loop."""
    return asyncio.run(main, loop_factory=new_event_loop if IS_WINDOWS else None)


def uvicorn_loop() -> str:
    """uvicorn's ``loop`` setting: a custom value names the loop factory itself."""
    return "easychain._platform:new_event_loop" if IS_WINDOWS else "auto"


def on_stop(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> None:
    """Call ``callback`` on the loop when the process is asked to stop."""
    if not IS_WINDOWS:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, callback)
        return

    def handler(signum: int, frame: Any) -> None:
        loop.call_soon_threadsafe(callback)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGBREAK):
        signal.signal(sig, handler)


def cache_dir() -> Path:
    """Where Easy Chain keeps downloads it can make again (the LangGraph.js test projects'
    npm packages): %LOCALAPPDATA%\\easychain on Windows, ~/.cache/easychain elsewhere
    (XDG_CACHE_HOME when set)."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "easychain"


def npm_command() -> list[str]:
    """How to start npm: on Windows it is a batch file (npm.cmd), which a process can only be
    started from by name with the .cmd ending."""
    if IS_WINDOWS:
        return [shutil.which("npm.cmd") or shutil.which("npm") or "npm.cmd"]
    return [shutil.which("npm") or "npm"]


def utf8_console() -> None:
    """Write UTF-8 when output goes to a file or pipe that would otherwise use a code page."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
