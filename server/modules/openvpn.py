import os
import time
import subprocess
import threading
import core
from core import Module, get_config, save_config, register_module, get_db
from utils import log_ln, log_f, log_error, file_exists, start_command, is_running, run_command, update_content
from core import get_module
from actions import vpn_down

ModuleName = "openvpn"

class OpenVPNConfig:
    def __init__(self):
        self.enabled = False
        self.server_name = ""
        self.server_endpoint = ""
        self.log_level = 0
        self.retry_interval = 300
    
    def to_dict(self):
        return {
            "enabled": self.enabled,
            "serverName": self.server_name,
            "serverEndpoint": self.server_endpoint,
            "logLevel": self.log_level,
            "retryInterval": self.retry_interval
        }
        
    def from_dict(self, d):
        self.enabled = d.get("enabled", self.enabled)
        self.server_name = d.get("serverName", self.server_name)
        self.server_endpoint = d.get("serverEndpoint", self.server_endpoint)
        self.log_level = d.get("logLevel", self.log_level)
        self.retry_interval = d.get("retryInterval", self.retry_interval)

openvpn_config = OpenVPNConfig()
openvpn_cmd = None
_state_lock = threading.RLock()
_supervisor_thread = None
_restart_requested = False
_wake_event = threading.Event()
config_file = ""
auth_file = ""
pid_file = ""
log_file = ""
status_file = ""
status_update_interval = 60

class Server:
    def __init__(self, name, template, has_params, username, password, endpoints):
        self.name = name
        self.template = template
        self.has_params = has_params
        self.username = username
        self.password = password
        self.endpoints = endpoints

def init_db():
    pass

def get_openvpn_servers():
    cfg, err = get_config("openvpnServers")
    return cfg if cfg else []

def get_openvpn_server(name):
    servers = get_openvpn_servers()
    for s in servers:
        if s["name"] == name:
            return Server(s["name"], s["template"], s["hasParams"], s.get("username", ""), s.get("password", ""), s["endpoints"])
    return None

def save_openvpn_server(data):
    endpoints = []
    seen = set()
    for ep in data.get("endpoints", []):
        name = ep.get("name")
        if name and name not in seen:
            seen.add(name)
            endpoints.append(ep)
            
    new_server = {
        "name": data.get("name"),
        "template": data.get("template"),
        "hasParams": bool(data.get("hasParams")),
        "username": data.get("username", ""),
        "password": data.get("password", ""),
        "endpoints": endpoints
    }
    
    servers = get_openvpn_servers()
    updated = False
    for i, s in enumerate(servers):
        if s["name"] == new_server["name"]:
            servers[i] = new_server
            updated = True
            break
    if not updated:
        servers.append(new_server)
        
    save_config("openvpnServers", servers)
    return None

def delete_server(name):
    servers = get_openvpn_servers()
    servers = [s for s in servers if s["name"] != name]
    save_config("openvpnServers", servers)
    return None

def save_ovpn_config():
    server = get_openvpn_server(openvpn_config.server_name)
    if not server:
        return False, Exception("server not found")
    ovpn = server.template
    endpoint = next((ep for ep in server.endpoints if ep.get("name") == openvpn_config.server_endpoint), None)
    if not endpoint:
        return False, Exception("endpoint not found")
    for k, v in endpoint.items():
        ovpn = ovpn.replace("{{" + k + "}}", str(v))
    auth = f"{server.username}\n{server.password}\n"
    config_updated, err = update_content(ovpn, config_file)
    if err:
        return False, err
    auth_updated, err = update_content(auth, auth_file)
    return bool(config_updated or auth_updated), err

def _terminate_process(proc, timeout=10.0):
    if not proc or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

