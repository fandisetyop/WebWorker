import os
import json
import threading
import signal
import sys
import time
import webbrowser
import shutil
import pyautogui
from flask import Flask, render_template, jsonify, request
from selenium import webdriver
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.firefox.options import Options
# FirefoxProfile location changed across Selenium versions; try fallbacks
try:
    from selenium.webdriver.firefox.firefox_profile import FirefoxProfile
except Exception:
    try:
        from selenium.webdriver import FirefoxProfile
    except Exception:
        FirefoxProfile = None
from PyQt5 import QtWidgets, QtCore
import uuid

CONFIG_PATH = "config.json"
# replace GECKO line with platform-aware name
if sys.platform.startswith("win"):
    GECKO = os.path.join(os.path.dirname(__file__), "geckodriver.exe")
else:
    GECKO = os.path.join(os.path.dirname(__file__), "geckodriver")  # mac / linux
PROFILE_DIR = os.path.abspath("ff_profile")



_driver = None
_driver_lock = threading.Lock()
_flask_app = None
_gui_bridge = None
_pending_confirms = {}

def load_config():
    if not os.path.exists(CONFIG_PATH):
        default = {
            "urls": ["https://example.com"],
            "xpaths": {
                "login_button": "//button[@type='submit']"
            },
            "meta": {}
        }
        with open(CONFIG_PATH, "w") as f:
            json.dump(default, f, indent=2)
        return default
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


 

