#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mesh_roaming_pi.py
==================

Live-Dienst fuer ein OpenWrt-Mesh-Netzwerk (usteer), gedacht zum
Dauerbetrieb als systemd-Dienst auf einem Raspberry Pi (z.B. neben openHAB).

Alle netzwerkspezifischen und variablen Parameter (Router, IPs, AP-
Interface-Namen, Kartenlayout, Schwellwerte, ...) kommen aus EINER
Konfigurationsdatei (JSON, Pfad ueber MESH_ROAMING_CONFIG, Default
/etc/mesh-roaming/config.json) statt aus Konstanten im Code - siehe
examples/config.example.json als Vorlage. Damit laesst sich derselbe
Code fuer ein anderes Mesh/Netzwerk einsetzen, ohne dieses Skript oder die
HTML-Datei zu aendern.

Was der Dienst macht:
- Pollt alle Mesh-Router ueber SSH (ein Hintergrund-Thread je Router), per
  ubus-Abfragen fuer hostapd-Clients, usteer, DHCP-Leases, ARP.
- Fasst die Ergebnisse serverseitig zusammen und erkennt Roam-/Connect-/
  Disconnect-Ereignisse EINMAL zentral (nicht im Browser) -> das
  Ereignis-Log, Nicknames und der letzte bekannte Verbindungsstatus liegen
  in einer SQLite-Datei und sind damit von jedem Geraet im Netz aus
  identisch sichtbar.
- Liefert per HTTP: "/" die Live-Seite (mesh-lageplan-live.html im selben
  Ordner), "/config.json" die netzwerkspezifischen Anzeige-Parameter
  (Router/Kartenlayout/Schwellwerte) fuer die Seite, "/data.json" den
  aktuellen Live-Snapshot, "/api/status" nur die Erreichbarkeit je Router
  (ohne Geraetedaten), "POST /api/rename" zum Umbenennen eines Clients,
  "POST /api/erase" zum sofortigen Loeschen aller Daten einer MAC-Adresse
  (Art. 17 DSGVO).
- Begrenzt die Aufbewahrung personenbezogener, geraetebezogener Daten
  automatisch auf "privacy.retention_days" Tage nach der letzten
  Beobachtung des jeweiligen Geraets (Art. 5 Abs. 1 lit. e DSGVO) und
  fuehrt parallel eine anonyme, stuendliche Zusammenfassung ohne MAC-Adresse
  fort, die fuer Langzeit-Trendanalysen unbegrenzt aufbewahrt werden darf -
  siehe README.md, Abschnitt "Datenschutz-Hinweis (DSGVO)".
- Optional (nur wenn mqtt.broker in der Konfiguration gesetzt ist):
  veroeffentlicht einfache Zusammenfassungs-Metriken per MQTT (optional mit
  Benutzername/Passwort und TLS, ueber mosquitto_pub), z.B. um sie
  wie andere Smarthome-Metriken ueber openHAB in InfluxDB/Grafana
  weiterzuverarbeiten. Die Kernvisualisierung bleibt bewusst AUSSERHALB
  von InfluxDB.

Start (manuell zum Testen, aus dem Projektverzeichnis heraus):
    MESH_ROAMING_CONFIG=./examples/config.example.json python3 src/mesh_roaming_pi.py
Anzeige: http://<pi-ip>:8765/
Als Dienst: siehe systemd/mesh-roaming.service bzw.
docs/deployment-raspbian-openhab.md.

Copyright Benjamin Johann (mesh-roaming-dashboard)
SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""

__version__ = "3.6"  # MESH_ROAMING_VERSION - bei Release mit control/Version abgleichen

import base64
import errno
import hmac
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("MESH_ROAMING_CONFIG", "/etc/mesh-roaming/config.json")

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", re.IGNORECASE)

# Mindestabstand zwischen zwei Durchlaeufen der Speicherbegrenzung
# (_prune_expired) - die eigentliche Pollrate (Default: 1 s) ist dafuer
# unnoetig oft, Minutengenauigkeit reicht fuer den DSGVO-Zweck voellig aus.
_PRUNE_INTERVAL_MS = 60_000


def _hour_bucket(ts_ms):
    """UTC-Stundenbucket (z. B. "2026-10-20T07") fuer die anonyme Statistik."""
    return time.strftime("%Y-%m-%dT%H", time.gmtime(ts_ms / 1000))

# --- Defaults - werden von der Konfigurationsdatei ueberschrieben/ergaenzt --

DEFAULT_CONFIG = {
    "network": {"label": "Mesh-Netzwerk"},
    "ssh": {
        "user": "root",
        "key_path": "/etc/mesh-roaming/id_ed25519",
        "connect_timeout_sec": 5,
        "command_timeout_sec": 8,
        "control_master": True,
        "control_persist": "60s",
    },
    "polling": {"interval_sec": 1},
    # 'password' (#3): optionaler Zugangsschutz (HTTP Basic Auth, beliebiger
    # Benutzername) fuer Live-Seite, /data.json, /config.json und die
    # POST-Schnittstellen. /api/status (nur Erreichbarkeit, fuer LuCI) bleibt
    # offen. Leer/None = keine Anmeldung.
    "http": {"bind": "0.0.0.0", "port": 8765, "password": None},
    "storage": {
        "db_path": "/var/lib/mesh-roaming/state.db",
        "runtime_dir": "/run/mesh-roaming",
    },
    "html_path": None,  # None = mesh-lageplan-live.html neben diesem Skript
    "ap_ifnames": [
        "phy0-ap0", "phy0-ap1", "phy0-ap2", "phy0-ap3",
        "phy1-ap0", "phy1-ap1", "phy1-ap2", "phy1-ap3",
    ],
    "roaming": {
        "reachable_signal_threshold_dbm": -75,
        "shift_amount_min": 0.15,
        "shift_amount_max": 0.70,
        # Sekundaere Sicherheitsgrenze gegen unbegrenztes Wachstum (z. B. bei
        # falsch konfiguriertem "privacy.retention_days" oder sehr hoher
        # Ereignisrate). Die eigentliche, DSGVO-relevante Speicherbegrenzung
        # ist "privacy.retention_days" unten - NICHT diese Zahl: die hier
        # begrenzt nur die Anzahl Eintraege, nicht deren Alter.
        "log_max_entries": 200,
    },
    # Datenschutz/DSGVO: siehe README.md, Abschnitt "Datenschutz-Hinweis
    # (DSGVO)" fuer die vollstaendige Begruendung. Personenbezogene,
    # geraetebezogene Daten (MAC-Adresse, DHCP-Hostname, IP, Nickname,
    # Roaming-Log-Eintraege mit MAC) werden spaetestens "retention_days"
    # Tage NACH DEM LETZTEN BEOBACHTEN dieses Geraets automatisch und
    # dauerhaft geloescht (Art. 5 Abs. 1 lit. e DSGVO, Speicherbegrenzung) -
    # nicht nur aus der Anzeige entfernt, sondern aus der SQLite-Datenbank.
    # "anonymous_stats_enabled" fuehrt parallel dazu eine stuendliche,
    # geraeteunabhaengige Zusammenfassung (Ereignisanzahl + Ø-Signalstaerke
    # je Router/Band) fort, die KEINE MAC-Adresse enthaelt und damit kein
    # personenbezogenes Datum im Sinne der DSGVO ist - diese darf und soll
    # fuer Langzeit-Trendanalysen unbegrenzt aufbewahrt werden, auch nachdem
    # die zugehoerigen Rohdaten laengst geloescht sind.
    # "stats_retention_days" (#3): auch die anonyme Statistik nur begrenzt
    # aufbewahren - in kleinen Haushalten laesst sie sich auf Personen
    # zurueckfuehren (0 = unbegrenzt). "ignore_macs": Sperrliste (Opt-out) -
    # diese Geraete werden nie erfasst; weitere lassen sich in der
    # Weboberflaeche hinzufuegen (in der Datenbank gespeichert).
    "privacy": {
        "retention_days": 7,
        "anonymous_stats_enabled": True,
        "stats_retention_days": 365,
        "ignore_macs": [],
    },
    "signal": {
        "min_dbm": -90,
        "max_dbm": -30,
        "reference_rings_dbm": [-55, -70, -90],
    },
    "map": {
        "viewbox_width": 900,
        "viewbox_height": 600,
        "radius_inner": 16,
        "radius_outer": 100,
        "ssid_colors": ["#5b8dd6", "#d6905b", "#7fbf6b", "#b06bbf", "#5bb0b0", "#c2b95a"],
        # Feste Farbe je SSID (Name -> Hex), unabhaengig von Entdeckungsreihenfolge.
        # SSIDs ohne Eintrag hier fallen auf 'ssid_colors' (nach Reihenfolge) zurueck.
        # Schluessel werden case-insensitiv verglichen. Beispiel:
        # "ssid_colors_by_name": {"MeinWLAN": "#5fb56f", "Gaeste": "#d97b32"}
        "ssid_colors_by_name": {},
    },
    # Kanalauslastung - je Funkkarte (phy; ein Interface je phy wird auf dem
    # Router automatisch gewaehlt, egal ob AP, Client oder Mesh, s.
    # SURVEY_SHELL) per "iw dev <ifname>
    # survey dump" ermittelt und als gleitende Differenz ueber 'interval_sec'
    # neu berechnet (NICHT als Anteil seit Geraete-/Interface-Start - die
    # Zaehler aus dem Kernel sind kumulativ seit Interface-up). own/foreign
    # sind zwei kategoriale Farben, 'rest' ist bewusst ein neutraler,
    # unbunter "Rest-Track" statt einer dritten Kategorialfarbe (keine echte
    # dritte Identitaet, sondern ungenutzte Kapazitaet).
    "channel_util": {
        "interval_sec": 10,
        "colors": {
            "own": "#3987e5",
            "foreign": "#e66767",
            "rest": "#2f3d46",
        },
    },
    # WLAN-Scan der Nachbarkanaele (#13): alle 'interval_sec' Sekunden je
    # Router "iw scan dump" (0 = aus); 'trigger' = wo aktiv gescannt wird
    # (off/clients/all, s. build_scan_cmd); 'own_ssids' = zusaetzlich als
    # eigen geltende SSIDs (die SSIDs/BSSIDs der eigenen AP-Interfaces werden
    # automatisch erkannt); Netze, die laenger als 'max_age_sec' nicht mehr
    # gesehen wurden, fallen heraus.
    "scan": {
        "interval_sec": 60,
        "trigger": "all",
        "own_ssids": [],
        "max_age_sec": 900,
        # rotierender Scan (#17): je Durchlauf und Funkkarte so viele Kanaele
        "channels_per_cycle": 4,
    },
    # Verbindungen zwischen den Routern (#4): Abfrage alle 'interval_sec'
    # Sekunden (0 = aus) - batman-adv, 802.11s, LAN (Bridge-Tabelle)
    "links": {
        "interval_sec": 30,
        # Switches (#22) alle 'switch_interval_sec' Sekunden auslesen
        "switch_interval_sec": 60,
    },
    # Kanalplan: 'avoid_dfs' = DFS-Kanaele (5250-5730 MHz) mit Abschlag
    # bewerten (Radar erzwingt einen Kanalwechsel). Standard aus - wer nie
    # ein Radar-Ereignis sieht, verschenkt sonst gute Kanaele.
    # 'avoid_unii3' = Kanaele 149-165 nicht empfehlen (#18): in der EU nur
    # 25 mW, viele Geraete mit aelterer Laenderliste sehen Netze dort nicht.
    "plan": {
        "avoid_dfs": False,
        "avoid_unii3": True,
    },
    # Weitere Kartenpunkte, z. B. ein Switch (#4): [{"id", "name", "map_x",
    # "map_y", "type": "switch"}]. LAN-Verbindungen, hinter denen mehrere
    # Router haengen, enden an einem Switch-Punkt.
    "map_nodes": [],
    # Switches (#22): [{"id", "name", "model", "ports": 8, "map_x": None,
    # "method": "none"|"nsdp"|"snmp", "ip", "snmp_community", "snmp_version":
    # "2c"|"1", "port_labels": {"1": "Internet"}, "links": [{"port": 8,
    # "switch": "<id>", "peer_port": 1}]}]. Router: "switch"/"switch_port".
    "switches": [],
    "routers": [],
    # Benutzername/Passwort und TLS sind optional - leer/None = anonym bzw.
    # unverschluesselt. "port": None = Standardport (1883, mit TLS 8883).
    # "tls_cafile": None = System-Zertifikate aus "tls_capath" verwenden.
    "mqtt": {
        "broker": None,
        "port": None,
        "base_topic": "mesh-roaming",
        "publish_interval_sec": 10,
        "username": None,
        "password": None,
        "tls": False,
        "tls_cafile": None,
        "tls_capath": "/etc/ssl/certs",
        "tls_insecure": False,
        # False (#3): nur die Gesamtzahl der Clients senden
        # (<base>/clients_total), nicht je Router - sonst zeigt die Zeitreihe
        # in openHAB/InfluxDB, wann in welchem Raum jemand war.
        "clients_per_router": True,
    },
}


def deep_merge(base, override):
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def load_config(path):
    if not os.path.isfile(path):
        raise SystemExit(
            "Konfigurationsdatei nicht gefunden: %s\n"
            "mesh-roaming-config.example.json als Vorlage nehmen, nach %s kopieren "
            "und an das jeweilige Netzwerk anpassen." % (path, path)
        )
    with open(path, "r", encoding="utf-8") as f:
        try:
            user_cfg = json.load(f)
        except json.JSONDecodeError as e:
            raise SystemExit("Konfigurationsdatei %s ist kein gueltiges JSON: %s" % (path, e))

    cfg = deep_merge(DEFAULT_CONFIG, user_cfg)

    routers = cfg.get("routers") or []
    if not routers:
        raise SystemExit(
            "Konfiguration %s enthaelt keine Router (Schluessel 'routers' ist leer)." % path
        )
    seen_ids = set()
    for r in routers:
        for field in ("id", "ip"):
            if not r.get(field):
                raise SystemExit("Router-Eintrag ohne '%s' in %s: %r" % (field, path, r))
        if r["id"] in seen_ids:
            raise SystemExit("Router-ID doppelt vergeben in %s: %s" % (path, r["id"]))
        seen_ids.add(r["id"])
        r.setdefault("name", r["id"])
        r.setdefault("room", r["id"])
        r.setdefault("map_x", 0)
        r.setdefault("map_y", 0)
        r.setdefault("mgmt_ips", [])
        # "local": true markiert den Router, auf dem der Dienst selbst laeuft
        # (Betrieb direkt auf einem Mesh-Router statt auf einem
        # separaten Pi). Fuer diesen Eintrag wird KEINE SSH-Verbindung
        # aufgebaut, die ubus-Abfrage laeuft direkt lokal - spart eine
        # SSH-Verbindung und funktioniert auch ohne eigenen Schluessel-Eintrag
        # in den eigenen authorized_keys. Bei allen anderen Setups (Dienst auf
        # separatem Pi) bleibt dieses Feld ueberall false/weggelassen.
        r.setdefault("local", False)
        # "role": "ap" (Standard) = Access Point mit Clients/Roaming;
        # "sensor" = Messpunkt, z. B. ein Router, der nur als WLAN-Client im
        # Netz haengt - von ihm wird nur die Kanalauslastung abgefragt (keine
        # Clients, DHCP-Leases oder ARP-Tabelle, s. build_remote_cmd()).
        r.setdefault("role", "ap")
        if r["role"] not in ROLES:
            raise SystemExit("Router %s in %s: unbekannte Rolle %r (erlaubt: %s)"
                             % (r["id"], path, r["role"], ", ".join(ROLES)))
        r.setdefault("switch", None)
        r.setdefault("switch_port", None)

    seen_sw = set()
    switches = []
    for s in cfg.get("switches") or []:
        if not s.get("id") or s["id"] in seen_sw or s.get("disabled"):
            continue
        seen_sw.add(s["id"])
        s.setdefault("name", s["id"])
        try:
            s["ports"] = max(1, min(64, int(s.get("ports") or 8)))
        except (TypeError, ValueError):
            s["ports"] = 8
        if s.get("method") not in SWITCH_METHODS:
            s["method"] = "none"
        s["port_labels"] = {str(k): str(v) for k, v in (s.get("port_labels") or {}).items() if v}
        s["links"] = [l for l in (s.get("links") or []) if isinstance(l, dict) and l.get("switch")]
        switches.append(s)
    cfg["switches"] = switches

    if not cfg.get("ap_ifnames"):
        raise SystemExit("Konfiguration %s: 'ap_ifnames' ist leer." % path)
    if not cfg["ssh"].get("key_path"):
        raise SystemExit("Konfiguration %s: 'ssh.key_path' fehlt." % path)
    if not cfg.get("html_path"):
        cfg["html_path"] = os.path.join(BASE_DIR, "mesh-lageplan-live.html")

    return cfg


# --- Aus der Konfiguration abgeleitete Laufzeit-Werte (siehe main()) -------

ROLES = ("ap", "sensor")
SWITCH_METHODS = ("none", "nsdp", "snmp")

CONFIG = None
ROUTERS = {}          # id -> {ip, name, room, map_x, map_y, mgmt_ips, role}
AP_IFNAMES = []
UTIL_WINDOW_SEC = 10.0
REMOTE_CMDS = {}      # Rolle -> Befehlszeile (s. build_remote_cmd)
SCAN_INTERVAL_SEC = 60.0
SCAN_TRIGGER = "all"
SCAN_PER_CYCLE = 4
PLAN_AVOID_DFS = False
PLAN_AVOID_UNII3 = True
SCAN_OWN_SSIDS = set()
SCAN_MAX_AGE_SEC = 900.0
LINKS_INTERVAL_SEC = 30.0
MAP_NODES = []
SWITCHES = []
SWITCH_INTERVAL_SEC = 60.0
SSH_USER = "root"
SSH_KEY = ""
SSH_CONNECT_TIMEOUT = 5
SSH_COMMAND_TIMEOUT = 8
USE_CONTROL_MASTER = True
CONTROL_PERSIST = "60s"
POLL_INTERVAL_SEC = 1.0
HTTP_BIND = "0.0.0.0"
HTTP_PORT = 8765
HTTP_PASSWORD = None
STATS_RETENTION_MS = 365 * 86400_000
IGNORE_MACS = set()
MQTT_CLIENTS_PER_ROUTER = True
DB_PATH = "/var/lib/mesh-roaming/state.db"
RUNTIME_DIR = "/run/mesh-roaming"
HTML_PATH = ""
LOG_MAX = 200
MQTT_BROKER = None
MQTT_PORT = None
MQTT_BASE_TOPIC = "mesh-roaming"
MQTT_PUBLISH_INTERVAL_SEC = 10.0
MQTT_USERNAME = None
MQTT_PASSWORD = None
MQTT_TLS = False
MQTT_TLS_CAFILE = None
MQTT_TLS_CAPATH = "/etc/ssl/certs"
MQTT_TLS_INSECURE = False

STATE = None  # wird in main() gesetzt


# Kanalauslastung: Survey-Daten sind eine Eigenschaft der Funkkarte (phy) und
# ihres aktuellen Kanals, nicht eines einzelnen Interfaces - jedes Interface
# derselben phy liefert dieselben Zaehler. Deshalb wird auf dem Router je phy
# das erste Interface aus "iw dev" genommen, egal ob AP ("type AP"), Client
# ("type managed", z. B. phy1-sta0), Mesh oder Monitor. So funktioniert die
# Messung auch auf einem Router, der nur als WLAN-Client im Netz haengt, und
# mit beliebigen Interface-Namen (wlan0, mesh0, ...). Je phy entsteht ein
# Abschnitt "===SURVEY <phy> <ifname> <typ>===", bei Client-/AP-Interfaces
# gefolgt von "SSID=<name>" (das Netz, in dem der Messpunkt Client ist) und
# "DRIVER=<treiber>" (z. B. ath9k, mt7915e - zeigt, ob der Chip eigenen und
# fremden Verkehr trennen kann, #10).
SURVEY_SHELL = (
    "iw dev 2>/dev/null | awk '"
    "/^phy#/{p=\"phy\" substr($1,5)} "
    "$1==\"Interface\"{i=$2; s=\"\"} "
    "$1==\"ssid\"{s=substr($0, index($0, \"ssid \")+5)} "
    "$1==\"type\"{if(!(p in seen)){seen[p]=1; print p, i, $2, s}}' "
    "| while read p i t s; do echo \"===SURVEY $p $i $t===\"; "
    "[ -n \"$s\" ] && echo \"SSID=$s\"; "
    "d=$(readlink /sys/class/ieee80211/$p/device/driver 2>/dev/null); "
    "[ -n \"$d\" ] && echo \"DRIVER=${d##*/}\"; "
    "iw dev \"$i\" survey dump 2>/dev/null; done"
)


# Eigener Verkehr je Funkkarte (#11): Fuer JEDES WLAN-Interface die
# Sende-/Empfangszeit je verbundener Station aus "iw dev <if> station dump"
# (mac80211-Airtime-Zaehler "rx duration"/"tx duration" in Mikrosekunden,
# kumulativ). Beim AP sind das alle Clients, beim Messpunkt (Client) der AP,
# mit dem er verbunden ist. Ausgegeben werden nur Station-Zeile (MAC als
# Schluessel fuer die Differenzbildung - wird weder gespeichert noch
# angezeigt), die beiden Zeiten und das Signal (fuer den Signal-Rausch-
# Abstand eines Client-Interfaces, #12).
STATION_SHELL = (
    "iw dev 2>/dev/null | awk '"
    "/^phy#/{p=\"phy\" substr($1,5)} "
    "$1==\"Interface\"{print p, $2}' "
    "| while read p i; do echo \"===STA $p $i===\"; "
    "iw dev \"$i\" station dump 2>/dev/null "
    "| grep -E '^Station|rx duration|tx duration|signal:'; done"
)


