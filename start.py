import subprocess
import threading
import sys
import re
import time
import urllib.request
import urllib.error
import json
import signal
import socket
import os
import argparse

# Try importing CustomTkinter and Tkinter
HAS_GUI = False
try:
    import tkinter as tk
    import customtkinter as ctk
    HAS_GUI = True
except Exception:
    HAS_GUI = False

FIREBASE_URL   = "https://hanyamusic-ac4ce-default-rtdb.asia-southeast1.firebasedatabase.app/firebase.json"
LOCAL_PORT     = 8000
APP_MODULE     = "app:app"
VENV_PYTHON    = sys.executable   # honours whichever venv/python ran this script
MAX_CF_RETRIES = 10               # retry cloudflared this many times before giving up
CF_RETRY_DELAY = 5                # seconds to wait between retries

_procs        = []
_tunnel_found = threading.Event()
_current_tunnel_url = "Connecting..."
_firebase_status_str = "Pending..."
gui_app       = None
_start_time   = time.time()
_all_logs_buffer = []
_current_replica_count = 1
_scale_lock = threading.Lock()
_autoscale_stop = threading.Event()
_autoscale_enabled = False
_autoscale_min = 1
_autoscale_max = 5

def log_message(msg: str) -> None:
    """Print to stdout and update CustomTkinter log box if GUI is active."""
    print(msg, flush=True)
    _all_logs_buffer.append(msg)
    if gui_app and hasattr(gui_app, "append_log"):
        gui_app.after(0, lambda: gui_app.append_log(msg))

