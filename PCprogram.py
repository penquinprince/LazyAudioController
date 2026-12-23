import os
import glob
import json
import time
import ctypes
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

# ---------------- Paths ----------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SVV_PATH = "nirsoft/SoundVolumeView.exe"                           # path to SoundVolumeView.exe (download from nirsoft.net)
PRIORITY_FILE = os.path.join(BASE_DIR, "priority.txt")             # auto-link order, one app per line (any file path)
EXCLUDE_FILE = os.path.join(BASE_DIR, "exclude.txt")               # apps never sent to the ESP, one per line (any file path)
VOLUME_MEMORY_FILE = os.path.join(BASE_DIR, "volume_memory.json")  # last volume per app and website (any file path)

# ---------------- ESP32 pairing ----------------
PAIR_TOKEN = "VOLCTRL"                # must match PAIR_TOKEN in arduinoCode.ino (any text, same on both sides)
HELLO_CMD = '{"cmd":"hello"}'
PING_CMD = '{"cmd":"ping"}'
HANDSHAKE_TIMEOUT_S = 4.0             # seconds to wait per port; 3.0-6.0 (the ESP needs ~2 s to boot after DTR reset)
HANDSHAKE_RETRY_S = 0.5               # seconds between repeated "hello" messages; 0.2-1.0
PAIR_RETRY_S = 10.0                   # seconds between full port scans while no ESP is found; 5-30
HEARTBEAT_S = 5.0                     # seconds between pings once paired; keep below HEARTBEAT_TIMEOUT_S
HEARTBEAT_TIMEOUT_S = 6.0             # seconds of silence before the link counts as lost; keep below PC_TIMEOUT_MS on the ESP (6000 ms)
# Text in a port's description/manufacturer that usually means an ESP32 USB-serial chip. Add your chip's name if the ESP isn't found.
ESP_USB_HINTS = ("cp210", "silicon labs", "ch340", "ch910", "usb-serial", "usb serial", "esp32", "ftdi")

# ---------------- App names and volume ----------------
EXE_EXTENSIONS = (".exe", ".com", ".bat", ".lnk")   # file endings removed from app names
# Apps that take encoder 0 while they are active. Matched on the displayed name, so a Chrome tab named "Discord" counts too.
VOICE_APPS = ("discord", "teams")                   # names without extension, lowercase
DEFAULT_LEVEL = 0.5                                 # volume (0.0-1.0) for an app or website that was never set before; 0.5 = 50%
WEB_KEY_PREFIX = "web:"                             # prefix for website keys in volume_memory.json, e.g. "web:youtube.com"

# ---------------- Chrome bridge ----------------
CHROME_BRIDGE_PORT = 8765             # must match WS_URL in chrome-audio-bridge/background.js (1024-65535)
EXTENSION_NAME = "Audio Tab Bridge"   # name in chrome-audio-bridge/manifest.json, used to find the plugin in Chrome
CHROME_USER_DATA = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data")


def clamp_level(level):
    return max(0.0, min(1.0, level))


# Returns True if an enabled Chrome profile has the audio bridge extension installed.
# Reads the Preferences file of every profile. If a file can't be read (Chrome is writing it),
# the previous answer is returned.
def chrome_plugin_installed(last_known):
    for path in glob.glob(os.path.join(CHROME_USER_DATA, "*", "Preferences")):
        try:
            with open(path, encoding="utf-8") as f:
                settings = json.load(f).get("extensions", {}).get("settings", {})
        except (OSError, ValueError, AttributeError):
            return last_known
        for info in settings.values():
            if info.get("state") == 1 and info.get("manifest", {}).get("name") == EXTENSION_NAME:
                return True
    return False


def web_key(site):
    return WEB_KEY_PREFIX + site