def build_remote_cmd(role="ap"):
    parts = []
    if role != "sensor":
        # Messpunkte ("sensor") haben keine eigenen Clients - von ihnen werden
        # bewusst KEINE Client-Listen, DHCP-Leases oder ARP-Tabellen abgefragt
        # (Datenminimierung, s. README "Datenschutz").
        parts += ["echo ===WIRELESS===", "ubus call network.wireless status"]
        for ifname in AP_IFNAMES:
            parts.append("echo ===HOSTAPD-%s===" % ifname)
            parts.append("ubus call hostapd.%s get_clients 2>/dev/null" % ifname)
        parts.append("echo ===USTEER===")
        parts.append("ubus call usteer get_clients 2>/dev/null")
        parts.append("echo ===LEASES===")
        parts.append("cat /tmp/dhcp.leases 2>/dev/null")
        parts.append("echo ===ARP===")
        parts.append("cat /proc/net/arp 2>/dev/null")
    parts.append("echo ===SURVEYS===")
    parts.append(SURVEY_SHELL)
    parts.append("echo ===STATIONS===")
    parts.append(STATION_SHELL)
    parts.append("echo ===DONE===")
    return "; ".join(parts)


def known_hosts_path():
    return os.path.join(os.path.dirname(DB_PATH) or ".", "known_hosts")


def build_ssh_cmd(router_ip, remote_cmd):
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=%d" % int(SSH_CONNECT_TIMEOUT),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=%s" % known_hosts_path(),
        "-i", SSH_KEY,
    ]
    if USE_CONTROL_MASTER:
        cmd += [
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=%s/cm-%%r@%%h:%%p" % RUNTIME_DIR,
            "-o", "ControlPersist=%s" % CONTROL_PERSIST,
        ]
    cmd += ["%s@%s" % (SSH_USER, router_ip), remote_cmd]
    return cmd


# ---- Parsing der Router-Ausgaben -----------------------------------------

# "iw dev <ifname> survey dump"-Ausgabe. Felder sind seit Interface-Up
# kumulierte Millisekunden - "channel BSS receive time" (NL80211_SURVEY_INFO_
# TIME_BSS_RX) ist der neueste der Werte und nicht auf jedem Treiber verfuegbar
# (auf mt76-basierten Geraeten erwartet, auf aelteren ath9k-Chipsaetzen
# ggf. nicht) - fehlt er, bleibt "own"/"foreign" fuer dieses Interface None
# ("nicht verfuegbar" in der Anzeige), siehe _compute_util().
_SURVEY_FIELD_RE = {
    "active_ms": re.compile(r"channel active time:\s*([0-9]+)\s*ms"),
    "busy_ms": re.compile(r"channel busy time:\s*([0-9]+)\s*ms"),
    "receive_ms": re.compile(r"channel receive time:\s*([0-9]+)\s*ms"),
    "transmit_ms": re.compile(r"channel transmit time:\s*([0-9]+)\s*ms"),
    "bss_receive_ms": re.compile(r"channel BSS receive time:\s*([0-9]+)\s*ms"),
}
_SURVEY_NOISE_RE = re.compile(r"noise:\s*(-?[0-9]+)\s*dBm")
_SURVEY_FREQ_RE = re.compile(r"frequency:\s*([0-9]+)\s*MHz\s*\[in use\]")
_SURVEY_HEAD_RE = re.compile(r"^===SURVEY (\S+) (\S+) (\S+)===$")


def band_for_freq(freq_mhz):
    """'2g'/'5g'/'6g' aus der Mittenfrequenz (unabhaengig vom Interface-Typ)."""
    if not freq_mhz:
        return None
    if freq_mhz < 3000:
        return "2g"
    if freq_mhz < 5925:
        return "5g"
    return "6g"


def channel_for_freq(freq_mhz):
    if not freq_mhz:
        return None
    if freq_mhz == 2484:
        return 14
    if freq_mhz < 3000:
        return (freq_mhz - 2407) // 5
    if freq_mhz < 5925:
        return (freq_mhz - 5000) // 5
    return (freq_mhz - 5950) // 5


def _parse_one_survey_block(section_lines):
    # "survey dump" listet einen Block je bekanntem Kanal; uns interessiert nur
    # der aktuell genutzte ("[in use]" hinter der Frequenz).
    blocks = []
    current = []
    for line in section_lines:
        if line.strip().startswith("Survey data from"):
            if current:
                blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)
    for block in blocks:
        text = "\n".join(block)
        freq_match = _SURVEY_FREQ_RE.search(text)
        if not freq_match:
            continue
        out = {"freq_mhz": int(freq_match.group(1))}
        for key, rx in _SURVEY_FIELD_RE.items():
            m = rx.search(text)
            out[key] = int(m.group(1)) if m else None
        m = _SURVEY_NOISE_RE.search(text)
        out["noise_dbm"] = int(m.group(1)) if m else None
        return out
    return None


def parse_survey_output(lines):
    """Abschnitte "===SURVEY <phy> <ifname> <typ>===" (s. SURVEY_SHELL) ->
    {phy: sample oder None}. sample enthaelt zusaetzlich ifname, iftype,
    ssid (falls vorhanden), band und channel."""
    result = {}
    blocks = []
    current = None
    for line in lines:
        stripped = line.strip()
        m = _SURVEY_HEAD_RE.match(stripped)
        if m:
            current = {"phy": m.group(1), "ifname": m.group(2), "iftype": m.group(3), "ssid": None,
                       "driver": None, "lines": []}
            blocks.append(current)
            continue
        if stripped in ("===DONE===", "===STATIONS===") or stripped.startswith("===STA "):
            current = None
            continue
        if current is not None:
            if stripped.startswith("SSID=") and not current["lines"]:
                current["ssid"] = stripped[5:] or None
            elif stripped.startswith("DRIVER=") and not current["lines"]:
                current["driver"] = stripped[7:] or None
            else:
                current["lines"].append(line)
    for b in blocks:
        sample = _parse_one_survey_block(b["lines"])
        if sample is not None:
            sample.update({
                "ifname": b["ifname"], "iftype": b["iftype"], "ssid": b["ssid"],
                "driver": b["driver"],
                "band": band_for_freq(sample["freq_mhz"]),
                "channel": channel_for_freq(sample["freq_mhz"]),
            })
        result[b["phy"]] = sample
    return result


_STA_HEAD_RE = re.compile(r"^===STA (\S+) (\S+)===$")
_STA_MAC_RE = re.compile(r"^Station\s+([0-9a-fA-F:]{17})")
_STA_RX_DUR_RE = re.compile(r"rx duration:\s*([0-9]+)\s*us")
_STA_TX_DUR_RE = re.compile(r"tx duration:\s*([0-9]+)\s*us")
_STA_SIGNAL_RE = re.compile(r"^signal:\s*(-?[0-9]+)")


def parse_station_output(lines):
    """Abschnitte "===STA <phy> <ifname>===" (s. STATION_SHELL) ->
    {phy: {"<ifname>|<mac>": {"rx_us", "tx_us", "signal_dbm", "ifname"}}}.
    Fehlende Werte (Treiber ohne Airtime-Zaehler) bleiben None."""
    result = {}
    phy = ifname = None
    sta = None
    for line in lines:
        s = line.strip()
        m = _STA_HEAD_RE.match(s)
        if m:
            phy, ifname = m.group(1), m.group(2)
            result.setdefault(phy, {})
            sta = None
            continue
        if s.startswith("===") or phy is None:
            phy = None if s.startswith("===") else phy
            sta = None
            continue
        m = _STA_MAC_RE.match(s)
        if m:
            sta = {"rx_us": None, "tx_us": None, "signal_dbm": None, "ifname": ifname}
            result[phy]["%s|%s" % (ifname, m.group(1).lower())] = sta
            continue
        if sta is None:
            continue
        m = _STA_RX_DUR_RE.search(s)
        if m:
            sta["rx_us"] = int(m.group(1))
            continue
        m = _STA_TX_DUR_RE.search(s)
        if m:
            sta["tx_us"] = int(m.group(1))
            continue
        m = _STA_SIGNAL_RE.match(s)
        if m:
            sta["signal_dbm"] = int(m.group(1))
    return result


def get_section(lines, start_marker, end_marker):
    start_idx = None
    end_idx = None
    for i, line in enumerate(lines):
        if start_idx is None and line.strip() == start_marker:
            start_idx = i + 1
            continue
        if start_idx is not None and line.strip() == end_marker:
            end_idx = i
            break
    if start_idx is None:
        return []
    if end_idx is None:
        end_idx = len(lines)
    return lines[start_idx:end_idx]


def convert_router_output(lines):
    router_result = {}
    names = {}
    ips = {}

    wireless_lines = get_section(lines, "===WIRELESS===", "===HOSTAPD-%s===" % AP_IFNAMES[0])
    iface_info = {}
    wireless_text = "\n".join(wireless_lines).strip()
    if wireless_text:
        try:
            wireless = json.loads(wireless_text)
            for radio in wireless.values():
                band = (radio.get("config") or {}).get("band")
                for iface in radio.get("interfaces", []):
                    cfg = iface.get("config") or {}
                    if cfg.get("mode") == "ap" and cfg.get("ssid"):
                        iface_info[iface.get("ifname")] = {"ssid": cfg["ssid"], "band": band}
        except Exception:
            pass

    ssids_out = {}
    for i, ifname in enumerate(AP_IFNAMES):
        start_marker = "===HOSTAPD-%s===" % ifname
        end_marker = "===HOSTAPD-%s===" % AP_IFNAMES[i + 1] if i < len(AP_IFNAMES) - 1 else "===USTEER==="
        section_text = "\n".join(get_section(lines, start_marker, end_marker)).strip()
        if not section_text:
            continue
        try:
            parsed = json.loads(section_text)
        except Exception:
            continue
        clients = parsed.get("clients") if isinstance(parsed, dict) else None
        if not clients:
            continue
        info = iface_info.get(ifname)
        ssid_name = info["ssid"] if info else "Unbekannt (%s)" % ifname
        band = info["band"] if info else None
        bucket = ssids_out.setdefault(ssid_name, {"clients": {}})
        for mac_raw, c in clients.items():
            mac = mac_raw.lower()
            signal = None
            if isinstance(c, dict):
                for field in ("signal", "rssi", "signal_avg"):
                    if c.get(field) is not None:
                        signal = c[field]
                        break
            bucket["clients"][mac] = {"signal": signal, "band": band, "ifname": ifname}
    router_result["ssids"] = ssids_out

    usteer_text = "\n".join(get_section(lines, "===USTEER===", "===LEASES===")).strip()
    if usteer_text:
        try:
            router_result["usteer_raw"] = json.loads(usteer_text)
        except Exception:
            pass

    for line in get_section(lines, "===LEASES===", "===ARP==="):
        parts = line.strip().split()
        if len(parts) >= 4 and MAC_RE.match(parts[1]):
            mac = parts[1].lower()
            if parts[2]:
                ips[mac] = parts[2]
            if parts[3] and parts[3] != "*":
                names[mac] = parts[3]

    for line in get_section(lines, "===ARP===", "===SURVEYS==="):
        if line.strip().startswith("IP address"):
            continue
        parts = line.strip().split()
        if len(parts) >= 4 and MAC_RE.match(parts[3]) and parts[3] != "00:00:00:00:00:00":
            mac = parts[3].lower()
            ips.setdefault(mac, parts[0])

    # Kanalauslastung je phy; das Band ergibt sich aus der Frequenz (s.
    # parse_survey_output) - funktioniert damit auch fuer Client-Interfaces,
    # die in iface_info (nur AP-Interfaces) gar nicht vorkommen.
    survey = {phy: s for phy, s in parse_survey_output(lines).items() if s is not None}
    for phy, stations in parse_station_output(lines).items():
        if phy in survey:
            survey[phy]["stations"] = stations

    return router_result, names, ips, survey


def filter_ignored(router_result, names, ips, survey, ignored):
    """Sperrliste (#3): Daten gesperrter Geraete verwerfen, bevor sie
    gespeichert oder ausgewertet werden (Clients, usteer, DHCP/ARP, Stationen
    der Kanalauslastung)."""
    if not ignored:
        return
    for bucket in (router_result.get("ssids") or {}).values():
        clients = bucket.get("clients") or {}
        for mac in [m for m in clients if m.lower() in ignored]:
            del clients[mac]
    raw = router_result.get("usteer_raw")
    if isinstance(raw, dict):
        for mac in [m for m in raw if str(m).lower() in ignored]:
            del raw[mac]
    for d in (names, ips):
        for mac in [m for m in d if m.lower() in ignored]:
            del d[mac]
    for s in (survey or {}).values():
        st = s.get("stations") or {}
        for key in [k for k in st if k.split("|")[-1].lower() in ignored]:
            del st[key]


def check_ssh_key_permissions():
    """#3: Wer den SSH-Schluessel hat, hat die Router (root). Warnen, wenn
    er fuer andere lesbar ist (ssh selbst verweigert ihn dann ohnehin)."""
    try:
        mode = os.stat(SSH_KEY).st_mode & 0o777
    except (OSError, TypeError):
        return
    if os.name == "posix" and mode & 0o077:
        print("WARNUNG: SSH-Schluessel %s hat die Rechte %o - nur fuer den Dienst lesbar machen: chmod 600 %s"
              % (SSH_KEY, mode, SSH_KEY), file=sys.stderr, flush=True)


# ---- WLAN-Scan: Auslastung der Nachbarkanaele (#13) ----------------------
#
# Zyklisch je Router, je Funkkarte ein Interface (bevorzugt Client, sonst
# AP), rotierend je Durchlauf einige Kanaele, blockierend gescannt (#17).
# Wo aktiv gescannt wird:
#   off     - nie aktiv scannen, nur vorhandene Ergebnisse auswerten
#   clients - nur auf Client-Interfaces (Messpunkte); dort scannt
#             wpa_supplicant ohnehin, die Verbindung bleibt praktisch ungestoert
#   all     - zusaetzlich auf AP-Interfaces ("ap-force"); die Funkkarte
#             verlaesst dafuer kurz ihren Kanal (kurze Pause fuer die Clients)
# Ausserdem meldet jeder Router die BSSID/SSID seiner eigenen AP-Interfaces
# ("OWNAP") und die SSID, mit der seine Client-Interfaces verbunden sind
# ("OWNSSID", z. B. das Firmennetz eines Messpunkts, #15), damit eigene und
# fremde Netze automatisch unterschieden werden.
# Ausgegeben werden nur die fuer die Auswertung noetigen Zeilen.
SCAN_GREP = ("^BSS |freq:|signal:|last seen:|SSID:|DS Parameter set|operation:|"
             "primary channel|secondary channel offset|channel width|"
             "center freq segment|station count|channel utili")


def build_scan_cmd(trigger="all", cycle=0, per_cycle=4):
    """Scan-Kommando fuer einen Durchlauf (#17).

    Vorher meldet der Router seine eigenen Interfaces:
      OWNAP   <bssid> <freq> <breite> <center1> <ssid>   (AP-Interfaces)
      OWNMESH <mac> <freq> <breite> <center1> <ifname>  (802.11s)
      OWNSSID <ssid>                                    (Client verbunden mit)
      UCIW wireless.<sektion>.<option>='<wert>'         (#20: nur mode, mesh_id,
                         device, disabled, band, hwmode, channel - keine Schluessel)
    Dann je Funkkarte ein Interface (Client vor AP; Mesh-Interfaces scannen
    nicht): die unterstuetzten, nicht deaktivierten Kanaele (FREQS) und davon
    die naechsten 'per_cycle' ('cycle' zaehlt die Durchlaeufe je Router).
    Diese werden - sofern laut 'trigger' erlaubt - BLOCKIEREND gescannt und
    sofort ausgegeben (vorher: trigger + dump im naechsten Durchlauf, dabei
    waren Netze auf fremden Kanaelen nach 30 s schon wieder verfallen).
    """
    own = (
        "iw dev 2>/dev/null | awk '"
        "$1==\"Interface\"{i=$2; a=\"\"; s=\"\"; t=\"\"} "
        "$1==\"addr\"{a=$2} "
        "$1==\"ssid\"{s=substr($0, index($0, \"ssid \")+5)} "
        "$1==\"type\"{t=$2; if(t==\"managed\" && s!=\"\") print \"OWNSSID \" s} "
        "$1==\"channel\"{f=$3; sub(/\\(/, \"\", f); w=\"-\"; c=\"-\"; "
        "for(k=1;k<=NF;k++){if($k==\"width:\") w=$(k+1); if($k==\"center1:\") c=$(k+1)} "
        "if(t==\"AP\") print \"OWNAP\", a, f, w, c, s; "
        "if(t==\"mesh\") print \"OWNMESH\", a, f, w, c, i} "
        "$1==\"txpower\"{print \"OWNTX\", a, $2}'"
    )
    pick = (
        "iw dev 2>/dev/null | awk '"
        "/^phy#/{p=\"phy\" substr($1,5)} "
        "$1==\"Interface\"{i=$2} "
        "$1==\"type\"{t=$2; "
        "if(t==\"managed\" && !(p in man)){man[p]=1; best[p]=i\" \"t} "
        "else if(t==\"AP\" && !(p in best)){best[p]=i\" \"t}} "
        "END{for(p in best) print p, best[p]}'"
    )
    active = {
        "off": "act=",
        "clients": "act=; [ \"$t\" = managed ] && act=1",
        "all": "act=1; [ \"$t\" = AP ] && force=ap-force",
    }.get(trigger, "act=")
    freqs = (
        "F=$(iw phy \"$p\" info 2>/dev/null | awk '/\\* [0-9.]+ MHz \\[[0-9]+\\]/ && !/disabled/"
        "{f=$2; sub(/\\..*/, \"\", f); print f}' | sort -un | tr '\\n' ' '); "
        "S=$(echo $F | tr ' ' '\\n' | awk -v c=%d -v k=%d '{a[NR-1]=$1} END{n=NR; if(!n) exit; "
        "s=(c*k)%%n; for(j=0;j<k && j<n;j++) printf \"%%s \", a[(s+j)%%n]}'); "
        # Hoechstleistung je Kanal (#19, nur als Hinweis im Kanalplan)
        "W=$(iw phy \"$p\" info 2>/dev/null | awk '/\\* [0-9.]+ MHz \\[[0-9]+\\]/ && !/disabled/ "
        "&& match($0, /\\([0-9.]+ dBm\\)/){f=$2; sub(/\\..*/, \"\", f); "
        "print f \":\" substr($0, RSTART+1, RLENGTH-6)}' | tr '\\n' ' '); "
        # "no IR" (#18): der Router darf dort nicht selbst senden, also auch
        # kein Netz aufmachen - weiter (passiv) scannen, aber nie empfehlen
        "N=$(iw phy \"$p\" info 2>/dev/null | awk '/\\* [0-9.]+ MHz \\[[0-9]+\\]/ && !/disabled/ "
        "&& /no IR|passive scan/{f=$2; sub(/\\..*/, \"\", f); print f}' | tr '\\n' ' ')"
    ) % (int(cycle), int(per_cycle))
    # Mesh-Konfiguration (#20): Router mit gleicher mesh_id im gleichen Band
    # bilden eine Mesh-Gruppe, auch wenn die Verbindung gerade nicht steht.
    # Bewusst nur diese Optionen - Passwoerter/Schluessel verlassen den
    # Router nicht.
    uciw = ("uci -q show wireless 2>/dev/null | grep -E "
            "'^wireless\\.[^.=]+\\.(mode|mesh_id|device|disabled|band|hwmode|channel)=' | sed 's/^/UCIW /'")
    return "; ".join([
        "echo ===SCAN-OWN===",
        own,
        uciw,
        pick + " | while read p i t; do force=; " + active + "; " + freqs + "; "
        "echo \"===SCAN $p $i $t===\"; echo \"FREQS $F\"; echo \"FREQPWR $W\"; echo \"FREQNOIR $N\"; "
        "if [ -n \"$act\" ] && [ -n \"$S\" ]; then echo \"SCANNED $S\"; "
        "iw dev \"$i\" scan $force freq $S 2>/dev/null | grep -E '" + SCAN_GREP + "'; "
        "else iw dev \"$i\" scan dump 2>/dev/null | grep -E '" + SCAN_GREP + "'; fi; done",
        "echo ===DONE===",
    ])


_SCAN_BSS_RE = re.compile(r"^BSS ([0-9a-fA-F:]{17})")
_SCAN_FREQ_RE = re.compile(r"^freq:\s*([0-9]+)")
_SCAN_SIGNAL_RE = re.compile(r"^signal:\s*(-?[0-9]+)")
_SCAN_SEEN_RE = re.compile(r"^last seen:\s*([0-9]+)\s*ms")
_SCAN_DS_RE = re.compile(r"DS Parameter set: channel ([0-9]+)")
_SCAN_OFFSET_RE = re.compile(r"secondary channel offset:\s*(\S+)")
_SCAN_WIDTH_RE = re.compile(r"\* channel width:\s*([0-9]+)")
_SCAN_SEG1_RE = re.compile(r"center freq segment 1:\s*([0-9]+)")
_SCAN_SEG2_RE = re.compile(r"center freq segment 2:\s*([0-9]+)")
_SCAN_STACOUNT_RE = re.compile(r"station count:\s*([0-9]+)")
_SCAN_UTIL_RE = re.compile(r"channel utili[sz]ation:\s*([0-9]+)/255")


