import re
import time
import subprocess
import webbrowser
from typing import Tuple, List, Optional


def calculate_uptime(start_time: float) -> str:
    """Format elapsed seconds since start_time into HH:MM:SS."""
    elapsed = max(0, int(time.time() - start_time))
    hrs, rem = divmod(elapsed, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def parse_replica_target(val_str: str, default: int = 1) -> int:
    """Extract replica count integer from string like '3 Replicas'."""
    match = re.search(r'\d+', val_str)
    return int(match.group(0)) if match else default


def format_replica_label(n: int) -> str:
    """Format replica count for dropdown options and status labels."""
    return f"{n} Replicas" if n > 1 else "1 Instance"


def format_containers_breakdown(n: int) -> str:
    """Format container breakdown summary string."""
    return f"• {n} API  • 1 Nginx  • 1 Redis"


def format_uptime_port(uptime_str: str, port: int = 8000) -> str:
    """Format uptime and port string."""
    return f"Uptime: {uptime_str}  |  Port: {port}"


def extract_container_name(choice: str) -> str:
    """Extract clean container name from selector string."""
    target = choice.strip()
    if "(" in target and ")" in target:
        inside = target.split("(", 1)[1].split(")", 1)[0].strip()
        before = target.split("(", 1)[0].strip()
        if any(char in before for char in ("-", "_")):
            return before
        elif any(char in inside for char in ("-", "_")):
            return inside
        return inside or before
    return target


def query_docker_cluster_stats(replica_count: int) -> Tuple[int, int, List[str]]:
    """
    Query Docker daemon for active container count, image count, and container names.
    Returns: (container_count, image_count, container_names)
    """
    c_lines = []
    i_lines = []
    try:
        res_c = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, check=False, timeout=5
        )
        c_lines = [x.strip() for x in res_c.stdout.splitlines() if x.strip()]
    except Exception:
        c_lines = []

    try:
        res_i = subprocess.run(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True, text=True, check=False, timeout=5
        )
        i_lines = [
            x.strip() for x in res_i.stdout.splitlines()
            if any(k in x for k in ("credentials-api", "nginx", "redis"))
        ]
    except Exception:
        i_lines = []

    c_count = len(c_lines) if c_lines else (2 + replica_count)
    i_count = len(set(i_lines)) if i_lines else 3
    return c_count, i_count, sorted(c_lines)


def fetch_container_logs_text(container_name: str, tail: int = 150) -> str:
    """Fetch recent logs for a specific container and format output."""
    try:
        res = subprocess.run(
            ["docker", "logs", "--tail", str(tail), container_name],
            capture_output=True, text=True, check=False, timeout=10
        )
        output = res.stdout or res.stderr or "No log entries found for this container."
        divider = "─" * 60
        return f"{divider}\n  DOCKER CONTAINER LOGS: {container_name}\n{divider}\n\n{output}"
    except Exception as e:
        return f"Error fetching logs for {container_name}: {e}"


def scale_docker_cluster(scale_count: int, compose_file: str = "Credentials/docker-compose.yml") -> bool:
    """Execute docker compose up command to scale API replicas."""
    cmd = ["docker", "compose", "-f", compose_file, "up", "-d", "--scale", f"api={scale_count}"]
    try:
        res = subprocess.run(cmd, check=False)
        if res.returncode == 0:
            return True
    except FileNotFoundError:
        pass

    try:
        cmd_legacy = ["docker-compose", "-f", compose_file, "up", "-d", "--scale", f"api={scale_count}"]
        res = subprocess.run(cmd_legacy, check=False)
        return res.returncode == 0
    except Exception:
        return False


def copy_url_to_clipboard(root_widget, url: str) -> bool:
    """Copy tunnel URL to system clipboard."""
    if url and "trycloudflare.com" in url:
        try:
            root_widget.clipboard_clear()
            root_widget.clipboard_append(url)
            return True
        except Exception:
            return False
    return False


def open_url_in_browser(url: str) -> bool:
    """Open tunnel URL in default web browser."""
    if url and "trycloudflare.com" in url:
        try:
            webbrowser.open(url)
            return True
        except Exception:
            return False
    return False