class VolumeMemory:
    # Last volume set per app or website. Changes stay in memory while the program runs and are
    # written to VOLUME_MEMORY_FILE only by commit(): when the last instance of that app/site closes,
    # or on a graceful close.
    def __init__(self, path):
        self._path = path
        self._lock = threading.Lock()
        self._saved = self._load()           # what is on disk
        self._levels = dict(self._saved)     # what is used right now
        self._pending = set()                # keys changed since their last commit

    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            return {str(key): clamp_level(float(value)) for key, value in data.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def level(self, key):
        with self._lock:
            return self._levels.get(key, DEFAULT_LEVEL)

    def has(self, key):
        with self._lock:
            return key in self._levels

    def set_level(self, key, level):
        with self._lock:
            self._levels[key] = clamp_level(level)
            self._pending.add(key)

    def commit(self, key):
        with self._lock:
            if key in self._pending:
                self._write_keys({key})

    def commit_all(self):
        with self._lock:
            if self._pending:
                self._write_keys(set(self._pending))

    # Copies the given keys into the saved state and writes the file. Pending is cleared only if the write works.
    def _write_keys(self, keys):
        saved = dict(self._saved)
        for key in keys:
            saved[key] = self._levels[key]
        try:
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(saved, f, indent=2)
        except OSError as e:
            print(f"Could not save volume memory: {e}")
            return
        self._saved = saved
        self._pending -= keys

 
class ChromeBridge:
    # Websocket server for the chrome-audio-bridge extension. Every audible tab becomes its own
    # app on the ESP ("tab-<id>"). The tab's website decides which remembered volume it uses.
    def __init__(self):
        self._lock = threading.Lock()
        self._tabs = {}        # tab id (str) -> {"name", "audible", "site"}
        self._audible = set()  # tab ids (str) that were audible at the last update
        self._sites = set()    # websites with at least one open tab at the last update
        self._clients = set()
        self._registered = set()     # connections that sent a "hello" (a plugin that registered properly)
        self._resync = False         # set on hello; the next tab report re-sends every audible tab's level
        self._loop = None
        self.on_tab_started = None   # called with the tab id (int) when a tab starts playing sound
        self.on_tab_closed = None    # called with (tab id, info) when a tab is closed
        self.on_site_closed = None   # called with the website name when its last tab closes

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
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "hello":
                    self._registered.add(ws)
                    self._resync = True   # the plugin may have lost its tab levels: send them again
                elif msg.get("type") == "tabs" and ws in self._registered:
                    self._update(msg.get("data", []))
        except Exception:
            pass
        finally:
            self._clients.discard(ws)
            self._registered.discard(ws)

    def _update(self, data):
        # The extension reports every tab until it is closed, so this list is the full set
        with self._lock:
            old_tabs = self._tabs
            self._tabs = {
                str(tab.get("id")): {
                    "name": tab.get("name") or "Chrome Tab",
                    "audible": bool(tab.get("audible")),
                    "site": tab.get("site") or "",
                }
                for tab in data
            }
            audible = {key for key, info in self._tabs.items() if info["audible"]}
            if self._resync:
                started = set(audible)
                self._resync = False
            else:
                started = audible - self._audible
            self._audible = audible
            sites = {info["site"] for info in self._tabs.values() if info["site"]}
            closed_sites = self._sites - sites
            self._sites = sites
            closed_tabs = [(int(key), dict(old_tabs[key])) for key in set(old_tabs) - set(self._tabs)]

        # Called outside the lock, so the callbacks may read the tabs
        if self.on_tab_started:
            for key in started:
                self.on_tab_started(int(key))
        if self.on_tab_closed:
            for tab_id, info in closed_tabs:
                self.on_tab_closed(tab_id, info)
        if self.on_site_closed:
            for site in closed_sites:
                self.on_site_closed(site)

    # True while a plugin has registered (sent "hello") and its connection is open
    def is_connected(self):
        return len(self._registered) > 0

    def live_tabs(self):
        # {tab id (int): {"name", "audible", "site"}} for every open tab that has played sound
        with self._lock:
            return {int(key): dict(v) for key, v in self._tabs.items()}

    def site_of(self, tab_id):
        info = self.live_tabs().get(tab_id)
        return info["site"] if info and info["site"] else None

    def tab_ids_for_site(self, site):
        return [tab_id for tab_id, info in self.live_tabs().items() if info["site"] == site]

    def set_tab_level(self, tab_id, level):
        # Sets the tab to an absolute level (0.0-1.0); the extension applies it to the page
        self._send({"action": "set_volume", "tabId": int(tab_id), "level": float(level)})

    def _send(self, message):
        if self._loop is None:
            return
        payload = json.dumps(message)
        for ws in list(self._clients):
            asyncio.run_coroutine_threadsafe(ws.send(payload), self._loop)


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


# An app that plays on several devices is kept only on the default output device.
# If it isn't on the default device, it is kept on the first device (alphabetically).
def limit_to_one_device(payload, default_name):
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


class AudioHandler:
    paired = False

    def __init__(self):
        self.SERIAL_PORT = "COM4"    # last known ESP32 port; tried first on re-pairing and updated automatically (set to your ESP's port)
        self.BAUD_RATE = 115200      # must match Serial.begin() in the Arduino code
        self.trackedApps = {}
        self.interval = 5           # seconds between audio scans; 1-10

        self.ser = None
        self._ser_lock = threading.Lock()
        self._link_stop = None       # threading.Event shared by the reader and heartbeat threads
        self._reader = None
        self._heartbeat = None
        self._last_seen = 0.0        # time.monotonic() of the last line received from the ESP

        self.full_names = {}         # lowercase app stem -> process name with extension (for SetAppDefault)
        self.active_stems = set()    # lowercase names of apps playing audio right now (used for voice apps)
        self.active_keys = set()     # lowercase stems of native apps playing audio right now
        self._applied_keys = set()   # native apps that already got their remembered volume while playing
        self._priority_mtime = -1.0  # -1 forces the priority list to be sent after pairing
        self._last_voice = None      # None forces the voice list to be sent after pairing
        self._native_seen = set()    # native app keys that had at least one session at the last scan
        self._plugin_installed = False   # last known answer from chrome_plugin_installed()
        self.chrome_standard = None      # base level for tabs without their own remembered level (None until Chrome is seen)
        self._chrome_last = None         # last volume read from Chrome's own session
        self._stop = threading.Event()   # set to end run() and start the graceful close
        self._close_lock = threading.Lock()
        self._closed = False
        self._ctrl_handler = None    # keeps the Windows console handler from being garbage collected
        self.memory = VolumeMemory(VOLUME_MEMORY_FILE)
        self.chrome_bridge = ChromeBridge()
        self.chrome_bridge.on_tab_started = self._on_tab_started
        self.chrome_bridge.on_tab_closed = self._on_tab_closed
        self.chrome_bridge.on_site_closed = lambda site: self.memory.commit(web_key(site))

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

    def set_native_level(self, key, level, device_name=None):
        # Sets the absolute volume of every session of this app (optionally only on one device)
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

                    if app_stem(name).lower() == key:
                        session.SimpleAudioVolume.SetMasterVolume(level, None)
            except Exception:
                continue

    # True if the Chrome plugin is installed or connected. While it is, Chrome's own session is never
    # sent to the ESP and its remembered volume is never applied.
    def chrome_plugin_present(self):
        return self.chrome_bridge.is_connected() or self._plugin_installed

    # Moves the remembered level by delta, applies it and saves it. Chrome tabs use their website's level.
    def change_app_volume(self, app_name, delta, device_name=None):
        delta = float(delta)

        # Checked again right before any change (a knob turn may arrive between scans)
        if not app_name.startswith("tab-"):
            self._plugin_installed = chrome_plugin_installed(self._plugin_installed)
            if app_stem(app_name).lower() == "chrome" and self.chrome_plugin_present():
                return

        if app_name.startswith("tab-"):
            try:
                tab_id = int(app_name[4:])
            except ValueError:
                return
            site = self.chrome_bridge.site_of(tab_id)
            if site is None:
                return
            key = web_key(site)
            new_level = clamp_level(self.site_level(site) + delta)
            self.memory.set_level(key, new_level)
            # Every open tab of this website follows the same level
            for other_id in self.chrome_bridge.tab_ids_for_site(site):
                self.chrome_bridge.set_tab_level(other_id, new_level)
            return

        key = app_stem(app_name).lower()
        new_level = clamp_level(self.memory.level(key) + delta)
        self.memory.set_level(key, new_level)
        self.set_native_level(key, new_level, device_name)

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

    # A Chrome tab started playing: it gets its website's remembered level (DEFAULT_LEVEL if never set)
    def _on_tab_started(self, tab_id):
        site = self.chrome_bridge.site_of(tab_id)
        if site is not None:
            self.chrome_bridge.set_tab_level(tab_id, self.site_level(site))

    # Level a website's tabs start at: its remembered level, or the standard level if it has none
    def site_level(self, site):
        key = web_key(site)
        if self.memory.has(key):
            return self.memory.level(key)
        return self.chrome_standard if self.chrome_standard is not None else DEFAULT_LEVEL

    # A tab closed: the standard level becomes the level of the website it was playing at
    def _on_tab_closed(self, tab_id, info):
        site = info.get("site")
        if site and self.memory.has(web_key(site)):
            self.chrome_standard = self.memory.level(web_key(site))
            print(f"Standard level set to {round(self.chrome_standard * 100)}% (closed tab: {info.get('name')})")

    # Chrome's own session volume. The first reading becomes the base (standard) level. While the plugin is
    # in use the controller never sets it, so any later change is printed as coming from outside the controller.
    def _observe_chrome_volume(self, session):
        if not self.chrome_plugin_present():
            return
        try:
            vol = session.SimpleAudioVolume.GetMasterVolume()
        except Exception:
            return
        if self.chrome_standard is None:
            self.chrome_standard = vol
            print(f"Chrome base level: {round(vol * 100)}%")
        elif self._chrome_last is not None and abs(vol - self._chrome_last) > 0.01:
            print(f"Chrome's own volume changed outside the controller: "
                  f"{round(self._chrome_last * 100)}% -> {round(vol * 100)}%")
        self._chrome_last = vol

    # Native apps that just started playing get their remembered level, so the knob starts from it.
    # Runs inside get_audio_data, where COM is initialized.
    def _apply_to_starting_apps(self):
        starting = self.active_keys - self._applied_keys
        self._applied_keys = set(self.active_keys)
        for key in starting:
            self.set_native_level(key, self.memory.level(key))

    # --- Command Dispatcher & Serial Listener Thread ---
    def handle_esp32_command(self, msg):
        cmd = msg.get("cmd")

        if cmd == "set_app_device":
            self.set_app_output_device(msg["app"], msg["device"])
        elif cmd == "set_app_volume":
            self.change_app_volume(msg.get("app", ""), msg["delta"], device_name=msg.get("device"))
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

    # Keeps the ESP's watchdog fed; silence from the ESP is what marks the link as lost
    def _heartbeat_loop(self, stop_event):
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

    # Returns an open serial.Serial if an ESP32 with the right token answers on this port, else None
    def _handshake(self, port_name):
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

    # Returns (port_name, serial.Serial) for the first port that answers the handshake, or (None, None)
    def find_esp_port(self):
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

    # Blocks until an ESP32 is found and answers the handshake. Retries forever.
    # Returns False if the program is asked to quit while searching
    def pair_to_esp(self):
        while not self._stop.is_set():
            port, ser = self.find_esp_port()
            if ser:
                self.SERIAL_PORT = port
                self.ser = ser
                self.paired = True
                self.start_esp32_listener()
                print(f"ESP32 paired on {port}")
                return True
            print("ESP32 not found, retrying...")
            if self._stop.wait(PAIR_RETRY_S):
                break
        return False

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
        print("Console active. Type 'quit' to close (saves volume memory), or enter a JSON command.")
        try:
            while True:
                try:
                    raw = input("> ").strip()
                    if not raw:
                        continue
                    if raw.lower() in ("quit", "exit"):
                        print("Closing...")
                        self.request_quit()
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

    # Lists the active devices and their apps. Also applies the remembered level to apps that just started playing.
    def get_audio_data(self):
        comtypes.CoInitialize()
        payload = []
        self.active_stems = set()
        self.active_keys = set()
        excluded = load_name_list(EXCLUDE_FILE)
        default_id = self.default_output_id()
        default_name = None
        tabs = self.chrome_bridge.live_tabs()
        for info in tabs.values():
            if info["audible"]:
                self.active_stems.add(info["name"].lower())

        # Checked once per scan, before the list is built. Chrome is shown as its tabs when the plugin is
        # connected, as "chrome" when there is no plugin, and not at all while the plugin is installed but
        # not connected (so it never reaches the ESP as a single full-volume app).
        self._plugin_installed = chrome_plugin_installed(self._plugin_installed)
        chrome_controlled = False
        seen_native = set()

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

                        app_name = session.Process.name() if session.Process else "System Sounds"
                        stem = app_stem(app_name)
                        key = stem.lower()
                        if key in excluded:
                            continue
                        seen_native.add(key)
                        if key == "chrome":
                            self._observe_chrome_volume(session)
                        if session.Process:
                            self.full_names[key] = app_name
                        try:
                            if ctl2.GetState() == 1:  # AudioSessionStateActive: audio is playing
                                self.active_stems.add(key)
                                self.active_keys.add(key)
                        except Exception:
                            pass
                        apps.append({"name": stem})

                except Exception:
                    continue

                if any(a["name"] == "chrome" for a in apps):
                    if self.chrome_bridge.is_connected():
                        # Plugin connected: Chrome's session is replaced by one entry per tab
                        apps = [a for a in apps if a["name"] != "chrome"]
                        for tab_id, info in tabs.items():
                            apps.append({"name": f"tab-{tab_id}", "label": info["name"]})
                        chrome_controlled = True
                    elif self._plugin_installed:
                        # Plugin installed but not connected yet: leave Chrome out
                        apps = [a for a in apps if a["name"] != "chrome"]
                        chrome_controlled = True
                    # else: no plugin at all, so Chrome stays one plain "chrome" app

                payload.append({
                    "device": device_name,
                    "apps": apps
                })

            # Chrome's own session is not set here when it is shown as tabs or left out
            if chrome_controlled or self.chrome_plugin_present():
                self.active_keys.discard("chrome")
            self._apply_to_starting_apps()

            # An app whose last session is gone has closed: its remembered volume is written now
            for key in self._native_seen - seen_native:
                self.memory.commit(key)
            self._native_seen = seen_native

        finally:
            comtypes.CoUninitialize()

        # An app on several devices is only sent once, from the default output device
        payload = limit_to_one_device(payload, default_name)

        payload.sort(key=lambda d: d["device"].lower())

        return payload

    # Writes one line to the ESP. Returns False if the link is down (the reader/heartbeat will notice).
    def _write_raw(self, line):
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

    # ID of the default playback device, or None if it can't be read
    def default_output_id(self):
        try:
            return AudioUtilities.GetSpeakers().id
        except Exception:
            return None

    # One app name per line; '#' starts a comment; blank lines are ignored
    def load_priority(self):
        try:
            with open(PRIORITY_FILE, encoding="utf-8") as f:
                lines = [line.strip() for line in f]
        except OSError:
            return []
        return [line for line in lines if line and not line.startswith("#")]

    # Sends the priority list when priority.txt changes, and the voice apps when they change
    def sync_esp_lists(self):
        mtime = os.path.getmtime(PRIORITY_FILE) if os.path.exists(PRIORITY_FILE) else 0.0
        if mtime != self._priority_mtime:
            self._priority_mtime = mtime
            self.send_to_esp32({"type": "priority", "apps": self.load_priority()})

        voice = sorted(app for app in self.active_stems if app in VOICE_APPS)
        if voice != self._last_voice:
            self._last_voice = voice
            self.send_to_esp32({"cmd": "voice", "apps": voice})

    # Compares the current apps with the last sync and sends the differences to the ESP.
    # Returns when the ESP32 link is lost, so run() can re-pair.
    def update_audio_list(self):
        while not self._stop.is_set() and not self.esp_disconnected():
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

            self._stop.wait(self.interval)

    # Pairs, syncs and re-pairs until quit is requested. Returns; graceful_close() does the cleanup.
    def run(self):
        self.chrome_bridge.start()
        while not self._stop.is_set():
            # 1. Find the ESP32 and pair (blocks, retrying until it answers or quit is requested)
            if not self.pair_to_esp():
                break

            # 2. Send the full current state so a freshly paired ESP is in sync
            self._priority_mtime = -1.0   # resend the priority list after every pairing
            self._last_voice = None       # resend the voice list after every pairing
            self.trackedApps = self.get_audio_data()
            for device in self.trackedApps:
                self.send_to_esp32({"type": "add", **device})

            # 3. Sync until the link drops or quit is requested (listener/heartbeat run in their own threads)
            self.update_audio_list()

            if self._stop.is_set():
                break
            # 4. Link lost: stop the listener and go back to pairing mode
            print("ESP32 connection lost, re-entering pairing mode...")
            self.stop_esp32_listener()

    def request_quit(self):
        self._stop.set()

    # Saves every pending volume, then stops the serial link. Runs once, whether the program
    # ends through 'quit', Ctrl+C, or Windows closing/shutting down.
    def graceful_close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            self.memory.commit_all()
            self.stop_esp32_listener()
            print("Volume memory saved. Closed.")

    # Windows sends a close/logoff/shutdown event to console programs. Run graceful_close() on it so the
    # memory is saved before Windows ends the process (Windows allows a few seconds).
    def install_close_handler(self):
        if os.name != "nt":
            return
        CTRL_CLOSE_EVENT = 2
        CTRL_LOGOFF_EVENT = 5
        CTRL_SHUTDOWN_EVENT = 6
        HANDLER = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint32)

        def on_console_event(ctrl_type):
            if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                try:
                    self.graceful_close()
                except Exception as e:
                    print(f"Graceful close failed: {e}")
                return True
            # Ctrl+C and other events are left to Python (Ctrl+C raises KeyboardInterrupt in the main thread)
            return False

        self._ctrl_handler = HANDLER(on_console_event)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(self._ctrl_handler, True)


if __name__ == "__main__":
    audioSession = AudioHandler()
    audioSession.install_close_handler()
    audioSession.start_cli_listener()
    try:
        audioSession.run()
    except KeyboardInterrupt:
        print("Ctrl+C received, closing...")
    finally:
        audioSession.graceful_close()
