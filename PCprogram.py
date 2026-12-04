import os
import json
import time
import subprocess
import threading
import comtypes
from comtypes import CLSCTX_ALL
from pycaw.pycaw import (
    AudioUtilities,
    AudioSession,
    IAudioEndpointVolume,
    IAudioSessionManager2,
    IAudioSessionControl2,
)
import asyncio
import websockets
import serial
from serial.tools import list_ports

# Path to SoundVolumeView.exe (download from nirsoft.net)
SVV_PATH = "nirsoft/SoundVolumeView.exe"

# ---------------------------------------- ESP32 paiering ----------------------------------------
# Must match PAIR_TOKEN in arduinoCode/arduinoCode.ino
PAIR_TOKEN = "VOLCTRL"
HELLO_CMD = '{"cmd":"hello"}'
PING_CMD = '{"cmd":"ping"}'
HANDSHAKE_TIMEOUT_S = 4.0   # per port; the ESP needs ~2 s to boot after the port is opened (DTR reset)
HANDSHAKE_RETRY_S = 0.5     # how often "hello" is re-sent while waiting for the answer
PAIR_RETRY_S = 2.0          # pause between full port scans while no ESP is found
HEARTBEAT_S = 2.0           # ping interval once paired
HEARTBEAT_TIMEOUT_S = 6.0   # no traffic from the ESP for this long = connection lost
# Substrings of port description/manufacturer that usually indicate an ESP32 USB-serial chip
ESP_USB_HINTS = ("cp210", "silicon labs", "ch340", "ch910", "usb-serial", "usb serial", "esp32", "ftdi")
# ------------------------------------------------------------------------------------------------

# ---------------------------------------- Auto-link (priority list) ----------------------------------------
# priority.txt: one app per line, most important first, without extension. '#' starts a comment.
PRIORITY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "priority.txt")
# exclude.txt: apps that are never sent to the ESP (names without extension, not case-sensitive)
EXCLUDE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "exclude.txt")
EXE_EXTENSIONS = (".exe", ".com", ".bat", ".lnk")
# Apps that take encoder 0 as soon as they are active (in a call / playing audio).
# Matched on the displayed name, so a Chrome tab named "Discord" counts too.
VOICE_APPS = ("discord", "teams")

# ---------------------------------------- Chrome tab sessions ----------------------------------------
# Every audible Chrome tab becomes its own app on the ESP, named "tab-<id>" with a display label.
# The chrome-audio-bridge extension talks to this server.
CHROME_BRIDGE_PORT = 8765
# A tab stays on the ESP until the extension stops reporting it, i.e. until the tab is closed


class ChromeBridge:
    def __init__(self):
        self._lock = threading.Lock()
        self._tabs = {}        # tab id (str) -> {"name", "audible"}
        self._clients = set()
        self._loop = None

    def start(self):
        threading.Thread(target=self._thread_main, daemon=True).start()

    def _thread_main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())

    async def _serve(self):
        async with websockets.serve(self._handler, "127.0.0.1", CHROME_BRIDGE_PORT):
            print(f"Chrome bridge listening on ws://127.0.0.1:{CHROME_BRIDGE_PORT}")
            await asyncio.Future()

    async def _handler(self, ws):
        self._clients.add(ws)
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "tabs":
                    self._update(msg.get("data", []))
        except Exception:
            pass
        finally:
            self._clients.discard(ws)

    def _update(self, data):
        with self._lock:
            # The extension reports every tab until it is closed, so this list is the full set
            self._tabs = {
                str(tab.get("id")): {
                    "name": tab.get("name") or "Chrome Tab",
                    "audible": bool(tab.get("audible")),
                }
                for tab in data
            }

    def live_tabs(self):
        # {tab id (int): {"name", "audible"}} for every open tab that has played sound
        with self._lock:
            return {int(key): dict(v) for key, v in self._tabs.items()}

    def change_volume(self, tab_id, delta):
        payload = json.dumps({"action": "change_volume", "tabId": int(tab_id), "delta": float(delta)})
        if self._loop is None:
            return
        for ws in list(self._clients):
            asyncio.run_coroutine_threadsafe(ws.send(payload), self._loop)
# ------------------------------------------------------------------------------------------------------


