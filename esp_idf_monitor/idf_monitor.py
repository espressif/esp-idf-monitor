#!/usr/bin/env python
#
# esp-idf serial output monitor tool. Does some helpful things:
# - Looks up hex addresses in ELF file with addr2line
# - Reset ESP32 via serial RTS line (Ctrl-T Ctrl-R)
# - Run flash build target to rebuild and flash entire project (Ctrl-T Ctrl-F; fast reflash by default)
# - Run app-flash build target to rebuild and flash app only (Ctrl-T Ctrl-A)
# - Run full flash of the project, disabling fast reflash (Ctrl-T Ctrl-E)
# - If gdbstub output is detected, gdb is automatically loaded
# - If core dump output is detected, it is converted to a human-readable report
#   by espcoredump.py.
#
# SPDX-FileCopyrightText: 2015-2026 Espressif Systems (Shanghai) CO LTD
# SPDX-License-Identifier: Apache-2.0
#
# Contains elements taken from miniterm "Very simple serial terminal" which
# is part of pySerial. https://github.com/pyserial/pyserial
# (C)2002-2015 Chris Liechti <cliechti@gmx.net>
#
# Originally released under BSD-3-Clause license.
#

import codecs
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import time
from types import FrameType  # noqa: F401
from typing import Any
from typing import Callable  # noqa: F401
from typing import Dict  # noqa: F401
from typing import List  # noqa: F401
from typing import NoReturn  # noqa: F401
from typing import Optional  # noqa: F401
from typing import Set
from typing import Tuple  # noqa: F401
from typing import Type  # noqa: F401
from typing import Union  # noqa: F401

import serial
from esp_pylib.errors import FatalError
from esp_pylib.errors import NoSerialPortFoundError
from esp_pylib.excepthook import install_exception_reporting
from esp_pylib.logger import log
from esp_pylib.rom import get_rom_elf_path
from esp_pylib.serial_ports import detect_port as _pylib_detect_port
from serial.tools import miniterm

from esp_idf_monitor import __version__

# Windows console stuff
from esp_idf_monitor.base.ansi_color_converter import get_ansi_converter
from esp_idf_monitor.base.argument_parser import invoke as _cli_invoke
from esp_idf_monitor.base.command_reader import CommandReader
from esp_idf_monitor.base.console_parser import ConsoleParser
from esp_idf_monitor.base.console_parser import prompt_next_action
from esp_idf_monitor.base.console_reader import ConsoleReader
from esp_idf_monitor.base.constants import CTRL_C
from esp_idf_monitor.base.constants import CTRL_H
from esp_idf_monitor.base.constants import DEFAULT_PRINT_FILTER
from esp_idf_monitor.base.constants import DEFAULT_TARGET_RESET
from esp_idf_monitor.base.constants import DEFAULT_TOOLCHAIN_PREFIX
from esp_idf_monitor.base.constants import ESPPORT_ENVIRON
from esp_idf_monitor.base.constants import ESPTOOL_OPEN_PORT_ATTEMPTS_ENVIRON
from esp_idf_monitor.base.constants import EVENT_QUEUE_TIMEOUT
from esp_idf_monitor.base.constants import GDB_EXIT_TIMEOUT
from esp_idf_monitor.base.constants import GDB_UART_CONTINUE_COMMAND
from esp_idf_monitor.base.constants import LAST_LINE_FLUSH_DELAY
from esp_idf_monitor.base.constants import MAKEFLAGS_ENVIRON
from esp_idf_monitor.base.constants import PANIC_DECODE_DISABLE
from esp_idf_monitor.base.constants import PANIC_IDLE
from esp_idf_monitor.base.constants import TAG_CMD
from esp_idf_monitor.base.constants import TAG_KEY
from esp_idf_monitor.base.constants import TAG_SERIAL
from esp_idf_monitor.base.constants import TAG_SERIAL_FLUSH
from esp_idf_monitor.base.coredump import COREDUMP_DECODE_INFO
from esp_idf_monitor.base.coredump import CoreDump
from esp_idf_monitor.base.gdbhelper import GDBHelper
from esp_idf_monitor.base.key_config import EXIT_KEY
from esp_idf_monitor.base.key_config import EXIT_MENU_KEY
from esp_idf_monitor.base.key_config import MENU_KEY
from esp_idf_monitor.base.line_matcher import LineMatcher
from esp_idf_monitor.base.logger import Logger
from esp_idf_monitor.base.monitor_log import install_monitor_log
from esp_idf_monitor.base.serial_handler import SerialHandler
from esp_idf_monitor.base.serial_handler import SerialHandlerNoElf
from esp_idf_monitor.base.serial_handler import run_make
from esp_idf_monitor.base.serial_reader import LinuxReader  # noqa: F401
from esp_idf_monitor.base.serial_reader import Reader  # noqa: F401
from esp_idf_monitor.base.serial_reader import SerialReader  # noqa: F401
from esp_idf_monitor.base.stoppable_thread import StoppableThread  # noqa: F401
from esp_idf_monitor.base.web_socket_client import WebSocketClient
from esp_idf_monitor.base.web_socket_client import WebSocketWaitInterrupted
from esp_idf_monitor.config import Config

