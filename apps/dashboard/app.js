/* REMP gateway dashboard.
 *
 * No build step, no framework, no external requests. The whole thing is served
 * from the gateway itself so it works on a machine that has never seen the
 * internet, which is the only environment that matters here.
 *
 * The WebSocket is the primary source of truth; polling is a fallback for when
 * the socket cannot be established (an old browser, a proxy in the way). Losing
 * the socket must never leave a stale screen that looks live - the link dot
 * goes red and the header says so.
 */
'use strict';

const state = {
  incidents: new Map(),
  messages: [],
  status: null,
  nodes: [],
  lang: localStorage.getItem('remp.lang') || 'nl',
  socket: null,
  reconnectDelay: 1000,
};

const I18N = {
  nl: {
    incidents: 'Meldingen', map: 'Kaart', transports: 'Verbindingen', network: 'Netwerk',
    nodes: 'Nodes', messages: 'Berichten', airlink: 'AirLink', events: 'Gebeurtenissen',
    filterPriority: 'Prioriteit', filterStatus: 'Status', filterText: 'Zoek',
    noIncidents: 'Nog geen meldingen ontvangen.',
    thTransport: 'Transport', thStatus: 'Status', thReach: 'Bereik', thPeers: 'Peers',
    thSuccess: 'Succes', thName: 'Naam', thSeen: 'Gezien', thBattery: 'Accu',
    mapNote: 'Lokale weergave zonder internet. Zet een MBTiles-pakket in de datamap voor achtergrondkaarten; zonder tegels toont deze weergave alleen posities.',
    offline: 'GEEN VERBINDING MET GATEWAY', verified: 'geverifieerd', unverified: 'niet geverifieerd',
    enrolled: 'ingeschreven', ack: 'Bevestig', forward: 'Doorsturen', uptime: 'Uptime',
    queue: 'Wachtrij', received: 'Ontvangen', accepted: 'Geaccepteerd', relayed: 'Doorgestuurd',
    duplicates: 'Duplicaten', identities: 'Identiteiten', openIncidents: 'Open meldingen',
  },
  en: {
    incidents: 'Reports', map: 'Map', transports: 'Links', network: 'Network',
    nodes: 'Nodes', messages: 'Messages', airlink: 'AirLink', events: 'Events',
    filterPriority: 'Priority', filterStatus: 'Status', filterText: 'Search',
    noIncidents: 'No reports received yet.',
    thTransport: 'Transport', thStatus: 'Status', thReach: 'Reach', thPeers: 'Peers',
    thSuccess: 'Success', thName: 'Name', thSeen: 'Seen', thBattery: 'Battery',
    mapNote: 'Local view, no internet. Drop an MBTiles pack in the data directory for background tiles; without tiles this shows positions only.',
    offline: 'NO CONNECTION TO GATEWAY', verified: 'verified', unverified: 'unverified',
    enrolled: 'enrolled', ack: 'Acknowledge', forward: 'Forward', uptime: 'Uptime',
    queue: 'Queue', received: 'Received', accepted: 'Accepted', relayed: 'Relayed',
    duplicates: 'Duplicates', identities: 'Identities', openIncidents: 'Open reports',
  },
};

const t = (key) => (I18N[state.lang] && I18N[state.lang][key]) || key;
const $ = (id) => document.getElementById(id);

function applyLanguage() {
  document.documentElement.lang = state.lang;
  $('lang').textContent = state.lang === 'nl' ? 'EN' : 'NL';
  document.querySelectorAll('[data-i18n]').forEach((element) => {
    element.textContent = t(element.dataset.i18n);
  });
  render();
}

/* ---------------------------------------------------------------- helpers */

function timeAgo(seconds) {
  if (!seconds) return '—';
  const delta = Math.max(0, Date.now() / 1000 - seconds);
  if (delta < 60) return `${Math.round(delta)}s`;
  if (delta < 3600) return `${Math.round(delta / 60)}m`;
  if (delta < 86400) return `${Math.round(delta / 3600)}u`;
  return `${Math.round(delta / 86400)}d`;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function toast(text) {
  const element = $('toast');
  element.textContent = text;
  element.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { element.hidden = true; }, 3500);
}

/* Operator actions need a token. It is held in memory only for the session:
   persisting it in localStorage on a shared field laptop would be worse. */
