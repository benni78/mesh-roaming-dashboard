'use strict';
'require form';
'require fs';
'require ui';
'require uci';
'require view';
'require mesh-roaming.common as mrcommon';

// Copyright Benjamin Johann (mesh-roaming-dashboard)
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

// Switches des Mesh-Roaming-Dashboards (#22, UCI-Typ "switch" in
// /etc/config/mesh-roaming). Auf der Karte sitzen sie mit ihren Ports in
// einem Streifen unter dem Lageplan; Router werden unter "Router" einem
// Port zugeordnet oder per SNMP automatisch erkannt.

var CONFIG = 'mesh-roaming';

// Zustand je Switch aus dem laufenden Dienst (GET /api/status).
function loadStatus() {
	return fs.exec_direct('/usr/libexec/mesh-roaming-status', [], 'json')
		.then(function (res) { return (res && res.switchStatus) || {}; })
		.catch(function () { return null; });
}

function makeSwitchId(name) {
	var base = 'switch-' + (name.toLowerCase()
		.replace(/ä/g, 'ae').replace(/ö/g, 'oe').replace(/ü/g, 'ue').replace(/ß/g, 'ss')
		.replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'neu');
	var used = {};
	uci.sections(CONFIG, 'switch').forEach(function (s) { if (s.id) used[s.id] = true; });
	var id = base;
	for (var i = 2; used[id]; i++)
		id = base + '-' + i;
	return id;
}

function probeText(res) {
	var out = [];
	[['nsdp', 'UDP (NSDP)'], ['snmp', 'SNMP']].forEach(function (m) {
		var r = res && res[m[0]];
		if (!r) return;
		if (!r.ok) {
			out.push(m[1] + ': ' + (r.error || 'keine Antwort'));
			return;
		}
		var links = Object.keys(r.links || {}).map(function (p) {
			return p + (r.links[p] ? '=' + r.links[p] : '');
		});
		out.push(m[1] + ': OK – ' + [r.model, r.name].filter(function (x) { return x; }).join(' · ') +
			(r.fw ? ' · Firmware ' + r.fw : '') +
			(r.ports ? ' · ' + r.ports + ' Ports' : '') +
			(links.length ? ' · Link an Port ' + links.join(', ') + ' (Mbit/s)' : '') +
			(r.mac_table != null ? ' · MAC-Tabelle: ' + (r.mac_table ? r.mac_table + ' Einträge (Router-Zuordnung automatisch)' : 'leer/nicht lesbar') : '') +
			(r.lldp ? ' · LLDP-Nachbarn: ' + r.lldp : ''));
	});
	return out.join('\n');
}