key_description = miniterm.key_description


def _create_console(command_stream_mode: bool):
    """Create miniterm's console without allowing it to replace stderr."""
    real_stderr = sys.stderr
    try:
        return miniterm.ConsoleBase() if command_stream_mode else miniterm.Console()
    finally:
        # pyserial's Windows Console replaces stderr with a UTF-8 writer that
        # has no isatty(), which makes Rich disable colors for monitor messages.
        sys.stderr = real_stderr


def _parse_ws_features(value: Optional[str] = None) -> Set[str]:
    """Parse ``ESP_IDF_MONITOR_WS_FEATURES`` (or ``value``) into a feature set.

    Comma-separated, case-insensitive. Empty tokens and surrounding spaces
    are ignored. Unknown feature names are kept so callers can decide what
    they support; an older monitor simply never looks for new names.
    """
    raw = value if value is not None else os.environ.get('ESP_IDF_MONITOR_WS_FEATURES', '')
    return {f.strip().lower() for f in raw.split(',') if f.strip()}


class _MonitorAbort(BaseException):
    """Stop the monitor without reopening the serial port.

    Raised on SIGTERM in Command-Stream Mode and on a second Ctrl+C while
    waiting for the IDE, which may still hold the port. Derives from
    `BaseException`, like `KeyboardInterrupt`, so the ``except Exception``
    reconnect handlers in the WebSocket transports do not swallow it.
    """


