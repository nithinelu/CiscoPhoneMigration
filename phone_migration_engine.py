"""CiscoPhoneMigration engine: Cisco 7800/8800 Enterprise <-> MPP firmware conversion.

Copyright (c) 2026 Nithin Eluvathingal. GNU General Public License v3.0 (GPL-3.0) - see LICENSE.

Stdlib only.  Contains:
  * stores for firmware loads, migration licenses and the phone inventory
  * generators for the Enterprise SEP<MAC>.cnf.xml and the MPP flat-profile XML
  * a virtual file system that answers phone requests (generated files, licenses,
    firmware, extra files you drop in data/extra)
  * TFTP (RRQ, blksize/tsize/timeout, block roll-over), HTTP and DHCP servers

Conversion facts used (Cisco guide c07-742786, Dec 2024):
  E2M: phone on Enterprise 14.2.1SR1+, load name set to the MPP transition load
       (e.g. sip88xx.12-0-3MPP0001-87), license file <MAC-UPPER>.lic on TFTP.
  M2E: MPP "Upgrade Rule" -> Enterprise .loads (14.2.1SR1+), "Transition Load
       Authorization Rule" -> .../$MAU_M2E.lic, license file <MAC>_M2E.lic.
"""
from __future__ import annotations

import http.server
import io
import ipaddress
import json
import os
import queue
import re
import shutil
import socket
import socketserver
import struct
import threading
import time
import urllib.parse
import urllib.request
import base64
import zipfile

APP_NAME = "CiscoPhoneMigration"
APP_VERSION = "1.0.1"
AUTHOR = "Nithin Eluvathingal"

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "data")
FW_DIR = os.path.join(DATA_DIR, "firmware")
LIC_DIR = os.path.join(DATA_DIR, "licenses")
EXTRA_DIR = os.path.join(DATA_DIR, "extra")
TPL_DIR = os.path.join(DATA_DIR, "templates")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
PHONES_FILE = os.path.join(DATA_DIR, "phones.json")
LEASES_FILE = os.path.join(DATA_DIR, "leases.json")

E2M, M2E = "E2M", "M2E"

# model -> load family (prefix of the .loads file name)
MODEL_FAMILY = {
    "7811": "sip78xx", "7821": "sip78xx", "7841": "sip78xx", "7861": "sip78xx",
    "7832": "sip7832",
    "8811": "sip88xx", "8841": "sip88xx", "8851": "sip88xx", "8861": "sip88xx",
    "8832": "sip8832",
    "8845": "sip8845_65", "8865": "sip8845_65",
}
FAMILIES = ["sip78xx", "sip7832", "sip88xx", "sip8832", "sip8845_65"]
NOT_ELIGIBLE = {"8821", "8831"}

# Cisco reference loads (used when no matching file has been imported yet)
DEFAULT_MPP_LOADS = {
    "sip78xx": "sip78xx.12-0-3MPP0001-87",
    "sip7832": "sip7832.12-0-3MPP0001-87",
    "sip88xx": "sip88xx.12-0-3MPP0001-87",
    "sip8832": "sip8832.12-0-3MPP0101-92",
    "sip8845_65": "sip8845_65.12-0-3MPP0001-87",
}
DEFAULT_ENT_LOADS = {f: f"{f}.14-2-1-0101-26" for f in FAMILIES}

DEFAULT_SETTINGS = {
    "server_ip": "",
    "tftp_enabled": True, "tftp_port": 69,
    "http_enabled": True, "http_port": 80,
    "dhcp_enabled": False,
    "pool_start": "", "pool_end": "", "netmask": "255.255.255.0",
    "gateway": "", "dns": "", "domain": "", "lease_time": 3600,
    "opt66": "", "opt150": "", "opt160": "", "opt159": "",
    "opt_auto": True,          # fill 66/150/160 from server_ip automatically
    "cisco_only": True,        # answer DHCP only for Cisco phones / known MACs
    "default_direction": E2M,
    "auto_add_unknown": True,
    "mpp_fw_scheme": "tftp",   # how MPP phones fetch Enterprise loads: tftp|http
    "load_override": {},       # "sip88xx|MPP" -> load name
    "phone_user": "admin",
}

ENT_TEMPLATE_DEFAULT = """<?xml version="1.0" encoding="UTF-8"?>
<!-- {APP}: Enterprise config for SEP{MAC} ({MODEL}) - direction {DIRECTION} -->
<device>
  <fullConfig>true</fullConfig>
  <deviceProtocol>SIP</deviceProtocol>
  <devicePool>
    <callManagerGroup>
      <tftpDefault>true</tftpDefault>
      <members></members>
    </callManagerGroup>
  </devicePool>
  <loadInformation>{LOAD}</loadInformation>
  <vendorConfig>
    <webAccess>0</webAccess>
    <sshAccess>0</sshAccess>
  </vendorConfig>
  <commonProfile>
    <phonePassword></phonePassword>
  </commonProfile>
</device>
"""

MPP_TEMPLATE_DEFAULT = """<?xml version="1.0" encoding="UTF-8"?>
<!-- {APP}: MPP profile for {MAC} ({MODEL}) - direction {DIRECTION} -->
<!-- Unknown parameter names are ignored by MPP phones, so both spellings
     of the transition rule are sent. Use "Detect tag names" to check yours. -->
<flat-profile>
  <Provision_Enable ua="na">Yes</Provision_Enable>
  <Resync_On_Reset ua="na">Yes</Resync_On_Reset>
  <Upgrade_Enable ua="na">Yes</Upgrade_Enable>
  <Upgrade_Error_Retry_Delay ua="na">300</Upgrade_Error_Retry_Delay>
  <Upgrade_Rule ua="na">{FW_URL}</Upgrade_Rule>
  <Transition_Load_Authorization_Rule ua="na">{LICENSE_URL}</Transition_Load_Authorization_Rule>
  <Transition_Authorization_Rule ua="na">{LICENSE_URL}</Transition_Authorization_Rule>
</flat-profile>
"""


