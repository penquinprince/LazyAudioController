// =====================================================================
//  ESP32 WROOM-32  |  5 rotary encoders (+ push switch each)
//                  |  5 buttons (UP, LEFT, ENTER, RIGHT, DOWN)
//                  |  1.3" 128x64 I2C OLED (SH1106, 0x3C)
//
//  Libraries needed (Arduino Library Manager):
//    "U8g2"        by olikraus
//    "ArduinoJson" by Benoit Blanchon (v7)
//  Serial monitor: 115200 baud
// =====================================================================

#include <Arduino.h>
#include <Wire.h>
#include <string.h>
#include <ctype.h>
#include <U8g2lib.h>
#include <ArduinoJson.h>

// ---------------- OLED ----------------
#define OLED_SDA 21
#define OLED_SCL 22
// If the image is shifted or garbled, swap to the SSD1306 line below:
//U8G2_SSD1306_128X64_NONAME_F_HW_I2C u8g2(U8G2_R0, U8X8_PIN_NONE);
U8G2_SH1106_128X64_NONAME_F_HW_I2C u8g2(U8G2_R0, U8X8_PIN_NONE);

// ---------------- Pinout ----------------
const uint8_t ENC_COUNT = 5;
uint8_t encPinA[ENC_COUNT]  = {12, 27, 25, 32, 34};
uint8_t encPinB[ENC_COUNT]  = {13, 14, 26, 33, 35};
uint8_t encPinSW[ENC_COUNT] = {23, 17, 5, 18, 19};

const uint8_t BTN_COUNT = 5;
uint8_t btnPin[BTN_COUNT] = {15, 2, 0, 4, 16};
// Button indices (order of btnPin)
const uint8_t BTN_UP = 0, BTN_LEFT = 1, BTN_ENTER = 2, BTN_RIGHT = 3, BTN_DOWN = 4;

// ---------------- Settings ----------------
const uint32_t DEBOUNCE_MS = 20;
const int32_t TRANSITIONS_PER_DETENT = 4;
const float VOLUME_STEP = 0.02f;     // volume change per encoder detent sent to the PC
const uint32_t MESSAGE_MS = 2000;    // how long a status message stays on screen
const uint32_t MENU_TIMEOUT_MS = 10000;  // no input for this long while in a menu -> home
const uint32_t BATCH_MS = 500;       // volume changes are collected this long and sent as one message
const char* SKIP_APP = "System Sounds";

// ---------------- Audio model types ----------------
// Defined before any function so the IDE's auto-generated prototypes can use them.
const uint8_t MAX_DEVICES = 8;
const uint8_t MAX_APPS    = 16;   // per device
const uint8_t MAX_LINKS   = 16;   // app -> encoder links in total
const size_t  NAME_LEN    = 48;

struct Device {
  char name[NAME_LEN];
  uint8_t appCount;
  char apps[MAX_APPS][NAME_LEN];    // key: stable identity (e.g. "tab-123"), used by links and commands
  char labels[MAX_APPS][NAME_LEN];  // what the screen shows (e.g. "YTB - video title")
};

// A link ties one app of one device to one encoder. Links are keyed by names, so they
// survive the PC removing and re-adding a device.
struct Link {
  bool used;
  char device[NAME_LEN];
  char app[NAME_LEN];
  int8_t encoder;
  bool autoLink;    // true = filled automatically from the priority list, removed when the app closes
};

// A volume change waiting to be sent to the PC (summed per device + app)
struct PendingVolume {
  char device[NAME_LEN];
  char app[NAME_LEN];
  float delta;
};

// ---------------- Encoder decoding (interrupt driven) ----------------
DRAM_ATTR const int8_t QEM[16] = {
   0, -1,  1,  0,
   1,  0,  0, -1,
  -1,  0,  0,  1,
   0,  1, -1,  0
};

portMUX_TYPE encMux = portMUX_INITIALIZER_UNLOCKED;
volatile int32_t encRaw[ENC_COUNT];
volatile uint8_t encPrev[ENC_COUNT];

void IRAM_ATTR encoderISR(uint8_t i) {
  uint8_t curr = (digitalRead(encPinA[i]) << 1) | digitalRead(encPinB[i]);
  uint8_t idx  = (encPrev[i] << 2) | curr;
  encRaw[i] += QEM[idx];
  encPrev[i] = curr;
}

void IRAM_ATTR isrEnc0() { portENTER_CRITICAL_ISR(&encMux); encoderISR(0); portEXIT_CRITICAL_ISR(&encMux); }
void IRAM_ATTR isrEnc1() { portENTER_CRITICAL_ISR(&encMux); encoderISR(1); portEXIT_CRITICAL_ISR(&encMux); }
void IRAM_ATTR isrEnc2() { portENTER_CRITICAL_ISR(&encMux); encoderISR(2); portEXIT_CRITICAL_ISR(&encMux); }
void IRAM_ATTR isrEnc3() { portENTER_CRITICAL_ISR(&encMux); encoderISR(3); portEXIT_CRITICAL_ISR(&encMux); }
void IRAM_ATTR isrEnc4() { portENTER_CRITICAL_ISR(&encMux); encoderISR(4); portEXIT_CRITICAL_ISR(&encMux); }