let apiToken = null;
let apiRole = 'operator';

async function authorisedPost(path, body) {
  if (!apiToken) {
    apiToken = window.prompt('Gateway API token:') || '';
    if (!apiToken) return null;
  }
  const response = await fetch(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${apiToken}`,
      'X-REMP-Role': apiRole,
      'X-REMP-Actor': 'dashboard',
    },
    body: JSON.stringify(body || {}),
  });
  if (response.status === 401) { apiToken = null; toast('Token geweigerd'); return null; }
  if (!response.ok) { toast(`Fout ${response.status}`); return null; }
  return response.json();
}

/* ------------------------------------------------------------ rendering */

function priorityClass(priority) { return (priority || 'P4').toLowerCase(); }

function renderIncidents() {
  const container = $('incidents');
  const priorityFilter = $('f-priority').value;
  const statusFilter = $('f-status').value;
  const text = $('f-text').value.trim().toLowerCase();

  const rows = [...state.incidents.values()]
    .filter((incident) => !priorityFilter || incident.priority === priorityFilter)
    .filter((incident) => !statusFilter || incident.status === statusFilter)
    .filter((incident) => !text
      || (incident.summary || '').toLowerCase().includes(text)
      || (incident.incident_id || '').toLowerCase().includes(text)
      || (incident.reporter_id || '').toLowerCase().includes(text))
    .sort((a, b) => a.priority.localeCompare(b.priority) || b.updated_at - a.updated_at);

  $('incidents-empty').hidden = rows.length > 0;
  container.innerHTML = rows.map((incident) => `
    <article class="item ${priorityClass(incident.priority)}" role="listitem">
      <div class="prio ${priorityClass(incident.priority)}">${escapeHtml(incident.priority)}</div>
      <div class="body">
        <div class="title">${escapeHtml(incident.summary || '(geen omschrijving)')}</div>
        <div class="meta">
          <span>${escapeHtml(incident.category)}</span>
          <span>${escapeHtml(incident.status)}</span>
          <span class="mono">${escapeHtml(incident.incident_id)}</span>
          <span>${escapeHtml(incident.reporter_id)}</span>
          <span>${timeAgo(incident.updated_at)}</span>
          ${incident.latitude != null
            ? `<span>${incident.latitude.toFixed(5)}, ${incident.longitude.toFixed(5)}</span>` : ''}
        </div>
      </div>
      <div class="actions">
        <button class="ghost" data-ack="${escapeHtml(incident.incident_id)}">${t('ack')}</button>
        <button class="ghost" data-forward="${escapeHtml(incident.incident_id)}">${t('forward')}</button>
      </div>
    </article>`).join('');

  container.querySelectorAll('[data-ack]').forEach((button) => {
    button.onclick = async () => {
      const result = await authorisedPost(
        `/messages/${button.dataset.ack}/ack`,
        { note: 'bevestigd via dashboard', kind: 'ACKNOWLEDGED' });
      if (result) toast(`Bevestigd: ${button.dataset.ack}`);
    };
  });
  container.querySelectorAll('[data-forward]').forEach((button) => {
    button.onclick = async () => {
      const result = await authorisedPost(`/messages/${button.dataset.forward}/forward`);
      if (result) toast(`Doorgestuurd: ${button.dataset.forward}`);
    };
  });
}

function renderMessages() {
  $('messages').innerHTML = state.messages.slice(0, 60).map((message) => `
    <article class="item ${priorityClass(message.priority)}" role="listitem">
      <div class="prio ${priorityClass(message.priority)}">${escapeHtml(message.priority)}</div>
      <div class="body">
        <div class="title">${escapeHtml(message.text || message.message_type)}</div>
        <div class="meta">
          <span class="mono">${escapeHtml(message.message_id)}</span>
          <span>${escapeHtml(message.source_id)} &rarr; ${escapeHtml(message.destination_id)}</span>
          <span>${escapeHtml(message.transport || '—')}</span>
          <span>${escapeHtml(message.direction)}</span>
          <span>hop ${message.hop_count}</span>
          <span>${timeAgo(message.received_at)}</span>
        </div>
      </div>
      <div class="actions">
        <span class="badge ${message.verified ? 'verified' : 'unverified'}">
          ${message.verified ? t('verified') : t('unverified')}
        </span>
        ${message.enrolled ? `<span class="badge enrolled">${t('enrolled')}</span>` : ''}
        ${message.status ? `<span class="badge">${escapeHtml(message.status)}</span>` : ''}
      </div>
    </article>`).join('');
}

function renderStatus() {
  const status = state.status;
  if (!status) return;
  $('node-name').textContent = status.node_name || '';
  $('node-id').textContent = status.node_id || '';
  $('reach').textContent = status.best_reachability || '—';

  const anyUp = (status.transports || []).some((tr) => tr.status === 'CONNECTED');
  const anyDegraded = (status.transports || []).some((tr) => tr.status === 'DEGRADED');
  const dot = $('link-dot');
  dot.className = `dot ${anyUp ? 'online' : anyDegraded ? 'degraded' : ''}`;

  const warnings = status.warnings || [];
  $('warnings').hidden = warnings.length === 0;
  $('warnings').innerHTML = warnings.map((w) => `<p>⚠ ${escapeHtml(w)}</p>`).join('');

  const body = document.querySelector('#transports tbody');
  body.innerHTML = (status.transports || []).map((tr) => `
    <tr>
      <td class="mono">${escapeHtml(tr.kind)}</td>
      <td class="status-${escapeHtml(tr.status)}">${escapeHtml(tr.status)}</td>
      <td>${escapeHtml(tr.reachability)}</td>
      <td class="mono">${tr.mtu}</td>
      <td class="mono">${tr.peers}</td>
      <td class="mono">${Math.round((tr.success_ratio ?? 1) * 100)}%</td>
    </tr>`).join('');

  const outbox = status.outbox || {};
  const pipeline = status.pipeline || {};
  const statistics = status.statistics || {};
  $('netstats').innerHTML = [
    [t('uptime'), `${Math.round(status.uptime_seconds || 0)}s`],
    [t('queue'), `${outbox.pending ?? 0} / ${outbox.total ?? 0}`],
    ['P1 / P2 / P3 / P4', Object.values(outbox.by_priority || {}).join(' / ')],
    [t('received'), pipeline.received ?? 0],
    [t('accepted'), pipeline.accepted ?? 0],
    [t('relayed'), pipeline.relayed ?? 0],
    [t('duplicates'), pipeline['already seen this message id'] ?? 0],
    [t('identities'), status.known_identities ?? 0],
    [t('openIncidents'), statistics.incidents_open ?? 0],
  ].map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`).join('');

  const airlink = status.airlink || {};
  $('airlink-summary').textContent = airlink.summary || '';
  $('airlink-caps').innerHTML = (airlink.capabilities || []).map((capability) => `
    <li><strong>${escapeHtml(capability.capability)}</strong> —
    ${capability.publicly_implementable ? 'beschikbaar' : 'niet publiek implementeerbaar'}.
    <em>${escapeHtml(capability.substitute)}</em></li>`).join('');
}

