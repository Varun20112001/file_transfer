"""Loopback-only ngrok target exposing only SBM's keyed clipboard endpoint."""

import os

from flask import Flask
from werkzeug.serving import make_server

import sbm


bridge_app = Flask("sbm_clipboard_bridge")


@bridge_app.post("/api/clipboard")
def receive_clipboard_text():
    # No UI, upload routes, file browsing, or session endpoints are registered
    # on this app. ngrok should target this listener, never SBM's main port.
    return sbm._process_clipboard_request(require_local=False)


@bridge_app.post("/api/clipboard/image")
def receive_clipboard_image():
    return sbm._process_clipboard_image_request(require_local=False)


def start_clipboard_bridge():
    host = os.getenv("SBM_CLIPBOARD_BRIDGE_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise RuntimeError("The clipboard bridge must bind to loopback only.")
    port = int(os.getenv("SBM_CLIPBOARD_BRIDGE_PORT", "8765"))
    server = make_server(host, port, bridge_app, threaded=True)
    import threading

    thread = threading.Thread(target=server.serve_forever,
                              name="sbm-clipboard-bridge", daemon=True)
    thread.start()
    return server, thread