void (*const encIsr[ENC_COUNT])() = {isrEnc0, isrEnc1, isrEnc2, isrEnc3, isrEnc4};

// ---------------- Button debouncing ----------------
struct Debounce {
  uint8_t pin;
  bool stable;
  bool lastRaw;
  uint32_t lastChange;
};

Debounce encSw[ENC_COUNT];
Debounce btn[BTN_COUNT];

int8_t updateDebounce(struct Debounce &d) {
  bool raw = (digitalRead(d.pin) == LOW);
  uint32_t now = millis();
  if (raw != d.lastRaw) {
    d.lastRaw = raw;
    d.lastChange = now;
  }
  if (raw != d.stable && (now - d.lastChange) >= DEBOUNCE_MS) {
    d.stable = raw;
    return raw ? 1 : -1;
  }
  return 0;
}

// ---------------- Audio model (filled from the PC) ----------------
// Device/Link variables are defined here; their types are declared at the top of the file.
Device devices[MAX_DEVICES];
uint8_t deviceCount = 0;
Link links[MAX_LINKS];

// Priority list and voice apps, sent by the PC (names without extension)
const uint8_t MAX_PRIORITY = 16;
const uint8_t MAX_VOICE    = 4;
char priorityApps[MAX_PRIORITY][NAME_LEN];
uint8_t priorityCount = 0;
char voiceApps[MAX_VOICE][NAME_LEN];
uint8_t voiceCount = 0;
bool autoDirty = false;           // set when auto-link inputs change; autoFill() runs in loop()

int8_t deviceIndex(const char* name) {
  for (uint8_t i = 0; i < deviceCount; i++) {
    if (strcmp(devices[i].name, name) == 0) return i;
  }
  return -1;
}

Device* findDevice(const char* name) {
  int8_t idx = deviceIndex(name);
  return idx >= 0 ? &devices[idx] : nullptr;
}

Device* ensureDevice(const char* name) {
  Device* d = findDevice(name);
  if (d) return d;
  if (deviceCount >= MAX_DEVICES) return nullptr;
  d = &devices[deviceCount++];
  snprintf(d->name, NAME_LEN, "%s", name);
  d->appCount = 0;
  return d;
}

void removeDeviceByName(const char* name) {
  int8_t idx = deviceIndex(name);
  if (idx < 0) return;
  for (uint8_t i = idx; i + 1 < deviceCount; i++) devices[i] = devices[i + 1];
  deviceCount--;
}

int8_t appIndex(const Device* d, const char* name) {
  for (uint8_t i = 0; i < d->appCount; i++) {
    if (strcmp(d->apps[i], name) == 0) return i;
  }
  return -1;
}

// Adds an app, or updates its label if it is already there. An empty label shows the key itself.
void addApp(Device* d, const char* name, const char* label = "") {
  if (!name[0] || strcmp(name, SKIP_APP) == 0) return;
  int8_t idx = appIndex(d, name);
  if (idx < 0) {
    if (d->appCount >= MAX_APPS) return;
    idx = d->appCount++;
    snprintf(d->apps[idx], NAME_LEN, "%s", name);
  }
  snprintf(d->labels[idx], NAME_LEN, "%s", label[0] ? label : name);
}

void removeApp(Device* d, const char* name) {
  int8_t idx = appIndex(d, name);
  if (idx < 0) return;
  for (uint8_t i = idx; i + 1 < d->appCount; i++) {
    memcpy(d->apps[i], d->apps[i + 1], NAME_LEN);
    memcpy(d->labels[i], d->labels[i + 1], NAME_LEN);
  }
  d->appCount--;
}

// Label shown for a device's app, or the key itself if the app isn't known
const char* labelOf(const char* device, const char* app) {
  const Device* d = findDevice(device);
  if (d) {
    int8_t idx = appIndex(d, app);
    if (idx >= 0) return d->labels[idx];
  }
  return app;
}

// Encoder owning this (device, app) pair, or -1
int8_t ownerOf(const char* device, const char* app) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && strcmp(links[i].device, device) == 0 && strcmp(links[i].app, app) == 0) {
      return links[i].encoder;
    }
  }
  return -1;
}

uint8_t countLinks(int8_t enc) {
  uint8_t n = 0;
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].encoder == enc) n++;
  }
  return n;
}

const Link* firstLink(int8_t enc) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].encoder == enc) return &links[i];
  }
  return nullptr;
}

void clearEncoder(int8_t enc) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].encoder == enc) links[i].used = false;
  }
}

bool addLink(const char* device, const char* app, int8_t enc, bool autoLink = false) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (!links[i].used) {
      links[i].used = true;
      snprintf(links[i].device, NAME_LEN, "%s", device);
      snprintf(links[i].app, NAME_LEN, "%s", app);
      links[i].encoder = enc;
      links[i].autoLink = autoLink;
      return true;
    }
  }
  return false;
}

