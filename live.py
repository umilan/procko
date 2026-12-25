#!/usr/bin/env python3
"""GoPro Live for iPhone: live view for GoPro Session cameras inside a-Shell.

Run it with:  python3 live.py
Standard library only. The server listens on the phone itself (127.0.0.1).
"""
import collections, json, os, platform, queue, socket, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.3.0"
CAM = os.environ.get("GOPRO_IP", "10.5.5.9")
PORT = int(os.environ.get("PORT", "8083"))
URL = "http://127.0.0.1:%d/" % PORT
DROP, RETRY = 2.5, 6.0  # seconds without video = a drop; seconds between restarts

state = dict(version=VERSION, python=platform.python_version(), system=sys.platform, camera=False,
             recording=False, battery=None, video=False, kbps=0, packets=0, drops=0,
             longestGap=0.0, stable=0, error=None, log=[])
clients, lock = set(), threading.Lock()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
kick = threading.Event()


def log(text):
    state["log"] = ([time.strftime("%H:%M:%S") + "  " + text] + state["log"])[:30]
    print(state["log"][0], flush=True)


def camera(path):
    with opener.open("http://" + CAM + path, timeout=3) as r:
        return r.read()


# ---------- Normal player fallback: cut the stream into short HLS pieces ----------
class Hls:
    def __init__(self):
        self.wanted = 0
        self.reset()
        self.seq, self.parts = 0, collections.deque(maxlen=6)

    def reset(self):
        self.pat = self.pmt = None
        self.pmt_pid = self.vid = None
        self.cur, self.t0, self.broken = None, 0, True

    def feed(self, data):
        for i in range(0, len(data) - 187, 188):
            p = data[i:i + 188]
            if p[0] != 0x47:
                continue
            pid, start = (p[1] & 31) << 8 | p[2], p[1] & 64
            off = 4 + (1 + p[4] if p[3] & 32 else 0)
            if pid == 0 and start and off < 170:
                self.pat, q = p, off + 1 + p[off]
                if q + 12 <= 188:
                    self.pmt_pid = (p[q + 10] & 31) << 8 | p[q + 11]
            elif pid == self.pmt_pid and start and off < 170:
                self.pmt, q = p, off + 1 + p[off]
                end = min(188, q + 3 + ((p[q + 1] & 15) << 8 | p[q + 2]) - 4)
                k = q + 12 + ((p[q + 10] & 15) << 8 | p[q + 11])
                while k + 5 <= end:
                    if p[k] == 0x1B:
                        self.vid = (p[k + 1] & 31) << 8 | p[k + 2]
                    k += 5 + ((p[k + 3] & 15) << 8 | p[k + 4])
            elif pid == self.vid and start and self.pat and self.pmt and self.key(p[off:]):
                now = time.time()
                if self.cur is None or now - self.t0 >= 0.9:
                    if self.cur:
                        self.parts.append((self.seq, now - self.t0, bytes(self.cur), self.broken))
                        self.seq, self.broken = self.seq + 1, False
                    self.cur, self.t0 = bytearray(self.pat + self.pmt), now
            if self.cur is not None and pid not in (0, self.pmt_pid):
                self.cur += p

    @staticmethod
    def key(b):
        k = b.find(b"\0\0\1", 9 + b[8] if len(b) > 8 else 0)
        while 0 <= k < len(b) - 3:
            if b[k + 3] & 31 in (5, 7):
                return True
            k = b.find(b"\0\0\1", k + 3)
        return False

    def playlist(self):
        parts = list(self.parts)
        if len(parts) < 2:
            return None
        out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % max(1, round(max(p[1] for p in parts) + .5)),
               "#EXT-X-MEDIA-SEQUENCE:%d" % parts[0][0]]
        for seq, dur, _, broken in parts:
            if broken:
                out.append("#EXT-X-DISCONTINUITY")
            out += ["#EXTINF:%.3f," % dur, "seg%d.ts" % seq]
        return "\n".join(out) + "\n"


hls = Hls()


# ---------- Camera side ----------
def open_udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    except OSError:
        pass
    s.bind(("", 8554))
    s.settimeout(.5)
    return s


