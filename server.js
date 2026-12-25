'use strict';
process.noDeprecation = true; // goproh4 uses the old Buffer constructor
const http = require('http');
const fs = require('fs');
const path = require('path');
const { spawn, spawnSync, execFile } = require('child_process');
const { WebSocketServer } = require('ws');
const GoPro = require('goproh4');
const { version } = require('./package.json');

const IP = process.env.GOPRO_IP || '10.5.5.9';
const PORT = Number(process.env.PORT || 8082);
const WIDTH = 848, HEIGHT = 480;
const DROP_MS = 2500;      // no video for this long counts as a drop
const RETRY_MS = 6000;     // wait between restart attempts
GoPro.maxRetries = 2;

if (spawnSync('ffmpeg', ['-version']).error) {
  console.error('FFmpeg is missing. Install it with: brew install ffmpeg');
  process.exit(1);
}

const cam = new GoPro.Camera({ ip: IP });
const state = { version, camera: false, video: false, recording: false, battery: null,
  drops: 0, longestGap: 0, kbps: 0, since: null, error: null, log: [] };
let ffmpeg = null, lastData = 0, dropStart = 0, lastRestart = 0, attempts = 0, bytes = 0, restarting = false, closing = false;

function log(text) {
  state.log.unshift({ t: Date.now(), text });
  state.log.length = Math.min(state.log.length, 50);
  console.log(new Date().toLocaleTimeString(), text);
}

function rawGet(p) {
  return new Promise((ok, no) => require('request').get('http://' + IP + p,
    (e, r) => (e || r.statusCode !== 200) ? no(e || new Error('Camera answered ' + r.statusCode)) : ok()));
}

function startFfmpeg() {
  const old = ffmpeg;
  const run = () => {
    if (closing) return;
    const p = ffmpeg = spawn('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-nostdin',
      '-fflags', 'nobuffer', '-flags', 'low_delay', '-probesize', '65536', '-analyzeduration', '500000',
      '-f', 'mpegts', '-i', 'udp://0.0.0.0:8554?reuse=1&overrun_nonfatal=1&fifo_size=50000',
      '-map', '0:v:0', '-an',
      '-vf', `scale=${WIDTH}:${HEIGHT}:force_original_aspect_ratio=decrease,pad=${WIDTH}:${HEIGHT}:(ow-iw)/2:(oh-ih)/2`,
      '-c:v', 'mpeg1video', '-b:v', '2500k', '-bf', '0', '-g', '15', '-r', '30',
      '-f', 'mpeg1video', '-flush_packets', '1', 'pipe:1'], { stdio: ['ignore', 'pipe', 'pipe'] });
    p.stdout.on('data', onVideo);
    p.stderr.on('data', (d) => { state.error = String(d).trim().split('\n').pop().slice(0, 200); });
    p.on('exit', () => { if (ffmpeg === p) ffmpeg = null; });
  };
  if (old && old.exitCode === null) { ffmpeg = null; old.once('exit', run); old.kill('SIGKILL'); } else run();
}

function onVideo(data) {
  const now = Date.now();
  lastData = now; bytes += data.length;
  if (!state.video) {
    state.video = true; state.error = null; attempts = 0;
    if (dropStart) {
      const gap = (now - dropStart) / 1000;
      state.longestGap = Math.max(state.longestGap, gap);
      log(`Video back after ${gap.toFixed(1)} s`);
      dropStart = 0;
    } else log('Video started');
    state.since = now;
  }
  for (const c of wss.clients) {
    // Skip data for a tab that cannot keep up, so the picture never lags behind.
    if (c.readyState === 1 && c.bufferedAmount < 1000000) c.send(data);
  }
}

async function restart() {
  if (restarting || closing) return;
  restarting = true; lastRestart = Date.now(); attempts++;
  try {
    startFfmpeg();
    await cam.restartStream(); // goproh4: restart command + keep-alive
    // Newer firmware wants the proto_v2 form, so alternate if the first one gives no video.
    if (attempts % 2 === 0) await rawGet('/gp/gpControl/execute?p1=gpStream&a1=proto_v2&c1=restart');
  } catch (e) { state.error = 'Cannot start the stream: ' + (e && e.message || e); }
  restarting = false;
}

setInterval(() => {
  state.kbps = Math.round(bytes * 8 / 1000); bytes = 0;
  const now = Date.now();
  if (state.video && now - lastData > DROP_MS) {
    state.video = false; state.drops++; dropStart = lastData; state.since = null;
    log('Video dropped, reconnecting');
    restart();
  } else if (!state.video && now - lastRestart > RETRY_MS) restart();
}, 1000);

let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const s = await cam.status();
    if (!state.camera) log('Camera connected');
    state.camera = true;
    state.recording = !!s.status[GoPro.Status.EncodingActive];
    state.battery = s.status[GoPro.Status.InternalBatteryLevel];
  } catch (e) {
    if (state.camera) log('Camera stopped answering');
    state.camera = false; state.recording = false;
  }
  polling = false;
}
setInterval(poll, 2000);

const files = { '/': ['index.html', 'text/html; charset=utf-8'], '/jsmpg.js': ['jsmpg.js', 'text/javascript'] };
const hosts = [`localhost:${PORT}`, `127.0.0.1:${PORT}`];
const actions = {
  start: async () => { await cam.start(); log('Recording started'); },
  stop: async () => { await cam.stop(); log('Recording stopped'); },
  reconnect: async () => { log('Manual reconnect'); state.video = false; attempts = 0; await restart(); }
};

const server = http.createServer(async (req, res) => {
  const json = (code, o) => { res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' }); res.end(JSON.stringify(o)); };
  if (!hosts.includes(req.headers.host)) return json(403, { error: 'Local use only' });
  if (req.method === 'GET' && files[req.url]) {
    res.writeHead(200, { 'Content-Type': files[req.url][1] });
    return fs.createReadStream(path.join(__dirname, 'client', files[req.url][0])).pipe(res);
  }
  if (req.method === 'GET' && req.url === '/state') return json(200, state);
  const m = /^\/do\/(\w+)$/.exec(req.url);
  if (req.method === 'POST' && m && Object.hasOwn(actions, m[1]) && req.headers['x-gopro-live']) {
    try { await actions[m[1]](); await poll(); return json(200, state); }
    catch (e) { return json(502, { error: 'The camera did not accept that: ' + (e && e.message || e) }); }
  }
  json(404, { error: 'Not found' });
});

const wss = new WebSocketServer({ server, verifyClient: ({ req }) =>
  hosts.includes(req.headers.host) && hosts.some((h) => req.headers.origin === 'http://' + h) });
wss.on('connection', (c) => {
  const h = Buffer.alloc(8); h.write('jsmp'); h.writeUInt16BE(WIDTH, 4); h.writeUInt16BE(HEIGHT, 6);
  c.send(h);
  c.on('error', () => {});
});
wss.on('error', () => {});
server.on('error', (e) => {
  console.error(e.code === 'EADDRINUSE' ? `Port ${PORT} is busy. Is GoPro Live already running?` : e.message);
  process.exit(1);
});
server.listen(PORT, '127.0.0.1', () => {
  const url = `http://localhost:${PORT}`;
  console.log(`GoPro Live v${version}: ${url}  (Ctrl+C to quit)`);
  if (process.platform === 'darwin' && !process.env.NO_OPEN) execFile('open', [url], () => {});
  poll(); restart();
});
function quit() { closing = true; if (ffmpeg) ffmpeg.kill('SIGKILL'); process.exit(0); }
process.on('SIGINT', quit); process.on('SIGTERM', quit);