// ---------------- Auto-fill (priority list from the PC) ----------------
// Empty encoders are filled from the priority list. Encoder 0 is filled last, unless a voice app
// (Discord/Chrome active) is available, which takes encoder 0 first.

// Case-insensitive string compare
bool sameName(const char* a, const char* b) {
  while (*a && *b) {
    if (tolower((unsigned char)*a) != tolower((unsigned char)*b)) return false;
    a++;
    b++;
  }
  return *a == *b;
}

// Copies a JSON array of names into a fixed list
void loadNames(JsonArrayConst arr, char list[][NAME_LEN], uint8_t maxCount, uint8_t& count) {
  count = 0;
  for (JsonVariantConst v : arr) {
    if (count >= maxCount || !v.is<const char*>()) continue;
    snprintf(list[count++], NAME_LEN, "%s", v.as<const char*>());
  }
}

bool isVoiceApp(const char* name) {
  for (uint8_t i = 0; i < voiceCount; i++) {
    if (sameName(voiceApps[i], name)) return true;
  }
  return false;
}

// True if any encoder already has this exact app name
bool appLinkedAnywhere(const char* app) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && strcmp(links[i].app, app) == 0) return true;
  }
  return false;
}

// Finds a device that plays this app (case-insensitive) and that isn't linked yet
bool findUnlinkedApp(const char* wanted, const Device*& outDev, const char*& outApp) {
  for (uint8_t d = 0; d < deviceCount; d++) {
    for (uint8_t a = 0; a < devices[d].appCount; a++) {
      const char* name = devices[d].apps[a];
      if (!sameName(name, wanted) && !sameName(devices[d].labels[a], wanted)) continue;
      if (appLinkedAnywhere(name)) return false;
      outDev = &devices[d];
      outApp = name;
      return true;
    }
  }
  return false;
}

// Any app on any device that isn't linked yet (used when no priority app is available)
bool findUnlinkedAny(const Device*& outDev, const char*& outApp) {
  for (uint8_t d = 0; d < deviceCount; d++) {
    for (uint8_t a = 0; a < devices[d].appCount; a++) {
      const char* name = devices[d].apps[a];
      if (appLinkedAnywhere(name)) continue;
      outDev = &devices[d];
      outApp = name;
      return true;
    }
  }
  return false;
}

// Encoder 0 may be taken over only if it holds nothing but auto-linked non-voice apps
bool enc0Replaceable() {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].encoder == 0) {
      if (!links[i].autoLink || isVoiceApp(labelOf(links[i].device, links[i].app))) return false;
    }
  }
  return true;
}

// Chrome tab keys only exist while the tab plays, so their links are freed when the tab goes
bool isTabKey(const char* app) {
  return strncmp(app, "tab-", 4) == 0;
}

void clearAutoLink(const char* device, const char* app) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && (links[i].autoLink || isTabKey(app)) &&
        strcmp(links[i].device, device) == 0 && strcmp(links[i].app, app) == 0) {
      links[i].used = false;
    }
  }
}

void clearAutoLinksForDevice(const char* device) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].autoLink && strcmp(links[i].device, device) == 0) {
      links[i].used = false;
    }
  }
}

void clearAutoLinks() {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && links[i].autoLink) links[i].used = false;
  }
}

// Index of the link for this (device, app) pair, or -1
int8_t linkIndexOf(const char* device, const char* app) {
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (links[i].used && strcmp(links[i].device, device) == 0 && strcmp(links[i].app, app) == 0) return i;
  }
  return -1;
}

// First device that has this app (matched on key or label), linked or not
bool findAppOnDevices(const char* wanted, const Device*& outDev, const char*& outApp) {
  for (uint8_t d = 0; d < deviceCount; d++) {
    for (uint8_t a = 0; a < devices[d].appCount; a++) {
      if (sameName(devices[d].apps[a], wanted) || sameName(devices[d].labels[a], wanted)) {
        outDev = &devices[d];
        outApp = devices[d].apps[a];
        return true;
      }
    }
  }
  return false;
}

