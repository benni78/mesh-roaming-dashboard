# Mesh Roaming Dashboard

[Deutsch](README.md) · **English**

## What is it?

A self-hosted live dashboard for OpenWrt-based WiFi mesh networks (usteer):
a floor-plan map showing which router each client is connected to, roaming
history, signal strength, channel utilization per radio and the use of
neighbouring channels — in your browser, in real time. No cloud, no app,
just one Python service that polls your own routers over SSH.

The repository contains these tools:

| Tool | Purpose | Location |
|---|---|---|
| **Mesh Roaming Dashboard** (service + live page) | Python 3 service (standard library only) with a web page: floor-plan map with clients and roaming arrows, event log, channel utilization per router, neighbouring channels from the WiFi scan (spectrum with network names, number of networks, measured utilization), optional MQTT | [`src/`](src) |
| **OpenWrt packages** `mesh-roaming` and `luci-app-mesh-roaming` | the service directly on a mesh router, with LuCI configuration pages; ready-built for `opkg` (up to 24.10) and `apk` (25.12+) | [`openwrt/`](openwrt), [`packages/`](packages), [guide](docs/deployment-openwrt.md) |
| **Raspberry Pi variant** | the same service as a systemd unit, e.g. alongside openHAB | [`systemd/`](systemd), [guide](docs/deployment-raspbian-openhab.md) |
| **WLAN Analyzer** (Windows) | standalone Windows program: reads all networks in range with the PC's WiFi adapter and shows spectrum, networks per channel, measured utilization and history – no router access needed | [`tools/WlanAnalyzer/`](tools/WlanAnalyzer/) |
| **Build tools** | `build-ipk.sh` builds the `.ipk` packages without the OpenWrt SDK, `build-apk.sh` converts them to `.apk` with the vendored `openwrt-ipk2apk` (MIT licence) | [`openwrt/`](openwrt), [`openwrt/tools/`](openwrt/tools) |

Everything network-specific (routers, IPs, SSIDs, map layout, thresholds)
lives in one `config.json` or in UCI/LuCI — the service and the web page
stay the same for any mesh. See
[`examples/config.example.json`](examples/config.example.json) for the
format. The documentation in `docs/` and the code comments are in German.

![Example view of the dashboard with four routers, clients, roaming log and channel utilization](docs/images/dashboard-beispiel.png)

*Example view with made-up test data (routers, clients and values from
`examples/config.example.json`) — no real network data.*

## Features

- Live map with routers, clients and roaming arrows on a freely
  positionable floor plan (SVG, 900×600).
- Signal strength radar per client (rings at configurable dBm thresholds).
- Central event log (connect/roam/disconnect) in SQLite — consistent for
  all viewers, survives a service restart.
- Detail panel per client: history, current connection, which other
  routers can also receive the device.