def app_stem(name):
    # "Spotify.exe" -> "Spotify". Names without a program extension are returned unchanged.
    base, ext = os.path.splitext(name)
    return base if ext.lower() in EXE_EXTENSIONS else name


def load_name_list(path):
    # Lowercase names from a text file: one per line, '#' starts a comment
    try:
        with open(path, encoding="utf-8") as f:
            names = [line.strip().lower() for line in f]
    except OSError:
        return set()
    return {name for name in names if name and not name.startswith("#")}


def limit_to_one_device(payload, default_name):
    # An app that plays on several devices is kept only on the default output device.
    # If it isn't on the default device, it is kept on the first device (alphabetically).
    seen = {}  # app key -> device names it is on
    for entry in payload:
        for app in entry["apps"]:
            seen.setdefault(app["name"], []).append(entry["device"])

    keep = {}
    for app, devices in seen.items():
        if len(devices) == 1:
            keep[app] = devices[0]
        elif default_name in devices:
            keep[app] = default_name
        else:
            keep[app] = sorted(devices, key=str.lower)[0]

    for entry in payload:
        entry["apps"] = [app for app in entry["apps"] if keep[app["name"]] == entry["device"]]
    return payload
# ------------------------------------------------------------------------------------------------------

# ---------------------------------------- Chrome tab support ----------------------------------------
# chrome_tabs = []  # List of {"id": int, "name": str}
# chrome_tabs_lock = threading.Lock()
# _ws_loop = None
# _ws_clients = set()

# async def _handler(websocket):
#     _ws_clients.add(websocket)
#     try:
#         async for message in websocket:
#             msg = json.loads(message)
#             if msg.get("type") == "tabs":
#                 with chrome_tabs_lock:
#                     chrome_tabs[:] = msg.get("data", [])
#     except websockets.ConnectionClosed:
#         pass
#     finally:
#         _ws_clients.discard(websocket)


# async def _run_server(port):
#     async with websockets.serve(_handler, "127.0.0.1", port):
#         await asyncio.Future()  # Run forever


# def start_chrome_bridge(port=8765):
#     global _ws_loop
#     _ws_loop = asyncio.new_event_loop()

#     def _thread_target():
#         asyncio.set_event_loop(_ws_loop)
#         _ws_loop.run_until_complete(_run_server(port))

#     threading.Thread(target=_thread_target, daemon=True).start()


# def change_tab_volume(tab_id, delta):
#     if not _ws_loop or not _ws_clients:
#         return

#     payload = json.dumps({
#         "action": "change_volume",
#         "tabId": tab_id,
#         "delta": float(delta),
#     })

#     for client in list(_ws_clients):
#         asyncio.run_coroutine_threadsafe(client.send(payload), _ws_loop)
# ---------------------------------------- Chrome tab support ----------------------------------------

