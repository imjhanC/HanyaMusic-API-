"""
HanyaMusic API Cluster Launcher & Orchestrator.
Auto-starts Docker Desktop, provisions Cloudflare tunnel, synchronizes
with Firebase, monitors autoscaling, and launches the desktop GUI dashboard.
"""

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

# Import GUI package
try:
    from GUI import ClusterManagerGUI, is_gui_available
    HAS_GUI = is_gui_available()
except Exception:
    HAS_GUI = False
    ClusterManagerGUI = None

FIREBASE_URL   = "https://hanyamusic-ac4ce-default-rtdb.asia-southeast1.firebasedatabase.app/firebase.json"
LOCAL_PORT     = 8000
APP_MODULE     = "app:app"
VENV_PYTHON    = sys.executable   # honours whichever venv/python ran this script
MAX_CF_RETRIES = 10               # retry cloudflared this many times before giving up
CF_RETRY_DELAY = 5                # seconds to wait between retries

_procs                  = []
_tunnel_found           = threading.Event()
_current_tunnel_url     = "Connecting..."
_firebase_status_str    = "Pending..."
gui_app                 = None
_start_time             = time.time()
_all_logs_buffer        = []
_current_replica_count  = 1
_scale_lock             = threading.Lock()
_autoscale_stop         = threading.Event()
_autoscale_enabled      = False
_autoscale_min          = 1
_autoscale_max          = 5


def log_message(msg: str) -> None:
    """Print to stdout and forward to GUI log stream if active."""
    print(msg, flush=True)
    _all_logs_buffer.append(msg)
    if gui_app and hasattr(gui_app, "append_log"):
        gui_app.append_log(msg)