void autoFill() {
  // Pass 1: an active voice app (Discord, Teams) takes encoder 0. It moves there from an automatic
  // link on another encoder. Manual links are never moved.
  for (uint8_t v = 0; v < voiceCount; v++) {
    const Device* dev = nullptr;
    const char* name = nullptr;
    if (!findAppOnDevices(voiceApps[v], dev, name)) continue;

    int8_t idx = linkIndexOf(dev->name, name);
    if (idx >= 0 && (links[idx].encoder == 0 || !links[idx].autoLink)) break;  // already placed, or manual

    if (countLinks(0) > 0) {
      if (!enc0Replaceable()) break;   // encoder 0 holds a manual or voice link: leave it
      clearEncoder(0);                 // only auto non-voice apps there: make room
    }
    if (idx >= 0) links[idx].used = false;  // release the automatic link it had
    addLink(dev->name, name, 0, true);
    break;
  }

  // Pass 2: empty encoders 1..4 are filled, then encoder 0 last.
  // Priority apps go first; when none is available, any unlinked app fills the slot.
  static const int8_t order[ENC_COUNT] = {1, 2, 3, 4, 0};
  for (uint8_t k = 0; k < ENC_COUNT; k++) {
    int8_t enc = order[k];
    if (countLinks(enc) > 0) continue;

    bool filled = false;
    for (uint8_t p = 0; p < priorityCount && !filled; p++) {
      const Device* dev = nullptr;
      const char* name = nullptr;
      if (findUnlinkedApp(priorityApps[p], dev, name)) {
        addLink(dev->name, name, enc, true);
        filled = true;
      }
    }
    if (!filled) {
      const Device* dev = nullptr;
      const char* name = nullptr;
      if (findUnlinkedAny(dev, name)) addLink(dev->name, name, enc, true);
    }
  }
}

// Handles:
//   {"type":"add"|"remove","device":..,"apps":null | "key" | {"name":..,"label":..} | [..]}
//   {"type":"label","device":..,"apps":"key","label":..}   (title changed, e.g. next playlist video)
void handleAudioUpdate(JsonObjectConst msg) {
  const char* type = msg["type"] | "";
  const char* dev  = msg["device"] | "";
  if (!dev[0]) return;

  bool add = strcmp(type, "add") == 0;
  bool remove = strcmp(type, "remove") == 0;
  bool relabel = strcmp(type, "label") == 0;
  if (!add && !remove && !relabel) return;

  JsonVariantConst apps = msg["apps"];

  if (relabel) {
    // Only the label changes: links (and so volume settings) stay as they are
    Device* d = findDevice(dev);
    const char* app = apps.is<const char*>() ? apps.as<const char*>() : "";
    int8_t idx = d ? appIndex(d, app) : -1;
    if (idx >= 0) snprintf(d->labels[idx], NAME_LEN, "%s", msg["label"] | app);
    return;
  }

  if (apps.isNull()) {
    // Device itself added or removed
    if (add) {
      ensureDevice(dev);
    } else {
      clearAutoLinksForDevice(dev);   // the PC stopped reporting this device
      removeDeviceByName(dev);
    }
  } else if (apps.is<const char*>()) {
    const char* app = apps.as<const char*>();
    if (add) {
      Device* d = ensureDevice(dev);
      if (d) addApp(d, app);
    } else {
      Device* d = findDevice(dev);
      if (d) removeApp(d, app);
      clearAutoLink(dev, app);        // the app closed on the PC: free its encoder slot
    }
  } else if (apps.is<JsonObjectConst>() && add) {
    Device* d = ensureDevice(dev);
    if (d) {
      JsonObjectConst o = apps.as<JsonObjectConst>();
      addApp(d, o["name"] | "", o["label"] | "");
    }
  } else if (apps.is<JsonArrayConst>() && add) {
    // Full app list for a device (sent after pairing): replace it
    Device* d = ensureDevice(dev);
    if (!d) return;
    d->appCount = 0;
    for (JsonVariantConst a : apps.as<JsonArrayConst>()) {
      if (a.is<const char*>()) {
        addApp(d, a.as<const char*>());
      } else if (a.is<JsonObjectConst>()) {
        JsonObjectConst o = a.as<JsonObjectConst>();
        addApp(d, o["name"] | "", o["label"] | "");
      }
    }
  }
}

// ---------------- UI state ----------------
// SCR_HOME          : encoder overview. Turning an encoder changes its apps' volume,
//                     pressing an encoder opens the LINK menu for it, any button opens ROUTE.
// SCR_LINK_*        : pick a device / app and link it to the encoder (encoder press menu).
// SCR_ROUTE_*       : pick an app, then a target device; the app's audio output is switched.
enum Screen : uint8_t {
  SCR_HOME,
  SCR_LINK_DEVICES, SCR_LINK_APPS,
  SCR_ROUTE_DEVICES, SCR_ROUTE_APPS, SCR_ROUTE_TARGET
};
Screen screen = SCR_HOME;

uint8_t selEnc = 0;                // selected encoder (highlighted on the home screen)
uint8_t menuEnc = 0;               // encoder the LINK menus are linking to
uint8_t cursor = 0;                // highlighted row in the current list
uint8_t devCursorSaved = 0;        // device-list cursor, restored when LEFT leaves the app list
uint8_t appCursorSaved = 0;        // app-list cursor, restored when LEFT leaves the target list
char browseDev[NAME_LEN] = "";     // device whose apps are shown in the app lists
char routeApp[NAME_LEN] = "";      // app picked in the ROUTE menu, waiting for a target device

char msgText[40] = "";
bool msgActive = false;
uint32_t msgUntil = 0;
uint32_t lastInputMs = 0;          // time of the last button/encoder input (menu timeout)

bool dirty = true;

void setMessage(const char* text) {
  snprintf(msgText, sizeof(msgText), "%s", text);
  msgActive = true;
  msgUntil = millis() + MESSAGE_MS;
  dirty = true;
}