class Monitor:
    """
    Monitor application base class.

    This was originally derived from miniterm.Miniterm, but it turned out to be easier to write from scratch for this
    purpose.

    Main difference is that all event processing happens in the main thread, not the worker threads.
    """

    def __init__(
        self,
        serial_instance,  # type: serial.Serial
        elf_files,  # type: List[str]
        print_filter,  # type: str
        make='make',  # type: str
        encrypted=False,  # type: bool
        reset=DEFAULT_TARGET_RESET,  # type: bool
        open_port_attempts=1,  # type: int
        toolchain_prefix=DEFAULT_TOOLCHAIN_PREFIX,  # type: str
        eol='CRLF',  # type: str
        decode_coredumps=COREDUMP_DECODE_INFO,  # type: str
        decode_panic=PANIC_DECODE_DISABLE,  # type: str
        target='esp32',  # type: str
        websocket_client=None,  # type: Optional[WebSocketClient]
        enable_address_decoding=True,  # type: bool
        timestamps=False,  # type: bool
        timestamp_format='',  # type: str
        force_color=False,  # type: bool
        disable_auto_color=False,  # type: bool
        rom_elf_file=None,  # type: Optional[str]
        command_stream_mode=False,  # type: bool
        non_interactive=None,  # type: Optional[bool]
        ide_flash=False,  # type: bool
    ):
        if non_interactive is not None:
            log.warn(
                'The non_interactive argument of Monitor is deprecated and will be removed in a future release, '
                'use command_stream_mode instead.'
            )
            command_stream_mode = command_stream_mode or non_interactive
        self.event_queue = queue.Queue()  # type: queue.Queue
        self.cmd_queue = queue.Queue()  # type: queue.Queue
        self.command_stream_mode = command_stream_mode
        # When True, flash menu commands are sent to the IDE over WebSocket
        # instead of running idf.py locally. Set only when ``--ws`` is active
        # and ``ESP_IDF_MONITOR_WS_FEATURES`` contains ``flash``.
        self.ide_flash = ide_flash
        # ConsoleBase writes to stdout but never touches the TTY, so it is safe
        # to use when stdin is not attached to a terminal (pipe, file, CI).
        # The Console subclass requires a real TTY on construction.
        self.console = _create_console(command_stream_mode)
        # Chip/serial ANSI (stdout via miniterm) still needs the Windows converter.
        # Monitor messages go through Rich on the real sys.stderr — do not wrap it,
        # or EspLog.err/warn lose TTY detection (no color, hard-wrap at 80 cols).
        self.console.output = get_ansi_converter(self.console.output, force_color=force_color)
        self.console.byte_output = get_ansi_converter(self.console.byte_output, force_color=force_color)

        self.elf_files = elf_files or []
        self.elf_exists = self._check_elfs()
        self.websocket_client = websocket_client
        self.logger = Logger(
            self.elf_files,
            self.console,
            timestamps,
            timestamp_format,
            enable_address_decoding,
            toolchain_prefix,
            rom_elf_file=rom_elf_file,
        )

        self.coredump = (
            CoreDump(decode_coredumps, self.event_queue, self.logger, websocket_client, self.elf_files)
            if self.elf_exists
            else None
        )

        # allow for possibility the "make" arg is a list of arguments (for idf.py)
        self.make = make if os.path.exists(make) else shlex.split(make)  # type: Union[str, List[str]]
        self.target = target
        self.timeout_cnt = 0

        if isinstance(self, SerialMonitor):
            self.serial = serial_instance
            self.serial_reader = SerialReader(self.serial, self.event_queue, reset, open_port_attempts, target)  # type: Reader

            self.gdb_helper = (
                GDBHelper(toolchain_prefix, self.elf_files, self.serial.port, self.serial.baudrate)
                if self.elf_exists
                else None
            )

        else:
            if len(self.elf_files) > 1:
                log.warn(
                    f'Found {len(self.elf_files)} ELF files, but Linux target only supports one. '
                    f'Using: {self.elf_files[0]}'
                )

            if not os.path.exists(self.elf_files[0]):
                log.die(
                    f'ELF file {self.elf_files[0]} does not exist, cannot run monitor on Linux target. '
                    'Please build the project first.'
                )

            self.serial = subprocess.Popen(
                self.elf_files[0], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
            )
            self.serial_reader = LinuxReader(self.serial, self.event_queue)

            self.gdb_helper = None

        self.console_parser = ConsoleParser(eol)
        if command_stream_mode:
            # Without a TTY on stdin, keys cannot be read; read line-based
            # commands from stdin instead, so the monitor can be scripted.
            command_reader = CommandReader(self.event_queue, self.console_parser)
            self.console_reader = command_reader  # type: StoppableThread
            # feed every decoded serial line to the reader for the 'expect' command
            line_observer = command_reader.observe_line  # type: Optional[Callable[[str], None]]
        else:
            self.console_reader = ConsoleReader(self.console, self.event_queue, self.cmd_queue, self.console_parser)
            line_observer = None

        cls = SerialHandler if self.elf_exists else SerialHandlerNoElf
        self.serial_handler = cls(
            b'',
            self.logger,
            decode_panic,
            PANIC_IDLE,
            b'',
            target,
            False,
            False,
            self.serial,
            encrypted,
            self.elf_files,
            toolchain_prefix,
            disable_auto_color,
            line_observer=line_observer,
        )

        self._line_matcher = LineMatcher(print_filter)

        # internal state
        self._flush_deadline = None  # type: Optional[float]
        self._gdb_stub_warned = False

    def __enter__(self) -> None:
        """Use 'with self' to temporarily disable monitoring behaviour"""
        self.serial_reader.stop()
        if not self.command_stream_mode:
            # The CommandReader is left running: it cannot be restarted while
            # it is blocked in readline() and it does not touch the TTY, so
            # there is no need to suspend it. Commands read meanwhile are
            # queued and executed once the main loop resumes.
            self.console_reader.stop()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore
        raise NotImplementedError

    def _check_elfs(self) -> bool:
        """Check if at least one file exists and print a warning if not"""
        exists = False
        for elf_file in self.elf_files:
            if os.path.exists(elf_file):
                exists = True
            else:
                log.warn(f"ELF file '{elf_file}' does not exist")
        return exists

    def run_make(self, target: str, env_extra: Optional[Dict[str, str]] = None) -> None:
        # Run a build-system target (e.g. flash / app-flash). env_extra adds
        # variables to the subprocess environment, letting callers influence the
        # build without target-specific parameters here (e.g. IDF_FLASH_FULL=1
        # for a full flash).
        # When the IDE has opted in via ESP_IDF_MONITOR_WS_FEATURES=flash,
        # delegate to the IDE instead of spawning idf.py/make locally.
        if self.ide_flash and self.websocket_client:
            full = bool(env_extra and env_extra.get('IDF_FLASH_FULL') == '1')
            # Stay inside ``with self`` until the IDE replies. Leaving earlier
            # reopens the serial port while the IDE may still be using it, and
            # restarts the console reader before prompt_next_action reads a key.
            with self:
                result = self._ide_roundtrip(
                    {'event': 'flash', 'port': self.serial.port, 'target': target, 'full': full},
                    'flash_finished',
                    'Still waiting for the IDE to finish flashing',
                )
                # Missing ``success`` is treated as success (optional field).
                if isinstance(result, dict) and result.get('success') is False:
                    if self.command_stream_mode:
                        log.err('Flashing via IDE failed')
                    else:
                        prompt_next_action(
                            'Flashing via IDE failed',
                            self.console,
                            self.console_parser,
                            self.event_queue,
                            self.cmd_queue,
                        )
                else:
                    self.logger.output_enabled = True
            return
        with self:
            run_make(
                target,
                self.make,
                self.console,
                self.console_parser,
                self.event_queue,
                self.cmd_queue,
                self.logger,
                command_stream_mode=self.command_stream_mode,
                env_extra=env_extra,
            )

    def _ide_roundtrip(self, payload: Dict[str, Any], wait_event: str, still_waiting: str) -> Any:
        """Send ``payload`` to the IDE and return its reply to ``wait_event``.

        Call inside ``with self`` so the serial port stays released. Ctrl+C
        after sending has started keeps waiting, because the IDE may
        already be using the port and there is no cancel event. A further
        Ctrl+C raises `_MonitorAbort`, which quits without reopening the port.
        ``FatalError`` after the event was sent also leaves the port released:
        the IDE may still hold it.
        """
        if self.websocket_client is None:
            raise RuntimeError('Cannot wait for the IDE: WebSocket client is not configured')
        try:
            return self.websocket_client.roundtrip(payload, wait_event)
        except WebSocketWaitInterrupted:
            # Keep the note inside the same try as the second wait so a further
            # Ctrl+C still aborts without reclaiming the port.
            try:
                log.note(still_waiting)
                return self.websocket_client.wait([('event', wait_event)])
            except KeyboardInterrupt as e:
                raise _MonitorAbort from e

    def _pre_start(self) -> None:
        self.console_reader.start()
        self.serial_reader.start()

    def main_loop(self) -> None:
        if self.command_stream_mode:
            # SIGTERM is how Docker/CI stop processes. The default action would
            # kill the process without running cleanup. Raise `_MonitorAbort`
            # rather than KeyboardInterrupt so a stop during an IDE handoff does
            # not reopen a serial port the IDE may hold. Interactive Ctrl+C
            # stays a KeyboardInterrupt (two-stage wait during handoff).
            def _sigterm_handler(signum: int, frame: Optional[FrameType]) -> None:
                raise _MonitorAbort

            signal.signal(signal.SIGTERM, _sigterm_handler)
        self._pre_start()

        try:
            while self.console_reader.alive and self.serial_reader.alive:
                try:
                    self._main_loop()
                except KeyboardInterrupt:
                    if self.command_stream_mode:
                        # there is no exit key without a TTY, Ctrl+C exits
                        break
                    log.note(
                        f'To exit from IDF monitor please use "{key_description(EXIT_KEY)}". Alternatively, '
                        f'you can use {key_description(MENU_KEY)} {key_description(EXIT_MENU_KEY)} to exit.'
                    )
                    self.serial_write(codecs.encode(CTRL_C))
        except (KeyboardInterrupt, _MonitorAbort):
            pass
        finally:
            try:
                self.console_reader.stop()
                self.serial_reader.stop()
                self.logger.stop_logging()
            except Exception:  # noqa
                pass
            log.print('')  # newline

    def serial_write(self, *args: bytes, **kwargs: str) -> None:
        raise NotImplementedError

    def check_gdb_stub_and_run(self, line: bytes) -> None:
        raise NotImplementedError

    def invoke_processing_last_line(self) -> None:
        self.event_queue.put((TAG_SERIAL_FLUSH, b''), False)

    def _main_loop(self) -> None:
        timeout = EVENT_QUEUE_TIMEOUT
        if self._flush_deadline is not None:
            remaining = self._flush_deadline - time.monotonic()
            if remaining <= 0:
                # Do not enqueue a flush yet: pending serial data must be
                # drained first, or a stale flush would finalize the line
                # right after that data and skip the quiet period.
                timeout = 0
            else:
                timeout = min(timeout, remaining)

        try:
            item = self.cmd_queue.get_nowait()
        except queue.Empty:
            try:
                item = self.event_queue.get(timeout=timeout)
            except queue.Empty:
                # Both queues are idle. Finish a held-back line only now, so a
                # flush never races ahead of serial that arrived while busy.
                if self._flush_deadline is None or time.monotonic() < self._flush_deadline:
                    return
                self._flush_deadline = None
                self.invoke_processing_last_line()
                item = self.event_queue.get_nowait()

        event_tag, data = item
        if event_tag == TAG_CMD:
            self.serial_handler.handle_commands(
                data, self.target, self.run_make, self.console_reader, self.serial_reader
            )
        elif event_tag == TAG_KEY:
            # stdin may contain invalid UTF-8; Python exposes those as
            # surrogateescape code points (e.g. b'\xe3' -> '\udce3'). Encode
            # with the same error handler so the original byte is preserved.
            try:
                self.serial_write(codecs.encode(data, 'utf-8', 'surrogateescape'))
            except UnicodeEncodeError:
                # e.g. the Windows console delivers an emoji as two UTF-16 surrogates that cannot be encoded
                log.warn('Unsupported character was not sent to the device')
        elif event_tag == TAG_SERIAL:
            self.serial_handler.handle_serial_input(
                data,
                self.console_parser,
                self.coredump,  # type: ignore
                self.gdb_helper,
                self._line_matcher,
                self.check_gdb_stub_and_run,
            )
            # A line sent without EOL (e.g. a console prompt) is finished once
            # no more data arrives before this deadline.
            self._flush_deadline = time.monotonic() + LAST_LINE_FLUSH_DELAY
        elif event_tag == TAG_SERIAL_FLUSH:
            # Serial that arrived after this flush was queued resets the deadline;
            # skip so a stale flush cannot finalize before the quiet period ends.
            if self._flush_deadline is not None:
                return
            # finalizing the line when coredump is in progress causes decoding issues
            # the espcoredump loader uses empty line as a sign for end-of-coredump
            # line is finalized only for non coredump data
            self.serial_handler.handle_serial_input(
                data,
                self.console_parser,
                self.coredump,  # type: ignore
                self.gdb_helper,
                self._line_matcher,
                self.check_gdb_stub_and_run,
                finalize_line=not self.coredump or not self.coredump.in_progress,
            )
        else:
            raise RuntimeError(f'Bad event data {((event_tag, data),)}')


