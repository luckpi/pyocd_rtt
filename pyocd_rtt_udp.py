"""pyOCD RTT to UDP forwarder with TUI interface.

Connects to an MCU via a debug probe, reads RTT output,
and forwards it bidirectionally over UDP.
"""

import json
import os
import socket
import threading
import time
from datetime import datetime

from pyocd.core.helpers import ConnectHelper
from pyocd.debug.rtt import RTTControlBlock

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Header, Footer, Static, RichLog, Select
from textual.worker import get_current_worker

_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

_RECONNECT_DELAY = 2.0


def format_size(n: int) -> str:
    """Format a byte count into a human-readable string."""
    if n < 1024:
        return f"{n} B"
    elif n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    else:
        return f"{n / (1024 * 1024):.1f} MB"


def parse_int(value) -> int | None:
    """Parse an integer from a string (supports hex like '0x20000000') or int."""
    if value is None:
        return None
    if isinstance(value, str):
        return int(value, 0)
    return int(value)


def _load_target_options() -> list:
    """Load available target MCU options from pyocd."""
    opts = [("auto", "auto")]
    try:
        from pyocd.target import TARGET
        for name in sorted(TARGET.keys()):
            opts.append((name, name))
    except Exception:
        pass
    return opts


class TargetScreen(Screen):
    """Screen for selecting the target MCU device."""

    def __init__(self, options: list, current: str | None) -> None:
        super().__init__()
        self._options = options
        self._current = current
        self._ready = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Select Target Device", id="title")
            yield Select(
                options=self._options,
                value=self._current if self._current else "auto",
                id="target_sel",
                allow_blank=False,
            )
            yield Static("Enter confirm  Esc cancel", id="hint")

    def on_mount(self) -> None:
        self.call_after_refresh(lambda: setattr(self, "_ready", True))

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._ready and event.value is not Select.BLANK:
            self.dismiss(str(event.value))

    def on_key(self, event) -> None:
        if event.key == "escape":
            self.dismiss(None)


