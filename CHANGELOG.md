# Änderungen / Changelog

## Mesh Roaming Dashboard

### 3.6 (Pakete 3.6-r1)

Karte: Switches und Linienführung (Issue #22):

- **Switches mit Ports** in einem Streifen unter dem Lageplan (neue
  LuCI-Seite „Switches“, `config.json`: `switches`): beliebig viele, je
  Switch variable Portzahl, Beschriftung je Port, Verbindungen zwischen
  Switches. Router werden unter „Router“ einem Port zugeordnet.
- **Auslesen per UDP (NSDP)** für Netgear-„Plus“-Switches (GS308E u. a.)
  oder **SNMP v1/v2c**: Link, Geschwindigkeit, Zähler je Port; bei SNMP
  zusätzlich automatische Erkennung, welcher Router an welchem Port hängt
  (MAC-Tabelle), und Switch-Verbindungen per LLDP. Eintrag hat Vorrang,
  Abweichungen erscheinen als Hinweis. Knopf „Jetzt prüfen“ in LuCI.
  Nur Standardbibliothek, keine Zusatzpakete.
- **45°-Abgänge:** LAN verlässt den Router schräg nach unten, Funk schräg
  nach oben; Client-Linien meiden diese Richtungen. LAN liegt hinter allen
  anderen Linien, jede LAN-Leitung hat eine eigene Spur.
- **Linkgeschwindigkeit an jeder Verbindung** (LAN und Mesh); bei Funk die
  kleinere der beiden Senderaten.
- MQTT: `<base>/switch/<switch>/<port>/mbit`,
  `<base>/<router>/link/<switch>/lan`.
- Kartenpunkte vom Typ „Switch“ werden beim Update in Switches umgewandelt.

### 3.5 (Pakete 3.5-r1)

Datenschutz (Issue #3):

- **Passwort für das Dashboard** (`http.password`, LuCI: Allgemein):
  HTTP-Anmeldung für Live-Seite, `/data.json`, `/config.json` und die
  POST-Schnittstellen; `/api/status` für LuCI bleibt offen. Erklärung zur
  Bind-Adresse in LuCI (Standard bleibt `0.0.0.0`).
- **Frist für die anonyme Statistik** (`privacy.stats_retention_days`,
  Standard 365 Tage, 0 = unbegrenzt).
- **Sperrliste (Opt-out):** Geräte nie erfassen – in der Live-Seite
  („Nicht mehr erfassen“, Übersicht → „Nicht erfasst“) oder in LuCI
  (`privacy.ignore_macs`); neue Knöpfe „Daten löschen“ im Gerätedetail,
  `POST /api/optout`.
- **MQTT:** Schalter `mqtt.clients_per_router` (aus = nur
  `<base>/clients_total`), neues Topic `<base>/clients_total`; Hinweise zur
  Aufbewahrung in InfluxDB (LuCI, Raspberry-Pi-Anleitung).
- **SSH:** Warnung beim Start, wenn der Schlüssel für andere lesbar ist;
  Anleitung, den Schlüssel in `authorized_keys` einzuschränken
  (`no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty`, mit
  Dropbear getestet).

### 3.4 (Pakete 3.4-r1)

- **LAN-Verbindungen als Sammelschiene** (Issue #21): auf der Karte laufen
  alle Kabelverbindungen auf einer Linie in einem eigenen Streifen unter dem
  Lageplan zusammen, je Router eine senkrechte Stichleitung (nahe Router
  leicht versetzt). Kabel- und Funklinien kreuzen sich nicht mehr; ein
  Switch-Kartenpunkt sitzt auf der Linie, der gedachte Punkt „LAN/Switch“
  entfällt.

### 3.3 (Pakete 3.3-r1)

- **Kanalplan** (Issue #18): Kanäle 149–165 werden standardmäßig nicht
  empfohlen (`plan.avoid_unii3`, LuCI: WLAN-Scan → „Kanäle 149–165 nicht
  empfehlen“) – in der EU nur 25 mW, ältere Geräte sehen sie nicht. Kanäle
  mit „no IR“ (Router darf dort nicht senden) werden nie empfohlen, aber
  weiter gescannt.

### 3.2 (Pakete 3.2-r1)

- **DFS im Kanalplan standardmäßig ohne Abschlag;** neue Einstellung
  `plan.avoid_dfs` (LuCI: WLAN-Scan → „DFS-Kanäle im Kanalplan meiden“).
- **Sendeleistung** (Issue #19): wird wegen der Asymmetrie zu den Geräten
  bewusst nicht bewertet. Ist auf dem empfohlenen Kanal weniger Leistung
  möglich als derzeit gesendet wird, nennt der Kanalplan das als Hinweis
  (Höchstleistung je Kanal aus `iw phy … info`, eingestellte aus `iw dev`).

### 3.1 (Pakete 3.1-r1)

- **Vollständiges Spektrum auch auf reinen Access Points** (Issue #20):
  `scan.trigger` Standard jetzt `all` (rotierend wenige Kanäle je
  Durchlauf, ca. 0,1 s je Kanal). Mit `clients` scannte ein Router ohne
  Client-Interface nie andere Kanäle („0 von 27 Kanälen“). Beim Upgrade wird
  der bisherige Standard `clients` einmalig umgestellt; scannt ein Router
  nicht aktiv, sagt seine Registerkarte das jetzt.
- **Mesh-Gruppen aus der Konfiguration:** Router mit gleicher `mesh_id` im
  gleichen Band werden gemeinsam geplant, auch wenn die Mesh-Verbindung
  gerade nicht steht (Hinweis im Kanalplan). Vom Router werden dafür nur
  `mode`, `mesh_id`, `device`, `disabled`, `band`, `hwmode` und `channel`
  aus `/etc/config/wireless` gelesen – keine Schlüssel.
- **Empfehlung in den Registerkarten** und MQTT
  `…/scan/<band>/recommendation` kommen aus dem Kanalplan (bisher eine
  eigene Schätzung je Router ohne Mesh-Gruppen).
- **Stabilere Kanalvorschläge:** Wechsel nur bei einer Verbesserung um
  mindestens 0,8 Punkte gegenüber der zuletzt empfohlenen Belegung und erst
  mit vollständigem Scan.

### 3.0 (Pakete 3.0-r1)

- **Rotierender WLAN-Scan** (Issue #17): je Durchlauf und Funkkarte die
  nächsten Kanäle (Standard 4) blockierend scannen und sofort auswerten.
  Bisher wurden die Ergebnisse erst eine Minute später gelesen, als der
  Kernel Netze auf fremden Kanälen schon vergessen hatte – deshalb zeigte
  das Spektrum nur Netze aus dem eigenen Frequenzbereich. Fortschritt je
  Band, Netze werden 15 min behalten (`scan.channels_per_cycle`,
  `scan.max_age_sec` 900).
- **Eigene Interfaces** eines Routers erscheinen in seiner Registerkarte
  gestrichelt als „dieser Router“ und zählen als eigene Netze (keine
  Meldung „kein eigenes Netz erkannt“ mehr auf reinen APs).
- **Kanalplan** (Issue #17): gemeinsame Empfehlung für alle Router,
  Mesh-Gruppen mit gemeinsamem Kanal, Bewertung aus fremden Netzen, eigenen
  Routern, die sich hören, und DFS; mit Begründung, „vorläufig“ solange der
  Scan unvollständig ist. Nur Empfehlung. MQTT `…/plan/<band>/channel` und
  `…/change`.
- **Verbindungen zwischen den Routern** (Issue #4): batman-adv (genutzte und
  mögliche Wege, Durchsatz), 802.11s-Peers und LAN aus der Bridge-Tabelle als
  Linien auf der Karte; Kartenpunkt „Switch“ (LuCI: Router → Weitere
  Kartenpunkte, `map_nodes`). Client-MACs aus der Bridge-Tabelle werden
  sofort verworfen. MQTT `…/link/<gegenstelle>/<art>`.
- LuCI (Grundeinstellungen → WLAN-Scan): Kanäle je Durchlauf,
  Abfrageintervall der Verbindungen (`links.interval_sec`).

### 2.3 (Pakete 2.3-r1)

- **Nachbarkanäle je Router** (Issue #16): eine Registerkarte je Router mit
  dem, was er an seinem Standort empfängt; keine Zusammenführung über alle
  Router mehr (die z. B. auf Kanal 6 „95 %“ eines fremden APs zeigte,
  während der eigene Router 42,8 % maß). Router ohne Scan-Daten werden
  ausgeblendet und im Hinweis genannt; die gewählte Karte merkt sich der
  Browser.
- Auslastung: nur noch die **eigene Messung** des Routers auf seinem Kanal,
  keine BSS-Load-Werte anderer Access Points. Kanalempfehlung je Standort.
- MQTT: `…/<router>/scan/<band>/recommendation` und
  `…/<router>/scan/<band>/networks` statt `…/scan/<band>/…`;
  `utilization` entfällt (eigene Messung: `…/<router>/util/<band>/busy`).
- `data.json`: `scan.routers` (je Router `bands`) und `scan.hidden`.

### Dokumentation (nach 2.2)

- README: Das Datenschutz-Kapitel steht jetzt als eigenes Kapitel nach
  „Funktionsumfang“ und „Architektur“ statt direkt nach der Einleitung, in
  sachlicherem Ton und auf dem Stand 2.2 (Messpunkte, Stationszeiten,
  WLAN-Scan). Beide Schnellstart-Kapitel verweisen darauf.

### 2.2 (Pakete 2.2-r1)

- **Nachbarkanäle: Anzahl und Auslastung getrennt** (Issue #15): Statt eines
  Balkens mit gemessener *oder geschätzter* Belegung in % zeigt jedes Band
  zwei Diagramme: „Anzahl der Netze je Kanal“ (eigen/fremd, maßstäblich zur
  größten Anzahl) und „Gemessene Auslastung“ (nur von APs gemeldete Werte,
  BSS Load). Ohne Meldung gibt es keine Prozentangabe, sondern einen
  Hinweis. Die Schätzung dient nur noch intern der Kanalempfehlung.
- **Eigene Netze erkannt:** Als eigen gilt jetzt auch das Netz, mit dem ein
  Client-Interface (Messpunkt) verbunden ist. Wird in einem Band kein
  eigenes Netz erkannt, weist die Seite darauf hin.
- MQTT: `…/scan/<band>/channels` (enthielt geschätzte %) ersetzt durch
  `…/scan/<band>/networks` (Anzahl eigen/fremd je Kanal) und
  `…/scan/<band>/utilization` (nur gemessene Kanäle).

### 2.1 (Pakete 2.1-r1)

- **Spektrum mit Netznamen** (Issue #14): Über den Balkendiagrammen der
  Nachbarkanäle je ein Spektrum für 2,4 und 5 GHz wie im WLAN-Analyzer:
  jedes Netz als Fläche über seiner belegten Bandbreite, Höhe =
  Signalstärke, Netzname darüber; eigene Netze (★) kräftig in kühlen,
  fremde blass in warmen Farben, Farbe fest je SSID. Namen ohne
  Überlappung nach Wichtigkeit; wer über der Fläche keinen Platz findet,
  wird – anders als im Analyzer – auch in der eigenen Fläche beschriftet.
  Gleiche Kanalachse wie das Balkendiagramm.
- `data.json`: `scan.bands.<band>.networks` (SSID, Signal, Frequenzbereich,
  Primärkanal, eigen/fremd; keine BSSIDs).

### 2.0 (Pakete 2.0-r1)

- **Nachbarkanäle aus dem WLAN-Scan** (Issue #13): Die Router werten
  zyklisch (Standard alle 60 s) die gefundenen WLANs aus
  (`iw dev <if> scan dump`); die Live-Seite zeigt zwei Diagramme für 2,4 und
  5 GHz: Belegung je 20-MHz-Kanal, getrennt nach eigenen und fremden Netzen,
  gemessen (BSS Load der APs) oder geschätzt (schraffiert), Netzanzahl,
  DFS-Bereich und Kanalempfehlung. Gleiche Logik wie der WLAN-Analyzer
  (Windows), aber ohne Verlauf; bei der Aufteilung eigen/fremd zählt die
  Geräteanzahl nur, wenn alle beteiligten Netze sie melden.
- Aktiver Scan einstellbar: nur Client-Interfaces (Standard), alle
  Interfaces (auch Access Points, kurze Unterbrechung) oder aus. Eigene
  Netze werden über die SSIDs/BSSIDs der eigenen APs automatisch erkannt,
  weitere SSIDs einstellbar. LuCI: Grundeinstellungen → neuer Reiter
  „WLAN-Scan“; `config.json`: Abschnitt `scan`.
- Neue MQTT-Werte `…/scan/<band>/recommendation` und `…/scan/<band>/channels`
  (JSON).
- Live-Seite: Das Panel „Nachbarkanäle“ steht unter dem Grundriss.
- Raspberry-Pi-Variante: gleicher Dienst und gleiche Seite;
  `examples/config.*.json` um `scan` ergänzt.

### 1.4 (Pakete 1.4-r1)

- **LuCI zeigt die installierte Version** (Issue #9): Die Seitentitel nennen
  die tatsächlich installierte Paketversion (z. B. „1.4-r1“) statt einer in
  den JS-Dateien fest eingetragenen. Hinweise erscheinen, wenn die Seite
  noch aus dem Browser-Cache stammt („Veraltete Seite – Strg+F5“) oder der
  Dienst nach einem Upgrade noch mit der alten Version läuft. Neu:
  `/usr/libexec/mesh-roaming-version`, `/api/status` liefert die Version
  des laufenden Dienstes.
- **OpenWrt 25.12 (apk): Dienst startet nach einem Upgrade neu.** Bisher
  hat `apk` beim Upgrade die `postinst` nicht ausgeführt (apk ruft dafür
  `.post-upgrade` auf), der Dienst lief mit dem alten Code weiter. Die
  `.apk`-Pakete enthalten jetzt beide Skripte (lokale Änderung 3 am
  übernommenen `openwrt-ipk2apk`).
- **Kanalauslastung: Fähigkeit des WLAN-Chips sichtbar** (Issue #10): Je
  Funkband steht der Treiber und ob er eigenen und fremden Verkehr trennen
  kann. Bei Chips ohne BSS-Empfangszeit (ath9k) heißt der Empfangsanteil
  jetzt „Empfang (alle WLANs auf dem Kanal)“ statt „eigenes Netz +
  Nachbarn“, bei Client-Interfaces heißt der eigene Anteil „verbundenes
  Netz“. Kurze Erklärungen unter der Legende. Neue MQTT-Werte
  `…/util/<band>/mode` und `…/driver`.
- **Eigener Verkehr über die verbundenen Geräte gemessen** (Issue #11):
  Der Dienst summiert die Sende-/Empfangszeit aller verbundenen Geräte
  (`iw station dump`, `rx/tx duration`) und zeigt sie je Band als Abgleich
  zur Kanalauslastung. Bei ath9k teilt das den Empfang auf in „eigene
  Geräte (gemessen)“ und „übrige WLANs“. MAC-Adressen dienen nur intern
  der Differenzbildung und werden weder gespeichert noch angezeigt. Neue
  MQTT-Werte `…/own_sta`, `…/rx_own`, `…/rx_other`.
- **Rauschen und Signal für Laien bewertet** (Issue #12): Neben dem
  Rauschwert steht „gut“ (bis −90 dBm), „mittel“ (−89 bis −80 dBm) oder
  „schlecht“, mit Erklärung im Tooltip. Bei Client-Interfaces zusätzlich
  Signal des verbundenen AP und Signal-Rausch-Abstand mit Einstufung
  (sehr gut / gut / ausreichend / schlecht). Neue MQTT-Werte `…/signal`,
  `…/snr`.
- Raspberry-Pi-Variante: gleiche Live-Seite und gleicher Dienst, keine
  weiteren Änderungen.

### 1.3 (Pakete 1.3-r2)

- Der eigene Router wird automatisch als „Dieser Router“ eingetragen
  (Issue #8), wenn es noch keinen einzigen Router-Eintrag gibt: bei
  Installation, Upgrade und vor jedem Start des Dienstes. Name und ID aus
  dem Hostnamen, IP-Adresse des LAN-Interfaces, Abfrage lokal ohne SSH. Der
  Dienst läuft damit direkt nach der Installation, statt wegen fehlender
  Router nicht zu starten. Vorhandene Router und eine von Hand gepflegte
  `config.json` bleiben unangetastet.
- Doku: Nach der Installation in LuCI ab- und wieder anmelden, sonst fehlt
  der Menüeintrag (LuCI speichert das Menü pro Anmeldung im Browser).
- Getestet auf OpenWrt 23.05.6 (opkg) und 25.12.6 (apk): Erstinstallation,
  Upgrade von 1.2-r3 ohne Router und von 1.3-r1 mit Routern, alle Router
  gelöscht, nur deaktivierter Router, `config.json` ohne UCI.
- Programmcode (`mesh_roaming_pi.py`) und Raspberry-Pi-Variante unverändert.

### 1.3 (Pakete 1.3-r1)

- **Messpunkte** (Issue #5): Router mit der Rolle „Messpunkt“
  (`"role": "sensor"`, LuCI: Router → Rolle) messen nur die Kanalauslastung
  ihrer Funkkarten, z. B. ein Router, der nur als WLAN-Client im Netz hängt.
  Von ihnen werden keine Client-Listen, DHCP-Leases oder ARP-Tabellen
  abgefragt. Auf der Karte erscheinen sie als Raute ohne Signal-Ringe.
- Kanalauslastung je Funkkarte statt je AP-Interface: Der Dienst wählt auf
  jedem Router selbst ein Interface je Funkkarte (AP, Client, Mesh oder
  Monitor). Das Band ergibt sich aus der Frequenz.
- Treiber ohne `channel BSS receive time` (z. B. ath9k: AR9340, AR9580)
  zeigen jetzt Senden/Empfang/Störung/frei statt „nicht verfügbar“.
- Zu jedem Band werden Kanal, Gesamtbelegung und Rauschen angezeigt, bei
  Client-Interfaces auch das verbundene WLAN. Nach einem Kanalwechsel
  beginnt die Messung neu, statt über zwei Kanäle zu mitteln.
- MQTT: Auslastung je Router und Band unter
  `<base>/<router>/util/<band>/…` (busy, own/foreign bzw. rx/tx/other,
  free, noise, channel). Siehe README, Abschnitt „MQTT-Topics“.
- Raspberry Pi: `"role"` in der `config.json`; zum Übernehmen die Dateien
  wie unter „Aktualisieren“ in der Pi-Anleitung ersetzen.

### 1.2 (Pakete 1.2-r3)

- OpenWrt 23.05 (opkg): Bei der Installation erscheint nicht mehr
  `Command failed: ubus call service delete … (Not found)`. Die Meldung war
  harmlos: `postinst`/`prerm` haben einen noch nicht registrierten Dienst
  gestoppt.
- Ohne eingetragene Router startet der Dienst nicht mehr. Bisher hat er
  sich sofort beendet, procd hat ihn alle 5 Sekunden neu gestartet und
  jedes Mal einen Fehler ins Log geschrieben. Jetzt steht einmal
  „Keine Router konfiguriert“ im Log; nach dem Speichern in LuCI startet
  der Dienst.
- `.ipk`-Pakete auf OpenWrt 23.05.6 getestet (Erstinstallation, Upgrade
  von 1.2-r2, Neuinstallation, Deinstallation, LuCI-Zugriffe über rpcd),
  `.apk`-Pakete weiterhin auf 25.12.6.
- Raspberry Pi: Die systemd-Unit begrenzt Neustarts auf 5 innerhalb von
  2 Minuten. Bisher hat systemd den Dienst bei einem Konfigurationsfehler
  endlos alle 5 Sekunden neu gestartet. Danach `systemctl reset-failed` und
  `restart` (siehe Pi-Anleitung). Zum Übernehmen die Unit neu kopieren
  (Abschnitt „Aktualisieren“).
- Programmcode unverändert.

### 1.2 (Pakete 1.2-r2)

- Copyright-Inhaber: Benjamin Johann.
- Hinweise zu Software Dritter nur noch für das Dashboard (OpenWrt und
  Raspberry Pi); der WLAN-Analyzer hat eigene.
- Raspberry-Pi-Variante: Lizenz und Hinweise werden mit nach
  `/opt/mesh-roaming/` kopiert, neuer Abschnitt „Aktualisieren“ in der
  Anleitung, Versionsangabe in der systemd-Unit.
- `build-ipk.sh` prüft die Versionsangaben auch in `src/` und `systemd/`.
- Programmcode unverändert gegenüber 1.2-r1.

### 1.2 (Pakete 1.2-r1)

- Versionsnummer in allen Programmen: `--version` für Dienst,
  `mesh-roaming-uci2json` und `mesh-roaming-status`. Außerdem steht sie in der
  Kopfzeile der Live-Seite, in den LuCI-Seitentiteln und in `/config.json`.
  Laufen Seite und Dienst in verschiedenen Versionen, zeigt die Live-Seite
  beide an.
- Pakete enthalten `LICENSE` und `THIRD-PARTY-NOTICES.md` unter
  `/usr/share/licenses/<paket>/`.
- `build-ipk.sh` prüft, ob alle Versionsangaben zur Paketversion passen und
  ob die Kopien unter `src/` identisch sind.
- Nach einem Paket-Upgrade startet der Dienst neu (vorher lief der alte Code
  weiter).
- Neu: `THIRD-PARTY-NOTICES.md` mit allen genutzten Fremdkomponenten.

### 1.1 (Pakete 1.1-r1)

- Mesh-Management-IPs korrigiert (Issues #1, #2).
- Datenschutz: CSRF-Schutz für POST, Dateirechte 0600, `secure_delete`,
  weniger Daten in `/data.json`, keine extern geladenen Schriften.
- Fertige `.apk`-/`.ipk`-Pakete im Repository.

## WLAN-Analyzer (Windows)

### 1.2.0

- „Kanalauslastung“ aufgeteilt in **„Netze je Kanal“** (Anzahl eigen/fremd,
  maßstäblich zur größten Anzahl) und **„Gemessene Auslastung“** (nur BSS
  Load der APs). Ein geschätzter Belegungsindex wird nicht mehr in %
  angezeigt (Issue #15).
- Auslastungsverlauf: Die Heatmap zeigt nur gemeldete Auslastung (ohne
  Meldung leer), die Detailansicht die Anzahl eigener/fremder Netze über die
  Zeit.
- Fett = Kanal mit eigenem Netz.

### 1.1.1

- Eigene `LICENSE` und eigene Hinweise zu Software Dritter (nur .NET,
  Windows Forms, Windows-WLAN-API); keine Angaben des Dashboards mehr im
  Info-Dialog.
- Copyright-Inhaber: Benjamin Johann.

### 1.1.0

- Auslastungsverlauf: Heatmap Kanal × Zeit (30 min) und eigen/fremd je Kanal.
- Versionsnummer in Titelleiste, Info-Dialog, `--version` und EXE.
- Info-Dialog mit Lizenz und Hinweisen zu Software Dritter.

### 1.0.0

- Erste Version: Spektrum, Kanalauslastung eigen/fremd, Kanalempfehlung,
  AP-Liste, Signalverlauf, CSV-Export, Demo-Modus.