def parse_scan_output(lines):
    """-> (liste der Netze, {bssid: ssid} der eigenen AP-Interfaces, info).
    info: {"self": eigene AP-/Mesh-Interfaces mit Kanal, "freqs": unterstuetzte
    Frequenzen, "scanned": in diesem Durchlauf aktiv gescannte Frequenzen}.
    Netz: {bssid, freq, signal, ssid, last_seen_ms, offset, vht_width,
    seg1, seg2, sta_count, util_pct}."""
    nets = []
    own = {}
    info = {"self": [], "freqs": [], "scanned": [], "maxpower": {}, "noir": []}
    wireless = {}
    txpower = {}
    cur = None
    block = None   # aktueller Operation-Block ("HT", "VHT", "HE", ...)
    for raw in lines:
        s = raw.strip()
        if s.startswith("UCIW "):
            key, _, val = s[5:].partition("=")
            parts = key.split(".")
            if len(parts) == 3 and parts[0] == "wireless":
                if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
                    val = val[1:-1].replace("'\\''", "'")
                wireless.setdefault(parts[1], {})[parts[2]] = val
            continue
        if s.startswith("OWNSSID "):
            # verbundenes Netz eines Client-Interfaces: SSID als eigen (der
            # Schluessel ist keine echte BSSID und passt nie auf ein Netz)
            name = s[8:]
            if name:
                own["ssid:" + name] = name
            continue
        if s.startswith("OWNAP ") or s.startswith("OWNMESH "):
            # OWNAP <bssid> <freq> <breite> <center1> <ssid> bzw.
            # OWNMESH <mac> <freq> <breite> <center1> <ifname> (#17)
            parts = s.split(" ", 5)
            if len(parts) >= 2 and len(parts[1]) == 17:
                kind = "ap" if parts[0] == "OWNAP" else "mesh"
                name = parts[5] if len(parts) > 5 else ""
                if kind == "ap":
                    own[parts[1].lower()] = name
                try:
                    freq = int(float(parts[2]))
                except (IndexError, ValueError):
                    freq = None
                width = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
                center = int(float(parts[4])) if len(parts) > 4 and parts[4].replace(".", "", 1).isdigit() else None
                if freq:
                    info["self"].append({"kind": kind, "bssid": parts[1].lower(), "name": name, "freq": freq,
                                         "width": width, "center": center})
            continue
        if s.startswith("OWNTX "):
            parts = s.split()
            try:
                txpower[parts[1].lower()] = float(parts[2])
            except (IndexError, ValueError):
                pass
            continue
        if s.startswith("FREQNOIR"):
            info["noir"].extend(int(x) for x in s.split()[1:] if x.isdigit())
            continue
        if s.startswith("FREQPWR"):
            for item in s.split()[1:]:
                fr, _, pw = item.partition(":")
                try:
                    info["maxpower"][int(fr)] = float(pw)
                except ValueError:
                    pass
            continue
        if s.startswith("FREQS ") or s.startswith("SCANNED "):
            vals = [int(x) for x in s.split()[1:] if x.isdigit()]
            info["freqs" if s.startswith("FREQS ") else "scanned"].extend(vals)
            continue
        if s.startswith("==="):
            cur = None
            continue
        m = _SCAN_BSS_RE.match(s)
        if m:
            cur = {"bssid": m.group(1).lower(), "freq": None, "signal": None, "ssid": "",
                   "last_seen_ms": 0, "offset": None, "vht_width": None, "seg1": 0, "seg2": 0,
                   "sta_count": None, "util_pct": None}
            nets.append(cur)
            block = None
            continue
        if cur is None:
            continue
        if s.endswith("operation:"):
            block = s.split()[0]
            continue
        m = _SCAN_FREQ_RE.match(s)
        if m:
            cur["freq"] = int(m.group(1))
            continue
        m = _SCAN_SIGNAL_RE.match(s)
        if m:
            cur["signal"] = int(m.group(1))
            continue
        m = _SCAN_SEEN_RE.match(s)
        if m:
            cur["last_seen_ms"] = int(m.group(1))
            continue
        if s.startswith("SSID:"):
            cur["ssid"] = s[5:].strip()
            continue
        m = _SCAN_OFFSET_RE.search(s)
        if m:
            cur["offset"] = m.group(1)
            continue
        if block == "VHT":
            m = _SCAN_WIDTH_RE.search(s)
            if m:
                cur["vht_width"] = int(m.group(1))
                continue
            m = _SCAN_SEG1_RE.search(s)
            if m:
                cur["seg1"] = int(m.group(1))
                continue
            m = _SCAN_SEG2_RE.search(s)
            if m:
                cur["seg2"] = int(m.group(1))
                continue
        m = _SCAN_STACOUNT_RE.search(s)
        if m:
            cur["sta_count"] = int(m.group(1))
            continue
        m = _SCAN_UTIL_RE.search(s)
        if m:
            cur["util_pct"] = round(int(m.group(1)) / 255 * 100, 1)
    info["mesh_cfg"] = mesh_cfg_from_uci(wireless)
    for e in info["self"]:
        if e["bssid"] in txpower:
            e["txpower"] = txpower[e["bssid"]]
    return [n for n in nets if n["freq"] and n["signal"] is not None], own, info


def _radio_band(dev):
    """Band einer wifi-device-Sektion: band (ab 21.02), sonst hwmode/channel."""
    band = (dev.get("band") or "").lower()
    if band in ("2g", "5g", "6g", "60g"):
        return band
    hw = (dev.get("hwmode") or "").lower()
    if hw:
        return "5g" if "a" in hw.replace("11", "") else "2g"
    ch = dev.get("channel") or ""
    if ch.isdigit():
        return "5g" if int(ch) > 14 else "2g"
    return None


def mesh_cfg_from_uci(wireless):
    """Aktive 802.11s-Interfaces aus 'uci show wireless' (#20):
    [{"band", "mesh_id"}]."""
    out = []
    for sec, o in wireless.items():
        if o.get("mode") != "mesh" or not o.get("mesh_id") or o.get("disabled") == "1":
            continue
        dev = wireless.get(o.get("device") or "") or {}
        if dev.get("disabled") == "1":
            continue
        band = _radio_band(dev)
        if band:
            item = {"band": band, "mesh_id": o["mesh_id"]}
            if item not in out:
                out.append(item)
    return out


def net_span(n):
    """Vom Netz belegter Frequenzbereich (lo, hi) in MHz."""
    if n.get("span"):
        return n["span"]
    f = n["freq"]
    lo, hi = f - 10, f + 10
    if n.get("offset") == "above":
        hi = f + 30
    elif n.get("offset") == "below":
        lo = f - 30
    w, s1, s2 = n.get("vht_width"), n.get("seg1") or 0, n.get("seg2") or 0
    if 5000 < f < 5925 and w and s1:
        c1 = 5000 + 5 * s1
        if w == 1 and s2 and abs(s2 - s1) == 8:
            c2 = 5000 + 5 * s2       # 160 MHz (neue Signalisierung)
            lo, hi = c2 - 80, c2 + 80
        elif w == 2:
            lo, hi = c1 - 80, c1 + 80  # 160 MHz (alte Signalisierung)
        else:
            lo, hi = c1 - 40, c1 + 40  # 80 MHz (bzw. 80+80: erster Block)
    return lo, hi


SCAN_CHANNELS = {
    "2g": [(ch, 2407 + 5 * ch) for ch in range(1, 14)],
    "5g": [(ch, 5000 + 5 * ch) for ch in
           list(range(36, 65, 4)) + list(range(100, 145, 4)) + list(range(149, 166, 4))],
}


SCAN_SPECTRUM_MAX = 80   # Netze je Band in der Spektrum-Uebersicht (#14)


def scan_signal_weight(rssi):
    return min(1.0, max(0.05, (rssi + 95) / 45.0))


def analyze_scan(nets, is_own, use_bss_load=True):
    """Belegung je 20-MHz-Kanal und Band, aufgeteilt eigen/fremd -
    gleiche Logik wie tools/WlanAnalyzer (Analysis/ChannelAnalysis.cs).
    use_bss_load=False: von anderen APs gemeldete Auslastung (BSS Load)
    ignorieren - die Nachbarkanaele je Router zeigen nur die eigene Messung
    des Routers (#16); die Empfehlung beruht dann auf Anzahl und Signal."""
    out = {}
    for band, channels in SCAN_CHANNELS.items():
        band_nets = [n for n in nets if band_for_freq(n["freq"]) == band]
        rows = []
        for ch, f in channels:
            overlapping = []
            for n in band_nets:
                lo, hi = net_span(n)
                if lo < f + 10 and hi > f - 10:
                    overlapping.append((n, lo, hi))
            own_w = foreign_w = 0.0
            own_sta = foreign_sta = own_cnt = foreign_cnt = 0
            measured = None
            for n, lo, hi in overlapping:
                own = is_own(n)
                w = scan_signal_weight(n["signal"]) if n.get("signal") is not None else 0.0
                if own:
                    own_w += w
                    own_cnt += 1
                    own_sta += n.get("sta_count") or 0
                else:
                    foreign_w += w
                    foreign_cnt += 1
                    foreign_sta += n.get("sta_count") or 0
                if use_bss_load and n.get("util_pct") is not None and lo <= f <= hi:
                    measured = max(measured or 0.0, n["util_pct"])
            estimated = min(100.0, (own_w + foreign_w) * 20.0)
            # Geraeteanzahl nur, wenn ALLE beteiligten Netze sie melden - sonst
            # zaehlte ein fremdes Netz ohne BSS Load wie "0 Geraete" (anders
            # als WlanAnalyzer, dort fuehrt das zu "fremd 0 %")
            all_counts = all(n.get("sta_count") is not None for n, _, _ in overlapping)
            if measured is not None and all_counts and own_sta + foreign_sta > 0:
                share = own_sta / (own_sta + foreign_sta)
            elif own_w + foreign_w > 0:
                share = own_w / (own_w + foreign_w)
            else:
                share = 0.0
            total = measured if measured is not None else estimated
            top = sorted(overlapping, key=lambda x: -(x[0]["signal"] if x[0].get("signal") is not None else 0))[:6]
            rows.append({
                "channel": ch, "freq_mhz": f,
                "dfs": band == "5g" and 52 <= ch <= 144,
                "measured_pct": measured, "estimated_pct": round(estimated, 1),
                "total_pct": round(total, 1),
                "own_pct": round(total * share, 1), "foreign_pct": round(total * (1 - share), 1),
                "own_count": own_cnt, "foreign_count": foreign_cnt,
                "networks": [{"ssid": n["ssid"], "signal": n.get("signal"), "own": is_own(n),
                              "self": bool(n.get("self")),
                              "primary": channel_for_freq(n["freq"])} for n, _, _ in top],
            })
        # Fuer die Spektrum-Uebersicht (#14): jedes Netz mit belegtem
        # Frequenzbereich - ohne BSSID, staerkste zuerst, begrenzt
        spectrum = []
        for n in sorted(band_nets, key=lambda n: -(n["signal"] if n.get("signal") is not None else 0))[:SCAN_SPECTRUM_MAX]:
            lo, hi = net_span(n)
            spectrum.append({"ssid": n["ssid"], "signal": n.get("signal"), "own": is_own(n),
                             "self": bool(n.get("self")), "kind": n.get("kind"),
                             "lo_mhz": lo, "hi_mhz": hi, "primary": channel_for_freq(n["freq"])})
        out[band] = {
            "channels": rows,
            "recommendation": scan_recommendation(band, rows),
            "network_count": len(band_nets),
            "own_network_count": sum(1 for n in band_nets if is_own(n)),
            # Kanaele mit echter Messung (BSS Load eines AP) - nur diese
            # werden in % angezeigt; die Schaetzung dient nur der Empfehlung (#15)
            "measured_channels": sum(1 for r in rows if r["measured_pct"] is not None),
            "max_channel_networks": max((r["own_count"] + r["foreign_count"] for r in rows), default=0),
            "networks": spectrum,
        }
    return out


def scan_recommendation(band, rows):
    """Kanal mit der geringsten Belegung durch FREMDE Netze: 2,4 GHz einer
    von 1/6/11, 5 GHz ein 80-MHz-Block (bei Gleichstand ohne DFS)."""
    by_ch = {r["channel"]: r for r in rows}
    if band == "2g":
        best = min((1, 6, 11), key=lambda c: (by_ch[c]["foreign_pct"], c))
        return {"text": "Kanal %d" % best, "channels": [best]}
    blocks = [[s + 4 * i for i in range(4)] for s in (36, 52, 100, 116, 132, 149)]
    blocks = [b for b in blocks if all(c in by_ch for c in b)]
    if not blocks:
        return {"text": "–", "channels": []}
    best = min(blocks, key=lambda b: (round(sum(by_ch[c]["foreign_pct"] for c in b) / 4, 1),
                                      by_ch[b[0]]["dfs"], b[0]))
    return {"text": "Kanal %d–%d (80 MHz%s)" % (best[0], best[-1], ", DFS" if by_ch[best[0]]["dfs"] else ""),
            "channels": best}


# ---- Verbindungen zwischen den Routern (#4) --------------------------------
#
# Je Router (nur Rolle "ap", seltener als die normale Abfrage, s.
# LINKS_INTERVAL_SEC): MAC-Adressen aller Interfaces (zur Zuordnung
# Peer-MAC -> Router), 802.11s-Mesh-Interfaces und ihre Peers, batman-adv
# Nachbarn und beste Routen, Bridge-Ports mit Link-Status/Geschwindigkeit und
# die Weiterleitungstabelle der Bridge (/sys/class/net/<br>/brforward, per
# hexdump - ohne Zusatzpakete). Aus der Weiterleitungstabelle werden SOFORT
# nur MAC-Adressen anderer Router behalten; Client-MACs werden verworfen.
LINKS_CMD = "; ".join([
    "echo ===LINKS===",
    "for d in /sys/class/net/*; do echo \"MAC ${d##*/} $(cat $d/address 2>/dev/null)\"; done",
    "iw dev 2>/dev/null | awk '$1==\"Interface\"{i=$2; a=\"\"; t=\"\"} $1==\"addr\"{a=$2} $1==\"type\"{t=$2} "
    "$1==\"channel\" && t==\"mesh\"{f=$3; sub(/\\(/, \"\", f); print \"MESHIF\", i, a, f}'",
    "for i in $(iw dev 2>/dev/null | awk '$1==\"Interface\"{i=$2} $1==\"type\" && $2==\"mesh\"{print i}'); do "
    "echo \"===MESHPEERS $i===\"; iw dev \"$i\" station dump 2>/dev/null | grep -E '^Station|signal:|tx bitrate:|mesh plink:'; done",
    "uci -q show wireless 2>/dev/null | grep '\\.mesh_id=' | sed 's/^/MESHID /'",
    "echo ===BATALGO===",
    "batctl ra 2>/dev/null | grep -m1 'bat[0-9]*:'",
    "echo ===BATN===",
    "batctl n -H 2>/dev/null",
    "echo ===BATO===",
    "batctl o -H 2>/dev/null",
    "echo ===PORTS===",
    "for b in /sys/class/net/*/brif; do br=${b%/brif}; br=${br##*/}; for p in $b/*; do [ -e \"$p\" ] || continue; "
    "n=${p##*/}; s=$(cat /sys/class/net/$n/speed 2>/dev/null); o=$(cat /sys/class/net/$n/operstate 2>/dev/null); "
    "echo \"PORT $br $n $(cat $p/port_no) ${o:--} ${s:--}\"; done; done",
    "echo ===FDB===",
    "for b in /sys/class/net/*/brforward; do br=${b%/brforward}; br=${br##*/}; "
    "hexdump -v -e '16/1 \"%02x \" \"\\n\"' \"$b\" 2>/dev/null | sed \"s/^/FDB $br /\"; done",
    "echo ===DONE===",
])

_MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")
_WIRELESS_PORT_RE = re.compile(r"^(phy|wlan|mesh|ath|wl|ra|rai|apcli|bat|tap|veth|lo$)")


def parse_links_output(lines):
    """Rohausgabe von LINKS_CMD -> dict (fdb noch ungefiltert, s. update_links)."""
    res = {"macs": {}, "mesh_ifs": {}, "mesh_peers": {}, "mesh_ids": [], "bat_algo": None,
           "bat_neigh": [], "bat_best": [], "ports": {}, "fdb": []}
    section = None
    peers = None
    sta = None
    for raw in lines:
        s = raw.strip()
        if s.startswith("===MESHPEERS ") and s.endswith("==="):
            section = "peers"
            peers = res["mesh_peers"].setdefault(s[13:-3], [])
            sta = None
            continue
        if s.startswith("===") and s.endswith("==="):
            section = s.strip("=")
            continue
        if not s:
            continue
        if s.startswith("MAC "):
            parts = s.split()
            if len(parts) == 3 and _MAC_RE.fullmatch(parts[2]) and parts[2] != "00:00:00:00:00:00":
                res["macs"][parts[1]] = parts[2].lower()
            continue
        if s.startswith("MESHIF "):
            parts = s.split()
            if len(parts) >= 4:
                try:
                    freq = int(float(parts[3]))
                except ValueError:
                    freq = None
                res["mesh_ifs"][parts[1]] = {"mac": parts[2].lower(), "freq": freq}
            continue
        if s.startswith("MESHID "):
            v = s.split("=", 1)[-1].strip().strip("'\"")
            if v and v not in res["mesh_ids"]:
                res["mesh_ids"].append(v)
            continue
        if section == "peers" and peers is not None:
            m = re.match(r"^Station\s+([0-9a-fA-F:]{17})", s)
            if m:
                sta = {"mac": m.group(1).lower(), "signal": None, "tx_mbit": None, "plink": None}
                peers.append(sta)
            elif sta is not None:
                m = re.match(r"^signal:\s*(-?[0-9]+)", s)
                if m:
                    sta["signal"] = int(m.group(1))
                m = re.match(r"^tx bitrate:\s*([0-9.]+)", s)
                if m:
                    sta["tx_mbit"] = float(m.group(1))
                m = re.match(r"^mesh plink:\s*(\S+)", s)
                if m:
                    sta["plink"] = m.group(1)
            continue
        if section == "BATALGO":
            if "BATMAN_V" in s:
                res["bat_algo"] = "BATMAN_V"
            elif "BATMAN_IV" in s:
                res["bat_algo"] = "BATMAN_IV"
            continue
        if section in ("BATN", "BATO"):
            macs = [x.lower() for x in _MAC_RE.findall(s)]
            if not macs:
                continue
            m = re.search(r"\[\s*([^\]\s]+)\s*\]", s)
            iface = m.group(1) if m else None
            if iface is None:
                first = s.lstrip("* ").split()[0]
                iface = None if _MAC_RE.fullmatch(first) else first
            m = re.search(r"\(\s*([0-9.]+)\s*\)", s)
            metric = float(m.group(1)) if m else None
            if section == "BATN":
                res["bat_neigh"].append({"mac": macs[0], "iface": iface, "metric": metric})
            elif s.startswith("*") and len(macs) >= 2:
                res["bat_best"].append({"orig": macs[0], "nexthop": macs[1], "iface": iface, "metric": metric})
            continue
        if section == "PORTS" and s.startswith("PORT "):
            parts = s.split()
            if len(parts) >= 6:
                try:
                    port_no = int(parts[3], 16)
                except ValueError:
                    continue
                speed = int(parts[5]) if parts[5].lstrip("-").isdigit() and int(parts[5]) > 0 else None
                res["ports"][parts[2]] = {"bridge": parts[1], "port_no": port_no, "up": parts[4] == "up",
                                          "speed": speed}
            continue
        if section == "FDB" and s.startswith("FDB "):
            parts = s.split()
            if len(parts) >= 2 + 16:
                b = parts[2:18]
                if b[7] != "00":
                    continue  # eigene (lokale) Adresse
                mac = ":".join(b[0:6])
                port_no = int(b[12], 16) * 256 + int(b[6], 16)
                res["fdb"].append((parts[1], mac, port_no))
            continue
    return res


def link_type_for_iface(iface, mesh_ifs):
    """batman-adv ueber ein 802.11s-/WLAN-Interface oder ueber Kabel."""
    if iface and (iface in mesh_ifs or _WIRELESS_PORT_RE.match(iface)):
        return "bat-wifi"
    return "bat-lan"


# ---- Switches (#22): SNMP und NSDP (nur Standardbibliothek) ------------------
#
# SNMP v1/v2c: minimaler Client (BER-Kodierung) fuer GET/GETNEXT/GETBULK.
# Gelesen werden IF-MIB (Link, Geschwindigkeit, Zaehler), BRIDGE-MIB/Q-BRIDGE-
# MIB (MAC-Tabelle je Port) und LLDP-MIB (Nachbar-Switches). Aus der MAC-
# Tabelle bleiben SOFORT nur die MAC-Adressen der eigenen Router und die
# Anzahl je Port - Client-MACs werden nicht gespeichert.
#
# NSDP (Netgear Switch Discovery Protocol, UDP 63321/63322) fuer Netgear-
# "Plus"-Switches wie den GS308E: Link/Geschwindigkeit und Zaehler je Port.
# Lesen geht ohne Passwort. Beim GS308Ev4 hat Netgear NSDP ab Firmware
# 1.0.1.3 entfernt.

class SnmpError(Exception):
    pass


def _ber_len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _ber(tag, payload):
    return bytes([tag]) + _ber_len(len(payload)) + payload


def _ber_int(v):
    return _ber(0x02, v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True))