class RTTUDPApp(App):
    """TUI application for RTT to UDP forwarding."""

    CSS = """
    #info  { height: 1; background: $panel; padding: 0 1; }
    #stats { height: 1; background: $panel; padding: 0 1; }
    #log_area { height: 1fr; border: solid $primary; }
    TargetScreen Vertical {
        align: center middle;
        width: 45;
        height: auto;
        background: $panel;
        border: solid $primary;
        padding: 1 2;
    }
    """

    BINDINGS = [
        ("q", "quit", "Quit"),
        ("i", "toggle_input", "Toggle Display"),
        ("t", "select_target", "Select Target"),
        ("c", "toggle_connect", "Connect/Disconnect"),
    ]

    _MODE_LABELS = {0: "[In+Out]", 1: "[Out]", 2: "[In]", 3: "[Off]"}

    def __init__(self) -> None:
        super().__init__()
        self._display_mode = 3  # default Off
        self._selected_target: str | None = None
        self._paused = False
        self._break_event = threading.Event()
        self._reconnect_event = threading.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("\u25cf Disconnected  |  --  |  UDP: --", id="info")
        yield Static("Pkts: 0  |  0 B  |  0 B/s", id="stats")
        yield RichLog(id="log_area", highlight=True, wrap=True, max_lines=500)
        yield Footer()

    def on_mount(self) -> None:
        self.run_worker(self._pyocd_loop, thread=True)

    # -- helpers called from main thread --

    def _refresh(self, **kwargs: str) -> None:
        for wid, text in kwargs.items():
            self.query_one(f"#{wid}", Static).update(text)

    def _write_log(self, text: str) -> None:
        self.query_one("#log_area", RichLog).write(text)

    def _log_program(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.query_one("#log_area", RichLog).write(f"[{ts}] {text}")

    def _mode_tag(self) -> str:
        return f"  |  {self._MODE_LABELS[self._display_mode]}"

    def action_toggle_input(self) -> None:
        self._display_mode = (self._display_mode + 1) % 4
        self._write_log(f"[system] Display: {self._MODE_LABELS[self._display_mode]}")

    def action_toggle_connect(self) -> None:
        self._paused = not self._paused
        self._break_event.set()
        if not self._paused:
            self._reconnect_event.set()
        label = "Disconnecting" if self._paused else "Reconnecting"
        self._write_log(f"[system] {label}...")

    def action_select_target(self) -> None:
        try:
            with open(_CFG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
        current = self._selected_target or cfg.get("probe", {}).get("target_override")
        self.push_screen(
            TargetScreen(_load_target_options(), current),
            self._on_target_selected,
        )

    def _on_target_selected(self, value: str | None) -> None:
        if value is None:
            return
        new_target = None if value == "auto" else value
        if new_target != self._selected_target:
            self._selected_target = new_target
            tag = new_target or "auto"
            self._write_log(f"[system] Target set to: {tag}")
            self._break_event.set()
            self._reconnect_event.set()
            self._paused = False

    # -- worker thread --

    def _pyocd_loop(self) -> None:
        """Main worker loop: connect to probe, forward RTT <-> UDP."""
        while True:
            worker = get_current_worker()
            self._reconnect_event.clear()
            self._break_event.clear()

            try:
                with open(_CFG_PATH, "r", encoding="utf-8") as f:
                    config = json.load(f)
                probe_cfg = config["probe"]
                rtt_cfg = config["rtt"]
                udp_cfg = config["udp"]
            except Exception as e:
                self.call_from_thread(self._refresh, info=f"Config error: {e}")
                self.call_from_thread(self._log_program, f"Config error: {e}")
                return

            target_override = (
                self._selected_target
                if self._selected_target is not None
                else probe_cfg.get("target_override")
            )

            udp_host = udp_cfg.get("host", "127.0.0.1")
            local_port = int(udp_cfg.get("local_port", 9998))
            target_port = int(udp_cfg.get("target_port", 9999))
            poll_interval = max(rtt_cfg.get("poll_interval_ms", 1), 1) / 1000.0

            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", local_port))
                sock.setblocking(False)
                dst = (udp_host, target_port)
                udp_str = f"{udp_host}:{target_port}"
                local_str = f"0.0.0.0:{local_port}"
                udp_disp = f":{local_port} \u2194 {udp_str}"
                tgt_disp = target_override or "auto"

                self.call_from_thread(
                    self._refresh,
                    info=f"\u25cf Connecting ({tgt_disp})...  |  {udp_disp}{self._mode_tag()}",
                )
                self.call_from_thread(
                    self._log_program,
                    f"UDP {local_str} \u2194 {udp_str}  target={tgt_disp}",
                )

                try:
                    with ConnectHelper.session_with_chosen_probe(
                        unique_id=probe_cfg.get("unique_id"),
                        target_override=target_override,
                        frequency=probe_cfg.get("frequency"),
                    ) as session:

                        target = session.board.target
                        tgt = target.part_number or "unknown"
                        self.call_from_thread(self._log_program, f"Target: {tgt}")

                        rtt_address = parse_int(rtt_cfg.get("rtt_address"))
                        rtt_size = parse_int(rtt_cfg.get("rtt_search_size"))
                        if rtt_address is not None:
                            addr_str = f"0x{rtt_address:08X}"
                            size_str = (
                                f"+0x{rtt_size:X}" if rtt_size
                                else " (pinned)"
                            )
                            search_info = f"RTT@{addr_str}{size_str}"
                        else:
                            search_info = "RTT auto"
                        self.call_from_thread(
                            self._refresh,
                            info=f"\u25cf Searching {search_info}  |  {tgt}  |  {udp_disp}{self._mode_tag()}",
                        )
                        self.call_from_thread(
                            self._log_program,
                            f"RTT search: {search_info}",
                        )

                        if worker.is_cancelled:
                            break

                        control_block = RTTControlBlock.from_target(
                            target,
                            address=rtt_address,
                            size=rtt_size,
                        )
                        control_block.start()

                        channel_idx = rtt_cfg["channel_index"]
                        if channel_idx >= len(control_block.up_channels):
                            self.call_from_thread(
                                self._refresh,
                                info=f"\u25cf No up-channel {channel_idx}  |  {tgt}",
                            )
                            raise RuntimeError(f"No up-channel {channel_idx}")

                        up_chan = control_block.up_channels[channel_idx]
                        ch = f"{up_chan.name or 'unnamed'}({up_chan.size}B)"

                        down_chan = None
                        if channel_idx < len(control_block.down_channels):
                            down_chan = control_block.down_channels[channel_idx]
                            self.call_from_thread(
                                self._log_program,
                                f"Down-channel: {down_chan.name or 'unnamed'}({down_chan.size}B)",
                            )

                        target.resume()

                        self.call_from_thread(self._log_program, f"RTT channel: {ch}")
                        self.call_from_thread(self._log_program, "Target resumed, forwarding started")
                        self.call_from_thread(
                            self._refresh,
                            info=f"\u25cf Connected  |  {tgt}  |  {ch}  |  {udp_disp}{self._mode_tag()}",
                        )

                        rtt_up_pkts = 0
                        rtt_up_bytes = 0
                        rtt_down_pkts = 0
                        rtt_down_bytes = 0
                        udp_out_pkts = 0
                        udp_out_bytes = 0
                        udp_in_pkts = 0
                        udp_in_bytes = 0
                        t_start = time.time()
                        last_send = 0.0
                        last_ui = 0.0

                        while not worker.is_cancelled and not self._break_event.is_set():
                            time.sleep(poll_interval)
                            if worker.is_cancelled or self._break_event.is_set():
                                break

                            data = up_chan.read()
                            if data:
                                sock.sendto(data, dst)
                                dlen = len(data)
                                rtt_up_pkts += 1
                                rtt_up_bytes += dlen
                                udp_out_pkts += 1
                                udp_out_bytes += dlen
                                last_send = time.time()

                                if self._display_mode < 2:
                                    try:
                                        text = data.decode("utf-8", errors="replace").rstrip()
                                        if text:
                                            self.call_from_thread(self._write_log, text)
                                    except Exception:
                                        pass

                            while True:
                                try:
                                    recv_data, addr = sock.recvfrom(4096)
                                except BlockingIOError:
                                    break
                                dlen = len(recv_data)
                                udp_in_pkts += 1
                                udp_in_bytes += dlen
                                if down_chan:
                                    written = down_chan.write(recv_data)
                                    if written:
                                        rtt_down_pkts += 1
                                        rtt_down_bytes += written
                                    else:
                                        self.call_from_thread(
                                            self._log_program,
                                            f"RTT down-channel full, dropped {dlen} B",
                                        )
                                if self._display_mode in (0, 2):
                                    try:
                                        text = recv_data.decode("utf-8", errors="replace").rstrip()
                                        if text:
                                            self.call_from_thread(
                                                self._write_log,
                                                f"[udp \u2190 {addr[0]}:{addr[1]}] {text}",
                                            )
                                    except Exception:
                                        pass

                            now = time.time()
                            if now - last_ui > 0.25:
                                elapsed = now - t_start if now > t_start else 0.001
                                rtt_up_rate = rtt_up_bytes / elapsed
                                rtt_down_rate = rtt_down_bytes / elapsed
                                udp_out_rate = udp_out_bytes / elapsed
                                udp_in_rate = udp_in_bytes / elapsed
                                active = (now - last_send) < 1.0
                                udp_status = f"{udp_disp} [active]" if active else f"{udp_disp} [idle]"

                                parts = [
                                    f"RTT: \u2191{format_size(rtt_up_bytes)} {format_size(int(rtt_up_rate))}/s",
                                ]
                                if down_chan:
                                    parts.append(
                                        f"\u2193{format_size(rtt_down_bytes)} {format_size(int(rtt_down_rate))}/s"
                                    )
                                parts.append(
                                    f"UDP: \u2191{format_size(udp_out_bytes)} {format_size(int(udp_out_rate))}/s"
                                )
                                if udp_in_pkts > 0:
                                    parts.append(
                                        f"\u2193{format_size(udp_in_bytes)} {format_size(int(udp_in_rate))}/s"
                                    )
                                parts.append(f"Pkts: {rtt_up_pkts}")
                                if udp_in_pkts > 0:
                                    parts.append(f"\u2190{udp_in_pkts}")

                                stats_line = "  |  ".join(parts)

                                self.call_from_thread(
                                    self._refresh,
                                    info=f"\u25cf Connected  |  {tgt}  |  {ch}  |  {udp_status}{self._mode_tag()}",
                                    stats=stats_line,
                                )
                                last_ui = now

                    self._break_event.clear()

                except Exception as e:
                    self.call_from_thread(self._log_program, f"MCU disconnected: {e}")
                    time.sleep(_RECONNECT_DELAY)

                # ---- Phase 3: disconnected fallback ----
                pause_label = "Paused" if self._paused else "Disconnected"
                self.call_from_thread(
                    self._refresh,
                    info=f"\u25cf {pause_label} (UDP listening)  |  {udp_disp}{self._mode_tag()}",
                )
                self.call_from_thread(
                    self._log_program,
                    f"UDP listener active (MCU not connected){' [paused]' if self._paused else ''}",
                )

                reply_count = 0
                while not worker.is_cancelled and not self._reconnect_event.is_set():
                    try:
                        recv_data, addr = sock.recvfrom(4096)
                        sock.sendto(b"MCU not connected\n", addr)
                        reply_count += 1
                        self.call_from_thread(
                            self._log_program,
                            f"Replied 'not connected' to {addr[0]}:{addr[1]} (x{reply_count})",
                        )
                        self.call_from_thread(
                            self._refresh,
                            stats=f"UDP replies: {reply_count}",
                        )
                    except BlockingIOError:
                        time.sleep(0.1)

            finally:
                sock.close()

            if worker.is_cancelled and not self._reconnect_event.is_set():
                self.call_from_thread(self._log_program, "Stopped")
                self.call_from_thread(self._refresh, info="\u25cf Stopped", stats="")
                return

            self.call_from_thread(self._log_program, "Reconnecting with new target...")


if __name__ == "__main__":
    RTTUDPApp().run()