def receiver():
    sock = None
    last = started = drop = 0
    beat = tick = 0
    size = count = 0
    while True:
        now = time.time()
        try:
            if sock is None:
                sock = open_udp()
            if now - beat > 2:
                beat = now
                sock.sendto(b"_GPHD_:0:0:2:0.000000\n", (CAM, 8554))
            data, addr = sock.recvfrom(65536)
            if addr[0] in (CAM, "127.0.0.1") and data[:1] == b"\x47":
                now = last = time.time()
                size += len(data)
                count += 1
                if not state["video"]:
                    state["video"], state["error"], started = True, None, now
                    if drop:
                        gap = now - drop
                        state["longestGap"] = max(state["longestGap"], round(gap, 1))
                        log("Video back after %.1f s" % gap)
                        drop = 0
                    else:
                        log("Video arriving")
                with lock:
                    for q in clients:
                        try:
                            q.put_nowait(data)
                        except queue.Full:  # slow page: throw the backlog away, stay live
                            with q.mutex:
                                q.queue.clear()
                if now < hls.wanted:
                    hls.feed(data)
        except socket.timeout:
            pass
        except OSError as e:  # Wi-Fi gone, or iOS closed the socket while the app was paused
            state["error"] = "Network: %s" % e
            if sock:
                sock.close()
            sock = None
            time.sleep(1)
        now = time.time()
        if now - tick >= 1:
            state["kbps"] = round(size * 8 / 1000 / (now - tick)) if tick else 0
            state["packets"] += count
            size = count = 0
            tick = now
            state["stable"] = int(now - started) if state["video"] else 0
        if state["video"] and now - last > DROP:
            state["video"], drop = False, last
            state["drops"] += 1
            hls.reset()
            log("Video dropped, reconnecting")
            kick.set()


def controller():
    tries = 0
    while True:
        try:
            s = json.loads(camera("/gp/gpControl/status"))["status"]
            if not state["camera"]:
                log("Camera connected")
            state.update(camera=True, recording=bool(s.get("10")), battery=s.get("2"))
        except Exception as e:
            if state["camera"]:
                log("Camera stopped answering")
            state.update(camera=False, recording=False)
            if not state["video"]:
                state["error"] = "Camera: %s" % e
        if state["camera"] and not state["video"]:
            # Newer firmware wants proto_v2; alternate with the older form if it gives no video.
            form = "a1=proto_v2&" if tries % 2 == 0 else ""
            tries += 1
            try:
                camera("/gp/gpControl/execute?p1=gpStream&" + form + "c1=restart")
            except Exception as e:
                state["error"] = "Stream start: %s" % e
            end = time.time() + RETRY
            while time.time() < end and not state["video"]:
                time.sleep(.2)
        elif state["video"]:
            tries = 0
        kick.wait(2)
        kick.clear()


# ---------- Page side ----------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body, kind="application/json"):
        body = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def ok_host(self):
        if self.headers.get("Host") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT):
            return True
        self.reply(403, "{}")

    def do_GET(self):
        if not self.ok_host():
            return
        path = self.path.split("?")[0]
        if path == "/":
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        if path == "/state":
            return self.reply(200, json.dumps(state))
        if path == "/live.m3u8":
            hls.wanted = time.time() + 10
            text = hls.playlist()
            return self.reply(200, text, "application/vnd.apple.mpegurl") if text else self.reply(404, "{}")
        if path.startswith("/seg"):
            hls.wanted = time.time() + 10
            for seq, _, data, _ in list(hls.parts):
                if path == "/seg%d.ts" % seq:
                    return self.reply(200, data, "video/mp2t")
        if path == "/ts":
            return self.stream()
        self.reply(404, "{}")

    def stream(self):
        q = queue.Queue(400)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        with lock:
            clients.add(q)
        try:
            while True:
                try:
                    self.wfile.write(q.get(timeout=2))
                except queue.Empty:  # an empty TS packet shows whether the page is still there
                    self.wfile.write(b"\x47\x1f\xff\x10" + b"\xff" * 184)
        except OSError:
            pass
        finally:
            with lock:
                clients.discard(q)

    def do_POST(self):
        if not self.ok_host():
            return
        if self.headers.get("X-GoPro-Live") and self.path in ("/start", "/stop"):
            on = self.path == "/start"
            try:
                camera("/gp/gpControl/command/shutter?p=%d" % on)
                log("Recording started" if on else "Recording stopped")
                time.sleep(.3)
                kick.set()
                return self.reply(200, "{}")
            except Exception as e:
                return self.reply(502, json.dumps({"error": "The camera did not accept that: %s" % e}))
        self.reply(404, "{}")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>GoPro Live</title>
