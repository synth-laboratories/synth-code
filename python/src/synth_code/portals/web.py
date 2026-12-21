"""Single-reader loopback server. Expose one mount and its typed controls."""

import json
import secrets
from contextlib import closing
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore

from .stream import updates

STYLE = """<meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:light dark;font:16px/1.55 system-ui;--accent:light-dark(#324ba8,#afc3ff)}
body{max-width:56rem;margin:auto;padding:3vw}h1{font-size:1.65rem;letter-spacing:-.035em}
nav{display:flex;flex-wrap:wrap;gap:.35rem}button{font:inherit;font-size:.9rem;color:inherit;
border:1px solid #8886;background:none;border-radius:.4rem;padding:.35rem .7rem;cursor:pointer}
button[aria-current=true]{color:var(--accent);background:#758cff19;border-color:currentColor}
article{border-top:1px solid #8885;padding:.5rem 0 1rem;overflow:auto}h3{font-size:1rem;margin:.6rem 0}
svg{display:block;width:100%;max-width:34rem;margin:auto;color:var(--accent)}
small{opacity:.8}td,th{padding:.35rem .8rem;border-bottom:1px solid #8884;text-align:left}
strong{font-size:1.6rem}code{white-space:pre-wrap}p,code,h1{overflow-wrap:anywhere}
@media(min-width:700px){body{padding:1rem 2rem}h1,h2,p{margin:.4rem 0}h1{font-size:1.35rem}h2{font-size:1.15rem}article{padding:.3rem 0}svg{max-width:23rem}h3{margin:.25rem 0}nav{margin-bottom:.6rem}}
input[type=range]{width:min(32rem,80%);accent-color:var(--accent);vertical-align:middle}
input,select{font:inherit;max-width:100%}select{margin:0 .5rem}
</style>"""


def graph(block):
    arrow = " → " if block["directed"] else " — "
    nodes = block["nodes"]
    points = [(40 + n["x"] * 4, 28 + n["y"] * 1.6) for n in nodes]
    labels = [escape(n["name"]) for n in nodes]
    text = ", ".join(labels[a] + arrow + labels[b] for a, b in block["edges"])
    svg = ['<svg aria-hidden="true" viewBox="0 0 480 216">']
    for a, b in block["edges"]:
        x, y = points[a]
        u, v = points[b]
        svg.append(
            f'<line x1="{x}" y1="{y}" x2="{u}" y2="{v}" stroke="currentColor" stroke-width="2"/>'
        )
        if block["directed"]:
            length = ((u - x) ** 2 + (v - y) ** 2) ** 0.5
            dx, dy = (u - x) / length, (v - y) / length
            svg.append(
                f'<path fill="currentColor" d="M {u - 19 * dx} {v - 19 * dy} l {-11 * dx + 5 * dy} {-11 * dy - 5 * dx} l {-10 * dy} {10 * dx} Z"/>'
            )
    for (x, y), label in zip(points, labels):
        svg.append(
            f'<circle cx="{x}" cy="{y}" r="19" fill="currentColor"/><text x="{x}" y="{y + 5}" text-anchor="middle" fill="Canvas">{label}</text>'
        )
    return (
        "".join(svg) + "</svg><small>" + ", ".join(labels) + " · " + text + "</small>"
    )


def section(page):
    out = ["<h2>" + escape(page["name"]) + "</h2>"]
    for number, b in enumerate(page["blocks"]):
        out.append(f"<article data-index={number}><h3>" + escape(b["label"]) + "</h3>")
        if b["kind"] == "graph":
            out.append(graph(b))
            if b.get("editable"):
                opts = "".join(
                    "<option>" + escape(node["name"]) + "</option>"
                    for node in b["nodes"]
                )
                target = "".join(
                    "<option"
                    + (" selected" if i == 1 else "")
                    + ">"
                    + escape(n["name"])
                    + "</option>"
                    for i, n in enumerate(b["nodes"])
                )
                out.append(
                    f'<select aria-label="From">{opts}</select><select aria-label="To">{target}</select><button data-toggle="1">Toggle link</button>'
                )
        elif b["kind"] == "form":
            answer = escape(b.get("answer") or "")
            out.append(
                f'<form><input aria-label="Answer" name="answer" value="{answer}" required maxlength="512"><button>Submit</button></form>'
            )
        elif b["kind"] == "choice":
            for i, option in enumerate(b["options"]):
                active = str(i == b["selected"]).lower()
                out.append(
                    f'<button data-choice="{i}" aria-current="{active}">{escape(option)}</button>'
                )
        elif b["kind"] == "slider":
            out.append(
                '<input type="range" aria-label="Value" min="{min}" max="{max}" value="{number}"> {number}'.format(
                    **b
                )
            )
        elif b["kind"] == "table":
            out.append("<table>")
            for index, row in enumerate(b["rows"]):
                tag = "td" if index else "th"
                out.append(
                    "<tr>"
                    + "".join(
                        f'<td><input data-row="{index}" data-col="{col}" value="{escape(cell)}"></td>'
                        if index and b.get("editable")
                        else f"<{tag}>{escape(cell)}</{tag}>"
                        for col, cell in enumerate(row)
                    )
                    + "</tr>"
                )
            out.append("</table>")
        else:
            tag = {"metric": "strong", "text": "p", "code": "code"}[b["kind"]]
            out.append(f"<{tag}>{escape(b['value'])}</{tag}>")
        out.append("</article>")
    return "".join(out)