def is_docker_running() -> bool:
    """Check if the Docker daemon is responding to CLI requests."""
    try:
        res = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def start_docker_desktop_daemon() -> None:
    """Trigger Docker Desktop launch across Linux, WSL, or native service."""
    # 1. Official Docker Desktop CLI plugin
    try:
        subprocess.Popen(
            ["docker", "desktop", "start", "-d"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    except (FileNotFoundError, Exception):
        pass

    # 2. Linux user service for Docker Desktop
    try:
        res = subprocess.run(
            ["systemctl", "--user", "start", "docker-desktop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            return
    except Exception:
        pass

    # 3. WSL2 Windows executable trigger if running inside WSL
    try:
        res = subprocess.run(
            ["cmd.exe", "/c", "start", "", "Docker Desktop.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            return
    except Exception:
        pass

    # 4. Standard Linux docker systemd service
    try:
        subprocess.run(
            ["systemctl", "start", "docker"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        pass


def ensure_docker_desktop(timeout: int = 45) -> bool:
    """Ensure Docker Desktop is running before launching cluster; wait if starting."""
    if is_docker_running():
        log_message("[DOCKER] Docker daemon is running and responsive.")
        return True

    log_message("[DOCKER] Docker daemon not detected. Launching Docker Desktop...")
    start_docker_desktop_daemon()

    log_message(f"[DOCKER] Waiting for Docker Desktop to initialize (timeout {timeout}s)...")
    deadline = time.time() + timeout
    step = 0
    while time.time() < deadline:
        if is_docker_running():
            log_message("[DOCKER] Docker Desktop is ready.")
            return True
        time.sleep(2)
        step += 1
        if step % 3 == 0:
            remaining = int(deadline - time.time())
            log_message(f"[DOCKER] Waiting for Docker to respond... ({remaining}s remaining)")

    log_message("[DOCKER] Timed out waiting for Docker Desktop to initialize.")
    return False


def push_to_firebase(tunnel_url: str) -> None:
    """Push public tunnel URL to Firebase Realtime Database."""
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
                log_message(f"\n[FIREBASE] Pushed -> {FIREBASE_URL}")
                log_message(f"[FIREBASE] Response: {body}\n")
                if gui_app:
                    gui_app.set_firebase_status("Synced", is_success=True)
                return
        except urllib.error.URLError as e:
            log_message(f"[FIREBASE] Attempt {attempt}/3 failed: {e}")
            time.sleep(2)

    log_message("[FIREBASE] All attempts failed - URL not pushed to Firebase.")
    if gui_app:
        gui_app.set_firebase_status("Failed", is_success=False)


# Stream reader regex for cloudflared
URL_RE = re.compile(r'https://[a-z0-9\-]+\.trycloudflare\.com')

def _read_stream(stream, label: str) -> None:
    """Mirror cloudflared output to log; capture public tunnel URL."""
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
                log_message("\n" + "=" * 60)
                log_message(f"  Tunnel URL: {tunnel_url}")
                log_message("=" * 60 + "\n")
                if gui_app:
                    gui_app.set_tunnel_url(tunnel_url)
                threading.Thread(
                    target=push_to_firebase, args=(tunnel_url,), daemon=True
                ).start()


def start_uvicorn() -> subprocess.Popen:
    """Start local single-instance Uvicorn server."""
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
    """Manage Cloudflare quick tunnel lifecycle with retries."""
    log_message("[LAUNCHER] Waiting for service on port 8000...")
    if not _wait_for_uvicorn(timeout=30):
        log_message("[LAUNCHER] Service did not respond in 30s - starting cloudflared anyway.")

    for attempt in range(1, MAX_CF_RETRIES + 1):
        if _tunnel_found.is_set():
            return

        log_message(f"\n[cloudflared] Attempt {attempt}/{MAX_CF_RETRIES} ──────────────────────────")
        cmd = ["cloudflared", "tunnel", "--url", f"http://localhost:{LOCAL_PORT}"]

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _procs.append(proc)

            threading.Thread(target=_read_stream, args=(proc.stdout, "out"), daemon=True).start()
            threading.Thread(target=_read_stream, args=(proc.stderr, "err"), daemon=True).start()

            while proc.poll() is None:
                if _tunnel_found.is_set():
                    break
                time.sleep(0.5)

            if _tunnel_found.is_set():
                proc.wait()
                return

            exit_code = proc.returncode
            log_message(f"[cloudflared] Exited with code {exit_code} without a tunnel URL.")
            if proc in _procs:
                _procs.remove(proc)

        except FileNotFoundError:
            log_message("[cloudflared] 'cloudflared' binary not found in PATH.")
            log_message("  Install: https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/")
            return

        if attempt < MAX_CF_RETRIES:
            log_message(f"[cloudflared] Retrying in {CF_RETRY_DELAY}s...")
            time.sleep(CF_RETRY_DELAY)

    log_message("[cloudflared] Exhausted all retries - tunnel not established.")


def shutdown(signum=None, frame=None):
    """Graceful shutdown of all subprocesses and Docker cluster."""
    log_message("\n[LAUNCHER] Shutting down cluster and processes...")
    _autoscale_stop.set()
    for p in _procs:
        try:
            p.terminate()
        except Exception:
            pass
    try:
        subprocess.run(
            ["docker", "compose", "-f", "Credentials/docker-compose.yml", "stop"],
            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except Exception:
        pass
    if gui_app:
        try:
            gui_app.destroy()
        except Exception:
            pass
    sys.exit(0)


def start_docker_compose(scale_count: int = 1) -> bool:
    """Thread-safe docker compose invocation with scale."""
    with _scale_lock:
        return _start_docker_compose_unlocked(scale_count)


def _start_docker_compose_unlocked(scale_count: int = 1) -> bool:
    global _current_replica_count
    _current_replica_count = scale_count
    log_message(f"[DOCKER] Starting Docker cluster (scale api={scale_count})...")
    cmd = ["docker", "compose", "-f", "Credentials/docker-compose.yml", "up", "-d", "--scale", f"api={scale_count}"]
    try:
        res = subprocess.run(cmd, check=False)
        if res.returncode == 0:
            log_message(f"[DOCKER] Cluster updated successfully with {scale_count} API replicas.")
            return True
        else:
            log_message(f"[DOCKER] 'docker compose up' failed with exit code {res.returncode}.")
    except FileNotFoundError:
        pass

    try:
        cmd_legacy = ["docker-compose", "-f", "Credentials/docker-compose.yml", "up", "-d", "--scale", f"api={scale_count}"]
        res = subprocess.run(cmd_legacy, check=False)
        if res.returncode == 0:
            log_message(f"[DOCKER] Cluster updated successfully via docker-compose with {scale_count} API replicas.")
            return True
        else:
            log_message(f"[DOCKER] 'docker-compose up' failed with exit code {res.returncode}.")
    except FileNotFoundError:
        pass

    log_message("[DOCKER] Error: Could not start Docker containers (Docker daemon may not be running).")
    return False


def _api_cpu_samples() -> list:
    """Sample CPU% from docker stats for credentials-api containers."""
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
    if gui_app:
        gui_app.set_replica_count(n)


def set_autoscale_enabled(enabled: bool) -> None:
    global _autoscale_enabled
    _autoscale_enabled = enabled
    log_message(f"[AUTOSCALE] {'Enabled' if _autoscale_enabled else 'Paused'}")


def autoscale_loop(interval: int = 20, cooldown: int = 90) -> None:
    """Scale API replicas based on CPU usage and active merges."""
    up_streak = 0
    down_streak = 0
    last_scale_at = 0.0
    log_message(
        f"[AUTOSCALE] Monitoring active - min={_autoscale_min} max={_autoscale_max} "
        f"({'on' if _autoscale_enabled else 'paused'})"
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
            f"[AUTOSCALE] cpu={avg_cpu:.0f}% merges={merges} replicas={n} -> {target}"
        )
        if start_docker_compose(target):
            last_scale_at = now
            up_streak = down_streak = 0
            _sync_gui_replica_count(target)


def main():
    global gui_app, _autoscale_enabled, _autoscale_min, _autoscale_max
    parser = argparse.ArgumentParser(description="HanyaMusic API Cluster Launcher")
    parser.add_argument("--scale", "-s", type=int, default=1, help="Number of API container replicas to launch (default: 1)")
    parser.add_argument("--autoscale", action="store_true", help="Enable CPU/merge autoscaling (default on in Docker mode)")
    parser.add_argument("--no-autoscale", action="store_true", help="Disable autoscaling")
    parser.add_argument("--min-replicas", type=int, default=1, help="Autoscaler floor (default: 1)")
    parser.add_argument("--max-replicas", type=int, default=5, help="Autoscaler ceiling (default: 5)")
    parser.add_argument("--local", "--no-docker", action="store_true", help="Run in single-instance local uvicorn mode")
    parser.add_argument("--headless", "--no-gui", action="store_true", help="Run without graphical interface")
    parser.add_argument("--no-start-docker", action="store_true", help="Do not attempt to auto-start Docker Desktop")
    parser.add_argument("--docker-timeout", type=int, default=45, help="Seconds to wait for Docker Desktop to initialize (default: 45)")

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
        log_message("\n" + "=" * 60)
        log_message(f"  Launching HanyaMusic API Cluster ({scale_count} Replicas)")
        log_message("=" * 60)

        # 1. Auto-start Docker Desktop if not running and wait for it to be ready
        if not args.no_start_docker:
            ensure_docker_desktop(timeout=args.docker_timeout)

        # 2. Launch Docker cluster containers
        docker_launched = start_docker_compose(scale_count)

    mode_title = f"{scale_count}-Replica Cluster" if docker_launched else "Single-Instance Local Mode"

    # Start Cloudflared and Autoscaler in background
    if docker_launched:
        log_message("[LAUNCHER] Waiting for Nginx Load Balancer on port 8000...")
        threading.Thread(target=cloudflared_loop, daemon=True).start()
        threading.Thread(target=autoscale_loop, daemon=True).start()
    else:
        if not use_local:
            log_message("[LAUNCHER] Docker cluster could not be started.")
            log_message("[LAUNCHER] Falling back to Single-Instance Local Uvicorn Mode...")
        else:
            log_message("[LAUNCHER] Running in Single-Instance Local Uvicorn Mode...")

        start_uvicorn()
        threading.Thread(target=cloudflared_loop, daemon=True).start()

    # Launch GUI Dashboard AFTER Docker cluster and backend initialization
    use_gui = HAS_GUI and bool(os.environ.get("DISPLAY")) and not args.headless
    if use_gui:
        try:
            log_message("[LAUNCHER] Starting Cluster Manager GUI...")
            gui_app = ClusterManagerGUI(
                mode_title=mode_title,
                initial_replicas=scale_count,
                autoscale_enabled=_autoscale_enabled,
                autoscale_min=_autoscale_min,
                autoscale_max=_autoscale_max,
                start_time=_start_time,
                on_scale_requested=start_docker_compose,
                on_autoscale_toggled=set_autoscale_enabled,
                on_shutdown=shutdown,
                get_tunnel_url=lambda: _current_tunnel_url,
                get_all_logs=lambda: _all_logs_buffer,
                log_callback=log_message,
            )
            gui_app.mainloop()
            return
        except Exception as e:
            log_message(f"[LAUNCHER] GUI failed to initialize ({e}). Falling back to CLI mode.")

    # CLI Mode Fallback
    log_message("[LAUNCHER] Running in CLI mode (Press CTRL+C to exit)...")
    if not HAS_GUI and not args.headless:
        log_message("[TIP] To enable the GUI Dashboard, install python3-tk: sudo apt-get install python3-tk")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