<style>
:root{--bg:#14171a;--panel:#1e2327;--panel-hover:#2a3036;--panel-active:#353d44;--text:#eef1f3;--muted:#a5b0b7;--line:#38414a;--ok:#5fd08a;--bad:#ff8a70;--rec:#c93636;--rec-hover:#d94848;--rec-active:#a82b2b;--shade:rgb(0 0 0/.72);--border:2px solid var(--line)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/24px system-ui,sans-serif}
main{max-width:960px;margin:0 auto;padding:max(16px,env(safe-area-inset-top)) max(16px,env(safe-area-inset-right)) max(16px,env(safe-area-inset-bottom)) max(16px,env(safe-area-inset-left))}
.view{position:relative;aspect-ratio:16/9;background:#000;border-radius:8px;overflow:hidden}
canvas,video{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
#wait{position:absolute;inset:0;margin:0;padding:24px;display:grid;place-content:center;text-align:center;background:var(--shade)}
[hidden]{display:none!important}
.bar{display:flex;gap:8px;margin:16px 0}
button{flex:1;min-height:48px;padding:8px 16px;border:var(--border);border-radius:8px;background:var(--panel);color:var(--text);font:inherit;font-weight:600;cursor:pointer;touch-action:manipulation}
button:hover{background:var(--panel-hover)}button:active{background:var(--panel-active)}
button:focus-visible{outline:2px solid var(--text);outline-offset:2px}
button:disabled{opacity:.48;cursor:not-allowed}
#rec{background:var(--rec);border-color:var(--rec)}#rec:hover{background:var(--rec-hover)}#rec:active{background:var(--rec-active)}
#msg{margin:0 0 16px;color:var(--bad)}#msg:empty{display:none}
dl{display:grid;grid-template-columns:auto 1fr;gap:8px 24px;margin:0;padding:16px 0;border-block:var(--border)}
dt{color:var(--muted)}dd{margin:0;text-align:right;font-variant-numeric:tabular-nums}
.ok{color:var(--ok)}.bad{color:var(--bad)}
textarea{width:100%;height:160px;margin-top:16px;padding:8px;border:var(--border);border-radius:8px;background:var(--panel);color:var(--text);font:16px/24px ui-monospace,monospace}
footer{margin-top:16px;color:var(--muted);font-size:14px}
@media(orientation:landscape) and (max-height:480px){main{max-width:calc((100dvh - 96px)*16/9 + 32px)}.bar{margin:8px 0}}
</style></head><body><main>
<div class="view"><canvas id="c"></canvas><video id="v" muted playsinline autoplay hidden></video><p id="wait">Connecting to the camera</p></div>
<div class="bar"><button id="rec" disabled>Start recording</button><button id="rep">Copy report</button></div>
<p id="msg" role="alert"></p>
<dl><dt>Camera</dt><dd id="cam">–</dd><dt>Video data</dt><dd id="data">–</dd><dt>Picture</dt><dd id="pic">–</dd><dt>Drops</dt><dd id="drops">0</dd><dt>Longest gap</dt><dd id="gap">0 s</dd></dl>
<textarea id="out" readonly hidden aria-label="Report"></textarea>
<footer>GoPro Live <span id="ver"></span></footer>
</main><script>
const $=id=>document.getElementById(id),canvas=$('c'),video=$('v'),g=canvas.getContext('2d');
let s=null,mode='',why='',frames=0,shown=0,fps=0,codec='',fails=0,busy=false,lost=false;

// ---- MPEG-TS to H.264 pictures ----
class Demux{
  constructor(onAu){this.onAu=onAu;this.rest=new Uint8Array(0);this.pmt=-1;this.vid=-1;this.pes=null;this.cc=-1}
  push(d){
    if(this.rest.length){const n=new Uint8Array(this.rest.length+d.length);n.set(this.rest);n.set(d,this.rest.length);d=n}
    let i=0;
    while(i+188<=d.length){
      if(d[i]!==0x47||(i+188<d.length&&d[i+188]!==0x47)){i++;continue}
      this.packet(d.subarray(i,i+188));i+=188;
    }
    this.rest=d.slice(i);
  }
  packet(p){
    const pid=(p[1]&31)<<8|p[2],start=p[1]&64;let o=4;
    if(p[3]&32)o+=1+p[4];
    if(!(p[3]&16)||o>=188)return;
    if(pid===0&&start){const q=o+1+p[o];if(q+12<=188)this.pmt=(p[q+10]&31)<<8|p[q+11]}
    else if(pid===this.pmt&&start){
      const q=o+1+p[o],end=Math.min(188,q+3+((p[q+1]&15)<<8|p[q+2])-4);
      for(let k=q+12+((p[q+10]&15)<<8|p[q+11]);k+5<=end;k+=5+((p[k+3]&15)<<8|p[k+4]))if(p[k]===0x1b)this.vid=(p[k+1]&31)<<8|p[k+2];
    }else if(pid===this.vid){
      const cc=p[3]&15,gap=this.cc>=0&&cc!==((this.cc+1)&15)&&cc!==this.cc;this.cc=cc;
      if(start){this.flush();this.pes=[];this.bad=false}
      if(gap){if(start)this.gap=true;else this.bad=true}
      if(this.pes)this.pes.push(p.slice(o));
    }
  }
  flush(){
    if(!this.pes||!this.pes.length)return;
    const n=this.pes.reduce((a,b)=>a+b.length,0),b=new Uint8Array(n);let o=0;
    for(const x of this.pes){b.set(x,o);o+=x.length}
    if(n<10||b[0]||b[1]||b[2]!==1)return;
    const lost=this.bad||this.gap;this.gap=false;
    this.onAu(b.subarray(9+b[8]),lost);
  }
}
function nals(b){
  const at=[];for(let i=0;i+3<b.length;i++)if(!b[i]&&!b[i+1]&&b[i+2]===1){at.push(i+3);i+=2}
  return at.map((a,k)=>{let e=k+1<at.length?at[k+1]-3:b.length;while(e>a&&!b[e-1])e--;return b.subarray(a,e)}).filter(n=>n.length);
}
function avcc(sps,pps){
  const d=new Uint8Array(11+sps.length+pps.length);
  d.set([1,sps[1],sps[2],sps[3],255,225,sps.length>>8,sps.length&255]);d.set(sps,8);
  d.set([1,pps.length>>8,pps.length&255],8+sps.length);d.set(pps,11+sps.length);return d;
}

// ---- Fast path: WebCodecs ----
let dec=null,sps=null,pps=null,cfg='',needKey=true,ts=0;
function paint(f){
  if(canvas.width!==f.displayWidth||canvas.height!==f.displayHeight){canvas.width=f.displayWidth;canvas.height=f.displayHeight}
  g.drawImage(f,0,0,canvas.width,canvas.height);f.close();frames++;fails=0;
}
function decoderFailed(e){why=String(e&&e.message||e);dec=null;cfg='';needKey=true;if(++fails>=3)useHls()}
function onAu(b,lost){
  if(mode!=='fast')return;
  const ns=nals(b);let key=false;
  for(const n of ns){const t=n[0]&31;if(t===7)sps=n.slice();else if(t===8)pps=n.slice();else if(t===5)key=true}
  if(lost)needKey=true;
  if(!sps||!pps||(needKey&&!key))return;
  try{
    const id=sps.join()+'|'+pps.join();
    if(!dec||dec.state==='closed'||(id!==cfg&&key)){
      if(dec&&dec.state!=='closed')dec.close();
      codec='avc1.'+[...sps.subarray(1,4)].map(x=>x.toString(16).padStart(2,'0')).join('');
      dec=new VideoDecoder({output:paint,error:decoderFailed});
      dec.configure({codec,description:avcc(sps,pps),optimizeForLatency:true});cfg=id;
    }
    if(dec.decodeQueueSize>12&&!key){needKey=true;return}
    const v=ns.filter(n=>{const t=n[0]&31;return t>=1&&t<=6}),out=new Uint8Array(v.reduce((a,n)=>a+4+n.length,0));let o=0;
    for(const n of v){out.set([n.length>>>24,n.length>>16&255,n.length>>8&255,n.length&255],o);out.set(n,o+4);o+=4+n.length}
    if(!o)return;
    needKey=false;window.lastAu=out;
    dec.decode(new EncodedVideoChunk({type:key?'key':'delta',timestamp:ts+=33333,data:out}));
  }catch(e){decoderFailed(e)}
}
async function fast(){
  mode='fast';
  while(mode==='fast'){
    try{
      const r=(await fetch('ts')).body.getReader(),d=new Demux(onAu);needKey=true;
      for(;;){const{done,value}=await r.read();if(done)break;if(mode!=='fast'){r.cancel();return}d.push(value)}
    }catch(e){}
    await new Promise(r=>setTimeout(r,1000));
  }
}

// ---- Fallback: the normal video player, a few seconds behind ----
let hlsOk=0;
function useHls(){
  if(mode==='player'||mode==='none')return;
  if(!video.canPlayType('application/vnd.apple.mpegurl')){mode='none';return}
  mode='player';canvas.hidden=true;video.hidden=false;load();
}
async function load(){
  for(;;){try{if((await fetch('live.m3u8')).ok)break}catch(e){}await new Promise(r=>setTimeout(r,500))}
  video.src='live.m3u8?'+Date.now();video.play().catch(e=>{why='Player: '+e.message});
}
video.ontimeupdate=()=>{frames++;hlsOk=Date.now();if(video.seekable.length){const e=video.seekable.end(video.seekable.length-1);if(e-video.currentTime>6)video.currentTime=e-2}};
video.onerror=()=>{why='Player: '+(video.error&&(video.error.message||'code '+video.error.code));setTimeout(load,2000)};
setInterval(()=>{if(mode==='player'&&s&&s.video&&hlsOk&&Date.now()-hlsOk>8000){hlsOk=Date.now();load()}},2000);

async function begin(){
  const want=new URLSearchParams(location.search).get('mode');
  if(want==='player'){why='chosen';return useHls()}
  if(!('VideoDecoder'in window)){why=isSecureContext?'no VideoDecoder':'page is not a secure context';return useHls()}
  fast();
}
begin();
if(navigator.wakeLock){const w=()=>document.visibilityState==='visible'&&navigator.wakeLock.request('screen').catch(()=>{});w();document.addEventListener('visibilitychange',w)}

const names={fast:'Live',player:'Normal player, delayed',none:'Not supported here'},bat={0:'empty',1:'low',2:'half',3:'full',4:'charging'};
function put(id,text,ok){$(id).textContent=text;$(id).className=ok===undefined?'':ok?'ok':'bad'}
function show(){
  const pic=shown>0;
  put('cam',s.camera?'Connected'+(bat[s.battery]?', battery '+bat[s.battery]:''):'Not found',s.camera);
  put('data',s.video?s.kbps+' kbit/s':'None',s.video);
  put('pic',mode==='none'?names.none:pic?names[mode]+(mode==='fast'?', '+fps+' fps':''):'None yet',pic);
  put('drops',s.drops);put('gap',s.longestGap+' s');$('ver').textContent='v'+s.version;
  $('rec').disabled=busy||!s.camera;$('rec').textContent=s.recording?'Stop recording':'Start recording';
  $('wait').hidden=s.video&&pic;
  $('wait').textContent=!s.camera?'No camera. Join its Wi-Fi in Settings and wake it up.':!s.video?'Camera found, waiting for video':mode==='none'?'Video arrives, but this browser cannot show it. Copy the report.':'Video arrives, waiting for a picture';
}
async function tick(){
  fps=frames-shown0;shown0=frames;shown=s&&s.video?Math.max(fps,mode==='player'&&Date.now()-hlsOk<4000?1:0):0;
  try{s=await(await fetch('state')).json();lost=false;show()}
  catch(e){lost=true;$('wait').hidden=false;$('wait').textContent='GoPro Live stopped. Go back to the terminal and run python3 live.py again.';$('rec').disabled=true}
}
let shown0=0;setInterval(tick,1000);tick();
$('rec').onclick=async()=>{
  busy=true;$('rec').disabled=true;$('msg').textContent='';
  try{const r=await fetch(s.recording?'stop':'start',{method:'POST',headers:{'X-GoPro-Live':'1'}});if(!r.ok)throw Error((await r.json()).error);await new Promise(r=>setTimeout(r,700))}
  catch(e){$('msg').textContent=e.message}
  busy=false;tick();
};
$('rep').onclick=async()=>{
  const t=JSON.stringify({...s,mode,why,codec,fps,frames,secure:isSecureContext,decoder:'VideoDecoder'in window,size:canvas.width+'x'+canvas.height,browser:navigator.userAgent},null,1);
  $('out').value=t;
  try{await navigator.clipboard.writeText(t);$('rep').textContent='Copied'}
  catch(e){$('out').hidden=false;$('out').focus();$('out').select();$('rep').textContent=document.execCommand('copy')?'Copied':'Copy the text below'}
  setTimeout(()=>$('rep').textContent='Copy report',2500);
};
</script></body></html>
"""


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, address):
        if not isinstance(sys.exc_info()[1], OSError):  # a closed page is not an error
            super().handle_error(request, address)


def main():
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError as e:
        sys.exit("Cannot start on port %d (%s). Close a-Shell fully, open it and try again." % (PORT, e))
    print("GoPro Live v%s  %s" % (VERSION, URL))
    print("Press Ctrl+C to stop.\n")
    for job in (receiver, controller, server.serve_forever):
        threading.Thread(target=job, daemon=True).start()
    if not os.environ.get("NO_OPEN"):
        time.sleep(.5)
        # a-Shell's own browser keeps the app in front, so iOS does not pause this program.
        code = os.system("internalbrowser " + URL)
        if code:
            print("The page did not open by itself (code %s)." % code)
            print("Stop with Ctrl+C, then run:  python3 live.py &")
            print("and then:  internalbrowser " + URL)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopped")


if __name__ == "__main__":
    main()