def create_flask_app():
    app = Flask(__name__, template_folder="templates")

    @app.route("/")
    def index():
        # load config and pass first URL (if any) to the template so the UI can show the
        # automation target (read from config.json)
        cfg = load_config()
        target = None
        try:
            urls = cfg.get("urls")
            if urls:
                target = urls[0]
        except Exception:
            target = None
        return render_template("index.html", target_url=target)

    @app.route("/start", methods=["POST"])
    def start_route():
        cfg = load_config()
        with _driver_lock:
            if _driver is not None:
                return jsonify({"status": "running"})
            t = threading.Thread(target=start_selenium, args=(cfg,), daemon=True)
            t.start()
            return jsonify({"status": "starting"})

    @app.route("/stop", methods=["POST"])
    def stop_route():
        stopped = stop_selenium()
        return jsonify({"status": "stopped" if stopped else "not_running"})

    @app.route("/status", methods=["GET"])
    def status_route():
        with _driver_lock:
            running = _driver is not None
            url = None
            try:
                if running:
                    url = _driver.current_url
            except Exception:
                url = None
        return jsonify({"running": running, "url": url})

    @app.route("/shutdown", methods=["POST"])
    def shutdown_route():
        """Ask user for GUI confirmation (via Qt) then shutdown if confirmed.

        Uses a pyqtSignal emitted on a GuiBridge instance to schedule a QMessageBox
        in the Qt main thread. The Flask thread waits for the user's answer (timeout 30s).
        """
        # if no GUI bridge available (no Qt), just proceed to stop
        global _gui_bridge, _pending_confirms
        if _gui_bridge is None:
            stopped = stop_selenium()
            try:
                QtWidgets.QApplication.quit()
            except Exception:
                try:
                    os._exit(0)
                except Exception:
                    pass
            return jsonify({"status": "shutting_down", "selenium_stopped": stopped})

        req_id = str(uuid.uuid4())
        ev = threading.Event()
        _pending_confirms[req_id] = {"event": ev, "result": None}
        # ask GUI to show confirmation dialog
        try:
            _gui_bridge.confirmRequested.emit(req_id, "Do you want to close the WebWorker application?")
        except Exception:
            # fallback: no signal mechanism - proceed
            stopped = stop_selenium()
            threading.Thread(target=lambda: QtWidgets.QApplication.quit(), daemon=True).start()
            return jsonify({"status": "shutting_down", "selenium_stopped": stopped})

        # wait for response (timeout to avoid hanging)
        answered = ev.wait(timeout=30.0)
        result = False
        if answered:
            result = bool(_pending_confirms.get(req_id, {}).get("result"))
        # cleanup
        _pending_confirms.pop(req_id, None)

        if not answered:
            return jsonify({"status": "no_response", "message": "no GUI confirmation received"}), 504
        if not result:
            return jsonify({"status": "cancelled"})

        # proceed with shutdown
        stopped = stop_selenium()
        def do_quit():
            try:
                QtWidgets.QApplication.quit()
            except Exception:
                try:
                    os._exit(0)
                except Exception:
                    pass
        threading.Thread(target=do_quit, daemon=True).start()
        return jsonify({"status": "shutting_down", "selenium_stopped": stopped})

    @app.route("/fill", methods=["POST"])
    def fill_route():
        """Fill the form on the target page using xpaths from config.json.

        Expects JSON body with keys matching config.json xpaths (e.g. firstName, lastName, email, etc.).
        If the browser isn't running, this will attempt to start it and wait briefly.
        """
        data = {}
        try:
            data = request.get_json() or {}
        except Exception:
            pass

        cfg = load_config()
        xpaths = cfg.get("xpaths", {})

        # ensure driver is running (start if necessary)
        with _driver_lock:
            running = _driver is not None
        if not running:
            t = threading.Thread(target=start_selenium, args=(cfg,), daemon=True)
            t.start()
            # wait up to 10s for driver to start
            waited = 0.0
            while waited < 10.0:
                with _driver_lock:
                    if _driver is not None:
                        break
                time.sleep(0.5)
                waited += 0.5
            with _driver_lock:
                if _driver is None:
                    return jsonify({"status": "error", "message": "failed to start browser"}), 500

        # perform form fill
        errors = []
        with _driver_lock:
            driver = _driver
        try:
            for key, value in data.items():
                # skip empty values
                if value is None or (isinstance(value, str) and value.strip() == ""):
                    continue
                xpath = xpaths.get(key)
                if not xpath:
                    # unknown field name; try to continue
                    continue
                try:
                    el = driver.find_element("xpath", xpath)
                    tag = (el.tag_name or "").lower()

                    # Simple interaction: clear + send_keys for inputs, otherwise click.
                    if tag in ("input", "textarea", "select"):
                        try:
                            el.clear()
                        except Exception:
                            pass
                        el.send_keys(str(value))
                    else:
                        try:
                            el.click()
                        except Exception:
                            try:
                                el.send_keys(str(value))
                            except Exception:
                                raise
                except Exception as e:
                    errors.append(f"{key}: {e}")
            return jsonify({"status": "ok", "errors": errors})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/sendkey", methods=["POST"])
    def sendkey_route():
        """Send keys to the active window (e.g., Notepad).
        
        Expects JSON body with:
        - "text": the text to send
        - "delay": optional delay between keystrokes (default: 0.05)
        - "interval": optional interval between each character (default: 0.02)
        """
        data = {}
        try:
            data = request.get_json() or {}
        except Exception:
            pass

        text = data.get("text", "")
        delay = float(data.get("delay", 0.05))
        interval = float(data.get("interval", 0.02))

        if not text:
            return jsonify({"status": "error", "message": "text field is required"}), 400

        try:
            # Wait a bit before sending (give user time to focus Notepad)
            time.sleep(delay)
            # Send each character with interval
            pyautogui.typewrite(text, interval=interval)
            return jsonify({"status": "ok", "message": f"Sent {len(text)} characters"})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    return app


def start_selenium(cfg):
    global _driver
    with _driver_lock:
        if _driver is not None:
            return

        # resolve geckodriver: prefer bundled file, fallback to PATH
        gecko_path = GECKO
        if not os.path.exists(gecko_path):
            gecko_in_path = shutil.which("geckodriver")
            if gecko_in_path:
                gecko_path = gecko_in_path
            else:
                print("geckodriver not found. Place 'geckodriver' in project root or install it (e.g. brew install geckodriver).")
                _driver = None
                return
        # ensure executable bit on mac/linux
        if not sys.platform.startswith("win"):
            try:
                os.chmod(gecko_path, 0o755)
            except Exception:
                pass

        options = Options()
        options.headless = False

        # prepare persistent firefox profile
        os.makedirs(PROFILE_DIR, exist_ok=True)
        try:
            profile = FirefoxProfile(PROFILE_DIR)
        except Exception:
            profile = None

        service = Service(executable_path=os.path.abspath(gecko_path))
        try:
            # hide geckodriver console on Windows
            if os.name == "nt":
                import subprocess
                service.creationflags = subprocess.CREATE_NO_WINDOW
        except Exception:
            pass
        service.log_path = os.devnull

        try:
            if profile:
                # assign profile to options (firefox_profile kwarg removed in recent selenium)
                options.profile = profile
                _driver = webdriver.Firefox(service=service, options=options)
            else:
                _driver = webdriver.Firefox(service=service, options=options)
        except Exception as e:
            _driver = None
            print("Failed to start Firefox:", e)
            return
    # after starting, navigate to first URL if available
    try:
        if cfg.get("urls"):
            _driver.get(cfg["urls"][0])
    except Exception:
        pass

