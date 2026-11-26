import os
import sys
import threading
import time
from typing import Callable, Optional, List

try:
    import tkinter as tk
    import customtkinter as ctk
    HAS_GUI = True
except Exception:
    HAS_GUI = False

try:
    from GUI.theme import (
        BG_MAIN, BG_HEADER, BG_PANEL, BG_CARD, BG_INPUT, BG_INPUT_HOVER,
        BORDER_COLOR, TEXT_PRIMARY, TEXT_SECONDARY, TEXT_MUTED,
        ACCENT_BLUE, ACCENT_BLUE_HOVER, ACCENT_GREEN, ACCENT_GREEN_BG,
        ACCENT_AMBER, ACCENT_AMBER_BG, ACCENT_RED, ACCENT_RED_HOVER,
        LOG_BG, LOG_TEXT, LOG_BORDER
    )
    from GUI.dashboard_func import (
        calculate_uptime,
        parse_replica_target,
        format_replica_label,
        format_containers_breakdown,
        format_uptime_port,
        extract_container_name,
        query_docker_cluster_stats,
        fetch_container_logs_text,
        scale_docker_cluster,
        copy_url_to_clipboard as func_copy_url,
        open_url_in_browser as func_open_url,
    )
except ImportError:
    # Support direct execution: python GUI/dashboard.py
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    from GUI.theme import (
        BG_MAIN, BG_HEADER, BG_PANEL, BG_CARD, BG_INPUT, BG_INPUT_HOVER,
        BORDER_COLOR, TEXT_PRIMARY, TEXT_SECONDARY, TEXT_MUTED,
        ACCENT_BLUE, ACCENT_BLUE_HOVER, ACCENT_GREEN, ACCENT_GREEN_BG,
        ACCENT_AMBER, ACCENT_AMBER_BG, ACCENT_RED, ACCENT_RED_HOVER,
        LOG_BG, LOG_TEXT, LOG_BORDER
    )
    from GUI.dashboard_func import (
        calculate_uptime,
        parse_replica_target,
        format_replica_label,
        format_containers_breakdown,
        format_uptime_port,
        extract_container_name,
        query_docker_cluster_stats,
        fetch_container_logs_text,
        scale_docker_cluster,
        copy_url_to_clipboard as func_copy_url,
        open_url_in_browser as func_open_url,
    )


