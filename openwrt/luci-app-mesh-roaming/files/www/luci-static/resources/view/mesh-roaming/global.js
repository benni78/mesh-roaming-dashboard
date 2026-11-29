'use strict';
'require form';
'require view';
'require mesh-roaming.common as mrcommon';

// Copyright Benjamin Johann (mesh-roaming-dashboard)
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

// Grundeinstellungen des Mesh-Roaming-Dashboards (UCI-Sektion
// "config global 'main'" in /etc/config/mesh-roaming). Nach dem Speichern
// erzeugt der Init-Dienst beim naechsten (Re-)Start/Reload daraus die
// config.json fuer mesh_roaming_pi.py - siehe
// /usr/libexec/mesh-roaming-uci2json.

return view.extend({
	load: function () {
		return mrcommon.loadVersions();
	},

	render: function (versions) {
		var m, s;

		m = new form.Map('mesh-roaming', mrcommon.title(versions, 'Grundeinstellungen'),
			'Diese Werte gelten fuer das gesamte Dashboard. Router und SSID-Farben ' +
			'werden auf den jeweils eigenen Seiten gepflegt. Nach dem Speichern & ' +
			'Anwenden wird der Dienst neu geladen.');

		s = m.section(form.NamedSection, 'main', 'global', 'Allgemein');
		s.addremove = false;
		s.anonymous = true;

		s.tab('general', 'Allgemein');
		s.tab('privacy', 'Datenschutz');
		s.tab('ssh', 'SSH');
		s.tab('mqtt', 'MQTT');
		s.tab('scan', 'WLAN-Scan');
		s.tab('advanced', 'Erweitert');

		var o = s.taboption('general', form.Value, 'label', 'Anzeigename',
			'Erscheint im Seitenkopf des Dashboards.');
		o.default = 'Mesh-Netzwerk';

		o = s.taboption('general', form.Value, 'bind', 'Bind-Adresse',
			'0.0.0.0 = auf allen Schnittstellen (die OpenWrt-Firewall blockt Zugriffe aus dem WAN). ' +
			'Eine feste LAN-IP schränkt den Zugriff weiter ein, ist aber bei einem Router mit DHCP-Adresse ' +
			'riskant: ändert sich die Adresse, startet der Dienst nicht mehr. Gast-/IoT-Netze per Firewall fernhalten.');
		o.default = '0.0.0.0';
		o.datatype = 'ipaddr';

		o = s.taboption('general', form.Value, 'port', 'Port');
		o.default = '8765';
		o.datatype = 'port';

		o = s.taboption('general', form.Value, 'http_password', 'Passwort für das Dashboard',
			'Schützt Live-Seite, Gerätedaten und Löschen/Umbenennen (HTTP-Anmeldung, Benutzername beliebig). ' +
			'Leer = keine Anmeldung: dann sieht jeder, der den Port erreicht, welches Gerät in welchem Raum ist. ' +
			'Ohne HTTPS wird das Passwort nur kodiert, nicht verschlüsselt übertragen – im eigenen LAN in der ' +
			'Regel ausreichend. Die Statusspalte in LuCI funktioniert weiter ohne Passwort.');
		o.password = true;

		o = s.taboption('general', form.Value, 'interval_sec', 'Abfrage-Intervall (Sekunden)');
		o.default = '1';
		o.datatype = 'min(1)';

		o = s.taboption('general', form.DynamicList, 'ap_ifname', 'AP-Interfaces',
			'z. B. phy0-ap0, phy1-ap0 – per "ubus list | grep hostapd" auf einem ' +
			'Router gegenpruefen, falls ein anderes Namensschema verwendet wird.');

		o = s.taboption('privacy', form.Value, 'retention_days',
			'Aufbewahrungsfrist (Tage)',
			'Geraetebezogene Daten (MAC-Adresse, Name, IP, Nickname, Roaming-' +
			'Log-Eintraege) werden spaetestens so viele Tage nach der letzten ' +
			'Beobachtung des jeweiligen Geraets automatisch geloescht – nicht ' +
			'nur aus der Anzeige, sondern aus der Datenbank (Speicherbegrenzung, ' +
			'Art. 5 Abs. 1 lit. e DSGVO). Siehe README.md, Abschnitt ' +
			'"Datenschutz-Hinweis (DSGVO)".');
		o.default = '7';
		o.datatype = 'min(0)';

		o = s.taboption('privacy', form.Flag, 'anonymous_stats_enabled',
			'Anonyme Langzeit-Statistik fuehren',
			'Fuehrt zusaetzlich eine stuendliche Zusammenfassung ohne MAC-' +
			'Adresse (Ereignisanzahl + Ø-Signalstaerke je Router/Band) fort. ' +
			'In kleinen Haushalten laesst sie sich trotzdem auf einzelne Personen ' +
			'zurueckfuehren – deshalb gilt die eigene Frist darunter.');
		o.default = '1';

		o = s.taboption('privacy', form.Value, 'stats_retention_days',
			'Statistik aufbewahren (Tage)',
			'Aeltere Stunden der anonymen Statistik werden automatisch geloescht. 0 = unbegrenzt.');
		o.default = '365';
		o.datatype = 'min(0)';
		o.depends('anonymous_stats_enabled', '1');

		o = s.taboption('privacy', form.DynamicList, 'ignore_mac', 'Sperrliste (nie erfassen)',
			'MAC-Adressen von Geraeten, die das Dashboard nie erfasst (Opt-out): keine Anzeige, kein Log, ' +
			'keine Speicherung. Geraete lassen sich auch in der Live-Seite sperren (Klick auf das Geraet → ' +
			'„Nicht mehr erfassen“); diese stehen dort unter „Übersicht → Nicht erfasst“. Achtung: Smartphones ' +
			'nutzen je WLAN oft eine zufaellige MAC-Adresse – die im WLAN verwendete eintragen.');
		o.datatype = 'macaddr';

		o = s.taboption('ssh', form.Value, 'ssh_user', 'SSH-Benutzer');
		o.default = 'root';

		o = s.taboption('ssh', form.Value, 'ssh_key_path', 'SSH-Key-Pfad',
			'Wer diesen Schluessel hat, hat die Router. Datei nur fuer root lesbar halten (chmod 600) – der Dienst ' +
			'warnt beim Start sonst im Systemlog. Auf den Routern den Schluessel in /etc/dropbear/authorized_keys ' +
			'einschraenken: Zeile mit „no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty “ beginnen.');
		o.default = '/etc/mesh-roaming/id_ed25519';

		o = s.taboption('ssh', form.Value, 'ssh_connect_timeout_sec', 'Connect-Timeout (s)');
		o.default = '5';
		o.datatype = 'min(1)';

		o = s.taboption('ssh', form.Value, 'ssh_command_timeout_sec', 'Kommando-Timeout (s)');
		o.default = '8';
		o.datatype = 'min(1)';

		o = s.taboption('ssh', form.Flag, 'ssh_control_master', 'SSH ControlMaster verwenden');
		o.default = '1';

		o = s.taboption('ssh', form.Value, 'ssh_control_persist', 'ControlPersist');
		o.default = '60s';

		o = s.taboption('advanced', form.Value, 'db_path', 'Pfad der SQLite-Datenbank');
		o.default = '/etc/mesh-roaming/state.db';

		o = s.taboption('advanced', form.Value, 'runtime_dir', 'Laufzeitverzeichnis');
		o.default = '/etc/mesh-roaming/run';

		o = s.taboption('advanced', form.Value, 'reachable_signal_threshold_dbm',
			'Schwelle „auch empfangbar" (dBm)');
		o.default = '-75';
		o.datatype = 'range(-100,0)';

		o = s.taboption('advanced', form.Value, 'shift_amount_min', 'Roaming-Pfeil – min. Versatz');
		o.default = '0.15';

		o = s.taboption('advanced', form.Value, 'shift_amount_max', 'Roaming-Pfeil – max. Versatz');
		o.default = '0.70';

		o = s.taboption('advanced', form.Value, 'log_max_entries', 'Max. Eintraege im Ereignis-Log');
		o.default = '200';
		o.datatype = 'min(1)';

		o = s.taboption('advanced', form.Value, 'signal_min_dbm', 'Signal-Radar – Minimum (dBm)');
		o.default = '-90';

		o = s.taboption('advanced', form.Value, 'signal_max_dbm', 'Signal-Radar – Maximum (dBm)');
		o.default = '-30';

		o = s.taboption('advanced', form.DynamicList, 'reference_ring_dbm',
			'Signal-Radar – Referenzringe (dBm)');

		o = s.taboption('advanced', form.Value, 'map_viewbox_width', 'Karte – Breite (px)');
		o.default = '900';

		o = s.taboption('advanced', form.Value, 'map_viewbox_height', 'Karte – Hoehe (px)');
		o.default = '600';

		o = s.taboption('advanced', form.Value, 'map_radius_inner', 'Karte – Radius Router (px)');
		o.default = '16';

		o = s.taboption('advanced', form.Value, 'map_radius_outer', 'Karte – Radius Aussenring (px)');
		o.default = '100';

		o = s.taboption('advanced', form.DynamicList, 'ssid_color',
			'Standard-Farbreihenfolge fuer neu entdeckte SSIDs (Hex-Farben)');

		o = s.taboption('advanced', form.Value, 'util_interval_sec',
			'Kanalauslastung – Intervall (s)');
		o.default = '10';

		o = s.taboption('advanced', form.Value, 'util_color_own', 'Kanalauslastung – Farbe eigene Nutzung');
		o.default = '#3987e5';

		o = s.taboption('advanced', form.Value, 'util_color_foreign', 'Kanalauslastung – Farbe fremde Nutzung');
		o.default = '#e66767';

		o = s.taboption('advanced', form.Value, 'util_color_rest', 'Kanalauslastung – Farbe ungenutzt');
		o.default = '#2f3d46';

		o = s.taboption('mqtt', form.Value, 'mqtt_broker', 'Broker (optional)',
			'Hostname oder IP-Adresse. Leer lassen, um MQTT zu deaktivieren. ' +
			'Benoetigt mosquitto_pub (apk add mosquitto-client-ssl). Datenschutz: openHAB/InfluxDB speichern ' +
			'die Werte ohne Frist – dort eine Aufbewahrung festlegen (InfluxDB: Retention Policy bzw. ' +
			'Bucket-Retention, z. B. 30 Tage).');

		o = s.taboption('mqtt', form.Flag, 'mqtt_clients_per_router', 'Client-Anzahl je Router senden',
			'An: <base>/<router>/clients je Router – die Zeitreihe zeigt dann, wann in welchem Raum jemand war. ' +
			'Aus: nur <base>/clients_total (Summe aller Router).');
		o.default = '1';
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_port', 'Port',
			'Leer = Standardport (1883, mit TLS 8883).');
		o.datatype = 'port';
		o.placeholder = '1883 / 8883';
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_base_topic', 'Basis-Topic');
		o.default = 'mesh-roaming';
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_publish_interval_sec', 'Intervall (s)');
		o.default = '10';
		o.datatype = 'min(1)';
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_username', 'Benutzername (optional)',
			'Leer lassen fuer eine anonyme Verbindung.');
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_password', 'Passwort (optional)',
			'Wird im Klartext in /etc/config/mesh-roaming gespeichert und ohne ' +
			'TLS unverschluesselt uebertragen.');
		o.password = true;
		o.depends({ mqtt_broker: /.+/, mqtt_username: /.+/ });

		o = s.taboption('mqtt', form.Flag, 'mqtt_tls', 'TLS verwenden');
		o.default = '0';
		o.depends({ mqtt_broker: /.+/ });

		o = s.taboption('mqtt', form.Value, 'mqtt_tls_cafile', 'CA-Zertifikat (optional)',
			'Pfad zu einer CA-Datei (PEM) fuer selbst signierte Broker-Zertifikate. ' +
			'Leer = System-Zertifikate aus /etc/ssl/certs (Paket ca-certificates).');
		o.placeholder = '/etc/mesh-roaming/mqtt-ca.crt';
		o.depends({ mqtt_broker: /.+/, mqtt_tls: '1' });

		o = s.taboption('mqtt', form.Flag, 'mqtt_tls_insecure', 'Hostnamen nicht pruefen',
			'Nur zum Testen: akzeptiert ein Zertifikat, auch wenn der Hostname ' +
			'nicht passt.');
		o.default = '0';
		o.depends({ mqtt_broker: /.+/, mqtt_tls: '1' });

		// WLAN-Scan der Nachbarkanaele (#13)
		o = s.taboption('scan', form.Value, 'scan_interval_sec', 'Scan-Intervall (Sekunden)',
			'Wie oft jeder Router die WLAN-Umgebung auswertet (Diagramme „Nachbarkanäle“ ' +
			'auf der Live-Seite). 0 = WLAN-Scan aus.');
		o.datatype = 'uinteger';
		o.default = '60';
		o.placeholder = '60';

		o = s.taboption('scan', form.ListValue, 'scan_trigger', 'Aktiv scannen auf',
			'„Alle Interfaces“: auch Access Points scannen aktiv, rotierend wenige Kanäle je Durchlauf; ' +
			'die Funkkarte verlässt dafür kurz ihren Kanal (ca. 0,1 s je Kanal). Nur so sieht ein reiner ' +
			'Access Point die Netze auf anderen Kanälen. „Nur Client-Interfaces“: nur Messpunkte scannen ' +
			'aktiv – reine Access Points zeigen dann nur ihren eigenen Kanal. „Nicht aktiv scannen“: nur ' +
			'bereits vorhandene Scan-Ergebnisse auswerten.');
		o.value('all', 'Alle Interfaces (empfohlen)');
		o.value('clients', 'Nur Client-Interfaces');
		o.value('off', 'Nicht aktiv scannen');
		o.default = 'all';
		o.depends({ scan_interval_sec: /^(?!0+$).*/ });

		o = s.taboption('scan', form.DynamicList, 'scan_own_ssid', 'Weitere eigene SSIDs',
			'Die SSIDs und BSSIDs der eigenen Access Points werden automatisch als „eigen“ ' +
			'erkannt. Hier zusätzlich SSIDs eintragen, die ebenfalls als eigen gelten sollen ' +
			'(z. B. von Access Points, die nicht im Dashboard eingetragen sind).');
		o.depends({ scan_interval_sec: /^(?!0+$).*/ });

		o = s.taboption('scan', form.Value, 'scan_channels_per_cycle', 'Kanäle je Durchlauf',
			'Rotierender Scan: Je Durchlauf und Funkkarte werden so viele Kanäle gescannt. Bei einem ' +
			'Access Point verlässt die Funkkarte dafür kurz ihren Kanal (ca. 0,1 s je Kanal). Ein vollständiges ' +
			'Bild entsteht nach (Anzahl Kanäle ÷ dieser Wert) Durchläufen.');
		o.datatype = 'range(1,30)';
		o.default = '4';
		o.placeholder = '4';
		o.depends({ scan_interval_sec: /^(?!0+$).*/ });

		o = s.taboption('scan', form.Value, 'scan_max_age_sec', 'Netze vergessen nach (Sekunden)',
			'Netze, die so lange von keinem Router mehr gesehen wurden, fallen aus der Auswertung. ' +
			'Mindestens so lange wie eine volle Scan-Runde; der Dienst verlängert den Wert bei Bedarf selbst.');
		o.datatype = 'range(30,7200)';
		o.default = '900';
		o.placeholder = '900';
		o.depends({ scan_interval_sec: /^(?!0+$).*/ });

		o = s.taboption('scan', form.Flag, 'plan_avoid_dfs', 'DFS-Kanäle im Kanalplan meiden',
			'DFS-Kanäle (52–144) bekommen im Kanalplan einen Abschlag, bei Mesh-Gruppen einen hohen: erkennt ein ' +
			'Router dort Radar, muss er den Kanal wechseln und das Mesh bricht kurz ab. Aus (Standard), wenn am ' +
			'Standort keine Radar-Ereignisse auftreten (logread | grep -i radar).');
		o.default = '0';

		o = s.taboption('scan', form.Flag, 'plan_avoid_unii3', 'Kanäle 149–165 nicht empfehlen',
			'In der EU dort nur 25 mW, und viele Geräte mit älterer Länderliste (ältere Smartphones, Notebooks, ' +
			'Drucker, Smart-TVs) sehen Netze auf diesen Kanälen nicht. Läuft ein Router schon dort, schlägt der ' +
			'Kanalplan einen Wechsel vor, sobald ein gleichwertiger Kanal frei ist.');
		o.default = '1';

		o = s.taboption('scan', form.Value, 'links_interval_sec', 'Verbindungen abfragen alle (Sekunden)',
			'Wie oft die Verbindungen zwischen den Routern (LAN, batman-adv, 802.11s) für die Karte und ' +
			'den Kanalplan abgefragt werden. 0 = aus.');
		o.datatype = 'uinteger';
		o.default = '30';
		o.placeholder = '30';

		return m.render().then(L.bind(mrcommon.withHints, mrcommon, versions));
	}
});