def _ber_oid(oid):
    parts = [int(x) for x in oid.strip(".").split(".")]
    out = bytearray([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        enc = [p & 0x7F]
        p >>= 7
        while p:
            enc.append(0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(reversed(enc))
    return _ber(0x06, bytes(out))


def _ber_parse(data, pos=0):
    if pos + 2 > len(data):
        raise SnmpError("Antwort abgeschnitten")
    tag = data[pos]
    ln = data[pos + 1]
    pos += 2
    if ln & 0x80:
        k = ln & 0x7F
        ln = int.from_bytes(data[pos:pos + k], "big")
        pos += k
    if pos + ln > len(data):
        raise SnmpError("Antwort abgeschnitten")
    return tag, data[pos:pos + ln], pos + ln


def _ber_items(payload):
    pos, out = 0, []
    while pos < len(payload):
        tag, val, pos = _ber_parse(payload, pos)
        out.append((tag, val))
    return out


def _oid_str(b):
    if not b:
        return ""
    parts = [min(b[0] // 40, 2), b[0] - 40 * min(b[0] // 40, 2)]
    v = 0
    for x in b[1:]:
        v = (v << 7) | (x & 0x7F)
        if not x & 0x80:
            parts.append(v)
            v = 0
    return ".".join(str(p) for p in parts)


def _snmp_value(tag, val):
    if tag == 0x02:
        return int.from_bytes(val, "big", signed=True)
    if tag in (0x41, 0x42, 0x43, 0x46):   # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(val, "big")
    if tag == 0x06:
        return _oid_str(val)
    if tag == 0x40:                         # IpAddress
        return ".".join(str(x) for x in val)
    if tag in (0x05, 0x80, 0x81, 0x82):     # NULL, noSuchObject/-Instance, endOfMibView
        return None
    return bytes(val)


def snmp_request(ip, community, oids, pdu_type=0xA0, version=1, port=161, timeout=2.0, retries=1,
                 max_rep=20):
    """Eine SNMP-Anfrage (0xA0 GET, 0xA1 GETNEXT, 0xA5 GETBULK) ->
    [(oid, tag, wert)]. version: 0 = v1, 1 = v2c."""
    reqid = int.from_bytes(os.urandom(3), "big") + 1
    vbs = b"".join(_ber(0x30, _ber_oid(o) + b"\x05\x00") for o in oids)
    if pdu_type == 0xA5:
        hdr = _ber_int(reqid) + _ber_int(0) + _ber_int(max_rep)
    else:
        hdr = _ber_int(reqid) + _ber_int(0) + _ber_int(0)
    msg = _ber(0x30, _ber_int(version) + _ber(0x04, str(community).encode("utf-8")) +
               _ber(pdu_type, hdr + _ber(0x30, vbs)))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        for _ in range(retries + 1):
            sock.sendto(msg, (ip, port))
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                sock.settimeout(left)
                try:
                    data, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    break
                try:
                    _tag, body, _ = _ber_parse(data)
                    items = _ber_items(body)
                    pdu = _ber_items(items[2][1])
                    if int.from_bytes(pdu[0][1], "big", signed=True) != reqid:
                        continue
                    err = int.from_bytes(pdu[1][1], "big", signed=True)
                    out = []
                    for _t, vb in _ber_items(pdu[3][1]):
                        (_ot, oidb), (vt, vv) = _ber_items(vb)[:2]
                        out.append((_oid_str(oidb), vt, _snmp_value(vt, vv)))
                except (IndexError, ValueError) as e:
                    raise SnmpError("ungueltige Antwort: %s" % e)
                if err == 2 and pdu_type != 0xA0:
                    return []           # v1: noSuchName = Ende der Tabelle
                if err:
                    raise SnmpError("SNMP-Fehler %d" % err)
                return out
    finally:
        sock.close()
    raise SnmpError("keine Antwort von %s (SNMP, Community pruefen)" % ip)


def snmp_walk(ip, community, base, version=1, max_rows=3000, **kw):
    """Teilbaum unter 'base' -> [(suffix, tag, wert)]."""
    out, cur, prefix = [], base, base + "."
    while len(out) < max_rows:
        vbs = snmp_request(ip, community, [cur], 0xA5 if version >= 1 else 0xA1, version, **kw)
        if not vbs:
            break
        done = False
        for oid, tag, val in vbs:
            if tag == 0x82 or not oid.startswith(prefix) or oid == cur:
                done = True
                break
            out.append((oid[len(prefix):], tag, val))
            cur = oid
        if done:
            break
    return out


def _mac_from_oid(suffix):
    parts = suffix.split(".")[-6:]
    try:
        return ":".join("%02x" % int(p) for p in parts) if len(parts) == 6 else None
    except ValueError:
        return None


def _as_text(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace").strip("\x00 ").strip()
    return "" if v is None else str(v)


def _as_mac(v):
    if isinstance(v, bytes) and len(v) == 6:
        return ":".join("%02x" % b for b in v)
    m = _MAC_RE.search(_as_text(v).replace("-", ":"))
    return m.group(1).lower() if m else None


def _port_num(v):
    m = re.search(r"(\d+)\s*$", _as_text(v))
    return int(m.group(1)) if m else None


SNMP_OIDS = {
    "sysDescr": "1.3.6.1.2.1.1.1.0",
    "sysName": "1.3.6.1.2.1.1.5.0",
    "bridgeAddr": "1.3.6.1.2.1.17.1.1.0",
    "ifDescr": "1.3.6.1.2.1.2.2.1.2",
    "ifType": "1.3.6.1.2.1.2.2.1.3",
    "ifSpeed": "1.3.6.1.2.1.2.2.1.5",
    "ifOperStatus": "1.3.6.1.2.1.2.2.1.8",
    "ifInOctets": "1.3.6.1.2.1.2.2.1.10",
    "ifInErrors": "1.3.6.1.2.1.2.2.1.14",
    "ifOutOctets": "1.3.6.1.2.1.2.2.1.16",
    "ifName": "1.3.6.1.2.1.31.1.1.1.1",
    "ifHCInOctets": "1.3.6.1.2.1.31.1.1.1.6",
    "ifHCOutOctets": "1.3.6.1.2.1.31.1.1.1.10",
    "ifHighSpeed": "1.3.6.1.2.1.31.1.1.1.15",
    "basePortIfIndex": "1.3.6.1.2.1.17.1.4.1.2",
    "dot1dTpFdbPort": "1.3.6.1.2.1.17.4.3.1.2",
    "dot1qTpFdbPort": "1.3.6.1.2.1.17.7.1.2.2.1.2",
    "lldpRemChassisId": "1.0.8802.1.1.2.1.4.1.1.5",
    "lldpRemPortId": "1.0.8802.1.1.2.1.4.1.1.7",
    "lldpRemSysName": "1.0.8802.1.1.2.1.4.1.1.9",
}


def snmp_read_switch(ip, community, version="2c", router_macs=None, timeout=2.0):
    """Liest einen Switch per SNMP. -> {"model", "name", "mac", "ports":
    {n: {up, mbit, rx, tx, errors, name}}, "fdb": {n: {"count", "routers"}},
    "lldp": [...]}. Aus der MAC-Tabelle bleiben nur Router-Zuordnungen und
    die Anzahl je Port."""
    v = 0 if str(version).strip() in ("1", "v1") else 1
    router_macs = router_macs or {}

    def walk(name):
        try:
            return {k: val for k, _t, val in snmp_walk(ip, community, SNMP_OIDS[name], v, timeout=timeout)}
        except SnmpError:
            return {}

    scal = {oid: val for oid, _t, val in snmp_request(
        ip, community, [SNMP_OIDS["sysDescr"], SNMP_OIDS["sysName"]], 0xA0, v, timeout=timeout)}
    try:
        baddr = snmp_request(ip, community, [SNMP_OIDS["bridgeAddr"]], 0xA0, v, timeout=timeout)
    except SnmpError:
        baddr = []
    if_type = walk("ifType")
    oper = walk("ifOperStatus")
    high = walk("ifHighSpeed")
    speed = walk("ifSpeed") if not high else {}
    names = walk("ifName") or walk("ifDescr")
    rx = walk("ifHCInOctets") or walk("ifInOctets")
    tx = walk("ifHCOutOctets") or walk("ifOutOctets")
    errs = walk("ifInErrors")
    base_if = walk("basePortIfIndex")
    if base_if:
        port_if = {int(k): int(val) for k, val in base_if.items() if str(k).isdigit() and isinstance(val, int)}
    else:
        eth = sorted(int(k) for k, t in if_type.items() if t in (6, 117) and str(k).isdigit())
        port_if = {i + 1: idx for i, idx in enumerate(eth)}
    ports = {}
    for p, idx in port_if.items():
        k = str(idx)
        up = oper.get(k) == 1
        mbit = high.get(k) or (speed.get(k) // 1000000 if isinstance(speed.get(k), int) else None)
        ports[p] = {"up": up, "mbit": (mbit or None) if up else None, "rx": rx.get(k), "tx": tx.get(k),
                    "errors": errs.get(k), "name": _as_text(names.get(k))}
    fdb = {}
    raw = walk("dot1dTpFdbPort") or walk("dot1qTpFdbPort")
    for suffix, port in raw.items():
        mac = _mac_from_oid(suffix)
        if not mac or not isinstance(port, int) or port <= 0:
            continue
        e = fdb.setdefault(port, {"count": 0, "routers": set()})
        e["count"] += 1
        if mac in router_macs:
            e["routers"].add(router_macs[mac])
    raw = None  # Client-MACs nicht aufbewahren
    for e in fdb.values():
        e["routers"] = sorted(e["routers"])
    lldp = []
    chassis = walk("lldpRemChassisId")
    if chassis:
        rport = walk("lldpRemPortId")
        rname = walk("lldpRemSysName")
        for suffix, ch in chassis.items():
            parts = suffix.split(".")
            if len(parts) < 3:
                continue
            lldp.append({"port": int(parts[1]), "chassis": _as_mac(ch) or _as_text(ch),
                         "port_id": _as_text(rport.get(suffix)), "sys_name": _as_text(rname.get(suffix))})
    return {"model": _as_text(scal.get(SNMP_OIDS["sysDescr"])),
            "name": _as_text(scal.get(SNMP_OIDS["sysName"])),
            "mac": _as_mac(baddr[0][2]) if baddr and baddr[0][2] is not None else None,
            "ports": ports, "fdb": fdb, "lldp": lldp, "method": "snmp"}


NSDP_CLIENT_PORT, NSDP_SERVER_PORT = 63321, 63322
NSDP_SPEEDS = {0: None, 1: 10, 2: 10, 3: 100, 4: 100, 5: 1000, 6: 10000}
NSDP_READ_TLVS = (0x0001, 0x0003, 0x0004, 0x0006, 0x000D, 0x6000, 0x0C00, 0x1000)


def _host_mac():
    try:
        for n in sorted(os.listdir("/sys/class/net")):
            if n == "lo":
                continue
            with open("/sys/class/net/%s/address" % n) as f:
                mac = f.read().strip()
            if _MAC_RE.fullmatch(mac) and mac != "00:00:00:00:00:00":
                return bytes(int(x, 16) for x in mac.split(":"))
    except OSError:
        pass
    return b"\x02" + os.urandom(5)


def nsdp_build_request(host_mac, seq, tlvs=NSDP_READ_TLVS):
    hdr = struct.pack(">BBHI6s6sHH4sI", 1, 1, 0, 0, host_mac, b"\x00" * 6, 0, seq, b"NSDP", 0)
    return hdr + b"".join(struct.pack(">HH", t, 0) for t in tlvs) + struct.pack(">HH", 0xFFFF, 0)


def nsdp_parse(data):
    """NSDP-Antwort -> {"mac", "ip", "model", "name", "fw", "result", "seq",
    "ports": {n: {up, mbit, rx, tx, errors}}} oder None."""
    if len(data) < 32 or data[24:28] != b"NSDP" or data[1] != 2:
        return None
    result = struct.unpack(">H", data[2:4])[0]
    seq = struct.unpack(">H", data[22:24])[0]
    out = {"mac": ":".join("%02x" % b for b in data[14:20]), "result": result, "seq": seq,
           "ports": {}, "method": "nsdp"}
    pos = 32
    while pos + 4 <= len(data):
        t, ln = struct.unpack(">HH", data[pos:pos + 4])
        pos += 4
        if t == 0xFFFF:
            break
        v = data[pos:pos + ln]
        pos += ln
        if t == 0x0001:
            out["model"] = _as_text(v)
        elif t == 0x0003:
            out["name"] = _as_text(v)
        elif t == 0x0006 and ln == 4:
            out["ip"] = ".".join(str(b) for b in v)
        elif t == 0x000D:
            out["fw"] = _as_text(v)
        elif t == 0x6000 and ln >= 1:
            out["port_count"] = v[0]
        elif t == 0x0C00 and ln >= 2:
            p = out["ports"].setdefault(v[0], {})
            p["up"] = v[1] != 0
            p["mbit"] = NSDP_SPEEDS.get(v[1])
        elif t == 0x1000 and ln >= 49:
            vals = struct.unpack(">6Q", v[1:49])
            p = out["ports"].setdefault(v[0], {})
            p["rx"], p["tx"], p["errors"] = vals[0], vals[1], vals[5]
    return out


def nsdp_query(targets=(), timeout=2.0):
    """Fragt alle NSDP-Switches im Netz (Broadcast) und zusaetzlich die
    angegebenen IPs direkt ab -> {ip: antwort}."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", NSDP_CLIENT_PORT))
        seq = int.from_bytes(os.urandom(2), "big") or 1
        pkt = nsdp_build_request(_host_mac(), seq)
        try:
            sock.sendto(pkt, ("255.255.255.255", NSDP_SERVER_PORT))
        except OSError:
            pass
        for ip in targets:
            if ip:
                sock.sendto(pkt, (ip, NSDP_SERVER_PORT))
        res = {}
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                break
            r = nsdp_parse(data)
            if r and r["seq"] == seq:
                res[addr[0]] = r
                if r.get("ip"):
                    res[r["ip"]] = r
        return res
    finally:
        sock.close()


def switch_reading(raw):
    """Antwort von NSDP/SNMP -> gespeicherte Form (ohne Client-MACs)."""
    if raw.get("method") == "nsdp" and raw.get("result"):
        return {"error": "Switch lehnt das Auslesen ab (NSDP-Fehler %d)" % raw["result"]}
    return {k: raw.get(k) for k in ("model", "name", "mac", "fw", "ports", "fdb", "lldp", "method")}


def probe_switch(ip, community="public", version="2c"):
    """Fuer LuCI ("Switch pruefen"): was liefert der Switch per NSDP/SNMP?
    Ohne MAC-Adressen von Clients - nur Anzahlen."""
    out = {"ip": ip}
    try:
        r = nsdp_query([ip], timeout=2.0).get(ip)
        if not r:
            out["nsdp"] = {"ok": False, "error": "keine Antwort"}
        elif r.get("result"):
            out["nsdp"] = {"ok": False, "error": "Fehler %d (Anmeldung noetig?)" % r["result"]}
        else:
            out["nsdp"] = {"ok": True, "model": r.get("model"), "name": r.get("name"), "fw": r.get("fw"),
                           "ports": len(r.get("ports") or {}) or r.get("port_count"),
                           "links": {p: v.get("mbit") for p, v in sorted((r.get("ports") or {}).items()) if v.get("up")}}
    except OSError as e:
        out["nsdp"] = {"ok": False, "error": str(e)}
    try:
        r = snmp_read_switch(ip, community, version)
        out["snmp"] = {"ok": True, "model": r.get("model"), "name": r.get("name"), "ports": len(r["ports"]),
                       "links": {p: v.get("mbit") for p, v in sorted(r["ports"].items()) if v.get("up")},
                       "mac_table": sum(e["count"] for e in r["fdb"].values()) if r["fdb"] else 0,
                       "lldp": len(r["lldp"])}
    except (SnmpError, OSError) as e:
        out["snmp"] = {"ok": False, "error": str(e)}
    return out


def router_wired(link_data):
    """Kabel-Ports eines Routers (aus LINKS_CMD) -> {"up", "mbit"} oder
    None, wenn (noch) keine Daten vorliegen."""
    ports = (link_data or {}).get("ports") or {}
    if not ports:
        return None
    ups = [p for n, p in ports.items() if not _WIRELESS_PORT_RE.match(n) and p.get("up")]
    speeds = [p["speed"] for p in ups if p.get("speed")]
    return {"up": bool(ups), "mbit": max(speeds) if speeds else None}


def switch_topology(switches, sw_data, routers, links):
    """Switches, Ports und Router-Anschluesse (#22).

    switches: Konfiguration, sw_data: {id: gelesene Werte}, routers:
    {rid: Router-Konfiguration}, links: {rid: Verbindungsdaten}.
    Eingetragene Zuordnungen haben Vorrang; was der Switch anders meldet,
    erscheint als Hinweis (nichts wird ueberschrieben).
    -> {"switches": [...], "attach": {rid: {...}}, "hints": [...]}"""
    hints = []
    by_id = {s["id"]: s for s in switches}

    def sname(sid):
        return (by_id.get(sid) or {}).get("name") or sid

    def rname(rid):
        return (routers.get(rid) or {}).get("name") or rid

    # Verbindungen zwischen Switches: eingetragen, sonst per LLDP erkannt
    sw_links = {}
    for s in switches:
        for l in s.get("links") or []:
            try:
                p, q = int(l.get("port")), int(l.get("peer_port") or 0) or None
            except (TypeError, ValueError):
                continue
            t = l.get("switch")
            if t not in by_id or t == s["id"]:
                continue
            sw_links[(s["id"], p)] = (t, q, "config")
            if q:
                sw_links.setdefault((t, q), (s["id"], p, "config"))
    mac_to_sw = {d.get("mac"): sid for sid, d in sw_data.items() if d.get("mac")}
    for sid, d in sw_data.items():
        for l in d.get("lldp") or []:
            tid = mac_to_sw.get(l.get("chassis"))
            if not tid or tid == sid or tid not in by_id:
                continue
            q = _port_num(l.get("port_id"))
            key = (sid, l["port"])
            cur = sw_links.get(key)
            if cur is None:
                sw_links[key] = (tid, q, "detected")
            elif cur[0] != tid or (q and cur[1] and cur[1] != q):
                hints.append("%s Port %d: laut LLDP verbunden mit %s Port %s (eingetragen: %s Port %s)"
                             % (sname(sid), l["port"], sname(tid), q or "?", sname(cur[0]), cur[1] or "?"))
            if q and (tid, q) not in sw_links:
                sw_links[(tid, q)] = (sid, l["port"], "detected")

    # Router an Switch-Ports erkennen (MAC-Tabelle): je Router der Port mit
    # den wenigsten Eintraegen; Uplinks zu anderen Switches zaehlen nicht.
    cand = {}
    for sid, d in sw_data.items():
        if sid not in by_id:
            continue
        for p, info in (d.get("fdb") or {}).items():
            p = int(p)
            if (sid, p) in sw_links or p > by_id[sid]["ports"]:
                continue
            for rid in info.get("routers") or []:
                cand.setdefault(rid, []).append((info.get("count") or 0, sid, p))
    detected = {}
    for rid, c in cand.items():
        w = router_wired(links.get(rid))
        if w is not None and not w["up"]:
            continue  # Router ohne Kabel: nur ueber das Mesh sichtbar
        c.sort()
        detected[rid] = (c[0][1], c[0][2])
    claims = {}
    for rid, key in detected.items():
        claims.setdefault(key, []).append(rid)
    for key, rids in claims.items():
        if len(rids) > 1:   # z. B. ungemanagter Switch dazwischen
            for rid in rids:
                detected.pop(rid, None)

    attach = {}
    for rid, r in routers.items():
        cfg_sw, det = r.get("switch"), detected.get(rid)
        try:
            cfg_port = int(r.get("switch_port") or 0)
        except (TypeError, ValueError):
            cfg_port = 0
        if cfg_sw in by_id and 0 < cfg_port <= by_id[cfg_sw]["ports"]:
            a = {"switch": cfg_sw, "port": cfg_port, "source": "config"}
            if det and det != (cfg_sw, cfg_port):
                a["hint"] = "laut %s an Port %d (eingetragen: %s Port %d)" % (sname(det[0]), det[1], sname(cfg_sw), cfg_port)
        elif det:
            a = {"switch": det[0], "port": det[1], "source": "detected"}
        else:
            continue
        w = router_wired(links.get(rid))
        pi = ((sw_data.get(a["switch"]) or {}).get("ports") or {}).get(a["port"]) or {}
        a["router_mbit"] = w["mbit"] if w else None
        a["switch_mbit"] = pi.get("mbit")
        a["up"] = pi["up"] if "up" in pi else (w["up"] if w else None)
        a["mbit"] = a["switch_mbit"] or a["router_mbit"]
        if a["switch_mbit"] and a["router_mbit"] and a["switch_mbit"] != a["router_mbit"]:
            msg = "Router meldet %d Mbit/s, Switch-Port %d Mbit/s – Kabel richtig eingetragen?" % (
                a["router_mbit"], a["switch_mbit"])
            a["hint"] = (a["hint"] + "; " + msg) if a.get("hint") else msg
        if a.get("hint"):
            hints.append("%s: %s" % (rname(rid), a["hint"]))
        attach[rid] = a

    out = []
    for s in switches:
        d = sw_data.get(s["id"]) or {}
        ports = []
        for n in range(1, s["ports"] + 1):
            pi = (d.get("ports") or {}).get(n) or {}
            e = {"n": n, "up": pi.get("up"), "mbit": pi.get("mbit"), "rx": pi.get("rx"), "tx": pi.get("tx"),
                 "errors": pi.get("errors"), "label": (s.get("port_labels") or {}).get(str(n)),
                 "macs": ((d.get("fdb") or {}).get(n) or {}).get("count")}
            link = sw_links.get((s["id"], n))
            if link:
                e["switch"], e["peer_port"], e["source"] = link
            rids = [rid for rid, a in attach.items() if a["switch"] == s["id"] and a["port"] == n]
            if rids:
                e["router"] = rids[0]
            ports.append(e)
        status = "off" if s["method"] == "none" else ("error" if d.get("error") or not d else "ok")
        out.append({"id": s["id"], "name": s.get("name") or s["id"], "model": s.get("model") or d.get("model"),
                    "method": s["method"], "map_x": s.get("map_x"), "ports": ports, "status": status,
                    "error": d.get("error") if s["method"] != "none" else None,
                    "fw": d.get("fw"), "at": d.get("at")})
    return {"switches": out, "attach": attach, "hints": hints}


def switch_worker(stop_event):
    """Liest alle Switches mit Methode nsdp/snmp regelmaessig aus (#22)."""
    while not stop_event.is_set():
        router_macs = STATE.router_mac_owner()
        nsdp_sw = [s for s in SWITCHES if s["method"] == "nsdp"]
        if nsdp_sw:
            err = None
            try:
                res = nsdp_query([s.get("ip") for s in nsdp_sw])
            except OSError as e:
                res, err = {}, "NSDP: %s" % e
            for s in nsdp_sw:
                r = res.get(s.get("ip")) if s.get("ip") else (
                    next(iter({id(v): v for v in res.values()}.values())) if len({id(v) for v in res.values()}) == 1 else None)
                STATE.update_switch(s["id"], switch_reading(r) if r else
                                    {"error": err or "keine NSDP-Antwort (bei GS308Ev4 ab Firmware 1.0.1.3 nicht mehr verfuegbar)"})
        for s in SWITCHES:
            if s["method"] != "snmp" or stop_event.is_set():
                continue
            if not s.get("ip"):
                STATE.update_switch(s["id"], {"error": "keine IP-Adresse eingetragen"})
                continue
            try:
                STATE.update_switch(s["id"], switch_reading(snmp_read_switch(
                    s["ip"], s.get("snmp_community") or "public", s.get("snmp_version") or "2c", router_macs)))
            except (SnmpError, OSError) as e:
                STATE.update_switch(s["id"], {"error": str(e)})
        stop_event.wait(SWITCH_INTERVAL_SEC)


# ---- Kanalplan (#17) ---------------------------------------------------------

DFS_LO, DFS_HI = 5250, 5730
# Kanaele 149-165 (#18): ab diesem Kanal; Abschlag, wenn eine Einheit dort
# schon laeuft (>= PLAN_MIN_GAIN, damit ein gleichwertiger Kanal gewinnt)
UNII3_FIRST = 149
UNII3_PENALTY = 1.0


def plan_candidates(band, width):
    """Kandidaten (Kanalliste) je Band und Kanalbreite."""
    if band == "2g":
        return [[1], [6], [11]]
    if width and width >= 160:
        starts, n = (36, 100), 8
    elif width and width >= 80:
        starts, n = (36, 52, 100, 116, 132, 149), 4
    elif width and width >= 40:
        starts, n = (36, 44, 52, 60, 100, 108, 116, 124, 132, 140, 149, 157), 2
    else:
        return [[ch] for ch, _ in SCAN_CHANNELS["5g"]]
    return [[s + 4 * i for i in range(n)] for s in starts]


def chan_freq(band, ch):
    return 2407 + 5 * ch if band == "2g" else 5000 + 5 * ch


def chans_text(chans):
    return str(chans[0]) if len(chans) == 1 else "%d–%d" % (chans[0], chans[-1])


# Mindestverbesserung der Bewertung fuer einen Wechselvorschlag (#20) -
# etwa ein fremdes Netz mit -60 dBm oder zwei eigene Router, die sich mit
# -77 dBm hoeren. Verglichen wird mit dem ZULETZT empfohlenen Kanal, damit
# ein neuer Scan die Empfehlung nicht hin- und herkippt.
PLAN_MIN_GAIN = 0.8


def compute_channel_plan(units, foreign_at, hearing, supported, progress, has_data=lambda rid, band: True,
                         previous=None, min_gain=PLAN_MIN_GAIN, avoid_dfs=None, power_note=None,
                         avoid_unii3=None):
    """Gemeinsamer Kanalplan je Band.

    units: [{"key", "band", "members": [rid], "names", "mesh": bool,
             "mesh_ids", "width", "current": [kanaele],
             "unlinked": [namen ohne aufgebaute Mesh-Verbindung],
             "passive": [namen ohne aktiven Scan]}]
    foreign_at(rid, band) -> [(lo, hi, signal)] fremde Netze am Standort
    hearing(rid_a, rid_b, band) -> staerkstes Signal (dBm), mit dem a eigene
             Netze von b in diesem Band empfaengt, oder None
    supported(rid, band) -> Menge unterstuetzter Frequenzen oder None
    progress(rid, band) -> (gescannt, gesamt)
    has_data(rid, band) -> ob von diesem Router Scan-Daten im Band vorliegen;
             fehlen sie, ist unbekannt, ob er andere eigene Router hoert -
             dann werden eigene Router vorsichtshalber getrennt (Abschlag).
    previous: {unit-key: [kanaele]} zuletzt empfohlen (Hysterese, #20)
    avoid_dfs: DFS-Abschlag (Standard: PLAN_AVOID_DFS, aus)
    avoid_unii3: Kanaele 149-165 nicht empfehlen (Standard: PLAN_AVOID_UNII3,
             an); laeuft eine Einheit schon dort, bleibt der Kanal mit einem
             Abschlag in der Bewertung
    supported() liefert nur Kanaele, auf denen der Router senden darf (ohne
             "no IR", #18)
    power_note(unit, kanaele) -> Hinweistext oder None, wenn dort weniger
             Sendeleistung moeglich ist als eingestellt (#19, nur Hinweis -
             die Leistung wird wegen der Asymmetrie zu den Geraeten bewusst
             nicht bewertet)
    Bewertung je Kombination: fremde Netze an jedem Standort (Anzahl x
    Signal) + eigene Router, die sich auf ueberlappendem Kanal hoeren
    (+ optional DFS-Abschlag, Mesh hoeher). Ein Wechsel wird nur empfohlen, wenn er die
    Bewertung um mindestens 'min_gain' verbessert, und erst, wenn der Scan
    aller Router der Einheit vollstaendig ist.
    """
    previous = previous if previous is not None else {}
    if avoid_dfs is None:
        avoid_dfs = PLAN_AVOID_DFS
    if avoid_unii3 is None:
        avoid_unii3 = PLAN_AVOID_UNII3

    def unii3(band, chans):
        return band == "5g" and max(chans) >= UNII3_FIRST
    rows = []
    for band in ("2g", "5g"):
        bunits = [u for u in units if u["band"] == band]
        opts = []
        for u in bunits:
            cands = []
            for chans in plan_candidates(band, u["width"]):
                if avoid_unii3 and unii3(band, chans):
                    continue  # aktueller Kanal kommt unten ggf. wieder dazu
                freqs = [chan_freq(band, c) for c in chans]
                ok = True
                for rid in u["members"]:
                    sup = supported(rid, band)
                    if sup and not all(f in sup for f in freqs):
                        ok = False
                if ok:
                    cands.append(chans)
            cur = u["current"]
            if cur and not any(cur[0] in c for c in cands):
                cands.append(cur)
            opts.append(cands or ([cur] if cur else []))

        def span(chans):
            fs = [chan_freq(band, c) for c in chans]
            return min(fs) - 10, max(fs) + 10

        def unit_cost(u, chans):
            lo, hi = span(chans)
            cost = 0.0
            for rid in u["members"]:
                for nlo, nhi, sig in foreign_at(rid, band):
                    if nlo < hi and nhi > lo:
                        cost += scan_signal_weight(sig)
            if avoid_dfs and band == "5g" and lo < DFS_HI and hi > DFS_LO:
                cost += 2.0 if u["mesh"] else 0.5
            if avoid_unii3 and unii3(band, chans):
                cost += UNII3_PENALTY
            return cost

        def pair_cost(u, cu, v, cv):
            alo, ahi = span(cu)
            blo, bhi = span(cv)
            if not (alo < bhi and ahi > blo):
                return 0.0, None
            best = None
            for a in u["members"]:
                for b in v["members"]:
                    for x, y in ((a, b), (b, a)):
                        s = hearing(x, y, band)
                        if s is not None and (best is None or s > best):
                            best = s
            if best is not None:
                return 2.0 * scan_signal_weight(best), best
            if not all(has_data(r, band) for r in u["members"] + v["members"]):
                return 0.6, None  # unbekannt: vorsichtshalber trennen
            return 0.0, None

        def total(assign):
            t = sum(unit_cost(u, c) for u, c in zip(bunits, assign))
            for i in range(len(bunits)):
                for j in range(i + 1, len(bunits)):
                    t += pair_cost(bunits[i], assign[i], bunits[j], assign[j])[0]
            return t

        if not bunits or any(not o for o in opts):
            continue
        n = len(bunits)
        current = [next((c for c in o if u["current"] and u["current"][0] in c), o[0])
                   for u, o in zip(bunits, opts)]
        incomplete = []
        for u in bunits:
            inc = []
            for rid in u["members"]:
                done, tot = progress(rid, band)
                if tot and done < tot:
                    inc.append("%d von %d" % (done, tot))
            incomplete.append(inc)
        # Bezugspunkt: zuletzt empfohlener Kanal (sofern noch Kandidat), sonst
        # der aktuelle. Einheiten mit unvollstaendigem Scan bleiben fest.
        anchor = []
        for i, u in enumerate(bunits):
            prev = previous.get(u["key"])
            if incomplete[i] or not prev or prev not in opts[i]:
                anchor.append(current[i])
            else:
                anchor.append(prev)
        sopts = [[current[i]] if incomplete[i] else opts[i] for i in range(n)]
        combos = 1
        for o in sopts:
            combos *= len(o)
        if combos <= 20000:
            import itertools
            # bei Gleichstand gewinnt die Kombination naeher am Bezugspunkt
            best = list(min(itertools.product(*sopts),
                            key=lambda a: (round(total(a), 6), sum(1 for x, y in zip(a, anchor) if x != y))))
        else:
            best = list(anchor)
            for _ in range(6):
                changed = False
                for i, o in enumerate(sopts):
                    cand = min(o, key=lambda c: total(best[:i] + [c] + best[i + 1:]))
                    if total(best[:i] + [cand] + best[i + 1:]) < total(best) - 1e-9:
                        best[i], changed = cand, True
                if not changed:
                    break
        # Hysterese (#20): Wechsel mit geringem Nutzen zuruecknehmen
        held = set()
        while True:
            diff = [i for i in range(n) if best[i] != anchor[i]]
            if not diff:
                break
            base = total(best)
            gains = {i: total(best[:i] + [anchor[i]] + best[i + 1:]) - base for i in diff}
            i = min(gains, key=gains.get)
            if gains[i] >= min_gain:
                break
            best[i] = anchor[i]
            held.add(i)
        if best != anchor and total(anchor) - total(best) < min_gain:
            held.update(i for i in range(n) if best[i] != anchor[i])
            best = list(anchor)

        for i, u in enumerate(bunits):
            rec, cur = best[i], current[i]
            change = not (u["current"] and u["current"][0] in rec)
            reasons = []
            nrec = sum(1 for rid in u["members"] for nlo, nhi, _ in foreign_at(rid, band)
                       if nlo < span(rec)[1] and nhi > span(rec)[0])
            ncur = sum(1 for rid in u["members"] for nlo, nhi, _ in foreign_at(rid, band)
                       if nlo < span(cur)[1] and nhi > span(cur)[0])
            if u["mesh"]:
                reasons.append("Mesh-Gruppe%s: alle Router müssen denselben Kanal nutzen und gleichzeitig "
                               "umgestellt werden." % (" („%s“)" % "“, „".join(u["mesh_ids"]) if u.get("mesh_ids") else ""))
                if u.get("unlinked"):
                    reasons.append("Mesh-Verbindung von %s derzeit nicht aufgebaut – zählt wegen gleicher mesh_id "
                                   "trotzdem zur Gruppe." % ", ".join(u["unlinked"]))
            if incomplete[i]:
                reasons.append("Noch kein Wechselvorschlag: Scan unvollständig (%s Kanälen) – erst mit vollständigem "
                               "Bild wird ein Wechsel empfohlen." % ", ".join(incomplete[i]))
                if u.get("passive"):
                    reasons.append("%s scannt nicht aktiv (Grundeinstellungen → WLAN-Scan → „Aktiv scannen auf“)."
                                   % ", ".join(u["passive"]))
            elif change:
                gain = total(best[:i] + [cur] + best[i + 1:]) - total(best)
                reasons.append("Fremde Netze am Standort: %d auf %s, aktuell %d." % (nrec, chans_text(rec), ncur))
                clo, chi = span(cur)
                if avoid_unii3 and unii3(band, cur) and not unii3(band, rec):
                    reasons.append("Weg von 149–165: dort nur 25 mW, und Geräte mit älterer Länderliste finden "
                                   "Netze auf diesen Kanälen nicht.")
                if avoid_dfs and band == "5g" and clo < DFS_HI and chi > DFS_LO and not (span(rec)[0] < DFS_HI and span(rec)[1] > DFS_LO):
                    reasons.append("DFS vermieden: bei Radar muss der Kanal gewechselt werden"
                                   + (" – das Mesh bricht dabei kurz ab." if u["mesh"] else "."))
                for j, v in enumerate(bunits):
                    if j != i:
                        _, s = pair_cost(u, cur, v, current[j])
                        if s is not None:
                            reasons.append("Überschneidet sich aktuell mit %s (%d dBm)." % (v["names"], s))
                if gain > 0:
                    reasons.append("Bewertung %s Punkte besser." % ("%.1f" % gain).replace(".", ","))
                note = power_note(u, rec) if power_note else None
                if note:
                    reasons.append(note)
            elif avoid_unii3 and unii3(band, rec):
                reasons.append("Beibehalten, obwohl 149–165 nicht empfohlen wird (eingeschränkte Geräteunterstützung) "
                               "– kein ausreichend guter Ausweichkanal.")
            elif i in held:
                reasons.append("Beibehalten – ein anderer Kanal wäre nur geringfügig besser (fremde Netze: %d)." % nrec)
            else:
                reasons.append("Beibehalten – kein besserer Kanal (fremde Netze: %d)." % nrec)
            for j, v in enumerate(bunits):
                if j != i:
                    _, s = pair_cost(u, rec, v, best[j])
                    if s is not None:
                        reasons.append("Hört %s auf überlappendem Kanal (%d dBm) – ohne Ausweichkanal." % (v["names"], s))
            unknown = [rid for rid in u["members"] if not has_data(rid, band)]
            if unknown and not incomplete[i]:
                reasons.append("Teilweise keine Scan-Daten – eigene Router vorsichtshalber getrennt.")
            rows.append({
                "key": u["key"], "band": band, "members": u["members"], "names": u["names"],
                "mesh": u["mesh"], "mesh_ids": u.get("mesh_ids") or [],
                "current": chans_text(u["current"]) if u["current"] else None,
                "recommended": chans_text(rec), "change": change,
                "channels": list(rec),
                "preliminary": bool(incomplete[i]),
                "reason": " ".join(reasons),
            })
    return rows


def apply_plan_recommendations(scan, plan):
    """Die "Empfehlung" je Router und Band (Registerkarten, MQTT
    .../scan/<band>/recommendation) kommt aus dem gemeinsamen Kanalplan (#20)
    - so beruecksichtigt sie Mesh-Gruppen und andere eigene Router und
    widerspricht dem Kanalplan nicht."""
    by = {}
    for row in (plan or {}).get("rows") or []:
        for rid in row["members"]:
            by[(rid, row["band"])] = row
    for r in (scan or {}).get("routers") or []:
        for band, data in (r.get("bands") or {}).items():
            row = by.get((r["id"], band))
            if row is None:
                data["recommendation"] = {"text": "–", "channels": [], "change": False}
                continue
            txt = "Kanal " + row["recommended"]
            if row.get("preliminary"):
                txt = "noch offen (Scan unvollständig)"
            elif row["change"]:
                txt += " statt " + (row["current"] or "–")
            else:
                txt += " beibehalten"
            if row["mesh"] and not row.get("preliminary"):
                txt += " (Mesh-Gruppe)"
            data["recommendation"] = {"text": txt, "channels": [] if row.get("preliminary") else row["channels"],
                                      "change": bool(row["change"])}


# ---- Persistenz (SQLite als einfacher JSON-Key/Value-Speicher) -----------

class Store:
    def __init__(self, path):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        # Geloeschte personenbezogene Daten auch physisch ueberschreiben statt
        # sie nur als freie Seiten in der Datei liegen zu lassen.
        self.conn.execute("PRAGMA secure_delete=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.conn.commit()
        # Die Datenbank enthaelt personenbezogene Daten - nur fuer den Dienst
        # lesbar, auch wenn sie von einer aelteren Version mit 0644 stammt.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(path + suffix, 0o600)
            except OSError:
                pass
        self.lock = threading.Lock()

    def get_json(self, key, default):
        with self.lock:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except Exception:
            return default

    def set_json(self, key, value):
        payload = json.dumps(value, ensure_ascii=False)
        with self.lock:
            self.conn.execute(
                "INSERT INTO kv(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, payload),
            )
            self.conn.commit()


# ---- Zentraler Zustand + Roam-/Connect-/Disconnect-Erkennung -------------

class MeshState:
    def __init__(self, store):
        self.lock = threading.RLock()
        self.store = store
        self.routers = {rid: {"error": "Noch keine Antwort erhalten"} for rid in ROUTERS}
        self.generated_at = {}
        self.names = store.get_json("device_names", {})
        self.ips = store.get_json("device_ips", {})
        self.nicknames = store.get_json("nicknames", {})
        self.last_seen = store.get_json("last_seen", {})  # mac -> {"rid":..., "ssid":...} (aeltere Daten: mac -> routerId als reiner String)
        self.log = store.get_json("log", [])
        # mac -> Zeitpunkt (ms) der letzten Beobachtung dieses Geraets, egal
        # ob als WLAN-Client (new_assignment) oder nur per DHCP-Lease/ARP
        # (names/ips) - Grundlage fuer die Speicherbegrenzung in
        # _prune_expired(). Bewusst getrennt von "last_seen" oben: das wird
        # jeden Zyklus komplett neu aufgebaut (nur aktuell verbundene WLAN-
        # Clients), dieses hier bleibt bestehen, bis die Aufbewahrungsfrist
        # abgelaufen ist.
        self.device_last_seen_ts = store.get_json("device_last_seen_ts", {})
        # Stuendliche, anonyme Zusammenfassung ohne MAC-Adresse (siehe
        # DEFAULT_CONFIG["privacy"] oben) - kein personenbezogenes Datum,
        # daher keine Ablaufgrenze in _prune_expired().
        # Struktur: {"<YYYY-MM-DDTHH>": {"<router_id>": {
        #   "connect": n, "roam": n, "disconnect": n,
        #   "signal_sum": f, "signal_n": n,
        #   "by_band": {"<band>": {"signal_sum": f, "signal_n": n}},
        # }}}
        self.stats = store.get_json("stats_hourly", {})
        # Sperrliste aus der Weboberflaeche (#3); dazu IGNORE_MACS aus der
        # Konfiguration
        self.optout = {m for m in store.get_json("optout_macs", []) if MAC_RE.match(m)}
        self._stats_dirty = False
        self._last_prune_ms = 0
        # Kanalauslastung - rein im RAM, bewusst NICHT persistiert: es
        # sind kurzlebige gleitende Differenzen (s. UTIL_WINDOW_SEC), nach
        # einem Neustart des Dienstes baut sich die Historie binnen eines
        # Intervalls von selbst wieder auf.
        self.util_history = {}  # rid -> ifname -> deque[(ts, sample-dict)]
        self.util_latest = {}   # rid -> ifname -> berechnetes Ergebnis oder None
        # WLAN-Scan (#13): bssid -> (zeitpunkt zuletzt gesehen, netz, rid);
        # nur im Arbeitsspeicher, Eintraege verfallen nach SCAN_MAX_AGE_SEC
        self.scan_bss = {}       # rid -> {bssid: (zuletzt gesehen, netz)} (#16: je Router)
        self.scan_own_aps = {}   # rid -> {bssid: ssid} der eigenen AP-Interfaces
        self.scan_at = {}        # rid -> zeitpunkt des letzten Scans
        self._scan_cache = {}    # rid -> (schluessel, auswertung)
        self.scan_self = {}      # rid -> eigene AP-/Mesh-Interfaces (#17)
        self.scan_freqs = {}     # rid -> Menge unterstuetzter Frequenzen
        self.scan_done = {}      # rid -> {freq: zeitpunkt aktiv gescannt}
        self.links = {}          # rid -> Verbindungsdaten (#4), Client-MACs verworfen
        self.switch_data = {}    # Switch-ID -> ausgelesene Werte (#22), ohne Client-MACs
        self.scan_meshcfg = {}   # rid -> [{"band", "mesh_id"}] aus der Konfiguration (#20)
        self.scan_active = {}    # rid -> ob der letzte Scan aktiv Kanaele gescannt hat
        self.scan_power = {}     # rid -> {freq: hoechste Sendeleistung dBm} (#19, nur Hinweis)
        self.scan_noir = {}      # rid -> Frequenzen mit "no IR" (#18, nie empfehlen)
        self._plan_cache = (None, None)
        self._plan_prev = {}     # unit-key -> zuletzt empfohlene Kanaele (Hysterese, #20)

    @staticmethod
    def _flat_clients(router_result):
        flat = {}
        if not router_result or "error" in router_result or "ssids" not in router_result:
            return flat
        for ssid_name, bucket in router_result.get("ssids", {}).items():
            for mac, c in (bucket.get("clients") or {}).items():
                if MAC_RE.match(mac):
                    flat[mac] = {"mac": mac, "signal": c.get("signal"), "band": c.get("band"), "ssid": ssid_name}
        return flat

    def set_router_error(self, rid, message):
        with self.lock:
            self.routers[rid] = {"error": message}
            self._recompute_and_log()

    def update_router(self, rid, router_result, names, ips):
        with self.lock:
            self.routers[rid] = router_result
            self.generated_at[rid] = time.time()

            # Jedes Geraet, das diesen Zyklus per DHCP-Lease/ARP auftaucht,
            # gilt als "gerade beobachtet" - unabhaengig davon, ob sich sein
            # Name/IP seit dem letzten Mal geaendert hat (ein unveraendertes
            # DHCP-Lease ist trotzdem ein Beleg, dass das Geraet noch da
            # ist). Das haelt device_last_seen_ts fuer die Speicherbegrenzung
            # aktuell, s. _prune_expired().
            now_ms = int(time.time() * 1000)
            for mac in set(names) | set(ips):
                self.device_last_seen_ts[mac] = now_ms

            changed_names = False
            for mac, name in names.items():
                if name and self.names.get(mac) != name:
                    self.names[mac] = name
                    changed_names = True
            changed_ips = False
            for mac, ip in ips.items():
                if ip and self.ips.get(mac) != ip:
                    self.ips[mac] = ip
                    changed_ips = True
            if changed_names:
                self.store.set_json("device_names", self.names)
            if changed_ips:
                self.store.set_json("device_ips", self.ips)

            self._recompute_and_log()

    @staticmethod
    def _prev_rid(prev):
        # last_seen-Eintrag: neues Format {"rid":..., "ssid":...}, alte Daten
        # (vor v15) waren ein reiner routerId-String - beides akzeptieren.
        if isinstance(prev, dict):
            return prev.get("rid")
        return prev

    @staticmethod
    def _prev_ssid(prev):
        return prev.get("ssid") if isinstance(prev, dict) else None

    def _recompute_and_log(self):
        # Muss unter self.lock aufgerufen werden.
        # mac -> {"rid":..., "ssid":..., "signal":...} - die SSID wird mit
        # abgelegt, damit das Ereignis-Log auch spaeter noch weiss, an welcher
        # SSID ein Ereignis stattfand (fuer die Farbmarkierung im Log),
        # unabhaengig davon, ob der Client inzwischen die SSID gewechselt hat
        # oder ganz weg ist.
        new_assignment = {}
        for rid, rr in self.routers.items():
            for mac, info in self._flat_clients(rr).items():
                new_assignment[mac] = {
                    "rid": rid, "ssid": info.get("ssid"), "signal": info.get("signal"),
                    "band": info.get("band"),
                }

        ts = int(time.time() * 1000)
        changed = False
        for mac, info in new_assignment.items():
            self.device_last_seen_ts[mac] = ts
            to_rid = info["rid"]
            ssid = info["ssid"]
            sig = info["signal"]
            band = info["band"]
            prev = self.last_seen.get(mac)
            from_rid = self._prev_rid(prev)
            if from_rid is None:
                self.log.append({"time": ts, "kind": "connect", "mac": mac, "from": None, "to": to_rid, "signal": sig, "ssid": ssid})
                self._bump_stat(ts, to_rid, "connect", sig, band)
                changed = True
            elif from_rid != to_rid:
                self.log.append({"time": ts, "kind": "roam", "mac": mac, "from": from_rid, "to": to_rid, "signal": sig, "ssid": ssid})
                self._bump_stat(ts, to_rid, "roam", sig, band)
                changed = True
        for mac, prev in list(self.last_seen.items()):
            if mac not in new_assignment:
                from_rid = self._prev_rid(prev)
                self.log.append({
                    "time": ts, "kind": "disconnect", "mac": mac,
                    "from": from_rid, "to": None, "signal": None,
                    "ssid": self._prev_ssid(prev),
                })
                self._bump_stat(ts, from_rid, "disconnect")
                changed = True

        self.last_seen = new_assignment
        self.store.set_json("last_seen", self.last_seen)
        if changed:
            if len(self.log) > LOG_MAX:
                self.log = self.log[-LOG_MAX:]
            self.store.set_json("log", self.log)
        if new_assignment:
            self.store.set_json("device_last_seen_ts", self.device_last_seen_ts)
        if self._stats_dirty:
            self.store.set_json("stats_hourly", self.stats)
            self._stats_dirty = False

        self._prune_expired(ts)

    def _bump_stat(self, ts_ms, rid, kind, signal=None, band=None):
        # Muss unter self.lock aufgerufen werden. Anonyme, geraeteunabhaengige
        # Zusammenfassung (kein MAC-Feld!) - s. DEFAULT_CONFIG["privacy"] und
        # self.stats oben.
        if not STATS_ENABLED or not rid:
            return
        bucket = self.stats.setdefault(_hour_bucket(ts_ms), {})
        r = bucket.setdefault(rid, {
            "connect": 0, "roam": 0, "disconnect": 0,
            "signal_sum": 0.0, "signal_n": 0, "by_band": {},
        })
        r[kind] = r.get(kind, 0) + 1
        if signal is not None:
            r["signal_sum"] += signal
            r["signal_n"] += 1
            if band:
                bb = r["by_band"].setdefault(band, {"signal_sum": 0.0, "signal_n": 0})
                bb["signal_sum"] += signal
                bb["signal_n"] += 1
        self._stats_dirty = True

    def _prune_expired(self, now_ms):
        # Muss unter self.lock aufgerufen werden. Loescht geraetebezogene
        # personenbezogene Daten (Roaming-Log, Name, IP, Nickname), deren
        # Geraet seit "privacy.retention_days" nicht mehr beobachtet wurde -
        # echte Speicherbegrenzung (Art. 5 Abs. 1 lit. e DSGVO), nicht nur
        # eine Anzeige-/Anzahlgrenze wie LOG_MAX. self.stats ist davon
        # bewusst ausgenommen: keine MAC-Adresse enthalten, also kein
        # personenbezogenes Datum, s. DEFAULT_CONFIG["privacy"].
        if now_ms - self._last_prune_ms < _PRUNE_INTERVAL_MS:
            return
        self._last_prune_ms = now_ms
        # Anonyme Statistik (#3): Stunden-Buckets aelter als
        # "privacy.stats_retention_days" loeschen (0 = unbegrenzt)
        if STATS_RETENTION_MS > 0 and self.stats:
            first = _hour_bucket(now_ms - STATS_RETENTION_MS)
            old = [k for k in self.stats if k < first]
            if old:
                for k in old:
                    del self.stats[k]
                self.store.set_json("stats_hourly", self.stats)
        if RETENTION_MS <= 0:
            return  # 0/negativ = Aufbewahrungsfrist bewusst deaktiviert
        cutoff = now_ms - RETENTION_MS

        before = len(self.log)
        self.log = [e for e in self.log if e.get("time", 0) >= cutoff]
        if len(self.log) != before:
            self.store.set_json("log", self.log)

        stale_macs = [mac for mac, seen in self.device_last_seen_ts.items() if seen < cutoff]
        if stale_macs:
            for mac in stale_macs:
                self.device_last_seen_ts.pop(mac, None)
                self.names.pop(mac, None)
                self.ips.pop(mac, None)
                self.nicknames.pop(mac, None)
            self.store.set_json("device_last_seen_ts", self.device_last_seen_ts)
            self.store.set_json("device_names", self.names)
            self.store.set_json("device_ips", self.ips)
            self.store.set_json("nicknames", self.nicknames)

    def ignored_macs(self):
        with self.lock:
            return self.optout | IGNORE_MACS

    def optout_list(self):
        with self.lock:
            return ([{"mac": m, "source": "config"} for m in sorted(IGNORE_MACS)]
                    + [{"mac": m, "source": "web"} for m in sorted(self.optout - IGNORE_MACS)])

    def set_optout(self, mac, ignore):
        """Geraet nie mehr erfassen (#3) - loescht zugleich alle Daten - bzw.
        wieder erfassen. Eintraege aus der Konfiguration (LuCI/config.json)
        lassen sich nur dort entfernen."""
        mac = mac.lower()
        with self.lock:
            if ignore:
                self.optout.add(mac)
            else:
                if mac in IGNORE_MACS:
                    raise ValueError("Eintrag stammt aus der Konfiguration (LuCI: Datenschutz -> Sperrliste)")
                self.optout.discard(mac)
            self.store.set_json("optout_macs", sorted(self.optout))
            if ignore:
                # aus dem aktuellen Stand nehmen, damit kein "Weg"-Ereignis
                # (mit MAC) entsteht und die Karte es sofort nicht mehr zeigt
                if self.last_seen.pop(mac, None) is not None:
                    self.store.set_json("last_seen", self.last_seen)
                for rr in self.routers.values():
                    for bucket in ((rr or {}).get("ssids") or {}).values():
                        (bucket.get("clients") or {}).pop(mac, None)
                    raw = (rr or {}).get("usteer_raw")
                    if isinstance(raw, dict):
                        for k in [k for k in raw if str(k).lower() == mac]:
                            del raw[k]
        if ignore:
            self.erase_device(mac)

    def erase_device(self, mac):
        # Sofort-Loeschung auf Zuruf fuer eine einzelne MAC-Adresse (Art. 17
        # DSGVO, Recht auf Loeschung) - unabhaengig von der automatischen
        # Frist in _prune_expired(). Ueber POST /api/erase ansprechbar.
        with self.lock:
            before = len(self.log)
            self.log = [e for e in self.log if e.get("mac") != mac]
            removed_log = before - len(self.log)
            # Bewusst NICHT als "or"-Kette mit Kurzschlussauswertung - sonst
            # wuerden z. B. ips/nicknames/device_last_seen_ts gar nicht erst
            # geleert, sobald schon names.pop() etwas gefunden hat.
            had_name = self.names.pop(mac, None) is not None
            had_ip = self.ips.pop(mac, None) is not None
            had_nickname = self.nicknames.pop(mac, None) is not None
            had_seen = self.device_last_seen_ts.pop(mac, None) is not None
            had_data = had_name or had_ip or had_nickname or had_seen or removed_log > 0
            if had_data:
                self.store.set_json("log", self.log)
                self.store.set_json("device_names", self.names)
                self.store.set_json("device_ips", self.ips)
                self.store.set_json("nicknames", self.nicknames)
                self.store.set_json("device_last_seen_ts", self.device_last_seen_ts)
            return removed_log

    def update_survey(self, rid, survey):
        # survey: phy -> {"freq_mhz", "active_ms", "busy_ms", "receive_ms",
        # "transmit_ms", "bss_receive_ms", "noise_dbm", "band", "channel",
        # "ifname", "iftype", "ssid"} - kumulative Zaehler aus
        # "iw dev <ifname> survey dump" seit Interface-Up (s. parse_survey_output).
        with self.lock:
            now = time.time()
            router_hist = self.util_history.setdefault(rid, {})
            router_latest = self.util_latest.setdefault(rid, {})
            for phy, sample in (survey or {}).items():
                if sample is None:
                    continue
                dq = router_hist.setdefault(phy, deque())
                # Kanalwechsel (z. B. AP des Messpunkts wechselt den Kanal):
                # Zaehler beziehen sich dann auf einen anderen Kanal - alte
                # Samples verwerfen statt ueber zwei Kanaele zu mitteln.
                if dq and dq[-1][1].get("freq_mhz") != sample.get("freq_mhz"):
                    dq.clear()
                dq.append((now, sample))
                # Nur so viel Historie behalten wie fuer die naechste Differenz
                # gebraucht wird (etwas mehr als 2x Fensterbreite als Puffer
                # gegen unregelmaessige Poll-Abstaende).
                cutoff = now - (UTIL_WINDOW_SEC * 2 + 5)
                while len(dq) > 2 and dq[0][0] < cutoff:
                    dq.popleft()
                computed = self._compute_util(dq)
                if computed is not None:
                    for key in ("band", "channel", "ifname", "iftype", "ssid", "noise_dbm", "driver"):
                        computed[key] = sample.get(key)
                    # Client-Interface (Messpunkt): Signal des verbundenen AP
                    # und Signal-Rausch-Abstand (#12)
                    signal = self._client_signal(sample)
                    computed["signal_dbm"] = signal
                    noise = sample.get("noise_dbm")
                    computed["snr_db"] = (signal - noise) if signal is not None and noise is not None else None
                router_latest[phy] = computed

    @staticmethod
    def _compute_util(deque_samples):
        # Kernstueck der Kanalauslastung: NICHT der Anteil seit
        # Router-/Interface-Start, sondern die Differenz zwischen dem
        # juengsten Sample und dem aeltesten Sample, das mindestens
        # UTIL_WINDOW_SEC zurueckliegt - macht aus den kumulativen
        # Kernel-Zaehlern eine "letzte N Sekunden"-Rate.
        if len(deque_samples) < 2:
            return None
        newest_ts, newest = deque_samples[-1]
        reference = deque_samples[0]
        for ts, counters in deque_samples:
            if newest_ts - ts >= UTIL_WINDOW_SEC:
                reference = (ts, counters)
            else:
                break
        ref_ts, ref = reference
        elapsed_sec = newest_ts - ref_ts
        if elapsed_sec <= 0:
            return None

        def d(key):
            a = ref.get(key)
            b = newest.get(key)
            if a is None or b is None:
                return None
            delta = b - a
            # Negative Differenz = Zaehler-Ueberlauf/Interface-Neustart
            # zwischen den Samples - dann lieber "nicht verfuegbar" als ein
            # falscher Wert.
            return delta if delta >= 0 else None

        active_delta = d("active_ms")
        busy_delta = d("busy_ms")
        receive_delta = d("receive_ms")
        transmit_delta = d("transmit_ms")
        bss_receive_delta = d("bss_receive_ms")
        if active_delta is None or active_delta <= 0:
            return None

        def pct(ms):
            return round(ms / active_delta * 100, 1)

        # Eigener Verkehr ueber die Airtime-Zaehler der verbundenen Stationen
        # (#11) - unabhaengig davon, ob der Chip BSS-Empfangszeit liefert.
        sta = MeshState._station_airtime(ref, newest)

        base = {
            "freq_mhz": newest.get("freq_mhz"),
            "window_sec": round(elapsed_sec, 1),
            "active_ms": active_delta,
            "busy_pct": pct(min(busy_delta, active_delta)) if busy_delta is not None else None,
        }

        if bss_receive_delta is None and receive_delta is not None and transmit_delta is not None:
            # Treiber ohne "channel BSS receive time" (z. B. ath9k: AR9340,
            # AR9580) - keine Aufteilung eigen/fremd moeglich. Stattdessen
            # ehrlich gemessene Anteile (User-Entscheidung, Issue #5):
            #   Senden    = transmit
            #   Empfang   = receive (eigenes Netz UND Nachbarn zusammen)
            #   Stoerung  = busy - receive - transmit (Kanal belegt, aber kein
            #               dekodierbarer WLAN-Frame: andere Funktechnik,
            #               zu schwache/kollidierte Frames)
            #   Frei      = active - busy
            rx_ms, tx_ms = receive_delta, transmit_delta
            if rx_ms + tx_ms > active_delta:
                scale = active_delta / (rx_ms + tx_ms)
                rx_ms *= scale
                tx_ms *= scale
            busy = min(busy_delta, active_delta) if busy_delta is not None else rx_ms + tx_ms
            busy = max(busy, rx_ms + tx_ms)
            other_ms = busy - rx_ms - tx_ms
            free_ms = active_delta - busy
            base.update({
                "mode": "rx_tx",
                "rx_ms": round(rx_ms), "tx_ms": round(tx_ms),
                "other_ms": round(other_ms), "free_ms": round(free_ms),
                "rx_pct": pct(rx_ms), "tx_pct": pct(tx_ms),
                "other_pct": pct(other_ms), "free_pct": pct(free_ms),
            })
            if sta is not None:
                # Empfang aufteilen: von den eigenen Stationen empfangen
                # (gemessen) vs. Rest = andere WLANs auf dem Kanal (#11)
                rx_own = min(sta["rx_ms"], rx_ms)
                base.update({
                    "rx_own_ms": round(rx_own), "rx_other_ms": round(rx_ms - rx_own),
                    "rx_own_pct": pct(rx_own), "rx_other_pct": pct(rx_ms - rx_own),
                })
            MeshState._add_station_fields(base, sta, active_delta)
            return base

        # "Eigene Nutzung" = eigene BSS-Empfangszeit + eigene Sendezeit (User-
        # Entscheidung): was der AP fuer/durch sein eigenes BSS gesendet UND
        # empfangen hat. "Fremde Nutzung" = alles, was das Radio
        # sonst noch dekodiert hat (receive_ms) abzueglich der eigenen
        # BSS-Empfangszeit - also Nachbarnetze/Fremdgeraete auf demselben Kanal.
        own_ms = None
        foreign_ms = None
        if bss_receive_delta is not None and transmit_delta is not None:
            own_ms = bss_receive_delta + transmit_delta
        if receive_delta is not None and bss_receive_delta is not None:
            foreign_ms = max(0, receive_delta - bss_receive_delta)

        if own_ms is None or foreign_ms is None:
            # Typischerweise: Treiber liefert kein "channel BSS receive time"
            # (s. Kommentar bei _SURVEY_FIELD_RE) - Segmente bleiben None,
            # Frontend zeigt "nicht verfuegbar" statt falscher Werte.
            return None

        # 100% moegliche Auslastung = tatsaechliche channel-active-time-
        # Differenz (User-Entscheidung) statt einer fest angenommenen
        # Intervalllaenge - robust gegen Poll-Jitter/verpasste Zyklen.
        if own_ms + foreign_ms > active_delta:
            scale = active_delta / (own_ms + foreign_ms)
            own_ms *= scale
            foreign_ms *= scale
        rest_ms = active_delta - (own_ms + foreign_ms)

        base.update({
            "mode": "own_foreign",
            "own_ms": round(own_ms),
            "foreign_ms": round(foreign_ms),
            "rest_ms": round(rest_ms),
            "own_pct": round(own_ms / active_delta * 100, 1),
            "foreign_pct": round(foreign_ms / active_delta * 100, 1),
            "rest_pct": round(rest_ms / active_delta * 100, 1),
        })
        MeshState._add_station_fields(base, sta, active_delta)
        return base

    @staticmethod
    def _client_signal(sample):
        """Signal (dBm) des AP, mit dem ein Client-Interface verbunden ist
        (aus "iw station dump" desselben Interfaces), sonst None."""
        if sample.get("iftype") != "managed":
            return None
        values = [s.get("signal_dbm") for s in (sample.get("stations") or {}).values()
                  if s.get("ifname") == sample.get("ifname") and s.get("signal_dbm") is not None]
        return max(values) if values else None

    @staticmethod
    def _station_airtime(ref, newest):
        """Summe der Sende-/Empfangszeit aller Stationen zwischen zwei
        Samples (#11). Nur Stationen, die in beiden Samples vorkommen
        (neu verbundene/getrennte fallen fuer dieses Fenster heraus).
        -> {"rx_ms", "tx_ms", "stations"} oder None, wenn der Treiber keine
        Airtime-Zaehler liefert."""
        a = ref.get("stations")
        b = newest.get("stations")
        if a is None or b is None:
            return None
        if not b:
            # Keine verbundenen Geraete - eigener Verkehr ist dann 0.
            return {"rx_ms": 0.0, "tx_ms": 0.0, "stations": 0}
        rx_us = tx_us = 0
        supported = False
        for key, nb in b.items():
            if nb.get("rx_us") is not None or nb.get("tx_us") is not None:
                supported = True
            na = a.get(key)
            if not na:
                continue
            for field in ("rx_us", "tx_us"):
                if nb.get(field) is None or na.get(field) is None:
                    continue
                delta = nb[field] - na[field]
                if delta < 0:
                    continue  # Zaehler zurueckgesetzt (Neuverbindung)
                if field == "rx_us":
                    rx_us += delta
                else:
                    tx_us += delta
        if not supported:
            return None
        return {"rx_ms": rx_us / 1000.0, "tx_ms": tx_us / 1000.0, "stations": len(b)}

    @staticmethod
    def _add_station_fields(base, sta, active_delta):
        """Eigener Verkehr (gemessen ueber die Stationen) zum Abgleich mit
        der Kanalauslastung (#11)."""
        if sta is None:
            base["sta_available"] = False
            return
        total = min(sta["rx_ms"] + sta["tx_ms"], active_delta)
        base.update({
            "sta_available": True,
            "sta_count": sta["stations"],
            "sta_rx_ms": round(sta["rx_ms"]),
            "sta_tx_ms": round(sta["tx_ms"]),
            "sta_pct": round(total / active_delta * 100, 1),
        })

    def rename(self, mac, name):
        mac = mac.lower()
        with self.lock:
            if name:
                self.nicknames[mac] = name
            else:
                self.nicknames.pop(mac, None)
            self.store.set_json("nicknames", self.nicknames)

    def snapshot(self):
        data = self._snapshot_core()
        data["scan"] = self.scan_snapshot()
        data["links"] = self.links_snapshot()
        data["plan"] = self.plan_snapshot(data["links"])
        apply_plan_recommendations(data["scan"], data["plan"])
        return data

    def _snapshot_core(self):
        with self.lock:
            router_status = {}
            for rid in ROUTERS:
                rr = self.routers.get(rid) or {}
                router_status[rid] = rr.get("error", "ok") if "error" in rr else "ok"
            # Datenminimierung: Hostnamen nur fuer Geraete, die die Karte
            # tatsaechlich anzeigt (aktuell im WLAN oder im Ereignis-Log) -
            # nicht fuer jedes Geraet aus den DHCP-Leases (auch kabelgebundene).
            # IP-Adressen braucht die Seite gar nicht, sie werden nur intern
            # (Speicherbegrenzung) gefuehrt.
            shown = set(self.last_seen) | {e.get("mac") for e in self.log} | set(self.nicknames)
            for rr in self.routers.values():
                for macs in ((rr or {}).get("usteer_raw") or {}).keys():
                    shown.add(str(macs).lower())
            return {
                "routers": self.routers,
                "names": {mac: n for mac, n in self.names.items() if mac in shown},
                "nicknames": self.nicknames,
                "log": self.log,
                "optout": self.optout_list(),
                "channelUtil": self.util_latest,
                "meta": {
                    "generatedAt": int(max(self.generated_at.values()) * 1000) if self.generated_at else 0,
                    "routerStatus": router_status,
                },
            }

    def status(self):
        """Nur der Erreichbarkeitsstatus je Router - ohne geraetebezogene
        Daten (fuer die Statusspalte in luci-app-mesh-roaming)."""
        with self.lock:
            router_status = {}
            for rid in ROUTERS:
                rr = self.routers.get(rid) or {}
                router_status[rid] = rr["error"] if "error" in rr else "ok"
            return {
                # Version des laufenden Dienstes - luci-app-mesh-roaming
                # vergleicht sie mit dem installierten Paket und weist auf
                # einen fehlenden Neustart nach einem Upgrade hin (#9).
                "version": __version__,
                "generatedAt": int(max(self.generated_at.values()) * 1000) if self.generated_at else 0,
                "routerStatus": router_status,
                # Switches (#22): "ok", "pending" oder Fehlertext
                "switchStatus": {s["id"]: ("pending" if s["id"] not in self.switch_data else
                                           self.switch_data[s["id"]].get("error") or "ok")
                                 for s in SWITCHES if s["method"] != "none"},
            }

    def client_counts_per_router(self):
        # Messpunkte ("sensor") haben keine Clients - keine Zahl melden.
        with self.lock:
            return {rid: len(self._flat_clients(self.routers.get(rid)))
                    for rid, r in ROUTERS.items() if r.get("role") != "sensor"}

    def update_scan(self, rid, nets, own_aps, info=None):
        info = info or {}
        with self.lock:
            now = time.time()
            self.scan_at[rid] = now
            self.scan_own_aps[rid] = own_aps
            if "self" in info:
                self.scan_self[rid] = info["self"]
            if info.get("freqs"):
                self.scan_freqs[rid] = set(info["freqs"])
            if info.get("maxpower"):
                self.scan_power[rid] = dict(info["maxpower"])
            if info.get("freqs"):
                self.scan_noir[rid] = set(info.get("noir") or ())
            if "mesh_cfg" in info:
                self.scan_meshcfg[rid] = list(info["mesh_cfg"])
            self.scan_active[rid] = bool(info.get("scanned"))
            done = self.scan_done.setdefault(rid, {})
            for f in info.get("scanned") or []:
                done[f] = now
            bss = self.scan_bss.setdefault(rid, {})
            for n in nets:
                seen = now - n.get("last_seen_ms", 0) / 1000.0
                old = bss.get(n["bssid"])
                if old is None or seen >= old[0]:
                    bss[n["bssid"]] = (seen, n)
            cutoff = now - SCAN_MAX_AGE_SEC
            for bssid in [b for b, v in bss.items() if v[0] < cutoff]:
                del bss[bssid]
            for f in [f for f, ts in done.items() if ts < cutoff]:
                del done[f]

    def _self_nets(self, rid):
        """Eigene AP-/Mesh-Interfaces als Netz-Eintraege (#17): ein Router
        sieht sich im Scan nicht selbst."""
        out = []
        for e in self.scan_self.get(rid) or []:
            span = None
            if e.get("center") and e.get("width"):
                span = (e["center"] - e["width"] // 2, e["center"] + e["width"] // 2)
            out.append({"bssid": "self:" + e["bssid"], "freq": e["freq"], "signal": None,
                        "ssid": e["name"] if e["kind"] == "ap" else "Mesh",
                        "self": True, "kind": e["kind"], "span": span, "sta_count": None,
                        "util_pct": None, "last_seen_ms": 0})
        return out

    def _progress(self, rid, band):
        sup = [f for f in (self.scan_freqs.get(rid) or ()) if band_for_freq(f) == band]
        done = self.scan_done.get(rid) or {}
        return (sum(1 for f in sup if f in done), len(sup))

    def _own_channels(self, rid):
        """Eigene Messung des Routers je Band (aus der Kanalauslastung):
        band -> {"channel", "pct"} - der Kanal, auf dem er funkt."""
        out = {}
        for phy in sorted(self.util_latest.get(rid) or {}):
            v = self.util_latest[rid][phy]
            if v and v.get("band") and v.get("channel") and v.get("busy_pct") is not None:
                out.setdefault(v["band"], {"channel": v["channel"], "pct": v["busy_pct"]})
        return out

    def scan_snapshot(self):
        """WLAN-Scan je Router (#16) fuer data.json/MQTT: was jeder Router an
        seinem Standort empfaengt. Die Auswertung je Router wird
        zwischengespeichert, bis ein neuer Scan eintrifft; die eigene Messung
        (Kanalauslastung) wird bei jedem Abruf frisch eingesetzt."""
        with self.lock:
            own_bssids = set()
            own_ssids = {s.lower() for s in SCAN_OWN_SSIDS}
            for aps in self.scan_own_aps.values():
                for bssid, ssid in aps.items():
                    own_bssids.add(bssid)
                    if ssid:
                        own_ssids.add(ssid.lower())
            own_key = (frozenset(own_bssids), frozenset(own_ssids))
            work = []
            for rid in ROUTERS:
                nets = [v[1] for v in (self.scan_bss.get(rid) or {}).values()]
                if nets or self.scan_self.get(rid):
                    nets = nets + self._self_nets(rid)
                key = (self.scan_at.get(rid), len(nets), own_key)
                cached = self._scan_cache.get(rid)
                work.append((rid, nets, key, cached if cached and cached[0] == key else None,
                             self.scan_at.get(rid), self._own_channels(rid)))

        def is_own(n):
            return (n.get("self") or n["bssid"] in own_bssids
                    or (n["ssid"] or "").lower() in own_ssids)

        with self.lock:
            progress = {rid: {b: self._progress(rid, b) for b in ("2g", "5g")} for rid in ROUTERS}
            active = dict(self.scan_active)
        routers, hidden = [], []
        for rid, nets, key, cached, at, own_ch in work:
            name = ROUTERS[rid].get("name", rid)
            if not [n for n in nets if not n.get("self")]:
                hidden.append(name)
                continue
            if cached is None:
                cached = (key, analyze_scan(nets, is_own, use_bss_load=False))
                with self.lock:
                    self._scan_cache[rid] = cached
            bands = {}
            for band, data in cached[1].items():
                own = own_ch.get(band)
                d = dict(data)
                # Auslastung NUR aus der eigenen Messung, auf dem eigenen Kanal
                d["channels"] = [dict(r, measured_pct=(own["pct"] if own and r["channel"] == own["channel"] else None))
                                 for r in data["channels"]]
                d["own_util"] = own
                d["measured_channels"] = 1 if own and any(r["channel"] == own["channel"] for r in data["channels"]) else 0
                done, total_ch = progress[rid][band]
                d["progress"] = {"done": done, "total": total_ch} if total_ch else None
                d["active"] = active.get(rid)
                bands[band] = d
            routers.append({"id": rid, "name": name, "updated_at": int(at * 1000) if at else None,
                            "bands": bands})
        return {
            "enabled": SCAN_INTERVAL_SEC > 0,
            "interval_sec": SCAN_INTERVAL_SEC,
            "routers": routers,
            "hidden": hidden,
        }

    def update_links(self, rid, data):
        """Verbindungsdaten eines Routers (#4). Aus der Bridge-Tabelle bleiben
        nur MAC-Adressen anderer Router - Client-MACs werden hier verworfen."""
        with self.lock:
            known = set()
            for other, d in self.links.items():
                known.update((d.get("macs") or {}).values())
            known.update((data.get("macs") or {}).values())
            data["fdb"] = [(br, mac, port) for br, mac, port in data.get("fdb") or [] if mac in known]
            data["at"] = time.time()
            self.links[rid] = data

    def router_mac_owner(self):
        """MAC-Adresse -> Router-ID (alle Interfaces aller Router)."""
        with self.lock:
            owner = {}
            for rid, d in self.links.items():
                for mac in (d.get("macs") or {}).values():
                    owner.setdefault(mac, rid)
            return owner

    def update_switch(self, sid, data):
        data["at"] = time.time()
        with self.lock:
            self.switch_data[sid] = data

    def links_snapshot(self):
        """Kanten zwischen Routern (#4) fuer data.json/MQTT."""
        with self.lock:
            links = {rid: d for rid, d in self.links.items() if rid in ROUTERS}
            sw_data = dict(self.switch_data)
        owner = {}
        for rid, d in links.items():
            for mac in (d.get("macs") or {}).values():
                owner.setdefault(mac, rid)
        edges = {}

        def add(a, b, typ, used, mbit=None, signal=None, via=None, band=None):
            if a == b:
                return None
            x, y = sorted((a, b))
            e = edges.setdefault((x, y, typ), {"a": x, "b": y, "type": typ, "used": False, "mbit": None,
                                                "signal": None, "via": [], "band": band})
            e["used"] = e["used"] or used
            if mbit is not None:
                e["mbit"] = max(e["mbit"] or 0, mbit)
            if signal is not None:
                e["signal"] = max(e["signal"], signal) if e["signal"] is not None else signal
            if via and via not in e["via"]:
                e["via"].append(via)
            if band and not e.get("band"):
                e["band"] = band
            return e

        def rate(e, rid, mbit):
            # Linkgeschwindigkeit je Richtung (#22): TX-Bitrate von rid zum Peer
            if e is not None and mbit:
                e.setdefault("rates", {})[rid] = mbit

        for rid, d in links.items():
            mesh_ifs = d.get("mesh_ifs") or {}
            best_hops = {(r["nexthop"], r["iface"]) for r in d.get("bat_best") or []}
            v_algo = d.get("bat_algo") == "BATMAN_V"
            for n in d.get("bat_neigh") or []:
                peer = owner.get(n["mac"])
                if not peer:
                    continue
                typ = link_type_for_iface(n["iface"], mesh_ifs)
                mbit = n["metric"] if v_algo else None
                band = band_for_freq((mesh_ifs.get(n["iface"]) or {}).get("freq"))
                add(rid, peer, typ, (n["mac"], n["iface"]) in best_hops, mbit=mbit, via=n["iface"], band=band)
            for ifname, peers in (d.get("mesh_peers") or {}).items():
                band = band_for_freq((mesh_ifs.get(ifname) or {}).get("freq"))
                for pe in peers:
                    peer = owner.get(pe["mac"])
                    if not peer or (pe.get("plink") and pe["plink"] != "ESTAB"):
                        continue
                    if (min(rid, peer), max(rid, peer), "bat-wifi") in edges:
                        e = add(rid, peer, "bat-wifi", False, signal=pe["signal"], band=band)
                    else:
                        e = add(rid, peer, "mesh", True, mbit=pe["tx_mbit"], signal=pe["signal"], via=ifname, band=band)
                    rate(e, rid, pe.get("tx_mbit"))
        # LAN: welche anderen Router sieht ein Router hinter welchem Kabel-Port?
        nodes = [dict(n) for n in MAP_NODES]
        switch = next((n for n in nodes if n.get("type", "switch") == "switch"), None)
        hub_members = set()
        lan = []
        for rid, d in links.items():
            ports = d.get("ports") or {}
            by_port = {}
            for br, mac, port_no in d.get("fdb") or []:
                peer = owner.get(mac)
                pname = next((n for n, p in ports.items() if p["bridge"] == br and p["port_no"] == port_no), None)
                if not peer or peer == rid or not pname or _WIRELESS_PORT_RE.match(pname):
                    continue
                by_port.setdefault(pname, set()).add(peer)
            for pname, peers in by_port.items():
                pinfo = ports.get(pname) or {}
                lan.append((rid, pname, peers, pinfo.get("up", False), pinfo.get("speed")))
        for rid, pname, peers, up, speed in lan:
            if len(peers) == 1:
                add(rid, next(iter(peers)), "lan", up, mbit=speed, via=pname)
            else:
                hub_members.add(rid)
        if hub_members:
            if switch is None:
                # kein Switch eingetragen: gedachter Knoten in der Mitte
                xs = [ROUTERS[r]["map_x"] for r in hub_members]
                ys = [ROUTERS[r]["map_y"] for r in hub_members]
                switch = {"id": "_lan", "name": "LAN/Switch", "map_x": sum(xs) / len(xs),
                          "map_y": sum(ys) / len(ys) + 40, "type": "switch", "implicit": True}
                nodes.append(switch)
            for rid, pname, peers, up, speed in lan:
                if rid in hub_members and len(peers) > 1:
                    e = edges.setdefault((rid, switch["id"], "lan"), {"a": rid, "b": switch["id"], "type": "lan",
                                                                      "used": False, "mbit": None, "signal": None,
                                                                      "via": [], "band": None})
                    e["used"] = e["used"] or up
                    if speed:
                        e["mbit"] = max(e["mbit"] or 0, speed)
                    if pname not in e["via"]:
                        e["via"].append(pname)
        mesh_ids = sorted({m for d in links.values() for m in d.get("mesh_ids") or []})
        topo = switch_topology(SWITCHES, sw_data, ROUTERS, links)
        return {"enabled": LINKS_INTERVAL_SEC > 0 or bool(SWITCHES), "edges": list(edges.values()), "nodes": nodes,
                "mesh_ids": mesh_ids, "switches": topo["switches"], "attach": topo["attach"],
                "hints": topo["hints"]}

    def plan_snapshot(self, links):
        """Gemeinsamer Kanalplan (#17), zwischengespeichert bis neue Daten."""
        with self.lock:
            key = (tuple(sorted(self.scan_at.items())),
                   tuple(sorted((r, d.get("at")) for r, d in self.links.items())))
            if self._plan_cache[0] == key:
                return self._plan_cache[1]
            selfs = {rid: list(self.scan_self.get(rid) or []) for rid in ROUTERS}
            scans = {rid: [v[1] for v in (self.scan_bss.get(rid) or {}).values()] for rid in ROUTERS}
            freqs = {rid: set(self.scan_freqs.get(rid) or ()) for rid in ROUTERS}
            progress = {rid: {b: self._progress(rid, b) for b in ("2g", "5g")} for rid in ROUTERS}
            own_bssids = {rid: {e["bssid"] for e in selfs[rid] if e["kind"] == "ap"}
                          | set((self.scan_own_aps.get(rid) or {}).keys()) for rid in ROUTERS}
            # je Band: welche BSSIDs gehoeren zu welchem Router (fuer "hoert sich")
            own_band = {rid: {b: {e["bssid"] for e in selfs[rid] if e["kind"] == "ap" and band_for_freq(e["freq"]) == b}
                              for b in ("2g", "5g")} for rid in ROUTERS}
            own_ssids = {s.lower() for s in SCAN_OWN_SSIDS}
            for aps in self.scan_own_aps.values():
                own_ssids.update((s or "").lower() for s in aps.values() if s)
            meshcfg = {rid: list(self.scan_meshcfg.get(rid) or []) for rid in ROUTERS}
            maxpower = {rid: dict(self.scan_power.get(rid) or {}) for rid in ROUTERS}
            noir = {rid: set(self.scan_noir.get(rid) or ()) for rid in ROUTERS}
            active = dict(self.scan_active)
            have_links = set(self.links)
            previous = dict(self._plan_prev)
        all_own = set().union(*own_bssids.values()) if own_bssids else set()

        # Einheiten: je Band jeder Router mit eigenem AP/Mesh, Mesh-Gruppen vereint
        parent = {}

        def find(x):
            while parent.setdefault(x, x) != x:
                x = parent[x]
            return x

        linked = set()  # (rid, band) mit aufgebauter Mesh-/batman-Funkverbindung
        for e in links.get("edges") or []:
            if e["type"] in ("mesh", "bat-wifi") and e.get("band") and e["a"] in ROUTERS and e["b"] in ROUTERS:
                parent[find((e["a"], e["band"]))] = find((e["b"], e["band"]))
                linked.update(((e["a"], e["band"]), (e["b"], e["band"])))
        # Gleiche mesh_id im gleichen Band = eine Mesh-Gruppe, auch wenn die
        # Verbindung gerade nicht steht (#20): ein Kanalwechsel nur eines
        # Routers wuerde das Mesh trennen.
        for rid in ROUTERS:
            if ROUTERS[rid].get("role") == "sensor":
                continue
            for mc in meshcfg.get(rid) or []:
                parent[find((rid, mc["band"]))] = find(("mesh_id", mc["band"], mc["mesh_id"]))
        groups = {}
        for rid in ROUTERS:
            if ROUTERS[rid].get("role") == "sensor":
                continue
            for band in ("2g", "5g"):
                entries = [e for e in selfs[rid] if band_for_freq(e["freq"]) == band]
                if entries:
                    groups.setdefault(find((rid, band)), []).append((rid, band, entries))
        units = []
        for members in groups.values():
            band = members[0][1]
            rids = sorted(m[0] for m in members)
            entries = [e for _, _, es in members for e in es]
            primary = next((e for e in entries if e["kind"] == "mesh"), entries[0])
            mesh = len(rids) > 1
            name = lambda r: ROUTERS[r].get("name", r)
            units.append({
                "key": "%s/%s" % ("+".join(rids), band), "band": band, "members": rids,
                "names": ", ".join(name(r) for r in rids), "mesh": mesh,
                "mesh_ids": sorted({mc["mesh_id"] for r in rids for mc in meshcfg.get(r) or []
                                    if mc["band"] == band}) if mesh else [],
                "unlinked": [name(r) for r in rids if mesh and r in have_links and (r, band) not in linked],
                "passive": [name(r) for r in rids if active.get(r) is False],
                "width": max((e.get("width") or 20) for e in entries),
                "current": None,
                "_primary": primary,
            })
        for u in units:
            pr = u.pop("_primary")
            ch = channel_for_freq(pr["freq"])
            width = u["width"] if u["band"] == "5g" else 20
            u["current"] = next((c for c in plan_candidates(u["band"], width) if ch in c), [ch])

        def foreign_at(rid, band):
            out = []
            for n in scans.get(rid) or []:
                if band_for_freq(n["freq"]) != band or n["bssid"] in all_own or n.get("signal") is None:
                    continue
                if (n["ssid"] or "").lower() in own_ssids:
                    continue
                lo, hi = net_span(n)
                out.append((lo, hi, n["signal"]))
            return out

        def hearing(a, b, band):
            best = None
            for n in scans.get(a) or []:
                if (band_for_freq(n["freq"]) == band and n["bssid"] in own_band.get(b, {}).get(band, ())
                        and n.get("signal") is not None):
                    best = n["signal"] if best is None else max(best, n["signal"])
            return best

        def power_note(u, chans):
            """Hinweis, wenn auf 'chans' weniger Leistung moeglich ist als
            derzeit gesendet wird (#19) - fliesst nicht in die Bewertung ein."""
            notes = []
            for rid in u["members"]:
                tx = [e["txpower"] for e in selfs[rid]
                      if e.get("txpower") is not None and band_for_freq(e["freq"]) == u["band"]]
                caps = [maxpower[rid].get(chan_freq(u["band"], c)) for c in chans]
                if not tx or any(c is None for c in caps):
                    continue
                cap, now = min(caps), max(tx)
                if cap < now - 0.5:
                    notes.append("%s %g statt %g dBm" % (ROUTERS[rid].get("name", rid), cap, now))
            if not notes:
                return None
            return ("Hinweis Sendeleistung: auf %s ist weniger möglich (%s) – Funkstrecken zwischen den Routern "
                    "können schwächer werden." % (chans_text(chans), "; ".join(notes)))

        rows = compute_channel_plan(units, foreign_at, hearing,
                                    lambda rid, band: {f for f in freqs.get(rid, ())
                                                       if band_for_freq(f) == band and f not in noir.get(rid, ())},
                                    lambda rid, band: progress[rid][band],
                                    lambda rid, band: progress[rid][band][0] > 0,
                                    previous=previous, power_note=power_note)
        sensors = [ROUTERS[r].get("name", r) for r in ROUTERS if ROUTERS[r].get("role") == "sensor"]
        value = {"rows": rows, "sensors": sensors, "min_gain": PLAN_MIN_GAIN, "avoid_dfs": PLAN_AVOID_DFS,
                 "avoid_unii3": PLAN_AVOID_UNII3}
        with self.lock:
            self._plan_cache = (key, value)
            self._plan_prev = {r["key"]: r["channels"] for r in rows}
        return value

    def util_snapshot(self):
        """Kopie der aktuellen Kanalauslastung: rid -> phy -> Werte oder None."""
        with self.lock:
            return {rid: dict(per_phy) for rid, per_phy in self.util_latest.items()}

    def log_len(self):
        with self.lock:
            return len(self.log)


# ---- Router-Poller (ein Thread je Router) --------------------------------

def router_worker(rid, ip, stop_event, local=False, role="ap"):
    # "local": der Dienst laeuft auf genau diesem Router - die
    # ubus-Abfrage wird direkt ueber die lokale Shell ausgefuehrt statt per
    # SSH auf sich selbst. Timeout/Fehlerbehandlung bleiben identisch zum
    # SSH-Fall, nur der eigentliche Verbindungsaufbau entfaellt.
    remote_cmd = REMOTE_CMDS[role]
    cmd = [ "/bin/sh", "-c", remote_cmd ] if local else None
    last_scan = 0.0
    last_links = 0.0
    cycle = 0
    while not stop_event.is_set():
        # WLAN-Scan der Nachbarkanaele (#13/#17) - eigener, seltener Aufruf,
        # je Durchlauf die naechsten Kanaele (rotierend)
        if SCAN_INTERVAL_SEC > 0 and time.monotonic() - last_scan >= SCAN_INTERVAL_SEC:
            last_scan = time.monotonic()
            scan_cmd = build_scan_cmd(SCAN_TRIGGER, cycle, SCAN_PER_CYCLE)
            cycle += 1
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-c", scan_cmd] if local else build_ssh_cmd(ip, scan_cmd),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, timeout=SSH_COMMAND_TIMEOUT + 10,
                )
                lines = proc.stdout.splitlines()
                if "===DONE===" in [l.strip() for l in lines]:
                    nets, own_aps, info = parse_scan_output(lines)
                    STATE.update_scan(rid, nets, own_aps, info)
            except Exception:
                pass  # Fehler zeigt schon die normale Abfrage (Erreichbarkeit)
        # Verbindungen zu anderen Routern (#4) - nur Access Points/Mesh-Router
        if role != "sensor" and LINKS_INTERVAL_SEC > 0 and time.monotonic() - last_links >= LINKS_INTERVAL_SEC:
            last_links = time.monotonic()
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-c", LINKS_CMD] if local else build_ssh_cmd(ip, LINKS_CMD),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, timeout=SSH_COMMAND_TIMEOUT,
                )
                lines = proc.stdout.splitlines()
                if "===DONE===" in [l.strip() for l in lines]:
                    STATE.update_links(rid, parse_links_output(lines))
            except Exception:
                pass
        try:
            proc = subprocess.run(
                cmd if local else build_ssh_cmd(ip, remote_cmd),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=SSH_COMMAND_TIMEOUT,
            )
            lines = proc.stdout.splitlines()
            stripped = [l.strip() for l in lines]
            if "===DONE===" not in stripped:
                tail = lines[-3:] if lines else ["<leere Antwort>"]
                quelle = "lokaler Ausfuehrung" if local else "SSH-Antwort"
                raise RuntimeError("Unvollstaendige %s (kein ===DONE===): %s" % (quelle, " | ".join(tail)))
            result, names, ips, survey = convert_router_output(lines)
            filter_ignored(result, names, ips, survey, STATE.ignored_macs())
            STATE.update_router(rid, result, names, ips)
            STATE.update_survey(rid, survey)
        except subprocess.TimeoutExpired:
            STATE.set_router_error(rid, "Zeitueberschreitung bei " + ("lokaler Ausfuehrung" if local else "SSH-Verbindung"))
        except Exception as e:
            STATE.set_router_error(rid, str(e))
        stop_event.wait(POLL_INTERVAL_SEC)


# ---- Optionale MQTT-Zusammenfassung --------------------------------------

# Benutzername/Passwort gehen bewusst NICHT als Argument an mosquitto_pub
# (-u/-P), sonst waeren sie fuer jeden lokalen Nutzer in "ps" bzw.
# /proc/<pid>/cmdline sichtbar. Stattdessen landen sie in einer nur fuer den
# Dienst lesbaren Optionsdatei "$XDG_CONFIG_HOME/mosquitto_pub", die
# mosquitto_pub von selbst als Standardoptionen einliest (eine Option je
# Zeile, der Rest der Zeile ist der Wert - Leerzeichen im Passwort sind ok).
MQTT_OPTIONS_DIR = None   # wird in mqtt_prepare_options() gesetzt
_MQTT_ERROR_LOG_INTERVAL_SEC = 60.0


def mqtt_prepare_options():
    global MQTT_OPTIONS_DIR
    MQTT_OPTIONS_DIR = os.path.join(RUNTIME_DIR, "mqtt")
    options_path = os.path.join(MQTT_OPTIONS_DIR, "mosquitto_pub")
    if not MQTT_USERNAME:
        # Keine Anmeldung - eine evtl. alte Optionsdatei mit Zugangsdaten
        # darf nicht weiter benutzt werden.
        try:
            os.remove(options_path)
        except FileNotFoundError:
            pass
        return
    for value in (MQTT_USERNAME, MQTT_PASSWORD or ""):
        if "\n" in value or "\r" in value:
            raise SystemExit("MQTT-Benutzername/-Passwort darf keinen Zeilenumbruch enthalten.")
    os.makedirs(MQTT_OPTIONS_DIR, mode=0o700, exist_ok=True)
    os.chmod(MQTT_OPTIONS_DIR, 0o700)
    lines = ["-u %s" % MQTT_USERNAME]
    if MQTT_PASSWORD:
        lines.append("-P %s" % MQTT_PASSWORD)
    tmp_path = options_path + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp_path, options_path)


def mqtt_base_cmd():
    cmd = ["mosquitto_pub", "-h", MQTT_BROKER]
    if MQTT_PORT:
        cmd += ["-p", str(MQTT_PORT)]
    if MQTT_TLS:
        if MQTT_TLS_CAFILE:
            cmd += ["--cafile", MQTT_TLS_CAFILE]
        else:
            cmd += ["--capath", MQTT_TLS_CAPATH]
        if MQTT_TLS_INSECURE:
            cmd.append("--insecure")
    return cmd


# Kanalauslastung je Router und Funkband als einzelne Zahlen-Topics (fuer
# openHAB-Items -> InfluxDB -> Grafana):
#   <base>/<router>/util/<band>/busy      Kanal belegt gesamt, %
#   .../own, .../foreign, .../free        Treiber mit BSS-Empfangszeit (mt76)
#   .../rx, .../tx, .../other, .../free   Treiber ohne (ath9k), s. _compute_util
#   .../noise                             Rauschen, dBm
#   .../signal, .../snr                   Client-Interface: Signal des AP (dBm)
#                                         und Signal-Rausch-Abstand (dB), #12
#   .../channel                           aktueller Kanal
#   .../mode                              own_foreign (Chip trennt eigen/fremd)
#                                         oder rx_tx (Chip kann das nicht), #10
#   .../driver                            WLAN-Treiber, z. B. ath9k, mt7915e
#   .../own_sta                           eigener Verkehr ueber die verbundenen
#                                         Stationen gemessen, % (#11)
#   .../rx_own, .../rx_other              ath9k: Empfang von eigenen Stationen
#                                         bzw. von anderen WLANs, % (#11)
# <band> ist 2g/5g/6g; haben zwei Funkkarten eines Routers dasselbe Band,
# wird stattdessen der phy-Name (phy0, phy1, ...) verwendet.
_UTIL_MQTT_FIELDS = {
    "own_foreign": (("own", "own_pct"), ("foreign", "foreign_pct"), ("free", "rest_pct")),
    "rx_tx": (("rx", "rx_pct"), ("tx", "tx_pct"), ("other", "other_pct"), ("free", "free_pct")),
}


def util_mqtt_values(util):
    out = []
    for rid in sorted(util):
        per_phy = util[rid] or {}
        bands = [(v or {}).get("band") for v in per_phy.values()]
        for phy in sorted(per_phy):
            v = per_phy[phy]
            if not v:
                continue
            band = v.get("band")
            key = band if band and bands.count(band) == 1 else phy
            prefix = "%s/util/%s" % (rid, key)
            fields = [("busy", "busy_pct"), ("noise", "noise_dbm"), ("signal", "signal_dbm"),
                      ("snr", "snr_db"), ("channel", "channel"),
                      ("mode", "mode"), ("driver", "driver"), ("own_sta", "sta_pct"),
                      ("rx_own", "rx_own_pct"), ("rx_other", "rx_other_pct")]
            fields += list(_UTIL_MQTT_FIELDS.get(v.get("mode"), ()))
            for name, field in fields:
                if v.get(field) is not None:
                    out.append(("%s/%s" % (prefix, name), str(v[field])))
    return out


# WLAN-Scan je Router und Band (#16), bewusst nur zwei Topics je Band
# (jedes Topic kostet einen mosquitto_pub-Aufruf auf dem Router):
#   <base>/<router>/scan/<band>/recommendation   Empfehlung, z. B. "Kanal 6"
#   <base>/<router>/scan/<band>/networks         JSON {"1": [eigene, fremde], ...}:
#                                                Anzahl Netze auf/ueber dem Kanal
# Die eigene Auslastung steht schon in <base>/<router>/util/<band>/busy.
def scan_mqtt_values(scan):
    out = []
    for r in (scan or {}).get("routers") or []:
        for band, data in sorted((r.get("bands") or {}).items()):
            if not data.get("network_count"):
                continue
            out.append(("%s/scan/%s/recommendation" % (r["id"], band), data["recommendation"]["text"]))
            out.append(("%s/scan/%s/networks" % (r["id"], band), json.dumps(
                {str(c["channel"]): [c["own_count"], c["foreign_count"]] for c in data["channels"]},
                separators=(",", ":"))))
    return out


# Kanalplan je Router und Band (#17):
#   <base>/<router>/plan/<band>/channel   empfohlener Kanal bzw. Block ("36-48")
#   <base>/<router>/plan/<band>/change    1 = Wechsel empfohlen, 0 = beibehalten
def plan_mqtt_values(plan):
    out = []
    for row in (plan or {}).get("rows") or []:
        for rid in row["members"]:
            out.append(("%s/plan/%s/channel" % (rid, row["band"]), row["recommended"].replace("–", "-")))
            out.append(("%s/plan/%s/change" % (rid, row["band"]), "1" if row["change"] else "0"))
    return out


# Verbindungen (#4): <base>/<router>/link/<gegenstelle>/<art> = Durchsatz bzw.
# Linkgeschwindigkeit in Mbit/s (art: lan, bat-wifi, bat-lan, mesh)
def link_mqtt_values(links):
    out = []
    for e in (links or {}).get("edges") or []:
        if e.get("mbit") is not None:
            out.append(("%s/link/%s/%s" % (e["a"], e["b"], e["type"]), str(round(e["mbit"], 1))))
    # Switches (#22): <base>/switch/<id>/<port>/mbit (0 = kein Link) und
    # <base>/<router>/link/<switch>/lan
    for s in (links or {}).get("switches") or []:
        if s.get("status") != "ok":
            continue
        for p in s.get("ports") or []:
            if p.get("up") is not None:
                out.append(("switch/%s/%d/mbit" % (s["id"], p["n"]), str(p.get("mbit") or 0) if p.get("up") else "0"))
    for rid, a in ((links or {}).get("attach") or {}).items():
        if a.get("mbit"):
            out.append(("%s/link/%s/lan" % (rid, a["switch"]), str(a["mbit"])))
    return out


def mqtt_publisher(stop_event):
    if not MQTT_BROKER:
        return
    base_cmd = mqtt_base_cmd()
    env = dict(os.environ, XDG_CONFIG_HOME=MQTT_OPTIONS_DIR)
    last_error_log = 0.0

    def publish(topic, payload):
        proc = subprocess.run(
            base_cmd + ["-t", topic, "-m", payload],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, timeout=5, check=False, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip() or "Exit-Code %d" % proc.returncode)

    while not stop_event.is_set():
        try:
            counts = STATE.client_counts_per_router()
            if MQTT_CLIENTS_PER_ROUTER:
                for rid, n in counts.items():
                    publish("%s/%s/clients" % (MQTT_BASE_TOPIC, rid), str(n))
            publish("%s/clients_total" % MQTT_BASE_TOPIC, str(sum(counts.values())))
            publish("%s/roam_events_total" % MQTT_BASE_TOPIC, str(STATE.log_len()))
            for topic, value in util_mqtt_values(STATE.util_snapshot()):
                publish("%s/%s" % (MQTT_BASE_TOPIC, topic), value)
            scan = STATE.scan_snapshot()
            links = STATE.links_snapshot()
            plan = STATE.plan_snapshot(links)
            apply_plan_recommendations(scan, plan)
            for topic, value in scan_mqtt_values(scan) + plan_mqtt_values(plan) + link_mqtt_values(links):
                publish("%s/%s" % (MQTT_BASE_TOPIC, topic), value)
        except Exception as e:
            # Fehler (falsches Passwort, Broker weg, Zertifikat ungueltig)
            # sichtbar machen, aber hoechstens einmal pro Minute ins Log.
            now = time.monotonic()
            if now - last_error_log >= _MQTT_ERROR_LOG_INTERVAL_SEC:
                last_error_log = now
                print("MQTT-Veroeffentlichung an %s fehlgeschlagen: %s" % (MQTT_BROKER, e),
                      file=sys.stderr, flush=True)
        stop_event.wait(MQTT_PUBLISH_INTERVAL_SEC)


# ---- Oeffentliche (netzwerkspezifische) Konfiguration fuer die HTML-Seite -

def public_config():
    return {
        "version": __version__,
        "network": CONFIG.get("network", {}),
        "routers": [
            {
                "id": r["id"], "ip": r["ip"], "name": r["name"], "room": r["room"],
                "map_x": r["map_x"], "map_y": r["map_y"], "mgmt_ips": r.get("mgmt_ips") or [],
                "role": r.get("role", "ap"),
            }
            for r in CONFIG["routers"]
        ],
        "map_nodes": [{k: n.get(k) for k in ("id", "name", "map_x", "map_y", "type")}
                      for n in (CONFIG.get("map_nodes") or []) if n.get("id")],
        # ohne IP/Community (#22)
        "switches": [{k: s.get(k) for k in ("id", "name", "model", "ports", "map_x", "method")}
                     for s in SWITCHES],
        "roaming": CONFIG["roaming"],
        "signal": CONFIG["signal"],
        "map": CONFIG["map"],
        "channel_util": CONFIG["channel_util"],
        # Fuer Transparenz gegenueber betroffenen Personen (Art. 13 DSGVO) -
        # die Oberflaeche kann das anzeigen, falls gewuenscht.
        "privacy": CONFIG["privacy"],
    }


# ---- HTTP-Server ----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "MeshRoamingPi/" + __version__

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self, path):
        """Optionale Anmeldung (#3, HTTP Basic Auth, Benutzername beliebig).
        /api/status (nur Erreichbarkeit der Router, fuer LuCI) bleibt offen."""
        if not HTTP_PASSWORD or path == "/api/status":
            return True
        auth = self.headers.get("Authorization") or ""
        if auth[:6].lower() == "basic ":
            try:
                _, _, pw = base64.b64decode(auth[6:].strip()).decode("utf-8").partition(":")
            except Exception:
                pw = None
            if pw is not None and hmac.compare_digest(pw.encode("utf-8"), HTTP_PASSWORD.encode("utf-8")):
                return True
            time.sleep(1.0)  # Durchprobieren bremsen
        body = "Anmeldung erforderlich".encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Mesh Roaming Dashboard", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._authorized(path):
            return
        if path in ("/", "/index.html"):
            try:
                with open(HTML_PATH, "rb") as f:
                    body = f.read()
            except FileNotFoundError:
                self.send_error(404, "mesh-lageplan-live.html nicht gefunden (html_path in der Konfiguration pruefen)")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/config.json":
            self._send_json(public_config())
        elif path == "/data.json":
            self._send_json(STATE.snapshot())
        elif path == "/api/status":
            self._send_json(STATE.status())
        else:
            self.send_error(404)

    def _post_allowed(self):
        # Schutz gegen CSRF: Ohne diese Pruefung koennte jede beliebige
        # Webseite, die jemand im Heimnetz aufruft, per Formular/fetch
        # Geraete umbenennen oder Daten loeschen. "application/json" erzwingt
        # im Browser einen CORS-Preflight (den dieser Server nie erlaubt), ein
        # mitgeschicktes Origin muss zum eigenen Host passen.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            host = self.headers.get("Host") or ""
            if urllib.parse.urlparse(origin).netloc.lower() != host.lower():
                return False
        elif origin == "null":
            return False
        return True

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._authorized(path):
            return
        if path in ("/api/rename", "/api/erase", "/api/optout") and not self._post_allowed():
            self._send_json({"ok": False, "error": "Anfrage abgelehnt (Content-Type/Origin)"}, status=403)
            return
        if path == "/api/rename":
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
                mac = str(payload.get("mac", "")).lower().strip()
                name = str(payload.get("name", "")).strip()
                if not MAC_RE.match(mac):
                    raise ValueError("ungueltige MAC-Adresse")
                STATE.rename(mac, name)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
        elif path == "/api/erase":
            # Recht auf Loeschung (Art. 17 DSGVO) auf Zuruf fuer eine
            # einzelne MAC-Adresse - loescht Name/IP/Nickname/Roaming-Log-
            # Eintraege fuer dieses Geraet sofort, unabhaengig von der
            # automatischen Frist in privacy.retention_days.
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
                mac = str(payload.get("mac", "")).lower().strip()
                if not MAC_RE.match(mac):
                    raise ValueError("ungueltige MAC-Adresse")
                removed = STATE.erase_device(mac)
                self._send_json({"ok": True, "removed_log_entries": removed})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
        elif path == "/api/optout":
            # Sperrliste (#3): {"mac": ..., "ignore": true} = nie mehr erfassen
            # (loescht zugleich alle Daten), false = wieder erfassen
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
                mac = str(payload.get("mac", "")).lower().strip()
                if not MAC_RE.match(mac):
                    raise ValueError("ungueltige MAC-Adresse")
                STATE.set_optout(mac, bool(payload.get("ignore", True)))
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass  # ruhig halten - bei Bedarf hier wieder auf journald loggen


# Fehler, die einen weggegangenen Client bedeuten (WLAN-Roaming/-Abriss waehrend
# des Schreibens der Antwort, Tab/App geschlossen, Handy im Standby) - kein
# Fehler des Dienstes selbst, deshalb ohne Traceback im Log. Alles andere geht
# weiterhin ganz normal (mit Traceback) ins journal, damit echte Bugs sichtbar
# bleiben.
_QUIET_CLIENT_ERRNOS = {
    errno.EPIPE,         # Broken pipe
    errno.ECONNRESET,    # Connection reset by peer
    errno.ETIMEDOUT,     # Connection timed out
    errno.EHOSTUNREACH,  # No route to host
    errno.ENETUNREACH,   # Network is unreachable
    errno.ECONNABORTED,  # Software caused connection abort
}


class MeshRoamingServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, OSError) and exc.errno in _QUIET_CLIENT_ERRNOS:
            return
        super().handle_error(request, client_address)


def main():
    global CONFIG, STATE, ROUTERS, AP_IFNAMES, UTIL_WINDOW_SEC, REMOTE_CMDS
    global SCAN_INTERVAL_SEC, SCAN_TRIGGER, SCAN_PER_CYCLE, SCAN_OWN_SSIDS, SCAN_MAX_AGE_SEC
    global LINKS_INTERVAL_SEC, MAP_NODES, PLAN_AVOID_DFS, PLAN_AVOID_UNII3
    global SWITCHES, SWITCH_INTERVAL_SEC
    global SSH_USER, SSH_KEY, SSH_CONNECT_TIMEOUT, SSH_COMMAND_TIMEOUT
    global USE_CONTROL_MASTER, CONTROL_PERSIST, POLL_INTERVAL_SEC
    global HTTP_BIND, HTTP_PORT, DB_PATH, RUNTIME_DIR, HTML_PATH, LOG_MAX
    global MQTT_BROKER, MQTT_PORT, MQTT_BASE_TOPIC, MQTT_PUBLISH_INTERVAL_SEC
    global MQTT_USERNAME, MQTT_PASSWORD, MQTT_CLIENTS_PER_ROUTER
    global HTTP_PASSWORD, STATS_RETENTION_MS, IGNORE_MACS
    global MQTT_TLS, MQTT_TLS_CAFILE, MQTT_TLS_CAPATH, MQTT_TLS_INSECURE
    global RETENTION_MS, STATS_ENABLED

    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
        print("mesh_roaming_pi.py (mesh-roaming-dashboard) %s" % __version__)
        return
    if len(sys.argv) > 2 and sys.argv[1] == "--probe-switch":
        # LuCI "Switch pruefen" (#22): --probe-switch <ip> [community] [1|2c]
        args = sys.argv[2:] + [None, None]
        print(json.dumps(probe_switch(args[0], args[1] or "public", args[2] or "2c"), ensure_ascii=False))
        return

    # Alle vom Dienst angelegten Dateien (SQLite-DB, known_hosts,
    # MQTT-Optionsdatei) nur fuer den Dienst selbst lesbar.
    os.umask(0o077)
    CONFIG = load_config(CONFIG_PATH)

    ROUTERS = {r["id"]: r for r in CONFIG["routers"]}
    AP_IFNAMES = CONFIG["ap_ifnames"]
    UTIL_WINDOW_SEC = float(CONFIG["channel_util"]["interval_sec"])
    REMOTE_CMDS = {role: build_remote_cmd(role) for role in ROLES}
    scan_cfg = CONFIG["scan"]
    SCAN_INTERVAL_SEC = float(scan_cfg.get("interval_sec") or 0)
    trigger = scan_cfg.get("trigger") or "all"
    if trigger not in ("off", "clients", "all"):
        raise SystemExit("Konfiguration %s: scan.trigger %r unbekannt (erlaubt: off, clients, all)"
                         % (CONFIG_PATH, trigger))
    SCAN_TRIGGER = trigger
    SCAN_PER_CYCLE = max(1, int(scan_cfg.get("channels_per_cycle") or 4))
    SCAN_OWN_SSIDS = set(scan_cfg.get("own_ssids") or [])
    SCAN_MAX_AGE_SEC = float(scan_cfg.get("max_age_sec") or 900)
    if SCAN_INTERVAL_SEC > 0:
        # Netze muessen mindestens eine volle Runde ueberdauern (5 GHz: bis 25
        # Kanaele), sonst fallen sie vor dem naechsten Scan ihres Kanals heraus
        rounds = -(-25 // SCAN_PER_CYCLE)
        SCAN_MAX_AGE_SEC = max(SCAN_MAX_AGE_SEC, rounds * SCAN_INTERVAL_SEC * 1.5)
    LINKS_INTERVAL_SEC = float((CONFIG.get("links") or {}).get("interval_sec") or 0)
    MAP_NODES = [n for n in (CONFIG.get("map_nodes") or []) if n.get("id")]
    SWITCHES = CONFIG.get("switches") or []
    SWITCH_INTERVAL_SEC = max(10.0, float((CONFIG.get("links") or {}).get("switch_interval_sec") or 60))
    PLAN_AVOID_DFS = bool((CONFIG.get("plan") or {}).get("avoid_dfs"))
    PLAN_AVOID_UNII3 = bool((CONFIG.get("plan") or {}).get("avoid_unii3", True))

    SSH_USER = CONFIG["ssh"]["user"]
    SSH_KEY = CONFIG["ssh"]["key_path"]
    SSH_CONNECT_TIMEOUT = CONFIG["ssh"]["connect_timeout_sec"]
    SSH_COMMAND_TIMEOUT = CONFIG["ssh"]["command_timeout_sec"]
    USE_CONTROL_MASTER = bool(CONFIG["ssh"]["control_master"])
    CONTROL_PERSIST = CONFIG["ssh"]["control_persist"]

    POLL_INTERVAL_SEC = float(CONFIG["polling"]["interval_sec"])
    HTTP_BIND = CONFIG["http"]["bind"]
    HTTP_PORT = int(CONFIG["http"]["port"])
    DB_PATH = CONFIG["storage"]["db_path"]
    RUNTIME_DIR = CONFIG["storage"]["runtime_dir"]
    HTML_PATH = CONFIG["html_path"]
    LOG_MAX = int(CONFIG["roaming"]["log_max_entries"])

    # Speicherbegrenzung (DSGVO, Art. 5 Abs. 1 lit. e) - s. DEFAULT_CONFIG
    # ["privacy"] und MeshState._prune_expired() fuer Details.
    RETENTION_MS = int(CONFIG["privacy"]["retention_days"]) * 86400_000
    STATS_ENABLED = bool(CONFIG["privacy"]["anonymous_stats_enabled"])
    STATS_RETENTION_MS = int(CONFIG["privacy"].get("stats_retention_days") or 0) * 86400_000
    IGNORE_MACS = {str(m).strip().lower() for m in (CONFIG["privacy"].get("ignore_macs") or [])
                   if MAC_RE.match(str(m).strip())}
    HTTP_PASSWORD = CONFIG["http"].get("password") or None

    mqtt = CONFIG["mqtt"]
    MQTT_BROKER = mqtt.get("broker") or None
    MQTT_PORT = int(mqtt["port"]) if mqtt.get("port") else None
    MQTT_BASE_TOPIC = mqtt["base_topic"]
    MQTT_PUBLISH_INTERVAL_SEC = float(mqtt["publish_interval_sec"])
    MQTT_USERNAME = mqtt.get("username") or None
    MQTT_PASSWORD = mqtt.get("password") or None
    MQTT_TLS = bool(mqtt.get("tls"))
    MQTT_TLS_CAFILE = mqtt.get("tls_cafile") or None
    MQTT_TLS_CAPATH = mqtt.get("tls_capath") or "/etc/ssl/certs"
    MQTT_TLS_INSECURE = bool(mqtt.get("tls_insecure"))
    MQTT_CLIENTS_PER_ROUTER = bool(mqtt.get("clients_per_router", True))
    check_ssh_key_permissions()

    store = Store(DB_PATH)
    STATE = MeshState(store)

    os.makedirs(RUNTIME_DIR, exist_ok=True)
    mqtt_prepare_options()
    if MQTT_BROKER and not shutil.which("mosquitto_pub"):
        print(
            "WARNUNG: MQTT-Broker %s konfiguriert, aber mosquitto_pub nicht gefunden - "
            "MQTT bleibt aus (OpenWrt: apk add mosquitto-client-ssl, "
            "Debian/Raspbian: apt install mosquitto-clients)." % MQTT_BROKER,
            file=sys.stderr, flush=True,
        )
        MQTT_BROKER = None

    stop_event = threading.Event()
    threads = []
    for rid, r in ROUTERS.items():
        t = threading.Thread(
            target=router_worker, args=(rid, r["ip"], stop_event, bool(r.get("local")), r.get("role", "ap")),
            daemon=True, name="poll-%s" % rid,
        )
        t.start()
        threads.append(t)

    if any(s["method"] != "none" for s in SWITCHES):
        t = threading.Thread(target=switch_worker, args=(stop_event,), daemon=True, name="switches")
        t.start()
        threads.append(t)

    if MQTT_BROKER:
        t = threading.Thread(target=mqtt_publisher, args=(stop_event,), daemon=True, name="mqtt-publish")
        t.start()
        threads.append(t)

    httpd = MeshRoamingServer((HTTP_BIND, HTTP_PORT), Handler)

    def handle_signal(signum, frame):
        stop_event.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    hostname = socket.gethostname()
    label = CONFIG.get("network", {}).get("label", "Mesh-Netzwerk")
    print(
        "Mesh-Roaming-Pi-Server %s (%s) laeuft: http://%s:%d/ (bind %s:%d), Konfiguration: %s"
        % (__version__, label, hostname, HTTP_PORT, HTTP_BIND, HTTP_PORT, CONFIG_PATH),
        flush=True,
    )
    httpd.serve_forever()

    stop_event.set()
    for t in threads:
        t.join(timeout=2)


if __name__ == "__main__":
    main()