def _wait_for_no_openvpn(timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out, _ = run_command(False, "/usr/bin/pgrep", "-x", "openvpn")
        if not out.strip():
            return True
        time.sleep(0.25)
    run_command(False, "/usr/bin/pkill", "-9", "-x", "openvpn")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out, _ = run_command(False, "/usr/bin/pgrep", "-x", "openvpn")
        if not out.strip():
            return True
        time.sleep(0.25)
    return False

def kill_openvpn():
    with _state_lock:
        proc = openvpn_cmd
        thread = _supervisor_thread
        _wake_event.set()
    if proc is not None:
        _terminate_process(proc)
    run_command(False, "/usr/bin/pkill", "-15", "-x", "openvpn")
    if not _wait_for_no_openvpn():
        log_ln("OpenVPN processes remain after termination")
        return
    if not thread or not thread.is_alive():
        vpn_down()
    if thread and thread is not threading.current_thread():
        thread.join(timeout=12)

def _ensure_supervisor_locked():
    global _supervisor_thread
    if openvpn_config.enabled and (_supervisor_thread is None or not _supervisor_thread.is_alive()):
        _supervisor_thread = threading.Thread(target=_supervisor_loop, daemon=True)
        _supervisor_thread.start()

def _supervisor_loop():
    global openvpn_cmd, _restart_requested, _supervisor_thread
    import sys
    exec_path, script_path = sys.executable, os.path.abspath(sys.argv[0])
    while True:
        with _state_lock:
            if not openvpn_config.enabled:
                break
            _wake_event.clear()
            _restart_requested = False
            retry = openvpn_config.retry_interval
            log_level = openvpn_config.log_level
            changed, err = save_ovpn_config()
        if err or not file_exists(config_file) or not file_exists(auth_file):
            log_ln(str(err or "VPN config/auth file(s) not found"))
            _wake_event.wait(max(retry, 60))
            continue
        run_command(False, "/usr/bin/pkill", "-15", "-x", "openvpn")
        if not _wait_for_no_openvpn():
            log_ln("OpenVPN processes remain after termination; delaying launch")
            _wake_event.wait(max(retry, 60))
            continue
        args = ["openvpn", "--client", "--cd", core.VarDir, "--config", config_file,
            "--auth-user-pass", auth_file, "--auth-nocache", "--verb", str(log_level),
            "--log", log_file, "--status", status_file, str(status_update_interval),
            "--connect-retry-max", "3", "--script-security", "2",
            "--up", f"{exec_path} {script_path} tun up", "--up-delay",
            "--down", f"{exec_path} {script_path} tun down", "--up-restart",
            "--pull-filter", "ignore", "route-ipv6", "--pull-filter", "ignore", "ifconfig-ipv6",
            "--pull-filter", "ignore", "block-outside-dns", "--pull-filter", "ignore", "redirect-gateway",
            "--remote-cert-tls", "server", "--data-ciphers", "AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305:AES-256-CBC:AES-128-CBC",
            "--writepid", pid_file]
        if retry > 0:
            args[args.index("--connect-retry-max"):args.index("--connect-retry-max")] = ["--ping-restart", str(retry)]
        with _state_lock:
            if not openvpn_config.enabled:
                break
            if _restart_requested:
                continue
            log_ln("Starting OpenVPN")
            proc, err = start_command(False, *args)
            openvpn_cmd = proc
        if err:
            log_ln(str(err))
        else:
            if proc and proc.pid:
                log_ln(f"OpenVPN started with pid {proc.pid}")
            status = proc.wait() if proc else -1
            log_f(f"OpenVPN exited with status: {status}\n")
        with _state_lock:
            if openvpn_cmd is proc:
                openvpn_cmd = None
            enabled, restart = openvpn_config.enabled, _restart_requested
        if proc is not None:
            vpn_down()
        if not enabled:
            break
        if not restart and not _wake_event.is_set():
            _wake_event.wait(max(openvpn_config.retry_interval, 60))
    with _state_lock:
        if _supervisor_thread is threading.current_thread():
            _supervisor_thread = None

def get_active_device():
    from actions.vpn_up import retrieve_openvpn_spec, _is_valid_interface_name
    spec, _ = retrieve_openvpn_spec()
    if spec is None:
        return "tun0"
    dev = spec.dev
    return dev if _is_valid_interface_name(dev) else ""

class OpenVPNModule(Module):
    def register_routes(self, app):
        from flask import request, jsonify
        
        @app.route("/api/openvpn/servers", methods=["GET"])
        def list_servers():
            return jsonify(get_openvpn_servers())
            
        @app.route("/api/openvpn/servers/<name>", methods=["GET"])
        def get_server(name):
            srv = get_openvpn_server(name)
            if not srv:
                return "Server not found", 404
            return jsonify(srv.__dict__)
            
        @app.route("/api/openvpn/servers/save", methods=["POST"])
        def save_server():
            err = save_openvpn_server(request.json)
            if err:
                return "Failed to save server", 500
            return "", 200
            
        @app.route("/api/openvpn/servers/delete/<name>", methods=["DELETE"])
        def del_server(name):
            err = delete_server(name)
            if err:
                return "Failed to delete template", 500
            return "", 200

    def is_running(self):
        dev = get_active_device()
        if not dev or not file_exists(f"/sys/class/net/{dev}"):
            return False
        out, err = run_command(False, "/sbin/ip", "a", "show", "dev", dev)
        if err or "state DOWN" in out:
            return False
            
        if not file_exists(status_file):
            return False
            
        try:
            with open(status_file, "r") as f:
                content = f.read()
            updated_time_str = ""
            for line in content.split("\n"):
                if line.startswith("Updated,"):
                    updated_time_str = line[len("Updated,"):]
                    break
            from datetime import datetime
            updated_time = datetime.strptime(updated_time_str, "%Y-%m-%d %H:%M:%S")
            from datetime import timedelta
            if datetime.now() - updated_time <= timedelta(seconds=status_update_interval):
                return True
        except Exception:
            pass
        return False

    def get_device(self):
        return get_active_device() if self.is_running() else ""

    def enable(self, start_now):
        with _state_lock:
            openvpn_config.enabled = True
            save_config(ModuleName, openvpn_config.to_dict())
            if start_now:
                _wake_event.set()
                _ensure_supervisor_locked()
            
    def disable(self, stop_now):
        with _state_lock:
            openvpn_config.enabled = False
            save_config(ModuleName, openvpn_config.to_dict())
            _wake_event.set()
        if stop_now:
            kill_openvpn()
            
    def restart(self):
        global _restart_requested
        with _state_lock:
            if not openvpn_config.enabled:
                return
            _restart_requested = True
            _wake_event.set()
            proc = openvpn_cmd
            _ensure_supervisor_locked()
        if proc:
            _terminate_process(proc)

    def get_config(self, params):
        cfg = openvpn_config.to_dict()
        cfg["servers"] = get_openvpn_servers()
        return cfg

    def save_config(self, params, config):
        current = openvpn_config.to_dict()
        if current == config:
            return
        global _restart_requested
        with _state_lock:
            openvpn_config.from_dict(config)
            save_config(ModuleName, openvpn_config.to_dict())
            enabled = openvpn_config.enabled
            if enabled:
                save_ovpn_config()
                _restart_requested = True
                _wake_event.set()
                proc = openvpn_cmd
                _ensure_supervisor_locked()
            else:
                _restart_requested = False
                _wake_event.set()
                proc = None
        if not enabled:
            kill_openvpn()
        elif proc:
            _terminate_process(proc)

def shutdown():
    with _state_lock:
        openvpn_config.enabled = False
        _wake_event.set()
        thread = _supervisor_thread
    kill_openvpn()
    if thread and thread is not threading.current_thread():
        thread.join(timeout=10)

def init_module():
    global config_file, auth_file, pid_file, log_file, status_file
    init_db()
    
    config_file = os.path.join(core.VarDir, "vpn.ovpn")
    auth_file = os.path.join(core.VarDir, "vpn.auth")
    pid_file = os.path.join(core.VarDir, "openvpn.pid")
    log_file = os.path.join(core.VarDir, "openvpn.log")
    status_file = os.path.join(core.VarDir, "openvpn.status")
    
    saved_config, err = get_config(ModuleName)
    if not err and saved_config:
        openvpn_config.from_dict(saved_config)
    else:
        save_config(ModuleName, openvpn_config.to_dict())
        
    register_module(ModuleName, OpenVPNModule())
    
    if openvpn_config.enabled:
        with _state_lock:
            _ensure_supervisor_locked()
