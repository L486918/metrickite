"""Opt-in loopback Trace Viewer. Only read-only Core operations are exposed."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlsplit

from metrickite.errors import SemanticEngineError
from metrickite.runtime.frame_reader import read_frame
from metrickite.runtime.session import SessionStore
from metrickite.tracing.frames import FrameLog
from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.store import TraceStore

ASSETS = Path(__file__).with_name("web")


def dispatch(store, route, params):
    if route == "history":
        return store.list_traces(page_size=15, **params)
    if route == "inspect":
        return store.inspect(**params)
    if route == "value":
        return store.trace_value(trace_id=params["trace_id"], binding_id=params["binding_id"])
    if route == "frame":
        ref = params["frame_ref_id"]
        origin = store.resolve_frame(ref)
        root = store.sessions if store.policy.restricted else origin["directory"] or store.sessions
        sessions = SessionStore(root, create=False, policy=store.policy, frames=FrameLog(expected_ref=ref))
        return read_frame(sessions, origin["session_id"], origin["frame_id"], store_id=origin["store_id"],
                          cursor=params.get("cursor"))
    raise ValueError("Unknown view")


def serve(store, port=0):
    prefix = "/" + secrets.token_urlsafe(24) + "/"

    class Viewer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # The URL contains a temporary capability and may include a search string.
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            if (not path.path.startswith(prefix)
                    or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"):
                self.send_error(404)
                return
            route = path.path[len(prefix):]
            mime = {"": "text/html", "viewer.css": "text/css", "viewer.js": "text/javascript"}
            if route in mime:
                body = (ASSETS / (route or "index.html")).read_bytes()
            else:
                try:
                    data = dispatch(store, route, {k: v[0] for k, v in parse_qs(path.query).items()})
                except SemanticEngineError as exc:
                    data = {"ok": False, "code": exc.code}
                except (ValueError, TypeError, KeyError, OSError):
                    data = {"ok": False, "code": "UNAVAILABLE"}
                body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", mime.get(route, "application/json") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Viewer)
    return server, f"http://127.0.0.1:{server.server_port}{prefix}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--traces", default=os.getenv("METRICKITE_TRACES_DIR", ".metrickite/traces"))
    parser.add_argument("--sessions", default=os.getenv("METRICKITE_SESSIONS_DIR", ".metrickite/sessions"))
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server, url = serve(TraceStore(args.traces, TracePolicy.from_env(), Path(args.sessions)), args.port)
    print(url, flush=True)
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
