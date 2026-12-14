import frida
import time
import os
import sys
import threading
from ipc import NamedPipeServer

def get_resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(os.path.dirname(__file__))
    return os.path.join(base_path, relative_path)

class LunaService:
    def __init__(self, target_process, pipe_name, daemon=False):
        self.target_process = target_process
        self.pipe_name = pipe_name
        self.server = None
        self.session = None
        self.global_script = None
        self.running = False
        self.daemon = daemon
        self.script_path = get_resource_path("hook.js")

    def _on_frida_message(self, message, data):
        if message['type'] == 'send':
            payload = message['payload']
            if isinstance(payload, dict) and payload.get('type') == 'error':
                 print(f"[!] Hook Error: {payload.get('stack')}")
            else:
                 print(f"[*] Frida: {payload}")
        elif message['type'] == 'error':
            print(f"[!] Frida Error: {message['stack']}")

    def _pipe_handler(self, msg):
        if not self.global_script:
            return "ERR_NO_SCRIPT"

        try:
            parts = msg.split()
            if not parts:
                return "ERR_EMPTY"

            cmd = parts[0]
            if cmd == 'MOVE' and len(parts) == 3:
                x, y = int(parts[1]), int(parts[2])
                self.global_script.post({'type': 'UPDATE_POS', 'x': x, 'y': y})
                return "OK"
                
            elif cmd == 'WHEEL' and len(parts) >= 4:
                delta = int(parts[1])
                x = int(parts[2])
                y = int(parts[3])
                self.global_script.post({'type': 'UPDATE_POS', 'x': x, 'y': y})
                self.global_script.post({'type': 'SIMULATE_WHEEL', 'delta': delta})
                return "OK"

            else:
                return "ERR_INVALID_CMD"
        except Exception as e:
            print(f"[!] Handler Exception: {e}")
            return "ERR_EXCEPTION"

    def _attach_and_inject(self):
        """Attach to the target process and load the hook script.

        Returns True on success, False if the process is not available or
        injection failed. Kept as a single unit so the daemon loop can retry
        the whole attach->inject sequence after a game restart.
        """
        self.session = frida.attach(self.target_process)
        with open(self.script_path, "r", encoding="utf-8") as f:
            jscode = f.read()
        script = self.session.create_script(jscode)
        script.on('message', self._on_frida_message)
        script.load()
        self.global_script = script
        return True

    def _clear_session(self):
        """Drop references to a dead session/script without stopping the pipe."""
        if self.session:
            try:
                self.session.detach()
            except Exception:
                pass
        self.session = None
        self.global_script = None

    def _daemon_loop(self):
        """Run forever: attach when the game appears, re-inject after restart."""
        retry = 0
        detached = threading.Event()

        def on_detached(reason, data):
            print(f"[!] Game detached ({reason}); will re-inject when it is back.")
            detached.set()

        while self.running:
            if not self.session:
                try:
                    if self._attach_and_inject():
                        self.session.on('detached', on_detached)
                        retry = 0
                        detached.clear()
                        print(f"[+] Attached to {self.target_process}, hook loaded.")
                        print(f"[+] Pipe '\\\\.\\pipe\\{self.pipe_name}' ready.")
                    else:
                        raise RuntimeError("injection returned False")
                except Exception as e:
                    retry += 1
                    if retry == 1 or retry % 15 == 0:
                        print(f"[.] Waiting for {self.target_process}... ({e})")
                    time.sleep(2)
                continue

            # Session alive: wait for the game to exit, then loop back to attach.
            detached.wait(timeout=1)
            if detached.is_set() or not self.session:
                self._clear_session()
                detached.clear()

    def start_blocking(self):
        """Start the service and block until stop() is called (daemon mode).

        Unlike start(), this never gives up looking for the game and survives
        game restarts by re-attaching and re-injecting automatically.
        """
        self.server = NamedPipeServer(self.pipe_name, self._pipe_handler)
        self.server.start()
        self.running = True
        print(f"[*] Luna daemon starting. Target: {self.target_process}")
        try:
            self._daemon_loop()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return True

    def start(self):
        print(f"[*] Luna Service Starting...")
        print(f"[*] Target Process: {self.target_process}")

        self.server = NamedPipeServer(self.pipe_name, self._pipe_handler)
        self.server.start()

        self.running = True
        retry_count = 0

        while self.running:
            try:
                if self._attach_and_inject():
                    print(f"[+] Attached to {self.target_process}")
                    break
                raise RuntimeError("injection returned False")
            except Exception as e:
                retry_count += 1
                print(f"[.] Waiting for process... ({e})")
                time.sleep(2)
                if retry_count > 10:
                    print("[!] Process not found after retries.")
                    self.stop()
                    return False

        if not self.running:
            return False

        print(f"[+] Hook loaded. Pipe '\\\\.\\pipe\\{self.pipe_name}' ready.")
        return True

    def stop(self):
        print("[*] Stopping Luna Service...")
        self.running = False
        if self.server:
            self.server.stop()
        if self.session:
            try:
                self.session.detach()
            except Exception:
                pass
        self.global_script = None
        print("[*] Service Stopped.")