function renderNodes() {
  document.querySelector('#nodes tbody').innerHTML = state.nodes.map((node) => `
    <tr>
      <td class="mono">${escapeHtml(node.node_id)}</td>
      <td>${escapeHtml(node.display_name || '—')}</td>
      <td>${timeAgo(node.last_seen)}</td>
      <td class="mono">${node.battery_percent != null ? `${node.battery_percent}%` : '—'}</td>
      <td class="mono">${node.rssi_dbm != null ? `${node.rssi_dbm}dBm` : ''} ${node.snr_db != null ? `${node.snr_db}dB` : ''}</td>
    </tr>`).join('');
}

/* A deliberately minimal map: an equirectangular projection of whatever
   positions we hold, auto-fitted. It is not a substitute for offline tiles -
   it is what is shown when no tile pack is installed, so the operator still
   sees relative geography instead of a blank panel. */
function renderMap() {
  const points = [...state.incidents.values()].filter((i) => i.latitude != null);
  const map = $('map');
  map.querySelectorAll('.pin, .self, .scale').forEach((element) => element.remove());
  if (points.length === 0) return;

  const lats = points.map((p) => p.latitude);
  const lons = points.map((p) => p.longitude);
  const pad = 0.002;
  const minLat = Math.min(...lats) - pad, maxLat = Math.max(...lats) + pad;
  const minLon = Math.min(...lons) - pad, maxLon = Math.max(...lons) + pad;
  const spanLat = Math.max(maxLat - minLat, 1e-6);
  const spanLon = Math.max(maxLon - minLon, 1e-6);

  for (const point of points) {
    const pin = document.createElement('div');
    pin.className = `pin ${priorityClass(point.priority)}`;
    pin.style.left = `${((point.longitude - minLon) / spanLon) * 100}%`;
    pin.style.top = `${(1 - (point.latitude - minLat) / spanLat) * 100}%`;
    pin.title = `${point.priority} ${point.category} — ${point.summary || ''}`;
    map.appendChild(pin);
  }
  const scale = document.createElement('div');
  scale.className = 'scale';
  const metres = Math.round(spanLat * 111000);
  scale.textContent = `${metres} m verticaal · ${points.length} posities`;
  map.appendChild(scale);
}