class AudioHandler:
    paired = False

    def __init__(self):
        self.SERIAL_PORT = "COM4"   # Last known ESP32 port; tried first on re-pairing, updated automatically
        self.BAUD_RATE = 115200
        self.trackedApps = {}
        self.interval = 5

        self.ser = None              # serial.Serial while paired
        self._ser_lock = threading.Lock()
        self._link_stop = None       # threading.Event shared by the reader and heartbeat threads
        self._reader = None
        self._heartbeat = None
        self._last_seen = 0.0        # time.monotonic() of the last line received from the ESP

        self.full_names = {}         # lowercase app stem -> process name with extension (for SetAppDefault)
        self.active_stems = set()    # lowercase app stems that are playing audio right now
        self._priority_mtime = -1.0  # -1 forces the priority list to be sent after pairing
        self._last_voice = None      # None forces the voice list to be sent after pairing
        self.chrome_bridge = ChromeBridge()

    def get_device_id(self, device_name):
        for device in AudioUtilities.GetAllDevices():
            if device.id.startswith("{0.0.0.") and device.FriendlyName == device_name:
                return device.id
        return None


    def set_app_output_device(self, app_name, device_name):
        device_id = self.get_device_id(device_name)
        if not device_id:
            print(f"Device not found: {device_name}")
            return

        # A Chrome tab can't be routed on its own: switching a tab moves all of Chrome
        if app_name.startswith("tab-"):
            app_name = "chrome"

        # SoundVolumeView needs the full process name, e.g. "Spotify.exe"
        process_name = self.full_names.get(app_stem(app_name).lower(), app_stem(app_name) + ".exe")
        subprocess.run(
            [SVV_PATH, "/SetAppDefault", device_id, "all", process_name],
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


    def set_default_output_device(self, device_name):
        device_id = self.get_device_id(device_name)
        if not device_id:
            print(f"Device not found: {device_name}")
            return

        subprocess.run(
            [SVV_PATH, "/SetDefault", device_id, "all"],
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def change_app_volume(self, app_name, delta, tab_id=None, device_name=None):
        # device_name limits the change to that output device, so two sessions of the same app
        # (e.g. chrome.exe on headphones and on speakers) can be adjusted separately
        delta = float(delta)

        # Chrome tab: the extension changes that tab's volume (kept per tab, see background.js)
        if app_name.startswith("tab-"):
            try:
                self.chrome_bridge.change_volume(int(app_name[4:]), delta)
            except ValueError:
                pass
            return

        # A) Chrome tab
        # if tab_id is not None:
        #     change_tab_volume(tab_id, delta)
        #     return

        # with chrome_tabs_lock:
        #     for tab in chrome_tabs:
        #         if tab["name"] == app_name or f"Chrome: {tab['name']}" == app_name:
        #             change_tab_volume(tab["id"], delta)
        #             return

        # B) Native Windows app
        for device in AudioUtilities.GetAllDevices():
            if not (device.id.startswith("{0.0.0.") and device.state.name == "Active"):
                continue
            if device_name and device.FriendlyName != device_name:
                continue
            try:
                interface = device._dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
                manager = interface.QueryInterface(IAudioSessionManager2)
                enumerator = manager.GetSessionEnumerator()

                for i in range(enumerator.GetCount()):
                    ctl2 = enumerator.GetSession(i).QueryInterface(IAudioSessionControl2)
                    session = AudioSession(ctl2)
                    name = session.Process.name() if session.Process else "System Sounds"

                    if app_stem(name).lower() == app_stem(app_name).lower():
                        vol_ctrl = session.SimpleAudioVolume
                        current = vol_ctrl.GetMasterVolume()
                        new_vol = max(0.0, min(1.0, current + delta))
                        vol_ctrl.SetMasterVolume(new_vol, None)
            except Exception:
                continue

    def change_device_master_volume(self, device_name, delta):
        delta = float(delta)

        for device in AudioUtilities.GetAllDevices():
            if device.id.startswith("{0.0.0.") and device.FriendlyName == device_name:
                interface = device._dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                endpoint_vol = interface.QueryInterface(IAudioEndpointVolume)
                current = endpoint_vol.GetMasterVolumeLevelScalar()
                new_vol = max(0.0, min(1.0, current + delta))
                endpoint_vol.SetMasterVolumeLevelScalar(new_vol, None)
                return

    # --- Command Dispatcher & Serial Listener Thread ---
    def handle_esp32_command(self, msg):
        cmd = msg.get("cmd")

        if cmd == "set_app_device":
            self.set_app_output_device(msg["app"], msg["device"])
        elif cmd == "set_app_volume":
            self.change_app_volume(
                msg.get("app", ""), msg["delta"],
                tab_id=msg.get("tab_id"), device_name=msg.get("device"),
            )
        elif cmd == "batch":
            # The ESP sends several commands at once to save serial traffic
            for item in msg.get("items", []):
                self.handle_esp32_command(item)
        elif cmd == "set_device_volume":
            self.change_device_master_volume(msg["device"], msg["delta"])
        elif cmd == "set_default_device":
            self.set_default_output_device(msg["device"])
        else:
            print(f"Unknown command: {cmd}")


    def _esp32_listener_loop(self, ser, stop_event):
        # COM must be initialized separately on every thread that uses pycaw
        comtypes.CoInitialize()
        try:
            while not stop_event.is_set():
                try:
                    raw = ser.readline().decode("utf-8", errors="ignore").strip()
                except (serial.SerialException, OSError) as e:
                    print(f"ESP32 link lost (read failed): {e}")
                    break

                if not raw:
                    continue
                self._last_seen = time.monotonic()

                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    print(f"Ignored non-JSON serial input: {raw}")
                    continue

                if not isinstance(msg, dict):
                    continue
                if msg.get("type") in ("pong", "hello"):
                    continue
                if msg.get("type") == "unpaired":
                    # ESP dropped back to pairing mode; force a re-pair on the next check
                    self._last_seen = 0.0
                    continue

                print(f"ESP32 command received: {raw}")
                try:
                    self.handle_esp32_command(msg)
                except Exception as e:
                    print(f"Error handling ESP32 command: {e}")
        finally:
            comtypes.CoUninitialize()

    def _heartbeat_loop(self, stop_event):
        # Keeps the ESP's watchdog fed; silence from the ESP is what marks the link as lost
        while not stop_event.wait(HEARTBEAT_S):
            if not self._write_raw(PING_CMD):
                break

    def start_esp32_listener(self):
        self._link_stop = threading.Event()
        self._reader = threading.Thread(
            target=self._esp32_listener_loop, args=(self.ser, self._link_stop), daemon=True
        )
        self._heartbeat = threading.Thread(
            target=self._heartbeat_loop, args=(self._link_stop,), daemon=True
        )
        self._last_seen = time.monotonic()
        self._reader.start()
        self._heartbeat.start()
        return self._reader

    def stop_esp32_listener(self):
        self.paired = False
        if self._link_stop:
            self._link_stop.set()
        for thread in (self._reader, self._heartbeat):
            if thread and thread is not threading.current_thread():
                thread.join(timeout=2)
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self._reader = None
        self._heartbeat = None
        self._link_stop = None

    # --- Pairing ---
    @staticmethod
    def _is_hello_ack(line):
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return False
        return isinstance(msg, dict) and msg.get("type") == "hello" and msg.get("token") == PAIR_TOKEN

    def _handshake(self, port_name):
        # Returns an open serial.Serial if an ESP32 with the right token answers on this port, else None
        try:
            ser = serial.Serial(port_name, self.BAUD_RATE, timeout=0.2)
        except (serial.SerialException, OSError):
            return None

        ok = False
        try:
            deadline = time.monotonic() + HANDSHAKE_TIMEOUT_S
            while not ok and time.monotonic() < deadline:
                ser.write(HELLO_CMD.encode("utf-8") + b"\n")
                retry_at = min(time.monotonic() + HANDSHAKE_RETRY_S, deadline)
                while not ok and time.monotonic() < retry_at:
                    line = ser.readline().decode("utf-8", errors="ignore").strip()
                    ok = self._is_hello_ack(line)
        except (serial.SerialException, OSError):
            ok = False

        if ok:
            return ser
        ser.close()
        return None

    def find_esp_port(self):
        # Returns (port_name, serial.Serial) for the first port that answers the handshake, or (None, None)
        ports = list(list_ports.comports())

        def likely_esp(p):
            text = f"{p.description or ''} {p.manufacturer or ''}".lower()
            return any(hint in text for hint in ESP_USB_HINTS)

        # Last known port first, then likely ESP USB chips, then everything else (e.g. Bluetooth COM ports)
        ports.sort(key=lambda p: (p.device != self.SERIAL_PORT, not likely_esp(p)))

        for p in ports:
            ser = self._handshake(p.device)
            if ser:
                return p.device, ser
        return None, None

    def pair_to_esp(self):
        # Blocks until an ESP32 is found and answers the handshake. Retries forever.
        while True:
            port, ser = self.find_esp_port()
            if ser:
                self.SERIAL_PORT = port
                self.ser = ser
                self.paired = True
                self.start_esp32_listener()
                print(f"ESP32 paired on {port}")
                return True
            print("ESP32 not found, retrying...")
            time.sleep(PAIR_RETRY_S)

    def esp_disconnected(self):
        if not self.paired or self.ser is None or not self.ser.is_open:
            return True
        if self._reader is None or not self._reader.is_alive():
            return True
        if time.monotonic() - self._last_seen > HEARTBEAT_TIMEOUT_S:
            return True
        return False

    def _cli_listener_loop(self):
        comtypes.CoInitialize()
        print("CLI test mode active. Enter a JSON command (or 'quit' to stop):")
        try:
            while True:
                try:
                    raw = input("> ").strip()
                    if not raw:
                        continue
                    if raw.lower() in ("quit", "exit"):
                        break

                    msg = json.loads(raw)
                    self.handle_esp32_command(msg)

                except json.JSONDecodeError:
                    print('Invalid JSON. Example: {"cmd": "set_app_volume", "app": "Spotify.exe", "delta": -0.1}')
                except EOFError:
                    break
                except Exception as e:
                    print(f"Error handling command: {e}")
        finally:
            comtypes.CoUninitialize()

    def start_cli_listener(self):
        thread = threading.Thread(target=self._cli_listener_loop, daemon=True)
        thread.start()
        return thread

    def get_audio_data(self):
        comtypes.CoInitialize()
        payload = []
        self.active_stems = set()
        excluded = load_name_list(EXCLUDE_FILE)
        default_id = self.default_output_id()
        default_name = None
        tabs = self.chrome_bridge.live_tabs()
        for info in tabs.values():
            if info["audible"]:
                self.active_stems.add(info["name"].lower())

        try:
            devices = AudioUtilities.GetAllDevices()

            for device in devices:
                if not (device.id.startswith("{0.0.0.") and device.state.name == "Active"):
                    continue

                device_name = device.FriendlyName or "Unknown Device"
                if device.id == default_id:
                    default_name = device_name
                apps = []

                try:
                    interface = device._dev.Activate(
                        IAudioSessionManager2._iid_, CLSCTX_ALL, None
                    )
                    session_manager = interface.QueryInterface(IAudioSessionManager2)
                    session_enumerator = session_manager.GetSessionEnumerator()

                    for i in range(session_enumerator.GetCount()):
                        ctl = session_enumerator.GetSession(i)
                        ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                        session = AudioSession(ctl2)

                        if False and session.State != 1:
                            continue

                        app_name = session.Process.name() if session.Process else "System Sounds"
                        stem = app_stem(app_name)
                        key = stem.lower()
                        if key in excluded:
                            continue
                        if session.Process:
                            self.full_names[key] = app_name
                        try:
                            if ctl2.GetState() == 1:  # AudioSessionStateActive: audio is playing
                                self.active_stems.add(key)
                        except Exception:
                            pass
                        apps.append({"name": stem})

                except Exception:
                    continue

                # Chrome's single session is replaced by one entry per tab on this device
                if tabs and any(a["name"] == "chrome" for a in apps):
                    apps = [a for a in apps if a["name"] != "chrome"]
                    for tab_id, info in tabs.items():
                        apps.append({"name": f"tab-{tab_id}", "label": info["name"]})

                payload.append({
                    "device": device_name,
                    "apps": apps
                })

        finally:
            comtypes.CoUninitialize()
        
        # An app on several devices is only sent once, from the default output device
        payload = limit_to_one_device(payload, default_name)

        # Sort devices for consistent comparison
        payload.sort(key=lambda d: d["device"].lower())

        return payload


    def _write_raw(self, line):
        # Writes one line to the ESP. Returns False if the link is down (the reader/heartbeat will notice).
        ser = self.ser
        if not self.paired or ser is None:
            return False
        try:
            with self._ser_lock:
                ser.write(line.encode("utf-8") + b"\n")
            return True
        except (serial.SerialException, OSError) as e:
            print(f"Write to ESP32 failed: {e}")
            return False

    def send_to_esp32(self, data):
        json_str = json.dumps(data, separators=(",", ":"))
        if self._write_raw(json_str):
            print(f"Update sent ({len(json_str)} bytes): {json_str}")
            return True
        print(f"ESP not connected, update dropped ({len(json_str)} bytes): {json_str}")
        return False

    def default_output_id(self):
        # ID of the default playback device, or None if it can't be read
        try:
            return AudioUtilities.GetSpeakers().id
        except Exception:
            return None

    def load_priority(self):
        # One app name per line; '#' starts a comment; blank lines are ignored
        try:
            with open(PRIORITY_FILE, encoding="utf-8") as f:
                lines = [line.strip() for line in f]
        except OSError:
            return []
        return [line for line in lines if line and not line.startswith("#")]

    def sync_esp_lists(self):
        # Sends the priority list when priority.txt changes, and the voice apps when they change
        mtime = os.path.getmtime(PRIORITY_FILE) if os.path.exists(PRIORITY_FILE) else 0.0
        if mtime != self._priority_mtime:
            self._priority_mtime = mtime
            self.send_to_esp32({"type": "priority", "apps": self.load_priority()})

        voice = sorted(app for app in self.active_stems if app in VOICE_APPS)
        if voice != self._last_voice:
            self._last_voice = voice
            self.send_to_esp32({"cmd": "voice", "apps": voice})

    def update_audio_list(self):
        # Returns when the ESP32 link is lost, so run() can re-pair
        while not self.esp_disconnected():
            currentApps = self.get_audio_data()
            self.sync_esp_lists()   # after get_audio_data, so the voice list is current before the new apps arrive
            # device -> {app name: display label}
            curr_map = {d["device"]: {a["name"]: a.get("label", a["name"]) for a in d["apps"]} for d in currentApps}
            prev_map = {d["device"]: {a["name"]: a.get("label", a["name"]) for a in d["apps"]} for d in self.trackedApps}

            orders = []

            for device in set(curr_map) | set(prev_map):
                if device not in prev_map:
                    # New device added, followed by any apps on it
                    orders.append({"type": "add", "device": device, "apps": None})
                    for app, label in curr_map[device].items():
                        orders.append({"type": "add", "device": device, "apps": {"name": app, "label": label}})
                elif device not in curr_map:
                    # Remove apps first, then the disconnected device
                    for app in prev_map[device]:
                        orders.append({"type": "remove", "device": device, "apps": app})
                    orders.append({"type": "remove", "device": device, "apps": None})
                else:
                    # Existing device: removed apps, added apps, and apps whose title changed
                    for app in prev_map[device].keys() - curr_map[device].keys():
                        orders.append({"type": "remove", "device": device, "apps": app})
                    for app, label in curr_map[device].items():
                        if app not in prev_map[device]:
                            orders.append({"type": "add", "device": device, "apps": {"name": app, "label": label}})
                        elif prev_map[device][app] != label:
                            # Same app (e.g. next playlist video): only the name changes, the link stays
                            orders.append({"type": "label", "device": device, "apps": app, "label": label})

            if orders != []:
                for order in orders:
                    self.send_to_esp32(order)
            self.trackedApps = currentApps
            
            time.sleep(self.interval)

    def run(self):
        self.chrome_bridge.start()
        while True:
            # 1. Find the ESP32 and pair (blocks, retrying until it answers)
            self.pair_to_esp()

            # 2. Send the full current state so a freshly paired ESP is in sync
            self._priority_mtime = -1.0   # resend the priority list after every pairing
            self._last_voice = None       # resend the voice list after every pairing
            self.trackedApps = self.get_audio_data()
            for device in self.trackedApps:
                self.send_to_esp32({"type": "add", **device})

            # 3. Sync until the link drops (listener/heartbeat run in their own threads)
            self.update_audio_list()

            # 4. Link lost: stop the listener and go back to pairing mode
            print("ESP32 connection lost, re-entering pairing mode...")
            self.stop_esp32_listener()



if __name__ == "__main__":
    audioSession = AudioHandler()
    audioSession.run()

'''
Test inputs:
{"cmd": "set_app_volume", "app": "Spotify.exe", "delta": -0.1}

{"cmd": "set_app_volume", "app": "YouTube: Lofi Girl", "delta": 0.1}

{"cmd": "set_device_volume", "device": "Headphones (3- Astro MixAmp Pro Game)", "delta": -0.05}

{"cmd": "set_default_device", "device": "PHL 222V8 (NVIDIA High Definition Audio)"}

{"cmd": "set_app_volume", "app": "Chrome: {'id': 285696120, 'name': 'YouTube: Against The Current:'}", "delta": -0.1}

{"cmd": "set_app_volume", "app": "Chrome.exe", "delta": -0.1}

{"cmd": "set_default_device", "device": "Headphones (3- Astro MixAmp Pro Game)"}

{"cmd": "set_default_device", "device": "Headset Earphone (2- Astro MixAmp Pro Voice)"}

{"cmd": "set_app_device", "device": "Headset Earphone (2- Astro MixAmp Pro Voice)", "app":"Spotify.exe"}

{"cmd": "set_app_device", "device": "Headphones (3- Astro MixAmp Pro Game)", "app":"Spotify.exe"}
'''