- Channel utilization per router and radio, from
  `iw dev <ifname> survey dump` (see [Channel utilization](#channel-utilization)).
- **Neighbouring channels (WiFi scan, since 2.0):** the routers scan the
  WiFi environment periodically; two charts (2.4 and 5 GHz) show how busy
  each channel is, split into own and foreign networks, with a channel
  recommendation (see [Neighbouring channels](#neighbouring-channels-wifi-scan)).
- **Channel plan (since 3.0):** a joint channel recommendation for all
  routers, mesh groups together (see [Channel plan](#channel-plan)).
- **Connections between the routers (since 3.0):** LAN, batman-adv and
  802.11s as lines on the map (see
  [Connections](#connections-between-the-routers)).
- **Measuring points:** a router that is only a WiFi client in the network
  can be added as a "measuring point" (`sensor`) and then only measures the
  channel utilization of its radios.
- Client dots: filled dot = 5 GHz, ring = 2.4 GHz.
- Clients can be renamed in the UI (nickname), stored permanently.
- Optional: metrics via MQTT (e.g. for InfluxDB/Grafana), optionally with
  username/password and TLS (see [MQTT topics](#mqtt-topics)).

### Channel utilization

For each radio (phy) the service picks any interface of that radio (AP,
client, mesh or monitor) and reads `iw dev <ifname> survey dump`. It shows
the difference over the last `channel_util.interval_sec` seconds, not the
value since the interface came up. How the busy time is split depends on
the WiFi driver:

| Driver reports … | Examples | Split |
|---|---|---|
| `channel BSS receive time` | mt76 (MediaTek) | **own network** (own BSS received + sent; on a client interface the connected network including all its devices) · **foreign networks** · free |
| no BSS receive time | ath9k (e.g. AR9340, AR9580) | **transmit** · **receive** (all WiFi networks on the channel – own and foreign together, cannot be separated) · **interference** (busy, but no decodable WiFi frame: other radio technology, too weak or collided frames) · free |

Each band also shows the channel, total busy time and noise; for a client
interface also the network it is connected to. Below each band the WiFi
driver is shown together with whether it can separate own and foreign
traffic.

**Rating noise and signal:** the noise value comes with a rating (up to
−90 dBm **good**, −89 to −80 dBm **fair**, above that **poor**; the more
negative, the better). For a client interface (measuring point) the signal
of the connected AP and the signal-to-noise ratio (SNR = signal − noise)
are added: 40 dB and more very good, 25–39 dB good, 15–24 dB sufficient,
below that poor. The thresholds are common rules of thumb; the tooltip
explains them. (The labels on the page are in German.)

**Own traffic via the connected devices:** the service also sums up the
transmit and receive time of all connected devices (clients of an AP, the
link to the AP for a measuring point) from `iw dev <if> station dump`
(`rx duration`/`tx duration`). It is shown below each band for comparison
("Eigener Verkehr 20 % · Kanal belegt 35 %"). For chips without BSS receive
time (ath9k) it also splits the receive share into "received from own
devices (measured)" and "other WiFi networks". Beacons and management
frames are not included. If the driver does not provide these counters,
the line is omitted.

**Setting up a measuring point:** add the router like any other (SSH key,
IP, map position) and set the role to "Messpunkt" (LuCI: Routers → Edit →
Rolle; JSON: `"role": "sensor"`). It measures the channel the client
interface is currently on, i.e. the channel of the access point it is
connected to. The service does not query client lists, DHCP leases or ARP
tables from measuring points.

### Neighbouring channels (WiFi scan)

Every `scan.interval_sec` seconds (default 60, 0 = off) each router scans
with one interface per radio. **Since 3.0 rotating:** per run the next
`scan.channels_per_cycle` channels (default 4) of the radio's channel list,
blocking (`iw dev <if> scan [ap-force] freq …`) and evaluated right away. On
an access point the radio leaves its channel for only about 0.5 s per
minute instead of several seconds at once; the full picture is available
after about 4 min (2.4 GHz) or 7 min (5 GHz), with the progress shown above
each band. (Up to 2.3 the results were read one minute later – by then the
kernel had already forgotten networks on other channels after 30 s.) A
router does not see its own AP and mesh interfaces in a scan; they are
shown dashed as "★ … (dieser Router)". Since 2.3 **each router has its own tab** showing what it receives
at its location – results of different routers are no longer merged.
Routers without scan data are hidden; a note lists them. Networks not seen
for `scan.max_age_sec` are dropped. Per tab and band (2.4 and 5 GHz,
without history):

- **Spectrum:** every network as an area over its occupied bandwidth
  (20/40/80/160 MHz), height = signal strength, with the **network name**
  above it. Own networks (★) bold in cool colours, foreign ones faint in
  warm colours; the colour is tied to the SSID. Names without overlap (own
  first, then the strongest foreign ones); whatever finds no room is in the
  tooltip.
- **Number of networks per channel:** how many networks occupy the 20 MHz
  channel fully or partly, blue = own, red = foreign, scaled to this
  router's largest number. Says nothing about utilization. Bold channel
  number = channel with own networks; DFS range shaded on 5 GHz.
- **Utilization of the own channel:** only the router's **own measurement**
  on the channel it uses (the same value as under channel utilization; for
  40/80 MHz on the primary channel). Values reported by other access points
  (BSS Load) are not shown.
- **Recommendation:** the channel from the [channel plan](#channel-plan)
  for this router – so it takes mesh groups and the other own routers into
  account (up to 3.0 a separate, simpler estimate for this location only).
- **Own networks** are the SSIDs/BSSIDs of the configured access points and
  the network a measuring point (client interface) is connected to, plus
  `scan.own_ssids`. If no own network is detected in a band, the page says
  so.

The browser remembers the selected tab.

**Active scanning** depends on
`scan.trigger` (LuCI: Grundeinstellungen → WLAN-Scan):

| Value | Behaviour |
|---|---|
| `all` (default since 3.1) | access points as well (`ap-force`), rotating a few channels per cycle – the radio briefly leaves its channel (about 0.1 s per channel) |
| `clients` | client interfaces only (measuring points) – pure access points then only show their own channel |
| `off` | no active scanning, only evaluate existing results |

With `clients` a pure access point does not scan other channels; its tab
then says so. When upgrading to 3.1 the previous default `clients` is
switched to `all` once. SSIDs of foreign networks
are identifiers broadcast publicly by access points, not device data; they
are not stored, only kept in memory. The page shows SSID, signal and
channel (clearly visible in the spectrum), but no BSSIDs.

### Channel plan

From the scans of all routers and the mesh links the service computes a
**joint channel recommendation** (panel "Kanalplan"), as a table
"router/group · band · current · recommended · reason":

- **Units:** per band every router with its own AP or mesh interface.
  Routers with the **same `mesh_id`** in the same band or an existing
  802.11s/batman-adv radio link form a **mesh group** with a common channel
  – even if the mesh link is currently down (the plan points this out).
  Measuring points only supply data.
- **Candidates:** 2.4 GHz channel 1/6/11; 5 GHz depending on the channel
  width 80 MHz blocks (36/52/100/116/132/149), 40 MHz pairs or single
  channels – only what all routers of the unit support.
- **Rating:** foreign networks at each router's location (number × signal
  strength) + own routers hearing each other on an overlapping channel. All
  combinations are evaluated (improved step by step for many routers).
- **DFS** (channels 52–144) is **not** penalized by default since 3.2. With
  `plan.avoid_dfs` (LuCI: WLAN-Scan → "DFS-Kanäle im Kanalplan meiden") DFS
  channels get a penalty, a high one for mesh groups (radar forces a channel
  change, the mesh drops briefly) – useful if `logread | grep -i radar`
  shows events.
- **Channels 149–165** are **not recommended** since 3.3
  (`plan.avoid_unii3`, LuCI: WLAN-Scan → "Kanäle 149–165 nicht empfehlen",
  default on): only 25 mW in the EU, and many devices with an older country
  list do not see networks there. If a router already uses them, the
  channel stays in the rating with a penalty – an equivalent other channel
  wins.
- Channels marked **"no IR"** in `iw phy … info` (the router must not
  initiate transmissions there) are still scanned but never recommended.
- **Transmit power** is deliberately **not** rated: more power at the router
  only improves the direction towards the device, smartphones and notebooks
  keep sending weaker (about 14–18 dBm). Devices then rather stick to a
  router with a poor return path. If less power is possible on the
  recommended channel than is currently sent (`iw phy … info`), the reason
  mentions it as a note, since links between the routers may get weaker.
- **Stable (since 3.1):** a change is only recommended if the rating
  improves by at least 0.8 points (about one foreign network at −60 dBm) –
  compared with the **last recommended** assignment, so a new scan does not
  flip the recommendation back and forth. After applying it, it stays as
  long as the surroundings do not change noticeably.
- As long as the rotating scan of a router of the unit is incomplete, the
  row is marked "vorläufig" (preliminary) and **no change** is recommended.
  If there is no scan data from a router, it is unknown whether it hears
  other own routers; the plan then spreads own routers over different
  channels as a precaution.

It is **only a recommendation**, nothing is changed automatically. Routers
of a mesh group must be switched at the same time.

### Connections between the routers

Every `links.interval_sec` seconds (default 30, 0 = off) the service
queries each router (role "access point" only):

- **batman-adv:** neighbours (`batctl n`) with throughput (BATMAN_V) and the
  best routes (`batctl o`) – **solid** = path currently used, **dashed** =
  possible path. Green = over WiFi (802.11s), orange = over cable (e.g.
  `eth1.10`).
- **802.11s** without batman-adv: mesh peers from
  `iw dev <mesh-if> station dump` (signal, rate), blue.
- **LAN:** the bridge forwarding table (`/sys/class/net/<br>/brforward`)
  shows which other routers are reachable behind which cable port; grey.

**Line routing (since 3.6):** all connections leave the router at a **45°
angle** and then continue horizontally, vertically or diagonally. LAN goes
diagonally down, radio diagonally up (or down if the peer is clearly lower
and the diagonal is free). Client lines avoid these directions so nothing
overlaps. LAN lies **behind** all other lines and clients. Every connection
shows its **link speed**: for radio the lower of the two transmit rates
(tooltip: both directions, for batman also the throughput), for LAN the
speed of the switch port or the router port.

### Switches

Switches (LuCI: page **Switches**; `config.json`: `switches`) appear with
their ports in a strip **below the floor plan**. Every router with a cable
runs on its own track to its port, links between switches run from port to
port – nothing overlaps. Port colour: green = 1 Gbit/s or more, yellow =
100 Mbit/s, orange = 10 Mbit/s, grey = no link, dark = unknown. Port
tooltip: peer, speed, traffic, errors.

- **Per switch:** name, model, number of ports (1–64), position (empty =
  automatically below the connected routers), label per port for other
  devices (`1 Internet`, `4 NAS`) and links to other switches
  (`8 switch-buero:1`).
- **Per router** (LuCI: Router → Edit): "Kabel zum Switch" and "Port am
  Switch". Without an entry the port is detected via SNMP (see below);
  routers with a cable but unknown port hang on a line "LAN – Port
  unbekannt".
- **Reading**, if the switch offers it (every `links.switch_interval_sec`
  seconds, default 60):
  - **UDP (NSDP)** – Netgear "Plus" switches such as GS305E/GS308E (up to
    v3): link, speed and counters per port, no password. The switch must be
    in the same network as the service (broadcast). On the **GS308Ev4**
    Netgear removed NSDP from firmware 1.0.1.3 on; it has no SNMP – choose
    "nicht auslesen" there.
  - **SNMP v1/v2c** – any switch with SNMP: IF-MIB (link, speed, counters),
    **MAC table** (BRIDGE/Q-BRIDGE MIB: which router is on which port –
    automatically, without an entry) and **LLDP** (which switch is on which
    port of another). SNMPv3 is not supported.
  - **nicht auslesen** (don't read) – assignment only from the entries,
    speed from the router.
- **Entry before detection:** if the switch reports something other than
  entered (router on another port, speed router ↔ switch port differs), a
  **hint** appears below the map; nothing is overwritten.
- **Check switch:** in the edit dialog the button "Jetzt prüfen" queries the
  switch once via NSDP and SNMP and shows what it delivers.
- **Privacy:** from the MAC table the service keeps only the assignment of
  its own routers and the number of devices per port. SNMP community and IP
  addresses of the switches are not passed to the dashboard page.
- Existing map points of type "Switch" are converted to switches with 8
  ports ("nicht auslesen") on the update to 3.6.

Line width = throughput or link speed. The lines can be hidden below the
map. No extra packages are needed on the routers (`batctl` only where
batman-adv runs). From the bridge table the service keeps only MAC
addresses of other routers; client MACs are discarded immediately.

### MQTT topics

With `mqtt.broker` set, the service publishes every
`mqtt.publish_interval_sec` seconds (prefix `mqtt.base_topic`, default
`mesh-roaming`):

| Topic | Value |
|---|---|
| `<base>/<router>/clients` | number of connected clients (not for measuring points; omitted with `mqtt.clients_per_router = false`) |
| `<base>/clients_total` | sum of clients of all routers |
| `<base>/roam_events_total` | entries in the event log |
| `<base>/<router>/util/<band>/busy` | channel busy in total, % |
| `<base>/<router>/util/<band>/own`, `…/foreign` | own / foreign use, % (drivers with BSS receive time) |
| `<base>/<router>/util/<band>/rx`, `…/tx`, `…/other` | receive / transmit / interference, % (drivers without BSS receive time) |
| `<base>/<router>/util/<band>/free` | free, % |
| `<base>/<router>/util/<band>/noise` | noise, dBm |
| `<base>/<router>/util/<band>/signal`, `…/snr` | client interface: signal of the AP (dBm), signal-to-noise ratio (dB) |
| `<base>/<router>/util/<band>/channel` | current channel |
| `<base>/<router>/util/<band>/mode` | `own_foreign` (chip separates own/foreign) or `rx_tx` (chip cannot) |
| `<base>/<router>/util/<band>/driver` | WiFi driver, e.g. `ath9k`, `mt7915e` |
| `<base>/<router>/util/<band>/own_sta` | own traffic measured via the connected devices, % |
| `<base>/<router>/util/<band>/rx_own`, `…/rx_other` | received from own devices / other networks, % (drivers without BSS receive time) |
| `<base>/<router>/scan/<band>/recommendation` | channel recommendation for this router from the channel plan, e.g. `Kanal 6 beibehalten` |
| `<base>/<router>/scan/<band>/networks` | WiFi scan of this router: number of networks per channel as JSON `{"channel": [own, foreign]}`, e.g. `{"1":[1,3],…}` |
| `<base>/<router>/plan/<band>/channel` | channel plan: recommended channel or block, e.g. `6` or `36-48` |
| `<base>/<router>/plan/<band>/change` | channel plan: `1` = change recommended, `0` = keep |
| `<base>/<router>/link/<peer>/<type>` | connection: throughput or link speed in Mbit/s (`lan`, `bat-wifi`, `bat-lan`, `mesh`); the peer can also be a switch (`lan`) |
| `<base>/switch/<switch>/<port>/mbit` | link speed of the switch port in Mbit/s, `0` = no link (only switches that are read) |

`<band>` is `2g`, `5g` or `6g`. If a router has two radios in the same
band, the radio name (`phy0`, `phy1`, …) is used instead. Values the driver
does not report are not published.
- Automatic storage limitation (GDPR): device-related data expires after
  `privacy.retention_days` (default 7 days), a MAC-free long-term statistic
  is kept for trend analysis, immediate erasure of individual devices via
  `POST /api/erase`.

## Architecture

- `src/mesh_roaming_pi.py` — the service: polls all routers via SSH (one
  background thread per router), combines the results and serves the live
  page plus `/config.json`/`/data.json` over HTTP.
- `src/mesh-lageplan-live.html` — the live page itself. Contains **no**
  network-specific data, loads everything from the server.
- `examples/config.example.json` / `examples/config.template.json` —
  example and placeholder configuration as a starting point for your own
  `config.json`.
- `systemd/mesh-roaming.service` — systemd unit for continuous operation
  on Raspbian/Debian.
- `openwrt/mesh-roaming/` — OpenWrt package source (procd init script, UCI
  configuration schema, UCI→JSON bridge `mesh-roaming-uci2json`) for
  running directly on a mesh router instead of a separate Pi.
- `openwrt/luci-app-mesh-roaming/` — optional LuCI configuration pages for
  the OpenWrt package (basic settings, routers, SSID colours).
- `openwrt/build-ipk.sh` — builds installable `.ipk` files from both
  package sources (without the OpenWrt SDK).
- `packages/` — ready-built packages of the current version.

Requirement on the routers: OpenWrt with `usteer` and `hostapd` (the
default in most current mesh setups).

## Privacy notice (GDPR)

The dashboard shows which device is connected to which access point at what
time and keeps this history for a limited period. Since smartphones and
other WiFi devices are almost always with one particular person, this is
personal data. Please read this chapter before using the dashboard –
especially if devices of other people use the network (family, flatmates,
tenants, guests, possibly employees).

### What data is processed

For every device that connects to a monitored access point:

- which router/access point (and thus which room, if the map is set up
  that way) it is currently connected to,
- which other access points can also receive it, with signal strength (an
  approximation of distance),
- every change of access point with its time (connect/roam/disconnect),
  stored in an SQLite database,
- optionally a name (nickname) assigned by the operator, which explicitly
  links device and person,
- host name and IP address from the routers' DHCP leases and ARP table,
  also for wired devices. Host names often already contain a person's name
  ("Annas-iPhone"). The web page only receives the host names of devices
  shown on the map, and no IP addresses at all.

**Measuring points** (routers with the role "Messpunkt") are not affected:
the service does not query client lists, DHCP leases or ARP tables from
them, only channel utilization.

Further data that is **not stored**, only kept in the service's memory:

- **Transmit/receive time per connected station** (`iw station dump`): the
  MAC addresses are only used to compute differences for channel
  utilization; only sums are shown or passed on.
- **WiFi scan of neighbouring channels:** SSID, signal and channel of the
  networks around, including foreign ones. SSIDs are identifiers broadcast
  publicly by access points, not device data; they expire after
  `scan.max_age_sec`. The page shows them visibly in the spectrum, but no
  BSSIDs. A network name can still point to a person (e.g. "Familie
  Müller").
- **Connections between the routers:** from the routers' bridge forwarding
  table (which also contains client MACs) the service immediately keeps
  only MAC addresses of other routers; batman-adv and 802.11s data concern
  routers only.

**Retention:** by default `privacy.retention_days` (7 days, configurable in
LuCI under "Datenschutz") permanently deletes all device-related data
(MAC, name, IP, nickname, log entries) of a device from the database once
it has not been seen for that long. `POST /api/erase {"mac": "..."}`
deletes a device's data immediately (Art. 17 GDPR). In addition the service
keeps an hourly statistic without MAC addresses (number of events and mean
signal strength per router and band), which is kept indefinitely
(`privacy.anonymous_stats_enabled`, can be switched off). In a small
household it can also be traced back to individuals: if only one person
lives there, "connect at 11 pm at the bedroom router" shows when they were
where, even without a MAC address.

### Why this is personal data

The combination "which device was at which access point when", stored over
time, forms a location profile of the person carrying the device – even
without a name: a MAC address that is stable over time already makes a
person re-identifiable under the GDPR. This is not a side effect but the
core function of the dashboard (showing where each device currently is and
how it roams).

**Every person whose device connects to the monitored WiFi** is recorded –
not only the person running the dashboard.

### Legal assessment (overview, not legal advice)

- Location and movement data of an identifiable person are personal data
  (Art. 4(1) GDPR). Analysing whereabouts or movement patterns may also
  constitute profiling (Art. 4(4) GDPR).
- Every processing needs a legal basis (Art. 6 GDPR). In a shared network,
  in practice usually only the informed consent of everyone affected
  applies (Art. 6(1)(a)); a legitimate interest (point f) is hard to
  justify for a permanently stored movement profile of other people.
- The household exemption (Art. 2(2)(c) GDPR) only covers purely personal
  or household purposes. It no longer applies as soon as people outside
  that circle are recorded (e.g. tenants of a separate flat, guests) or the
  dashboard is used professionally.
- The principles of data minimisation and storage limitation (Art. 5), the
  information obligations (Art. 13/14) and the data subject rights, e.g.
  access and erasure (Art. 15/17), apply.
- In an employment context, national employee data protection law (in
  Germany § 26 BDSG) and possibly co-determination rights apply as well.
- Secretly tracking the location of other people may also be relevant
  under criminal law, beyond data protection law.

### Recommendations for operation

- Inform everyone whose devices use the WiFi beforehand and obtain their
  consent where necessary – no secret monitoring.
- Restrict access: set a **password** for the dashboard (`http.password`,
  LuCI: Allgemein → "Passwort für das Dashboard") and make port 8765
  reachable only from the trusted network (keep guest networks out via the
  firewall; set `http.bind` to a fixed LAN IP only with a static address).
- Keep retention as short as needed (`privacy.retention_days`,
  `privacy.stats_retention_days`); in small households switch off the
  anonymous statistics if no long-term trends are needed.
- Anyone who does not want to be recorded goes on the **block list** (live
  page: click the device → "Nicht mehr erfassen", or LuCI: Datenschutz →
  Sperrliste).
- With MQTT, limit retention in openHAB/InfluxDB as well (retention
  policy) – or send only the total with `mqtt.clients_per_router = false`
  instead of the client count per router (which shows when someone was in
  which room).
- Do without nicknames if an explicit link to persons should be avoided.
- Add routers that should only measure the radio environment as a
  **measuring point**; no client data is queried from them.
- Outside a purely private household, get legal advice beforehand (data
  protection officer, lawyer).

### Technical safeguards (as of 3.5)

- **Login (optional):** with `http.password` (UCI `http_password`) the
  live page, `/data.json`, `/config.json` and all POST endpoints require an
  HTTP login (any user name); failed attempts are slowed down.
  `/api/status` (only router reachability, for LuCI) stays open. Without
  HTTPS the password is only encoded – usually sufficient in your own LAN,
  otherwise put a reverse proxy with TLS in front.
- **Storage limitation:** automatic deletion after
  `privacy.retention_days`, the anonymous statistics after
  `privacy.stats_retention_days` (default 365, 0 = unlimited); immediate
  deletion via the live page (click the device → "Daten löschen") or
  `POST /api/erase`; SQLite with `secure_delete`, deleted data does not
  remain in the file.
- **Block list (opt-out):** devices on the block list are never recorded –
  their data is discarded right when it is fetched (clients, DHCP/ARP,
  usteer, station times). Maintained in the live page ("Nicht mehr
  erfassen", undo under "Übersicht → Nicht erfasst", `POST /api/optout`) or
  in LuCI/`config.json` (`privacy.ignore_macs`). Note: smartphones often
  use a random MAC address per WiFi network.
- **SSH:** the service warns at startup if the key is readable by others.
  On the routers restrict the key in `authorized_keys` (tested with
  Dropbear on OpenWrt 23.05):
  `no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA…`
  – so it cannot be used for tunnels or an interactive session.
  `command="…"` does not fit because the service sends varying commands.
  A router's host key is accepted on first contact
  (`StrictHostKeyChecking=accept-new`) and verified afterwards.
- **File permissions:** database, `config.json` (possibly with the MQTT
  password), `known_hosts` and the MQTT options file are readable by the
  service only (0600).
- **No third parties:** the web page loads no external fonts, scripts or
  CDNs.
- **Data minimisation in the output:** `/data.json` contains no IP
  addresses and host names only for devices on the map; WiFi scan without
  BSSIDs; station times only as sums. `/config.json`, `/api/status` and the
  LuCI pages contain no device data.
- **Protection against foreign web pages (CSRF):** `POST /api/rename` and
  `/api/erase` only accept `Content-Type: application/json` with a matching
  origin. Command line: `curl -H 'Content-Type: application/json' -d
  '{"mac":"aa:bb:cc:dd:ee:ff"}' http://<host>:8765/api/erase`.
- **MQTT:** only sums and radio values (clients per router, or only the
  total with `mqtt.clients_per_router = false`, length of the
  event log, channel utilization, neighbouring channels), no MAC addresses
  or device names. Credentials do not appear in the process list; TLS is
  possible and recommended for a broker outside the router/Pi.
- **No access logs:** the web server does not log requests.

### Known limitations

- **No login without a password:** if `http.password` is empty, anyone who
  can reach the port sees live which device is in which room.
- **No HTTPS:** the service itself only speaks HTTP; password and data
  cross the LAN unencrypted.
- **Router access:** the service logs in to the routers via SSH as `root`
  (the queries need `ubus`, `iw` and the DHCP leases). Whoever has the key
  has the routers – even with the restrictions above it can run any
  command.
- **Deleting without the block list:** "Daten löschen" or `POST /api/erase`
  alone records a device that is still connected again on the next poll –
  use "Nicht mehr erfassen" for that.

This chapter is not legal advice; the assessment depends on the individual
case (context of use, people affected, national law).

## Quick start (OpenWrt, directly on a mesh router)

Before using it, please read the chapter [Privacy notice (GDPR)](#privacy-notice-gdpr).

**Important — first check which package manager the router uses**
(`opkg --version` or `apk --version`): since OpenWrt 25.12, `apk`
(Alpine style) is the default on many targets instead of `opkg` — a
different package format, not just a different command. An `.ipk` cannot
be installed with `apk`.

### Ready-built packages (no build needed)

The [`packages/`](packages/) directory contains ready-built packages of
the current version (architecture `all`, run on any target):

| File | for |
|---|---|
| `mesh-roaming_3.6-r1_all.apk` | service, OpenWrt 25.12+ (`apk`) |
| `luci-app-mesh-roaming_3.6-r1_all.apk` | LuCI pages, OpenWrt 25.12+ (`apk`) |
| `mesh-roaming_3.6-r1_all.ipk` | service, OpenWrt up to 24.10 (`opkg`) |
| `luci-app-mesh-roaming_3.6-r1_all.ipk` | LuCI pages, OpenWrt up to 24.10 (`opkg`) |

```sh
# on the PC: copy the packages to the router (-O: Dropbear has no SFTP)
scp -O packages/*_3.6-r1_all.apk packages/SHA256SUMS root@<router-ip>:/tmp/

# on the router (apk, OpenWrt 25.12+)
cd /tmp
grep apk SHA256SUMS | sha256sum -c -   # optional: packages intact?
apk update
apk add --allow-untrusted ./mesh-roaming_3.6-r1_all.apk ./luci-app-mesh-roaming_3.6-r1_all.apk

# or on the router (opkg, up to OpenWrt 24.10)
opkg update
opkg install ./mesh-roaming_3.6-r1_all.ipk ./luci-app-mesh-roaming_3.6-r1_all.ipk
```

The package manager fetches the dependencies (`python3`, `python3-sqlite3`,
`openssh-client-utils`, `luci-base`, `rpcd`) from the OpenWrt package
feeds itself, so run `apk update` or `opkg update` first.
`--allow-untrusted` is required because the packages are not signed with
an OpenWrt key. The `.apk` files are built in APK v2 format and tested on
OpenWrt 25.12.6 (x86/64), the `.ipk` files on OpenWrt 23.05.6 (x86/64).
Then **log out of LuCI and log in again** (LuCI caches the menu per login
in the browser; without a new login the new entry, possibly even the whole
*Services* menu, is missing) and add your routers under
*Services → Mesh Roaming Dashboard*. The LuCI pages are in German. The
router itself is already entered as "Dieser Router" (this router; name and
IP from hostname and LAN), so the service runs right after installation.
If there is no router entry at all, it is added again on the next start.
To hide it from the map, set it to "Deaktiviert" (disabled).

When upgrading, `opkg` may report under "Collected errors"
`resolve_conffiles: Existing conffile /etc/config/mesh-roaming is different
…`. This is not an error: your configuration is kept, the template from the
new package is placed at `/etc/config/mesh-roaming-opkg` (with `apk`:
`mesh-roaming.apk-new`) and can be deleted.

### Building yourself

```sh
cd openwrt
./build-ipk.sh
# -> openwrt/dist/mesh-roaming_<version>_all.ipk
# -> openwrt/dist/luci-app-mesh-roaming_<version>_all.ipk   (optional, LuCI pages)

./build-apk.sh   # ONLY for apk routers: additionally converts the .ipk files to .apk
```

Then copy to the router with `scp` and install with `opkg install` (or
`apk add --allow-untrusted` for `.apk`). Full instructions (package
manager detection, `.apk` conversion incl. APK v2/v3, configuration via
LuCI or UCI, SSH keys, uninstalling), in German:
[`docs/deployment-openwrt.md`](docs/deployment-openwrt.md).

## Quick start (Raspbian/Debian, e.g. alongside openHAB)

Before using it, please read the chapter [Privacy notice (GDPR)](#privacy-notice-gdpr).

See [`docs/deployment-raspbian-openhab.md`](docs/deployment-raspbian-openhab.md)
(in German) for the full instructions (service user, configuration, SSH
keys, systemd).

Short version for trying it out locally:

```sh
cp examples/config.example.json /tmp/config.json
# edit /tmp/config.json: enter your own routers/IPs/SSIDs
MESH_ROAMING_CONFIG=/tmp/config.json python3 src/mesh_roaming_pi.py
```

Then open in the browser: **http://localhost:8765/** (or, when running on
the Pi: `http://<ip-or-hostname-of-the-pi>:8765/` — port 8765 can be
changed in `config.json` under `http.port`).

`openwrt/feed-makefiles/` contains templates for a possible later
submission to the official `openwrt/packages` feed. This has not been done
yet — among other things because the current licence (PolyForm
Noncommercial, see below) is probably not compatible with the licence
requirements of the official feed, which is also redistributed in
commercial firmware images.

## Extra tool: WLAN Analyzer (Windows)

[`tools/WlanAnalyzer/`](tools/WlanAnalyzer/) contains a standalone Windows
client (C#, Visual Studio 2022 / .NET 8) that uses the PC's own WiFi adapter
to read all networks in range and shows the spectrum, the number of
networks per channel (own vs. foreign), the utilization reported by access
points and signal/utilization history — without router access and without
InfluxDB. Details (in German):
[`tools/WlanAnalyzer/README.md`](tools/WlanAnalyzer/README.md).

## License

[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0) —
see [`LICENSE`](LICENSE). Private, scientific, charitable and other
non-commercial use, modification and redistribution are freely permitted.
**Commercial licences available on request.**

This makes the project *source-available*, but not open source as defined by
the OSI, because commercial use is excluded. Anyone passing on copies or
modified versions must include the licence and the line `Required Notice:
Copyright Benjamin Johann (mesh-roaming-dashboard)`. For this, the packages in
`packages/` contain `LICENSE` and `THIRD-PARTY-NOTICES.md` under
`/usr/share/licenses/<package>/`; for the Raspberry Pi variant both are copied
to `/opt/mesh-roaming/` (see the
[guide](docs/deployment-raspbian-openhab.md), in German).

**Third-party software:** The only third-party code included in the dashboard
is the MIT-licensed tool `openwrt-ipk2apk` (in `openwrt/tools/`). All other
programs used (Python, OpenWrt, LuCI …) are not shipped. Details and licence
texts: [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md).

The WLAN Analyzer in `tools/WlanAnalyzer/` is a separate program with its own
[`LICENSE`](tools/WlanAnalyzer/LICENSE) (also PolyForm Noncommercial) and its
own [third-party notices](tools/WlanAnalyzer/THIRD-PARTY-NOTICES.md).

## Versions

| Program | Version | Shown in |
|---|---|---|
| Service `mesh_roaming_pi.py`, live page, `mesh-roaming-uci2json`, `mesh-roaming-status`, LuCI pages, systemd unit, build scripts | 3.5 | `--version`, live page header, LuCI page title, `/config.json` |
| Raspberry Pi variant (`src/`, `systemd/`) | 3.5 | `python3 /opt/mesh-roaming/mesh_roaming_pi.py --version`, live page header |
| OpenWrt packages `mesh-roaming`, `luci-app-mesh-roaming` | 3.6-r1 | `apk info -v` or `opkg list-installed` |
| WLAN Analyzer | 1.2.0 | title bar, *Info*, `--version`, EXE file properties |

Changes per version: [`CHANGELOG.md`](CHANGELOG.md). All version strings of
the dashboard carry the marker `MESH_ROAMING_VERSION`; `openwrt/build-ipk.sh`
aborts if one of them does not match the version in `control/control`.