class SerialMonitor(Monitor):
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore
        """Use 'with self' to temporarily disable monitoring behaviour"""
        # Keep the port released when the IDE may still own it: user abort,
        # SIGTERM during handoff, or a WebSocket failure after the event was sent.
        if exc_type is not None and issubclass(exc_type, (_MonitorAbort, FatalError)):
            return
        if not self.command_stream_mode:
            # the CommandReader was not stopped in __enter__
            self.console_reader.start()
        if self.elf_exists:
            self.serial_reader.gdb_exit = self.gdb_helper.gdb_exit  # type: ignore # write gdb_exit flag
        self.serial_reader.start()

    def _pre_start(self) -> None:
        super()._pre_start()
        if self.elf_exists:
            self.gdb_helper.gdb_exit = False  # type: ignore
        self.serial_handler.start_cmd_sent = False

    def serial_write(self, *args: bytes, **kwargs: str) -> None:
        self.serial: serial.Serial
        try:
            self.serial.write(*args, **kwargs)
            self.timeout_cnt = 0
        except serial.SerialTimeoutException:
            if not self.timeout_cnt:
                log.warn(
                    'Writing to serial is timing out. Please make sure that your application supports '
                    'an interactive console and that you have picked the correct console for serial communication.'
                )
            self.timeout_cnt += 1
            self.timeout_cnt %= 3
        except serial.SerialException:
            pass  # this shouldn't happen, but sometimes port has closed in serial thread
        except UnicodeEncodeError:
            pass  # this can happen if a non-ascii character was passed, ignoring

    def check_gdb_stub_and_run(self, line: bytes) -> None:  # type: ignore # The base class one is a None value
        if not (self.gdb_helper and self.gdb_helper.check_gdb_stub_trigger(line)):
            return
        # IDE handoff first: pause the serial reader so the IDE can open the
        # port, then send gdb_stub and wait for debug_finished.
        if self.websocket_client:
            with self:
                self._ide_roundtrip(
                    {'event': 'gdb_stub', 'port': self.serial.port, 'prog': self.elf_files[0]},
                    'debug_finished',
                    'Still waiting for the IDE to finish debugging',
                )
            return
        if self.command_stream_mode:
            # gdb would read from the same stdin as the CommandReader and
            # there is no terminal for an interactive session anyway
            if not self._gdb_stub_warned:
                log.warn('GDB stub detected, but an interactive GDB session cannot be started in Command-Stream Mode')
                self._gdb_stub_warned = True
            return
        with self:  # disable console control
            self.gdb_helper.run_gdb()

    def _main_loop(self) -> None:
        if self.elf_exists and self.gdb_helper.gdb_exit:  # type: ignore
            self.gdb_helper.gdb_exit = False  # type: ignore
            time.sleep(GDB_EXIT_TIMEOUT)
            # Continue the program after exit from the GDB
            self.serial_write(codecs.encode(GDB_UART_CONTINUE_COMMAND))
            self.serial_handler.start_cmd_sent = True

        super()._main_loop()