void touchInput() {
  lastInputMs = millis();
}

uint8_t listLength() {
  switch (screen) {
    case SCR_LINK_DEVICES:
    case SCR_ROUTE_DEVICES:
    case SCR_ROUTE_TARGET:
      return deviceCount;
    case SCR_LINK_APPS:
    case SCR_ROUTE_APPS: {
      Device* d = findDevice(browseDev);
      return d ? d->appCount : 0;
    }
    default:
      return 0;
  }
}

void setCursor(int32_t c) {
  int32_t len = listLength();
  if (len == 0) cursor = 0;
  else if (c < 0) cursor = 0;
  else if (c > len - 1) cursor = len - 1;
  else cursor = (uint8_t)c;
  dirty = true;
}

void goHome() {
  screen = SCR_HOME;
  dirty = true;
}

void openLinkDevices(uint8_t enc) {
  menuEnc = enc;
  selEnc = enc;
  screen = SCR_LINK_DEVICES;
  setCursor(devCursorSaved);
}

void openRouteDevices() {
  screen = SCR_ROUTE_DEVICES;
  setCursor(devCursorSaved);
}

// ---------------- Linking actions (encoder LINK menu) ----------------
// ENTER on a device: the encoder gets all apps of that device that are not linked to another encoder
void linkDeviceToEncoder(const Device* d) {
  uint8_t usable = 0;
  for (uint8_t a = 0; a < d->appCount; a++) {
    int8_t owner = ownerOf(d->name, d->apps[a]);
    if (owner < 0 || owner == menuEnc) usable++;
  }
  if (usable == 0) {
    setMessage("No free apps on device");
    return;
  }

  clearEncoder(menuEnc);
  uint8_t linked = 0;
  for (uint8_t a = 0; a < d->appCount; a++) {
    if (ownerOf(d->name, d->apps[a]) < 0 && addLink(d->name, d->apps[a], menuEnc)) linked++;
  }

  goHome();
  char msg[40];
  snprintf(msg, sizeof(msg), "E%u linked %u apps", (unsigned)menuEnc, (unsigned)linked);
  setMessage(msg);
}

// ENTER on an app: the encoder gets only this app
void linkAppToEncoder(const Device* d, const char* app) {
  int8_t owner = ownerOf(d->name, app);
  if (owner >= 0 && owner != menuEnc) {
    char msg[40];
    snprintf(msg, sizeof(msg), "In use by E%d", (int)owner);
    setMessage(msg);
    return;
  }

  clearEncoder(menuEnc);
  if (!addLink(d->name, app, menuEnc)) {
    setMessage("Link table full");
    return;
  }
  goHome();
  setMessage("App linked");
}

// ---------------- PC communication ----------------
// Pairing: the PC sends {"cmd":"hello"}; the ESP answers with the token and is paired
const char* PAIR_TOKEN = "VOLCTRL";   // must match PAIR_TOKEN in PCprogram.py
const uint32_t PC_TIMEOUT_MS = 6000;  // no ping for this long = back to pairing mode

bool pcPaired = false;
uint32_t lastPcSeen = 0;
char pcRxLine[1024];                  // large enough for a full device app list
uint16_t pcRxLen = 0;

void sendHello() {
  Serial.printf("{\"type\":\"hello\",\"token\":\"%s\"}\n", PAIR_TOKEN);
}

// Sends {"cmd":"set_app_device","app":...,"device":...} to the PC (switches the app's output)
bool sendSetAppDevice(const char* app, const char* device) {
  if (!pcPaired) return false;
  JsonDocument out;
  out["cmd"] = "set_app_device";
  out["app"] = app;
  out["device"] = device;
  serializeJson(out, Serial);
  Serial.println();
  return true;
}

// Volume changes are not sent immediately. They are summed per (device, app) and sent
// as one {"cmd":"batch","items":[...]} line BATCH_MS after the first change.
PendingVolume pendingVol[MAX_LINKS];
uint8_t pendingCount = 0;
bool batchArmed = false;
uint32_t flushAt = 0;

void queueEncoderVolume(int8_t enc, int32_t steps) {
  float delta = steps * VOLUME_STEP;
  for (uint8_t i = 0; i < MAX_LINKS; i++) {
    if (!links[i].used || links[i].encoder != enc) continue;

    PendingVolume* p = nullptr;
    for (uint8_t j = 0; j < pendingCount; j++) {
      if (strcmp(pendingVol[j].device, links[i].device) == 0 &&
          strcmp(pendingVol[j].app, links[i].app) == 0) {
        p = &pendingVol[j];
        break;
      }
    }
    if (!p) {
      if (pendingCount >= MAX_LINKS) continue;
      p = &pendingVol[pendingCount++];
      snprintf(p->device, NAME_LEN, "%s", links[i].device);
      snprintf(p->app, NAME_LEN, "%s", links[i].app);
      p->delta = 0;
    }
    p->delta += delta;
  }

  if (pendingCount > 0 && !batchArmed) {
    batchArmed = true;
    flushAt = millis() + BATCH_MS;
  }
}