# ----------------------------------------------------------------- helpers
def ensure_dirs():
    for d in (DATA_DIR, FW_DIR, EXTRA_DIR, TPL_DIR,
              os.path.join(LIC_DIR, E2M), os.path.join(LIC_DIR, M2E)):
        os.makedirs(d, exist_ok=True)


def norm_mac(text) -> str | None:
    if not text:
        return None
    h = re.sub(r"[^0-9A-Fa-f]", "", str(text))
    if text and str(text).upper().startswith("SEP"):
        h = re.sub(r"[^0-9A-Fa-f]", "", str(text)[3:])
    return h.upper() if len(h) == 12 else None


def find_mac(text) -> str | None:
    m = re.search(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{12})(?![0-9A-Fa-f])", text or "")
    return m.group(1).upper() if m else None


def model_from_text(text) -> str:
    for m in re.findall(r"(78\d\d|88\d\d)", text or ""):
        if m in MODEL_FAMILY or m in NOT_ELIGIBLE:
            return m
    return ""


def local_ipv4s() -> list[str]:
    ips = set()
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            ips.add(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ----------------------------------------------------------------- firmware
class FirmwareStore:
    def __init__(self, folder=FW_DIR):
        self.folder = folder
        self._index = {}
        self.rescan()

    def rescan(self):
        idx = {}
        for root, _dirs, files in os.walk(self.folder):
            for fn in files:
                idx.setdefault(fn.lower(), os.path.join(root, fn))
        self._index = idx

    def path_for(self, filename: str) -> str | None:
        return self._index.get(os.path.basename(filename).lower())

    def loads(self) -> list[dict]:
        out = []
        for key, path in self._index.items():
            if not key.endswith(".loads"):
                continue
            name = os.path.basename(path)[:-6]
            fam = name.split(".")[0].lower()
            kind = "MPP" if re.search(r"MPP|3PCC", name, re.I) else "Enterprise"
            out.append({"name": name, "family": fam, "kind": kind,
                        "size": os.path.getsize(path), "path": path,
                        "complete": self.components_ok(path)})
        return sorted(out, key=lambda d: (d["family"], d["kind"], d["name"]))

    def components_ok(self, loads_path) -> tuple[int, int]:
        """(found, referenced) for the component files listed in a .loads file."""
        try:
            with open(loads_path, "rb") as f:
                txt = f.read(65536).decode("latin-1")
        except OSError:
            return (0, 0)
        refs = set(re.findall(r"([A-Za-z0-9_.\-]+\.(?:sbn|zz|sgn|bin|img|pkg|sig|tar|lic))", txt))
        refs.discard(os.path.basename(loads_path))
        found = sum(1 for r in refs if r.lower() in self._index)
        return (found, len(refs))

    def pick(self, family: str, kind: str, overrides: dict) -> tuple[str, bool]:
        """Return (load name, present_on_disk). kind = 'MPP' | 'Enterprise'."""
        ov = overrides.get(f"{family}|{kind}")
        names = {d["name"] for d in self.loads()}
        if ov:
            return ov, ov in names
        cands = [d["name"] for d in self.loads()
                 if d["family"] == family and d["kind"] == kind]
        if cands:
            return sorted(cands)[-1], True
        dflt = (DEFAULT_MPP_LOADS if kind == "MPP" else DEFAULT_ENT_LOADS).get(family, "")
        return dflt, False

    def import_files(self, paths) -> list[str]:
        """Import .zip bundles (extracted flat) or loose files. Returns file names added."""
        added = []
        for p in paths:
            if zipfile.is_zipfile(p):
                with zipfile.ZipFile(p) as z:
                    for info in z.infolist():
                        if info.is_dir():
                            continue
                        name = os.path.basename(info.filename.replace("\\", "/"))
                        if not name or name.startswith("."):
                            continue
                        if name.lower().endswith(".zip"):
                            # nested zip (some Cisco bundles) -> extract it too
                            tmp = os.path.join(self.folder, name)
                            with z.open(info) as src, open(tmp, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            added += self.import_files([tmp])
                            os.remove(tmp)
                            continue
                        dest = os.path.join(self.folder, name)
                        with z.open(info) as src, open(dest, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        added.append(name)
            else:
                name = os.path.basename(p)
                shutil.copy2(p, os.path.join(self.folder, name))
                added.append(name)
        self.rescan()
        return added


# ----------------------------------------------------------------- licenses
class LicenseStore:
    """Licenses are stored as data/licenses/<E2M|M2E>/<MAC>.lic"""

    def __init__(self, folder=LIC_DIR):
        self.folder = folder

    def path(self, mac, direction) -> str | None:
        p = os.path.join(self.folder, direction, f"{mac}.lic")
        return p if os.path.isfile(p) else None

    def all(self) -> list[dict]:
        out = []
        for d in (E2M, M2E):
            folder = os.path.join(self.folder, d)
            for fn in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
                mac = find_mac(fn)
                if mac:
                    p = os.path.join(folder, fn)
                    out.append({"mac": mac, "direction": d, "path": p,
                                "size": os.path.getsize(p),
                                "mtime": os.path.getmtime(p)})
        return out

    @staticmethod
    def _direction_from_name(name, default):
        u = name.upper()
        if "M2E" in u:
            return M2E
        if "E2M" in u:
            return E2M
        return default

    def import_files(self, paths, default_direction) -> list[tuple[str, str]]:
        """Accepts .lic files or zips of them. Returns [(mac, direction)]."""
        added = []

        def store(name, data):
            mac = find_mac(name)
            if not mac:
                return
            d = self._direction_from_name(name, default_direction)
            with open(os.path.join(self.folder, d, f"{mac}.lic"), "wb") as f:
                f.write(data)
            added.append((mac, d))

        for p in paths:
            if zipfile.is_zipfile(p):
                with zipfile.ZipFile(p) as z:
                    for info in z.infolist():
                        if info.is_dir():
                            continue
                        name = os.path.basename(info.filename.replace("\\", "/"))
                        if name.lower().endswith(".zip"):
                            inner = zipfile.ZipFile(io.BytesIO(z.read(info)))
                            for i2 in inner.infolist():
                                if not i2.is_dir():
                                    store(os.path.basename(i2.filename), inner.read(i2))
                        else:
                            store(name, z.read(info))
            else:
                with open(p, "rb") as f:
                    store(os.path.basename(p), f.read())
        return added

    def remove(self, mac, direction):
        p = self.path(mac, direction)
        if p:
            os.remove(p)


# ----------------------------------------------------------------- engine
class CiscoPhoneMigrationEngine:
    def __init__(self):
        ensure_dirs()
        self.settings = dict(DEFAULT_SETTINGS)
        self.settings.update(load_json(SETTINGS_FILE, {}))
        if not self.settings["server_ip"]:
            ips = local_ipv4s()
            self.settings["server_ip"] = ips[0] if ips else ""
        self.firmware = FirmwareStore()
        self.licenses = LicenseStore()
        self.phones: dict[str, dict] = load_json(PHONES_FILE, {})
        self.leases: dict[str, dict] = load_json(LEASES_FILE, {})  # mac -> {ip, expires, vendor}
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.lock = threading.RLock()
        self.tftp = self.http = self.dhcp = None
        self._write_default_templates()

    # ---------------- persistence / events
    def emit(self, kind, msg, **data):
        self.events.put((time.time(), kind, msg, data))

    def save_settings(self):
        save_json(SETTINGS_FILE, self.settings)

    def save_phones(self):
        with self.lock:
            save_json(PHONES_FILE, self.phones)

    def save_leases(self):
        with self.lock:
            save_json(LEASES_FILE, self.leases)

    # ---------------- templates
    def _write_default_templates(self):
        for name, text in (("enterprise_cnf.xml", ENT_TEMPLATE_DEFAULT),
                           ("mpp_profile.xml", MPP_TEMPLATE_DEFAULT)):
            p = os.path.join(TPL_DIR, name)
            if not os.path.isfile(p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)

    def template(self, name) -> str:
        with open(os.path.join(TPL_DIR, name), "r", encoding="utf-8") as f:
            return f.read()

    def set_template(self, name, text):
        with open(os.path.join(TPL_DIR, name), "w", encoding="utf-8") as f:
            f.write(text)

    def reset_template(self, name):
        self.set_template(name, ENT_TEMPLATE_DEFAULT if name.startswith("enterprise")
                          else MPP_TEMPLATE_DEFAULT)

    # ---------------- phones
    def add_phone(self, mac, model="", direction=None, notes="", save=True) -> dict:
        mac = norm_mac(mac)
        if not mac:
            raise ValueError("MAC address must have 12 hex digits")
        with self.lock:
            ph = self.phones.get(mac) or {"mac": mac, "model": "", "direction":
                                           direction or self.settings["default_direction"],
                                           "ip": "", "status": "Waiting", "last_file": "",
                                           "updated": "", "notes": ""}
            if model:
                ph["model"] = model
            if direction:
                ph["direction"] = direction
            if notes:
                ph["notes"] = notes
            self.phones[mac] = ph
        if save:
            self.save_phones()
        return ph

    def remove_phone(self, mac):
        with self.lock:
            self.phones.pop(mac, None)
        self.save_phones()

    def update_phone(self, mac, **kw):
        with self.lock:
            ph = self.phones.get(mac)
            if not ph:
                return
            ph.update({k: v for k, v in kw.items() if v is not None})
            ph["updated"] = time.strftime("%H:%M:%S")
        self.emit("phone", "", mac=mac)

    def mac_for_ip(self, ip) -> str | None:
        with self.lock:
            for mac, ph in self.phones.items():
                if ph.get("ip") == ip:
                    return mac
            for mac, le in self.leases.items():
                if le.get("ip") == ip:
                    return mac
        return None

    def family_of(self, ph) -> str:
        return MODEL_FAMILY.get(ph.get("model", ""), "")

    def target_load(self, ph) -> tuple[str, bool]:
        """Load the phone should end up downloading for its direction."""
        fam = self.family_of(ph)
        if not fam:
            return "", False
        kind = "MPP" if ph.get("direction") == E2M else "Enterprise"
        return self.firmware.pick(fam, kind, self.settings.get("load_override", {}))

    def license_path(self, ph) -> str | None:
        return self.licenses.path(ph["mac"], ph.get("direction", E2M))

    def readiness(self, ph) -> list[str]:
        """List of problems that would stop the conversion."""
        issues = []
        if ph.get("model") in NOT_ELIGIBLE:
            issues.append(f"{ph['model']} is not eligible for conversion")
        elif not self.family_of(ph):
            issues.append("model unknown")
        load, present = self.target_load(ph)
        if self.family_of(ph) and not present:
            issues.append(f"firmware {load or '?'} not imported")
        if not self.license_path(ph):
            if ph.get("direction") == M2E:
                issues.append("no M2E license (not needed if phone was converted from Enterprise on MPP 11.3.5+)")
            else:
                issues.append("no E2M license")
        return issues

    # ---------------- URLs / generators
    @property
    def server_ip(self):
        return self.settings.get("server_ip") or "0.0.0.0"

    def http_base(self):
        port = int(self.settings.get("http_port", 80))
        return f"http://{self.server_ip}" + ("" if port == 80 else f":{port}")

    def tftp_base(self):
        port = int(self.settings.get("tftp_port", 69))
        return f"tftp://{self.server_ip}" + ("" if port == 69 else f":{port}")

    def file_url(self, filename, scheme=None):
        scheme = scheme or self.settings.get("mpp_fw_scheme", "tftp")
        base = self.http_base() if scheme == "http" else self.tftp_base()
        return f"{base}/{filename}"

    def profile_url(self, mac=None):
        return f"{self.http_base()}/mpp/{mac or '$MA'}.xml"

    def _fill(self, tpl, ph, load):
        mac = ph.get("mac", "")
        vals = {
            "APP": APP_NAME, "MAC": mac, "MODEL": ph.get("model", "") or "?",
            "DIRECTION": ph.get("direction", ""), "LOAD": load,
            "SERVER": self.server_ip, "HTTP_BASE": self.http_base(),
            "TFTP_BASE": self.tftp_base(),
            "FW_URL": self.file_url(f"{load}.loads") if load else "",
            "LICENSE_URL": self.file_url("$MAU_M2E.lic"),
            "LICENSE_URL_E2M": self.file_url("$MAU.lic"),
            "PROFILE_URL": self.profile_url(mac or None),
        }
        out = tpl
        for k, v in vals.items():
            out = out.replace("{" + k + "}", v)
        return out

    def gen_enterprise_cnf(self, ph) -> str:
        if ph.get("direction") == E2M:
            load, _ = self.target_load(ph)
        else:   # already converted to Enterprise: keep the Enterprise load
            fam = self.family_of(ph)
            load = self.firmware.pick(fam, "Enterprise", self.settings.get("load_override", {}))[0] if fam else ""
        return self._fill(self.template("enterprise_cnf.xml"), ph, load)

    def gen_mpp_profile(self, ph) -> str:
        # E2M phones asking for an MPP profile are already converted: no upgrade rule
        load = self.target_load(ph)[0] if ph.get("direction") == M2E else ""
        txt = self._fill(self.template("mpp_profile.xml"), ph, load)
        if not load:   # never send an empty upgrade rule pointing nowhere
            txt = re.sub(r"\s*<Upgrade_Rule[^>]*>\s*</Upgrade_Rule>", "", txt)
        return txt

    def export_generated(self, folder) -> int:
        n = 0
        os.makedirs(os.path.join(folder, "mpp"), exist_ok=True)
        for ph in list(self.phones.values()):
            with open(os.path.join(folder, f"SEP{ph['mac']}.cnf.xml"), "w", encoding="utf-8") as f:
                f.write(self.gen_enterprise_cnf(ph))
            with open(os.path.join(folder, "mpp", f"{ph['mac'].lower()}.xml"), "w", encoding="utf-8") as f:
                f.write(self.gen_mpp_profile(ph))
            lp = self.license_path(ph)
            if lp:
                name = f"{ph['mac']}.lic" if ph["direction"] == E2M else f"{ph['mac']}_M2E.lic"
                shutil.copy2(lp, os.path.join(folder, name))
            n += 1
        return n

    # ---------------- virtual file system
    def resolve(self, raw_name: str, client_ip: str, proto: str):
        """Return (kind, bytes|path) or None. kind in cnf, profile, license, firmware, extra."""
        name = urllib.parse.unquote(raw_name or "").replace("\\", "/").split("?")[0]
        name = name.lstrip("/")
        base = os.path.basename(name)
        low = base.lower()
        mac_ip = self.mac_for_ip(client_ip)

        # 1. licenses: <MAC>.lic, <MAC>_M2E.lic, <MAC>_E2M.lic (any case)
        m = re.fullmatch(r"([0-9a-f]{12})(_m2e|_e2m)?\.lic", low)
        if m:
            mac = m.group(1).upper()
            if m.group(2) == "_m2e":
                order = [M2E, E2M]
            elif m.group(2) == "_e2m":
                order = [E2M, M2E]
            else:
                d = self.phones.get(mac, {}).get("direction", E2M)
                order = [d, M2E if d == E2M else E2M]
            for d in order:
                p = self.licenses.path(mac, d)
                if p:
                    self._track(mac, client_ip, base, f"License served ({d})")
                    return ("license", p)
            self._track(mac, client_ip, base, "License MISSING")
            return None

        # 2. Enterprise per-device config
        m = re.fullmatch(r"sep([0-9a-f]{12})\.cnf\.xml", low)
        if m:
            mac = m.group(1).upper()
            ph = self._ensure_phone(mac, client_ip, "Enterprise")
            if not ph:
                return None
            if ph["direction"] == M2E:
                self._track(mac, client_ip, base, "Running Enterprise - converted")
            else:
                self._track(mac, client_ip, base, "Enterprise config sent (MPP load)")
            return ("cnf", self.gen_enterprise_cnf(ph).encode("utf-8"))

        # 3. MPP profiles: mpp/<mac>.xml, <mac>.xml/.cfg, spa<psn>.cfg, <psn>.xml, cp-xxxx-3pcc.xml
        is_profile = (name.lower().startswith("mpp/") or
                      re.fullmatch(r"(spa)?[0-9a-f]{12}\.(xml|cfg)", low) or
                      re.fullmatch(r"(spa|cp-?)?(78|88)\d\d[a-z0-9\-]*\.(xml|cfg)", low))
        if is_profile:
            mac = find_mac(base) or mac_ip
            if not mac:
                self.emit("vfs", f"{proto} {client_ip}: MPP profile {base} asked but phone MAC unknown "
                                 f"(use DHCP here or add the phone with its IP)")
                return None
            ph = self._ensure_phone(mac, client_ip, "MPP", model_hint=model_from_text(base))
            if not ph:
                return None
            if ph["direction"] == E2M:
                self._track(mac, client_ip, base, "Running MPP - converted")
            else:
                self._track(mac, client_ip, base, "MPP profile sent (upgrade rule)")
            return ("profile", self.gen_mpp_profile(ph).encode("utf-8"))

        # 4. firmware
        p = self.firmware.path_for(base)
        if p:
            if mac_ip:
                st = "Firmware: " + base if low.endswith(".loads") else "Downloading " + base
                self._track(mac_ip, client_ip, base, st)
            return ("firmware", p)

        # 5. extra files the user dropped in data/extra (custom XML, ringtones, ...)
        p = os.path.normpath(os.path.join(EXTRA_DIR, name))
        if p.startswith(os.path.normpath(EXTRA_DIR) + os.sep) and os.path.isfile(p):
            return ("extra", p)
        for fn in os.listdir(EXTRA_DIR):
            if fn.lower() == low and os.path.isfile(os.path.join(EXTRA_DIR, fn)):
                return ("extra", os.path.join(EXTRA_DIR, fn))
        return None

    def _ensure_phone(self, mac, client_ip, running, model_hint=""):
        with self.lock:
            ph = self.phones.get(mac)
        if not ph:
            if not self.settings.get("auto_add_unknown", True):
                self.emit("vfs", f"{client_ip}: {mac} not in inventory - ignored (auto-add is off)")
                return None
            vendor = self.leases.get(mac, {}).get("vendor", "")
            model = model_from_text(vendor) or model_hint
            # a phone asking for a SEP file runs Enterprise -> E2M; an MPP profile -> M2E
            ph = self.add_phone(mac, model=model, direction=E2M if running == "Enterprise" else M2E)
            self.emit("vfs", f"Auto-added {mac} ({model or 'model ?'}) as {ph['direction']}")
        if client_ip and not ph.get("ip"):
            ph["ip"] = client_ip
        return ph

    def _track(self, mac, ip, filename, status):
        if mac in self.phones:
            self.update_phone(mac, ip=ip or None, status=status, last_file=filename)

    # ---------------- servers
    def start_servers(self):
        errors = []
        if self.settings.get("tftp_enabled") and not self.tftp:
            try:
                self.tftp = TFTPServer(self, self.server_ip, int(self.settings["tftp_port"]))
                self.tftp.start()
            except OSError as e:
                self.tftp = None
                errors.append(f"TFTP: {e}")
        if self.settings.get("http_enabled") and not self.http:
            try:
                self.http = HTTPFileServer(self, self.server_ip, int(self.settings["http_port"]))
                self.http.start()
            except OSError as e:
                self.http = None
                errors.append(f"HTTP: {e}")
        if self.settings.get("dhcp_enabled") and not self.dhcp:
            try:
                self.dhcp = DHCPServer(self)
                self.dhcp.start()
            except (OSError, ValueError) as e:
                self.dhcp = None
                errors.append(f"DHCP: {e}")
        for e in errors:
            self.emit("error", e)
        return errors

    def stop_servers(self):
        for attr in ("tftp", "http", "dhcp"):
            srv = getattr(self, attr)
            if srv:
                srv.stop()
                setattr(self, attr, None)
        self.emit("info", "All servers stopped")

    def running(self):
        return {"TFTP": bool(self.tftp), "HTTP": bool(self.http), "DHCP": bool(self.dhcp)}

    # ---------------- DHCP option values
    def dhcp_options_effective(self):
        s = self.settings
        ip = self.server_ip
        if s.get("opt_auto", True):
            return {"66": ip, "150": ip, "160": self.profile_url(), "159": s.get("opt159", "")}
        return {k: s.get(f"opt{k}", "") for k in ("66", "150", "160", "159")}

    # ---------------- push actions to MPP phones (web UI endpoints)
    def _phone_get(self, ip, path, user, password, timeout=8):
        url = f"http://{ip}{path}"
        req = urllib.request.Request(url)
        if password:
            tok = base64.b64encode(f"{user}:{password}".encode()).decode()
            req.add_header("Authorization", "Basic " + tok)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()

    def push_resync(self, ph, password=""):
        url = self.profile_url(ph["mac"].lower())
        st, _ = self._phone_get(ph["ip"], "/admin/resync?" + url,
                                self.settings.get("phone_user", "admin"), password)
        self.update_phone(ph["mac"], status="Resync pushed")
        return f"HTTP {st}: resync -> {url}"

    def push_upgrade(self, ph, password=""):
        load, _ = self.target_load(ph)
        if not load:
            raise ValueError("no target load for this phone (model unknown?)")
        url = self.file_url(f"{load}.loads")
        st, _ = self._phone_get(ph["ip"], "/admin/upgrade?" + url,
                                self.settings.get("phone_user", "admin"), password)
        self.update_phone(ph["mac"], status="Upgrade pushed")
        return f"HTTP {st}: upgrade -> {url}"

    def detect_tags(self, ip, password="") -> list[str]:
        """Fetch the phone's config and list provisioning parameter names that
        mention Transition / Upgrade / Profile, so the template can be checked."""
        found = set()
        user = self.settings.get("phone_user", "admin")
        for path in ("/admin/cfg.xml", "/admin/config.xml", "/admin/spacfg.xml", "/admin/advanced"):
            try:
                _st, body = self._phone_get(ip, path, user, password)
            except Exception:
                continue
            txt = body.decode("utf-8", "replace")
            for tag in re.findall(r"<([A-Za-z_]+(?:Transition|Upgrade|Profile)[A-Za-z_]*)", txt):
                found.add(tag)
            for lab in re.findall(r">\s*((?:Transition|Upgrade)[A-Za-z ]{3,40}?)\s*:?\s*<", txt):
                found.add(lab.strip().replace(" ", "_") + "  (web label)")
            if found:
                break
        return sorted(found)


# ----------------------------------------------------------------- TFTP
class TFTPServer:
    OP_RRQ, OP_WRQ, OP_DATA, OP_ACK, OP_ERROR, OP_OACK = 1, 2, 3, 4, 5, 6

    def __init__(self, engine: CiscoPhoneMigrationEngine, ip, port=69):
        self.engine, self.ip, self.port = engine, ip, port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((ip, port))
        self.sock.settimeout(0.5)
        self._stop = threading.Event()
        self.active = 0

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="tftp").start()
        self.engine.emit("info", f"TFTP listening on {self.ip}:{self.port}")

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _loop(self):
        while not self._stop.is_set():
            try:
                pkt, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue   # Windows ICMP port-unreachable resets
            if len(pkt) < 4:
                continue
            op = struct.unpack("!H", pkt[:2])[0]
            if op == self.OP_RRQ:
                threading.Thread(target=self._serve, args=(pkt, addr), daemon=True).start()
            elif op == self.OP_WRQ:
                self.sock.sendto(self._err(2, "Read only server"), addr)

    @staticmethod
    def _err(code, msg):
        return struct.pack("!HH", 5, code) + msg.encode() + b"\0"

    def _serve(self, pkt, addr):
        parts = pkt[2:].split(b"\0")
        if len(parts) < 2:
            return
        fname = parts[0].decode("latin-1")
        opts = {}
        rest = parts[2:]
        for i in range(0, len(rest) - 1, 2):
            if rest[i]:
                opts[rest[i].decode("latin-1").lower()] = rest[i + 1].decode("latin-1")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((self.ip, 0))
            res = self.engine.resolve(fname, addr[0], "TFTP")
            if not res:
                sock.sendto(self._err(1, "File not found"), addr)
                self.engine.emit("tftp", f"TFTP {addr[0]}  {fname}  -> not found", ok=False, ip=addr[0])
                return
            kind, src = res
            data = src if isinstance(src, bytes) else None
            size = len(data) if data is not None else os.path.getsize(src)
            self.engine.emit("tftp", f"TFTP {addr[0]}  {fname}  ({kind}, {human_size(size)})",
                             ok=True, ip=addr[0])
            self.active += 1
            try:
                self._transfer(sock, addr, fname, data, src, size, opts)
            finally:
                self.active -= 1
        except Exception as e:     # never let one transfer kill the server
            self.engine.emit("error", f"TFTP {addr[0]} {fname}: {e}")
        finally:
            sock.close()

    def _transfer(self, sock, addr, fname, data, path, size, opts):
        blksize, timeout = 512, 2.0
        oack = {}
        if "blksize" in opts:
            try:
                blksize = max(8, min(int(opts["blksize"]), 65464))
                oack["blksize"] = str(blksize)
            except ValueError:
                pass
        if "tsize" in opts:
            oack["tsize"] = str(size)
        if "timeout" in opts:
            try:
                timeout = max(1, min(int(opts["timeout"]), 30))
                oack["timeout"] = str(int(timeout))
            except ValueError:
                pass
        sock.settimeout(timeout)

        def send_wait(packet, expect_block):
            for _attempt in range(6):
                sock.sendto(packet, addr)
                deadline = time.time() + timeout
                while time.time() < deadline:
                    try:
                        resp, raddr = sock.recvfrom(1024)
                    except socket.timeout:
                        break
                    except OSError:
                        return False
                    if raddr != addr or len(resp) < 4:
                        continue
                    op, blk = struct.unpack("!HH", resp[:4])
                    if op == self.OP_ERROR:
                        return False
                    if op == self.OP_ACK and blk == expect_block:
                        return True
            return False

        if oack:
            payload = b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in oack.items())
            if not send_wait(struct.pack("!H", self.OP_OACK) + payload, 0):
                # some clients ignore OACK and just ACK block 0 or restart; give up quietly
                self.engine.emit("tftp", f"TFTP {addr[0]}  {fname}  -> no ACK for options", ok=False, ip=addr[0])
                return

        f = open(path, "rb") if data is None else None
        try:
            block, sent, last_pct = 1, 0, -1
            while True:
                if f:
                    chunk = f.read(blksize)
                else:
                    chunk = data[sent:sent + blksize]
                pkt = struct.pack("!HH", self.OP_DATA, block & 0xFFFF) + chunk
                if not send_wait(pkt, block & 0xFFFF):
                    self.engine.emit("tftp", f"TFTP {addr[0]}  {fname}  -> aborted at "
                                             f"{human_size(sent)}", ok=False, ip=addr[0])
                    return
                sent += len(chunk)
                if size > 2_000_000:
                    pct = int(sent * 100 / size)
                    if pct // 10 != last_pct // 10:
                        last_pct = pct
                        self.engine.emit("progress", f"{fname} {pct}%", ip=addr[0], file=fname, pct=pct)
                if len(chunk) < blksize:
                    break
                block += 1
            self.engine.emit("tftp", f"TFTP {addr[0]}  {fname}  -> complete ({human_size(sent)})",
                             ok=True, ip=addr[0], done=True)
        finally:
            if f:
                f.close()


# ----------------------------------------------------------------- HTTP
class HTTPFileServer:
    def __init__(self, engine: CiscoPhoneMigrationEngine, ip, port=80):
        self.engine = engine
        eng = engine

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = f"{APP_NAME}/{APP_VERSION}"

            def log_message(self, *_a):
                pass

            def _send(self, head_only):
                path = urllib.parse.urlsplit(self.path).path
                res = eng.resolve(path, self.client_address[0], "HTTP")
                if not res:
                    eng.emit("http", f"HTTP {self.client_address[0]}  {path}  -> 404", ok=False,
                             ip=self.client_address[0])
                    self.send_error(404)
                    return
                kind, src = res
                size = len(src) if isinstance(src, bytes) else os.path.getsize(src)
                ctype = "text/xml" if kind in ("cnf", "profile") else "application/octet-stream"
                eng.emit("http", f"HTTP {self.client_address[0]}  {path}  ({kind}, {human_size(size)})",
                         ok=True, ip=self.client_address[0])
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                if head_only:
                    return
                try:
                    if isinstance(src, bytes):
                        self.wfile.write(src)
                    else:
                        with open(src, "rb") as f:
                            shutil.copyfileobj(f, self.wfile, 256 * 1024)
                except (ConnectionError, OSError):
                    eng.emit("http", f"HTTP {self.client_address[0]}  {path}  -> client closed", ok=False)

            def do_GET(self):
                self._send(False)

            def do_HEAD(self):
                self._send(True)

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = Server((ip, port), Handler)
        self.ip, self.port = ip, port

    def start(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="http").start()
        self.engine.emit("info", f"HTTP listening on {self.ip}:{self.port}")

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# ----------------------------------------------------------------- DHCP
class DHCPServer:
    MAGIC = b"\x63\x82\x53\x63"
    DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = 1, 2, 3, 4, 5, 6, 7, 8
    NAMES = {1: "DISCOVER", 2: "OFFER", 3: "REQUEST", 4: "DECLINE", 5: "ACK", 6: "NAK",
             7: "RELEASE", 8: "INFORM"}

    def __init__(self, engine: CiscoPhoneMigrationEngine):
        self.engine = engine
        s = engine.settings
        self.server_ip = ipaddress.IPv4Address(engine.server_ip)
        self.mask = ipaddress.IPv4Address(s.get("netmask") or "255.255.255.0")
        start = ipaddress.IPv4Address(s["pool_start"])
        end = ipaddress.IPv4Address(s["pool_end"])
        if int(end) < int(start):
            raise ValueError("pool end is before pool start")
        if int(end) - int(start) > 4096:
            raise ValueError("pool larger than 4096 addresses")
        net = ipaddress.IPv4Network(f"{self.server_ip}/{self.mask}", strict=False)
        if start not in net or end not in net:
            raise ValueError(f"pool {start}-{end} is outside the server subnet {net}")
        self.pool = [ipaddress.IPv4Address(i) for i in range(int(start), int(end) + 1)
                     if ipaddress.IPv4Address(i) != self.server_ip]
        self.lease_time = int(s.get("lease_time") or 3600)
        self.offers = {}   # mac -> ip (pending)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # Windows delivers broadcasts to a socket bound to the interface address and
        # sends broadcasts out of that interface; elsewhere bind the wildcard.
        self.sock.bind((str(self.server_ip) if os.name == "nt" else "", 67))
        self.sock.settimeout(0.5)
        self._stop = threading.Event()
        self._ignored = set()

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="dhcp").start()
        self.engine.emit("info", f"DHCP serving {self.pool[0]}-{self.pool[-1]} on {self.server_ip}"
                                 + (" (Cisco phones only)" if self.engine.settings.get("cisco_only") else ""))

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    # -- packet parsing
    @staticmethod
    def _parse_opts(raw):
        opts, i = {}, 0
        while i < len(raw):
            code = raw[i]
            if code == 255:
                break
            if code == 0:
                i += 1
                continue
            if i + 1 >= len(raw):
                break
            ln = raw[i + 1]
            opts[code] = raw[i + 2:i + 2 + ln]
            i += 2 + ln
        return opts

    def _loop(self):
        while not self._stop.is_set():
            try:
                pkt, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            try:
                self._handle(pkt)
            except Exception as e:
                self.engine.emit("error", f"DHCP: bad packet from {addr[0]}: {e}")

    def _lease_ip_for(self, mac):
        le = self.engine.leases.get(mac)
        return ipaddress.IPv4Address(le["ip"]) if le else None

    def _in_use(self, ip, mac):
        now = time.time()
        for m, le in self.engine.leases.items():
            if m != mac and le["ip"] == str(ip) and le.get("expires", 0) > now:
                return True
        return any(m != mac and str(v) == str(ip) for m, v in self.offers.items())

    def _allocate(self, mac, requested):
        cur = self._lease_ip_for(mac)
        if cur and cur in self.pool and not self._in_use(cur, mac):
            return cur
        if requested and requested in self.pool and not self._in_use(requested, mac):
            return requested
        for ip in self.pool:
            if not self._in_use(ip, mac):
                return ip
        return None

    def _handle(self, pkt):
        if len(pkt) < 240 or pkt[0] != 1 or pkt[236:240] != self.MAGIC:
            return
        xid = pkt[4:8]
        flags = struct.unpack("!H", pkt[10:12])[0]
        ciaddr = ipaddress.IPv4Address(pkt[12:16])
        giaddr = ipaddress.IPv4Address(pkt[24:28])
        chaddr = pkt[28:44]
        mac = chaddr[:6].hex().upper()
        opts = self._parse_opts(pkt[240:])
        mtype = opts.get(53, b"\0")[0]
        vendor = opts.get(60, b"").decode("latin-1", "replace")
        hostname = opts.get(12, b"").decode("latin-1", "replace")

        known = mac in self.engine.phones
        if self.engine.settings.get("cisco_only", True) and not known and "cisco" not in vendor.lower():
            if mac not in self._ignored:
                self._ignored.add(mac)
                self.engine.emit("dhcp", f"DHCP ignored {mac} (not a Cisco phone: '{vendor or 'no vendor class'}')")
            return

        req_ip = ipaddress.IPv4Address(opts[50]) if 50 in opts and len(opts[50]) == 4 else None
        srv_id = ipaddress.IPv4Address(opts[54]) if 54 in opts and len(opts[54]) == 4 else None
        name = self.NAMES.get(mtype, str(mtype))
        self.engine.emit("dhcp", f"DHCP {name} from {mac} {hostname} '{vendor}'")

        if mtype == self.DISCOVER:
            ip = self._allocate(mac, req_ip)
            if not ip:
                self.engine.emit("error", "DHCP pool exhausted")
                return
            self.offers[mac] = ip
            self._reply(self.OFFER, xid, flags, chaddr, giaddr, ip, ciaddr)
        elif mtype == self.REQUEST:
            if srv_id and srv_id != self.server_ip:
                self.offers.pop(mac, None)      # client picked another server
                return
            want = req_ip or (ciaddr if int(ciaddr) else None)
            if want and want in self.pool and not self._in_use(want, mac):
                self.offers.pop(mac, None)
                with self.engine.lock:
                    self.engine.leases[mac] = {"ip": str(want), "expires": time.time() + self.lease_time,
                                               "vendor": vendor, "hostname": hostname}
                self.engine.save_leases()
                self._reply(self.ACK, xid, flags, chaddr, giaddr, want, ciaddr)
                self._note_phone(mac, str(want), vendor)
            elif srv_id == self.server_ip or not srv_id:
                self._reply(self.NAK, xid, flags | 0x8000, chaddr, giaddr, None, ciaddr)
        elif mtype == self.RELEASE:
            with self.engine.lock:
                if mac in self.engine.leases:
                    self.engine.leases[mac]["expires"] = 0
            self.engine.save_leases()
        elif mtype == self.DECLINE:
            if req_ip:
                with self.engine.lock:   # park the conflicting address
                    self.engine.leases[f"DECLINED-{req_ip}"] = {"ip": str(req_ip),
                                                                "expires": time.time() + 3600}
            self.engine.emit("error", f"DHCP {mac} declined {req_ip} (address conflict on LAN)")
        elif mtype == self.INFORM:
            self._reply(self.ACK, xid, flags, chaddr, giaddr, None, ciaddr, inform=True)

    def _note_phone(self, mac, ip, vendor):
        eng = self.engine
        model = model_from_text(vendor)
        if mac in eng.phones:
            eng.update_phone(mac, ip=ip, model=model or None, status=f"DHCP {ip}")
        elif eng.settings.get("auto_add_unknown", True) and "cisco" in vendor.lower():
            # running firmware unknown until it asks for a file; direction = default
            eng.add_phone(mac, model=model)
            eng.update_phone(mac, ip=ip, status=f"DHCP {ip}")

    def _opt(self, code, data: bytes):
        out = b""
        while True:   # long options are split per RFC 3396
            part, data = data[:255], data[255:]
            out += bytes([code, len(part)]) + part
            if not data:
                return out

    def _reply(self, mtype, xid, flags, chaddr, giaddr, yiaddr, ciaddr, inform=False):
        s = self.engine.settings
        o = self._opt(53, bytes([mtype])) + self._opt(54, self.server_ip.packed)
        if mtype != self.NAK:
            if not inform:
                lt = self.lease_time
                o += self._opt(51, struct.pack("!I", lt))
                o += self._opt(58, struct.pack("!I", lt // 2)) + self._opt(59, struct.pack("!I", lt * 7 // 8))
            o += self._opt(1, self.mask.packed)
            if s.get("gateway"):
                o += self._opt(3, ipaddress.IPv4Address(s["gateway"]).packed)
            dns = [d.strip() for d in str(s.get("dns", "")).split(",") if d.strip()]
            if dns:
                o += self._opt(6, b"".join(ipaddress.IPv4Address(d).packed for d in dns))
            if s.get("domain"):
                o += self._opt(15, s["domain"].encode())
            eff = self.engine.dhcp_options_effective()
            if eff.get("66"):
                o += self._opt(66, eff["66"].encode())
            if eff.get("150"):
                ips = [x.strip() for x in eff["150"].split(",") if x.strip()]
                o += self._opt(150, b"".join(ipaddress.IPv4Address(x).packed for x in ips))
            if eff.get("159"):
                o += self._opt(159, eff["159"].encode())
            if eff.get("160"):
                o += self._opt(160, eff["160"].encode())
        o += b"\xff"

        y = yiaddr.packed if yiaddr else b"\0\0\0\0"
        c = ciaddr.packed if inform else b"\0\0\0\0"
        hdr = struct.pack("!BBBB", 2, 1, 6, 0) + xid + struct.pack("!HH", 0, flags & 0x8000)
        hdr += c + y + self.server_ip.packed + giaddr.packed + chaddr
        hdr += b"\0" * 64 + b"\0" * 128 + self.MAGIC
        pkt = hdr + o
        if len(pkt) < 300:
            pkt += b"\0" * (300 - len(pkt))

        if int(giaddr):
            dest = (str(giaddr), 67)
        elif inform and int(ciaddr):
            dest = (str(ciaddr), 68)
        else:
            dest = ("255.255.255.255", 68)
        self.sock.sendto(pkt, dest)
        self.engine.emit("dhcp", f"DHCP {self.NAMES[mtype]} -> {chaddr[:6].hex().upper()} "
                                 f"{yiaddr or ''}".rstrip())
