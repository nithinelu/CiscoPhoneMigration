"""CiscoPhoneMigration - Cisco 7800/8800 Enterprise <-> MPP conversion workbench (Tkinter GUI).

Copyright (c) 2026 Nithin Eluvathingal. GNU General Public License v3.0 (GPL-3.0) - see LICENSE.
"""
from __future__ import annotations

import csv
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, simpledialog, ttk

import phone_migration_engine as pe

E2M, M2E = pe.E2M, pe.M2E
DIR_LABEL = {E2M: "Enterprise → MPP", M2E: "MPP → Enterprise"}

APP_TAGLINE = "Cisco IP Phone 7800/8800 · Enterprise ↔ MPP conversion"
AUTHOR = "Nithin Eluvathingal"
LICENCE = "GPL-3.0 License"
CREDIT = f"© 2026 {AUTHOR} · {LICENCE}"

C = {"bg": "#F3F6FA", "surface": "#FFFFFF", "ink": "#1E2A38", "muted": "#6B7785", "line": "#D6DDE6",
     "stripe": "#F7F9FC", "accent": "#049FD9", "accent_dark": "#0379A6", "accent_soft": "#DDF2FB",
     "navy": "#0B2A4A", "navy2": "#17406A", "good": "#1E7B45", "good_soft": "#E3F5EA", "warn": "#8A5A00",
     "warn_soft": "#FFF3DC", "err": "#B42318", "err_soft": "#FDECEA", "off": "#5B6B7D"}
F = "Segoe UI"

HELP_TEXT = f"""CiscoPhoneMigration {pe.APP_VERSION} - Cisco IP Phone 7800/8800 firmware conversion

Use it on an isolated switch / VLAN: its DHCP server hands out addresses and points phones at this PC.

ENTERPRISE → MPP  (phone runs CUCM firmware)
 1. Firmware tab: import the MPP transition load zip for each model family
    (e.g. sip88xx.12-0-3MPP0001-87). Phone must already run Enterprise 14.2.1SR1 or later.
 2. Licenses tab: import the E2M license zip from Cisco (one <MAC>.lic per phone,
    SKU L-CP-E2M-78XX-CNV= / L-CP-E2M-88XX-CNV=). Phones are added automatically.
 3. Servers tab: pick this PC's IP, enable TFTP + DHCP (option 150 = this PC), Start.
 4. Factory-reset / reboot the phones. Each phone gets an IP, asks for SEP<MAC>.cnf.xml,
    receives the MPP transition load name, downloads it and fetches <MAC>.lic.
    If a phone does not pick the license up by itself, open its web page
    (Voice > Provisioning) and set Transition Authorization Rule = tftp://<this PC>/$MAU.lic.
 5. After the reboot into MPP the phone asks for its MPP profile -> status "Running MPP - converted".

MPP → ENTERPRISE  (phone runs 3PCC / MPP firmware)
 1. Firmware tab: import the Enterprise load zip (14.2.1SR1+, e.g. sip88xx.14-2-1-0101-26).
    8832 needs MPP 12.0.3SR1 first.
 2. Licenses tab: import the M2E licenses (served as <MAC>_M2E.lic). Not needed when the phone
    was converted from Enterprise and runs MPP 11.3.5+ (Transition Authorization Type shows Classic/WxC).
 3. Servers tab: enable TFTP + HTTP + DHCP (option 160 = http://<this PC>/mpp/$MA.xml), Start.
 4. Factory-reset the phones (MPP key sequence 123456789*0#). They fetch the MPP profile which sets
    Upgrade_Rule -> Enterprise .loads and Transition_Load_Authorization_Rule -> $MAU_M2E.lic.
    Or select phones and use "Push resync" / "Push upgrade" (uses the phone's web UI).
 5. Once on Enterprise the phone asks for SEP<MAC>.cnf.xml -> status "Running Enterprise - converted".
    Point option 150 at CUCM afterwards to register it.

CUSTOM FILES
 * Config Files tab: edit the Enterprise SEP<MAC>.cnf.xml and MPP profile templates.
   Placeholders: {{MAC}} {{MODEL}} {{LOAD}} {{FW_URL}} {{LICENSE_URL}} {{LICENSE_URL_E2M}}
   {{SERVER}} {{HTTP_BASE}} {{TFTP_BASE}} {{PROFILE_URL}} {{DIRECTION}}
 * "Export files" writes every generated XML + licenses to a folder for use on CUCM TFTP or another server.
 * Anything placed in data\\extra is also served by TFTP and HTTP (custom XML, dial plans, ...).

NOT ELIGIBLE: 8821, 8831.  Licenses are node-locked to the MAC.
Windows Firewall must allow UDP 67/69 and TCP 80 (button on the Servers tab shows the commands).

────────────────────────────────────────
© 2026 Nithin Eluvathingal · GPL-3.0 License (see the LICENSE file). Provided as is, without warranty.
Cisco firmware and migration licenses come from Cisco and remain subject to Cisco's terms.
"""


class CiscoPhoneMigrationApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.eng = pe.CiscoPhoneMigrationEngine()
        root.title(f"{pe.APP_NAME} — {APP_TAGLINE}")
        root.geometry("1360x840")
        root.minsize(1100, 680)
        root.configure(bg=C["bg"])
        ico = os.path.join(pe.APP_DIR, "app.ico")
        if os.path.exists(ico):
            try:
                root.iconbitmap(ico)
            except tk.TclError:
                pass
        self._style()

        self._build_header()
        self.status = tk.StringVar(value="Ready")
        foot = tk.Frame(root, bg=C["bg"], padx=14, pady=4)
        foot.pack(fill="x", side="bottom")
        ttk.Label(foot, textvariable=self.status, style="Foot.TLabel").pack(side="left")
        ttk.Label(foot, text=f"{CREDIT}   ·   v{pe.APP_VERSION}", style="Foot.TLabel").pack(side="right")
        self.nb = ttk.Notebook(root, style="App.TNotebook")
        self.nb.pack(fill="both", expand=True, padx=12, pady=(10, 0))
        self._build_servers_tab()
        self._build_phones_tab()
        self._build_firmware_tab()
        self._build_licenses_tab()
        self._build_config_tab()
        self._build_log_tab()
        self._build_help_tab()

        self.refresh_all()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(250, self._poll_events)

    # ------------------------------------------------------------ look
    def _style(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure(".", font=(F, 10), background=C["bg"], foreground=C["ink"], bordercolor=C["line"],
                     lightcolor=C["line"], darkcolor=C["line"], focuscolor=C["accent"])
        # notebook pages are white cards; the window around them is light grey
        st.configure("TFrame", background=C["surface"])
        st.configure("TLabel", background=C["surface"])
        st.configure("TCheckbutton", background=C["surface"])
        st.configure("TRadiobutton", background=C["surface"])
        st.map("TCheckbutton", background=[("active", C["surface"])])
        st.map("TRadiobutton", background=[("active", C["surface"])])
        st.configure("TPanedwindow", background=C["surface"])
        st.configure("TLabelframe", background=C["surface"], bordercolor=C["line"], relief="solid", padding=10)
        st.configure("TLabelframe.Label", background=C["surface"], foreground=C["navy"], font=(F, 10, "bold"))
        st.configure("Card.TFrame", background=C["surface"])
        st.configure("Foot.TLabel", background=C["bg"], foreground=C["muted"], font=(F, 9))
        st.configure("Muted.TLabel", background=C["surface"], foreground=C["muted"], font=(F, 9))
        st.configure("TEntry", fieldbackground=C["surface"], padding=4)
        st.configure("TCombobox", fieldbackground=C["surface"], padding=3)
        st.map("TEntry", bordercolor=[("focus", C["accent"])])
        st.configure("TButton", padding=(10, 4), background=C["surface"], borderwidth=1)
        st.map("TButton", background=[("active", C["accent_soft"])])
        st.configure("Accent.TButton", background=C["accent"], foreground="white", borderwidth=0, padding=(12, 5))
        st.map("Accent.TButton", background=[("active", C["accent_dark"])])
        st.configure("Head.TButton", background=C["navy2"], foreground="white", borderwidth=0, padding=(12, 6))
        st.map("Head.TButton", background=[("active", C["accent"])])
        st.configure("Go.TButton", background=C["accent"], foreground="white", borderwidth=0, padding=(14, 6),
                     font=(F, 10, "bold"))
        st.map("Go.TButton", background=[("active", C["accent_dark"])])
        st.configure("App.TNotebook", background=C["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0))
        st.configure("App.TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=(16, 7),
                     font=(F, 10), borderwidth=0)
        st.map("App.TNotebook.Tab", background=[("selected", C["surface"])],
               foreground=[("selected", C["navy"])], font=[("selected", (F, 10, "bold"))])
        st.configure("Treeview", rowheight=26, fieldbackground=C["surface"], background=C["surface"],
                     bordercolor=C["line"], borderwidth=0)
        st.configure("Treeview.Heading", background="#E9EEF4", foreground=C["ink"], font=(F, 9, "bold"),
                     relief="flat", padding=(6, 4))
        st.map("Treeview", background=[("selected", C["accent_soft"])], foreground=[("selected", C["ink"])])
        st.configure("Vertical.TScrollbar", background=C["bg"], troughcolor=C["bg"], borderwidth=0, arrowsize=12)

    @staticmethod
    def _text_style(w, dark=False):
        w.configure(relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=C["line"],
                    highlightcolor=C["accent"], padx=8, pady=6,
                    bg="#101820" if dark else C["surface"], fg="#D0D6DC" if dark else C["ink"],
                    insertbackground=C["accent"] if not dark else "white", selectbackground=C["accent_soft"],
                    selectforeground=C["ink"])

    # ------------------------------------------------------------ header
    def _build_header(self):
        bar = tk.Frame(self.root, bg=C["navy"], padx=16, pady=10)
        bar.pack(fill="x")
        tl = tk.Frame(bar, bg=C["navy"])
        tl.pack(side="left")
        tk.Label(tl, text=pe.APP_NAME, bg=C["navy"], fg="white", font=(F, 18, "bold")).pack(anchor="w")
        tk.Label(tl, text=f"{APP_TAGLINE}   ·   by {AUTHOR}", bg=C["navy"], fg="#C9DCEC",
                 font=(F, 9)).pack(anchor="w")
        ttk.Button(bar, text="About", style="Head.TButton", command=self.show_about).pack(side="right", padx=3)
        self.btn_stop = ttk.Button(bar, text="■  Stop", style="Head.TButton", command=self.stop_servers)
        self.btn_stop.pack(side="right", padx=3)
        self.btn_start = ttk.Button(bar, text="▶  Start servers", style="Go.TButton", command=self.start_servers)
        self.btn_start.pack(side="right", padx=(12, 3))
        self.lights = {}
        for name in ("DHCP", "HTTP", "TFTP"):
            lbl = tk.Label(bar, text=f"●  {name}", bg=C["navy2"], fg="#8FA3B8", font=(F, 9, "bold"),
                           padx=10, pady=5)
            lbl.pack(side="right", padx=3)
            self.lights[name] = lbl

    def show_about(self):
        win = tk.Toplevel(self.root)
        win.title(f"About {pe.APP_NAME}")
        win.configure(bg=C["surface"])
        win.resizable(False, False)
        win.transient(self.root)
        top = tk.Frame(win, bg=C["navy"], padx=20, pady=14)
        top.pack(fill="x")
        tk.Label(top, text=pe.APP_NAME, bg=C["navy"], fg="white", font=(F, 16, "bold")).pack(anchor="w")
        tk.Label(top, text=f"Version {pe.APP_VERSION}", bg=C["navy"], fg="#C9DCEC", font=(F, 9)).pack(anchor="w")
        body = tk.Frame(win, bg=C["surface"], padx=20, pady=14)
        body.pack(fill="both")
        for txt, fnt, col in ((APP_TAGLINE, (F, 10), C["ink"]),
                              (f"Author: {AUTHOR}", (F, 10, "bold"), C["navy"]),
                              (f"{CREDIT}. See the LICENSE file.", (F, 9), C["muted"]),
                              ("Provided as is, without warranty. Cisco firmware and migration licenses are\n"
                               "obtained from Cisco and remain subject to Cisco's own terms.", (F, 9), C["muted"])):
            tk.Label(body, text=txt, bg=C["surface"], fg=col, font=fnt, justify="left").pack(anchor="w", pady=2)
        bf = tk.Frame(body, bg=C["surface"])
        bf.pack(fill="x", pady=(10, 0))
        lic = os.path.join(pe.APP_DIR, "LICENSE")
        if os.path.exists(lic):
            ttk.Button(bf, text="View LICENSE", command=lambda: os.startfile(lic)).pack(side="left")
        ttk.Button(bf, text="Close", style="Accent.TButton", command=win.destroy).pack(side="right")
    def _update_lights(self):
        run = self.eng.running()
        for name, lbl in self.lights.items():
            lbl.configure(bg=C["good"] if run[name] else C["navy2"], fg="white" if run[name] else "#8FA3B8")

    # ------------------------------------------------------------ servers tab
    def _build_servers_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Servers")
        s = self.eng.settings
        self.v = {}

        def var(key, kind=tk.StringVar):
            v = kind(value=s.get(key))
            self.v[key] = v
            return v

        # --- interface
        box = ttk.LabelFrame(f, text="This PC (serves the phones)", padding=8)
        box.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        ttk.Label(box, text="Server IP").grid(row=0, column=0, sticky="w")
        self.cb_ip = ttk.Combobox(box, textvariable=var("server_ip"), width=18, values=pe.local_ipv4s())
        self.cb_ip.grid(row=0, column=1, sticky="w", padx=4)
        ttk.Button(box, text="↻", width=3,
                   command=lambda: self.cb_ip.configure(values=pe.local_ipv4s())).grid(row=0, column=2)
        ttk.Checkbutton(box, text="TFTP  port", variable=var("tftp_enabled", tk.BooleanVar)).grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=var("tftp_port"), width=7).grid(row=1, column=1, sticky="w", padx=4)
        ttk.Checkbutton(box, text="HTTP  port", variable=var("http_enabled", tk.BooleanVar)).grid(row=2, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=var("http_port"), width=7).grid(row=2, column=1, sticky="w", padx=4)
        ttk.Label(box, text="MPP phones fetch Enterprise\nloads/licenses over").grid(row=3, column=0, sticky="w", pady=4)
        fr = ttk.Frame(box)
        fr.grid(row=3, column=1, columnspan=2, sticky="w")
        ttk.Radiobutton(fr, text="TFTP", value="tftp", variable=var("mpp_fw_scheme")).pack(side="left")
        ttk.Radiobutton(fr, text="HTTP", value="http", variable=self.v["mpp_fw_scheme"]).pack(side="left")
        ttk.Label(box, text="Default direction for\nnew / auto-added phones").grid(row=4, column=0, sticky="w", pady=4)
        fr = ttk.Frame(box)
        fr.grid(row=4, column=1, columnspan=2, sticky="w")
        ttk.Radiobutton(fr, text=DIR_LABEL[E2M], value=E2M, variable=var("default_direction")).pack(anchor="w")
        ttk.Radiobutton(fr, text=DIR_LABEL[M2E], value=M2E, variable=self.v["default_direction"]).pack(anchor="w")
        ttk.Checkbutton(box, text="Auto-add phones that ask for files / DHCP",
                        variable=var("auto_add_unknown", tk.BooleanVar)).grid(row=5, column=0, columnspan=3, sticky="w")
        ttk.Label(box, text="Phone web user").grid(row=6, column=0, sticky="w", pady=4)
        ttk.Entry(box, textvariable=var("phone_user"), width=12).grid(row=6, column=1, sticky="w", padx=4)

        # --- DHCP
        d = ttk.LabelFrame(f, text="DHCP server (give phones IP addresses)", padding=8)
        d.grid(row=0, column=1, sticky="nsew", padx=4, pady=4)
        ttk.Checkbutton(d, text="Enable DHCP server", variable=var("dhcp_enabled", tk.BooleanVar)).grid(row=0, column=0, columnspan=2, sticky="w")
        rows = [("Pool start", "pool_start"), ("Pool end", "pool_end"), ("Subnet mask", "netmask"),
                ("Gateway (opt 3)", "gateway"), ("DNS (opt 6, comma)", "dns"), ("Domain (opt 15)", "domain"),
                ("Lease time (s)", "lease_time")]
        for i, (lab, key) in enumerate(rows, start=1):
            ttk.Label(d, text=lab).grid(row=i, column=0, sticky="w", pady=1)
            ttk.Entry(d, textvariable=var(key), width=22).grid(row=i, column=1, sticky="w", padx=4)
        ttk.Button(d, text="Suggest pool from server IP", command=self.suggest_pool).grid(row=len(rows) + 1, column=1, sticky="w", padx=4, pady=4)
        ttk.Checkbutton(d, text="Answer Cisco phones only (vendor class 'Cisco' or MAC in list)",
                        variable=var("cisco_only", tk.BooleanVar)).grid(row=len(rows) + 2, column=0, columnspan=2, sticky="w")

        # --- options
        o = ttk.LabelFrame(f, text="Provisioning options", padding=8)
        o.grid(row=0, column=2, sticky="nsew", padx=4, pady=4)
        ttk.Checkbutton(o, text="Automatic (point everything at this PC)", variable=var("opt_auto", tk.BooleanVar),
                        command=self._opt_state).grid(row=0, column=0, columnspan=2, sticky="w")
        self.opt_entries = []
        for i, (lab, key) in enumerate([("Option 66  TFTP server name", "opt66"),
                                        ("Option 150  TFTP IP list (Enterprise)", "opt150"),
                                        ("Option 160  MPP profile URL", "opt160"),
                                        ("Option 159  MPP profile URL (alt)", "opt159")], start=1):
            ttk.Label(o, text=lab).grid(row=2 * i - 1, column=0, sticky="w", pady=(4, 0))
            e = ttk.Entry(o, textvariable=var(key), width=40)
            e.grid(row=2 * i, column=0, sticky="w")
            self.opt_entries.append(e)
        self.lbl_eff = ttk.Label(o, text="", foreground=C["muted"], justify="left")
        self.lbl_eff.grid(row=10, column=0, sticky="w", pady=6)
        ttk.Label(o, text="After MPP→Enterprise, set option 150 to the\nCUCM TFTP so the phones register.",
                  foreground=C["warn"]).grid(row=11, column=0, sticky="w")

        bf = ttk.Frame(f)
        bf.grid(row=1, column=0, columnspan=3, sticky="w", padx=4, pady=8)
        ttk.Button(bf, text="Save settings", style="Accent.TButton", command=self.save_settings).pack(side="left", padx=3)
        ttk.Button(bf, text="Firewall commands…", command=self.show_firewall).pack(side="left", padx=3)
        ttk.Button(bf, text="Open data folder", command=lambda: os.startfile(pe.DATA_DIR)).pack(side="left", padx=3)
        ttk.Label(f, text="⚠ Run the DHCP server only on an isolated switch / staging VLAN - it will answer any "
                          "Cisco phone it can hear.", foreground=C["err"]).grid(row=2, column=0, columnspan=3, sticky="w", padx=4)
        for c in range(3):
            f.columnconfigure(c, weight=1)
        self._opt_state()

    def _opt_state(self):
        st = "disabled" if self.v["opt_auto"].get() else "normal"
        for e in self.opt_entries:
            e.configure(state=st)
        self._show_effective()

    def _show_effective(self):
        try:
            self._apply_settings_from_ui(silent=True)
        except Exception:
            pass
        eff = self.eng.dhcp_options_effective()
        self.lbl_eff.configure(text="In use:\n" + "\n".join(f"  opt {k}: {v or '-'}" for k, v in eff.items()))

    def suggest_pool(self):
        ip = self.v["server_ip"].get().strip()
        try:
            parts = [int(x) for x in ip.split(".")]
            assert len(parts) == 4
        except Exception:
            messagebox.showerror(pe.APP_NAME, "Pick the server IP first.")
            return
        base = ".".join(map(str, parts[:3]))
        self.v["pool_start"].set(f"{base}.100")
        self.v["pool_end"].set(f"{base}.199")
        self.v["netmask"].set("255.255.255.0")

    def _apply_settings_from_ui(self, silent=False):
        s = self.eng.settings
        for k, v in self.v.items():
            val = v.get()
            if k in ("tftp_port", "http_port", "lease_time"):
                val = int(str(val).strip() or 0)
            elif isinstance(val, str):
                val = val.strip()
            s[k] = val
        if not silent:
            self.eng.save_settings()

    def save_settings(self):
        try:
            self._apply_settings_from_ui()
        except ValueError as e:
            messagebox.showerror(pe.APP_NAME, f"Invalid value: {e}")
            return False
        self._show_effective()
        self.refresh_all()
        self.status.set("Settings saved")
        return True

    def show_firewall(self):
        py = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        cmds = (f'netsh advfirewall firewall add rule name="CiscoPhoneMigration" dir=in action=allow program="{py}" enable=yes\n'
                f'netsh advfirewall firewall add rule name="CiscoPhoneMigration UDP" dir=in action=allow protocol=UDP localport=67,69\n'
                f'netsh advfirewall firewall add rule name="CiscoPhoneMigration TCP" dir=in action=allow protocol=TCP '
                f'localport={self.eng.settings.get("http_port", 80)}')
        win = tk.Toplevel(self.root)
        win.title("Windows Firewall")
        ttk.Label(win, text="Run in an elevated (Administrator) prompt, or accept the firewall pop-up when servers start:",
                  padding=8).pack(anchor="w")
        t = tk.Text(win, height=5, width=120, font=("Consolas", 9))
        self._text_style(t)
        t.insert("1.0", cmds)
        t.pack(padx=8, pady=4)
        ttk.Button(win, text="Copy", command=lambda: (self.root.clipboard_clear(), self.root.clipboard_append(cmds))).pack(pady=6)

    def start_servers(self):
        if not self.save_settings():
            return
        s = self.eng.settings
        if not s.get("server_ip"):
            messagebox.showerror(pe.APP_NAME, "Pick the server IP (the NIC connected to the phones).")
            return
        if s.get("dhcp_enabled") and not (s.get("pool_start") and s.get("pool_end")):
            messagebox.showerror(pe.APP_NAME, "Set the DHCP pool start and end (or untick DHCP).")
            return
        errs = self.eng.start_servers()
        self._update_lights()
        if errs:
            messagebox.showwarning(pe.APP_NAME, "Some servers failed to start:\n\n" + "\n".join(errs) +
                                   "\n\nAnother TFTP/DHCP/web server may be using the port, or the IP is not on this PC.")
        self.status.set("Servers running: " + ", ".join(k for k, v in self.eng.running().items() if v) if any(self.eng.running().values()) else "No server running")

    def stop_servers(self):
        self.eng.stop_servers()
        self._update_lights()
        self.status.set("Servers stopped")

    # ------------------------------------------------------------ phones tab
    def _build_phones_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Phones")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 4))
        for txt, cmd in [("Add…", self.add_phone_dialog), ("Edit…", self.edit_phone_dialog),
                         ("Remove", self.remove_phones), ("Import CSV…", self.import_csv),
                         ("Export report…", self.export_report)]:
            ttk.Button(bar, text=txt, command=cmd).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(bar, text="Set direction:").pack(side="left")
        ttk.Button(bar, text="→ MPP", command=lambda: self.set_direction(E2M)).pack(side="left", padx=2)
        ttk.Button(bar, text="→ Enterprise", command=lambda: self.set_direction(M2E)).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(bar, text="MPP phone (web UI):").pack(side="left")
        ttk.Button(bar, text="Push resync", command=lambda: self.push("resync")).pack(side="left", padx=2)
        ttk.Button(bar, text="Push upgrade", command=lambda: self.push("upgrade")).pack(side="left", padx=2)
        ttk.Button(bar, text="Detect tag names", command=self.detect_tags).pack(side="left", padx=2)
        ttk.Button(bar, text="Open web page", command=self.open_web).pack(side="left", padx=2)

        cols = ("mac", "model", "direction", "ip", "license", "load", "ready", "status", "last", "updated")
        heads = ("MAC", "Model", "Direction", "IP", "License", "Target load", "Readiness", "Status",
                 "Last file", "Updated")
        widths = (115, 60, 130, 105, 70, 200, 220, 210, 190, 70)
        tiles = ttk.Frame(f)
        tiles.pack(fill="x", pady=(2, 8))
        self.tiles = {}
        for key, label, bg, fg in (("total", "Phones", C["accent_soft"], C["navy"]),
                                   ("ready", "Ready", C["good_soft"], C["good"]),
                                   ("issues", "Need attention", C["warn_soft"], C["warn"]),
                                   ("active", "In progress", C["accent_soft"], C["accent_dark"]),
                                   ("done", "Converted", C["good_soft"], C["good"])):
            t = tk.Frame(tiles, bg=bg, padx=16, pady=6)
            t.pack(side="left", padx=(0, 8))
            v = tk.Label(t, text="0", bg=bg, fg=fg, font=(F, 18, "bold"))
            v.pack(anchor="w")
            tk.Label(t, text=label, bg=bg, fg=C["muted"], font=(F, 9)).pack(anchor="w")
            self.tiles[key] = v
        frame = tk.Frame(f, bg=C["line"], padx=1, pady=1)
        frame.pack(fill="both", expand=True)
        self.tv_ph = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        for c, h, w in zip(cols, heads, widths):
            self.tv_ph.heading(c, text=h, command=lambda c=c: self._sort(self.tv_ph, c))
            self.tv_ph.column(c, width=w, stretch=c in ("status", "ready", "last"))
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tv_ph.yview)
        self.tv_ph.configure(yscrollcommand=sb.set)
        self.tv_ph.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv_ph.tag_configure("odd", background=C["stripe"])
        self.tv_ph.tag_configure("ok", foreground=C["ink"])
        self.tv_ph.tag_configure("warn", background=C["warn_soft"])
        self.tv_ph.tag_configure("bad", background=C["err_soft"])
        self.tv_ph.tag_configure("done", foreground=C["good"], background=C["good_soft"])
        self.tv_ph.bind("<Double-1>", lambda e: self.edit_phone_dialog())
        self.lbl_ph = ttk.Label(f, text="", style="Muted.TLabel")
        self.lbl_ph.pack(anchor="w", pady=(4, 0))

    def refresh_phones(self):
        sel = set(self.tv_ph.selection())
        self.tv_ph.delete(*self.tv_ph.get_children())
        done = ready = issues_n = active = 0
        for row, (mac, ph) in enumerate(sorted(self.eng.phones.items())):
            load, present = self.eng.target_load(ph)
            issues = self.eng.readiness(ph)
            lic = "yes" if self.eng.license_path(ph) else "—"
            st = ph.get("status", "")
            if "converted" in st:
                tag, done = "done", done + 1
            elif any(x.startswith(("firmware", "no E2M", "model", ph.get("model", "x") + " is")) for x in issues):
                tag = "bad"
            elif issues:
                tag = "warn"
            else:
                tag = "ok" if st != "Waiting" else ""
            if tag in ("bad", "warn"):
                issues_n += 1
            elif tag != "done":
                ready += 1
            if tag != "done" and st not in ("Waiting", "") and not st.startswith("DHCP"):
                active += 1
            tags = (tag, "odd") if row % 2 and tag in ("ok", "") else (tag,)
            self.tv_ph.insert("", "end", iid=mac, tags=tags, values=(
                mac, ph.get("model", ""), DIR_LABEL.get(ph.get("direction"), ""), ph.get("ip", ""), lic,
                load + ("" if present or not load else "  (missing)"),
                "; ".join(issues) or "ready", st, ph.get("last_file", ""), ph.get("updated", "")))
        for i in sel & set(self.tv_ph.get_children()):
            self.tv_ph.selection_add(i)
        n = len(self.eng.phones)
        for k, v in (("total", n), ("ready", ready), ("issues", issues_n), ("active", active), ("done", done)):
            self.tiles[k].configure(text=str(v))
        self.lbl_ph.configure(text=f"{n} phone(s), {done} converted.  Double-click to edit. "
                                   f"Status is updated live from DHCP / TFTP / HTTP requests.")

    def _selected_phones(self):
        return [self.eng.phones[i] for i in self.tv_ph.selection() if i in self.eng.phones]

    def _phone_dialog(self, ph=None):
        win = tk.Toplevel(self.root)
        win.title("Phone")
        win.transient(self.root)
        win.grab_set()
        vals = {"mac": tk.StringVar(value=ph["mac"] if ph else ""),
                "model": tk.StringVar(value=ph.get("model", "") if ph else ""),
                "direction": tk.StringVar(value=ph.get("direction") if ph else self.eng.settings["default_direction"]),
                "ip": tk.StringVar(value=ph.get("ip", "") if ph else ""),
                "notes": tk.StringVar(value=ph.get("notes", "") if ph else "")}
        g = ttk.Frame(win, padding=12)
        g.pack()
        ttk.Label(g, text="MAC").grid(row=0, column=0, sticky="w")
        e = ttk.Entry(g, textvariable=vals["mac"], width=22)
        e.grid(row=0, column=1, sticky="w", pady=2)
        if ph:
            e.configure(state="disabled")
        ttk.Label(g, text="Model").grid(row=1, column=0, sticky="w")
        ttk.Combobox(g, textvariable=vals["model"], values=sorted(pe.MODEL_FAMILY), width=10).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Label(g, text="Direction").grid(row=2, column=0, sticky="w")
        fr = ttk.Frame(g)
        fr.grid(row=2, column=1, sticky="w")
        for d in (E2M, M2E):
            ttk.Radiobutton(fr, text=DIR_LABEL[d], value=d, variable=vals["direction"]).pack(anchor="w")
        ttk.Label(g, text="IP (for push)").grid(row=3, column=0, sticky="w")
        ttk.Entry(g, textvariable=vals["ip"], width=22).grid(row=3, column=1, sticky="w", pady=2)
        ttk.Label(g, text="Notes").grid(row=4, column=0, sticky="w")
        ttk.Entry(g, textvariable=vals["notes"], width=40).grid(row=4, column=1, sticky="w", pady=2)

        def ok():
            try:
                p = self.eng.add_phone(vals["mac"].get(), model=vals["model"].get().strip(),
                                       direction=vals["direction"].get(), notes=vals["notes"].get().strip())
            except ValueError as ex:
                messagebox.showerror(pe.APP_NAME, str(ex), parent=win)
                return
            p["ip"] = vals["ip"].get().strip()
            p["model"] = vals["model"].get().strip()
            self.eng.save_phones()
            win.destroy()
            self.refresh_phones()

        bf = ttk.Frame(g)
        bf.grid(row=5, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(bf, text="OK", command=ok).pack(side="left", padx=4)
        ttk.Button(bf, text="Cancel", command=win.destroy).pack(side="left", padx=4)

    def add_phone_dialog(self):
        self._phone_dialog()

    def edit_phone_dialog(self):
        sel = self._selected_phones()
        if sel:
            self._phone_dialog(sel[0])

    def remove_phones(self):
        sel = self._selected_phones()
        if sel and messagebox.askyesno(pe.APP_NAME, f"Remove {len(sel)} phone(s) from the list?\n"
                                                    "(Licenses and firmware stay.)"):
            for ph in sel:
                self.eng.remove_phone(ph["mac"])
            self.refresh_phones()

    def set_direction(self, d):
        for ph in self._selected_phones():
            ph["direction"] = d
        self.eng.save_phones()
        self.refresh_phones()

    def import_csv(self):
        p = filedialog.askopenfilename(title="CSV with MAC, Model, Direction (E2M/M2E), IP",
                                       filetypes=[("CSV", "*.csv"), ("Text", "*.txt"), ("All", "*.*")])
        if not p:
            return
        n = 0
        with open(p, newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if not row:
                    continue
                mac = pe.norm_mac(row[0])
                if not mac:
                    continue
                model = pe.model_from_text(row[1]) if len(row) > 1 else ""
                d = None
                if len(row) > 2:
                    u = row[2].upper()
                    d = M2E if "M2E" in u else E2M if "E2M" in u else None
                ph = self.eng.add_phone(mac, model=model, direction=d, save=False)
                if len(row) > 3 and row[3].strip():
                    ph["ip"] = row[3].strip()
                n += 1
        self.eng.save_phones()
        self.refresh_phones()
        self.status.set(f"Imported {n} phone(s)")

    def export_report(self):
        p = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="CiscoPhoneMigration_report.csv",
                                         filetypes=[("CSV", "*.csv")])
        if not p:
            return
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["MAC", "Model", "Direction", "IP", "License", "Target load", "Readiness", "Status",
                        "Last file", "Updated", "Notes"])
            for ph in self.eng.phones.values():
                w.writerow([ph["mac"], ph.get("model", ""), ph.get("direction", ""), ph.get("ip", ""),
                            "yes" if self.eng.license_path(ph) else "no", self.eng.target_load(ph)[0],
                            "; ".join(self.eng.readiness(ph)) or "ready", ph.get("status", ""),
                            ph.get("last_file", ""), ph.get("updated", ""), ph.get("notes", "")])
        self.status.set(f"Report saved: {p}")

    def _ask_password(self):
        return simpledialog.askstring(pe.APP_NAME, f"Phone admin password for user "
                                      f"'{self.eng.settings.get('phone_user', 'admin')}'\n(leave empty if none):",
                                      show="*", parent=self.root)

    def push(self, what):
        sel = [p for p in self._selected_phones() if p.get("ip")]
        if not sel:
            messagebox.showinfo(pe.APP_NAME, "Select MPP phones that have an IP address.")
            return
        if not self.eng.running()["HTTP" if what == "resync" else
                                  ("HTTP" if self.eng.settings.get("mpp_fw_scheme") == "http" else "TFTP")]:
            if not messagebox.askyesno(pe.APP_NAME, "The server the phone will download from is not running. Continue?"):
                return
        pw = self._ask_password()
        if pw is None:
            return

        def work():
            for ph in sel:
                try:
                    msg = self.eng.push_resync(ph, pw) if what == "resync" else self.eng.push_upgrade(ph, pw)
                    self.eng.emit("info", f"{ph['mac']} {ph['ip']}: {msg}")
                except Exception as e:
                    self.eng.emit("error", f"{ph['mac']} {ph['ip']}: push {what} failed: {e}")
        threading.Thread(target=work, daemon=True).start()
        self.status.set(f"Pushing {what} to {len(sel)} phone(s)… see Log")

    def detect_tags(self):
        sel = [p for p in self._selected_phones() if p.get("ip")]
        if not sel:
            messagebox.showinfo(pe.APP_NAME, "Select one MPP phone with an IP address.")
            return
        pw = self._ask_password()
        if pw is None:
            return
        ph = sel[0]

        def work():
            tags = self.eng.detect_tags(ph["ip"], pw)
            self.eng.emit("info", f"{ph['ip']} provisioning parameters: " + (", ".join(tags) or
                          "none found (wrong password, or web access disabled)"))
        threading.Thread(target=work, daemon=True).start()
        self.nb.select(5)

    def open_web(self):
        for ph in self._selected_phones()[:3]:
            if ph.get("ip"):
                webbrowser.open(f"http://{ph['ip']}/admin/advanced")

    # ------------------------------------------------------------ firmware tab
    def _build_firmware_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Firmware")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Button(bar, text="Import firmware (.zip / files)…", style="Accent.TButton", command=self.import_firmware).pack(side="left", padx=2)
        ttk.Button(bar, text="Delete selected", command=self.delete_firmware).pack(side="left", padx=2)
        ttk.Button(bar, text="Open folder", command=lambda: os.startfile(pe.FW_DIR)).pack(side="left", padx=2)
        ttk.Button(bar, text="Rescan", command=lambda: (self.eng.firmware.rescan(), self.refresh_all())).pack(side="left", padx=2)
        ttk.Label(bar, text="   Use the cmterm-…zip bundles from software.cisco.com (not the .cop.sgn).",
                  foreground=C["muted"]).pack(side="left")

        cols = ("name", "family", "kind", "size", "parts")
        self.tv_fw = ttk.Treeview(f, columns=cols, show="headings", height=9)
        for c, h, w in zip(cols, ("Load", "Family", "Type", "Size", "Component files"), (340, 110, 100, 90, 160)):
            self.tv_fw.heading(c, text=h)
            self.tv_fw.column(c, width=w, stretch=c == "name")
        self.tv_fw.pack(fill="both", expand=True)

        sel = ttk.LabelFrame(f, text="Load used per model family (Auto = newest imported, else Cisco reference name)",
                             padding=8)
        sel.pack(fill="x", pady=6)
        self.load_cbs = {}
        ttk.Label(sel, text="Family", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(sel, text="Models").grid(row=0, column=1, sticky="w")
        ttk.Label(sel, text="Enterprise → MPP  (MPP transition load)", font=("Segoe UI", 9, "bold")).grid(row=0, column=2, sticky="w")
        ttk.Label(sel, text="MPP → Enterprise  (Enterprise load)", font=("Segoe UI", 9, "bold")).grid(row=0, column=3, sticky="w")
        for r, fam in enumerate(pe.FAMILIES, start=1):
            models = ", ".join(m for m, x in pe.MODEL_FAMILY.items() if x == fam)
            ttk.Label(sel, text=fam).grid(row=r, column=0, sticky="w", padx=(0, 8))
            ttk.Label(sel, text=models, foreground=C["muted"]).grid(row=r, column=1, sticky="w", padx=(0, 8))
            for c, kind in ((2, "MPP"), (3, "Enterprise")):
                cb = ttk.Combobox(sel, width=36, state="readonly")
                cb.grid(row=r, column=c, sticky="w", padx=4, pady=1)
                cb.bind("<<ComboboxSelected>>", lambda e, fam=fam, kind=kind, cb=cb: self._set_override(fam, kind, cb.get()))
                self.load_cbs[(fam, kind)] = cb

    def _set_override(self, fam, kind, val):
        ov = self.eng.settings.setdefault("load_override", {})
        if val.startswith("Auto"):
            ov.pop(f"{fam}|{kind}", None)
        else:
            ov[f"{fam}|{kind}"] = val
        self.eng.save_settings()
        self.refresh_phones()

    def refresh_firmware(self):
        self.tv_fw.delete(*self.tv_fw.get_children())
        loads = self.eng.firmware.loads()
        for d in loads:
            found, ref = d["complete"]
            parts = f"{found}/{ref} present" + ("" if found == ref else "  ⚠ missing")
            self.tv_fw.insert("", "end", iid=d["path"], values=(d["name"], d["family"], d["kind"],
                                                                 pe.human_size(d["size"]), parts))
        ov = self.eng.settings.get("load_override", {})
        for (fam, kind), cb in self.load_cbs.items():
            names = [d["name"] for d in loads if d["family"] == fam and d["kind"] == kind]
            auto_name, present = self.eng.firmware.pick(fam, kind, {})
            cb.configure(values=[f"Auto ({auto_name}{'' if present else ' - not imported'})"] + names)
            cur = ov.get(f"{fam}|{kind}")
            cb.set(cur if cur else cb["values"][0])

    def import_firmware(self):
        paths = filedialog.askopenfilenames(title="Firmware zip(s) or load files",
                                            filetypes=[("Firmware", "*.zip *.loads *.sbn *.zz *.sgn"), ("All", "*.*")])
        if not paths:
            return
        self.status.set("Importing firmware…")
        self.root.config(cursor="watch")

        def work():
            try:
                added = self.eng.firmware.import_files(paths)
                loads = [a for a in added if a.lower().endswith(".loads")]
                self.eng.emit("info", f"Firmware imported: {len(added)} file(s); loads: {', '.join(loads) or 'none'}")
                if paths and any(p.lower().endswith(".cop.sgn") for p in paths):
                    self.eng.emit("error", "COP files (.cop.sgn) are for CUCM; import the cmterm zip instead.")
            except Exception as e:
                self.eng.emit("error", f"Firmware import failed: {e}")
            self.eng.emit("refresh", "")
        threading.Thread(target=work, daemon=True).start()

    def delete_firmware(self):
        sel = self.tv_fw.selection()
        if not sel or not messagebox.askyesno(pe.APP_NAME, f"Delete {len(sel)} load file(s)?\n"
                                              "(Only the .loads file; component files stay in the folder.)"):
            return
        for p in sel:
            try:
                os.remove(p)
            except OSError as e:
                messagebox.showerror(pe.APP_NAME, str(e))
        self.eng.firmware.rescan()
        self.refresh_all()

    # ------------------------------------------------------------ licenses tab
    def _build_licenses_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Licenses")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Button(bar, text="Import E2M licenses (Enterprise→MPP)…", style="Accent.TButton",
                   command=lambda: self.import_licenses(E2M)).pack(side="left", padx=2)
        ttk.Button(bar, text="Import M2E licenses (MPP→Enterprise)…", style="Accent.TButton",
                   command=lambda: self.import_licenses(M2E)).pack(side="left", padx=2)
        ttk.Button(bar, text="Delete selected", command=self.delete_licenses).pack(side="left", padx=2)
        ttk.Button(bar, text="Open folder", command=lambda: os.startfile(pe.LIC_DIR)).pack(side="left", padx=2)
        ttk.Label(f, text="Cisco sends a zip with one <MAC>.lic per phone (SKUs L-CP-E2M-78XX/88XX-CNV=, "
                          "L-CP-M2E-78XX/88XX-CNV=). Served as <MAC>.lic (E2M) and <MAC>_M2E.lic (M2E). "
                          "Importing adds the phones to the Phones list.", foreground=C["muted"],
                  wraplength=1150).pack(anchor="w", pady=(0, 4))
        cols = ("mac", "direction", "served", "phone", "size", "date")
        self.tv_lic = ttk.Treeview(f, columns=cols, show="headings")
        for c, h, w in zip(cols, ("MAC", "Direction", "Served as", "In phone list", "Size", "Imported"),
                           (130, 150, 200, 200, 80, 140)):
            self.tv_lic.heading(c, text=h)
            self.tv_lic.column(c, width=w)
        self.tv_lic.pack(fill="both", expand=True)
        self.lbl_lic = ttk.Label(f, text="")
        self.lbl_lic.pack(anchor="w", pady=4)

    def refresh_licenses(self):
        self.tv_lic.delete(*self.tv_lic.get_children())
        lics = self.eng.licenses.all()
        for d in lics:
            ph = self.eng.phones.get(d["mac"])
            inlist = "—" if not ph else (f"{ph.get('model') or '?'}  " +
                                         ("✓" if ph.get("direction") == d["direction"] else "direction differs"))
            served = f"{d['mac']}.lic" if d["direction"] == E2M else f"{d['mac']}_M2E.lic"
            self.tv_lic.insert("", "end", iid=f"{d['direction']}|{d['mac']}", values=(
                d["mac"], DIR_LABEL[d["direction"]], served, inlist, f"{d['size']} B",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(d["mtime"]))))
        missing = [p["mac"] for p in self.eng.phones.values()
                   if p.get("direction") == E2M and not self.eng.license_path(p)]
        self.lbl_lic.configure(text=f"{len(lics)} license(s).  Enterprise→MPP phones without a license: "
                                    f"{len(missing)}" + (f"  ({', '.join(missing[:8])}{'…' if len(missing) > 8 else ''})" if missing else ""))

    def import_licenses(self, direction):
        paths = filedialog.askopenfilenames(title=f"{DIR_LABEL[direction]} license zip(s) / .lic files",
                                            filetypes=[("Licenses", "*.zip *.lic"), ("All", "*.*")])
        if not paths:
            return
        added = self.eng.licenses.import_files(paths, direction)
        for mac, d in added:
            self.eng.add_phone(mac, direction=d, save=False)
        self.eng.save_phones()
        self.refresh_all()
        if not added:
            messagebox.showwarning(pe.APP_NAME, "No license files with a MAC address in the name were found.")
        else:
            self.status.set(f"Imported {len(added)} license(s)")
            self.eng.emit("info", f"Imported {len(added)} license(s): " + ", ".join(f"{m}({d})" for m, d in added[:20]))

    def delete_licenses(self):
        sel = self.tv_lic.selection()
        if not sel or not messagebox.askyesno(pe.APP_NAME, f"Delete {len(sel)} license file(s) from this tool?\n"
                                              "Keep Cisco's original zip - licenses are node-locked and not re-issued freely."):
            return
        for iid in sel:
            d, mac = iid.split("|")
            self.eng.licenses.remove(mac, d)
        self.refresh_all()

    # ------------------------------------------------------------ config files tab
    def _build_config_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Config Files")
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="Template:").pack(side="left")
        self.tpl_name = tk.StringVar(value="enterprise_cnf.xml")
        ttk.Radiobutton(top, text="Enterprise  SEP<MAC>.cnf.xml", value="enterprise_cnf.xml",
                        variable=self.tpl_name, command=self.load_template).pack(side="left", padx=4)
        ttk.Radiobutton(top, text="MPP profile  mpp/<mac>.xml", value="mpp_profile.xml",
                        variable=self.tpl_name, command=self.load_template).pack(side="left", padx=4)
        ttk.Button(top, text="Save template", style="Accent.TButton", command=self.save_template).pack(side="left", padx=8)
        ttk.Button(top, text="Reset to default", command=self.reset_template).pack(side="left")
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(top, text="Preview for phone:").pack(side="left")
        self.cb_prev = ttk.Combobox(top, width=16, state="readonly")
        self.cb_prev.pack(side="left", padx=4)
        ttk.Button(top, text="Preview", command=self.preview).pack(side="left")
        ttk.Button(top, text="Export files…", command=self.export_files).pack(side="right")
        ttk.Button(top, text="Open extra folder", command=lambda: os.startfile(pe.EXTRA_DIR)).pack(side="right", padx=4)

        pw = ttk.PanedWindow(f, orient="horizontal")
        pw.pack(fill="both", expand=True, pady=6)
        left = ttk.LabelFrame(pw, text="Template (editable)", padding=4)
        right = ttk.LabelFrame(pw, text="Generated file", padding=4)
        pw.add(left, weight=1)
        pw.add(right, weight=1)
        self.txt_tpl = tk.Text(left, font=("Consolas", 10), wrap="none", undo=True)
        self._text_style(self.txt_tpl)
        self.txt_tpl.pack(fill="both", expand=True)
        self.txt_prev = tk.Text(right, font=("Consolas", 10), wrap="none")
        self._text_style(self.txt_prev)
        self.txt_prev.configure(bg=C["stripe"])
        self.txt_prev.pack(fill="both", expand=True)
        ttk.Label(f, text="URLs that phones are given:  ", foreground=C["muted"]).pack(anchor="w")
        self.lbl_urls = ttk.Label(f, text="", font=("Consolas", 9))
        self.lbl_urls.pack(anchor="w")
        self.load_template()

    def load_template(self):
        self.txt_tpl.delete("1.0", "end")
        self.txt_tpl.insert("1.0", self.eng.template(self.tpl_name.get()))

    def save_template(self):
        self.eng.set_template(self.tpl_name.get(), self.txt_tpl.get("1.0", "end-1c"))
        self.status.set("Template saved")
        self.preview()

    def reset_template(self):
        if messagebox.askyesno(pe.APP_NAME, "Replace the template with the built-in default?"):
            self.eng.reset_template(self.tpl_name.get())
            self.load_template()
            self.preview()

    def preview(self):
        mac = self.cb_prev.get()
        ph = self.eng.phones.get(mac) or {"mac": "001122AABBCC", "model": "8845",
                                          "direction": E2M if self.tpl_name.get().startswith("enterprise") else M2E}
        txt = self.eng.gen_enterprise_cnf(ph) if self.tpl_name.get().startswith("enterprise") else self.eng.gen_mpp_profile(ph)
        self.txt_prev.delete("1.0", "end")
        self.txt_prev.insert("1.0", txt)

    def export_files(self):
        folder = filedialog.askdirectory(title="Folder for SEP<MAC>.cnf.xml, mpp/<mac>.xml and licenses")
        if folder:
            n = self.eng.export_generated(folder)
            self.status.set(f"Exported files for {n} phone(s) to {folder}")
            os.startfile(folder)

    def refresh_config(self):
        macs = sorted(self.eng.phones)
        self.cb_prev.configure(values=macs)
        if macs and self.cb_prev.get() not in macs:
            self.cb_prev.set(macs[0])
        e = self.eng
        self.lbl_urls.configure(text=f"MPP profile: {e.profile_url()}     Enterprise TFTP: {e.tftp_base()}/SEP<MAC>.cnf.xml"
                                     f"     M2E license: {e.file_url('$MAU_M2E.lic')}     E2M license: {e.file_url('$MAU.lic', 'tftp')}")
        self.preview()

    # ------------------------------------------------------------ log tab
    def _build_log_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Log")
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        self.log_filter = {k: tk.BooleanVar(value=True) for k in ("dhcp", "tftp", "http", "info")}
        for k, v in self.log_filter.items():
            ttk.Checkbutton(bar, text=k.upper(), variable=v).pack(side="left", padx=3)
        ttk.Button(bar, text="Clear", command=lambda: self.txt_log.delete("1.0", "end")).pack(side="right")
        ttk.Button(bar, text="Save…", command=self.save_log).pack(side="right", padx=4)
        self.txt_log = tk.Text(f, font=("Consolas", 10), wrap="none")
        self._text_style(self.txt_log, dark=True)
        sb = ttk.Scrollbar(f, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True, pady=4)
        sb.pack(side="right", fill="y")
        for tag, col in (("error", "#ff6b6b"), ("ok", "#7ee08a"), ("bad", "#ffb86b"), ("dhcp", "#8ab4ff"),
                         ("info", "#ffffff"), ("progress", "#888888")):
            self.txt_log.tag_configure(tag, foreground=col)

    def log(self, ts, kind, msg, data):
        cat = kind if kind in self.log_filter else "info"
        if kind == "progress":
            cat = "tftp"
        if kind not in ("error",) and not self.log_filter.get(cat, tk.BooleanVar(value=True)).get():
            return
        tag = kind
        if kind in ("tftp", "http"):
            tag = "ok" if data.get("ok") else "bad"
        line = time.strftime("%H:%M:%S ", time.localtime(ts)) + msg + "\n"
        self.txt_log.insert("end", line, tag)
        if int(self.txt_log.index("end-1c").split(".")[0]) > 5000:
            self.txt_log.delete("1.0", "1000.0")
        self.txt_log.see("end")

    def save_log(self):
        p = filedialog.asksaveasfilename(defaultextension=".log", initialfile="CiscoPhoneMigration.log")
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.txt_log.get("1.0", "end"))

    # ------------------------------------------------------------ help tab
    def _build_help_tab(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Help")
        t = tk.Text(f, font=(F, 10), wrap="word")
        self._text_style(t)
        t.configure(padx=18, pady=14, spacing1=2)
        t.insert("1.0", HELP_TEXT)
        t.configure(state="disabled")
        t.pack(fill="both", expand=True)

    # ------------------------------------------------------------ plumbing
    def _sort(self, tv, col):
        rows = [(tv.set(i, col), i) for i in tv.get_children("")]
        rev = getattr(self, "_sort_rev", False)
        rows.sort(reverse=rev)
        for n, (_v, i) in enumerate(rows):
            tv.move(i, "", n)
        self._sort_rev = not rev

    def refresh_all(self):
        self.refresh_phones()
        self.refresh_firmware()
        self.refresh_licenses()
        self.refresh_config()
        self._update_lights()

    def _poll_events(self):
        phones_dirty = False
        refresh = False
        try:
            for _ in range(400):
                ts, kind, msg, data = self.eng.events.get_nowait()
                if kind == "phone":
                    phones_dirty = True
                    continue
                if kind == "refresh":
                    refresh = True
                    continue
                if kind == "progress":
                    mac = self.eng.mac_for_ip(data.get("ip"))
                    if mac in self.eng.phones:
                        self.eng.phones[mac]["status"] = f"Downloading {data['file']} {data['pct']}%"
                        phones_dirty = True
                    if data["pct"] in (0, 50) or data["pct"] >= 100:
                        self.log(ts, kind, msg, data)
                    continue
                if kind == "vfs":
                    phones_dirty = True
                self.log(ts, kind, msg, data)
                if kind == "error":
                    self.status.set(msg)
        except queue.Empty:
            pass
        if refresh:
            self.root.config(cursor="")
            self.refresh_all()
        elif phones_dirty:
            self.refresh_phones()
            if not hasattr(self, "_last_save") or time.time() - self._last_save > 5:
                self.eng.save_phones()
                self._last_save = time.time()
        self.root.after(250, self._poll_events)

    def on_close(self):
        if any(self.eng.running().values()) and not messagebox.askyesno(pe.APP_NAME, "Stop servers and exit?"):
            return
        self.eng.stop_servers()
        self.eng.save_phones()
        self.root.destroy()


def main():
    root = tk.Tk()
    CiscoPhoneMigrationApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