def render(frame):
    index = frame["index"]
    tabs = "".join(
        f'<button data-id="{key}" aria-current="{str(i == index).lower()}">{escape(name)}</button>'
        for i, (key, name) in enumerate(zip(frame["ids"], frame["names"], strict=True))
    )
    content = section({"name": frame["names"][index], "blocks": frame["blocks"]})
    return (
        f"<small>Portal · r{frame['revision']}</small><h1>{escape(frame['title'])}</h1><nav>{tabs}</nav>"
        + content
    )


SCRIPT = """
let frame;
const main=document.querySelector('main'), statusLine=document.querySelector('output');
const source=new EventSource(location.pathname+'events');
source.onerror=()=>statusLine.textContent='Reconnecting';
source.onmessage=e=>{
 const packet=JSON.parse(e.data);
 if(frame && packet.through<frame.through)return;
 const f=packet.changes[0];
 frame={...f,through:packet.through};
 main.innerHTML=f.html;
 main.dataset.digest=f.digest;
 main.dataset.page=f.page;
 statusLine.textContent='';
 measure();
};
async function post(action){
 try{
 const response=await fetch(location.pathname+'frame',{method:'POST',body:JSON.stringify({
 base:frame.revision,epoch:frame.epoch,...action})});
 if(!response.ok && !action.metrics)statusLine.textContent='Edit rejected';
 }catch{statusLine.textContent='Disconnected'}
}
function measure(){
 if(!frame)return;
 const clipped=Array.from(document.querySelectorAll('article')).some(a=>a.scrollWidth>a.clientWidth);
 post({metrics:{width:innerWidth,height:innerHeight,clipped:clipped||document.documentElement.scrollHeight>innerHeight}});
}
window.onresize=measure;
function edit(t,input){post({index:Number(t.closest('article').dataset.index),input})}
main.onclick=e=>{
 const t=e.target;
 if(t.dataset.id)post({page:t.dataset.id});
 if(t.dataset.choice)edit(t,{kind:'choose',selected:Number(t.dataset.choice)});
 if(t.dataset.toggle){
 const [a,b]=t.parentElement.querySelectorAll('select');
 edit(t,{kind:'toggle',from:a.selectedIndex,to:b.selectedIndex});
 }
};
main.onchange=e=>{
 const t=e.target;
 if(t.type==='range')edit(t,{kind:'slide',number:t.valueAsNumber});
 if(t.dataset.row)edit(t,{kind:'cell',row:+t.dataset.row,column:+t.dataset.col,value:t.value});
};
main.onsubmit=e=>{
 e.preventDefault();
 edit(e.target,{kind:'submit',answer:e.target.elements.answer.value});
};
"""


def server(portal):
    root = "/" + secrets.token_urlsafe(24) + "/"
    nonce = secrets.token_hex(16)

    streams = BoundedSemaphore(8)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with closing(updates(portal, self.connection)) as stream:
                try:
                    for packet in stream:
                        if not packet:
                            return
                        f = packet["changes"][0]
                        packet["changes"] = [
                            {
                                "html": render(f),
                                "digest": f["digest"],
                                "epoch": f["epoch"],
                                "revision": f["revision"],
                                "page": f["ids"][f["index"]],
                            }
                        ]
                        self.wfile.write(
                            ("data: " + json.dumps(packet) + "\n\n").encode()
                        )
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
            return

        def do_POST(self):
            self.handle_page(True)

        def do_GET(self):
            self.handle_page(False)

        def handle_page(self, write):
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != host or (
                write and self.headers.get("Origin") != "http://" + host
            ):
                return self.send_error(403)
            if self.path == root and not write:
                body = (
                    STYLE
                    + f'<title>Portal</title><output role="status"></output><main></main><script nonce="{nonce}">{SCRIPT}</script>'
                )
                mime = "text/html"
            elif self.path == root + "events" and not write:
                if not streams.acquire(blocking=False):
                    return self.send_error(503)
                try:
                    return self.stream()
                finally:
                    streams.release()
            elif self.path == root + "frame" and write:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= size <= 8192:
                        return self.send_error(400)
                    data = json.loads(self.rfile.read(size))
                    f = portal.frame()
                    if (data["base"], data["epoch"]) != (f["revision"], f["epoch"]):
                        return self.send_error(409)
                    if "page" in data:
                        portal.select(f, data["page"])
                    elif "metrics" in data:
                        portal.report(f, "web", **data["metrics"])
                    else:
                        portal.interact(f, data["index"], data["input"])
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    OverflowError,
                    RecursionError,
                ):
                    return self.send_error(400)
                self.send_response(204)
                self.end_headers()
                return
            else:
                return self.send_error(404)
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return http, f"http://127.0.0.1:{http.server_port}{root}"