def push_to_firebase(tunnel_url: str) -> None:
    payload = json.dumps({"tunnel_url": tunnel_url}).encode("utf-8")
    req = urllib.request.Request(
        FIREBASE_URL,
        data=payload,
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode()
                log_message(f"\n[FIREBASE] ✓ Pushed → {FIREBASE_URL}")
                log_message(f"[FIREBASE]   Response: {body}\n")
                if gui_app:
                    gui_app.after(0, lambda: gui_app.set_firebase_status("Synced ✓", "#2ECC71"))
                return
        except urllib.error.URLError as e:
            log_message(f"[FIREBASE] ✗ Attempt {attempt}/3 failed: {e}")
            time.sleep(2)
    log_message("[FIREBASE] ✗ All attempts failed — URL NOT pushed to Firebase.")
    if gui_app:
        gui_app.after(0, lambda: gui_app.set_firebase_status("Failed ✗", "#E74C3C"))

# Stream reader
URL_RE = re.compile(r'https://[a-z0-9\-]+\.trycloudflare\.com')
def _read_stream(stream, label: str) -> None:
    """Mirror cloudflared output to terminal; grab tunnel URL when it appears."""
    global _current_tunnel_url
    for raw in stream:
        line = raw.decode(errors="replace").rstrip()
        log_message(f"[cloudflared/{label}] {line}")

        if not _tunnel_found.is_set():
            m = URL_RE.search(line)
            if m:
                tunnel_url = m.group(0)
                _current_tunnel_url = tunnel_url
                _tunnel_found.set()
                log_message(f"\n{'='*60}")
                log_message(f"  🌐 Tunnel URL: {tunnel_url}")
                log_message(f"{'='*60}\n")
                if gui_app:
                    gui_app.after(0, lambda u=tunnel_url: gui_app.set_tunnel_url(u))
                threading.Thread(
                    target=push_to_firebase, args=(tunnel_url,), daemon=True
                ).start()

def start_uvicorn() -> subprocess.Popen:
    cmd = [
        VENV_PYTHON, "-m", "uvicorn",
        APP_MODULE,
        "--host", "0.0.0.0",
        "--port", str(LOCAL_PORT),
        "--log-level", "info",
    ]
    log_message(f"[UVICORN] Starting: {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, stdout=sys.stdout, stderr=sys.stderr)
    _procs.append(proc)
    return proc

def _wait_for_uvicorn(timeout: int = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False

def cloudflared_loop() -> None:
    log_message("[LAUNCHER] Waiting for uvicorn to accept connections...")
    if not _wait_for_uvicorn(timeout=30):
        log_message("[LAUNCHER] uvicorn didn't respond in 30 s — starting cloudflared anyway")

    for attempt in range(1, MAX_CF_RETRIES + 1):
        if _tunnel_found.is_set():
            return

        log_message(f"\n[cloudflared] ── Attempt {attempt}/{MAX_CF_RETRIES} ──────────────────────────")
        cmd = ["cloudflared", "tunnel", "--url", f"http://localhost:{LOCAL_PORT}"]

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _procs.append(proc)

            # Read both stdout and stderr concurrently
            threading.Thread(target=_read_stream, args=(proc.stdout, "out"), daemon=True).start()
            threading.Thread(target=_read_stream, args=(proc.stderr, "err"), daemon=True).start()

            # Poll until URL found or process exits
            while proc.poll() is None:
                if _tunnel_found.is_set():
                    break
                time.sleep(0.5)

            if _tunnel_found.is_set():
                proc.wait()   # keep alive until killed
                return

            exit_code = proc.returncode
            log_message(f"[cloudflared] :: Exited (code {exit_code}) without a tunnel URL")
            if proc in _procs:
                _procs.remove(proc)

        except FileNotFoundError:
            log_message("[cloudflared] :: 'cloudflared' binary not found in PATH.")
            log_message("   Install: https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/")
            return

        if attempt < MAX_CF_RETRIES:
            log_message(f"[cloudflared] Retrying in {CF_RETRY_DELAY} s...")
            time.sleep(CF_RETRY_DELAY)

    log_message("[cloudflared] :: Exhausted all retries — tunnel not established.")

def shutdown(signum=None, frame=None):
    log_message("\n[LAUNCHER] Shutting down cluster and processes...")
    _autoscale_stop.set()
    for p in _procs:
        try:
            p.terminate()
        except Exception:
            pass
    try:
        subprocess.run(["docker", "compose", "-f", "Credentials/docker-compose.yml", "stop"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    if gui_app:
        try:
            gui_app.destroy()
        except Exception:
            pass
    sys.exit(0)

def start_docker_compose(scale_count: int = 1) -> bool:
    with _scale_lock:
        return _start_docker_compose_unlocked(scale_count)


def _start_docker_compose_unlocked(scale_count: int = 1) -> bool:
    global _current_replica_count
    _current_replica_count = scale_count
    log_message(f"[DOCKER] 🐳 Starting Docker cluster (scale api={scale_count})...")
    cmd = ["docker", "compose", "-f", "Credentials/docker-compose.yml", "up", "-d", "--scale", f"api={scale_count}"]
    try:
        res = subprocess.run(cmd, check=False)
        if res.returncode == 0:
            log_message(f"[DOCKER] ✓ Docker cluster launched successfully with {scale_count} API replicas.")
            return True
        else:
            log_message(f"[DOCKER] ✗ 'docker compose up -d --scale api={scale_count}' failed with exit code {res.returncode}.")
    except FileNotFoundError:
        pass

    try:
        cmd_legacy = ["docker-compose", "-f", "Credentials/docker-compose.yml", "up", "-d", "--scale", f"api={scale_count}"]
        res = subprocess.run(cmd_legacy, check=False)
        if res.returncode == 0:
            log_message(f"[DOCKER] ✓ Docker cluster launched successfully via docker-compose with {scale_count} API replicas.")
            return True
        else:
            log_message(f"[DOCKER] ✗ 'docker-compose up -d --scale api={scale_count}' failed with exit code {res.returncode}.")
    except FileNotFoundError:
        pass

    log_message("[DOCKER] ✗ Error: Could not start Docker containers (Docker daemon may not be running).")
    return False


def _api_cpu_samples() -> list:
    """CPU% from docker stats for credentials-api-* containers."""
    try:
        res = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}"],
            capture_output=True, text=True, check=False, timeout=15,
        )
    except Exception:
        return []
    samples = []
    for line in res.stdout.splitlines():
        if "credentials-api" not in line:
            continue
        try:
            perc = line.rsplit("\t", 1)[-1].strip().rstrip("%")
            samples.append(float(perc))
        except ValueError:
            continue
    return samples


def _active_merge_count() -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{LOCAL_PORT}/stats", timeout=3) as resp:
            data = json.loads(resp.read().decode())
        merges = data.get("active_merges") or []
        return len(merges)
    except Exception:
        return 0


def _sync_gui_replica_count(n: int) -> None:
    if not gui_app:
        return
    label = f"{n} Replicas" if n > 1 else "1 Instance"

    def _apply():
        try:
            gui_app.scale_status_lbl.configure(text=f"Active Replicas: {n}")
            gui_app.cnt_sub_lbl.configure(
                text=f"• {n} API Replicas\n• 1 Nginx Proxy\n• 1 Redis Cache"
            )
            gui_app.scale_menu.set(label)
        except Exception:
            pass

    gui_app.after(0, _apply)


def autoscale_loop(interval: int = 20, cooldown: int = 90) -> None:
    """Scale API replicas from CPU + in-flight video merges. One step at a time."""
    up_streak = 0
    down_streak = 0
    last_scale_at = 0.0
    log_message(
        f"[AUTOSCALE] Watching — min={_autoscale_min} max={_autoscale_max} "
        f"({'on' if _autoscale_enabled else 'paused'}) "
        f"(busy: CPU≥60% or merges≥replicas; idle: CPU≤15% and no merges)"
    )
    while not _autoscale_stop.wait(interval):
        if not _autoscale_enabled:
            up_streak = down_streak = 0
            continue
        samples = _api_cpu_samples()
        avg_cpu = sum(samples) / len(samples) if samples else 0.0
        merges = _active_merge_count()
        n = max(1, _current_replica_count)
        busy = avg_cpu >= 60.0 or merges >= n
        idle = avg_cpu <= 15.0 and merges == 0

        if busy and n < _autoscale_max:
            up_streak += 1
            down_streak = 0
        elif idle and n > _autoscale_min:
            down_streak += 1
            up_streak = 0
        else:
            up_streak = down_streak = 0

        now = time.time()
        if now - last_scale_at < cooldown:
            continue
        target = None
        if up_streak >= 2:
            target = min(_autoscale_max, n + 1)
        elif down_streak >= 4:
            target = max(_autoscale_min, n - 1)
        if target is None or target == n:
            continue
        log_message(
            f"[AUTOSCALE] cpu={avg_cpu:.0f}% merges={merges} replicas={n} → {target}"
        )
        if start_docker_compose(target):
            last_scale_at = now
            up_streak = down_streak = 0
            _sync_gui_replica_count(target)

# ─── CustomTkinter GUI Dashboard Class ────────────────────────────────────────

if HAS_GUI:
    class ClusterManagerGUI(ctk.CTk):
        def __init__(self, mode_title="Multi-Instance Cluster"):
            super().__init__()
            self.title("HanyaMusic API Cluster Manager")
            
            # Center the window on screen
            width, height = 1080, 780
            self.geometry(f"{width}x{height}")
            self.minsize(920, 640)
            self.center_window(width, height)

            ctk.set_appearance_mode("Dark")
            ctk.set_default_color_theme("blue")

            self.protocol("WM_DELETE_WINDOW", self.on_close)
            self.mode_title = mode_title
            self.selected_log_source = "🌐 Launcher & Cluster Logs"

            self._create_widgets()
            self._start_periodic_updates()

        def center_window(self, width: int, height: int):
            self.update_idletasks()
            screen_width = self.winfo_screenwidth()
            screen_height = self.winfo_screenheight()
            x = max(0, (screen_width - width) // 2)
            y = max(0, (screen_height - height) // 2)
            self.geometry(f"{width}x{height}+{x}+{y}")

        def _create_widgets(self):
            # ── Top Banner / Header ──
            self.header_frame = ctk.CTkFrame(self, corner_radius=12, fg_color="#1E1E2E")
            self.header_frame.pack(fill="x", padx=16, pady=(16, 8))

            title_label = ctk.CTkLabel(
                self.header_frame,
                text="HanyaMusic API Cluster Manager",
                font=ctk.CTkFont(size=22, weight="bold"),
                text_color="#F5E0DC"
            )
            title_label.pack(side="left", padx=20, pady=14)

            self.mode_badge = ctk.CTkButton(
                self.header_frame,
                text=f"🟢 {self.mode_title.upper()}",
                fg_color="#2ECC71",
                text_color="#11111B",
                font=ctk.CTkFont(size=12, weight="bold"),
                hover=False,
                corner_radius=20,
                width=170,
                height=32
            )
            self.mode_badge.pack(side="right", padx=20, pady=14)

            # ── Scaling Control Bar ──
            scale_bar = ctk.CTkFrame(self, corner_radius=10, fg_color="#181825")
            scale_bar.pack(fill="x", padx=16, pady=(0, 8))

            ctk.CTkLabel(
                scale_bar,
                text="⚡ Scale API Docker Replicas:",
                font=ctk.CTkFont(size=13, weight="bold"),
                text_color="#89B4FA"
            ).pack(side="left", padx=16, pady=10)

            self.scale_menu = ctk.CTkOptionMenu(
                scale_bar,
                values=["1 Instance", "2 Replicas", "3 Replicas", "4 Replicas", "5 Replicas", "6 Replicas", "8 Replicas", "10 Replicas"],
                fg_color="#313244",
                button_color="#45475A",
                text_color="#CDD6F4",
                font=ctk.CTkFont(size=12, weight="bold"),
                width=140
            )
            self.scale_menu.set(f"{_current_replica_count} Replicas" if _current_replica_count > 1 else "1 Instance")
            self.scale_menu.pack(side="left", padx=8, pady=10)

            self.apply_scale_btn = ctk.CTkButton(
                scale_bar,
                text="🚀 Scale & Update Cluster",
                fg_color="#A6E3A1",
                text_color="#11111B",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.apply_cluster_scaling,
                width=180
            )
            self.apply_scale_btn.pack(side="left", padx=8, pady=10)

            self.autoscale_switch = ctk.CTkSwitch(
                scale_bar,
                text=f"Autoscale {_autoscale_min}–{_autoscale_max}",
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color="#CDD6F4",
                progress_color="#A6E3A1",
                command=self._toggle_autoscale,
            )
            if _autoscale_enabled:
                self.autoscale_switch.select()
            else:
                self.autoscale_switch.deselect()
            self.autoscale_switch.pack(side="left", padx=12, pady=10)

            self.scale_status_lbl = ctk.CTkLabel(
                scale_bar,
                text=f"Active Replicas: {_current_replica_count}",
                font=ctk.CTkFont(size=11),
                text_color="#A6ADC8"
            )
            self.scale_status_lbl.pack(side="right", padx=16, pady=10)

            # ── Middle KPI Cards Frame (4 Cards Grid) ──
            self.kpi_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.kpi_frame.pack(fill="x", padx=16, pady=4)
            self.kpi_frame.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="kpi")

            # --- Card 1: Cloudflare Tunnel ---
            card1 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color="#181825")
            card1.grid(row=0, column=0, padx=5, pady=4, sticky="nsew")

            ctk.CTkLabel(card1, text="🌐 Cloudflare Tunnel", font=ctk.CTkFont(size=13, weight="bold"), text_color="#89B4FA").pack(anchor="w", padx=12, pady=(10, 2))
            self.url_label = ctk.CTkLabel(card1, text="Connecting...", font=ctk.CTkFont(size=11, weight="bold"), text_color="#F9E2AF", wraplength=210)
            self.url_label.pack(anchor="w", padx=12, pady=2)
            self.fb_label = ctk.CTkLabel(card1, text="🔥 Firebase: Pending...", font=ctk.CTkFont(size=10), text_color="#A6ADC8")
            self.fb_label.pack(anchor="w", padx=12, pady=(2, 8))

            # --- Card 2: Active Containers Stats ---
            card2 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color="#181825")
            card2.grid(row=0, column=1, padx=5, pady=4, sticky="nsew")

            ctk.CTkLabel(card2, text="🐳 Containers Created", font=ctk.CTkFont(size=13, weight="bold"), text_color="#89B4FA").pack(anchor="w", padx=12, pady=(10, 2))
            self.cnt_label = ctk.CTkLabel(card2, text=f"Containers: {2 + _current_replica_count} Active 🟢", font=ctk.CTkFont(size=11, weight="bold"), text_color="#A6E3A1")
            self.cnt_label.pack(anchor="w", padx=12, pady=2)
            self.cnt_sub_lbl = ctk.CTkLabel(card2, text=f"• {_current_replica_count} API Replicas\n• 1 Nginx Proxy\n• 1 Redis Cache", font=ctk.CTkFont(size=10), text_color="#A6ADC8", justify="left")
            self.cnt_sub_lbl.pack(anchor="w", padx=12, pady=(0, 8))

            # --- Card 3: Docker Images Stats ---
            card3 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color="#181825")
            card3.grid(row=0, column=2, padx=5, pady=4, sticky="nsew")

            ctk.CTkLabel(card3, text="📦 Docker Images", font=ctk.CTkFont(size=13, weight="bold"), text_color="#89B4FA").pack(anchor="w", padx=12, pady=(10, 2))
            self.img_label = ctk.CTkLabel(card3, text="Images: 3 Created 📦", font=ctk.CTkFont(size=11, weight="bold"), text_color="#FAB387")
            self.img_label.pack(anchor="w", padx=12, pady=2)
            ctk.CTkLabel(card3, text="• credentials-api\n• nginx:alpine\n• redis:alpine", font=ctk.CTkFont(size=10), text_color="#A6ADC8", justify="left").pack(anchor="w", padx=12, pady=(0, 8))

            # --- Card 4: Health & Uptime ---
            card4 = ctk.CTkFrame(self.kpi_frame, corner_radius=10, fg_color="#181825")
            card4.grid(row=0, column=3, padx=5, pady=4, sticky="nsew")

            ctk.CTkLabel(card4, text="📊 Cluster Health", font=ctk.CTkFont(size=13, weight="bold"), text_color="#89B4FA").pack(anchor="w", padx=12, pady=(10, 2))
            self.health_lbl = ctk.CTkLabel(card4, text="• Status: 100% Healthy 🟢", font=ctk.CTkFont(size=10), text_color="#A6E3A1")
            self.health_lbl.pack(anchor="w", padx=12, pady=1)
            self.uptime_lbl = ctk.CTkLabel(card4, text="• Uptime: 00:00:00", font=ctk.CTkFont(size=10), text_color="#CDD6F4")
            self.uptime_lbl.pack(anchor="w", padx=12, pady=1)
            self.port_lbl = ctk.CTkLabel(card4, text="• Nginx Port: 8000", font=ctk.CTkFont(size=10), text_color="#CDD6F4")
            self.port_lbl.pack(anchor="w", padx=12, pady=(1, 8))

            # ── Console & Container Logs Header with Selector Dropdown ──
            log_header_frame = ctk.CTkFrame(self, fg_color="transparent")
            log_header_frame.pack(fill="x", padx=16, pady=(8, 4))

            ctk.CTkLabel(log_header_frame, text="📜 Live Logs Viewer", font=ctk.CTkFont(size=13, weight="bold"), text_color="#BAC2DE").pack(side="left", padx=4)

            self.log_selector = ctk.CTkOptionMenu(
                log_header_frame,
                values=["🌐 Launcher & Cluster Logs"],
                command=self.on_log_source_change,
                fg_color="#313244",
                button_color="#45475A",
                text_color="#CDD6F4",
                font=ctk.CTkFont(size=11, weight="bold"),
                width=260
            )
            self.log_selector.pack(side="right", padx=4)

            self.fetch_logs_btn = ctk.CTkButton(
                log_header_frame,
                text="🔄 Fetch Container Logs",
                fg_color="#45475A",
                text_color="#CDD6F4",
                font=ctk.CTkFont(size=11),
                command=self.refresh_current_logs,
                width=160
            )
            self.fetch_logs_btn.pack(side="right", padx=6)

            # ── Log Text Box ──
            self.log_textbox = ctk.CTkTextbox(
                self,
                corner_radius=10,
                fg_color="#11111B",
                text_color="#CDD6F4",
                font=ctk.CTkFont(family="Monospace", size=12),
                wrap="none"
            )
            self.log_textbox.pack(fill="both", expand=True, padx=16, pady=(0, 10))

            # ── Action Buttons Footer Bar ──
            footer_frame = ctk.CTkFrame(self, fg_color="transparent")
            footer_frame.pack(fill="x", padx=16, pady=(0, 14))

            self.copy_btn = ctk.CTkButton(
                footer_frame,
                text="📋 Copy Tunnel URL",
                fg_color="#89B4FA",
                text_color="#11111B",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.copy_url_to_clipboard,
                width=160
            )
            self.copy_btn.pack(side="left", padx=6)

            self.open_btn = ctk.CTkButton(
                footer_frame,
                text="🌐 Open in Browser",
                fg_color="#313244",
                text_color="#CDD6F4",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.open_url_in_browser,
                width=150
            )
            self.open_btn.pack(side="left", padx=6)

            self.shutdown_btn = ctk.CTkButton(
                footer_frame,
                text="🛑 Shutdown & Exit",
                fg_color="#F38BA8",
                text_color="#11111B",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=self.on_close,
                width=150
            )
            self.shutdown_btn.pack(side="right", padx=6)

        def apply_cluster_scaling(self):
            val_str = self.scale_menu.get()
            match = re.search(r'\d+', val_str)
            target_scale = int(match.group(0)) if match else 1

            self.apply_scale_btn.configure(state="disabled", text="⏳ Scaling...")
            self.scale_status_lbl.configure(text=f"Scaling to {target_scale} replicas...")

            def _scale_task():
                success = start_docker_compose(target_scale)
                if success:
                    log_message(f"[GUI] ⚡ Successfully scaled API cluster to {target_scale} replicas!")
                    self.after(0, lambda: self.scale_status_lbl.configure(text=f"Active Replicas: {target_scale}"))
                    self.after(0, lambda: self.cnt_sub_lbl.configure(text=f"• {target_scale} API Replicas\n• 1 Nginx Proxy\n• 1 Redis Cache"))
                else:
                    log_message(f"[GUI] ✗ Scaling to {target_scale} replicas failed.")
                    self.after(0, lambda: self.scale_status_lbl.configure(text="Scaling failed ✗"))
                self.after(0, lambda: self.apply_scale_btn.configure(state="normal", text="🚀 Scale & Update Cluster"))

            threading.Thread(target=_scale_task, daemon=True).start()

        def _toggle_autoscale(self):
            global _autoscale_enabled
            _autoscale_enabled = bool(self.autoscale_switch.get())
            log_message(f"[AUTOSCALE] {'On' if _autoscale_enabled else 'Paused'}")

        def set_mode(self, mode_str: str, color_hex: str = "#2ECC71"):
            self.mode_badge.configure(text=f"🟢 {mode_str.upper()}", fg_color=color_hex)

        def set_tunnel_url(self, url: str):
            self.url_label.configure(text=url)

        def set_firebase_status(self, text_str: str, color_hex: str = "#2ECC71"):
            self.fb_label.configure(text=f"🔥 Firebase: {text_str}", text_color=color_hex)

        def append_log(self, text_line: str):
            if "Launcher" in self.selected_log_source:
                self.log_textbox.configure(state="normal")
                self.log_textbox.insert("end", text_line + "\n")
                self.log_textbox.see("end")
                self.log_textbox.configure(state="disabled")

        def _update_log_text(self, content: str):
            self.log_textbox.configure(state="normal")
            self.log_textbox.delete("1.0", "end")
            self.log_textbox.insert("end", content + "\n")
            self.log_textbox.see("end")
            self.log_textbox.configure(state="disabled")

        def on_log_source_change(self, choice: str):
            self.selected_log_source = choice
            if "Launcher" in choice:
                content = "\n".join(_all_logs_buffer[-300:])
                self._update_log_text(content)
            else:
                self.fetch_container_logs(choice)

        def refresh_current_logs(self):
            self.on_log_source_change(self.selected_log_source)

        def fetch_container_logs(self, choice: str):
            # Extract raw container name from menu choice
            target = choice.strip()
            if "(" in target and ")" in target:
                target = target.split("(")[-1].replace(")", "").strip()

            if target and target != "🌐 Launcher & Cluster Logs":
                self._update_log_text(f"⏳ Fetching logs for container [{target}]...")
                def _run():
                    try:
                        res = subprocess.run(
                            ["docker", "logs", "--tail", "150", target],
                            capture_output=True, text=True, check=False
                        )
                        output = res.stdout or res.stderr or "No log entries found for this container."
                        header = f"============================================================\n"
                        header += f"  📜 DOCKER CONTAINER LOGS: {target}\n"
                        header += f"============================================================\n\n"
                        self.after(0, lambda: self._update_log_text(header + output))
                    except Exception as e:
                        self.after(0, lambda: self._update_log_text(f"Error fetching logs for {target}: {e}"))
                threading.Thread(target=_run, daemon=True).start()

        def copy_url_to_clipboard(self):
            url = _current_tunnel_url
            if url and "trycloudflare.com" in url:
                self.clipboard_clear()
                self.clipboard_append(url)
                log_message("[GUI] 📋 Tunnel URL copied to clipboard!")

        def open_url_in_browser(self):
            import webbrowser
            url = _current_tunnel_url
            if url and "trycloudflare.com" in url:
                webbrowser.open(url)
                log_message(f"[GUI] 🌐 Opening {url} in browser...")

        def _start_periodic_updates(self):
            def _tick():
                # Update uptime
                elapsed = int(time.time() - _start_time)
                hrs, rem = divmod(elapsed, 3600)
                mins, secs = divmod(rem, 60)
                self.uptime_lbl.configure(text=f"• Uptime: {hrs:02d}:{mins:02d}:{secs:02d}")

                # Update container and image stats + dynamically update log menu
                def _update_stats():
                    try:
                        res_c = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, check=False)
                        c_lines = [x.strip() for x in res_c.stdout.splitlines() if x.strip()]

                        res_i = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"], capture_output=True, text=True, check=False)
                        i_lines = [x.strip() for x in res_i.stdout.splitlines() if "credentials-api" in x or "nginx" in x or "redis" in x]

                        c_count = len(c_lines) if c_lines else 5
                        i_count = len(set(i_lines)) if i_lines else 3

                        # Build dynamic container menu list
                        if c_lines:
                            menu_list = ["🌐 Launcher & Cluster Logs"] + sorted(c_lines)
                            self.after(0, lambda: self.log_selector.configure(values=menu_list))

                        self.after(0, lambda: self.cnt_label.configure(text=f"Containers: {c_count} Active 🟢"))
                        self.after(0, lambda: self.img_label.configure(text=f"Images: {i_count} Created 📦"))
                    except Exception:
                        pass

                threading.Thread(target=_update_stats, daemon=True).start()
                self.after(3000, _tick)

            self.after(1000, _tick)

        def on_close(self):
            shutdown()