return view.extend({
	load: function () {
		return Promise.all([
			uci.load(CONFIG),
			loadStatus(),
			mrcommon.loadVersions()
		]);
	},

	render: function (data) {
		var swStatus = data[1];
		var versions = data[2];
		var m, s, o;

		var mapWidth = +uci.get(CONFIG, 'main', 'map_viewbox_width') || 900;
		var savedSections = {};
		uci.sections(CONFIG, 'switch').forEach(function (s) { savedSections[s['.name']] = true; });

		m = new form.Map(CONFIG, mrcommon.title(versions, 'Switches'),
			'Switches erscheinen mit ihren Ports in einem Streifen unter dem Lageplan. Router hängen per Kabel an ' +
			'einem Port: entweder unter „Router“ eingetragen oder – bei Switches mit SNMP – automatisch über die ' +
			'MAC-Tabelle erkannt. Ein Eintrag hat immer Vorrang; meldet der Switch etwas anderes, zeigt die Karte ' +
			'einen Hinweis. Ausgelesen wird per UDP (NSDP, Netgear-„Plus“-Switches wie GS308E) oder SNMP v1/v2c, ' +
			'falls der Switch es anbietet.');

		s = m.section(form.NamedSection, 'main', 'global');
		s.anonymous = true;
		o = s.option(form.Value, 'switch_interval_sec', 'Switches auslesen alle (Sekunden)',
			'Gilt für alle Switches mit „UDP (NSDP)“ oder „SNMP“. Mindestens 10.');
		o.datatype = 'range(10,3600)';
		o.placeholder = '60';

		s = m.section(form.GridSection, 'switch');
		s.addremove = true;
		s.anonymous = true;
		s.sortable = true;
		s.nodescriptions = true;
		s.modaltitle = function (section_id) {
			var name = uci.get(CONFIG, section_id, 'name');
			return name ? 'Switch bearbeiten: ' + name : 'Switch bearbeiten';
		};

		s.renderSectionAdd = function (extra_class) {
			var readonly = this.map.readonly || null;
			var nameEl = E('input', {
				'type': 'text',
				'class': 'cbi-section-create-name',
				'placeholder': 'Name des Switches, z. B. Switch Flur',
				'style': 'min-width:22em',
				'disabled': readonly
			});
			var addBtn = E('button', {
				'class': 'cbi-button cbi-button-add',
				'disabled': true,
				'click': ui.createHandlerFn(this, function (ev) {
					var name = nameEl.value.trim();
					if (name === '')
						return;
					nameEl.value = '';
					addBtn.disabled = true;
					return this.handleAdd(ev, name);
				})
			}, ['Hinzufuegen']);
			nameEl.addEventListener('input', function () {
				addBtn.disabled = (readonly || nameEl.value.trim() === '') ? true : null;
			});
			nameEl.addEventListener('keydown', function (ev) {
				if (ev.key === 'Enter' && !addBtn.disabled)
					addBtn.click();
			});
			var createEl = E('div', { 'class': 'cbi-section-create' }, [ E('div', {}, nameEl), addBtn ]);
			if (extra_class != null)
				createEl.classList.add(extra_class);
			return createEl;
		};

		s.handleAdd = function (ev, name) {
			var data = this.map.data;
			var origAdd = data.add;
			var id = makeSwitchId(name || '');
			data.add = function (conf, type) {
				var sid = origAdd.call(data, conf, type);
				data.set(conf, sid, 'name', name);
				data.set(conf, sid, 'id', id);
				data.set(conf, sid, 'ports', '8');
				data.set(conf, sid, 'method', 'none');
				return sid;
			};
			try {
				return form.GridSection.prototype.handleAdd.call(this, ev, null);
			}
			finally {
				data.add = origAdd;
			}
		};

		// --- Spalten der Liste ---

		o = s.option(form.Value, 'name', 'Name', 'Beschriftung auf der Karte.');
		o.rmempty = false;
		o.textvalue = function (section_id) {
			return E('strong', {}, this.cfgvalue(section_id) || uci.get(CONFIG, section_id, 'id') || '?');
		};

		o = s.option(form.Value, 'model', 'Modell', 'Nur zur Anzeige, z. B. GS308E.');
		o.placeholder = 'GS308E';
		o.textvalue = function (section_id) { return this.cfgvalue(section_id) || '–'; };

		o = s.option(form.Value, 'ports', 'Ports', 'Anzahl der Ports (1–64).');
		o.datatype = 'range(1,64)';
		o.default = '8';
		o.rmempty = false;

		o = s.option(form.ListValue, 'method', 'Auslesen',
			'„UDP (NSDP)“: Netgear-„Plus“-Switches (z. B. GS305E/GS308E bis v3) – Link und Geschwindigkeit je Port, ' +
			'ohne Passwort; der Switch muss im selben Netz wie dieser Router sein. Beim GS308Ev4 hat Netgear NSDP ab ' +
			'Firmware 1.0.1.3 entfernt – dort „nicht auslesen“ wählen. „SNMP“: Switches mit SNMP v1/v2c – zusätzlich ' +
			'die MAC-Tabelle (welcher Router an welchem Port hängt) und per LLDP die Verbindungen zwischen Switches. ' +
			'„Nicht auslesen“: Belegung nur aus den Einträgen, Geschwindigkeit vom Router.');
		o.value('none', 'nicht auslesen');
		o.value('nsdp', 'UDP (NSDP)');
		o.value('snmp', 'SNMP');
		o.default = 'none';
		o.textvalue = function (section_id) {
			return { nsdp: 'UDP (NSDP)', snmp: 'SNMP' }[this.cfgvalue(section_id)] || 'nicht auslesen';
		};

		o = s.option(form.Value, 'ip', 'IP-Adresse');
		o.datatype = 'ip4addr';
		o.depends('method', 'nsdp');
		o.depends('method', 'snmp');

		o = s.option(form.Flag, 'disabled', 'Deaktiviert');
		o.editable = true;
		o.default = '0';

		o = s.option(form.DummyValue, '_status', 'Status');
		o.modalonly = false;
		o.textvalue = function (section_id) {
			var sid = uci.get(CONFIG, section_id, 'id');
			var method = uci.get(CONFIG, section_id, 'method') || 'none';
			var st = swStatus && sid ? swStatus[sid] : undefined;
			var color = '#9aa0a6', text, title = '';
			if (uci.get(CONFIG, section_id, 'disabled') === '1') text = 'deaktiviert';
			else if (method === 'none') text = 'nicht ausgelesen';
			else if (swStatus === null) text = 'Dienst läuft nicht';
			else if (st === undefined) text = 'noch nicht übernommen';
			else if (st === 'ok') { color = '#3aa655'; text = 'ausgelesen'; }
			else if (st === 'pending') text = 'wird abgefragt';
			else { color = '#d9534f'; text = 'Fehler'; title = st; }
			return E('span', { 'title': title }, [
				E('span', { 'style': 'display:inline-block;width:.7em;height:.7em;border-radius:50%;margin-right:.4em;background:' + color }),
				text
			]);
		};

		// --- Nur im Bearbeiten-Dialog ---

		o = s.option(form.Value, 'id', 'ID',
			'Interne, eindeutige Kennung. Wird beim Anlegen aus dem Namen vorgeschlagen und ist danach nicht mehr änderbar.');
		o.modalonly = true;
		o.rmempty = false;
		o.datatype = 'maxlength(64)';
		o.renderWidget = function (section_id) {
			this.readonly = savedSections[section_id] ? true : false;
			return form.Value.prototype.renderWidget.apply(this, arguments);
		};
		o.validate = function (section_id, value) {
			if (!/^[A-Za-z0-9_.-]+$/.test(value || ''))
				return 'Nur Buchstaben, Ziffern, "-", "_" und "." erlaubt.';
			var dup = uci.sections(CONFIG, 'switch').some(function (r) {
				return r['.name'] !== section_id && r.id === value;
			});
			return dup ? 'Diese ID ist bereits vergeben.' : true;
		};

		o = s.option(form.Value, 'snmp_community', 'SNMP-Community',
			'Lese-Community des Switches (oft „public“). Wird nicht an die Dashboard-Seite weitergegeben.');
		o.modalonly = true;
		o.password = true;
		o.placeholder = 'public';
		o.depends('method', 'snmp');

		o = s.option(form.ListValue, 'snmp_version', 'SNMP-Version');
		o.modalonly = true;
		o.value('2c', 'v2c');
		o.value('1', 'v1');
		o.default = '2c';
		o.depends('method', 'snmp');

		o = s.option(form.DummyValue, '_probe', 'Switch prüfen',
			'Fragt den Switch einmal per UDP (NSDP) und SNMP ab und zeigt, was er liefert – mit der eingegebenen ' +
			'IP-Adresse und Community, auch vor dem Speichern.');
		o.modalonly = true;
		o.renderWidget = function (section_id) {
			var self = this;
			var out = E('pre', { 'style': 'white-space:pre-wrap;margin:.5em 0 0;display:none' });
			var btn = E('button', {
				'class': 'cbi-button cbi-button-action',
				'click': ui.createHandlerFn(this, function () {
					var val = function (name) {
						var opt = self.section.children.filter(function (c) { return c.option === name; })[0];
						var v = opt ? opt.formvalue(section_id) : null;
						return (v == null || v === '') ? uci.get(CONFIG, section_id, name) : v;
					};
					var ip = val('ip');
					out.style.display = '';
					if (!ip) {
						out.textContent = 'Bitte zuerst eine IP-Adresse eintragen.';
						return;
					}
					out.textContent = 'Frage ' + ip + ' ab …';
					return fs.exec_direct('/usr/libexec/mesh-roaming-switch-probe',
						[ ip, val('snmp_community') || 'public', val('snmp_version') || '2c' ], 'json')
						.then(function (res) { out.textContent = probeText(res) || 'keine Antwort'; })
						.catch(function (e) { out.textContent = 'Fehler: ' + e; });
				})
			}, [ 'Jetzt prüfen' ]);
			return E('div', {}, [ btn, out ]);
		};

		o = s.option(form.Value, 'map_x', 'Position horizontal (px)',
			'Mitte des Switches im Streifen unter dem Lageplan (0–%d). Leer = automatisch unter den angeschlossenen Routern.'.format(mapWidth));
		o.modalonly = true;
		o.datatype = 'range(0,%d)'.format(mapWidth);

		o = s.option(form.DynamicList, 'port_label', 'Beschriftung je Port',
			'Für Geräte, die kein Router sind: „Port Text“, z. B. „1 Internet“ oder „4 NAS“. Router trägt man unter ' +
			'„Router“ ein (oder sie werden per SNMP erkannt).');
		o.modalonly = true;
		o.placeholder = '1 Internet';
		o.validate = function (section_id, value) {
			if (!value) return true;
			return /^\d+\s+\S/.test(value) ? true : 'Format: Portnummer, Leerzeichen, Text (z. B. „4 NAS“).';
		};

		o = s.option(form.DynamicList, 'link', 'Verbindung zu anderem Switch',
			'„Port Switch-ID:Port“, z. B. „8 switch-buero:1“ = Port 8 dieses Switches hängt an Port 1 von ' +
			'switch-buero. Ein Eintrag auf einer Seite genügt. Bei SNMP mit LLDP auch automatisch erkannt.');
		o.modalonly = true;
		o.placeholder = '8 switch-buero:1';
		o.validate = function (section_id, value) {
			if (!value) return true;
			return /^\d+\s+[A-Za-z0-9_.-]+(:\d+)?$/.test(value) ? true : 'Format: „8 switch-buero:1“.';
		};

		return m.render().then(L.bind(mrcommon.withHints, mrcommon, versions));
	}
});