void flushVolumeBatch() {
  batchArmed = false;
  if (pcPaired && pendingCount > 0) {
    JsonDocument out;
    out["cmd"] = "batch";
    JsonArray items = out["items"].to<JsonArray>();
    uint8_t sent = 0;
    for (uint8_t i = 0; i < pendingCount; i++) {
      // Skip changes that cancelled out inside the window
      if (pendingVol[i].delta > -0.0005f && pendingVol[i].delta < 0.0005f) continue;
      JsonObject item = items.add<JsonObject>();
      item["cmd"] = "set_app_volume";
      item["app"] = pendingVol[i].app;
      item["device"] = pendingVol[i].device;
      item["delta"] = pendingVol[i].delta;
      sent++;
    }
    if (sent > 0) {
      serializeJson(out, Serial);
      Serial.println();
    }
  }
  pendingCount = 0;
}

void handlePcLine(const char* line) {
  JsonDocument doc;
  if (deserializeJson(doc, line) != DeserializationError::Ok) return;  // not JSON, ignore

  const char* cmd  = doc["cmd"] | "";
  const char* type = doc["type"] | "";

  if (strcmp(cmd, "hello") == 0) {
    // The PC re-sends the full device list after every pairing, so start from empty
    deviceCount = 0;
    clearAutoLinks();                 // auto links are re-filled from the new state
    pcPaired = true;
    lastPcSeen = millis();
    sendHello();
    dirty = true;
  } else if (strcmp(cmd, "ping") == 0) {
    if (pcPaired) {
      lastPcSeen = millis();
      Serial.println("{\"type\":\"pong\"}");
    } else {
      Serial.println("{\"type\":\"unpaired\"}");
    }
  } else if (strcmp(type, "add") == 0 || strcmp(type, "remove") == 0 || strcmp(type, "label") == 0) {
    handleAudioUpdate(doc.as<JsonObjectConst>());
    autoDirty = true;
    dirty = true;
  } else if (strcmp(type, "priority") == 0) {
    loadNames(doc["apps"].as<JsonArrayConst>(), priorityApps, MAX_PRIORITY, priorityCount);
    autoDirty = true;
    char msg[40];
    snprintf(msg, sizeof(msg), "Priority list: %u apps", (unsigned)priorityCount);
    setMessage(msg);
  } else if (strcmp(cmd, "voice") == 0) {
    loadNames(doc["apps"].as<JsonArrayConst>(), voiceApps, MAX_VOICE, voiceCount);
    autoDirty = true;
  }
}

void pollPcLink() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') {
      pcRxLine[pcRxLen] = '\0';
      handlePcLine(pcRxLine);
      pcRxLen = 0;
    } else if (c != '\r') {
      if (pcRxLen < sizeof(pcRxLine) - 1) {
        pcRxLine[pcRxLen++] = c;
      } else {
        pcRxLen = 0;  // line too long: drop it
      }
    }
  }

  if (pcPaired && (millis() - lastPcSeen) > PC_TIMEOUT_MS) {
    // Link lost: drop any open menu and show the waiting screen until paired again
    pcPaired = false;
    screen = SCR_HOME;
    dirty = true;
  }
}

// ---------------- Input handling ----------------
void onEncoderTurn(uint8_t i, int32_t steps) {
  if (!pcPaired) return;   // waiting screen shows no controls
  touchInput();
  if (screen == SCR_HOME) {
    selEnc = i;
    queueEncoderVolume(i, steps);
    dirty = true;
  } else {
    // In the menus any encoder scrolls the list
    setCursor((int32_t)cursor + steps);
  }
}

void onEncoderPress(uint8_t i) {
  if (!pcPaired) return;
  touchInput();
  if (screen == SCR_HOME) openLinkDevices(i);
}

// Route menu: pick app -> pick target device, then switch the app's output
void applyRoute(const Device* target) {
  if (!sendSetAppDevice(routeApp, target->name)) {
    setMessage("PC not paired");
  } else {
    char msg[40];
    snprintf(msg, sizeof(msg), "%.14s -> %.20s", routeApp, target->name);
    setMessage(msg);
  }
  goHome();
}