class LinuxMonitor(Monitor):
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore
        """Use 'with self' to temporarily disable monitoring behaviour"""
        if exc_type is not None and issubclass(exc_type, (_MonitorAbort, FatalError)):
            return
        if not self.command_stream_mode:
            # the CommandReader was not stopped in __enter__
            self.console_reader.start()
        self.serial_reader.start()

    def serial_write(self, *args: bytes, **kwargs: str) -> None:
        self.serial.stdin.write(*args, **kwargs)
        self.serial.stdin.flush()

    def check_gdb_stub_and_run(self, line: bytes) -> None:
        return  # fake function for linux target


def detect_port() -> Union[str, NoReturn]:
    """Detect connected ports and return the highest-priority one."""
    try:
        port = _pylib_detect_port()
    except NoSerialPortFoundError:
        log.die('No serial ports detected.')

    log.print(f'Using autodetected port {port}', style='yellow')
    return port


def _run_monitor(
    *,
    port: Optional[str],
    no_reset: bool,
    disable_address_decoding: bool,
    baud: int,
    make: str,
    encrypted: bool,
    toolchain_prefix: str,
    eol: Optional[str],
    rom_elf_file: Optional[str],
    print_filter: str,
    decode_coredumps: str,
    decode_panic: str,
    target: str,
    revision: int,
    ws: Optional[str],
    timestamps: bool,
    timestamp_format: str,
    force_color: bool,
    disable_auto_color: bool,
    open_port_attempts: int,
    save_log: bool,
    elf_files: Tuple[str, ...],
) -> None:
    """Run the monitor with the parsed CLI parameters.

    Factored out of `main` so the same execution path can be
    invoked from the click command (production) and from tests that want
    to drive the monitor without going through ``cli.main(argv)``.
    """
    # Apply the CLI color policy to Rich-based monitor messages as well as
    # miniterm's serial output. Reinstalling also resets a previous invocation.
    install_monitor_log(force_color=force_color)

    # Without a TTY on stdin (pipe, file, CI) interactive key reading is not
    # possible; switch to Command-Stream Mode, where line-based commands are
    # read from stdin instead (see CommandReader).
    command_stream_mode = not sys.stdin.isatty()

    # Default EOL: LF for Linux targets, CR otherwise. Matches the
    # historical behaviour the existing host tests pin.
    resolved_eol = eol or ('LF' if target == 'linux' else 'CR')

    if rom_elf_file is None:
        resolved_rom_elf = get_rom_elf_path(target, revision)
    else:
        resolved_rom_elf = rom_elf_file

    # Remove the parallel jobserver arguments from MAKEFLAGS, as any
    # parent make is only running 1 job (monitor), so we can re-spawn
    # all of the child makes we need (the -j argument remains part of
    # MAKEFLAGS).
    try:
        makeflags = os.environ[MAKEFLAGS_ENVIRON]
        makeflags = re.sub(r'--jobserver[^ =]*=[0-9,]+ ?', '', makeflags)
        os.environ[MAKEFLAGS_ENVIRON] = makeflags
    except KeyError:
        pass  # not running a make jobserver

    # Pin the IDE WebSocket URL on the shared esp_pylib.ws module *before*
    # constructing the monitor's WebSocketClient. This means `log.warn` /
    # `log.err` calls forward their structured diagnostics to the same URL as
    # the gdb / coredump event channel without each call site having to know about the URL.
    if ws:
        try:
            from esp_pylib.ws import set_ws_url as _set_ide_ws_url

            _set_ide_ws_url(ws)
        except ImportError:
            # Python 3.7 path: esp-pylib's [ide] extra isn't installed, so
            # only the legacy WebSocketClient backend will speak to the
            # IDE.
            pass

    ws_client = WebSocketClient(ws) if ws else None
    # An environment variable (not a CLI flag) keeps an older monitor
    # starting when a newer IDE advertises features it does not yet
    # implement.
    ide_flash = ws_client is not None and 'flash' in _parse_ws_features()

    elf_files_list = list(elf_files)

    exit_code = 0
    try:
        cls: Type[Monitor]
        if target == 'linux':
            serial_instance = None
            cls = LinuxMonitor
            log.print(f'esp-idf-monitor {__version__} on linux', style='yellow')
        else:
            # Use a local variable so any in-flight port-name fixups don't
            # leak back into ``port`` (which is also passed to the env-var
            # propagation below verbatim, matching the legacy contract that
            # downstream tools like idf.py inspect ``ESPPORT``).
            active_port = port

            # If no port was given, detect connected ports and use one of them.
            if active_port is None:
                active_port = detect_port()
            # GDB uses CreateFile to open COM port, which requires the COM name
            # to be r'\\.\COMx' if the COM number is larger than 10.
            if os.name == 'nt' and active_port.startswith('COM'):
                active_port = active_port.replace('COM', r'\\.\COM')
                log.warn('GDB cannot open serial ports accessed as COMx')
                log.note(f'Using {active_port} instead...')
            elif active_port.startswith('/dev/tty.') and sys.platform == 'darwin':
                active_port = active_port.replace('/dev/tty.', '/dev/cu.')
                log.warn('Serial ports accessed as /dev/tty.* will hang gdb if launched.')
                log.note(f'Using {active_port} instead...')

            serial_instance = serial.serial_for_url(active_port, baud, do_not_open=True, exclusive=True)
            # setting write timeout is not supported for RFC2217 in pyserial
            if not active_port.startswith('rfc2217://'):
                serial_instance.write_timeout = 0.3

            # Pass the actual used port to callee of idf_monitor (e.g.
            # idf.py / cmake) through the ``ESPPORT`` environment
            # variable. Note that the env var must carry the ORIGINAL
            # ``port`` argument without any in-flight fixups (idf.py has
            # a check for this).
            espport_val = str(port)
            os.environ.update(
                {ESPPORT_ENVIRON: espport_val, ESPTOOL_OPEN_PORT_ATTEMPTS_ENVIRON: str(open_port_attempts)}
            )

            cls = SerialMonitor
            log.print(
                f'esp-idf-monitor {__version__} on {serial_instance.name} {serial_instance.baudrate}',
                style='yellow',
            )

        monitor = cls(
            serial_instance,
            elf_files_list,
            print_filter,
            make,
            encrypted,
            not no_reset,
            open_port_attempts,
            toolchain_prefix,
            resolved_eol,
            decode_coredumps,
            decode_panic,
            target,
            ws_client,
            not disable_address_decoding,
            timestamps,
            timestamp_format,
            force_color,
            disable_auto_color,
            resolved_rom_elf,
            command_stream_mode,
            ide_flash=ide_flash,
        )

        if save_log:
            monitor.logger.start_logging()

        if command_stream_mode:
            extras = ['send <text>', 'sleep <seconds>', 'expect [--timeout <seconds>] <regex>', 'exit']
            log.print(
                'Standard input is not a TTY, running in Command-Stream Mode. Reading commands '
                f'from stdin: {", ".join(list(CommandReader.COMMANDS) + extras)} '
                "| Quit: 'exit' command, EOF or Ctrl+C",
                style='yellow',
            )
        else:
            log.print(
                'Quit: {q} | Menu: {m} | Help: {m} followed by {h}'.format(
                    q=key_description(EXIT_KEY), m=key_description(MENU_KEY), h=key_description(CTRL_H)
                ),
                style='yellow',
            )

        if print_filter != DEFAULT_PRINT_FILTER:
            msg = ''
            # Check if environment variable was used to set print_filter
            if print_filter == os.environ.get('ESP_IDF_MONITOR_PRINT_FILTER', None):
                msg = ' (set with ESP_IDF_MONITOR_PRINT_FILTER environment variable)'
            log.print(f'Print filter: "{print_filter}"{msg}', style='yellow')
        Config().load_configuration(verbose=True)
        monitor.main_loop()
        # In Command-Stream Mode the console reader is the CommandReader, which
        # writes its exit code before queuing the stop the main loop has just
        # processed, so it is up to date here.
        if isinstance(monitor.console_reader, CommandReader):
            exit_code = monitor.console_reader.exit_code
    except (KeyboardInterrupt, _MonitorAbort):
        pass
    finally:
        if ws_client:
            ws_client.close()
    if exit_code:
        sys.exit(exit_code)


def main() -> None:
    """CLI entry point invoked by the `idf-monitor` console script.

    Wires the rich-click command in `argument_parser` to the
    `_run_monitor` implementation and installs the IDE exception
    reporting hook before any other work. `install_exception_reporting`
    is safe to call multiple times and chains to any pre-installed
    `sys.excepthook` / `threading.excepthook`, so a wrapping IDE
    integration that already set its own hook keeps working.

    `install_monitor_log` is called here - at the application entry point -
    rather than on package import, so merely importing `esp_idf_monitor`
    (e.g. idf.py importing `get_ansi_converter`) does not hijack the caller's
    shared esp-pylib logger with the monitor's `--- ` prefix.
    """
    install_monitor_log()
    install_exception_reporting()
    try:
        _cli_invoke(_run_monitor)
    except FatalError as e:
        log.die(str(e))
