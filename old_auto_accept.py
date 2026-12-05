import os
import base64
import ssl
import sys
import time
import re
import urllib.request
import urllib.error
import subprocess
import json


def parse_credentials_from_line(line):
    """Parse port and token from a command line string using regex."""
    # Match "--riotclient-app-port=PORT" or "--app-port=PORT" (PORT is digits only)
    port_match = re.search(r'--(?:riotclient-app-port|app-port)="?(\d+)"?', line)
    # Match "--riotclient-auth-token=TOKEN" or "--remoting-auth-token=TOKEN" (token is in quotes)
    token_match = re.search(r'--(?:riotclient-auth-token|remoting-auth-token)="([^"]+)"', line)
    
    if port_match and token_match:
        return int(port_match.group(1)), token_match.group(1)
    return None


def find_lockfile():
    """Find the League Client lockfile to extract port and auth token."""
    # Check environment variable first
    if "LCU_PORT" in os.environ and "LCU_TOKEN" in os.environ:
        print("Found credentials from environment variables.")
        return int(os.environ["LCU_PORT"]), os.environ["LCU_TOKEN"]

    # Try using PowerShell to get process details (most reliable on modern Windows)
    try:
        result = subprocess.run(
            ["powershell", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\" | Select-Object -ExpandProperty CommandLine"],
            capture_output=True, text=True
        )
        creds = parse_credentials_from_line(result.stdout)
        if creds:
            return creds
    except Exception:
        pass

    # Try WMIC (deprecated on newer Windows but still works on some)
    try:
        result = subprocess.run(
            ["wmic", "process", "where", "name='LeagueClientUx.exe'", "get", "CommandLine", "/format:list"],
            capture_output=True, text=True
        )
        creds = parse_credentials_from_line(result.stdout)
        if creds:
            return creds
    except Exception:
        pass

    # Try common lockfile paths
    possible_paths = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Riot Games", "League of Legends", "Runtime", "lockfile"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Riot Games", "League of Legends", "lockfile"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "Riot Games", "League of Legends", "lockfile"),
    ]

    # Also try to find lockfile via LeagueClient.exe directory
    for cmd in [
        ["powershell", "-Command", "Get-CimInstance Win32_Process -Filter \"Name='LeagueClient.exe'\" | Select-Object -ExpandProperty ExecutablePath"],
        ["wmic", "process", "where", "name='LeagueClient.exe'", "get", "ExecutablePath"],
    ]:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            for line in result.stdout.split("\n"):
                if "LeagueClient.exe" in line and ".exe" in line:
                    exe_path = line.strip().strip('"')
                    if os.path.isfile(exe_path):
                        exe_dir = os.path.dirname(exe_path)
                        possible_paths.append(os.path.join(exe_dir, "lockfile"))
                        possible_paths.append(os.path.join(exe_dir, "Runtime", "lockfile"))
        except Exception:
            pass

    for path in possible_paths:
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    content = f.read().strip()
                    parts = content.split(":")
                    if len(parts) >= 4:
                        return int(parts[2]), parts[3]
            except Exception:
                pass

    return None, None


def make_request(port, token, method, endpoint):
    """Make an HTTPS request to the LCU API (self-signed cert)."""
    url = f"https://127.0.0.1:{port}{endpoint}"
    auth = base64.b64encode(f"riot:{token}".encode()).decode()

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    req = urllib.request.Request(url, method=method)
    req.add_header("Authorization", f"Basic {auth}")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, context=context, timeout=10) as response:
            if response.status in (200, 204):
                body = response.read().decode()
                return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 409:
            body = e.read().decode()
            return json.loads(body) if body else {}
    except Exception:
        pass
    return None


def accept_ready_check(port, token):
    """Accept the current ready check."""
    url = f"https://127.0.0.1:{port}/lol-matchmaking/v1/ready-check/accept"
    auth = base64.b64encode(f"riot:{token}".encode()).decode()

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    req = urllib.request.Request(url, method="POST")
    req.add_header("Authorization", f"Basic {auth}")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, context=context, timeout=10) as response:
            return response.status in (200, 204)
    except Exception:
        return False


def wait_for_client(port, token):
    """Wait until the LCU API is responsive."""
    print("Checking League Client connection...", flush=True)
    max_attempts = 30
    for i in range(max_attempts):
        result = make_request(port, token, "GET", "/lol-login/v1/login-session-state")
        if result is not None:
            print("League Client is ready!", flush=True)
            return True
        if i == 0:
            print("Waiting for League Client to respond...", flush=True)
        time.sleep(1)
    print("Could not connect to League Client API.", flush=True)
    return False


def main():
    print("=" * 50)
    print("  League of Legends Auto Accept")
    print("=" * 50)
    print()

    # Find or get port and token
    port, token = find_lockfile()

    if port is None or token is None:
        print("Could not find League Client credentials.")
        print("Please make sure the League Client is running.")
        print()
        print("You can also manually enter them below:")
        try:
            port_str = input("Port: ").strip()
            token = input("Auth Token: ").strip()
            port = int(port_str)
        except (ValueError, KeyboardInterrupt):
            print("\nExiting.")
            sys.exit(1)

    print(f"Using LCU API at 127.0.0.1:{port}")
    print()

    # Check if client is responsive
    if not wait_for_client(port, token):
        print()
        print("Please make sure the League Client is running and try again.")
        sys.exit(1)
    print()

    # Main loop
    print("Listening for ready checks...", flush=True)
    print("Press Ctrl+C to stop.")
    print()

    accepted_count = 0

    try:
        while True:
            ready_check = make_request(port, token, "GET", "/lol-matchmaking/v1/ready-check")

            if ready_check and ready_check.get("state") == "Checking":
                print(f"[{time.strftime('%H:%M:%S')}] Ready check detected! Accepting...", flush=True)
                if accept_ready_check(port, token):
                    accepted_count += 1
                    print(f"[{time.strftime('%H:%M:%S')}] Accepted! (Total: {accepted_count})", flush=True)
                else:
                    print(f"[{time.strftime('%H:%M:%S')}] Failed to accept.", flush=True)

            time.sleep(0.5)

    except KeyboardInterrupt:
        print(f"\n\nStopped. Accepted {accepted_count} matches.")


if __name__ == "__main__":
    main()