def main():
    global gui_app, _autoscale_enabled, _autoscale_min, _autoscale_max
    parser = argparse.ArgumentParser(description="HanyaMusic API Cluster Launcher")
    parser.add_argument("--scale", "-s", type=int, default=1, help="Number of API container replicas to launch (default: 1)")
    parser.add_argument("--autoscale", action="store_true", help="Enable CPU/merge autoscaling (default on in Docker mode)")
    parser.add_argument("--no-autoscale", action="store_true", help="Disable autoscaling")
    parser.add_argument("--min-replicas", type=int, default=1, help="Autoscaler floor (default: 1)")
    parser.add_argument("--max-replicas", type=int, default=5, help="Autoscaler ceiling (default: 5)")
    parser.add_argument("--local", "--no-docker", action="store_true", help="Run in single-instance local uvicorn mode")

    args, unknown = parser.parse_known_args()

    signal.signal(signal.SIGINT,  shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    use_local = args.local
    scale_count = max(1, args.scale)

    _autoscale_min = max(1, args.min_replicas)
    _autoscale_max = max(_autoscale_min, args.max_replicas)
    _autoscale_enabled = not args.no_autoscale

    docker_launched = False
    if not use_local:
        log_message("\n" + "="*60)
        log_message(f"🚀 Launching HanyaMusic API Multi-Instance Cluster ({scale_count} Replicas)")
        log_message("="*60)
        docker_launched = start_docker_compose(scale_count)

    mode_title = f"{scale_count}-Replica Cluster" if docker_launched else "Single-Instance Local Mode"

    # Start Cloudflared tunnel loop in background thread
    if docker_launched:
        log_message("[LAUNCHER] Waiting for Nginx Load Balancer on port 8000 to be ready...")
        threading.Thread(target=cloudflared_loop, daemon=True).start()
        threading.Thread(target=autoscale_loop, daemon=True).start()
    else:
        if not use_local:
            log_message("[LAUNCHER] ⚠️ Docker cluster could not be started.")
            log_message("[LAUNCHER] 🔄 Falling back to Single-Instance Local Uvicorn Mode...")
        else:
            log_message("[LAUNCHER] Running in Single-Instance Local Uvicorn Mode...")

        start_uvicorn()
        threading.Thread(target=cloudflared_loop, daemon=True).start()

    # If CustomTkinter / Tkinter GUI is available and DISPLAY is active, run GUI app
    if HAS_GUI and os.environ.get("DISPLAY"):
        try:
            log_message("[LAUNCHER] 🎨 Starting CustomTkinter GUI Dashboard...")
            gui_app = ClusterManagerGUI(mode_title=mode_title)
            gui_app.mainloop()
            return
        except Exception as e:
            log_message(f"[LAUNCHER] CustomTkinter GUI failed to initialize ({e}). Falling back to CLI mode.")

    # Fallback CLI block
    log_message("[LAUNCHER] Running in CLI mode (Press CTRL+C to exit)...")
    if not HAS_GUI:
        log_message("[TIP] To enable the CustomTkinter GUI Dashboard, install python3-tk: sudo apt-get install python3-tk")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        shutdown()

if __name__ == "__main__":
    main()