function render() {
  renderStatus();
  renderIncidents();
  renderMessages();
  renderNodes();
  renderMap();
}

/* ------------------------------------------------------------- transport */

function logEvent(event) {
  const log = $('events');
  const line = document.createElement('div');
  const when = new Date((event.at || Date.now() / 1000) * 1000).toLocaleTimeString();
  line.textContent = `${when}  ${event.type}  ${JSON.stringify(event.data).slice(0, 160)}`;
  log.prepend(line);
  while (log.childElementCount > 200) log.lastElementChild.remove();
}

function applySnapshot(data) {
  state.status = data.status;
  state.incidents = new Map((data.incidents || []).map((i) => [i.incident_id, i]));
  state.messages = data.messages || [];
  (data.recent_events || []).forEach(logEvent);
  refreshNodes();
  render();
}

function applyEvent(event) {
  switch (event.type) {
    case 'snapshot': applySnapshot(event.data); return;
    case 'ping': return;
    case 'incident.updated':
      state.incidents.set(event.data.incident.incident_id, event.data.incident);
      break;
    case 'message.received':
      if (event.data.message) state.messages.unshift(event.data.message);
      state.messages = state.messages.slice(0, 200);
      break;
    case 'transport.status':
    case 'outbox.tick':
      refreshStatus();
      break;
    default: break;
  }
  logEvent(event);
  render();
}

async function refreshStatus() {
  try {
    const response = await fetch('/network/status', { headers: { 'X-REMP-Role': 'operator' } });
    if (response.ok) { state.status = await response.json(); renderStatus(); }
  } catch { /* the socket handler already reports connectivity */ }
}

async function refreshNodes() {
  try {
    const response = await fetch('/nodes', { headers: { 'X-REMP-Role': 'operator' } });
    if (response.ok) { state.nodes = (await response.json()).nodes; renderNodes(); }
  } catch { /* ignored: nodes are supplementary */ }
}

function connect() {
  const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
  const socket = new WebSocket(`${protocol}://${location.host}/ws`);
  state.socket = socket;

  socket.onopen = () => {
    state.reconnectDelay = 1000;
    $('link-dot').classList.add('online');
  };
  socket.onmessage = (message) => {
    try { applyEvent(JSON.parse(message.data)); }
    catch (error) { console.warn('bad event', error); }
  };
  socket.onclose = () => {
    // Never leave a stale screen looking live.
    $('link-dot').className = 'dot';
    $('reach').textContent = t('offline');
    setTimeout(connect, state.reconnectDelay);
    state.reconnectDelay = Math.min(state.reconnectDelay * 2, 30000);
  };
  socket.onerror = () => socket.close();
}

/* ------------------------------------------------------------------ init */

$('lang').onclick = () => {
  state.lang = state.lang === 'nl' ? 'en' : 'nl';
  localStorage.setItem('remp.lang', state.lang);
  applyLanguage();
};
$('contrast').onclick = () => {
  const high = document.documentElement.dataset.contrast === 'high';
  document.documentElement.dataset.contrast = high ? 'normal' : 'high';
  localStorage.setItem('remp.contrast', high ? 'normal' : 'high');
};
['f-priority', 'f-status', 'f-text'].forEach((id) => {
  $(id).addEventListener('input', renderIncidents);
});

document.documentElement.dataset.contrast = localStorage.getItem('remp.contrast') || 'normal';
setInterval(() => { $('clock').textContent = new Date().toLocaleTimeString(); }, 1000);
setInterval(refreshNodes, 20000);
setInterval(refreshStatus, 15000);

applyLanguage();
connect();
