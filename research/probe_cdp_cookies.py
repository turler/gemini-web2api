"""Read-only probe: Google cookies from Brave over CDP -> Gemini Web app page (+ optional one prompt). Prints names/booleans, never cookie values. Usage: python probe_cdp_cookies.py <N> [--noq]"""
import asyncio, json, re, sys, time, urllib.request, urllib.parse, uuid, hashlib, websockets, httpx
N = sys.argv[1] if len(sys.argv) > 1 else "4"
async def cookies():
    v = json.load(urllib.request.urlopen("http://127.0.0.1:19222/json/version"))
    async with websockets.connect(v["webSocketDebuggerUrl"], max_size=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        while True:
            r = json.loads(await ws.recv())
            if r.get("id") == 1: return r["result"]["cookies"]
cs = asyncio.run(cookies())
g = [c for c in cs if c["domain"].endswith("google.com")]
names = sorted({c["name"] for c in g})
print("google cookies:", len(g), "| key present:", {k: (k in names) for k in ["__Secure-1PSID","__Secure-1PSIDTS","SAPISID","__Secure-1PAPISID","SID"]})
# build cookie header for gemini.google.com (domain .google.com or gemini.google.com)
jar = {}
for c in g:
    if c["domain"] in (".google.com", "google.com", "gemini.google.com", ".gemini.google.com"):
        jar[c["name"]] = c["value"]
hdr = "; ".join(f"{k}={v}" for k, v in jar.items())
cli = httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0 Safari/537.36", "Cookie": hdr})
t = time.time(); r = cli.get(f"https://gemini.google.com/u/{N}/app?hl=en")
html = r.text
at = re.search(r'"SNlM0e":"([^"]+)"', html); bl = re.search(r'"cfb2h":"([^"]+)"', html)
em = re.findall(r'[\w.+-]+@gmail\.com', html)
print("app page:", r.status_code, "final:", str(r.url)[:60], f"{time.time()-t:.1f}s", "| xsrf:", bool(at), "| bl:", bl.group(1) if bl else None, "| emails:", sorted(set(em))[:3])
print("set-cookie names:", sorted({k for k in r.headers.get_list("set-cookie") and [h.split("=",1)[0] for h in r.headers.get_list("set-cookie")]}))
if not (at and bl) or "--noq" in sys.argv: sys.exit(0)
inner = [None]*102
inner[0] = ["Reply with exactly: pong", 0, None, None, None, None, 0]
inner[1] = ["en"]; inner[2] = ["","","",None,None,None,None,None,None,""]; inner[6]=[0]; inner[7]=1; inner[10]=1; inner[11]=0
inner[17]=[[4]]; inner[18]=0; inner[27]=1; inner[30]=[4]; inner[41]=[1]; inner[45]=1; inner[53]=0; inner[59]=str(uuid.uuid4()); inner[61]=[]; inner[68]=1; inner[79]=1
body = urllib.parse.urlencode({"f.req": json.dumps([None, json.dumps(inner)]), "at": at.group(1)})
url = f"https://gemini.google.com/u/{N}/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl={bl.group(1)}&hl=en&_reqid={int(time.time())%1000000}&rt=c"
h = {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "Origin": "https://gemini.google.com", "Referer": f"https://gemini.google.com/u/{N}/app", "X-Same-Domain": "1", "X-Goog-AuthUser": N}
t = time.time(); r = cli.post(url, content=body, headers=h)
txt = r.text
print("StreamGenerate:", r.status_code, f"{time.time()-t:.1f}s", "len", len(txt), "| pong:", "pong" in txt.lower(), "| BardErrorInfo:", re.findall(r'BardErrorInfo\s*\[(\d+)\]', txt)[:2])
