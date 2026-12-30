import os
import tempfile
import unittest
import importlib
import threading
from unittest.mock import patch

import core
from actions import vpn_up as vpn_up_function
from actions import vpn_down as vpn_down_function
vpn_up_module = importlib.import_module("actions.vpn_up")
vpn_down_module = importlib.import_module("actions.vpn_down")
import modules.openvpn as openvpn


class OpenVPNLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = (openvpn.config_file, openvpn.auth_file, openvpn.status_file,
                    core.VarDir, core.HostGateway, core.Testing, core.GlobalConfig.vpn_type)
        openvpn.config_file = os.path.join(self.tmp.name, "vpn.ovpn")
        openvpn.auth_file = os.path.join(self.tmp.name, "vpn.auth")
        openvpn.status_file = os.path.join(self.tmp.name, "status")
        core.VarDir = self.tmp.name
        core.HostGateway = "172.18.0.1"
        core.Testing = False

    def tearDown(self):
        (openvpn.config_file, openvpn.auth_file, openvpn.status_file,
         core.VarDir, core.HostGateway, core.Testing, core.GlobalConfig.vpn_type) = self.old
        self.tmp.cleanup()
        openvpn.openvpn_config.enabled = False
        openvpn.openvpn_cmd = None
        openvpn._supervisor_thread = None
        openvpn._restart_requested = False
        openvpn._wake_event.clear()
        vpn_up_module._active_net_spec = None

    def test_save_ovpn_config_writes_files_without_process_management(self):
        openvpn.openvpn_config.server_name = "sample"
        openvpn.openvpn_config.server_endpoint = "one"
        with patch.object(openvpn, "get_openvpn_server", return_value=openvpn.Server(
                "sample", "remote {{host}}", False, "user", "secret", [{"name": "one", "host": "vpn.example"}])):
            with patch.object(openvpn, "kill_openvpn") as kill:
                with patch.object(openvpn.threading, "Thread") as thread:
                    changed, err = openvpn.save_ovpn_config()
        self.assertTrue(changed)
        self.assertIsNone(err)
        with open(openvpn.config_file) as f:
            self.assertEqual(f.read(), "remote vpn.example")
        with open(openvpn.auth_file) as f:
            self.assertEqual(f.read(), "user\nsecret\n")
        kill.assert_not_called()
        thread.assert_not_called()

    def test_cli_flags_are_correct(self):
        captured = {}
        class Proc:
            pid = 1
            def wait(self):
                openvpn.openvpn_config.enabled = False
                return 0
            def poll(self): return 0
        def start(_elevated, command, *args):
            captured["args"] = args
            return Proc(), None
        openvpn.openvpn_config.enabled = True
        openvpn.openvpn_config.retry_interval = 0
        with patch.object(openvpn, "save_ovpn_config", return_value=(False, None)), \
             patch.object(openvpn, "file_exists", return_value=True), \
             patch.object(openvpn, "run_command", return_value=("", None)), \
             patch.object(openvpn, "start_command", side_effect=start), \
             patch.object(openvpn, "vpn_down"):
            openvpn._supervisor_loop()
        args = captured["args"]
        self.assertNotIn("--redirect-gateway", args)
        self.assertIn("--pull-filter", args)
        self.assertIn("redirect-gateway", args)
        self.assertNotIn("--ping-restart", args)
        self.assertNotIn("--setenv", args)

    def test_positive_retry_interval_is_passed_to_openvpn(self):
        captured = {}
        class Proc:
            pid = 1
            def wait(self):
                openvpn.openvpn_config.enabled = False
                return 0
            def poll(self): return 0
        def start(_elevated, command, *args):
            captured["args"] = args
            return Proc(), None
        openvpn.openvpn_config.enabled = True
        openvpn.openvpn_config.retry_interval = 45
        with patch.object(openvpn, "save_ovpn_config", return_value=(False, None)), \
             patch.object(openvpn, "file_exists", return_value=True), \
             patch.object(openvpn, "run_command", return_value=("", None)), \
             patch.object(openvpn, "start_command", side_effect=start), \
             patch.object(openvpn, "vpn_down"):
            openvpn._supervisor_loop()
        args = captured["args"]
        self.assertEqual(args[args.index("--ping-restart") + 1], "45")

    def test_routes_are_replaced_and_cleaned(self):
        spec = vpn_up_module.NetSpec(dev="tun1", vpn_gateway="10.8.0.1", vpn_endpoint="198.51.100.7")
        with patch.object(vpn_up_module, "run_command") as command, \
             patch.object(vpn_up_module, "publish_event"), \
             patch.object(vpn_up_module, "run_legacy_app_script"), \
             patch.object(vpn_up_module, "run_managed_apps_action"):
            vpn_up_function(spec)
        commands = [call.args[1:] for call in command.call_args_list]
        self.assertIn(("/sbin/ip", "route", "replace", "default", "via", "10.8.0.1", "dev", "tun1"), commands)
        self.assertIn(("/sbin/ip", "route", "replace", "198.51.100.7", "via", "172.18.0.1", "dev", "eth0"), commands)
        with patch.object(vpn_down_module, "run_command") as command, \
             patch.object(vpn_down_module, "run_legacy_app_script"), \
             patch.object(vpn_down_module, "run_managed_apps_action"), \
             patch.object(vpn_down_module, "publish_event_sync"), \
             patch.object(vpn_down_module, "restore_resolv_conf"):
            vpn_down_function()
        commands = [call.args[1:] for call in command.call_args_list]
        for route in (("/sbin/ip", "route", "del", "0.0.0.0/1"),
                      ("/sbin/ip", "route", "del", "128.0.0.0/1"),
                      ("/sbin/ip", "route", "del", "198.51.100.7", "dev", "tun1"),
                      ("/sbin/ip", "route", "del", "198.51.100.7", "via", "172.18.0.1", "dev", "eth0"),
                      ("/sbin/ip", "route", "del", "198.51.100.7"),
                      ("/sbin/ip", "route", "replace", "default", "via", "172.18.0.1", "dev", "eth0")):
            self.assertIn(route, commands)

    def test_vpn_up_and_down_share_serialization_lock(self):
        started = threading.Event()
        release = threading.Event()
        entered_down = threading.Event()
        spec = vpn_up_module.NetSpec(dev="tun1")
        def active_up(_spec):
            started.set()
            release.wait(1)
        with patch.object(vpn_up_module, "_vpn_up_locked", side_effect=active_up), \
             patch.object(vpn_down_module, "_vpn_down_locked", side_effect=lambda: entered_down.set()):
            up_thread = threading.Thread(target=vpn_up_function, args=(spec,))
            up_thread.start()
            self.assertTrue(started.wait(1))
            down_thread = threading.Thread(target=vpn_down_function)
            down_thread.start()
            self.assertFalse(entered_down.wait(0.02))
            release.set()
            up_thread.join(1)
            down_thread.join(1)
        self.assertTrue(entered_down.is_set())

    def test_active_device_rejects_invalid_name(self):
        class Spec: dev = "tun1"
        with patch("actions.vpn_up.retrieve_openvpn_spec", return_value=(Spec(), None)):
            self.assertEqual(openvpn.get_active_device(), "tun1")
        Spec.dev = "../eth0"
        with patch("actions.vpn_up.retrieve_openvpn_spec", return_value=(Spec(), None)):
            self.assertEqual(openvpn.get_active_device(), "")

    def test_openvpn_running_check_uses_active_device(self):
        class Spec: dev = "tun1"
        openvpn.status_file = os.path.join(self.tmp.name, "status")
        with open(openvpn.status_file, "w") as f:
            f.write("Updated," + __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        with patch("actions.vpn_up.retrieve_openvpn_spec", return_value=(Spec(), None)), \
             patch.object(openvpn, "file_exists", return_value=True), \
             patch.object(openvpn, "run_command", return_value=("state UP", None)) as command:
            self.assertTrue(openvpn.OpenVPNModule().is_running())
        self.assertEqual(command.call_args.args[-1], "tun1")

    def test_core_delegates_device_to_selected_module(self):
        module = type("Module", (), {"get_device": lambda self: "tun1"})()
        old = core.module.modules.get("openvpn") if hasattr(core, "module") else None
        core.register_module("openvpn", module)
        try:
            core.GlobalConfig.vpn_type = "OpenVPN"
            self.assertEqual(core.get_vpn_device(), "tun1")
        finally:
            if old is None:
                core.module.modules.pop("openvpn", None)
            else:
                core.register_module("openvpn", old)

    def test_restart_wakes_supervisor_and_does_not_spawn_another(self):
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        starts = []
        class Proc:
            def __init__(self, idx):
                self.pid = idx
                self.done = release_first if idx == 1 else release_second
                self.entered = first_entered if idx == 1 else second_entered
            def wait(self, timeout=None):
                self.entered.set()
                self.done.wait(1)
                return 0
            def poll(self): return None if not self.done.is_set() else 0
            def terminate(self): self.done.set()
        def start(*_args):
            starts.append(threading.get_ident())
            return Proc(len(starts)), None
        openvpn.openvpn_config.enabled = True
        with patch.object(openvpn, "save_ovpn_config", return_value=(False, None)), \
             patch.object(openvpn, "file_exists", return_value=True), \
             patch.object(openvpn, "run_command", return_value=("", None)), \
             patch.object(openvpn, "start_command", side_effect=start), \
             patch.object(openvpn, "vpn_down"):
            openvpn._supervisor_thread = threading.Thread(target=openvpn._supervisor_loop, daemon=True)
            openvpn._supervisor_thread.start()
            self.assertTrue(first_entered.wait(1))
            supervisor = openvpn._supervisor_thread
            mod = openvpn.OpenVPNModule()
            mod.restart()
            self.assertTrue(second_entered.wait(1))
            self.assertIs(openvpn._supervisor_thread, supervisor)
            self.assertEqual(len(starts), 2)
            self.assertEqual(starts[0], starts[1])
            openvpn.openvpn_config.enabled = False
            openvpn._wake_event.set()
            release_second.set()
            supervisor.join(1)
        self.assertFalse(supervisor.is_alive())

    def test_restart_when_disabled_is_noop(self):
        openvpn.openvpn_config.enabled = False
        openvpn._restart_requested = False
        with patch.object(openvpn, "_ensure_supervisor_locked") as ensure:
            openvpn.OpenVPNModule().restart()
        self.assertFalse(openvpn._restart_requested)
        ensure.assert_not_called()

    def test_save_config_disable_always_calls_kill_openvpn(self):
        module = openvpn.OpenVPNModule()
        dead_proc = type("Proc", (), {"poll": lambda self: 0, "terminate": lambda self: None, "wait": lambda self, timeout=None: 0})()
        openvpn.openvpn_cmd = dead_proc
        openvpn.openvpn_config.enabled = True
        openvpn._restart_requested = True
        config = openvpn.openvpn_config.to_dict()
        config["enabled"] = False
        with patch.object(openvpn, "save_config") as persist, \
             patch.object(openvpn, "save_ovpn_config") as write_ovpn, \
             patch.object(openvpn, "kill_openvpn") as kill:
            module.save_config(None, config)
        persist.assert_called_once()
        write_ovpn.assert_not_called()
        kill.assert_called_once()
        self.assertFalse(openvpn._restart_requested)

    def test_save_config_cli_only_change_terminates_active_process(self):
        module = openvpn.OpenVPNModule()
        proc = type("Proc", (), {
            "poll": lambda self: None,
            "terminate": lambda self: setattr(self, "terminated", getattr(self, "terminated", 0) + 1),
            "wait": lambda self, timeout=None: 0,
        })()
        openvpn.openvpn_cmd = proc
        openvpn.openvpn_config.enabled = True
        openvpn.openvpn_config.log_level = 0
        config = openvpn.openvpn_config.to_dict()
        config["logLevel"] = 3
        with patch.object(openvpn, "save_config") as persist, \
             patch.object(openvpn, "save_ovpn_config", return_value=(False, None)), \
             patch.object(openvpn, "_ensure_supervisor_locked") as ensure:
            module.save_config(None, config)
        persist.assert_called_once()
        ensure.assert_called_once()
        self.assertEqual(proc.terminated, 1)

    def test_is_running_returns_false_for_empty_active_device(self):
        with patch.object(openvpn, "get_active_device", return_value=""), \
             patch.object(openvpn, "file_exists") as exists, \
             patch.object(openvpn, "run_command") as command:
            self.assertFalse(openvpn.OpenVPNModule().is_running())
        exists.assert_not_called()
        command.assert_not_called()

    def test_vpn_down_skips_invalid_dev_route_delete(self):
        vpn_up_module._active_net_spec = vpn_up_module.NetSpec(dev="../eth0", vpn_endpoint="198.51.100.7")
        with patch.object(vpn_down_module, "run_command") as command, \
             patch.object(vpn_down_module, "run_legacy_app_script"), \
             patch.object(vpn_down_module, "run_managed_apps_action"), \
             patch.object(vpn_down_module, "publish_event_sync"), \
             patch.object(vpn_down_module, "restore_resolv_conf"):
            vpn_down_function()
        commands = [call.args[1:] for call in command.call_args_list]
        self.assertNotIn(("/sbin/ip", "route", "del", "198.51.100.7", "dev", "../eth0"), commands)
        self.assertIn(("/sbin/ip", "route", "del", "198.51.100.7"), commands)

    def test_changed_config_terminates_once_and_reuses_supervisor(self):
        module = openvpn.OpenVPNModule()
        proc = type("Proc", (), {
            "poll": lambda self: None,
            "terminate": lambda self: setattr(self, "terminated", getattr(self, "terminated", 0) + 1),
            "wait": lambda self, timeout=None: 0,
        })()
        openvpn.openvpn_cmd = proc
        openvpn.openvpn_config.enabled = True
        config = openvpn.openvpn_config.to_dict()
        config["serverEndpoint"] = "changed"
        with patch.object(openvpn, "save_config") as persist, \
             patch.object(openvpn, "save_ovpn_config", return_value=(True, None)), \
             patch.object(openvpn, "_ensure_supervisor_locked") as ensure:
            module.save_config(None, config)
        persist.assert_called_once()
        ensure.assert_called_once()
        self.assertEqual(proc.terminated, 1)

    def test_kill_openvpn_terminates_and_sweeps_tracked_process(self):
        calls = []
        class Proc:
            def poll(self): return None
            def terminate(self): calls.append("terminate")
            def wait(self, timeout=None): calls.append(("wait", timeout))
        proc = Proc()
        openvpn.openvpn_cmd = proc
        gate = threading.Event()
        thread = threading.Thread(target=lambda: gate.wait(0.05))
        thread.start()
        openvpn._supervisor_thread = thread
        try:
            with patch.object(openvpn, "run_command", return_value=("", None)) as command, \
                 patch.object(openvpn, "_wait_for_no_openvpn", return_value=True) as sweep, \
                 patch.object(openvpn, "vpn_down") as down:
                openvpn.kill_openvpn()
            self.assertEqual(calls, ["terminate", ("wait", 10.0)])
            sweep.assert_called_once()
            command.assert_called_once_with(False, "/usr/bin/pkill", "-15", "-x", "openvpn")
            down.assert_not_called()
            self.assertFalse(thread.is_alive())
        finally:
            gate.set()
            thread.join(1)

    def test_supervisor_wakes_from_retry_backoff(self):
        waits = []
        starts = []
        class Proc:
            pid = 22
            def wait(self):
                if len(starts) == 1:
                    return 1
                openvpn.openvpn_config.enabled = False
                return 0
            def poll(self): return 0
        proc = Proc()
        def wait(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                openvpn._wake_event.set()
            return openvpn._wake_event.is_set()
        openvpn.openvpn_config.enabled = True
        openvpn.openvpn_config.retry_interval = 12
        with patch.object(openvpn, "save_ovpn_config", return_value=(False, None)), \
             patch.object(openvpn, "file_exists", return_value=True), \
             patch.object(openvpn, "run_command", return_value=("", None)), \
             patch.object(openvpn, "start_command", side_effect=lambda *args: (starts.append(1) or proc, None)), \
             patch.object(openvpn, "vpn_down"), \
             patch.object(openvpn._wake_event, "wait", side_effect=wait):
            openvpn._supervisor_loop()
        self.assertEqual(len(starts), 2)
        self.assertIn(60, waits)

    def test_ensure_supervisor_starts_only_one_thread(self):
        openvpn.openvpn_config.enabled = True
        gate = threading.Event()
        with patch.object(openvpn, "_supervisor_loop", side_effect=lambda: gate.wait(1)):
            with openvpn._state_lock:
                openvpn._ensure_supervisor_locked()
                first = openvpn._supervisor_thread
                openvpn._ensure_supervisor_locked()
                second = openvpn._supervisor_thread
            gate.set()
            first.join(1)
        self.assertIs(first, second)

    def test_terminate_process_uses_kill_after_timeout(self):
        proc = type("Proc", (), {
            "poll": lambda self: None,
            "terminate": lambda self: None,
            "wait": lambda self, timeout=None: (_ for _ in ()).throw(openvpn.subprocess.TimeoutExpired("openvpn", timeout)) if timeout else 0,
            "kill": lambda self: setattr(self, "killed", True),
        })()
        openvpn._terminate_process(proc, timeout=0.01)
        self.assertTrue(proc.killed)

    def test_process_sweep_reports_when_process_remains_after_sigkill(self):
        commands = []
        ticks = iter((0, 1, 2, 3))
        def run(_elevated, command, *args):
            commands.append((command, *args))
            return "1234\n", None
        with patch.object(openvpn, "run_command", side_effect=run), \
             patch.object(openvpn.time, "monotonic", side_effect=lambda: next(ticks)), \
             patch.object(openvpn.time, "sleep"):
            self.assertFalse(openvpn._wait_for_no_openvpn(timeout=1))
        self.assertIn(("/usr/bin/pkill", "-9", "-x", "openvpn"), commands)

    def test_down_script_only_signals_main_process(self):
        import ast
        with open(os.path.join(os.path.dirname(__file__), "main.py")) as f:
            source = f.read()
        tree = ast.parse(source)
        handler = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "handle_openvpn_script_down")
        self.assertEqual([n.func.id for n in ast.walk(handler) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)], ["log_ln", "signal_running"])


if __name__ == "__main__":
    unittest.main()
