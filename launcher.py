"""Windows notification-area launcher for the SBM local file-transfer server."""

from __future__ import annotations

import ctypes
import atexit
import logging
import os
import queue
import shutil
import sys
import subprocess
import threading
import time
import traceback
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

try:
    import tkinter as tk
except ImportError:
    tk = None


APP_NAME = "SBM File Transfer"
PORT = int(os.environ.get("SBM_PORT", "8000"))


def configure_instance_directory() -> Path:
    """Keep mutable state outside the PyInstaller bundle and install directory."""
    configured = os.environ.get("SBM_INSTANCE_DIR")
    if configured:
        target = Path(configured).expanduser().resolve()
    elif getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        if (executable_dir / "portable.mode").exists():
            target = executable_dir / "data"
        else:
            local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            target = local_app_data / "SBM"
    else:
        return Path(__file__).resolve().parent / "instance"
    target.mkdir(parents=True, exist_ok=True)
    os.environ["SBM_INSTANCE_DIR"] = str(target)
    return target


INSTANCE_DIR = configure_instance_directory()
LOG_PATH = INSTANCE_DIR / "sbm.log"
logging.basicConfig(filename=LOG_PATH, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")


def bundled_resource(relative_path: str) -> Path:
    """Resolve resources from source or the PyInstaller bundle."""
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return bundle_root / relative_path


class SBMTrayApp:
    def __init__(self) -> None:
        self.server = None
        self.clipboard_bridge = None
        self.clipboard_bridge_thread = None
        self.ngrok_process = None
        self.ngrok_log_file = None
        self.server_thread = None
        self.audit_worker = None
        self.thumbnail_worker = None
        self.remote_control_worker = None
        self.share_ticket_worker = None
        self.url_notification_queue = queue.Queue(maxsize=1)
        self.url_notification_stop = threading.Event()
        self.url_notification_thread = threading.Thread(
            target=self._tk_notification_worker,
            name="sbm-url-notifications",
            daemon=True,
        )
        self.url_notification_thread.start()
        self._shutdown_lock = threading.Lock()
        self._shutdown_complete = False
        atexit.register(self.shutdown)
        self._start_server()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{PORT}"

    def _start_server(self) -> None:
        import sbm
        from database import User, start_audit_flush_worker
        from flask_migrate import upgrade as migrate_upgrade
        from werkzeug.serving import make_server

        self.sbm = sbm
        sbm.set_clipboard_url_notifier(self._queue_url_notification)
        with sbm.app.app_context():
            migrate_upgrade(directory=os.path.join(os.path.dirname(sbm.__file__), "migrations"))
            sbm.ensure_app_settings()
            sbm.ensure_setup_token()
            self.first_admin_needed = User.query.filter_by(role="admin").first() is None
            self.setup_token = sbm.get_setup_token(create=False) if self.first_admin_needed else None
        self.server = make_server("0.0.0.0", PORT, sbm.app, threaded=True)
        from clipboard_bridge import start_clipboard_bridge
        self.clipboard_bridge, self.clipboard_bridge_thread = start_clipboard_bridge()
        self._start_ngrok_tunnel()
        self.audit_worker = start_audit_flush_worker(sbm.app, interval_seconds=300)
        self.thumbnail_worker = sbm.start_thumbnail_cleanup_worker()
        self.remote_control_worker = sbm.start_remote_control_cleanup_worker()
        self.share_ticket_worker = sbm.start_public_share_cleanup_worker()
        self.server_thread = threading.Thread(target=self.server.serve_forever,
                                              name="sbm-http-server", daemon=True)
        self.server_thread.start()
        logging.info("SBM server listening on port %s", PORT)
        logging.info("SBM clipboard bridge listening on loopback port %s",
                     self.clipboard_bridge.server_port)

    def _queue_url_notification(self, url: str, request_id: str) -> None:
        """Accept a URL from request threads without touching desktop UI state."""
        if self.url_notification_stop.is_set():
            logging.warning("URL notification id=%s dropped because SBM is shutting down", request_id)
            return
        try:
            self.url_notification_queue.put_nowait((url, request_id))
        except queue.Full:
            # Keep only the newest URL if the desktop popup loop is busy.
            try:
                _old_url, replaced_id = self.url_notification_queue.get_nowait()
                logging.info("URL notification id=%s replaced pending id=%s", request_id, replaced_id)
            except queue.Empty:
                pass
            try:
                self.url_notification_queue.put_nowait((url, request_id))
            except queue.Full:
                logging.warning("URL notification id=%s could not enter the queue", request_id)

    def _test_url_notification(self, _icon=None, _item=None) -> None:
        """Queue a fixed test URL without changing the Windows clipboard."""
        request_id = "traytest-" + uuid.uuid4().hex[:8]
        self._queue_url_notification("https://example.com/", request_id)
        logging.info("Tray test URL notification queued id=%s", request_id)

    def _tk_notification_worker(self) -> None:
        """Display clickable SBM popups in a Tk event loop owned by this thread."""
        if os.name != "nt" or tk is None:
            logging.error("Tk URL notification unavailable: tkinter could not be imported")
            return
        try:
            root = tk.Tk()
            root.withdraw()
            popup_state = {"window": None, "timer": None}

            def dismiss_popup():
                timer = popup_state.get("timer")
                if timer is not None:
                    try:
                        root.after_cancel(timer)
                    except tk.TclError:
                        pass
                    popup_state["timer"] = None
                window = popup_state.get("window")
                if window is not None:
                    try:
                        window.destroy()
                    except tk.TclError:
                        pass
                    popup_state["window"] = None

            def apply_windows_glass(window):
                """Apply the Windows acrylic backdrop and rounded toast corners."""
                try:
                    class AccentPolicy(ctypes.Structure):
                        _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int),
                                    ("gradient_color", ctypes.c_uint), ("animation_id", ctypes.c_int)]

                    class CompositionAttributeData(ctypes.Structure):
                        _fields_ = [("attribute", ctypes.c_int),
                                    ("data", ctypes.POINTER(AccentPolicy)),
                                    ("size", ctypes.c_size_t)]

                    accent = AccentPolicy(4, 2, 0xD9361920, 0)
                    data = CompositionAttributeData(19, ctypes.pointer(accent), ctypes.sizeof(accent))
                    hwnd = window.winfo_id()
                    set_composition = ctypes.windll.user32.SetWindowCompositionAttribute
                    set_composition.argtypes = [ctypes.c_void_p, ctypes.POINTER(CompositionAttributeData)]
                    set_composition.restype = ctypes.c_int
                    if not set_composition(hwnd, ctypes.byref(data)):
                        window.attributes("-alpha", 0.96)

                    corner = ctypes.c_int(2)
                    set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
                    set_attribute.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                              ctypes.c_void_p, ctypes.c_uint]
                    set_attribute.restype = ctypes.c_long
                    set_attribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
                except (AttributeError, OSError, tk.TclError):
                    try:
                        window.attributes("-alpha", 0.96)
                    except tk.TclError:
                        pass

            def show_popup(url: str, request_id: str):
                dismiss_popup()
                host = urlparse(url).hostname or "Link received"
                shown_url = url if len(url) <= 58 else url[:55] + "..."
                window = tk.Toplevel(root)
                popup_state["window"] = window
                window.overrideredirect(True)
                window.attributes("-topmost", True)
                window.configure(bg="#201936")

                card = tk.Frame(window, bg="#201936", padx=16, pady=13,
                                highlightthickness=2, highlightbackground="#D9FF4F")
                card.pack(fill="both", expand=True)
                header = tk.Frame(card, bg="#201936")
                header.pack(fill="x")
                title = tk.Label(header, text="SBM CLIPBOARD", anchor="w",
                                 bg="#201936", fg="#D9FF4F",
                                 font=("Segoe UI", 9, "bold"))
                title.pack(side="left", fill="x", expand=True)
                address = tk.Label(card, text="URL copied to laptop", anchor="w",
                                   bg="#201936", fg="#FFF3D5",
                                   font=("Segoe UI", 12, "bold"))
                address.pack(fill="x", pady=(3, 0))
                detail = tk.Label(card, text=host + "  " + shown_url, anchor="w",
                                  bg="#201936", fg="#D5D0E4",
                                  font=("Segoe UI", 9), wraplength=365, justify="left")
                detail.pack(fill="x", pady=(1, 8))
                actions = tk.Frame(card, bg="#201936")
                actions.pack(fill="x")

                def open_link(_event=None):
                    dismiss_popup()
                    try:
                        webbrowser.open(url, new=2)
                        logging.info("Tk URL notification id=%s opened in browser", request_id)
                    except Exception as exc:
                        logging.error("Tk URL notification id=%s could not open browser error=%s",
                                      request_id, type(exc).__name__)

                def close_link(_event=None):
                    dismiss_popup()
                    return "break"

                open_button = tk.Button(
                    actions, text="Open in browser", command=open_link,
                    bg="#D9FF4F", fg="#201936", activebackground="#C6EA3D",
                    activeforeground="#201936", relief="flat", borderwidth=0,
                    padx=11, pady=5, font=("Segoe UI", 9, "bold"), cursor="hand2",
                )
                open_button.pack(side="left")
                for widget in (window, card, title, address, detail):
                    widget.bind("<Button-1>", open_link)

                close_button = tk.Button(
                    header, text="\u00D7", command=close_link,
                    bg="#342B4D", fg="#FFF3D5", activebackground="#FF6B4A",
                    activeforeground="#201936", relief="flat", borderwidth=0,
                    padx=8, pady=1, font=("Segoe UI", 14), cursor="hand2",
                )
                close_button.pack(side="right", padx=(8, 0))

                window.update_idletasks()
                width = 410
                height = window.winfo_reqheight()
                x = max(20, root.winfo_screenwidth() - width - 20)
                y = max(20, root.winfo_screenheight() - height - 48)
                window.geometry(f"{width}x{height}+{x}+{y}")
                window.update_idletasks()
                apply_windows_glass(window)
                popup_state["timer"] = root.after(10000, dismiss_popup)
                logging.info("Tk URL notification id=%s displayed", request_id)

            def poll_notifications():
                if self.url_notification_stop.is_set():
                    dismiss_popup()
                    root.destroy()
                    return
                try:
                    url, request_id = self.url_notification_queue.get_nowait()
                except queue.Empty:
                    pass
                else:
                    show_popup(url, request_id)
                root.after(100, poll_notifications)

            logging.info("Tk URL notification window started")
            root.after(100, poll_notifications)
            root.mainloop()
        except Exception as exc:
            logging.exception("Tk URL notification window failed error=%s", type(exc).__name__)

    def _start_ngrok_tunnel(self) -> None:
        """Launch ngrok as a managed child process for the loopback bridge."""
        executable = shutil.which("ngrok")
        if not executable:
            logging.warning("ngrok was not found on PATH; remote clipboard tunnel is disabled")
            return

        log_path = INSTANCE_DIR / "ngrok.log"
        try:
            self.ngrok_log_file = open(log_path, "a", encoding="utf-8", buffering=1)
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self.ngrok_process = subprocess.Popen(
                [executable, "http", str(self.clipboard_bridge.server_port)],
                stdin=subprocess.DEVNULL,
                stdout=self.ngrok_log_file,
                stderr=subprocess.STDOUT,
                cwd=str(INSTANCE_DIR),
                creationflags=creation_flags,
                close_fds=True,
            )
            # Catch common immediate failures (missing token, invalid config,
            # or another process already using ngrok's local inspector port).
            for _ in range(10):
                if self.ngrok_process.poll() is not None:
                    break
                time.sleep(0.1)
            if self.ngrok_process.poll() is None:
                logging.info("Started ngrok for clipboard bridge on port %s (pid %s)",
                             self.clipboard_bridge.server_port, self.ngrok_process.pid)
            else:
                logging.error("ngrok exited during startup with code %s; see %s",
                              self.ngrok_process.returncode, log_path)
                self._close_ngrok_log()
                self.ngrok_process = None
        except Exception:
            logging.exception("Could not start ngrok; see %s", log_path)
            self._close_ngrok_log()
            self.ngrok_process = None

    def _close_ngrok_log(self) -> None:
        if self.ngrok_log_file:
            try:
                self.ngrok_log_file.close()
            except OSError:
                pass
            self.ngrok_log_file = None

    def _show_first_run_setup(self) -> None:
        if not self.first_admin_needed:
            return
        text = ("SBM is ready for first-time administrator setup.\n\n"
                f"Open: {self.base_url}/setup\n\n"
                f"One-time setup token:\n{self.setup_token or '(not available)'}\n\n"
                "Use Ctrl+C while this dialog is active to copy its text.")
        ctypes.windll.user32.MessageBoxW(None, text, "Set up SBM administrator", 0x40 | 0x1000)
        webbrowser.open(self.base_url + "/setup")

    def _open_admin(self, _icon=None, _item=None) -> None:
        webbrowser.open(self.base_url + "/admin/users")

    def _show_qr(self, _icon=None, _item=None) -> None:
        webbrowser.open(self.base_url + "/connect")

    def _exit(self, icon, _item=None) -> None:
        icon.stop()

    def run(self) -> None:
        import pystray
        from PIL import Image

        with Image.open(bundled_resource("static/images/sbm-logo.png")) as brand_image:
            icon_image = brand_image.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        menu = pystray.Menu(
            pystray.MenuItem("Open admin", self._open_admin, default=True),
            pystray.MenuItem("Show phone QR code", self._show_qr),
            pystray.MenuItem("Test URL notification", self._test_url_notification),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit SBM", self._exit),
        )
        icon = pystray.Icon("sbm-file-transfer", icon_image, APP_NAME, menu)
        try:
            icon.run()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_complete:
                return
            self._shutdown_complete = True

        # Stop the public tunnel before taking down its private target.
        try:
            if self.ngrok_process and self.ngrok_process.poll() is None:
                logging.info("Stopping ngrok process %s", self.ngrok_process.pid)
                self.ngrok_process.terminate()
                try:
                    self.ngrok_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.ngrok_process.kill()
                    self.ngrok_process.wait(timeout=2)
        except Exception:
            logging.exception("Error while stopping ngrok")
        self._close_ngrok_log()

        for name, resource, method in (
            ("audit worker", self.audit_worker, "shutdown"),
            ("thumbnail worker", self.thumbnail_worker, "shutdown"),
            ("remote-control worker", self.remote_control_worker, "shutdown"),
            ("public-share ticket cleanup worker", self.share_ticket_worker, "shutdown"),
            ("SBM server", self.server, "shutdown"),
            ("clipboard bridge", self.clipboard_bridge, "shutdown"),
        ):
            if resource:
                try:
                    getattr(resource, method)()
                except Exception:
                    logging.exception("Error while stopping %s", name)

        for name, thread in (("SBM server", self.server_thread),
                             ("clipboard bridge", self.clipboard_bridge_thread)):
            if thread:
                try:
                    thread.join(timeout=5)
                except Exception:
                    logging.exception("Error while joining %s thread", name)

        if getattr(self, "sbm", None):
            self.sbm.set_clipboard_url_notifier(None)
        self.url_notification_stop.set()
        if self.url_notification_thread:
            self.url_notification_thread.join(timeout=2)


def main() -> None:
    try:
        app = SBMTrayApp()
        app._show_first_run_setup()
        app.run()
    except Exception:
        details = traceback.format_exc()
        logging.error("Launcher failed:\n%s", details)
        try:
            ctypes.windll.user32.MessageBoxW(
                None, f"SBM failed to start.\n\nDetails: {LOG_PATH}", APP_NAME, 0x10 | 0x1000)
        except Exception:
            print(details, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