def stop_selenium():
    global _driver
    with _driver_lock:
        if _driver is None:
            return False
        try:
            _driver.quit()
        except Exception:
            pass
        _driver = None
    return True

class ConfigDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Konfigurasi WebWorker")
        self.setFixedSize(500, 220)
        
        # Prevent minimize button - remove default window flags and add custom ones
        self.setWindowFlags(QtCore.Qt.Dialog | QtCore.Qt.WindowCloseButtonHint)
        
        layout = QtWidgets.QVBoxLayout()
        
        # User input section
        input_label = QtWidgets.QLabel("Catatan / Username (opsional):")
        self.user_input = QtWidgets.QLineEdit()
        self.user_input.setPlaceholderText("Masukkan catatan atau username...")
        
        layout.addWidget(input_label)
        layout.addWidget(self.user_input)
        
        # Bottom action buttons
        action_layout = QtWidgets.QHBoxLayout()
        
        save_start_btn = QtWidgets.QPushButton("Save & Start Web UI")
        save_start_btn.clicked.connect(self.save_and_close)
        save_start_btn.setStyleSheet("background-color: #007bff; color: white;")
        
        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        cancel_btn.setStyleSheet("background-color: #e2e6ea; color: #333;")
        
        action_layout.addWidget(save_start_btn)
        action_layout.addWidget(cancel_btn)
        
        layout.addLayout(action_layout)
        
        self.setLayout(layout)
    
    def save_and_close(self):
        """Save config and start web UI"""
        cfg = load_config()
        cfg["meta"] = {"note": self.user_input.text()}
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
        self.accept()

def run_flask():
    global _flask_app
    _flask_app = create_flask_app()
    # load configured port (fallback to 5000)
    try:
        cfg = load_config()
        port = int(cfg.get("port", 5000))
    except Exception:
        port = 5000
    _flask_app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)

def main():
    app = QtWidgets.QApplication(sys.argv)
    # create a GUI bridge object in the Qt main thread for cross-thread signals
    global _gui_bridge, _pending_confirms
    class GuiBridge(QtCore.QObject):
        confirmRequested = QtCore.pyqtSignal(str, str)

        def __init__(self):
            super().__init__()
            self.confirmRequested.connect(self.on_confirm_requested)

        def on_confirm_requested(self, req_id, message):
            # show synchronous QMessageBox in the Qt main thread
            try:
                ans = QtWidgets.QMessageBox.question(None, 'Confirm', message,
                                                     QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No)
                result = (ans == QtWidgets.QMessageBox.Yes)
            except Exception:
                result = False
            # store result and notify waiting Flask thread
            entry = _pending_confirms.get(req_id)
            if entry:
                entry['result'] = result
                try:
                    entry['event'].set()
                except Exception:
                    pass

    _gui_bridge = GuiBridge()
    dlg = ConfigDialog()
    if dlg.exec_() == QtWidgets.QDialog.Accepted:
        t = threading.Thread(target=run_flask, daemon=True)
        t.start()
        # give flask a moment then open browser
        time.sleep(0.5)
        # open browser on configured port
        try:
            cfg = load_config()
            port = int(cfg.get("port", 5000))
        except Exception:
            port = 5000
        webbrowser.open(f"http://127.0.0.1:{port}")
        sys.exit(app.exec_())

if __name__ == "__main__":
    main()