void onButton(uint8_t b) {
  if (!pcPaired) return;
  touchInput();
  switch (screen) {
    case SCR_HOME:
      // Any button opens the route menu
      openRouteDevices();
      break;

    case SCR_LINK_DEVICES:
      if (b == BTN_UP)    setCursor((int32_t)cursor - 1);
      if (b == BTN_DOWN)  setCursor((int32_t)cursor + 1);
      if (b == BTN_LEFT)  goHome();
      if (b == BTN_ENTER && deviceCount > 0) linkDeviceToEncoder(&devices[cursor]);
      if (b == BTN_RIGHT && deviceCount > 0) {
        devCursorSaved = cursor;
        snprintf(browseDev, NAME_LEN, "%s", devices[cursor].name);
        screen = SCR_LINK_APPS;
        setCursor(0);
      }
      break;

    case SCR_LINK_APPS: {
      Device* d = findDevice(browseDev);
      if (b == BTN_UP)   setCursor((int32_t)cursor - 1);
      if (b == BTN_DOWN) setCursor((int32_t)cursor + 1);
      if (b == BTN_LEFT) {
        screen = SCR_LINK_DEVICES;
        setCursor(devCursorSaved);
      }
      if (b == BTN_ENTER && d && d->appCount > 0) linkAppToEncoder(d, d->apps[cursor]);
      break;
    }

    case SCR_ROUTE_DEVICES:
      if (b == BTN_UP)    setCursor((int32_t)cursor - 1);
      if (b == BTN_DOWN)  setCursor((int32_t)cursor + 1);
      if (b == BTN_LEFT)  goHome();
      if (b == BTN_RIGHT && deviceCount > 0) {
        devCursorSaved = cursor;
        snprintf(browseDev, NAME_LEN, "%s", devices[cursor].name);
        screen = SCR_ROUTE_APPS;
        setCursor(0);
      }
      break;

    case SCR_ROUTE_APPS: {
      Device* d = findDevice(browseDev);
      if (b == BTN_UP)   setCursor((int32_t)cursor - 1);
      if (b == BTN_DOWN) setCursor((int32_t)cursor + 1);
      if (b == BTN_LEFT) {
        screen = SCR_ROUTE_DEVICES;
        setCursor(devCursorSaved);
      }
      if (b == BTN_ENTER && d && d->appCount > 0) {
        snprintf(routeApp, NAME_LEN, "%s", d->apps[cursor]);
        appCursorSaved = cursor;
        screen = SCR_ROUTE_TARGET;
        setCursor(0);
      }
      break;
    }

    case SCR_ROUTE_TARGET:
      if (b == BTN_UP)   setCursor((int32_t)cursor - 1);
      if (b == BTN_DOWN) setCursor((int32_t)cursor + 1);
      if (b == BTN_LEFT) {
        screen = SCR_ROUTE_APPS;
        setCursor(appCursorSaved);
      }
      if (b == BTN_ENTER && deviceCount > 0) applyRoute(&devices[cursor]);
      break;
  }
  dirty = true;
}

void pollEncoders() {
  for (uint8_t i = 0; i < ENC_COUNT; i++) {
    int32_t steps;
    portENTER_CRITICAL(&encMux);
    steps = encRaw[i] / TRANSITIONS_PER_DETENT;
    encRaw[i] -= steps * TRANSITIONS_PER_DETENT;
    portEXIT_CRITICAL(&encMux);

    if (steps != 0) onEncoderTurn(i, steps);
  }
}

void pollEncoderButtons() {
  for (uint8_t i = 0; i < ENC_COUNT; i++) {
    if (updateDebounce(encSw[i]) > 0) onEncoderPress(i);  // press only
  }
}

void pollButtons() {
  for (uint8_t i = 0; i < BTN_COUNT; i++) {
    if (updateDebounce(btn[i]) > 0) onButton(i);          // press only
  }
}

// ---------------- OLED drawing ----------------
// Row 0..4 -> baselines y = 11, 23, 35, 47, 59. Selected rows are drawn inverted.
void drawRow(uint8_t row, const char* text, bool selected) {
  int y = 11 + 12 * row;
  if (selected) {
    u8g2.setDrawColor(1);
    u8g2.drawBox(0, y - 9, 128, 11);
    u8g2.setDrawColor(0);
  }
  u8g2.drawStr(2, y, text);
  u8g2.setDrawColor(1);
}

// Text centred horizontally on the 128 px wide screen
void drawCentered(uint8_t y, const char* text) {
  int x = (128 - u8g2.getStrWidth(text)) / 2;
  u8g2.drawStr(x < 0 ? 0 : x, y, text);
}

// Shown instead of everything else while no PC is paired (no encoder rows)
void drawWaiting() {
  drawCentered(22, "No PC connected");
  drawCentered(40, "Start PCprogram.py");
  drawCentered(56, "Waiting to pair...");
}

void drawHome() {
  // A message takes over the whole screen for MESSAGE_MS, so it never fights the encoder rows
  if (msgActive) {
    drawCentered(36, msgText);
    return;
  }

  char txt[32];
  for (uint8_t i = 0; i < ENC_COUNT; i++) {
    uint8_t count = countLinks(i);
    const Link* first = firstLink(i);
    if (!first) {
      snprintf(txt, sizeof(txt), "E%u  --", (unsigned)i);
    } else if (count == 1) {
      snprintf(txt, sizeof(txt), "E%u %.17s", (unsigned)i, labelOf(first->device, first->app));
    } else {
      snprintf(txt, sizeof(txt), "E%u %.12s +%u", (unsigned)i, labelOf(first->device, first->app), (unsigned)(count - 1));
    }
    drawRow(i, txt, i == selEnc);
  }
}