if HAS_GUI:
    class ClusterManagerGUI(ctk.CTk):
        def __init__(
            self,
            mode_title: str = "Multi-Instance Cluster",
            initial_replicas: int = 1,
            autoscale_enabled: bool = False,
            autoscale_min: int = 1,
            autoscale_max: int = 5,
            start_time: float = None,
            on_scale_requested: Optional[Callable[[int], bool]] = None,
            on_autoscale_toggled: Optional[Callable[[bool], None]] = None,
            on_shutdown: Optional[Callable[[], None]] = None,
            get_tunnel_url: Optional[Callable[[], str]] = None,
            get_all_logs: Optional[Callable[[], List[str]]] = None,
            log_callback: Optional[Callable[[str], None]] = None,
        ):
            super().__init__()

            self.mode_title = mode_title
            self.replica_count = initial_replicas
            self.autoscale_enabled = autoscale_enabled
            self.autoscale_min = autoscale_min
            self.autoscale_max = autoscale_max
            self.start_time = start_time if start_time is not None else time.time()

            self.on_scale_requested = on_scale_requested
            self.on_autoscale_toggled = on_autoscale_toggled
            self.on_shutdown = on_shutdown
            self.get_tunnel_url = get_tunnel_url
            self.get_all_logs = get_all_logs
            self.log_callback = log_callback

            self.selected_log_source = "Launcher & Cluster Logs"
            self._tunnel_url = "Connecting..."

            # Window Setup
            self.title("HanyaMusic API Cluster Manager")
            width, height = 1100, 780
            self.geometry(f"{width}x{height}")
            self.minsize(940, 640)
            self.configure(fg_color=BG_MAIN)
            self.center_window(width, height)

            ctk.set_appearance_mode("Dark")
            ctk.set_default_color_theme("blue")

            self.protocol("WM_DELETE_WINDOW", self.on_close)

            self._create_widgets()
            self._start_periodic_updates()

        def center_window(self, width: int, height: int):
            self.update_idletasks()
            screen_width = self.winfo_screenwidth()
            screen_height = self.winfo_screenheight()
            x = max(0, (screen_width - width) // 2)
            y = max(0, (screen_height - height) // 2)
            self.geometry(f"{width}x{height}+{x}+{y}")

        # ── GUI Paint & Layout ──

        def _create_widgets(self):
            # 1. Top Header Frame
            self.header_frame = ctk.CTkFrame(self, corner_radius=12, fg_color=BG_HEADER)
            self.header_frame.pack(fill="x", padx=18, pady=(16, 10))

            title_col = ctk.CTkFrame(self.header_frame, fg_color="transparent")
            title_col.pack(side="left", padx=20, pady=12)

            title_label = ctk.CTkLabel(
                title_col,
                text="HanyaMusic Cluster Manager",
                font=ctk.CTkFont(size=20, weight="bold"),
                text_color=TEXT_PRIMARY
            )
            title_label.pack(anchor="w")

            subtitle_label = ctk.CTkLabel(
                title_col,
                text="API reverse proxy, load balancer & replica orchestrator",
                font=ctk.CTkFont(size=12),
                text_color=TEXT_MUTED
            )
            subtitle_label.pack(anchor="w")

            self.mode_badge = ctk.CTkLabel(
                self.header_frame,
                text=f"●  {self.mode_title.upper()}",
                fg_color=ACCENT_GREEN_BG,
                text_color=ACCENT_GREEN,
                font=ctk.CTkFont(size=11, weight="bold"),
                corner_radius=14,
                padx=16,
                pady=6
            )
            self.mode_badge.pack(side="right", padx=20, pady=16)

            # 2. Scaling & Autoscale Control Strip
            control_bar = ctk.CTkFrame(self, corner_radius=10, fg_color=BG_PANEL)
            control_bar.pack(fill="x", padx=18, pady=(0, 10))

            ctk.CTkLabel(
                control_bar,
                text="Scale API Replicas:",
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_SECONDARY
            ).pack(side="left", padx=(16, 8), pady=10)

            scale_options = [
                "1 Instance", "2 Replicas", "3 Replicas", "4 Replicas",
                "5 Replicas", "6 Replicas", "8 Replicas", "10 Replicas"
            ]
            self.scale_menu = ctk.CTkOptionMenu(
                control_bar,
                values=scale_options,
                fg_color=BG_INPUT,
                button_color=BG_INPUT_HOVER,
                button_hover_color=ACCENT_BLUE_HOVER,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=12),
                dropdown_fg_color=BG_PANEL,
                dropdown_text_color=TEXT_PRIMARY,
                dropdown_hover_color=BG_INPUT_HOVER,
                width=135
            )
            self.scale_menu.set(format_replica_label(self.replica_count))
            self.scale_menu.pack(side="left", padx=4, pady=10)

            self.apply_scale_btn = ctk.CTkButton(
                control_bar,
                text="Apply Scale",
                fg_color=ACCENT_BLUE,
                hover_color=ACCENT_BLUE_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.apply_cluster_scaling,
                width=120,
                height=32
            )
            self.apply_scale_btn.pack(side="left", padx=10, pady=10)

            sep = ctk.CTkFrame(control_bar, width=1, height=24, fg_color=BORDER_COLOR)
            sep.pack(side="left", padx=12, pady=8)

            self.autoscale_switch = ctk.CTkSwitch(
                control_bar,
                text=f"Autoscale ({self.autoscale_min}–{self.autoscale_max})",
                font=ctk.CTkFont(size=12),
                text_color=TEXT_SECONDARY,
                progress_color=ACCENT_GREEN,
                button_color=TEXT_PRIMARY,
                command=self._toggle_autoscale,
            )
            if self.autoscale_enabled:
                self.autoscale_switch.select()
            else:
                self.autoscale_switch.deselect()
            self.autoscale_switch.pack(side="left", padx=8, pady=10)

            self.scale_status_lbl = ctk.CTkLabel(
                control_bar,
                text=f"Active: {self.replica_count} Replicas",
                font=ctk.CTkFont(size=12),
                text_color=TEXT_MUTED
            )
            self.scale_status_lbl.pack(side="right", padx=18, pady=10)

            # 3. KPI Metric Cards (4 Columns)
            self.kpi_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.kpi_frame.pack(fill="x", padx=18, pady=(0, 10))
            self.kpi_frame.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="kpi")

            # Card 1: Cloudflare Tunnel
            card1 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color=BG_CARD)
            card1.grid(row=0, column=0, padx=(0, 6), pady=0, sticky="nsew")

            ctk.CTkLabel(
                card1,
                text="PUBLIC TUNNEL",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=TEXT_MUTED
            ).pack(anchor="w", padx=14, pady=(12, 4))

            self.url_label = ctk.CTkLabel(
                card1,
                text="Connecting...",
                font=ctk.CTkFont(family="Monospace", size=11, weight="bold"),
                text_color=ACCENT_AMBER,
                wraplength=220,
                justify="left"
            )
            self.url_label.pack(anchor="w", padx=14, pady=(0, 4))

            self.fb_label = ctk.CTkLabel(
                card1,
                text="● Firebase: Pending",
                font=ctk.CTkFont(size=10),
                text_color=TEXT_MUTED
            )
            self.fb_label.pack(anchor="w", padx=14, pady=(0, 12))

            # Card 2: Containers
            card2 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color=BG_CARD)
            card2.grid(row=0, column=1, padx=6, pady=0, sticky="nsew")

            ctk.CTkLabel(
                card2,
                text="CONTAINERS",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=TEXT_MUTED
            ).pack(anchor="w", padx=14, pady=(12, 4))

            self.cnt_label = ctk.CTkLabel(
                card2,
                text=f"{2 + self.replica_count} Active",
                font=ctk.CTkFont(size=16, weight="bold"),
                text_color=ACCENT_GREEN
            )
            self.cnt_label.pack(anchor="w", padx=14, pady=(0, 2))

            self.cnt_sub_lbl = ctk.CTkLabel(
                card2,
                text=format_containers_breakdown(self.replica_count),
                font=ctk.CTkFont(size=10),
                text_color=TEXT_MUTED,
                justify="left"
            )
            self.cnt_sub_lbl.pack(anchor="w", padx=14, pady=(0, 12))

            # Card 3: Docker Images
            card3 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color=BG_CARD)
            card3.grid(row=0, column=2, padx=6, pady=0, sticky="nsew")

            ctk.CTkLabel(
                card3,
                text="IMAGES",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=TEXT_MUTED
            ).pack(anchor="w", padx=14, pady=(12, 4))

            self.img_label = ctk.CTkLabel(
                card3,
                text="3 Cached",
                font=ctk.CTkFont(size=16, weight="bold"),
                text_color=TEXT_PRIMARY
            )
            self.img_label.pack(anchor="w", padx=14, pady=(0, 2))

            ctk.CTkLabel(
                card3,
                text="credentials-api, nginx, redis",
                font=ctk.CTkFont(size=10),
                text_color=TEXT_MUTED,
                justify="left"
            ).pack(anchor="w", padx=14, pady=(0, 12))

            # Card 4: Cluster Health & Uptime
            card4 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color=BG_CARD)
            card4.grid(row=0, column=3, padx=(6, 0), pady=0, sticky="nsew")

            ctk.CTkLabel(
                card4,
                text="SYSTEM HEALTH",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=TEXT_MUTED
            ).pack(anchor="w", padx=14, pady=(12, 4))

            self.health_lbl = ctk.CTkLabel(
                card4,
                text="● Operational",
                font=ctk.CTkFont(size=15, weight="bold"),
                text_color=ACCENT_GREEN
            )
            self.health_lbl.pack(anchor="w", padx=14, pady=(0, 2))

            self.uptime_port_lbl = ctk.CTkLabel(
                card4,
                text=format_uptime_port("00:00:00", 8000),
                font=ctk.CTkFont(size=10),
                text_color=TEXT_MUTED,
                justify="left"
            )
            self.uptime_port_lbl.pack(anchor="w", padx=14, pady=(0, 12))

            # 4. Live Logs Section
            log_header_frame = ctk.CTkFrame(self, fg_color="transparent")
            log_header_frame.pack(fill="x", padx=18, pady=(4, 6))

            ctk.CTkLabel(
                log_header_frame,
                text="Live System Logs",
                font=ctk.CTkFont(size=13, weight="bold"),
                text_color=TEXT_PRIMARY
            ).pack(side="left", padx=2)

            self.clear_logs_btn = ctk.CTkButton(
                log_header_frame,
                text="Clear Display",
                fg_color=BG_INPUT,
                hover_color=BG_INPUT_HOVER,
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(size=11),
                command=self.clear_logs,
                width=100,
                height=28
            )
            self.clear_logs_btn.pack(side="right", padx=(6, 0))

            self.fetch_logs_btn = ctk.CTkButton(
                log_header_frame,
                text="Refresh Logs",
                fg_color=BG_INPUT,
                hover_color=BG_INPUT_HOVER,
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(size=11),
                command=self.refresh_current_logs,
                width=100,
                height=28
            )
            self.fetch_logs_btn.pack(side="right", padx=6)

            self.log_selector = ctk.CTkOptionMenu(
                log_header_frame,
                values=["Launcher & Cluster Logs"],
                command=self.on_log_source_change,
                fg_color=BG_INPUT,
                button_color=BG_INPUT_HOVER,
                button_hover_color=ACCENT_BLUE_HOVER,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=11),
                dropdown_fg_color=BG_PANEL,
                dropdown_text_color=TEXT_PRIMARY,
                dropdown_hover_color=BG_INPUT_HOVER,
                width=240,
                height=28
            )
            self.log_selector.pack(side="right", padx=6)

            # Log Textbox
            self.log_textbox = ctk.CTkTextbox(
                self,
                corner_radius=10,
                fg_color=LOG_BG,
                text_color=LOG_TEXT,
                border_width=1,
                border_color=LOG_BORDER,
                font=ctk.CTkFont(family="Monospace", size=11),
                wrap="none"
            )
            self.log_textbox.pack(fill="both", expand=True, padx=18, pady=(0, 12))

            # 5. Footer Action Bar
            footer_frame = ctk.CTkFrame(self, fg_color="transparent")
            footer_frame.pack(fill="x", padx=18, pady=(0, 16))

            self.copy_btn = ctk.CTkButton(
                footer_frame,
                text="Copy Tunnel URL",
                fg_color=BG_INPUT,
                hover_color=BG_INPUT_HOVER,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.copy_url_to_clipboard,
                width=150,
                height=34
            )
            self.copy_btn.pack(side="left", padx=(0, 8))

            self.open_btn = ctk.CTkButton(
                footer_frame,
                text="Open in Browser",
                fg_color=BG_INPUT,
                hover_color=BG_INPUT_HOVER,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.open_url_in_browser,
                width=150,
                height=34
            )
            self.open_btn.pack(side="left", padx=4)

            self.shutdown_btn = ctk.CTkButton(
                footer_frame,
                text="Stop & Shutdown",
                fg_color=ACCENT_RED,
                hover_color=ACCENT_RED_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.on_close,
                width=150,
                height=34
            )
            self.shutdown_btn.pack(side="right", padx=(8, 0))

        # ── Public Safe Updaters (Thread-Safe) ──

        def set_mode(self, mode_str: str, is_active: bool = True):
            def _update():
                color = ACCENT_GREEN if is_active else TEXT_MUTED
                bg = ACCENT_GREEN_BG if is_active else BG_INPUT
                self.mode_badge.configure(
                    text=f"●  {mode_str.upper()}",
                    text_color=color,
                    fg_color=bg
                )
            self.after(0, _update)

        def set_tunnel_url(self, url: str):
            self._tunnel_url = url
            def _update():
                self.url_label.configure(text=url, text_color="#38BDF8")
            self.after(0, _update)

        def set_firebase_status(self, text_str: str, is_success: Optional[bool] = None):
            def _update():
                if is_success is True:
                    self.fb_label.configure(text=f"● Firebase: {text_str}", text_color=ACCENT_GREEN)
                elif is_success is False:
                    self.fb_label.configure(text=f"● Firebase: {text_str}", text_color=ACCENT_RED)
                else:
                    self.fb_label.configure(text=f"● Firebase: {text_str}", text_color=TEXT_MUTED)
            self.after(0, _update)

        def set_replica_count(self, n: int):
            self.replica_count = n
            label = format_replica_label(n)
            breakdown = format_containers_breakdown(n)
            def _update():
                try:
                    self.scale_status_lbl.configure(text=f"Active: {n} Replicas")
                    self.cnt_label.configure(text=f"{2 + n} Active")
                    self.cnt_sub_lbl.configure(text=breakdown)
                    self.scale_menu.set(label)
                except Exception:
                    pass
            self.after(0, _update)

        def append_log(self, text_line: str):
            def _update():
                if "Launcher" in self.selected_log_source:
                    self.log_textbox.configure(state="normal")
                    self.log_textbox.insert("end", text_line + "\n")
                    self.log_textbox.see("end")
                    self.log_textbox.configure(state="disabled")
            self.after(0, _update)

        def clear_logs(self):
            self.log_textbox.configure(state="normal")
            self.log_textbox.delete("1.0", "end")
            self.log_textbox.configure(state="disabled")

        # ── UI Actions & Event Dispatching ──

        def apply_cluster_scaling(self):
            target_scale = parse_replica_target(self.scale_menu.get(), default=1)
            self.apply_scale_btn.configure(state="disabled", text="Scaling...")
            self.scale_status_lbl.configure(text=f"Scaling to {target_scale} replicas...")

            def _scale_task():
                if self.on_scale_requested:
                    success = self.on_scale_requested(target_scale)
                else:
                    success = scale_docker_cluster(target_scale)

                if success:
                    self.set_replica_count(target_scale)
                    if self.log_callback:
                        self.log_callback(f"[CLUSTER] Successfully scaled API cluster to {target_scale} replicas.")
                else:
                    if self.log_callback:
                        self.log_callback(f"[CLUSTER] Scaling to {target_scale} replicas failed.")
                    self.after(0, lambda: self.scale_status_lbl.configure(text="Scaling failed"))

                self.after(0, lambda: self.apply_scale_btn.configure(state="normal", text="Apply Scale"))

            threading.Thread(target=_scale_task, daemon=True).start()

        def _toggle_autoscale(self):
            enabled = bool(self.autoscale_switch.get())
            self.autoscale_enabled = enabled
            if self.on_autoscale_toggled:
                self.on_autoscale_toggled(enabled)
            elif self.log_callback:
                self.log_callback(f"[AUTOSCALE] {'Enabled' if enabled else 'Paused'}")

        def _update_log_text(self, content: str):
            self.log_textbox.configure(state="normal")
            self.log_textbox.delete("1.0", "end")
            self.log_textbox.insert("end", content + "\n")
            self.log_textbox.see("end")
            self.log_textbox.configure(state="disabled")

        def on_log_source_change(self, choice: str):
            self.selected_log_source = choice
            if "Launcher" in choice:
                logs = self.get_all_logs() if self.get_all_logs else []
                content = "\n".join(logs[-300:]) if logs else ""
                self._update_log_text(content)
            else:
                self.fetch_container_logs(choice)

        def refresh_current_logs(self):
            self.on_log_source_change(self.selected_log_source)

        def fetch_container_logs(self, choice: str):
            target = extract_container_name(choice)
            if target and target != "Launcher & Cluster Logs":
                self._update_log_text(f"Fetching logs for container [{target}]...")

                def _run():
                    output = fetch_container_logs_text(target)
                    self.after(0, lambda: self._update_log_text(output))

                threading.Thread(target=_run, daemon=True).start()

        def copy_url_to_clipboard(self):
            url = self.get_tunnel_url() if self.get_tunnel_url else self._tunnel_url
            if func_copy_url(self, url):
                if self.log_callback:
                    self.log_callback("[GUI] Tunnel URL copied to clipboard.")

        def open_url_in_browser(self):
            url = self.get_tunnel_url() if self.get_tunnel_url else self._tunnel_url
            if func_open_url(url):
                if self.log_callback:
                    self.log_callback(f"[GUI] Opening {url} in browser...")

        def _start_periodic_updates(self):
            def _tick():
                # Update uptime label via helper calculation
                uptime_str = calculate_uptime(self.start_time)
                self.uptime_port_lbl.configure(text=format_uptime_port(uptime_str, 8000))

                # Update container and image stats via background helper
                def _update_stats():
                    c_count, i_count, c_names = query_docker_cluster_stats(self.replica_count)
                    if c_names:
                        menu_list = ["Launcher & Cluster Logs"] + c_names
                        self.after(0, lambda: self.log_selector.configure(values=menu_list))

                    self.after(0, lambda: self.cnt_label.configure(text=f"{c_count} Active"))
                    self.after(0, lambda: self.img_label.configure(text=f"{i_count} Cached"))

                threading.Thread(target=_update_stats, daemon=True).start()
                self.after(3000, _tick)

            self.after(1000, _tick)

        def on_close(self):
            if self.on_shutdown:
                self.on_shutdown()
            else:
                self.destroy()
                sys.exit(0)
else:
    class ClusterManagerGUI:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("GUI is unavailable (Tkinter/CustomTkinter is not installed or supported).")


if __name__ == "__main__":
    if not HAS_GUI:
        print("[ERROR] GUI is unavailable. Please install customtkinter and python3-tk.")
        sys.exit(1)

    try:
        app = ClusterManagerGUI(
            mode_title="Standalone Preview",
            initial_replicas=1,
            autoscale_enabled=False,
            log_callback=print,
        )
        app.mainloop()
    except KeyboardInterrupt:
        print("\n[DASHBOARD] Exiting...")
    except Exception as e:
        print(f"[DASHBOARD] Error: {e}")
    finally:
        sys.exit(0)