void drawMenu() {
  char txt[32];

  // Title row
  if (msgActive) {
    snprintf(txt, sizeof(txt), "%s", msgText);
  } else {
    switch (screen) {
      case SCR_LINK_DEVICES:  snprintf(txt, sizeof(txt), "Link -> E%u", (unsigned)menuEnc); break;
      case SCR_LINK_APPS:     snprintf(txt, sizeof(txt), "E%u: %.16s", (unsigned)menuEnc, browseDev); break;
      case SCR_ROUTE_DEVICES: snprintf(txt, sizeof(txt), "Route: devices"); break;
      case SCR_ROUTE_APPS:    snprintf(txt, sizeof(txt), "Route: %.14s", browseDev); break;
      case SCR_ROUTE_TARGET:  snprintf(txt, sizeof(txt), "Move %.16s to:", labelOf(browseDev, routeApp)); break;
      default:                txt[0] = '\0'; break;
    }
  }
  u8g2.drawStr(2, 11, txt);

  uint8_t len = listLength();
  bool isDeviceList = (screen == SCR_LINK_DEVICES || screen == SCR_ROUTE_DEVICES || screen == SCR_ROUTE_TARGET);
  if (len == 0) {
    u8g2.drawStr(2, 23, isDeviceList ? "(no devices)" : "(no apps)");
    return;
  }

  // Show a window of 4 rows that keeps the cursor visible
  uint8_t top = cursor < 4 ? 0 : cursor - 3;
  Device* d = isDeviceList ? nullptr : findDevice(browseDev);

  for (uint8_t k = 0; k < 4; k++) {
    uint8_t idx = top + k;
    if (idx >= len) break;

    if (isDeviceList) {
      snprintf(txt, sizeof(txt), "%.20s", devices[idx].name);
    } else if (screen == SCR_LINK_APPS) {
      // Show which encoder already owns the app
      const char* app = d->apps[idx];
      int8_t owner = ownerOf(browseDev, app);
      if (owner >= 0) snprintf(txt, sizeof(txt), "%.16s E%u", d->labels[idx], (unsigned)owner);
      else            snprintf(txt, sizeof(txt), "%.20s", d->labels[idx]);
    } else {
      snprintf(txt, sizeof(txt), "%.20s", d->labels[idx]);
    }
    drawRow(k + 1, txt, idx == cursor);
  }
}

void drawScreen() {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_6x12_tf);

  if (!pcPaired)                drawWaiting();
  else if (screen == SCR_HOME) drawHome();
  else                         drawMenu();

  u8g2.sendBuffer();
  dirty = false;
}

// ---------------- Setup / loop ----------------
void setup() {
  // The PC sends a large burst after pairing, and the OLED update blocks the loop for ~100 ms.
  // The default 256-byte RX buffer overflows during that time and lines get lost, so enlarge it.
  Serial.setRxBufferSize(4096);
  Serial.begin(115200);

  Wire.begin(OLED_SDA, OLED_SCL);
  delay(200);
  u8g2.setBusClock(100000);
  u8g2.begin();
  u8g2.setContrast(255);

  for (uint8_t i = 0; i < ENC_COUNT; i++) {
    pinMode(encPinA[i], encPinA[i] >= 34 ? INPUT : INPUT_PULLUP);
    pinMode(encPinB[i], encPinB[i] >= 34 ? INPUT : INPUT_PULLUP);
    pinMode(encPinSW[i], INPUT_PULLUP);

    encPrev[i] = (digitalRead(encPinA[i]) << 1) | digitalRead(encPinB[i]);
    encRaw[i] = 0;

    encSw[i].pin = encPinSW[i];
    encSw[i].stable = false;
    encSw[i].lastRaw = false;
    encSw[i].lastChange = 0;
  }

  for (uint8_t i = 0; i < BTN_COUNT; i++) {
    pinMode(btnPin[i], INPUT_PULLUP);
    btn[i].pin = btnPin[i];
    btn[i].stable = false;
    btn[i].lastRaw = false;
    btn[i].lastChange = 0;
  }

  for (uint8_t i = 0; i < ENC_COUNT; i++) {
    attachInterrupt(digitalPinToInterrupt(encPinA[i]), encIsr[i], CHANGE);
    attachInterrupt(digitalPinToInterrupt(encPinB[i]), encIsr[i], CHANGE);
  }

  touchInput();
  drawScreen();
}

void loop() {
  pollPcLink();

  if (autoDirty) {
    autoDirty = false;
    autoFill();
    dirty = true;
  }

  pollEncoders();
  pollEncoderButtons();
  pollButtons();

  if (batchArmed && (int32_t)(millis() - flushAt) >= 0) {
    flushVolumeBatch();
  }

  // Menus return to home after MENU_TIMEOUT_MS without any input
  if (screen != SCR_HOME && (millis() - lastInputMs) > MENU_TIMEOUT_MS) {
    goHome();
  }

  if (msgActive && (int32_t)(millis() - msgUntil) >= 0) {
    msgActive = false;
    dirty = true;
  }

  if (dirty) {
    drawScreen();
  }
}
